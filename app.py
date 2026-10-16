"""yeccsh 应用入口：单实例 + 系统托盘 + 后台驻留。"""
from __future__ import annotations

import logging
import sys

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

from yeccsh import paths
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


def main() -> int:
    QApplication.setOrganizationName("yeccsh")
    QApplication.setApplicationName("yeccsh")
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    # 单实例：已有实例在跑就请它把窗口显示出来，然后本次退出
    from yeccsh.services.instance import acquire as acquire_instance

    instance_server = acquire_instance()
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
        instance_server.newConnection.connect(win.show_and_raise)

    tray = QSystemTrayIcon(_make_icon())
    tray.setToolTip("yeccsh")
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
        win.prepare_quit()
        tray.hide()
        scheduler.shutdown()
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
    log.info("yeccsh 启动完成（存储根目录：%s）", paths.storage_root())
    win.show()

    app.aboutToQuit.connect(scheduler.shutdown)
    if instance_server is not None:
        app.aboutToQuit.connect(instance_server.close)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
