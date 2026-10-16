"""主窗口：顶部项目菜单栏 + 话题/知识库侧栏 + Agent 对话/工作记录区。"""
from __future__ import annotations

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
from ..services.knowledge import KnowledgeService
from ..services.messages import MessageStore
from ..services.scheduler import TaskScheduler
from ..services.wechat import WeChatService
from .settings_dialog import SettingsDialog

log = logging.getLogger(__name__)

_FAILED_PREFIX = "[调用失败] "


class MainWindow(QWidget):
    _chat_reply = Signal(str)
    _chat_delta = Signal(str)
    _wechat_event = Signal(dict)

    def __init__(self, config: Config, services: dict, scheduler: TaskScheduler,
                 parent=None):
        super().__init__(parent)
        self.config = config
        self.backup: BackupService = services["backup"]
        self.wechat: WeChatService = services["wechat"]
        self.knowledge: KnowledgeService = services["knowledge"]
        self.messages: MessageStore = services["messages"]
        self.scheduler = scheduler

        self._chat_busy = False
        self._stream_text: list[str] = []
        self._stream_session: str | None = None
        self._stream_rendered = False
        self._current_session_id: str | None = None

        self._quitting = False
        self._tray_notified = False
        self.tray: QSystemTrayIcon | None = None
        self._current_project_id: str | None = None
        self._project_buttons: dict[str, QToolButton] = {}

        self.setWindowTitle("yeccsh")
        self.setObjectName("mainWindow")
        self.resize(1080, 700)

        self._chat_reply.connect(self._append_reply)
        self._chat_delta.connect(self._on_chat_delta)
        self._wechat_event.connect(self._on_wechat_event)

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
        self._status_timer.start(5000)

        self._refresh_projects()
        self._refresh_model_label()
        self._update_wechat_status()
        self._maybe_autostart_wechat()

        if config.load_error:
            self.set_hint(f"配置已重置：{config.load_error}")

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
        menu.addSeparator()
        menu.addAction("技能", lambda: self.open_settings("skills"))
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
        self.wechat_status_label = QLabel("微信监听：未启动")
        self.wechat_status_label.setObjectName("sectionTitle")
        self.wechat_toggle_btn = QPushButton("启动微信监听")
        self.model_label = QLabel("模型：未配置")
        self.model_label.setObjectName("sectionTitle")
        controls.addWidget(self.wechat_status_label)
        controls.addWidget(self.wechat_toggle_btn)
        controls.addStretch(1)
        controls.addWidget(self.model_label)
        v.addLayout(controls)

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

    def _switch_project(self, pid: str | None) -> None:
        if not pid:
            return
        self._current_project_id = pid
        self._current_session_id = None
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
            self._refresh_projects()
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
                self._current_project_id = self.config.get_projects()[0].get("id")
            self._refresh_projects()
            activity.log_activity("system", "project", f"删除项目：{name}")

    # ---------- 话题 ------------------------------------------------------
    def _new_topic(self, pid: str | None) -> None:
        pid = pid or self._current_project_id
        if not pid:
            return
        title = datetime.now().strftime("%m-%d %H:%M")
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
        # blockSignals 期间设置当前项，避免重建列表触发一次多余的重绘
        self.topic_list.setCurrentItem(current_item)
        self.topic_list.blockSignals(False)
        if current_item is None:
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
            self._select_topic(session.get("id"))
        return session["id"]

    def _ensure_default_topic(self) -> str:
        if self._current_session_id:
            return self._current_session_id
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
        if self._current_session_id == sid:
            self.chat_display.clear()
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
        self.config.remove_session(sid)
        self.messages.drop(sid)
        if self._current_session_id == sid:
            self._current_session_id = None
            self.chat_display.clear()
        self._reload_topics()

    # ---------- 知识库 ----------------------------------------------------
    def _import_doc(self) -> None:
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
        if not item:
            return
        menu = QMenu(self)
        reindex_action = menu.addAction("重新抽取正文")
        delete_action = menu.addAction("删除文档")
        chosen = menu.exec(self.doc_list.mapToGlobal(pos))
        if chosen == reindex_action:
            self._reindex_doc(item)
        elif chosen == delete_action:
            self._delete_doc(item)

    def _reindex_doc(self, item) -> None:
        doc_id = item.data(Qt.UserRole)
        ok = self.knowledge.reindex(doc_id)
        self._reload_docs()
        if ok:
            QMessageBox.information(self, "已重新索引", f"「{item.text()}」正文索引已更新。")
        else:
            QMessageBox.warning(self, "重新索引失败",
                                "未能抽取到正文，可能是扫描件或缺少解析库。")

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
        out = paths.logs_dir() / "projects" / f"{pid}_{datetime.now():%Y-%m-%d_%H%M%S}.md"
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
        self.model_label.setText(f"模型：{name}{stream}")

    def _history_messages(self, session_id: str, drop_last: bool = False) -> list[dict]:
        """把当前话题里与助手的往来整理成多轮对话上下文。"""
        records = [r for r in self.messages.load(session_id)
                   if r.get("direction") in ("me", "assistant")]
        if drop_last and records:
            records = records[:-1]
        turns = self.config.chat_history_turns()
        if turns:
            records = records[-turns * 2:]
        else:
            records = []
        history = []
        for r in records:
            content = (r.get("content") or "").strip()
            if not content:
                continue
            role = "user" if r.get("direction") == "me" else "assistant"
            history.append({"role": role, "content": content})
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

        sid = self._ensure_default_topic()
        self._store_and_show(sid, {"direction": "me", "content": text, "type": "text"})
        self._stream_text = []
        self._stream_session = sid
        self._stream_rendered = False

        context = self._build_context(self.knowledge.search(text, limit=3))
        history = self._history_messages(sid, drop_last=True)
        threading.Thread(
            target=self._run_chat,
            args=(provider, text, context, history),
            name="chat", daemon=True,
        ).start()

    def _run_chat(self, provider, text: str, context: str, history: list[dict]) -> None:
        messages: list[dict] = []
        if context:
            messages.append({
                "role": "system",
                "content": f"以下是与问题相关的知识库内容，请结合它回答：\n{context}",
            })
        messages.extend(history)
        messages.append({"role": "user", "content": text})

        try:
            if self.config.chat_stream():
                reply = provider.chat(messages, on_delta=self._chat_delta.emit)
            else:
                reply = provider.chat(messages)
        except Exception as exc:
            log.warning("模型调用失败：%s", exc)
            self._chat_reply.emit(f"{_FAILED_PREFIX}{exc}")
            return
        self._chat_reply.emit(reply or "")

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

    def _append_reply(self, reply: str) -> None:
        sid = self._stream_session
        failed = reply.startswith(_FAILED_PREFIX)
        streamed = "".join(self._stream_text)

        if failed:
            reply = reply[len(_FAILED_PREFIX):]
            if streamed:
                # 已经流出部分内容，保留它，错误单独提示
                self._store_and_show(sid, {"direction": "assistant", "content": streamed})
                self._store_and_show(sid, {"direction": "assistant",
                                           "content": f"[生成中断] {reply}"})
            else:
                self._store_and_show(sid, {"direction": "assistant",
                                           "content": f"[调用失败] {reply}"})
            self.set_hint(f"模型调用失败：{reply}")
        else:
            final = reply or streamed
            if streamed and self._stream_rendered and self._current_session_id == sid:
                # 流式内容已经逐字显示在界面上，这里只落盘（以完整文本为准），避免重复渲染
                self.messages.append(sid, {"direction": "assistant", "content": final})
                self.chat_display.moveCursor(QTextCursor.End)
                self.chat_display.insertPlainText("\n")
            elif final:
                self._store_and_show(sid, {"direction": "assistant", "content": final})

        self._stream_text = []
        self._stream_session = None
        self._stream_rendered = False
        self._chat_busy = False
        self.send_btn.setEnabled(True)
        self._refresh_model_label()
        self._reload_topics()

    def _store_and_show(self, session_id: str, msg: dict, render: bool | None = None) -> dict:
        record = self.messages.append(session_id, msg)
        if render is None:
            render = session_id == self._current_session_id
        if render:
            self._append_message_html(record)
            self._scroll_to_end()
        return record

    def _render_topic_messages(self) -> None:
        self.chat_display.clear()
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

    # ---------- 微信监听 --------------------------------------------------
    def _maybe_autostart_wechat(self) -> None:
        if self.wechat.enabled() and self.wechat.installed():
            try:
                self.wechat.set_knowledge(self.knowledge)
                self.wechat.start_listening(self._wechat_event.emit)
            except Exception as exc:
                log.warning("微信自动监听启动失败：%s", exc)
                self.set_hint(f"微信监听启动失败：{exc}")
            self._update_wechat_status()

    def _toggle_wechat_listening(self) -> None:
        if not self.wechat.installed():
            QMessageBox.information(
                self, "微信未接入",
                "请先安装 wxauto（pip install wxauto4 或 wxautox4）并登录微信 PC 版。"
            )
            return
        if self.wechat.listening:
            self.wechat.stop_listening()
            self.config.update_section("wechat", enabled=False)
            self.config.set_skill_enabled("wechat", False)
        else:
            try:
                self.wechat.set_knowledge(self.knowledge)
                self.wechat.start_listening(self._wechat_event.emit)
                self.config.update_section("wechat", enabled=True)
                self.config.set_skill_enabled("wechat", True)
            except Exception as exc:
                log.warning("启动微信监听失败：%s", exc)
                QMessageBox.warning(self, "微信启动失败", str(exc))
        self._update_wechat_status()

    def _update_wechat_status(self) -> None:
        st = self.wechat.status()
        if not st.get("installed"):
            self.wechat_status_label.setText("微信监听：未安装")
            self.wechat_toggle_btn.setEnabled(False)
            return
        self.wechat_toggle_btn.setEnabled(True)
        if self.wechat.listening:
            if st.get("last_error"):
                self.wechat_status_label.setText("微信监听：异常")
                self.set_hint(st["last_error"])
            else:
                last = (st.get("last_message_at") or "")[11:19]
                extra = f"（最近消息 {last}）" if last else ""
                self.wechat_status_label.setText(f"微信监听：运行中{extra}")
            self.wechat_toggle_btn.setText("停止微信监听")
        else:
            self.wechat_status_label.setText("微信监听：未启动")
            self.wechat_toggle_btn.setText("启动微信监听")

    def _on_wechat_event(self, msg: dict) -> None:
        direction = msg.get("direction", "in")
        chat = msg.get("chat") or ""
        content = msg.get("content") or ""
        mtype = msg.get("type") or "text"

        if direction == "out":
            contact = chat or msg.get("sender") or "微信"
        else:
            contact = msg.get("sender") or chat or "微信"

        img = None
        if "image" in str(mtype).lower():
            img = self.wechat.download_media(msg.get("_obj"))

        project_id = self.wechat.project_for_contact(contact)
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
        self._log_wechat(project_id, label, content)

    def _log_wechat(self, project_id: str, label: str, content: str) -> None:
        if self.config.log_message_content():
            activity.log_activity(project_id, "wechat", f"{label}: {content}")
        else:
            activity.log_activity(project_id, "wechat",
                                  f"{label}:（正文未记录，共 {len(content)} 字）")

    # ---------- 时钟 ------------------------------------------------------
    def _update_clock(self) -> None:
        self.clock.setText(datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

    # ---------- 设置 ------------------------------------------------------
    def open_settings(self, page: str = "display") -> None:
        dlg = SettingsDialog(
            self.config, self.backup, QApplication.instance(), self, page=page,
            wechat=self.wechat, knowledge=self.knowledge,
            scheduler=self.scheduler, messages=self.messages,
            current_project=self._project_name(self._current_project_id),
        )
        dlg.exec()
        self._refresh_model_label()
        self._update_wechat_status()
        self._reload_docs()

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
