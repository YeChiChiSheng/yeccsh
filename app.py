"""yeccsh 应用入口：单实例 + 系统托盘 + 后台驻留。"""
from __future__ import annotations

import logging
import sys
import threading
import time

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

from yeccsh import __version__, paths
from yeccsh.config import Config
from yeccsh.logging_setup import get_logger, setup_logging
from yeccsh.services import activity
from yeccsh.services.backup import BackupService
from yeccsh.services.clock import clock
from yeccsh.services.knowledge import KnowledgeService
from yeccsh.services.messages import MessageStore
from yeccsh.services.scheduler import TaskScheduler
from yeccsh.services.telegram import TelegramService
from yeccsh.services.wechat import WeChatService
from yeccsh.ui.main_window import MainWindow
from yeccsh.ui.theme import apply_theme

log = get_logger(__name__)


def _make_icon() -> QIcon:
    pm = QPixmap(64, 64)
    pm.fill(Qt.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setBrush(QColor("#4E9CFF"))
    painter.setPen(Qt.NoPen)
    painter.drawRoundedRect(4, 4, 56, 56, 14, 14)
    painter.setPen(QColor("#ffffff"))
    painter.setFont(QFont("Segoe UI", 26, QFont.Bold))
    painter.drawText(pm.rect(), Qt.AlignCenter, "Y")
    painter.end()
    return QIcon(pm)


def _install_excepthook() -> None:
    """未捕获异常写入日志，便于事后排查（默认在 GUI 下会被静默丢弃）。"""
    def hook(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        logging.getLogger("yeccsh.unhandled").error(
            "未捕获异常", exc_info=(exc_type, exc_value, exc_tb)
        )

    sys.excepthook = hook


# 退出时要等一等的工作线程名字（微信轮询、Telegram 循环、模型调用等）。
# 它们都是 daemon，等不到也不会挡住进程退出，所以这里只做有上界的等待。
_WORKER_THREADS = ("chat", "reindex", "wx-poll", "wx-poll-fallback",
                   "wx-init", "tg-init", "tg-login", "tg-dialogs", "tg-loop")


def _join_workers(timeout: float = 3.0) -> None:
    """等后台线程收尾，总耗时有上界（卡在 COM/网络调用里的线程只能放弃等）。"""
    deadline = time.monotonic() + timeout
    for thread in threading.enumerate():
        if thread is threading.current_thread() or thread.name not in _WORKER_THREADS:
            continue
        left = deadline - time.monotonic()
        if left <= 0:
            log.warning("仍有后台线程未退出：%s",
                        [t.name for t in threading.enumerate()
                         if t.name in _WORKER_THREADS])
            return
        thread.join(left)


def shutdown_services(win, services: dict | None = None, scheduler=None) -> None:
    """退出前依次停掉后台服务：窗口 → 微信 → Telegram → 定时任务 → 等线程。

    托盘「退出」和 app.aboutToQuit 都会调到这里，所以必须幂等：
    同一个窗口只走一次（重复调用直接返回）。每一步单独 try/except，
    某一步卡住或报错不能连累后面的清理；各服务内部都有自己的超时。
    """
    if win is not None and getattr(win, "_services_stopped", False):
        return
    if win is not None:
        try:
            win._services_stopped = True
        except Exception:  # 窗口对象不可写属性时也别拦着清理
            log.debug("无法在窗口上记录退出标记", exc_info=True)

    wechat = (services or {}).get("wechat")
    telegram = (services or {}).get("telegram")

    def _stop_telegram() -> None:
        """退出时最多等 5 秒：卡在网络的连接不能拖住整个进程退出。"""
        stop = getattr(telegram, "stop", None)
        if stop is None:
            return
        try:
            stop(timeout=5)
        except TypeError:      # 旧签名/测试里的假服务不接受 timeout
            stop()

    steps = (
        ("窗口状态", getattr(win, "prepare_quit", None)),
        ("微信监听", getattr(wechat, "stop_listening", None)),
        ("Telegram 监听", _stop_telegram if getattr(telegram, "stop", None) else None),
        ("定时任务", getattr(scheduler, "shutdown", None)),
    )
    for label, action in steps:
        if action is None:
            continue
        try:
            action()
        except Exception:
            log.exception("退出时停止%s失败", label)
    _join_workers()
    log.info("后台服务已停止")


def main() -> int:
    QApplication.setOrganizationName("yeccsh")
    QApplication.setApplicationName("yeccsh")
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    # 单实例：已有实例在跑就请它把窗口显示出来，然后本次退出
    from yeccsh.services.instance import InstanceError, acquire as acquire_instance

    try:
        instance_server = acquire_instance()
    except InstanceError as exc:
        # 监听失败不能当成主实例继续跑：两个进程会互相覆盖同一份配置
        log.error("%s", exc)
        QMessageBox.warning(None, "无法启动 yeccsh",
                            f"{exc}\n\n为避免两份程序互相覆盖配置，本次启动已取消。")
        return 1
    if instance_server is None:
        return 0

    # 先读配置，再按配置决定日志/图片的存储根目录，最后初始化日志
    config = Config()
    paths.set_storage_root(config.storage_root())
    setup_logging(logging.DEBUG if "--debug" in sys.argv else logging.INFO)
    _install_excepthook()

    if config.load_error:
        QMessageBox.warning(None, "配置已重置", config.load_error)
    if paths.storage_fallback():
        log.warning("%s", paths.storage_note())

    apply_theme(app, config.get("theme"), config.get("font_family"),
                config.get("font_size"))

    # 首次运行：还没配模型时先引导一下；点「稍后配置」也会记下来，不会反复弹
    if not config.section("ui").get("onboarded", False) \
            and not (config.get("providers") or []):
        from yeccsh.ui.onboarding import FirstRunDialog
        FirstRunDialog(config).exec()

    # 新用户提醒：发行版不带 wxauto4/wxautox4，首次启动提示去 wxauto.org 购买激活码。
    # 关掉这个窗口只是继续进主界面，不会退出软件。
    from yeccsh.ui.wxauto_notice import show_notice_if_needed
    show_notice_if_needed(config)

    # 时间基准：默认跟随系统时间（启动时核对本机时钟，必要时校正系统时钟）
    clock.set_mode(config.section("clock").get("source", "system"))
    if config.section("clock").get("sync_on_start", True):
        clock.sync_async()
        log.info("已开始后台时间核对（基准：%s）", clock.status()["mode_text"])

    services = {
        "backup": BackupService(config),
        "wechat": WeChatService(config),
        "knowledge": KnowledgeService(config),
        "messages": MessageStore(),
        "telegram": TelegramService(config),
    }
    services["wechat"].set_knowledge(services["knowledge"])
    scheduler = TaskScheduler(config)
    scheduler.start()

    win = MainWindow(config, services, scheduler)
    win.setWindowIcon(_make_icon())
    # 第二次双击启动时，由已有实例收到通知并把窗口显示出来
    if instance_server is not None:
        instance_server.activated.connect(win.show_and_raise)

    tray = QSystemTrayIcon(_make_icon())
    tray.setToolTip(f"yeccsh {__version__}")
    tray_menu = QMenu()
    show_action = tray_menu.addAction("显示主窗口")
    settings_action = tray_menu.addAction("设置")
    tray_menu.addSeparator()
    quit_action = tray_menu.addAction("退出")
    tray.setContextMenu(tray_menu)

    def show_window() -> None:
        win.show_and_raise()

    def open_settings() -> None:
        win.show_and_raise()
        win.open_settings("display")

    def quit_app() -> None:
        # 先停后台服务（微信轮询、Telegram 循环、定时任务），再退出
        shutdown_services(win, services, scheduler)
        tray.hide()
        app.quit()

    show_action.triggered.connect(show_window)
    settings_action.triggered.connect(open_settings)
    quit_action.triggered.connect(quit_app)
    tray.activated.connect(
        lambda reason: win.show_and_raise()
        if reason == QSystemTrayIcon.DoubleClick else None
    )

    win.tray = tray
    tray.show()

    if paths.storage_fallback():
        tray.showMessage("yeccsh 存储位置已调整", paths.storage_note(),
                         QSystemTrayIcon.Warning, 5000)

    activity.log_activity("system", "app", "启动 yeccsh")
    log.info("yeccsh 启动完成（版本 %s，存储根目录：%s）", __version__, paths.storage_root())
    win.show()

    # 启动时检查更新：默认关，只有在设置里填了 GitHub 仓库并勾选后才会联网
    update_cfg = config.section("update")
    update_repo = str(update_cfg.get("repo") or "").strip()
    if update_cfg.get("check_on_start") and update_repo:
        from yeccsh.services.update import UpdateChecker

        checker = UpdateChecker()
        checker.finished.connect(lambda result: _notify_update(result, tray))
        checker.check_async(__version__, update_repo)
        win._update_checker = checker       # 持有引用，别让 QObject 被回收

    # 托盘退出已清过一次；这里兜住其它退出路径（关机、外部 app.quit()），
    # shutdown_services 是幂等的，重复调用不会把服务停两遍
    app.aboutToQuit.connect(lambda: shutdown_services(win, services, scheduler))
    if instance_server is not None:
        app.aboutToQuit.connect(instance_server.close)
    return app.exec()


def _notify_update(result: dict, tray: QSystemTrayIcon) -> None:
    """启动检查的回调：有更新就弹托盘气泡，失败只记日志（不打扰用户）。"""
    if result.get("available"):
        tray.showMessage(
            "yeccsh 有新版本",
            f"发现 {result.get('latest')}（当前 {result.get('current')}）。"
            "可在 设置 → 显示设置 → 更新 里查看下载地址。",
            QSystemTrayIcon.Information, 8000,
        )
        log.info("发现新版本 %s（当前 %s）", result.get("latest"), result.get("current"))
    elif result.get("error"):
        log.warning("检查更新失败：%s", result["error"])


if __name__ == "__main__":
    sys.exit(main())
