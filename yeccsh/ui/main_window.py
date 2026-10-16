"""主窗口：顶部项目菜单栏 + 话题/知识库侧栏 + Agent 对话/工作记录区。"""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QSplitter,
    QSystemTrayIcon,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .. import paths
from ..config import Config
from ..services import activity, models as model_service, summarize
from ..services.backup import BackupService
from ..services.clock import clock, resync_system_time
from ..services.knowledge import KnowledgeService
from ..services.messages import MessageStore
from ..services.scheduler import TaskScheduler
from ..services.tools import ToolApproval, build_registry
from ..services.wechat import WeChatService
from .settings_dialog import SettingsDialog

log = logging.getLogger(__name__)

_FAILED_PREFIX = "[调用失败] "
# 单话题历史里每条消息最多带入模型的字符数，避免上下文爆炸
_HISTORY_ITEM_CHARS = 2000
_HISTORY_TOTAL_CHARS = 12000
# 工具调用过程记录的展示长度上限
_TOOL_SUMMARY_CHARS = 200


class MainWindow(QWidget):
    _chat_reply = Signal(str)
    _chat_delta = Signal(str)
    _wechat_event = Signal(dict)
    _telegram_event = Signal(dict)
    _wechat_detected = Signal(bool)
    _tool_event = Signal(dict)
    _confirm_request = Signal(object)
    _reindex_done = Signal(dict)

    def __init__(self, config: Config, services: dict, scheduler: TaskScheduler,
                 parent=None):
        super().__init__(parent)
        self.config = config
        self.backup: BackupService = services["backup"]
        self.wechat: WeChatService = services["wechat"]
        self.knowledge: KnowledgeService = services["knowledge"]
        self.messages: MessageStore = services["messages"]
        self.telegram = services["telegram"]
        self.scheduler = scheduler

        self._chat_busy = False
        self._stream_text: list[str] = []
        self._stream_session: str | None = None
        # 当前视图里是否已经渲染了本轮流式内容（切话题/重绘后必须复位）
        self._stream_rendered = False
        self._current_session_id: str | None = None

        self._quitting = False
        self._tray_notified = False
        self.tray: QSystemTrayIcon | None = None
        self._current_project_id: str | None = None
        self._project_buttons: dict[str, QToolButton] = {}
        self._last_wechat_error = ""
        # wxauto 的导入会初始化 UI Automation，可能耗时很久，所以放到后台线程
        self._wechat_detecting = False

        self.setWindowTitle("yeccsh")
        self.setObjectName("mainWindow")
        self.resize(1080, 700)

        self._chat_reply.connect(self._append_reply)
        self._chat_delta.connect(self._on_chat_delta)
        self._wechat_event.connect(self._on_wechat_event)
        self._telegram_event.connect(self._on_telegram_event)
        self._wechat_detected.connect(self._on_wechat_detected)
        self._tool_event.connect(self._on_tool_event)
        self._confirm_request.connect(self._handle_confirm)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        root.addWidget(self._build_top_bar())

        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.addWidget(self._build_sidebar())
        self.splitter.addWidget(self._build_content())
        self.splitter.setSizes([280, 800])
        root.addWidget(self.splitter, 1)

        self._group = QButtonGroup(self)
        self._group.setExclusive(True)

        self._clock_timer = QTimer(self)
        self._clock_timer.timeout.connect(self._update_clock)
        self._clock_timer.start(1000)
        self._update_clock()

        self._status_timer = QTimer(self)
        self._status_timer.timeout.connect(self._update_wechat_status)
        self._status_timer.timeout.connect(self._update_telegram_status)
        self._status_timer.start(5000)

        self._refresh_projects()
        self._refresh_model_label()
        self._reload_docs()
        self._init_wechat_async()
        self._update_wechat_status()
        self._maybe_announce_tools()
        # Telegram：验证码输入走界面线程，连接放到后台
        self.telegram.set_prompt_handler(self._handle_telegram_prompt)
        self._update_telegram_status()
        self._init_telegram_async()

        if config.load_error:
            self.set_hint(f"配置已重置：{config.load_error}")
        if self.knowledge.corrupt_backup:
            self.set_hint(f"知识库清单损坏，已留档并重建：{self.knowledge.corrupt_backup}")

    # ---------- 顶部菜单栏 ------------------------------------------------
    def _build_top_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("topBar")
        bar.setFixedHeight(48)
        h = QHBoxLayout(bar)
        h.setContentsMargins(12, 0, 12, 0)
        h.setSpacing(6)

        logo = QLabel("yeccsh")
        logo.setObjectName("logo")
        h.addWidget(logo)
        h.addSpacing(16)

        self.project_container = QWidget()
        self.project_layout = QHBoxLayout(self.project_container)
        self.project_layout.setContentsMargins(0, 0, 0, 0)
        self.project_layout.setSpacing(4)
        h.addWidget(self.project_container)

        self.add_project_btn = QToolButton()
        self.add_project_btn.setText("＋")
        self.add_project_btn.setToolTip("新建工作项目")
        h.addWidget(self.add_project_btn)

        h.addStretch(1)

        self.clock = QLabel()
        self.clock.setObjectName("clock")
        h.addWidget(self.clock)
        h.addSpacing(8)

        self.settings_btn = QToolButton()
        self.settings_btn.setText("⚙ 设置")
        self.settings_btn.setToolTip("设置")
        menu = QMenu(self.settings_btn)
        menu.addAction("显示设置", lambda: self.open_settings("display"))
        menu.addAction("数据设置", lambda: self.open_settings("data"))
        menu.addAction("模型设置", lambda: self.open_settings("models"))
        menu.addAction("Agent 工具", lambda: self.open_settings("tools"))
        menu.addAction("技能", lambda: self.open_settings("skills"))
        menu.addSeparator()
        menu.addAction("工作台", lambda: self.open_settings("status"))
        self.settings_btn.setMenu(menu)
        self.settings_btn.setPopupMode(QToolButton.InstantPopup)
        h.addWidget(self.settings_btn)

        self.add_project_btn.clicked.connect(self._add_project)
        return bar

    # ---------- 侧栏 ------------------------------------------------------
    def _build_sidebar(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(8, 8, 8, 8)
        v.setSpacing(6)

        head = QHBoxLayout()
        title = QLabel("话题")
        title.setObjectName("sectionTitle")
        new_btn = QPushButton("＋ 新建话题")
        new_btn.setObjectName("primary")
        head.addWidget(title)
        head.addStretch(1)
        head.addWidget(new_btn)
        v.addLayout(head)

        self.topic_list = QListWidget()
        self.topic_list.currentItemChanged.connect(self._on_topic_selected)
        self.topic_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.topic_list.customContextMenuRequested.connect(self._topic_context_menu)
        v.addWidget(self.topic_list)

        khead = QHBoxLayout()
        ktitle = QLabel("知识库")
        ktitle.setObjectName("sectionTitle")
        import_btn = QPushButton("导入文档")
        khead.addWidget(ktitle)
        khead.addStretch(1)
        khead.addWidget(import_btn)
        v.addLayout(khead)

        self.doc_list = QListWidget()
        self.doc_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.doc_list.customContextMenuRequested.connect(self._doc_context_menu)
        v.addWidget(self.doc_list)

        new_btn.clicked.connect(lambda: self._new_topic(self._current_project_id))
        import_btn.clicked.connect(self._import_doc)
        return w

    # ---------- 内容区 ----------------------------------------------------
    def _build_content(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(12, 12, 12, 12)
        v.setSpacing(8)

        self.topic_info_label = QLabel("当前话题：未选择")
        self.topic_info_label.setObjectName("sectionTitle")
        v.addWidget(self.topic_info_label)

        controls = QHBoxLayout()
        self.wechat_status_label = QLabel("微信监听未启动")
        self.wechat_status_label.setObjectName("sectionTitle")
        self.wechat_toggle_btn = QPushButton("启动微信监听")
        self.model_label = QLabel("模型：未配置")
        self.model_label.setObjectName("sectionTitle")
        controls.addWidget(self.wechat_status_label)
        controls.addWidget(self.wechat_toggle_btn)
        controls.addStretch(1)
        controls.addWidget(self.model_label)
        v.addLayout(controls)

        # Telegram 与微信同构：一行状态提示 + 一个开关按钮
        controls_tg = QHBoxLayout()
        self.telegram_status_label = QLabel("TG监听未启动")
        self.telegram_status_label.setObjectName("sectionTitle")
        self.telegram_toggle_btn = QPushButton("启动 TG 监听")
        controls_tg.addWidget(self.telegram_status_label)
        controls_tg.addWidget(self.telegram_toggle_btn)
        controls_tg.addStretch(1)
        v.addLayout(controls_tg)

        self.hint_label = QLabel("")
        self.hint_label.setObjectName("hint")
        self.hint_label.setWordWrap(True)
        v.addWidget(self.hint_label)

        self.chat_display = QTextEdit()
        self.chat_display.setReadOnly(True)
        self.chat_display.setPlaceholderText("Agent 对话区（接入模型后即可对话）")
        v.addWidget(self.chat_display, 1)

        input_row = QHBoxLayout()
        self.chat_input = QLineEdit()
        self.chat_input.setPlaceholderText("输入消息，回车发送（自动附带对话历史与知识库上下文）")
        self.send_btn = QPushButton("发送")
        self.send_btn.setObjectName("primary")
        input_row.addWidget(self.chat_input, 1)
        input_row.addWidget(self.send_btn)
        v.addLayout(input_row)

        self.send_btn.clicked.connect(self._send_chat)
        self.chat_input.returnPressed.connect(self._send_chat)
        self.wechat_toggle_btn.clicked.connect(self._toggle_wechat_listening)
        self.telegram_toggle_btn.clicked.connect(self._toggle_telegram_listening)
        return w

    def set_hint(self, text: str) -> None:
        self.hint_label.setText(text or "")

    # ---------- 项目菜单栏 ------------------------------------------------
    def _refresh_projects(self) -> None:
        while self.project_layout.count():
            item = self.project_layout.takeAt(0)
            widget = item.widget()
            if widget:
                widget.deleteLater()
        self._project_buttons.clear()

        projects = self.config.get_projects()
        if not projects:
            self._current_project_id = None
            self._reload_topics()
            return

        for p in projects:
            pid = p.get("id")
            btn = QToolButton()
            btn.setObjectName("projectTab")
            btn.setText(p.get("name", pid))
            btn.setCheckable(True)
            btn.setPopupMode(QToolButton.MenuButtonPopup)
            btn.setToolTip(f"项目：{p.get('name')}（点击切换，▾ 打开操作）")
            menu = QMenu(btn)
            menu.addAction("新建话题", lambda pid=pid: self._new_topic(pid))
            menu.addAction("生成本项目日志", lambda pid=pid: self._gen_project_log(pid))
            menu.addSeparator()
            menu.addAction("设置归类关键词", lambda pid=pid: self._edit_keywords(pid))
            menu.addAction("重命名", lambda pid=pid: self._rename_project(pid))
            menu.addAction("删除项目", lambda pid=pid: self._remove_project(pid))
            btn.setMenu(menu)
            self._group.addButton(btn)
            self._project_buttons[pid] = btn
            self.project_layout.addWidget(btn)
            btn.clicked.connect(lambda checked=False, pid=pid: self._switch_project(pid))

        if self._current_project_id not in self._project_buttons:
            self._current_project_id = projects[0].get("id")
            self._switch_project(self._current_project_id)
        else:
            # 只是刷新（重命名/改关键词等）：保留当前话题与对话区
            for p, b in self._project_buttons.items():
                b.setChecked(p == self._current_project_id)
            self._reload_topics()

    def _switch_project(self, pid: str | None) -> None:
        if not pid:
            return
        self._current_project_id = pid
        self._current_session_id = None
        self._stream_rendered = False
        self.chat_display.clear()
        for p, b in self._project_buttons.items():
            b.setChecked(p == pid)
        self._reload_topics()
        self._reload_docs()

    def _project(self, pid: str | None) -> dict | None:
        for p in self.config.get_projects():
            if p.get("id") == pid:
                return p
        return None

    def _project_name(self, pid: str | None) -> str:
        project = self._project(pid)
        return (project or {}).get("name") or pid or "—"

    def _add_project(self) -> None:
        name, ok = QInputDialog.getText(self, "新建工作项目", "项目名称：")
        if ok and name.strip():
            p = self.config.add_project(name.strip())
            self._current_project_id = p.get("id")
            self._refresh_projects()
            activity.log_activity(p.get("id"), "project", f"新建项目：{name.strip()}")

    def _rename_project(self, pid: str) -> None:
        old = self._project_name(pid)
        name, ok = QInputDialog.getText(self, "重命名项目", "新名称：", text=old)
        if ok and name.strip():
            self.config.rename_project(pid, name.strip())
            self._refresh_projects()  # 保留当前话题
            activity.log_activity(pid, "project", f"重命名项目：{old} -> {name.strip()}")

    def _edit_keywords(self, pid: str) -> None:
        project = self._project(pid)
        if project is None:
            return
        current = "，".join(project.get("keywords") or [])
        text, ok = QInputDialog.getText(
            self, "设置归类关键词",
            "微信联系人名称包含以下关键词时归入本项目（逗号分隔，留空则用项目名）：",
            text=current,
        )
        if not ok:
            return
        keywords = [k.strip() for k in text.replace(",", "，").split("，") if k.strip()]
        project["keywords"] = keywords
        self.config.save()
        activity.log_activity(pid, "project",
                              f"设置归类关键词：{('、'.join(keywords)) or '（空）'}")
        self.set_hint(f"「{project.get('name')}」归类关键词已更新。")

    def _remove_project(self, pid: str) -> None:
        if len(self.config.get_projects()) <= 1:
            QMessageBox.information(self, "无法删除", "至少保留一个工作项目。")
            return
        name = self._project_name(pid)
        confirm = QMessageBox.question(
            self, "删除项目",
            f"确定删除项目「{name}」？\n该项目的 {len(self.config.get_sessions(pid))} 个话题"
            "记录会保留，但不再在列表中显示。"
        )
        if confirm == QMessageBox.Yes:
            self.config.remove_project(pid)
            if self._current_project_id == pid:
                self._current_project_id = None
            self._refresh_projects()
            activity.log_activity("system", "project", f"删除项目：{name}")

    # ---------- 话题 ------------------------------------------------------
    def _new_topic(self, pid: str | None) -> None:
        pid = pid or self._current_project_id
        if not pid:
            return
        title = clock.now().strftime("%m-%d %H:%M")
        session = self.config.add_session(pid, title)
        activity.log_activity(pid, "topic", f"新建话题：{title}",
                              {"session_id": session.get("id")})
        if pid == self._current_project_id:
            self._reload_topics()
            self._select_topic(session.get("id"))

    def _reload_topics(self) -> None:
        selected = self._current_session_id
        self.topic_list.blockSignals(True)
        self.topic_list.clear()
        current_item = None
        pid = self._current_project_id
        if pid:
            project_name = self._project_name(pid)
            for s in self.config.get_sessions(pid):
                created = (s.get("created_at") or "")[:16].replace("T", " ")
                title = s.get("title", "未命名")
                count = self.messages.count(s.get("id") or "")
                suffix = f" · {count} 条" if count else ""
                item = QListWidgetItem(f"{project_name} · {title}{suffix}\n{created}")
                item.setData(Qt.UserRole, s.get("id"))
                self.topic_list.addItem(item)
                if s.get("id") == selected:
                    current_item = item
        self.topic_list.setCurrentItem(current_item)
        self.topic_list.blockSignals(False)

        if current_item is not None:
            return
        if selected is not None:
            # 之前选中的话题已不在本列表（被归类迁移或删除）：必须失效，否则消息会写进别的项目
            self._current_session_id = None
            self._stream_rendered = False
            self.chat_display.clear()
        self.topic_info_label.setText("当前话题：未选择")

    def _select_topic(self, session_id: str | None) -> None:
        if not session_id:
            return
        for i in range(self.topic_list.count()):
            item = self.topic_list.item(i)
            if item.data(Qt.UserRole) == session_id:
                self.topic_list.setCurrentItem(item)
                return
        self._current_session_id = session_id
        self._render_topic_messages()

    def _on_topic_selected(self, current: QListWidgetItem | None, previous) -> None:
        if not current:
            return
        first_line = current.text().split("\n", 1)[0]
        self.topic_info_label.setText(f"当前话题：{first_line}")
        self._current_session_id = current.data(Qt.UserRole)
        self._render_topic_messages()

    def _session_is_current(self, session_id: str | None) -> bool:
        if not session_id:
            return False
        session = self.config.find_session(session_id)
        return bool(session) and session.get("project_id") == self._current_project_id

    def _ensure_contact_topic(self, contact: str, project_id: str | None = None) -> str:
        pid = project_id or self._current_project_id or "default"
        for s in self.config.get_sessions(pid):
            if s.get("contact") == contact:
                return s["id"]

        existing = self.config.find_session_by_contact(contact)
        if existing:
            # 归类发生变化时迁移已有话题，避免重复建话题
            if existing.get("project_id") != pid:
                existing["project_id"] = pid
                self.config.save()
                activity.log_activity(pid, "topic", f"话题迁入本项目：{contact}",
                                      {"session_id": existing.get("id")})
                if pid == self._current_project_id:
                    self._reload_topics()
            return existing["id"]

        session = self.config.add_session(pid, contact, contact=contact)
        activity.log_activity(pid, "topic", f"新联系人自动建话题：{contact}",
                              {"session_id": session.get("id")})
        if pid == self._current_project_id:
            self._reload_topics()
            # 只在用户当前没在看任何话题时才自动切过去，避免打断
            if self._current_session_id is None:
                self._select_topic(session.get("id"))
        return session["id"]

    def _ensure_default_topic(self) -> str:
        if self._session_is_current(self._current_session_id):
            return self._current_session_id  # type: ignore[return-value]
        if self._current_session_id:
            log.debug("当前话题不属于本项目，改为新建 AI 助手话题")
            self._current_session_id = None
        pid = self._current_project_id or "default"
        session = self.config.add_session(pid, "AI 助手")
        self._reload_topics()
        self._select_topic(session.get("id"))
        return session["id"]

    def _confirm_destructive(self, title: str, message: str) -> bool:
        return QMessageBox.question(
            self, title, message,
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        ) == QMessageBox.Yes

    def _topic_context_menu(self, pos) -> None:
        item = self.topic_list.itemAt(pos)
        if not item:
            return
        menu = QMenu(self)
        clear_action = menu.addAction("清空对话记录")
        delete_action = menu.addAction("删除话题")
        chosen = menu.exec(self.topic_list.mapToGlobal(pos))
        if chosen == clear_action:
            self._clear_topic_messages(item)
        elif chosen == delete_action:
            self._delete_topic(item)

    def _clear_topic_messages(self, item) -> None:
        sid = item.data(Qt.UserRole)
        title = item.text().split("\n", 1)[0]
        count = self.messages.count(sid)
        if not self._confirm_destructive(
            "清空对话", f"确定清空话题「{title}」的 {count} 条消息记录？此操作不可恢复。"
        ):
            return
        removed = self.messages.clear(sid)
        if self._stream_session == sid:
            self._stream_session = None  # 正在生成的回复不再回填到这个话题
        if self._current_session_id == sid:
            self.chat_display.clear()
            self._stream_rendered = False
        self._reload_topics()
        activity.log_activity(self._current_project_id or "default", "topic",
                              f"清空话题记录：{title}（{removed} 条）")

    def _delete_topic(self, item) -> None:
        sid = item.data(Qt.UserRole)
        title = item.text().split("\n", 1)[0]
        count = self.messages.count(sid)
        if not self._confirm_destructive(
            "删除话题", f"确定删除话题「{title}」及其 {count} 条消息记录？"
        ):
            return
        if self._stream_session == sid:
            self._stream_session = None
        self.config.remove_session(sid)
        self.messages.drop(sid)
        if self._current_session_id == sid:
            self._current_session_id = None
            self._stream_rendered = False
            self.chat_display.clear()
        self._reload_topics()

    # ---------- 知识库 ----------------------------------------------------
    def _import_doc(self) -> None:
        if not self.knowledge.enabled():
            QMessageBox.information(self, "知识库已停用",
                                    "请先在 设置 → 技能 中启用「知识库」。")
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "导入文档到知识库", "",
            "文档 (*.pdf *.docx *.xlsx *.pptx *.txt *.md *.csv);;所有文件 (*.*)"
        )
        if not path:
            return
        try:
            entry = self.knowledge.add_document(path, self._current_project_id or "default")
        except Exception as exc:
            log.exception("导入文档失败：%s", path)
            QMessageBox.critical(self, "导入失败", str(exc))
            return
        self._reload_docs()
        if entry.get("indexed"):
            QMessageBox.information(
                self, "导入成功",
                f"已入库并建立正文索引：{entry['name']}（{entry.get('chars', 0)} 字）"
            )
        else:
            QMessageBox.information(
                self, "导入成功（未索引正文）",
                f"已入库：{entry['name']}\n{entry.get('index_note', '未建立正文索引')}\n"
                "该文档目前只能按文件名检索。"
            )

    def _reload_docs(self) -> None:
        self.doc_list.clear()
        for d in self.knowledge.list_documents():
            name = d.get("name", "?")
            if not d.get("indexed"):
                name += "（未索引）"
            item = QListWidgetItem(name)
            note = d.get("index_note") or f"{d.get('chars', 0)} 字，可检索正文"
            item.setToolTip(f"{d.get('path', '')}\n{note}")
            item.setData(Qt.UserRole, d.get("id"))
            self.doc_list.addItem(item)

    def _doc_context_menu(self, pos) -> None:
        item = self.doc_list.itemAt(pos)
        menu = QMenu(self)
        reindex_action = delete_action = None
        if item:
            reindex_action = menu.addAction("重新抽取正文")
            delete_action = menu.addAction("删除文档")
            menu.addSeparator()
        reindex_all_action = menu.addAction("重建全部未索引文档的正文")
        chosen = menu.exec(self.doc_list.mapToGlobal(pos))
        if not chosen:
            return
        if item and chosen == reindex_action:
            self._reindex_doc(item)
        elif item and chosen == delete_action:
            self._delete_doc(item)
        elif chosen == reindex_all_action:
            self._reindex_all()

    def _reindex_doc(self, item) -> None:
        doc_id = item.data(Qt.UserRole)
        ok = self.knowledge.reindex(doc_id)
        self._reload_docs()
        if ok:
            QMessageBox.information(self, "已重新索引", f"「{item.text()}」正文索引已更新。")
        else:
            QMessageBox.warning(self, "重新索引失败",
                                "未能抽取到正文，可能是扫描件或缺少解析库。")

    def _reindex_all(self) -> None:
        """批量重建索引：几百份 PDF 要跑几分钟，必须放后台线程。"""
        if getattr(self, "_reindexing", False):
            self.set_hint("正在重建索引，请稍候…")
            return
        self._reindexing = True
        self.set_hint("正在重建未索引文档的正文索引，期间可以继续用其它功能…")
        threading.Thread(target=self._reindex_all_worker, name="reindex",
                         daemon=True).start()

    def _reindex_all_worker(self) -> None:
        try:
            stats = self.knowledge.reindex_all()
        except Exception as exc:
            log.exception("批量重建索引失败")
            stats = {"total": 0, "done": 0, "failed": 0, "error": str(exc)}
        self._reindex_done.emit(stats)

    def _on_reindex_done(self, stats: dict) -> None:
        self._reindexing = False
        self._reload_docs()
        self.set_hint("")
        if stats.get("error"):
            QMessageBox.critical(self, "重建失败", stats["error"])
            return
        if not stats.get("total"):
            QMessageBox.information(self, "无需重建", "所有文档都已建立正文索引。")
            return
        QMessageBox.information(
            self, "重建完成",
            f"处理 {stats['total']} 份：成功 {stats['done']}，失败 {stats['failed']}。\n"
            "失败的通常是扫描版 PDF（图片型），只能按文件名检索。"
        )

    def _delete_doc(self, item) -> None:
        name = item.text()
        if not self._confirm_destructive("删除文档", f"确定删除知识库文档「{name}」？"):
            return
        doc_id = item.data(Qt.UserRole)
        self.knowledge.remove_document(doc_id)
        self._reload_docs()

    # ---------- 项目日志 --------------------------------------------------
    def _gen_project_log(self, pid: str) -> None:
        entries = [e for e in activity.read_activities() if e.get("project") == pid]
        tree = summarize.build_tree(entries, self.config.get_projects())
        md = summarize.render_markdown(tree, f"项目日志 · {self._project_name(pid)}",
                                       self.config.get_projects())
        out = paths.logs_dir() / "projects" / f"{pid}_{clock.now():%Y-%m-%d_%H%M%S}.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(md, encoding="utf-8")
        activity.log_activity(pid, "summary", f"生成项目日志：{out.name}")
        QMessageBox.information(self, "已生成", f"项目日志：\n{out}")

    # ---------- Agent 对话 -------------------------------------------------
    def _refresh_model_label(self) -> None:
        provider = model_service.active_provider(self.config)
        if provider is None:
            self.model_label.setText("模型：未配置")
            return
        cfg = provider.cfg
        name = cfg.get("name") or cfg.get("model") or "已配置"
        stream = " · 流式" if self.config.chat_stream() else ""
        tools = " · 工具" if self.config.section("tools").get("enabled", True) else ""
        self.model_label.setText(f"模型：{name}{stream}{tools}")

    def _history_messages(self, session_id: str, drop_last: bool = False) -> list[dict]:
        """把当前话题里与助手的往来整理成多轮对话上下文（带长度上限）。"""
        records = [r for r in self.messages.load(session_id)
                   if r.get("direction") in ("me", "assistant")]
        if drop_last and records:
            records = records[:-1]
        turns = self.config.chat_history_turns()
        if not turns:
            return []
        records = records[-turns * 2:]

        history: list[dict] = []
        budget = _HISTORY_TOTAL_CHARS
        for r in reversed(records):
            content = (r.get("content") or "").strip()
            if not content:
                continue
            if len(content) > _HISTORY_ITEM_CHARS:
                content = content[:_HISTORY_ITEM_CHARS] + "…（已截断）"
            if len(content) > budget:
                break
            budget -= len(content)
            role = "user" if r.get("direction") == "me" else "assistant"
            history.append({"role": role, "content": content})
        history.reverse()
        return history

    def _send_chat(self) -> None:
        if self._chat_busy:
            return
        text = self.chat_input.text().strip()
        if not text:
            return
        provider = model_service.active_provider(self.config)
        if provider is None:
            QMessageBox.information(self, "未配置模型",
                                    "请先在 设置 → 模型设置 中接入一个模型。")
            return

        self.chat_input.clear()
        self._chat_busy = True
        self.send_btn.setEnabled(False)
        self.model_label.setText("模型：生成中…")
        self.set_hint("")
        try:
            sid = self._ensure_default_topic()
            self._store_and_show(sid, {"direction": "me", "content": text, "type": "text"})
            self._stream_text = []
            self._stream_session = sid
            self._stream_rendered = False

            registry = build_registry(
                self.config, knowledge=self.knowledge, wechat=self.wechat,
                confirmer=self._confirm_tool_call,
            )
            # 知识库检索与历史组装都要读磁盘，交给工作线程做，避免卡住界面
            threading.Thread(
                target=self._run_chat,
                args=(provider, text, None, None, registry),
                name="chat", daemon=True,
            ).start()
        except Exception as exc:
            # 准备阶段失败（磁盘写不了、线程起不来等）：绝不能把发送按钮永久卡住
            log.exception("发送消息失败")
            self._chat_busy = False
            self.send_btn.setEnabled(True)
            self._refresh_model_label()
            self.set_hint(f"发送失败：{exc}")

    def _run_chat(self, provider, text: str, context: str | None = None,
                  history: list[dict] | None = None, registry=None) -> None:
        """后台线程入口。

        整体包在 try 里：无论哪一步出问题（组装上下文、取工具清单、调模型），
        都必须回一个信号，否则界面的发送按钮会永久卡在「生成中」。
        """
        try:
            final = self._compose_and_run(provider, text, context, history, registry)
        except Exception as exc:
            log.warning("模型调用失败：%s", exc)
            self._chat_reply.emit(f"{_FAILED_PREFIX}{exc}")
            return
        self._chat_reply.emit(final or "")

    def _compose_and_run(self, provider, text: str, context: str | None,
                         history: list[dict] | None, registry) -> str:
        """按需组装上下文，然后跑工具循环，返回要展示给用户的文本。"""
        session_id = self._stream_session or ""
        if context is None:
            context = ""
            if self.knowledge.enabled():
                try:
                    context = self._build_context(self.knowledge.search(text, limit=3))
                except Exception:
                    log.exception("知识库检索失败")
        if history is None:
            try:
                history = (self._history_messages(session_id, drop_last=True)
                           if session_id else [])
            except Exception:
                log.exception("读取对话历史失败")
                history = []

        messages: list[dict] = []
        if context:
            messages.append({
                "role": "system",
                "content": f"以下是与问题相关的知识库内容，请结合它回答：\n{context}",
            })
        messages.extend(history)
        messages.append({"role": "user", "content": text})

        tools = None
        rounds = 0
        if registry is not None and registry.tools_enabled() \
                and hasattr(provider, "chat_with_tools"):
            rounds = registry.max_rounds()
            if rounds > 0:  # 轮数上限为 0 表示「不允许调用工具」：连清单都不发
                tools = registry.specs()
                if tools:
                    messages.insert(0, {
                        "role": "system",
                        "content": (
                            "你可以调用工具来查看用户的本地文件、知识库与活动记录。"
                            "需要事实依据时先调用工具，不要凭空猜测；"
                            "有副作用的操作需要用户确认，被拒绝时应如实说明。"
                        ),
                    })
        if not tools:
            tools = None
            rounds = 0

        stream_cb = self._chat_delta.emit if self.config.chat_stream() else None
        return self._tool_loop(provider, messages, tools, rounds, registry, stream_cb)

    def _tool_loop(self, provider, messages: list[dict], tools, rounds: int,
                   registry, stream_cb, output_budget: int = 24000) -> str:
        """多轮工具调用循环，返回要展示给用户的文本。

        - 配额用尽的那一轮**不再执行工具**，免得用户白白确认一堆操作；
        - 相同的 (工具, 参数) 只执行一次，重复调用直接复用结果；
        - 工具输出有总预算，防止上下文与费用线性膨胀。
        """
        memo: dict[str, tuple[bool, str]] = {}
        budget = output_budget
        limit_note = "（工具调用轮数已达上限，先把目前的结果给你；可以继续追问。）"

        for round_index in range(rounds + 1):
            last_round = round_index >= rounds
            result = provider.chat_with_tools(messages, on_delta=stream_cb, tools=tools)
            if not result.tool_calls:
                return result.content
            if last_round:
                text = (result.content or "").strip()
                return f"{text}\n{limit_note}" if text else limit_note

            messages.append(result.assistant_message())
            if result.content.strip():
                self._tool_event.emit({"phase": "note", "text": result.content})
            for call in result.tool_calls:
                key = f"{call.name}:{json.dumps(call.arguments, ensure_ascii=False, sort_keys=True)}"
                if key in memo:
                    _, output = memo[key]
                    output = "（同一调用本轮已执行过，复用结果）\n" + output
                else:
                    self._tool_event.emit({"phase": "start", "name": call.name,
                                           "args": call.arguments})
                    ok, output = registry.call(call.name, call.arguments)
                    self._tool_event.emit({"phase": "done", "name": call.name,
                                           "ok": ok, "output": output})
                    memo[key] = (ok, output)
                if len(output) > budget:
                    output = output[:max(0, budget)] + "…（工具输出预算已用尽）"
                    budget = 0
                else:
                    budget -= len(output)
                messages.append(result.tool_message(call.id, output))
        return limit_note

    def _on_chat_delta(self, chunk: str) -> None:
        self._stream_text.append(chunk)
        if self._current_session_id != self._stream_session:
            return
        if not self._stream_rendered:
            self._stream_rendered = True
            self.chat_display.moveCursor(QTextCursor.End)
            self.chat_display.insertHtml("<p><b>助手</b></p>")
        self.chat_display.moveCursor(QTextCursor.End)
        self.chat_display.insertPlainText(chunk)
        self._scroll_to_end()

    # ---------- 工具调用 --------------------------------------------------
    def _confirm_tool_call(self, name: str, args: dict, summary: str) -> bool:
        """在后台线程里被调用：把确认请求丢到界面线程，等用户决定。"""
        request = ToolApproval(name, args, summary)
        try:
            self._confirm_request.emit(request)
        except RuntimeError:
            log.warning("窗口已销毁，无法确认 %s", name)
            return False
        if not request.wait():
            request.mark_timeout()
            log.warning("等待用户确认超时，按拒绝处理：%s", name)
            return False
        if request.timed_out:
            log.info("确认已被界面超时关闭：%s", name)
            return False
        return request.approved

    def _handle_confirm(self, request: ToolApproval) -> None:
        if request.settled:
            return  # 过期请求（后台线程已经放弃等待）不再弹框
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle("Agent 要执行有副作用的操作")
        box.setText(request.summary)
        box.setInformativeText(
            f"是否允许本次执行？（{int(request.timeout)} 秒内未响应会自动按拒绝处理）"
        )
        box.setDetailedText(json.dumps(request.args, ensure_ascii=False, indent=2))
        box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        box.setDefaultButton(QMessageBox.No)
        # 超时由界面线程主动关框：否则后台线程早已放弃，对话框却一直挂着，
        # 用户后来点「是」也不会生效
        timer = QTimer(box)
        timer.setSingleShot(True)
        timer.timeout.connect(box.reject)
        timer.start(int(request.timeout * 1000))
        try:
            result = box.exec()
        finally:
            timer.stop()
        if not request.decide(result == QMessageBox.Yes):
            log.info("确认结果已过期（后台线程已按超时处理）：%s", request.name)

    def _on_tool_event(self, event: dict) -> None:
        phase = event.get("phase")
        sid = self._stream_session
        if not sid:
            return
        if phase == "note":
            self._on_tool_note(sid, event.get("text") or "")
            return
        if phase == "start":
            args = event.get("args") or {}
            detail = self._describe_tool_args(args)
            text = f"🔧 调用 {event.get('name')}{detail}"
        elif phase == "done":
            marker = "✓" if event.get("ok") else "✗"
            output = " ".join(str(event.get("output") or "").split())
            if len(output) > _TOOL_SUMMARY_CHARS:
                output = output[:_TOOL_SUMMARY_CHARS] + "…"
            text = f"{marker} {event.get('name')}：{output}"
        else:  # note：模型在调用工具前说的话（见下方单独处理）
            return
        self._store_and_show(sid, {"direction": "tool", "content": text})
        # 工具过程之后模型的输出另起一段，避免与工具前的文字粘在一起
        self._stream_rendered = False

    def _on_tool_note(self, sid: str, text: str) -> None:
        """模型在调用工具前说的话：补一条记录，保证切话题/重启后还在。"""
        content = " ".join(str(text or "").split())
        if not content:
            return
        # 流式模式且当前正显示这个话题时，内容已经逐字出现过了，只落盘不重复渲染
        show = not (self._stream_rendered and self._current_session_id == sid)
        self._store_and_show(sid, {"direction": "assistant", "content": content},
                             render=show)
        self._stream_rendered = False

    @staticmethod
    def _describe_tool_args(args: dict) -> str:
        if not isinstance(args, dict):
            return ""
        for key in ("path", "query", "command", "contact"):
            if args.get(key):
                value = " ".join(str(args[key]).split())
                if len(value) > 80:
                    value = value[:80] + "…"
                return f"（{key}={value}）"
        if not args:
            return ""
        brief = json.dumps(args, ensure_ascii=False)
        return f"（{brief[:80]}）" if brief else ""

    def _append_reply(self, reply: str) -> None:
        try:
            self._finish_reply(reply)
        except Exception:
            log.exception("渲染模型回复失败")
        finally:
            self._stream_text = []
            self._stream_session = None
            self._stream_rendered = False
            self._chat_busy = False
            self.send_btn.setEnabled(True)
            self._refresh_model_label()
            self._reload_topics()

    def _finish_reply(self, reply: str) -> None:
        sid = self._stream_session
        failed = reply.startswith(_FAILED_PREFIX)
        streamed = "".join(self._stream_text)

        if failed:
            reply = reply[len(_FAILED_PREFIX):]
            if streamed:
                self._save_reply(sid, streamed)
                self._save_reply(sid, f"[生成中断] {reply}")
            else:
                self._save_reply(sid, f"[调用失败] {reply}")
            self.set_hint(f"模型调用失败：{reply}")
            return

        final = reply or streamed
        if not final.strip():
            # 流式解析过但一个字都没有：必须让用户看见，而不是「点了发送没反应」
            self._save_reply(sid, "[模型返回为空] 请检查模型配置或稍后重试。")
            self.set_hint("模型返回了空内容。")
            return
        self._save_reply(sid, final)

    def _save_reply(self, session_id: str | None, content: str) -> None:
        """助手回复落盘并（按需要）渲染。话题已被删除时丢弃并提示。"""
        if not session_id or not self.config.find_session(session_id):
            log.info("话题已不存在，丢弃本次回复")
            self.set_hint("该话题已被删除，本次回复未保存。")
            return
        streamed = "".join(self._stream_text)
        # 只有内容确实等于界面上已渲染的流式文本时才跳过渲染；
        # 否则「轮数已达上限」这类本地生成的收尾文案会被静默吞掉，用户什么都看不到
        already_shown = (self._stream_rendered
                         and self._current_session_id == session_id
                         and content == streamed)
        if already_shown:
            record = self.messages.append(session_id, {"direction": "assistant",
                                                      "content": content})
        else:
            record = self._store_and_show(session_id, {"direction": "assistant",
                                                       "content": content})
        if record.get("_unsaved"):
            self.set_hint(f"消息未能写入磁盘：{self.messages.last_error}")

    def _store_and_show(self, session_id: str, msg: dict, render: bool | None = None) -> dict:
        record = self.messages.append(session_id, msg)
        if render is None:
            render = session_id == self._current_session_id
        if render:
            self._append_message_html(record)
            self._scroll_to_end()
        if record.get("_unsaved"):
            self.set_hint(f"消息未能写入磁盘：{self.messages.last_error}")
        return record

    def _render_topic_messages(self) -> None:
        self.chat_display.clear()
        self._stream_rendered = False  # 重绘后必须复位，否则回复会因「已渲染」被跳过
        sid = self._current_session_id or ""
        for m in self.messages.load(sid):
            self._append_message_html(m)
        self._scroll_to_end()

    def _append_message_html(self, m: dict) -> None:
        from html import escape
        from pathlib import Path as _Path

        direction = m.get("direction")
        name = m.get("sender") or m.get("name") or ""
        content = m.get("content") or ""
        img = m.get("img")
        ts = (m.get("ts") or "")[11:16]
        prefix = f'<span style="color:#888">{ts}</span> ' if ts else ""

        if direction == "tool":
            html = f'<p><span style="color:#8A8A8A">{prefix}{escape(content)}</span></p>'
            self.chat_display.moveCursor(QTextCursor.End)
            self.chat_display.insertHtml(html)
            self.chat_display.insertPlainText("\n")
            return

        if direction == "out":
            head = f"{prefix}<b>我 → {escape(name)}</b>"
        elif direction == "me":
            head = f"{prefix}<b>我</b>"
        elif direction == "assistant":
            head = f"{prefix}<b>助手</b>"
        else:
            head = f"{prefix}<b>{escape(name)}</b>"
        html = f"<p>{head}</p>"
        if img:
            src = _Path(img).as_posix()
            html += f'<p><img src="file:///{src}" width="260" /></p>'
        if content:
            html += f"<p>{escape(content)}</p>"
        self.chat_display.moveCursor(QTextCursor.End)
        self.chat_display.insertHtml(html)
        self.chat_display.insertPlainText("\n")

    def _scroll_to_end(self) -> None:
        self.chat_display.moveCursor(QTextCursor.End)

    @staticmethod
    def _build_context(results: list[dict]) -> str:
        if not results:
            return ""
        parts = []
        for r in results:
            snippet = (r.get("snippet") or "").strip()
            title = r.get("name", "?")
            if snippet:
                parts.append(f"《{title}》：{snippet}")
            else:
                parts.append(f"《{title}》（仅文件名匹配，无正文片段）")
        return "\n".join(parts)

    # ---------- 工具权限告知 ----------------------------------------------
    def _maybe_announce_tools(self) -> None:
        """首次启用工具时明确告知权限范围，避免用户不知情地让模型读到文件。"""
        from pathlib import Path

        section = self.config.section("tools")
        if not section.get("enabled", True) or section.get("notice_shown"):
            return
        workdir = section.get("workdir") or str(Path.home())
        readable = [k for k in ("list_dir", "read_file", "search_knowledge",
                                "list_projects", "recent_activity")
                    if section.get(k, True)]
        writable = [k for k in ("write_file", "run_command", "send_wechat_message")
                    if section.get(k, False)]
        text = (f"Agent 工具已启用：模型可调用 {'、'.join(readable)}；"
                f"文件范围限于 {workdir}。")
        if writable:
            text += f" 另已开启需逐次确认的工具：{'、'.join(writable)}。"
        text += " 可在 设置 → Agent 工具 中调整。"
        log.info("%s", text)
        self.set_hint(text)
        self.config.update_section("tools", notice_shown=True)
        self.config.save()

    # ---------- Telegram（走官方协议，不依赖客户端窗口） ------------------
    def _init_telegram_async(self) -> None:
        """启动时若已启用就在后台连接；凭据/网络问题只提示，不阻塞启动。"""
        if not (self.telegram.enabled() and self.telegram.configured()):
            return
        self.set_hint("正在连接 Telegram…")
        threading.Thread(target=self._telegram_init_worker, name="tg-init",
                         daemon=True).start()

    def _telegram_init_worker(self) -> None:
        result = self.telegram.check_login()
        payload = {"_control": "init"}
        payload.update(result)
        self._telegram_event.emit(payload)

    def start_telegram_sync(self) -> tuple[bool, str]:
        """供设置页调用：立刻开始监听并接入消息管线。"""
        if self.telegram.listening():
            return True, "已经在监听中"
        try:
            self.telegram.start_listening(self._telegram_event.emit)
        except Exception as exc:
            log.warning("启动 Telegram 监听失败：%s", exc)
            return False, str(exc)
        self.config.update_section("telegram", enabled=True)
        self.config.save()
        self.set_hint("Telegram 监听已启动，新消息会进入对应话题。")
        return True, "已开始监听，新消息会自动进入对应话题。"

    def _handle_telegram_prompt(self, request) -> None:
        """从 asyncio 线程被调用：把「要验证码」的请求转到界面线程。"""
        self._telegram_event.emit({"_control": "prompt", "request": request})

    def _prompt_telegram(self, request) -> None:
        """界面线程：弹输入框收集验证码 / 两步验证密码。"""
        if request is None or request.settled:
            return
        is_password = request.kind == "password"
        title = "Telegram 两步验证" if is_password else "Telegram 登录验证码"
        mode = QLineEdit.Password if is_password else QLineEdit.Normal
        text, ok = QInputDialog.getText(self, title, request.message, mode)
        if ok and text.strip():
            request.answer(text.strip())
        else:
            request.cancel()

    def _on_telegram_event(self, msg: dict) -> None:
        control = msg.get("_control")
        if control == "prompt":
            self._prompt_telegram(msg.get("request"))
            return
        if control == "init":
            if msg.get("ok"):
                self.set_hint(f"Telegram 已连接：{msg.get('user') or ''}")
                ok, note = self.start_telegram_sync()
                if not ok:
                    self.set_hint(f"Telegram 已连接，但监听未启动：{note}")
            elif self.config.section("telegram").get("enabled"):
                note = msg.get("note") or "需要登录"
                self.set_hint(f"Telegram 未连接：{note}（可在 设置 → Telegram 里登录）")
            return

        contact = msg.get("chat") or msg.get("sender") or "Telegram"
        content = msg.get("content") or ""
        project_id = self._project_for_contact(contact)
        sid = self._ensure_contact_topic(contact, project_id)
        self._store_and_show(sid, {
            "direction": msg.get("direction", "in"),
            "sender": msg.get("sender") or contact,
            "content": content,
            "type": msg.get("type") or "text",
            "img": msg.get("img"),
            "chat": msg.get("chat"),
            "ts": msg.get("ts"),
        })
        self._reload_topics()
        label = f"我 → {contact}" if msg.get("direction") == "out" else contact
        if project_id != self._current_project_id:
            self.set_hint(
                f"Telegram 新消息：{label}（已归入项目「{self._project_name(project_id)}」）"
            )
        self._log_external("telegram", project_id, label, content)

    def _log_external(self, source: str, project_id: str, label: str, content: str) -> None:
        """把外部消息摘要写进活动日志（受隐私开关控制）。"""
        if self.config.log_message_content():
            activity.log_activity(project_id, source, f"{label}: {content}")
        else:
            activity.log_activity(project_id, source,
                                  f"{label}:（正文未记录，共 {len(content)} 字）")

    # ---------- 微信监听 --------------------------------------------------
    def _init_wechat_async(self) -> None:
        """wxauto 的导入会初始化 UIA，可能耗时很久甚至卡住，所以一律放后台线程。"""
        if self.wechat.installed_checked():
            return
        self._wechat_detecting = True
        self.wechat_status_label.setText("微信监听：检测中…")
        self.wechat_toggle_btn.setEnabled(False)
        threading.Thread(target=self._wechat_init_worker, name="wx-init",
                         daemon=True).start()
        QTimer.singleShot(30_000, self._on_wechat_detect_timeout)

    def _wechat_init_worker(self) -> None:
        try:
            installed = self.wechat.installed()
            if installed and self.wechat.enabled():
                self.wechat.set_knowledge(self.knowledge)
                self.wechat.start_listening(self._wechat_event.emit)
        except Exception as exc:
            log.warning("微信初始化失败：%s", exc)
        finally:
            try:
                self._wechat_detected.emit(self.wechat.installed())
            except RuntimeError:
                # 窗口已销毁（用户在探测期间退出了应用），不必回传状态
                log.debug("微信探测结束时窗口已销毁，跳过状态回传")

    def _on_wechat_detected(self, installed: bool) -> None:
        self._wechat_detecting = False
        if not installed:
            self.set_hint("未检测到 wxauto：安装后点「重新检测 wxauto」即可，不必重启。")
        elif self.wechat.listening:
            self.set_hint("微信监听运行中。")
        elif self.wechat.enabled():
            note = self.wechat.status().get("note") or "微信未登录"
            self.set_hint(f"微信监听未启动：{note}")
        self._update_wechat_status()

    def _on_wechat_detect_timeout(self) -> None:
        """后台线程迟迟没返回时给用户一个说法，别让按钮一直禁用。"""
        if not self._wechat_detecting:
            return
        self._wechat_detecting = False
        log.warning("wxauto 检测超过 30 秒仍未返回")
        self.set_hint("wxauto 检测超时（首次加载可能较慢，或被安全软件拦截）。"
                      "可稍后点「重新检测 wxauto」。")
        self._update_wechat_status()

    def _toggle_wechat_listening(self) -> None:
        if self._wechat_detecting:
            self.set_hint("正在检测 wxauto，请稍候再点击。")
            return
        if not self.wechat.installed():
            # 允许装完 wxauto 后不必重启
            if self.wechat.recheck_installed():
                self._update_wechat_status()
                self.set_hint("已检测到 wxauto，可以启动微信监听了。")
                return
            QMessageBox.information(
                self, "微信未接入",
                "未检测到 wxauto 模块。\n\n请先执行：\n"
                "  pip install wxauto4\n（或 Plus 版 wxautox4）\n"
                "然后登录微信 PC 版并回到这里点击「启动微信监听」。"
            )
            return
        if self.wechat.listening:
            self.wechat.stop_listening()
            self.config.update_section("wechat", enabled=False)
            self.config.set_skill_enabled("wechat", False)
        else:
            if not self.apply_wechat_skill(True):
                return
        self._update_wechat_status()

    def apply_wechat_skill(self, enabled: bool) -> bool:
        """设置页切换「微信消息接入」时调用：立即启动/停止监听，返回是否成功。"""
        if enabled:
            if not self.wechat.installed() and not self.wechat.recheck_installed():
                QMessageBox.information(
                    self, "微信未接入",
                    "未检测到 wxauto 模块。请先执行 pip install wxauto4"
                    "（或 wxautox4），并登录微信 PC 版。"
                )
                return False
            try:
                self.wechat.set_knowledge(self.knowledge)
                if not self.wechat.start_listening(self._wechat_event.emit):
                    raise RuntimeError(self.wechat.status().get("last_error")
                                       or "启动监听失败")
                self.config.update_section("wechat", enabled=True)
                self.config.set_skill_enabled("wechat", True)
            except Exception as exc:
                log.warning("启动微信监听失败：%s", exc)
                QMessageBox.warning(self, "微信启动失败", str(exc))
                return False
        elif self.wechat.listening:
            self.wechat.stop_listening()
            self.config.update_section("wechat", enabled=False)
            self.config.set_skill_enabled("wechat", False)
        self._update_wechat_status()
        return True

    def _check_clock_status(self) -> None:
        """启动核对完成后：必要时校正系统时钟；改不动就用网络时间兜底。"""
        if getattr(self, "_clock_checked", False):
            return
        status = clock.status()
        if not status["synced"] and not status["error"]:
            return  # 还在后台核对
        self._clock_checked = True

        offset = status["offset"]
        threshold = self._clock_threshold()
        if abs(offset) < threshold:
            log.info("时间偏差在阈值内：%s", status["offset_text"])
            return

        section = self.config.section("clock")
        text = f"时间校准：{status['offset_text']}"
        if clock.mode() == "network":
            text += "；当前使用网络时间偏移（可在 设置 → 数据设置 → 时间校准 改回跟随系统时间）"
        elif section.get("fix_system_time", True):
            ok, message = resync_system_time()
            if ok:
                clock.reset()  # 系统时钟已校正：软件直接跟随系统时间
                text += f"；已校正系统时钟（{message}）"
                log.info("系统时钟已校正：%s", message)
            else:
                # 改不动系统时钟也不能让日期记错：本次会话退回网络时间
                clock.set_mode("network")
                text += (f"；校正系统时钟失败（{message}），"
                         "本次会话改用网络时间记录，以免日期出错")
                log.warning("系统时钟校正失败，已退回网络时间：%s", message)
        else:
            clock.set_mode("network")
            text += "；未开启自动校正，本次会话改用网络时间记录"

        self.set_hint(text)
        log.warning("%s", text)

    def _clock_threshold(self) -> float:
        try:
            return float(self.config.section("clock").get("notice_threshold", 60))
        except (TypeError, ValueError):
            return 60.0

    def _update_wechat_status(self) -> None:
        self._check_clock_status()
        if self._wechat_detecting:
            self.wechat_status_label.setText("微信监听检测中…")
            self.wechat_toggle_btn.setEnabled(False)
            self.wechat_toggle_btn.setText("启动微信监听")
            return
        st = self.wechat.status()
        if not st.get("installed"):
            self.wechat_status_label.setText("微信监听未安装 wxauto")
            self.wechat_toggle_btn.setEnabled(True)
            self.wechat_toggle_btn.setText("重新检测 wxauto")
            return
        self.wechat_toggle_btn.setEnabled(True)
        if self.wechat.listening:
            if st.get("last_error"):
                self.wechat_status_label.setText("微信监听异常")
                if st["last_error"] != self._last_wechat_error:
                    # 只在错误变化时提示一次，避免每 5 秒刷掉别的提示
                    self._last_wechat_error = st["last_error"]
                    self.set_hint(st["last_error"])
            else:
                self._last_wechat_error = ""
                last = (st.get("last_message_at") or "")[11:19]
                extra = f"（最近消息 {last}）" if last else ""
                self.wechat_status_label.setText(f"微信监听运行中{extra}")
            self.wechat_toggle_btn.setText("停止微信监听")
        else:
            self.wechat_status_label.setText("微信监听未启动")
            self.wechat_toggle_btn.setText("启动微信监听")

    def _update_telegram_status(self) -> None:
        """Telegram 那一行的状态提示：随监听状态动态变化。"""
        status = self.telegram.status()
        label = self.telegram_status_label
        btn = self.telegram_toggle_btn
        if not status["installed"]:
            label.setText("TG监听未安装 telethon")
            btn.setText("启动 TG 监听")
            btn.setEnabled(True)
            return
        if status.get("last_error"):
            label.setText("TG监听异常")
        elif self.telegram.listening():
            last = (status.get("last_message_at") or "")[11:19]
            label.setText(f"TG监听运行中{('（最近消息 ' + last + '）') if last else ''}")
        elif not status["authorized"]:
            label.setText("TG监听未登录")
        else:
            label.setText("TG监听未启动")
        btn.setText("停止 TG 监听" if self.telegram.listening() else "启动 TG 监听")
        btn.setEnabled(True)

    def _toggle_telegram_listening(self) -> None:
        """主界面那一行按钮：启动 / 停止 Telegram 监听。"""
        if self.telegram.listening():
            self.telegram.stop()
            self.config.update_section("telegram", enabled=False)
            self.config.save()
            self.set_hint("已停止 Telegram 监听。")
            self._update_telegram_status()
            return
        if not self.telegram.installed():
            QMessageBox.information(self, "未安装 telethon",
                                    "请先执行：pip install telethon pysocks")
            return
        if not self.telegram.configured():
            QMessageBox.information(
                self, "尚未配置 Telegram",
                "请先在 设置 → Telegram 里填写 api_id / api_hash / 手机号，"
                "并点「登录 Telegram」。"
            )
            return
        if not (self.telegram.authorized() or self.telegram.has_session()):
            QMessageBox.information(self, "尚未登录 Telegram",
                                    "请先在 设置 → Telegram 里点「登录 Telegram」。")
            return
        ok, note = self.start_telegram_sync()
        self.set_hint(note if ok else f"Telegram 监听启动失败：{note}")
        self._update_telegram_status()

    def _on_wechat_event(self, msg: dict) -> None:
        direction = msg.get("direction", "in")
        chat = msg.get("chat") or ""
        content = msg.get("content") or ""
        mtype = msg.get("type") or "text"
        img = msg.get("img")  # 图片已在监听线程下载完成

        if direction == "out":
            contact = chat or msg.get("sender") or "微信"
        else:
            contact = msg.get("sender") or chat or "微信"

        project_id = self._project_for_contact(contact)
        sid = self._ensure_contact_topic(contact, project_id)
        self._store_and_show(sid, {
            "direction": direction, "sender": contact, "content": content,
            "type": mtype, "img": img, "chat": chat,
        })
        self._reload_topics()

        label = f"我 → {contact}" if direction == "out" else contact
        if project_id != self._current_project_id:
            self.set_hint(
                f"新消息：{label}（已归入项目「{self._project_name(project_id)}」）"
            )
        self._log_external("wechat", project_id, label, content)

    def _project_for_contact(self, contact: str) -> str:
        """按项目关键词把联系人/会话名归类到项目（微信、Telegram 共用）。

        与 WeChatService.project_for_contact 同一套规则：项目关键词（没设置时用项目名）
        命中联系人名就归入该项目，都不命中则归入 default。
        """
        if not contact:
            return "default"
        for project in self.config.get_projects() or []:
            keywords = project.get("keywords") or [project.get("name", "")]
            if any(k and k in contact for k in keywords):
                return project.get("id") or "default"
        return "default"

    def _log_wechat(self, project_id: str, label: str, content: str) -> None:
        """兼容入口：等价于 _log_external("wechat", ...)。"""
        self._log_external("wechat", project_id, label, content)

    # ---------- 时钟 ------------------------------------------------------
    def _update_clock(self) -> None:
        self.clock.setText(clock.now().strftime("%Y-%m-%d %H:%M:%S"))

    # ---------- 设置 ------------------------------------------------------
    def open_settings(self, page: str = "display") -> None:
        dlg = SettingsDialog(
            self.config, self.backup, QApplication.instance(), self, page=page,
            wechat=self.wechat, knowledge=self.knowledge,
            scheduler=self.scheduler, messages=self.messages,
            current_project=self._project_name(self._current_project_id),
            wechat_switch=self.apply_wechat_skill,
            telegram=self.telegram, telegram_listen=self.start_telegram_sync,
        )
        dlg.exec()
        # 设置里可能恢复了备份、改了技能或删了模型：整体刷新一次
        if dlg.data_changed:
            self.messages.reload()
            self._current_session_id = None
            self._stream_rendered = False
            self.chat_display.clear()
            self.set_hint("已从备份恢复数据，界面已刷新。")
        self._refresh_projects()
        self._reload_topics()
        self._reload_docs()
        self._refresh_model_label()
        self._update_wechat_status()
        if dlg.data_changed:
            self._render_topic_messages()

    # ---------- 窗口 / 托盘 -----------------------------------------------
    def closeEvent(self, event) -> None:
        if self._quitting:
            event.accept()
            return
        event.ignore()
        self.hide()
        if self.tray is not None and not self._tray_notified:
            self.tray.showMessage(
                "yeccsh 仍在后台运行",
                "已最小化到系统托盘，可从托盘恢复窗口或退出。",
                QSystemTrayIcon.Information,
                3000,
            )
            self._tray_notified = True

    def prepare_quit(self) -> None:
        self._quitting = True

    def show_and_raise(self) -> None:
        self.show()
        self.setWindowState(self.windowState() & ~Qt.WindowMinimized)
        self.raise_()
        self.activateWindow()
