"""设置对话框：显示设置 / 数据设置 / 模型设置 / 技能 / 工作台。"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .. import paths
from ..config import Config
from ..services import fonts as font_service
from ..services import models as model_service
from ..services.backup import BackupService, describe_error
from ..services.models import ProviderError
from . import theme

log = logging.getLogger(__name__)


class DisplayPage(QWidget):
    """主题颜色（深色/浅色）+ 系统字体设置。"""

    PREVIEW_TEXT = "你好 Hello"
    PREVIEW_SIZE = 12

    def __init__(self, config: Config, app: QApplication):
        super().__init__()
        self.config = config
        self.app = app
        self._pending_family = self.config.get("font_family") or "Microsoft YaHei"

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)

        theme_group = QGroupBox("主题颜色")
        tg = QHBoxLayout(theme_group)
        self.dark_rb = QRadioButton("深色")
        self.light_rb = QRadioButton("浅色")
        tg.addWidget(self.dark_rb)
        tg.addWidget(self.light_rb)
        tg.addStretch(1)
        layout.addWidget(theme_group)

        font_group = QGroupBox("字体设置（读取系统已安装字体）")
        fg = QVBoxLayout(font_group)
        row1 = QHBoxLayout()
        row1.addWidget(QLabel("字体："))
        self.font_btn = QToolButton()
        self.font_btn.setPopupMode(QToolButton.MenuButtonPopup)
        self.font_btn.setToolButtonStyle(Qt.ToolButtonTextOnly)
        self.font_menu = QMenu(self.font_btn)
        self.font_menu.aboutToShow.connect(self._rebuild_font_menu)
        self.font_menu.triggered.connect(self._on_font_chosen)
        self.font_btn.setMenu(self.font_menu)
        row1.addWidget(self.font_btn, 1)
        fg.addLayout(row1)
        row2 = QHBoxLayout()
        row2.addWidget(QLabel("字号："))
        self.size_spin = QSpinBox()
        self.size_spin.setRange(5, 20)
        self.size_spin.setSuffix(" 磅")
        self.size_spin.setButtonSymbols(QSpinBox.NoButtons)
        self.apply_font_btn = QPushButton("应用到整个软件")
        row2.addWidget(self.size_spin)
        row2.addStretch(1)
        row2.addWidget(self.apply_font_btn)
        fg.addLayout(row2)
        layout.addWidget(font_group)
        layout.addStretch(1)

        self.dark_rb.toggled.connect(self._on_theme_toggled)
        self.light_rb.toggled.connect(self._on_theme_toggled)
        self.apply_font_btn.clicked.connect(self._apply_font)
        self.load()

    def _update_font_btn(self) -> None:
        self.font_btn.setText(font_service.display_name(self._pending_family))

    def _rebuild_font_menu(self) -> None:
        self.font_menu.clear()
        current = self._pending_family
        for family in font_service.list_fonts():
            text = f"{font_service.display_name(family)}　{self.PREVIEW_TEXT}"
            action = self.font_menu.addAction(text)
            action.setFont(QFont(family, self.PREVIEW_SIZE))
            action.setData(family)
            action.setCheckable(True)
            action.setChecked(family == current)
            action.setToolTip(font_service.display_name(family))

    def _on_font_chosen(self, action) -> None:
        family = action.data()
        if family:
            self._pending_family = family
            self._update_font_btn()

    def load(self) -> None:
        if self.config.get("theme") == "light":
            self.light_rb.setChecked(True)
        else:
            self.dark_rb.setChecked(True)
        self._pending_family = self.config.get("font_family") or "Microsoft YaHei"
        self._update_font_btn()
        self.size_spin.setValue(int(self.config.get("font_size") or 10))

    def _apply_theme_now(self) -> None:
        name = "light" if self.light_rb.isChecked() else "dark"
        self.config.set("theme", name)
        self.config.save()
        theme.apply_theme(self.app, name, self.config.get("font_family"),
                          self.config.get("font_size"))

    def _on_theme_toggled(self, checked: bool) -> None:
        if checked:
            self._apply_theme_now()

    def _apply_font(self) -> None:
        fam = self._pending_family
        size = self.size_spin.value()
        self.config.set("font_family", fam)
        self.config.set("font_size", size)
        self.config.save()
        theme.apply_theme(self.app, self.config.get("theme"), fam, size)


class DataPage(QWidget):
    """备份 / 恢复 / 保留时长 / 备份位置 / 存储位置 / 隐私 / Markdown 导出。"""

    def __init__(self, config: Config, backup: BackupService):
        super().__init__()
        self.config = config
        self.backup = backup
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)

        action_group = QGroupBox("数据操作")
        ag = QHBoxLayout(action_group)
        self.backup_btn = QPushButton("备份当日数据")
        self.restore_btn = QPushButton("恢复误删数据")
        self.export_btn = QPushButton("导出 Markdown")
        ag.addWidget(self.backup_btn)
        ag.addWidget(self.restore_btn)
        ag.addWidget(self.export_btn)
        ag.addStretch(1)
        layout.addWidget(action_group)

        retain_group = QGroupBox("数据保留与位置")
        rg = QFormLayout(retain_group)
        self.retention_spin = QSpinBox()
        self.retention_spin.setRange(1, 24)
        self.retention_spin.setSuffix(" 个月")
        self.retention_spin.setButtonSymbols(QSpinBox.NoButtons)
        self.retention_spin.setToolTip("备份保留时长，1–24 个月")
        rg.addRow("保留时长：", self.retention_spin)

        backup_row = QHBoxLayout()
        self.dir_edit = QLineEdit()
        self.dir_edit.setPlaceholderText("默认 %APPDATA%/yeccsh/backups")
        self.dir_btn = QPushButton("浏览…")
        backup_row.addWidget(self.dir_edit, 1)
        backup_row.addWidget(self.dir_btn)
        rg.addRow("本地备份位置：", backup_row)

        storage_row = QHBoxLayout()
        self.storage_edit = QLineEdit()
        self.storage_edit.setPlaceholderText(paths.DEFAULT_STORAGE_ROOT)
        self.storage_btn = QPushButton("浏览…")
        storage_row.addWidget(self.storage_edit, 1)
        storage_row.addWidget(self.storage_btn)
        self.storage_hint = QLabel()
        self.storage_hint.setObjectName("hint")
        self.storage_hint.setWordWrap(True)
        storage_box = QVBoxLayout()
        storage_box.addLayout(storage_row)
        storage_box.addWidget(self.storage_hint)
        rg.addRow("日志/图片位置：", storage_box)
        layout.addWidget(retain_group)

        privacy_group = QGroupBox("隐私")
        pg = QVBoxLayout(privacy_group)
        self.log_content_cb = QCheckBox("在活动日志中记录消息正文（关闭则只记录长度与联系人）")
        self.export_msgs_cb = QCheckBox("导出 Markdown 时包含话题对话记录")
        pg.addWidget(self.log_content_cb)
        pg.addWidget(self.export_msgs_cb)
        layout.addWidget(privacy_group)

        list_group = QGroupBox("已有备份")
        lg = QVBoxLayout(list_group)
        self.backup_list = QListWidget()
        btn_row = QHBoxLayout()
        self.refresh_list_btn = QPushButton("刷新列表")
        self.delete_backup_btn = QPushButton("删除选中备份")
        btn_row.addWidget(self.refresh_list_btn)
        btn_row.addWidget(self.delete_backup_btn)
        btn_row.addStretch(1)
        lg.addWidget(self.backup_list)
        lg.addLayout(btn_row)
        layout.addWidget(list_group, 1)

        self.backup_btn.clicked.connect(self._do_backup)
        self.restore_btn.clicked.connect(self._do_restore)
        self.export_btn.clicked.connect(self._do_export)
        self.dir_btn.clicked.connect(self._choose_dir)
        self.storage_btn.clicked.connect(self._choose_storage)
        self.refresh_list_btn.clicked.connect(self._refresh_list)
        self.delete_backup_btn.clicked.connect(self._delete_backup)
        self.retention_spin.valueChanged.connect(self._on_retention)
        self.dir_edit.editingFinished.connect(self._on_dir)
        self.storage_edit.editingFinished.connect(self._on_storage)
        self.log_content_cb.toggled.connect(self._on_log_content)
        self.export_msgs_cb.toggled.connect(self._on_export_msgs)
        self.load()

    def _update_backup_cfg(self, **kw) -> None:
        self.config.update_section("backup", **kw)
        self.config.save()

    def load(self) -> None:
        cfg = self.config.section("backup")
        self.retention_spin.setValue(int(cfg.get("retention_months", 12)))
        self.dir_edit.setText(cfg.get("dir", ""))
        self.storage_edit.setText(self.config.storage_root())
        self.log_content_cb.setChecked(self.config.log_message_content())
        self.export_msgs_cb.setChecked(
            bool(self.config.section("privacy").get("export_messages", True))
        )
        self._refresh_storage_hint()
        self._refresh_list()

    def _refresh_storage_hint(self) -> None:
        if paths.storage_fallback():
            self.storage_hint.setText(f"⚠ {paths.storage_note()}（当前实际使用 {paths.storage_root()}）")
        else:
            self.storage_hint.setText(f"当前使用：{paths.storage_root()}")

    def _on_retention(self, value: int) -> None:
        self._update_backup_cfg(retention_months=value)

    def _on_dir(self) -> None:
        self._update_backup_cfg(dir=self.dir_edit.text().strip())

    def _on_storage(self) -> None:
        text = self.storage_edit.text().strip()
        self.config.update_section("storage", root=text or paths.DEFAULT_STORAGE_ROOT)
        self.config.save()
        root = paths.set_storage_root(self.config.storage_root())
        self._refresh_storage_hint()
        QMessageBox.information(
            self, "存储位置已更新",
            f"日志与图片将写入：\n{root}\n\n"
            "已打开的日志文件会在重启后切换到新位置。"
        )

    def _on_log_content(self, checked: bool) -> None:
        self.config.update_section("privacy", log_message_content=checked)
        self.config.save()

    def _on_export_msgs(self, checked: bool) -> None:
        self.config.update_section("privacy", export_messages=checked)
        self.config.save()

    def _do_backup(self) -> None:
        try:
            p = self.backup.backup_today("manual")
            QMessageBox.information(self, "备份完成", f"已备份到：\n{p}")
            self._refresh_list()
        except Exception as exc:
            log.exception("备份失败")
            QMessageBox.critical(self, "备份失败", describe_error(exc))

    def _do_restore(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择备份文件", str(self.backup.backup_dir()), "备份文件 (*.zip)"
        )
        if not path:
            return
        confirm = QMessageBox.question(
            self, "确认恢复",
            "恢复将覆盖当前数据（恢复前会自动做一次安全备份）。\n"
            "备份中的模型配置不含 API Key，恢复后需重新填写。是否继续？"
        )
        if confirm != QMessageBox.Yes:
            return
        try:
            safety = self.backup.restore(path)
            QMessageBox.information(self, "恢复完成", f"已从备份恢复。\n恢复前安全备份：\n{safety}")
        except Exception as exc:
            log.exception("恢复失败")
            QMessageBox.critical(self, "恢复失败", describe_error(exc))

    def _do_export(self) -> None:
        default = str(Path.home() / f"yeccsh_export_{datetime.now():%Y%m%d}.md")
        path, _ = QFileDialog.getSaveFileName(self, "导出 Markdown", default, "Markdown (*.md)")
        if not path:
            return
        try:
            p = self.backup.export_markdown(path, include_messages=self.export_msgs_cb.isChecked())
            QMessageBox.information(self, "导出完成", f"已导出到：\n{p}")
        except Exception as exc:
            log.exception("导出失败")
            QMessageBox.critical(self, "导出失败", describe_error(exc))

    def _choose_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(
            self, "选择本地备份位置", self.dir_edit.text() or str(Path.home())
        )
        if d:
            self.dir_edit.setText(d)
            self._update_backup_cfg(dir=d)
            self._refresh_list()

    def _choose_storage(self) -> None:
        d = QFileDialog.getExistingDirectory(
            self, "选择日志/图片存储位置", self.storage_edit.text() or str(Path.home())
        )
        if d:
            self.storage_edit.setText(d)
            self._on_storage()

    def _refresh_list(self) -> None:
        self.backup_list.clear()
        for p in self.backup.list_backups():
            try:
                mtime = datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
                size = f"{p.stat().st_size / 1024 / 1024:.1f} MB"
            except OSError:
                mtime, size = "—", "—"
            item = QListWidgetItem(f"{p.name}  ({mtime}, {size})")
            item.setToolTip(str(p))
            item.setData(Qt.UserRole, str(p))
            self.backup_list.addItem(item)

    def _delete_backup(self) -> None:
        item = self.backup_list.currentItem()
        if not item:
            QMessageBox.information(self, "提示", "请先在列表中选择要删除的备份。")
            return
        path = item.data(Qt.UserRole)
        confirm = QMessageBox.question(
            self, "删除备份", f"确定删除备份「{item.text()}」？此操作不可恢复。"
        )
        if confirm != QMessageBox.Yes:
            return
        try:
            Path(path).unlink(missing_ok=True)
        except Exception as exc:
            QMessageBox.critical(self, "删除失败", str(exc))
        self._refresh_list()


class ModelsPage(QWidget):
    """接入本地 Ollama 等部署大模型，以及大模型厂商 OpenAI 兼容 API。"""

    def __init__(self, config: Config):
        super().__init__()
        self.config = config
        self._editing_index: int | None = None

        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)

        left = QVBoxLayout()
        left.addWidget(QLabel("已接入模型（★ = 当前使用）"))
        self.provider_list = QListWidget()
        self.provider_list.currentRowChanged.connect(self._on_select)
        left.addWidget(self.provider_list)
        btn_row = QHBoxLayout()
        self.new_btn = QPushButton("新建")
        self.use_btn = QPushButton("设为当前使用")
        self.del_btn = QPushButton("删除")
        btn_row.addWidget(self.new_btn)
        btn_row.addWidget(self.use_btn)
        btn_row.addWidget(self.del_btn)
        left.addLayout(btn_row)
        layout.addLayout(left, 1)

        form = QFormLayout()
        self.name_edit = QLineEdit()
        self.type_combo = QComboBox()
        self.type_combo.addItem("OpenAI 兼容 API", "openai")
        self.type_combo.addItem("本地 Ollama", "ollama")
        self.base_url_edit = QLineEdit()
        self.api_key_edit = QLineEdit()
        self.api_key_edit.setEchoMode(QLineEdit.Password)
        self.model_edit = QLineEdit()
        self.stream_cb = QCheckBox("流式输出（逐字显示回复）")
        self.history_spin = QSpinBox()
        self.history_spin.setRange(0, 50)
        self.history_spin.setSuffix(" 轮")
        self.history_spin.setButtonSymbols(QSpinBox.NoButtons)
        self.history_spin.setToolTip("每次请求携带的历史对话轮数，0 表示不携带历史")
        self.test_btn = QPushButton("测试连接")
        self.save_btn = QPushButton("保存配置")
        self.save_btn.setObjectName("primary")
        form.addRow("名称：", self.name_edit)
        form.addRow("类型：", self.type_combo)
        form.addRow("Base URL：", self.base_url_edit)
        form.addRow("API Key：", self.api_key_edit)
        form.addRow("模型：", self.model_edit)
        form.addRow("对话：", self.stream_cb)
        form.addRow("历史轮数：", self.history_spin)
        rb = QHBoxLayout()
        rb.addWidget(self.test_btn)
        rb.addWidget(self.save_btn)
        form.addRow("", rb)
        layout.addLayout(form, 2)

        self.new_btn.clicked.connect(self._new)
        self.del_btn.clicked.connect(self._delete)
        self.use_btn.clicked.connect(self._use)
        self.save_btn.clicked.connect(self._save)
        self.test_btn.clicked.connect(self._test)
        self.type_combo.currentIndexChanged.connect(self._on_type_change)
        self.stream_cb.toggled.connect(self._on_stream_toggled)
        self.history_spin.valueChanged.connect(self._on_history_changed)
        self.load()

    def _providers(self) -> list[dict]:
        return self.config.get("providers") or []

    def load(self) -> None:
        active = self.config.get("active_provider") or ""
        self.provider_list.blockSignals(True)
        self.provider_list.clear()
        for p in self._providers():
            mark = "★ " if p.get("id") and p.get("id") == active else ""
            self.provider_list.addItem(f"{mark}{p.get('name') or '未命名'}  [{p.get('type')}]")
        self.provider_list.blockSignals(False)
        self._editing_index = None
        self._clear_form()
        self.stream_cb.setChecked(self.config.chat_stream())
        self.history_spin.setValue(self.config.chat_history_turns())
        if self.provider_list.count():
            self.provider_list.setCurrentRow(0)

    def _clear_form(self) -> None:
        self.name_edit.clear()
        self.base_url_edit.clear()
        self.api_key_edit.clear()
        self.model_edit.clear()
        self.type_combo.setCurrentIndex(0)

    def _on_select(self, row: int) -> None:
        providers = self._providers()
        if 0 <= row < len(providers):
            self._editing_index = row
            p = providers[row]
            self.name_edit.setText(p.get("name", ""))
            self.base_url_edit.setText(p.get("base_url", ""))
            self.api_key_edit.setText(p.get("api_key", ""))
            self.model_edit.setText(p.get("model", ""))
            idx = self.type_combo.findData(p.get("type", "openai"))
            self.type_combo.setCurrentIndex(idx if idx >= 0 else 0)

    def _new(self) -> None:
        self._editing_index = None
        self.provider_list.clearSelection()
        self._clear_form()
        self._on_type_change()

    def _delete(self) -> None:
        row = self.provider_list.currentRow()
        providers = self._providers()
        if 0 <= row < len(providers):
            removed = providers.pop(row)
            self.config.set("providers", providers)
            if self.config.get("active_provider") == removed.get("id"):
                self.config.set("active_provider", "")
            self.config.save()
        self.load()

    def _use(self) -> None:
        row = self.provider_list.currentRow()
        providers = self._providers()
        if not (0 <= row < len(providers)):
            return
        target = providers[row]
        if not target.get("id"):
            self._save()
            providers = self._providers()
            row = min(row, len(providers) - 1)
            target = providers[row]
        self.config.set("active_provider", target.get("id"))
        self.config.save()
        self.load()
        QMessageBox.information(self, "已切换",
                                f"当前使用：{target.get('name') or target.get('model')}")

    def _current_form(self) -> dict:
        providers = self._providers()
        existing_id = ""
        if self._editing_index is not None and 0 <= self._editing_index < len(providers):
            existing_id = providers[self._editing_index].get("id") or ""
        return {
            "id": existing_id,
            "name": self.name_edit.text().strip() or "未命名",
            "type": self.type_combo.currentData(),
            "base_url": self.base_url_edit.text().strip(),
            "api_key": self.api_key_edit.text().strip(),
            "model": self.model_edit.text().strip(),
        }

    def _save(self) -> None:
        import uuid

        providers = self._providers()
        form = self._current_form()
        if not form["id"]:
            form["id"] = uuid.uuid4().hex[:8]
        if self._editing_index is not None and 0 <= self._editing_index < len(providers):
            providers[self._editing_index] = form
            target = self._editing_index
        else:
            providers.append(form)
            target = len(providers) - 1
        self.config.set("providers", providers)
        if not self.config.get("active_provider"):
            self.config.set("active_provider", form["id"])
        self.config.save()
        self.load()
        self.provider_list.setCurrentRow(target)

    def _on_type_change(self, *_) -> None:
        if not self.base_url_edit.text().strip():
            if self.type_combo.currentData() == "ollama":
                self.base_url_edit.setText("http://127.0.0.1:11434")
            else:
                self.base_url_edit.setText("https://api.openai.com/v1")

    def _on_stream_toggled(self, checked: bool) -> None:
        self.config.update_section("chat", stream=checked)
        self.config.save()

    def _on_history_changed(self, value: int) -> None:
        self.config.update_section("chat", history_turns=value)
        self.config.save()

    def _test(self) -> None:
        form = self._current_form()
        if not form["base_url"]:
            QMessageBox.warning(self, "提示", "请先填写 Base URL")
            return
        try:
            provider = model_service.build_provider(form)
            models = provider.list_models()
            if models:
                preview = "\n".join(models[:20])
                more = f"\n… 共 {len(models)} 个模型" if len(models) > 20 else ""
                QMessageBox.information(self, "连接成功", f"可用模型：\n{preview}{more}")
            else:
                QMessageBox.information(self, "连接成功", "连接成功，但未返回模型列表。")
        except ProviderError as exc:
            QMessageBox.critical(self, "连接失败", str(exc))
        except Exception as exc:
            log.exception("测试连接失败")
            QMessageBox.critical(self, "连接失败", str(exc))


SKILL_HINTS = {
    "daily_log": "每天 18:00 生成当日工作日志（错过会在启动后补做）",
    "weekly_summary": "每周日 18:30 生成周总结",
    "monthly_summary": "每月末 19:00 生成月总结",
    "knowledge": "文档入库与检索；同时控制微信文件是否自动入库",
    "wechat": "实时读取微信消息（需安装 wxauto 并登录微信 PC 版）",
}


class SkillsPage(QWidget):
    """内置技能开关（直接控制定时任务与微信/知识库行为）。"""

    def __init__(self, config: Config, scheduler=None, wechat=None):
        super().__init__()
        self.config = config
        self.scheduler = scheduler
        self.wechat = wechat
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        hint = QLabel("启用/停用内置技能，改动立即生效（定时任务会重新排定）。")
        hint.setWordWrap(True)
        hint.setObjectName("sectionTitle")
        layout.addWidget(hint)
        self.skill_list = QListWidget()
        layout.addWidget(self.skill_list)
        self.detail = QLabel("")
        self.detail.setObjectName("hint")
        self.detail.setWordWrap(True)
        layout.addWidget(self.detail)
        self.skill_list.itemChanged.connect(self._on_item_changed)
        self.skill_list.currentItemChanged.connect(self._on_current_changed)
        self.load()

    def load(self) -> None:
        self.detail.setText("")
        self.skill_list.blockSignals(True)
        self.skill_list.clear()
        for s in self.config.get("skills") or []:
            skill_id = s.get("id")
            item = QListWidgetItem(s.get("name", skill_id))
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if s.get("enabled", True) else Qt.Unchecked)
            item.setData(Qt.UserRole, skill_id)
            if skill_id in SKILL_HINTS:
                item.setToolTip(SKILL_HINTS[skill_id])
            self.skill_list.addItem(item)
        self.skill_list.blockSignals(False)

    def _on_current_changed(self, current, previous) -> None:
        if current:
            self.detail.setText(SKILL_HINTS.get(current.data(Qt.UserRole), ""))

    def _on_item_changed(self, item: QListWidgetItem) -> None:
        skill_id = item.data(Qt.UserRole)
        enabled = item.checkState() == Qt.Checked
        self.config.set_skill_enabled(skill_id, enabled)

        if skill_id == "wechat":
            self.config.update_section("wechat", enabled=enabled)
            self.config.save()
            if self.wechat is not None and not enabled and self.wechat.listening:
                self.wechat.stop_listening()
        if self.scheduler is not None:
            self.scheduler.reload_jobs()
        log.info("技能 %s -> %s", skill_id, "启用" if enabled else "停用")


class StatusPage(QWidget):
    """工作台状态概览。"""

    def __init__(self, config: Config, backup: BackupService, wechat,
                 knowledge, scheduler, messages, current_project: str):
        super().__init__()
        self.config = config
        self.backup = backup
        self.wechat = wechat
        self.knowledge = knowledge
        self.scheduler = scheduler
        self.messages = messages
        self.current_project = current_project or "—"

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)

        head = QHBoxLayout()
        title = QLabel("工作台")
        title.setObjectName("sectionTitle")
        refresh = QPushButton("刷新状态")
        head.addWidget(title)
        head.addStretch(1)
        head.addWidget(refresh)
        layout.addLayout(head)

        card = QFrame()
        card.setObjectName("card")
        form = QFormLayout(card)
        form.setContentsMargins(16, 16, 16, 16)
        self.labels: dict[str, QLabel] = {}
        for key, label in [
            ("project", "当前项目"),
            ("theme", "主题"),
            ("font", "字体"),
            ("backup_dir", "备份位置"),
            ("retention", "备份保留"),
            ("storage", "日志/图片位置"),
            ("models", "当前模型"),
            ("wechat", "微信接入"),
            ("skills", "已启用技能"),
            ("scheduler", "定时任务"),
            ("next_run", "下次运行"),
            ("knowledge", "知识库"),
            ("messages", "消息记录"),
        ]:
            value = QLabel("—")
            value.setTextInteractionFlags(Qt.TextSelectableByMouse)
            value.setWordWrap(True)
            self.labels[key] = value
            form.addRow(f"{label}：", value)
        layout.addWidget(card)
        layout.addStretch(1)

        refresh.clicked.connect(self.refresh)
        self.refresh()

    def refresh(self) -> None:
        s = self.labels
        s["project"].setText(self.current_project)
        s["theme"].setText("深色" if self.config.get("theme") == "dark" else "浅色")
        fam = self.config.get("font_family") or "系统默认"
        s["font"].setText(f"{fam} · {self.config.get('font_size')} 磅")
        s["backup_dir"].setText(str(self.backup.backup_dir()))
        retention = self.config.section("backup").get("retention_months", 12)
        s["retention"].setText(f"{retention} 个月（上限 24）")
        root_text = str(paths.storage_root())
        if paths.storage_fallback():
            root_text += "（配置的目录不可写，已回退）"
        s["storage"].setText(root_text)

        provider = model_service.active_provider(self.config)
        if provider is None:
            s["models"].setText("未配置（设置 → 模型设置）")
        else:
            cfg = provider.cfg
            stream = "流式" if self.config.chat_stream() else "非流式"
            history = self.config.chat_history_turns()
            s["models"].setText(
                f"{cfg.get('name') or cfg.get('model')} · {stream} · 历史 {history} 轮"
            )

        wstat = self.wechat.status()
        if not wstat.get("installed"):
            s["wechat"].setText("未安装 wxauto")
        elif wstat.get("last_error"):
            s["wechat"].setText(f"异常：{wstat['last_error']}")
        else:
            state = "监听中" if self.wechat.listening else "未启动"
            last = (wstat.get("last_message_at") or "").replace("T", " ")
            s["wechat"].setText(f"已安装 · {state}" + (f" · 最近消息 {last}" if last else ""))

        enabled = [x.get("name", x.get("id"))
                   for x in (self.config.get("skills") or []) if x.get("enabled")]
        s["skills"].setText("、".join(enabled) or "无")

        s["knowledge"].setText(
            f"{len(self.knowledge.list_documents())} 份"
        )
        s["messages"].setText(f"{len(self.messages.all_records())} 条")

        runs = self.scheduler.next_run_times()
        s["scheduler"].setText("每日 18:00 日志 · 每周日总结 · 每月末总结")
        if runs:
            s["next_run"].setText("；".join(f"{k} → {v}" for k, v in runs.items()))
        else:
            s["next_run"].setText("无已排定任务")


class SettingsDialog(QDialog):
    PAGES = [
        ("display", "显示设置"),
        ("data", "数据设置"),
        ("models", "模型设置"),
        ("skills", "技能"),
        ("status", "工作台"),
    ]

    def __init__(self, config: Config, backup: BackupService, app: QApplication,
                 parent=None, page: str = "display", wechat=None, knowledge=None,
                 scheduler=None, messages=None, current_project: str = ""):
        super().__init__(parent)
        self.config = config
        self.setWindowTitle("设置")
        self.resize(820, 620)

        layout = QHBoxLayout(self)
        self.nav = QListWidget()
        self.nav.setFixedWidth(140)
        self.stack = QStackedWidget()
        layout.addWidget(self.nav)
        layout.addWidget(self.stack, 1)

        context = {
            "backup": backup, "app": app, "wechat": wechat, "knowledge": knowledge,
            "scheduler": scheduler, "messages": messages,
            "current_project": current_project,
        }
        for key, label in self.PAGES:
            self.nav.addItem(label)
            self.stack.addWidget(self._build_page(key, context))

        self.nav.currentRowChanged.connect(self.stack.setCurrentIndex)
        self.stack.currentChanged.connect(lambda i: self.nav.setCurrentRow(i))
        self.select_page(page)

    def _build_page(self, key: str, ctx: dict) -> QWidget:
        if key == "display":
            return DisplayPage(self.config, ctx["app"])
        if key == "data":
            return DataPage(self.config, ctx["backup"])
        if key == "models":
            return ModelsPage(self.config)
        if key == "skills":
            return SkillsPage(self.config, ctx["scheduler"], ctx["wechat"])
        return StatusPage(self.config, ctx["backup"], ctx["wechat"], ctx["knowledge"],
                          ctx["scheduler"], ctx["messages"], ctx["current_project"])

    def select_page(self, key: str) -> None:
        for i, (k, _) in enumerate(self.PAGES):
            if k == key:
                self.nav.setCurrentRow(i)
                return
        self.nav.setCurrentRow(0)
