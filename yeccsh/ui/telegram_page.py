"""Telegram 设置页：填凭据、登录、开关监听。

和微信那条路的区别写在界面上：这里走 Telegram 官方协议，不需要客户端窗口，
也不会因为客户端升级失效 —— 但首次要用 api_id/api_hash 登录一次。
"""
from __future__ import annotations

import logging
import threading

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ..config import Config
from ..services.telegram import PromptRequest, TelegramError

log = logging.getLogger(__name__)


class TelegramPage(QWidget):
    _prompt_request = Signal(object)
    _login_done = Signal(dict)
    _dialogs_done = Signal(dict)
    _logout_done = Signal(dict)
    _stop_done = Signal()

    def __init__(self, config: Config, service):
        super().__init__()
        self.config = config
        self.service = service
        self._busy = False
        # 由主窗口注入的「启动监听」动作；单独构造该页时没有，按未注入处理
        self._on_listen_action = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)

        intro = QLabel(
            "走 Telegram 官方协议（MTProto）：不依赖客户端窗口，客户端升级也不会失效。"
            "代价是首次要用 api_id/api_hash 登录一次（需要手机号收验证码）。"
        )
        intro.setWordWrap(True)
        intro.setObjectName("sectionTitle")
        layout.addWidget(intro)

        self.status_label = QLabel("")
        self.status_label.setObjectName("hint")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        cred_group = QGroupBox("登录凭据")
        form = QFormLayout(cred_group)
        self.api_id_edit = QLineEdit()
        self.api_id_edit.setPlaceholderText("在 my.telegram.org → API development tools 申请")
        self.api_hash_edit = QLineEdit()
        self.api_hash_edit.setPlaceholderText("与 api_id 一起给出的那串 hash")
        self.phone_edit = QLineEdit()
        self.phone_edit.setPlaceholderText("+8613800000000（首次登录用）")
        self.proxy_edit = QLineEdit()
        self.proxy_edit.setPlaceholderText("需要代理时填，例如 socks5://127.0.0.1:7897")
        form.addRow("api_id：", self.api_id_edit)
        form.addRow("api_hash：", self.api_hash_edit)
        form.addRow("手机号：", self.phone_edit)
        form.addRow("代理：", self.proxy_edit)
        btn_row = QHBoxLayout()
        self.save_btn = QPushButton("保存")
        self.login_btn = QPushButton("登录 Telegram")
        self.login_btn.setObjectName("primary")
        self.logout_btn = QPushButton("退出登录")
        btn_row.addWidget(self.save_btn)
        btn_row.addWidget(self.login_btn)
        btn_row.addWidget(self.logout_btn)
        btn_row.addStretch(1)
        form.addRow("", btn_row)
        layout.addWidget(cred_group)

        listen_group = QGroupBox("消息同步")
        listen_layout = QVBoxLayout(listen_group)
        self.enabled_cb = QCheckBox("启用 Telegram 消息同步（启动软件后自动连接）")
        listen_layout.addWidget(self.enabled_cb)
        row = QHBoxLayout()
        row.addWidget(QLabel("补同步最近消息："))
        self.history_spin = QSpinBox()
        self.history_spin.setRange(0, 1000)
        self.history_spin.setSuffix(" 条")
        self.history_spin.setButtonSymbols(QSpinBox.NoButtons)
        self.history_spin.setToolTip("启动监听时拉取每个会话最近的多少条历史消息，0 表示不补")
        row.addWidget(self.history_spin)
        row.addStretch(1)
        self.listen_btn = QPushButton("启动监听")
        self.list_btn = QPushButton("查看最近会话")
        row.addWidget(self.listen_btn)
        row.addWidget(self.list_btn)
        listen_layout.addLayout(row)

        self.dialog_list = QListWidget()
        self.dialog_list.setToolTip("这些是账号里最近的会话（只读，用于确认能看到哪些内容）")
        listen_layout.addWidget(self.dialog_list, 1)
        layout.addWidget(listen_group, 1)

        self.save_btn.clicked.connect(self._save_credentials)
        self.login_btn.clicked.connect(self._do_login)
        self.logout_btn.clicked.connect(self._do_logout)
        self.enabled_cb.toggled.connect(self._on_enabled)
        self.listen_btn.clicked.connect(self._toggle_listen)
        self.list_btn.clicked.connect(self._load_dialogs)
        self.history_spin.valueChanged.connect(self._on_history_limit)
        self._prompt_request.connect(self._on_prompt)
        self._login_done.connect(self._on_login_done)
        self._dialogs_done.connect(self._on_dialogs_done)
        self._logout_done.connect(self._on_logout_done)
        self._stop_done.connect(self._on_stop_done)

        self.load()

    # ---- 载入 / 保存 ----------------------------------------------------
    def load(self) -> None:
        section = self.config.section("telegram")
        self.api_id_edit.setText(str(section.get("api_id") or ""))
        self.api_hash_edit.setText(str(section.get("api_hash") or ""))
        self.phone_edit.setText(str(section.get("phone") or ""))
        self.proxy_edit.setText(str(section.get("proxy") or ""))
        self.enabled_cb.setChecked(bool(section.get("enabled", False)))
        try:
            limit = int(section.get("history_limit", 100))
        except (TypeError, ValueError):
            limit = 100
        self.history_spin.setValue(max(0, min(1000, limit)))
        self._refresh_status()

    def _refresh_status(self) -> None:
        status = self.service.status()
        icon = "✅" if status["authorized"] else "⚠️"
        text = f"{icon} {status['note']}"
        if status.get("last_message_at"):
            text += f"　·　最近消息 {status['last_message_at'].replace('T', ' ')}"
        if not status["installed"]:
            text += "　·　安装命令：pip install telethon python-socks"
        self.status_label.setText(text)
        busy = self._busy
        self.login_btn.setEnabled(not busy)
        self.logout_btn.setEnabled(status["has_session"] and not busy)
        self.listen_btn.setEnabled(status["authorized"] and not busy)
        self.listen_btn.setText("停止监听" if status["listening"] else "启动监听")
        self.list_btn.setEnabled(status["authorized"] and not busy)

    def _update(self, **kw) -> None:
        self.config.update_section("telegram", **kw)
        self.config.save()

    def _save_credentials(self) -> None:
        api_id = self.api_id_edit.text().strip()
        if api_id and not api_id.isdigit():
            QMessageBox.warning(self, "格式不对", "api_id 应该是纯数字。")
            return
        self._update(api_id=api_id,
                     api_hash=self.api_hash_edit.text().strip(),
                     phone=self.phone_edit.text().strip(),
                     proxy=self.proxy_edit.text().strip())
        self._refresh_status()
        self.set_status_hint("凭据已保存。")

    def set_status_hint(self, text: str) -> None:
        self.status_label.setText(text)

    def _on_enabled(self, checked: bool) -> None:
        self._update(enabled=checked)

    def _on_history_limit(self, value: int) -> None:
        self._update(history_limit=value)

    # ---- 登录 ----------------------------------------------------------
    def _do_login(self) -> None:
        if self._busy:
            return
        self._save_credentials()
        if not self.service.configured():
            QMessageBox.information(self, "还缺信息",
                                    "请先填写 api_id、api_hash 与手机号。\n"
                                    "（api_id/api_hash 在 my.telegram.org 免费申请）")
            return
        self._busy = True
        self._refresh_status()
        self.set_status_hint("正在连接 Telegram…如需验证码会弹窗提示。")
        QGuiApplication.setOverrideCursor(Qt.WaitCursor)
        # Qt 控件只能在界面线程读：手机号先取好，再交给后台线程
        phone = self.phone_edit.text().strip()
        threading.Thread(target=self._login_worker, args=(phone,),
                         name="tg-login", daemon=True).start()

    def _login_worker(self, phone: str) -> None:
        try:
            result = self.service.login(phone)
            self._login_done.emit({"ok": True, "note": result.get("note") or "登录成功",
                                   "user": result.get("user") or ""})
        except TelegramError as exc:
            self._login_done.emit({"ok": False, "error": str(exc)})
        except Exception as exc:
            log.exception("Telegram 登录异常")
            self._login_done.emit({"ok": False, "error": str(exc)})

    def _on_login_done(self, payload: dict) -> None:
        QGuiApplication.restoreOverrideCursor()
        self._busy = False
        self._refresh_status()
        if payload.get("ok"):
            user = payload.get("user") or ""
            self.set_status_hint(f"✅ 登录成功{('：' + user) if user else ''}")
            QMessageBox.information(self, "登录成功",
                                    f"已登录 Telegram{('：' + user) if user else ''}。\n"
                                    "现在可以点「启动监听」开始同步消息。")
        else:
            error = payload.get("error") or "未知错误"
            self.set_status_hint(f"⚠️ 登录失败：{error}")
            QMessageBox.warning(self, "登录失败", error)

    def _do_logout(self) -> None:
        if self._busy:
            return
        confirm = QMessageBox.question(
            self, "退出登录",
            "这会删除本地保存的 Telegram 登录凭据（不会影响你的账号）。\n是否继续？"
        )
        if confirm != QMessageBox.Yes:
            return
        # 断连最长 15 秒、吊销凭据最长约 13 秒：全都放到后台线程，
        # 否则最坏情况界面会白屏半分钟，用户以为软件挂了
        self._busy = True
        self.logout_btn.setEnabled(False)
        self.listen_btn.setEnabled(False)
        self.enabled_cb.setEnabled(False)
        self.set_status_hint("正在退出登录…（会先在后台断开连接并通知服务端）")
        threading.Thread(target=self._logout_worker, name="tg-logout",
                         daemon=True).start()

    def _logout_worker(self) -> None:
        """后台线程：断连 + 删凭据，结果一律回界面线程处理。"""
        payload: dict = {"ok": True}
        try:
            if self.service.listening():
                self.service.stop()
            self.service.forget_session()
        except TelegramError as exc:
            payload = {"ok": False, "error": str(exc)}
        except Exception as exc:
            log.exception("Telegram 退出登录异常")
            payload = {"ok": False, "error": ""}
        try:
            self._logout_done.emit(payload)
        except RuntimeError:
            # 设置窗口已经关掉：结果没地方显示，但后台清理已经做完了
            log.info("设置页已销毁，退出登录结果不再回传")

    def _on_logout_done(self, payload: dict) -> None:
        self._busy = False
        self.enabled_cb.setEnabled(True)
        self._refresh_status()
        if payload.get("ok"):
            # 凭据已删，顺手关掉自动同步：否则下次启动会对着空凭据反复重连
            if self.enabled_cb.isChecked():
                self.enabled_cb.setChecked(False)   # 触发 _on_enabled → 落盘
            else:
                self._update(enabled=False)
            self.set_status_hint("已删除本地登录凭据。")
            return
        # 失败也要把控件恢复成可用状态，绝不能永久禁用
        if payload.get("error"):
            note = f"退出登录失败：{payload['error']}"
        else:
            note = "退出登录失败：出现异常，详情见日志。"
        self.set_status_hint(f"⚠️ {note}")
        QMessageBox.warning(self, "退出登录失败", note)

    # ---- 监听 ----------------------------------------------------------
    def _toggle_listen(self) -> None:
        if self.service.listening():
            # stop() 可能等十几秒断连，放到后台线程，界面保持响应
            self._busy = True
            self.listen_btn.setEnabled(False)
            self.set_status_hint("正在停止 Telegram 监听…")
            threading.Thread(target=self._stop_worker, name="tg-stop",
                             daemon=True).start()
            return
        if self._on_listen_action is None:
            self.set_status_hint("请从主界面开关 Telegram 同步（或重启软件自动连接）。")
            return
        ok, note = self._on_listen_action()
        self.set_status_hint(note)
        self._refresh_status()

    def _stop_worker(self) -> None:
        try:
            self.service.stop()
        except Exception:
            log.exception("停止 Telegram 监听时出错")
        try:
            self._stop_done.emit()
        except RuntimeError:
            log.debug("设置页已销毁，停止监听结果不再回传")

    def _on_stop_done(self) -> None:
        self._busy = False
        self.listen_btn.setEnabled(True)
        self._refresh_status()
        self.set_status_hint("已停止 Telegram 监听。")

    def set_listen_action(self, action) -> None:
        """由主窗口注入：真正启动监听并接入消息管线，返回 (是否成功, 说明)。"""
        self._on_listen_action = action

    # ---- 会话列表 -------------------------------------------------------
    def _load_dialogs(self) -> None:
        if self._busy:
            return
        self._busy = True
        self._refresh_status()
        self.dialog_list.clear()
        self.dialog_list.addItem("正在读取最近会话…")
        threading.Thread(target=self._dialogs_worker, name="tg-dialogs", daemon=True).start()

    def _dialogs_worker(self) -> None:
        try:
            items = self.service.list_dialogs(limit=50)
            self._dialogs_done.emit({"ok": True, "items": items})
        except Exception as exc:
            self._dialogs_done.emit({"ok": False, "error": str(exc)})

    def _on_dialogs_done(self, payload: dict) -> None:
        self._busy = False
        self._refresh_status()
        self.dialog_list.clear()
        if not payload.get("ok"):
            self.dialog_list.addItem(f"读取失败：{payload.get('error')}")
            return
        items = payload.get("items") or []
        if not items:
            self.dialog_list.addItem("（没有会话）")
            return
        for item in items:
            kind = "群" if item.get("is_group") else ("私聊" if item.get("is_user") else "频道")
            unread = f"　未读 {item['unread']}" if item.get("unread") else ""
            self.dialog_list.addItem(QListWidgetItem(
                f"[{kind}] {item.get('name') or item.get('id')}{unread}"))

    # ---- 验证码输入（从 asyncio 线程转发到界面线程） ----------------------
    def _on_prompt(self, request: PromptRequest) -> None:
        if request.settled:
            return
        title = "Telegram 两步验证" if request.kind == "password" else "Telegram 登录验证码"
        echo = QLineEdit.Password if request.kind == "password" else QLineEdit.Normal
        from PySide6.QtWidgets import QInputDialog
        # 超时后主动关掉输入框，避免后台已超时、界面还挂着
        timer = QTimer(self)
        timer.setSingleShot(True)

        def close_prompt() -> None:
            widget = QApplication.activeModalWidget()
            if widget is not None:
                widget.reject()

        timer.timeout.connect(close_prompt)
        timer.start(int(max(1.0, float(request.timeout)) * 1000))
        try:
            text, ok = QInputDialog.getText(self, title, request.message, echo)
        finally:
            timer.stop()
        if ok and text.strip():
            request.answer(text.strip())
        else:
            request.cancel()
