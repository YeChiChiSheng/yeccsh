"""本地消息分析设置页：用本机/局域网的模型总结消息，内容不出本机。"""
from __future__ import annotations

import logging
import threading

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from ..config import Config
from ..services import activity
from ..services.analyzer import MessageAnalyzer, is_local_address
from ..services.messages import MessageStore

log = logging.getLogger(__name__)


class LocalAnalysisPage(QWidget):
    """本地模型分析消息的开关与手动触发。"""

    _done = Signal(dict)

    def __init__(self, config: Config, messages=None):
        super().__init__()
        self.config = config
        self.messages = messages or MessageStore()
        self._busy = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)

        intro = QLabel(
            "用**本机或局域网**里运行的模型总结消息内容。这是硬性限制："
            "云端接口（例如 DeepSeek）不会被用于分析，聊天内容不会离开你的电脑。"
        )
        intro.setWordWrap(True)
        intro.setObjectName("sectionTitle")
        layout.addWidget(intro)

        self.status_label = QLabel("")
        self.status_label.setObjectName("hint")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        settings_group = QGroupBox("分析设置")
        form = QFormLayout(settings_group)
        self.enabled_cb = QCheckBox("启用本地消息分析")
        form.addRow("", self.enabled_cb)

        self.provider_combo = QComboBox()
        self.provider_combo.setToolTip("只会列出地址在本机或局域网的模型")
        form.addRow("使用的本地模型：", self.provider_combo)

        self.daily_cb = QCheckBox("每天生成工作日志时附带一份消息摘要")
        form.addRow("", self.daily_cb)

        self.max_messages_spin = QSpinBox()
        self.max_messages_spin.setRange(10, 2000)
        self.max_messages_spin.setSuffix(" 条")
        self.max_messages_spin.setButtonSymbols(QSpinBox.NoButtons)
        self.max_messages_spin.setToolTip("单次分析最多送多少条消息给模型")
        form.addRow("单次分析条数：", self.max_messages_spin)
        layout.addWidget(settings_group)

        run_group = QGroupBox("手动分析")
        run_layout = QVBoxLayout(run_group)
        row = QHBoxLayout()
        self.run_btn = QPushButton("分析今天的消息")
        self.run_all_btn = QPushButton("分析全部历史消息")
        self.run_all_btn.setToolTip("消息很多时会比较慢，且受「单次分析条数」限制")
        row.addWidget(self.run_btn)
        row.addWidget(self.run_all_btn)
        row.addStretch(1)
        run_layout.addLayout(row)
        self.result_view = QTextEdit()
        self.result_view.setReadOnly(True)
        self.result_view.setPlaceholderText("分析结果会显示在这里，同时保存到 %APPDATA%\\yeccsh\\data\\analysis")
        run_layout.addWidget(self.result_view, 1)
        layout.addWidget(run_group, 1)

        self.enabled_cb.toggled.connect(self._on_enabled)
        self.provider_combo.currentIndexChanged.connect(self._on_provider)
        self.daily_cb.toggled.connect(self._on_daily)
        self.max_messages_spin.valueChanged.connect(self._on_max_messages)
        self.run_btn.clicked.connect(lambda: self._run(today_only=True))
        self.run_all_btn.clicked.connect(lambda: self._run(today_only=False))
        self._done.connect(self._on_done)

        self.load()

    # ---- 载入 / 保存 ----------------------------------------------------
    def load(self) -> None:
        section = self.config.section("analysis")
        self.enabled_cb.setChecked(bool(section.get("enabled", True)))
        self.daily_cb.setChecked(bool(section.get("daily_summary", False)))
        try:
            count = int(section.get("max_messages", 200))
        except (TypeError, ValueError):
            count = 200
        self.max_messages_spin.setValue(max(10, min(2000, count)))

        current = str(section.get("provider_id") or "")
        self.provider_combo.blockSignals(True)
        self.provider_combo.clear()
        self.provider_combo.addItem("自动（第一个本地模型）", "")
        for provider in (self.config.get("providers") or []):
            if not is_local_address(provider.get("base_url") or ""):
                continue
            label = provider.get("name") or provider.get("model") or "未命名"
            self.provider_combo.addItem(f"{label}（{provider.get('base_url')}）",
                                        provider.get("id") or "")
        index = self.provider_combo.findData(current)
        self.provider_combo.setCurrentIndex(index if index >= 0 else 0)
        self.provider_combo.blockSignals(False)

        self._refresh_status()

    def _refresh_status(self) -> None:
        analyzer = MessageAnalyzer(self.config, messages=self.messages)
        ok, note = analyzer.available()
        cloud_count = sum(1 for p in (self.config.get("providers") or [])
                          if not is_local_address(p.get("base_url") or ""))
        extra = ""
        if not ok and cloud_count:
            extra = f"（已配置的 {cloud_count} 个云端模型不会被用于分析）"
        self.status_label.setText(("✅ " if ok else "⚠️ ") + note + extra)
        self._sync_enabled_state()

    def _sync_enabled_state(self) -> None:
        active = self.enabled_cb.isChecked() and not self._busy
        self.provider_combo.setEnabled(active)
        self.daily_cb.setEnabled(active)
        self.max_messages_spin.setEnabled(active)
        self.run_btn.setEnabled(active)
        self.run_all_btn.setEnabled(active)

    def _update(self, **kw) -> None:
        self.config.update_section("analysis", **kw)
        self.config.save()
        self._refresh_status()

    def _on_enabled(self, checked: bool) -> None:
        self._update(enabled=checked)

    def _on_provider(self, _index: int) -> None:
        self._update(provider_id=self.provider_combo.currentData() or "")

    def _on_daily(self, checked: bool) -> None:
        self._update(daily_summary=checked)

    def _on_max_messages(self, value: int) -> None:
        self._update(max_messages=value)

    # ---- 手动分析 --------------------------------------------------------
    def _run(self, today_only: bool) -> None:
        if self._busy:
            return
        analyzer = MessageAnalyzer(self.config, messages=self.messages)
        ok, note = analyzer.available()
        if not ok:
            QMessageBox.information(self, "本地分析不可用",
                                   f"{note}\n\n请在「模型设置」里添加一个本地模型"
                                   "（例如 Ollama：http://127.0.0.1:11434）。")
            return
        self._busy = True
        self._sync_enabled_state()
        self.run_btn.setText("分析中…")
        self.result_view.setPlainText(f"正在用本地模型分析…\n{note}")
        QGuiApplication.setOverrideCursor(Qt.WaitCursor)
        threading.Thread(target=self._worker, args=(analyzer, today_only),
                         name="local-analysis", daemon=True).start()

    def _worker(self, analyzer: MessageAnalyzer, today_only: bool) -> None:
        payload: dict = {}
        try:
            result = (analyzer.analyze_today() if today_only
                      else analyzer.analyze_records(self.messages.all_records(),
                                                    "全部消息摘要"))
            path = analyzer.save(result)
            payload = {"ok": True, "markdown": result.to_markdown(
                "> 本摘要由本机运行的模型生成，消息内容没有发送到云端。"),
                "path": str(path), "count": result.message_count,
                "model": result.model}
        except Exception as exc:
            log.warning("本地分析失败：%s", exc)
            payload = {"ok": False, "error": str(exc)}
        self._done.emit(payload)

    def _on_done(self, payload: dict) -> None:
        QGuiApplication.restoreOverrideCursor()
        self._busy = False
        self.run_btn.setText("分析今天的消息")
        self._sync_enabled_state()
        if payload.get("ok"):
            self.result_view.setPlainText(payload.get("markdown") or "")
            self.status_label.setText(
                f"✅ 分析完成：{payload.get('count')} 条消息，模型 {payload.get('model')}"
                f"　·　已保存到 {payload.get('path')}"
            )
        else:
            self.result_view.setPlainText(f"分析失败：{payload.get('error')}")
            self.status_label.setText(f"⚠️ 分析失败：{payload.get('error')}")

    # ---- 供外部（工作台）查询 -------------------------------------------
    def summary_line(self) -> str:
        analyzer = MessageAnalyzer(self.config, messages=self.messages)
        ok, note = analyzer.available()
        return ("本地分析：" + note) if ok else ("本地分析未就绪：" + note)
