"""外部 MCP 工具授权，以及供本机客户端读取的项目范围。"""
from __future__ import annotations

import html
import json
import sys
import threading
import uuid
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QGroupBox,
    QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox,
    QPushButton, QStackedWidget, QTextEdit, QVBoxLayout, QWidget,
)

from ..services.mcp_client import MCPClient, validate_server


def _hint(text):
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    label.setObjectName("hint")
    return label


def _button(text, action, primary=False):
    button = QPushButton(text)
    button.setAutoDefault(False)
    button.clicked.connect(action)
    if primary:
        button.setObjectName("primary")
    return button


def _check_item(view, label, value, checked):
    item = QListWidgetItem(label, view)
    item.setData(Qt.UserRole, value)
    item.setCheckState(Qt.Checked if checked else Qt.Unchecked)
    return item


def local_command():
    if getattr(sys, "frozen", False):
        return {"command": str(Path(sys.executable).with_name("yeccsh-mcp.exe")), "args": []}
    python = Path(sys.executable)
    if python.name.lower() == "pythonw.exe":
        python = python.with_name("python.exe")
    return {"command": str(python), "args": ["-m", "yeccsh.mcp_server"],
            "cwd": str(Path(__file__).resolve().parents[2])}


class ServerDialog(QDialog):
    tested = Signal(object, str)

    def __init__(self, parent, server=None):
        super().__init__(parent)
        self.setWindowTitle("编辑 MCP 服务器" if server else "添加 MCP 服务器")
        self.resize(580, 540)
        self.client = MCPClient()
        self.finished.connect(lambda _: self.client.cancel())
        self.tested.connect(self._result)
        self.original = server or {}
        self.value = None
        self._verified = None
        self._testing = False
        layout = QVBoxLayout(self)
        self.inputs = QWidget()
        form = QFormLayout(self.inputs)
        form.setContentsMargins(0, 0, 0, 0)
        self.name = QLineEdit(self.original.get("name", ""))
        self.name.setMaxLength(50)
        self.name.setPlaceholderText("例如，资料助手")
        self.transport = QComboBox()
        self.transport.addItems(["本地程序  ·  stdio", "远程服务  ·  Streamable HTTP"])
        form.addRow("名称", self.name)
        form.addRow("连接方式", self.transport)
        self.stack = QStackedWidget()
        local, remote = QWidget(), QWidget()
        self.stack.addWidget(local)
        self.stack.addWidget(remote)
        left, right = QFormLayout(local), QFormLayout(remote)
        for box in (left, right):
            box.setContentsMargins(0, 0, 0, 0)
        self.command = QLineEdit(self.original.get("command", ""))
        self.command.setPlaceholderText("选择可信的本机可执行文件")
        program = QHBoxLayout()
        program.addWidget(self.command)
        program.addWidget(_button("浏览…", self._browse))
        self.arguments = QTextEdit()
        self.arguments.setAcceptRichText(False)
        self.arguments.setPlainText(self.original.get("arguments", ""))
        self.arguments.setFixedHeight(78)
        self.arguments.setPlaceholderText("每行一个参数，含空格的路径无需加引号。请勿填写密钥。")
        left.addRow("程序", program)
        left.addRow("参数", self.arguments)
        self.url = QLineEdit(self.original.get("url", ""))
        self.url.setPlaceholderText("https://example.com/mcp")
        self.token = QLineEdit(self.original.get("token", ""))
        self.token.setPlaceholderText("可选，使用 Windows DPAPI 保存")
        self.token.setEchoMode(QLineEdit.Password)
        right.addRow("服务地址", self.url)
        right.addRow("Bearer 令牌", self.token)
        form.addRow(self.stack)
        self.transport.currentIndexChanged.connect(self.stack.setCurrentIndex)
        self.transport.setCurrentIndex(int(self.original.get("transport") == "http"))
        layout.addWidget(self.inputs)
        self.status = _hint("测试会运行选定的程序或连接指定网址。请只使用你信任的服务。")
        layout.addWidget(self.status)
        row = QHBoxLayout()
        self.enabled = QCheckBox("允许在聊天中使用已勾选的工具")
        self.enabled.setChecked(self.original.get("enabled") is True)
        row.addWidget(self.enabled)
        row.addStretch()
        self.test = _button("测试连接并获取工具", self._test)
        row.addWidget(self.test)
        layout.addLayout(row)
        self.tools = QListWidget()
        self.tools.setAccessibleName("允许的工具")
        layout.addWidget(self.tools, 1)
        self._populate(self.original.get("tools", []))
        if server and server.get("tools"):
            self._verified = self._fields()
        for signal in (self.transport.currentIndexChanged, self.command.textChanged,
                       self.arguments.textChanged, self.url.textChanged, self.token.textChanged):
            signal.connect(self._invalidate)
        footer = QHBoxLayout()
        footer.addStretch()
        footer.addWidget(_button("取消", self.reject))
        self.save_button = _button("保存", self._save, True)
        footer.addWidget(self.save_button)
        layout.addLayout(footer)

    def _fields(self):
        if self.transport.currentIndex() == 0:
            return dict(transport="stdio", command=self.command.text().strip(),
                        arguments=self.arguments.toPlainText())
        return dict(transport="http", url=self.url.text().strip(), token=self.token.text().strip())

    def _browse(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择 MCP 程序", "", "Windows 程序 (*.exe)")
        if path:
            self.command.setText(path)

    def _invalidate(self):
        self._verified = None
        self.tools.clear()
        self.enabled.setChecked(False)
        self.status.setText("连接信息已更改。请重新测试并选择允许使用的工具。")

    def _populate(self, tools):
        self.tools.clear()
        for tool in tools:
            if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
                continue
            item = _check_item(self.tools, tool["name"], tool, tool.get("allowed") is True)
            item.setToolTip(html.escape(str(tool.get("description", ""))[:500]))

    def _test(self):
        server = dict(name=self.name.text().strip(), **self._fields())
        try:
            validate_server(server)
        except ValueError as exc:
            self.status.setText(str(exc))
            return
        self._testing = True
        for widget in (self.inputs, self.test, self.save_button):
            widget.setEnabled(False)
        self.status.setText("正在连接并读取工具列表…")
        threading.Thread(target=self._worker, args=(server,), name="mcp-test", daemon=True).start()

    def _worker(self, server):
        try:
            tools, error = self.client.discover(server), ""
        except Exception as exc:
            tools, error = [], str(exc)
        try:
            self.tested.emit(tools, error)
        except RuntimeError:
            pass  # 窗口已经关闭

    def _result(self, tools, error):
        self._testing = False
        for widget in (self.inputs, self.test, self.save_button):
            widget.setEnabled(True)
        if error:
            self.status.setText(error)
            return
        self._verified = self._fields()
        self._populate(tools)
        self.status.setText(f"连接成功，共 {len(tools)} 个工具。请重新勾选要授权的工具。")

    def _save(self):
        name = self.name.text().strip()
        if not name:
            self.status.setText("请填写名称。")
            return
        if self._testing or self._verified != self._fields():
            self.status.setText("请先测试连接，确认工具列表。")
            return
        tools = []
        for i in range(self.tools.count()):
            item = self.tools.item(i)
            tools.append(dict(item.data(Qt.UserRole), allowed=item.checkState() == Qt.Checked))
        if self.enabled.isChecked() and not any(t["allowed"] for t in tools):
            self.status.setText("启用前，请至少勾选一个工具。")
            return
        self.value = dict(id=self.original.get("id") or uuid.uuid4().hex, name=name,
                          enabled=self.enabled.isChecked(), tools=tools, **self._verified)
        self.accept()


class MCPPage(QWidget):
    def __init__(self, config, client=None):
        super().__init__()
        self.config = config
        self.client = client or MCPClient()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(14)
        outer = QGroupBox("外部服务器")
        box = QVBoxLayout(outer)
        box.addWidget(_hint("需要开启「Agent 工具」。每次调用前都会确认，参数会发给外部服务，结果会发给当前模型。"))
        self.servers = QListWidget()
        self.servers.setAccessibleName("外部 MCP 服务器")
        self.servers.setFixedHeight(100)
        self.servers.itemDoubleClicked.connect(lambda _: self._edit(False))
        box.addWidget(self.servers)
        row = QHBoxLayout()
        self.edit = _button("编辑与授权", lambda: self._edit(False))
        self.remove = _button("移除", self._remove)
        row.addWidget(self.edit)
        row.addWidget(self.remove)
        row.addStretch()
        row.addWidget(_button("添加服务器…", lambda: self._edit(True), True))
        box.addLayout(row)
        self.servers.currentRowChanged.connect(self._selected)
        layout.addWidget(outer)

        local = QGroupBox("本机共享")
        box = QVBoxLayout(local)
        self.sharing = QCheckBox("允许本机 MCP 客户端查询已选项目的知识库")
        box.addWidget(self.sharing)
        box.addWidget(_hint("由客户端按需启动 stdio 服务，无需开放端口。仅共享项目名称、ID、文档标题和摘录。当前 Windows 用户的客户端都可读取，摘录可能随客户端请求发送到云端。"))
        self.projects = QListWidget()
        self.projects.setAccessibleName("共享项目")
        self.projects.setFixedHeight(96)
        box.addWidget(self.projects)
        row = QHBoxLayout()
        self.state = _hint("")
        row.addWidget(self.state, 1)
        row.addWidget(_button("复制客户端配置", self._copy))
        box.addLayout(row)
        layout.addWidget(local)
        history = QGroupBox("本次启动的外部调用")
        column = QVBoxLayout(history)
        records = self.client.recent()
        view = QListWidget()
        view.setFixedHeight(92)
        view.setAccessibleName("最近 30 次外部调用")
        for stamp, name, tool, ok in records:
            view.addItem(f"{stamp}    {name}  /  {tool}    {'完成' if ok else '未完成'}")
        if records:
            column.addWidget(view)
        else:
            column.addWidget(_hint("暂无调用记录"))
            view.deleteLater()
        layout.addWidget(history)
        layout.addStretch()
        self._reload()
        self.sharing.toggled.connect(self._share)
        self.projects.itemChanged.connect(self._share)

    def _reload(self):
        section = self.config.section("mcp")
        servers = section.get("servers")
        self.entries = [s for s in servers if isinstance(s, dict) and isinstance(s.get("tools"), list)
                        and isinstance(s.get("name"), str)] if isinstance(servers, list) else []
        self.servers.clear()
        for entry in self.entries:
            count = sum(1 for t in entry["tools"] if isinstance(t, dict) and t.get("allowed") is True)
            kind = "stdio" if entry.get("transport") == "stdio" else "HTTP"
            state = f"已启用 {count} 个工具" if entry.get("enabled") is True else "已停用"
            self.servers.addItem(f"{entry['name']}     {kind}    ·    {state}")
        if self.entries:
            self.servers.setCurrentRow(0)
        else:
            item = QListWidgetItem("尚未添加服务器", self.servers)
            item.setFlags(Qt.NoItemFlags)
        self._selected(self.servers.currentRow())
        self.projects.blockSignals(True)
        self.sharing.blockSignals(True)
        self.projects.clear()
        self.sharing.setChecked(section.get("server_enabled") is True)
        allowed = section.get("shared_projects")
        for p in self.config.get_projects():
            pid = p.get("id")
            if pid:
                _check_item(self.projects, f"{p.get('name')}    ·    {pid}", pid,
                            isinstance(allowed, list) and pid in allowed)
        self.projects.blockSignals(False)
        self.sharing.blockSignals(False)
        self._status()

    def _selected(self, row):
        self.edit.setEnabled(0 <= row < len(self.entries))
        self.remove.setEnabled(0 <= row < len(self.entries))

    def _status(self):
        shared = self.config.section("mcp").get("shared_projects")
        count = len(shared) if isinstance(shared, list) else 0
        if not self.sharing.isChecked():
            text = "共享已关闭"
        elif not self.config.skill_enabled("knowledge", True):
            text = "请在「技能」中启用知识库"
        else:
            text = f"已共享 {count} 个项目" if count else "请选择要共享的项目"
        self.state.setText(text)

    def _save(self, **values):
        before = self.config.section("mcp")
        self.config.update_section("mcp", **values)
        try:
            self.config.save()
        except Exception as exc:
            self.config.set("mcp", before)
            QMessageBox.warning(self, "设置未生效", f"保存失败，原有权限仍然生效。\n{exc}")
            self._reload()
            return
        if "servers" in values:
            self._reload()
        else:
            self._status()

    def _share(self, *_):
        selected = [self.projects.item(i).data(Qt.UserRole) for i in range(self.projects.count())
                    if self.projects.item(i).checkState() == Qt.Checked]
        self._save(server_enabled=self.sharing.isChecked(), shared_projects=selected)

    def _copy(self):
        text = json.dumps({"mcpServers": {"yeccsh": local_command()}}, ensure_ascii=False, indent=2)
        QApplication.clipboard().setText(text)
        self.state.setText("已复制 MCP 客户端 JSON 配置")

    def _edit(self, new):
        index = self.servers.currentRow()
        if not new and not 0 <= index < len(self.entries):
            return
        dialog = ServerDialog(self, None if new else self.entries[index])
        if dialog.exec() == QDialog.Accepted:
            entries = self.entries.copy()
            if new:
                entries.append(dialog.value)
            else:
                entries[index] = dialog.value
            self._save(servers=entries)
        dialog.deleteLater()

    def _remove(self):
        index = self.servers.currentRow()
        if 0 <= index < len(self.entries) and QMessageBox.question(
                self, "移除服务器", "移除该服务器及其所有工具授权？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
            self._save(servers=self.entries[:index] + self.entries[index+1:])
