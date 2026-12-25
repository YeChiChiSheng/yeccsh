"""首次运行向导：接一个模型，并说明 Agent 工具的权限边界。

只做最小可运行引导：没有本地模型也能点「稍后配置」，
之后在 设置 → 模型设置 里随时补。选择结果立刻落盘（API Key 走 DPAPI 加密）。
"""
from __future__ import annotations

import logging
import uuid

from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QVBoxLayout,
)

log = logging.getLogger(__name__)

_LOCAL_HINT = "http://127.0.0.1:11434"
# 只读工具：向导只替用户打开这一组，有副作用的仍保持默认关闭
_READONLY_TOOLS = ("list_dir", "read_file", "search_knowledge",
                   "list_projects", "recent_activity")


class FirstRunDialog(QDialog):
    """问两件事：用哪个模型、要不要开只读工具。"""

    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.config = config
        self.setWindowTitle("欢迎使用 yeccsh")
        self.setMinimumWidth(max(560, self.fontMetrics().height() * 20))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(12)
        title = QLabel("连接你的第一个模型")
        title.setObjectName("pageTitle")
        layout.addWidget(title)
        intro = QLabel(
            "使用本地 Ollama 时，保留接口地址，填入已安装的模型名。"
            "云端模型的 API Key 会加密保存在本机。"
        )
        intro.setObjectName("hint")
        intro.setWordWrap(True)
        layout.addWidget(intro)

        form = QFormLayout()
        form.setHorizontalSpacing(20)
        form.setVerticalSpacing(10)
        self.name_edit = QLineEdit("本地 Ollama")
        self.base_url_edit = QLineEdit(_LOCAL_HINT)
        self.model_edit = QLineEdit("qwen2.5:7b")
        self.api_key_edit = QLineEdit()
        self.api_key_edit.setEchoMode(QLineEdit.Password)
        self.api_key_edit.setPlaceholderText("云端模型才需要，可留空")
        form.addRow("名称", self.name_edit)
        form.addRow("接口地址", self.base_url_edit)
        form.addRow("模型名", self.model_edit)
        form.addRow("API Key", self.api_key_edit)
        layout.addLayout(form)

        self.readonly_tools = QCheckBox("允许模型使用只读工具")
        self.readonly_tools.setChecked(True)
        layout.addWidget(self.readonly_tools)

        note = QLabel(
            "模型可查看工作目录、项目、知识库及可能含消息正文的活动记录。使用云端模型时，相关内容会发送到云端。"
            "写文件、执行命令和发微信默认关闭，开启后每次都需确认。"
        )
        note.setWordWrap(True)
        note.setObjectName("hint")
        layout.addWidget(note)

        self.buttons = QDialogButtonBox()
        self.skip_btn = self.buttons.addButton("稍后配置", QDialogButtonBox.RejectRole)
        self.save_btn = self.buttons.addButton("保存并开始", QDialogButtonBox.AcceptRole)
        self.save_btn.setObjectName("primary")
        self.save_btn.setDefault(True)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.resize(self.minimumWidth(), self.heightForWidth(self.minimumWidth()))

    # ---- 写配置 ---------------------------------------------------------
    def apply_to_config(self) -> dict | None:
        """把界面选择写进配置并落盘；返回新建的 provider（未填地址返回 None）。

        模型名为空时抛 ValueError，由 accept() 弹提示且不关窗口。
        """
        base_url = self.base_url_edit.text().strip()
        model = self.model_edit.text().strip()
        if base_url and not model:
            raise ValueError("模型名不能为空")
        provider = None
        if base_url:
            kind = "ollama" if "11434" in base_url else "openai"
            name = self.name_edit.text().strip()
            # 用户没改过名称就按类型给个合适的默认值，避免云端地址还叫「本地 Ollama」
            if not name or (kind == "openai" and name == "本地 Ollama"):
                name = "云端模型" if kind == "openai" else "本地模型"
            provider = {
                "id": uuid.uuid4().hex[:8],
                "name": name,
                "type": kind,
                "base_url": base_url,
                "model": model,
                "api_key": self.api_key_edit.text().strip(),
            }
            providers = [p for p in (self.config.get("providers") or [])
                         if isinstance(p, dict)]
            providers.append(provider)
            self.config.set("providers", providers)
            self.config.set("active_provider", provider["id"])
        self._apply_tools()
        self.config.update_section("ui", onboarded=True)
        self._persist()
        return provider

    def _apply_tools(self) -> None:
        self.config.update_section("tools", enabled=True)
        for name in _READONLY_TOOLS:
            self.config.update_section("tools", **{name: self.readonly_tools.isChecked()})

    def _persist(self) -> None:
        try:
            self.config.save()
        except OSError:
            log.warning("保存首次运行配置失败", exc_info=True)

    # ---- 按钮 -----------------------------------------------------------
    def accept(self) -> None:  # noqa: D102 - Qt 槽
        try:
            self.apply_to_config()
        except ValueError as exc:
            QMessageBox.warning(self, "还差一项", str(exc))
            return
        super().accept()

    def reject(self) -> None:  # noqa: D102 - Qt 槽
        # 「稍后配置」也要记下来，否则每次启动都会弹
        self.config.update_section("ui", onboarded=True)
        self._persist()
        super().reject()
