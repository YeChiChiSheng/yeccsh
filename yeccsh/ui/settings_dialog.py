"""设置对话框与各项设置页。"""
from __future__ import annotations

import logging
import threading
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, Signal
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
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .. import __version__, paths, secret_store
from ..config import Config
from ..services.clock import clock, resync_system_time
from ..services import fonts as font_service
from ..services import diagnostics
from ..services import models as model_service
from ..services import wxauto_license
from ..services.backup import BackupService, describe_error
from ..services.models import ProviderError
from ..services.update import UpdateChecker
from .analysis_page import LocalAnalysisPage
from .telegram_page import TelegramPage
from .wxauto_notice import WxautoNoticeDialog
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

        theme_group = QGroupBox("外观")
        tg = QHBoxLayout(theme_group)
        self.dark_rb = QRadioButton("深色")
        self.light_rb = QRadioButton("浅色")
        tg.addWidget(self.dark_rb)
        tg.addWidget(self.light_rb)
        tg.addStretch(1)
        layout.addWidget(theme_group)

        font_group = QGroupBox("界面字体")
        fg = QVBoxLayout(font_group)
        row1 = QHBoxLayout()
        row1.addWidget(QLabel("字体："))
        self.font_btn = QToolButton()
        self.font_btn.setPopupMode(QToolButton.InstantPopup)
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
        self.apply_font_btn = QPushButton("应用字体")
        self.apply_font_btn.setObjectName("primary")
        row2.addWidget(self.size_spin)
        row2.addStretch(1)
        row2.addWidget(self.apply_font_btn)
        fg.addLayout(row2)
        layout.addWidget(font_group)

        update_group = QGroupBox("更新")
        ug = QVBoxLayout(update_group)
        repo_row = QHBoxLayout()
        repo_row.addWidget(QLabel("GitHub 仓库："))
        self.repo_edit = QLineEdit()
        self.repo_edit.setPlaceholderText("owner/repo")
        self.repo_edit.setToolTip(
            "填 GitHub 仓库后，检查更新会读取它最新的正式 Release（只访问 GitHub API）"
        )
        self.check_btn = QPushButton("检查更新")
        repo_row.addWidget(self.repo_edit, 1)
        repo_row.addWidget(self.check_btn)
        ug.addLayout(repo_row)
        self.check_on_start = QCheckBox("启动时检查更新（只访问 GitHub API）")
        ug.addWidget(self.check_on_start)
        self.status_label = QLabel()
        self.status_label.setObjectName("hint")
        self.status_label.setWordWrap(True)
        ug.addWidget(self.status_label)
        layout.addWidget(update_group)
        layout.addStretch(1)

        self._update_checker = UpdateChecker(self)
        self._update_checker.finished.connect(self._on_update_result)

        self.load()
        self.dark_rb.toggled.connect(self._on_theme_toggled)
        self.light_rb.toggled.connect(self._on_theme_toggled)
        self.apply_font_btn.clicked.connect(self._apply_font)
        self.check_btn.clicked.connect(self._check_update)
        self.repo_edit.editingFinished.connect(self._on_repo_changed)
        self.check_on_start.toggled.connect(self._on_check_on_start)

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
        update_cfg = self.config.section("update")
        self.repo_edit.setText(str(update_cfg.get("repo") or ""))
        self.check_on_start.setChecked(bool(update_cfg.get("check_on_start", False)))
        self.status_label.setText(f"当前版本 {__version__}")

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

    # ---- 检查更新 -------------------------------------------------------
    def _save_update_cfg(self, **kw) -> None:
        self.config.update_section("update", **kw)
        self.config.save()

    def hideEvent(self, event) -> None:
        """页面被隐藏（切页/关窗口）时兜底保存仓库名：编辑框有焦点时
        editingFinished 一般会发，但用户直接关窗口时不一定。"""
        super().hideEvent(event)
        if not hasattr(self, "repo_edit"):
            return  # 构造过程中就被隐藏（极早期），控件还没建好
        repo = self.repo_edit.text().strip()
        if repo != str(self.config.section("update").get("repo") or ""):
            self._save_update_cfg(repo=repo)

    def _on_repo_changed(self) -> None:
        self._save_update_cfg(repo=self.repo_edit.text().strip())

    def _on_check_on_start(self, checked: bool) -> None:
        self._save_update_cfg(check_on_start=checked)

    def _check_update(self) -> None:
        repo = self.repo_edit.text().strip()
        self._save_update_cfg(repo=repo)
        self.check_btn.setEnabled(False)
        self.status_label.setText("正在检查…")
        if not self._update_checker.check_async(__version__, repo):
            # 已有一次检查在跑（连点了按钮），保持按钮可用，等那次结果回来
            self.check_btn.setEnabled(True)
            self.status_label.setText("正在检查中，请稍候…")

    def _on_update_result(self, result: dict) -> None:
        """后台线程的检查结果回到界面线程（信号已排队，这里不再碰网络）。"""
        try:
            self.check_btn.setEnabled(True)
            if not isinstance(result, dict):
                self.status_label.setText("检查更新失败：返回数据格式不正确")
                return
            error = str(result.get("error") or "")
            if error:
                self.status_label.setText(error)
                return
            current = str(result.get("current") or __version__)
            if result.get("available"):
                latest = str(result.get("latest") or "")
                self.status_label.setText(f"发现新版本 {latest}（当前 {current}）")
                self._notify_new_version(latest, current, str(result.get("url") or ""))
                return
            self.status_label.setText(f"已是最新版本 {current}")
        except RuntimeError:
            log.debug("设置页已销毁，更新检查结果不再回传")

    def _notify_new_version(self, latest: str, current: str, url: str) -> None:
        """弹窗告知新版本；正文里的下载地址可选中复制，不自动打开浏览器。"""
        text = f"发现新版本 {latest}（当前 {current}）。"
        if url:
            text += f"\n\n下载地址（可选中复制）：\n{url}"
        box = QMessageBox(self)
        box.setWindowTitle("发现新版本")
        box.setIcon(QMessageBox.Information)
        box.setText(text)
        box.setTextInteractionFlags(Qt.TextSelectableByMouse)
        box.setStandardButtons(QMessageBox.Ok)
        box.exec()


class DataPage(QWidget):
    """备份 / 恢复 / 保留时长 / 备份位置 / 存储位置 / 隐私 / 微信授权 / 导出（含诊断包）。"""

    _clock_job_done = Signal(dict)
    # 授权检测与激活都在后台线程做（import wxautox4 会初始化 UI 自动化），结果经信号回界面线程
    _license_check_done = Signal(str)
    _license_activate_done = Signal(bool, str)

    def __init__(self, config: Config, backup: BackupService, messages=None,
                 on_data_changed=None):
        super().__init__()
        self._clock_job_done.connect(self._on_clock_job_done)
        self._license_check_done.connect(self._on_license_check_done)
        self._license_activate_done.connect(self._on_license_activate_done)
        self.config = config
        self.backup = backup
        self.messages = messages
        self._on_data_changed = on_data_changed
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

        self.include_knowledge_cb = QCheckBox("备份时包含知识库原件（占空间较大时可以关掉）")
        rg.addRow("", self.include_knowledge_cb)

        encryption_row = QHBoxLayout()
        self.encrypt_cb = QCheckBox("使用 AES-256 加密备份")
        self.password_btn = QPushButton("修改密码…")
        encryption_row.addWidget(self.encrypt_cb)
        encryption_row.addWidget(self.password_btn)
        encryption_row.addStretch(1)
        rg.addRow("备份加密：", encryption_row)
        self.encryption_hint = QLabel()
        self.encryption_hint.setObjectName("hint")
        self.encryption_hint.setWordWrap(True)
        rg.addRow("", self.encryption_hint)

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
        self.require_dpapi_cb = QCheckBox("禁止系统加密不可用时明文保存凭据")
        self.dpapi_hint = QLabel()
        self.dpapi_hint.setWordWrap(True)
        pg.addWidget(self.require_dpapi_cb)
        pg.addWidget(self.dpapi_hint)
        layout.addWidget(privacy_group)

        wechat_group = QGroupBox("微信授权（wxautox4 Plus）")
        wg = QVBoxLayout(wechat_group)
        wechat_hint = QLabel(
            "发行版不内置 wxauto4/wxautox4。请先安装并登录微信 PC 版，"
            "再到 wxauto.org 购买激活码套餐。"
        )
        wechat_hint.setObjectName("hint")
        wechat_hint.setWordWrap(True)
        wg.addWidget(wechat_hint)

        license_row = QHBoxLayout()
        self.activation_edit = QLineEdit()
        self.activation_edit.setEchoMode(QLineEdit.Password)
        self.activation_edit.setPlaceholderText("粘贴激活码套餐")
        self.activation_edit.setToolTip("激活码保存在本机，凭据保护方式见上方隐私设置")
        self.activation_save_btn = QPushButton("保存并激活")
        self.license_notice_btn = QPushButton("查看授权说明")
        license_row.addWidget(self.activation_edit, 1)
        license_row.addWidget(self.activation_save_btn)
        license_row.addWidget(self.license_notice_btn)
        wg.addLayout(license_row)

        self.license_status_label = QLabel("正在检测授权状态…")
        self.license_status_label.setObjectName("hint")
        self.license_status_label.setWordWrap(True)
        wg.addWidget(self.license_status_label)
        layout.addWidget(wechat_group)

        diag_group = QGroupBox("反馈问题")
        dg = QHBoxLayout(diag_group)
        self.diagnostics_btn = QPushButton("导出诊断包…")
        self.diagnostics_btn.setToolTip(
            "把环境信息、脱敏后的配置与脱敏后的日志打包成一个 zip，方便发给开发者定位问题"
        )
        diag_hint = QLabel("包含脱敏日志和配置摘要。分享前请检查日志中的路径、联系人等信息。")
        diag_hint.setObjectName("hint")
        diag_hint.setWordWrap(True)
        dg.addWidget(self.diagnostics_btn)
        dg.addWidget(diag_hint, 1)
        layout.addWidget(diag_group)

        clock_group = QGroupBox("时间校准")
        cg = QVBoxLayout(clock_group)
        self.clock_status_label = QLabel("尚未校准")
        self.clock_status_label.setObjectName("hint")
        self.clock_status_label.setWordWrap(True)
        cg.addWidget(self.clock_status_label)

        cg.addWidget(QLabel("软件内的时间基准："))
        self.clock_system_rb = QRadioButton("跟随系统时间（记录与系统时钟一致，推荐）")
        self.clock_network_rb = QRadioButton("使用网络时间偏移（本机时钟改不动时用）")
        cg.addWidget(self.clock_system_rb)
        cg.addWidget(self.clock_network_rb)

        self.clock_sync_cb = QCheckBox("启动时读取标准时间，核对本机时钟")
        self.clock_fix_cb = QCheckBox("偏差过大时校正系统时钟（需管理员权限）")
        cg.addWidget(self.clock_sync_cb)
        cg.addWidget(self.clock_fix_cb)
        clock_row = QHBoxLayout()
        clock_row.addWidget(QLabel("提醒阈值："))
        self.clock_threshold_spin = QSpinBox()
        self.clock_threshold_spin.setRange(5, 3600)
        self.clock_threshold_spin.setSuffix(" 秒")
        self.clock_threshold_spin.setButtonSymbols(QSpinBox.NoButtons)
        self.clock_threshold_spin.setToolTip("与网络时间的偏差超过这个值才提醒")
        self.clock_sync_btn = QPushButton("立即校准")
        self.clock_fix_btn = QPushButton("同步系统时钟")
        clock_row.addWidget(self.clock_threshold_spin)
        clock_row.addStretch(1)
        clock_row.addWidget(self.clock_sync_btn)
        clock_row.addWidget(self.clock_fix_btn)
        cg.addLayout(clock_row)
        layout.addWidget(clock_group)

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

        self.load()
        self.backup_btn.clicked.connect(self._do_backup)
        self.restore_btn.clicked.connect(self._do_restore)
        self.export_btn.clicked.connect(self._do_export)
        self.diagnostics_btn.clicked.connect(self._do_export_diagnostics)
        self.dir_btn.clicked.connect(self._choose_dir)
        self.storage_btn.clicked.connect(self._choose_storage)
        self.refresh_list_btn.clicked.connect(self._refresh_list)
        self.delete_backup_btn.clicked.connect(self._delete_backup)
        self.retention_spin.valueChanged.connect(self._on_retention)
        self.include_knowledge_cb.toggled.connect(self._on_include_knowledge)
        self.encrypt_cb.clicked.connect(self._set_backup_encryption)
        self.password_btn.clicked.connect(lambda: self._set_backup_encryption(True))
        self.require_dpapi_cb.clicked.connect(self._set_require_dpapi)
        self.dir_edit.editingFinished.connect(self._on_dir)
        self.storage_edit.editingFinished.connect(self._on_storage)
        self.log_content_cb.toggled.connect(self._on_log_content)
        self.export_msgs_cb.toggled.connect(self._on_export_msgs)
        self.clock_sync_cb.toggled.connect(self._on_clock_sync_toggled)
        self.clock_fix_cb.toggled.connect(self._on_clock_fix_toggled)
        self.clock_system_rb.toggled.connect(self._on_clock_source)
        self.clock_threshold_spin.valueChanged.connect(self._on_clock_threshold)
        self.clock_sync_btn.clicked.connect(self._do_clock_sync)
        self.clock_fix_btn.clicked.connect(self._do_fix_system_time)
        self.activation_save_btn.clicked.connect(self._do_activate)
        self.license_notice_btn.clicked.connect(self._show_license_notice)
        self._start_license_check()

    def _update_backup_cfg(self, **kw) -> None:
        self.config.update_section("backup", **kw)
        self.config.save()

    def load(self) -> None:
        cfg = self.config.section("backup")
        self.retention_spin.setValue(int(cfg.get("retention_months", 12)))
        self.include_knowledge_cb.setChecked(bool(cfg.get("include_knowledge", True)))
        self._refresh_protection()
        self.dir_edit.setText(cfg.get("dir", ""))
        self.storage_edit.setText(self.config.storage_root())
        self.log_content_cb.setChecked(self.config.log_message_content())
        self.export_msgs_cb.setChecked(
            bool(self.config.section("privacy").get("export_messages", True))
        )
        self._refresh_storage_hint()
        self._refresh_list()
        self._load_clock_settings()
        self._load_license_settings()

    def _on_include_knowledge(self, checked: bool) -> None:
        self._update_backup_cfg(include_knowledge=checked)

    def _refresh_protection(self) -> None:
        cfg = self.config.section("backup")
        encrypted = bool(cfg.get("encrypt"))
        self.encrypt_cb.setChecked(encrypted)
        self.password_btn.setEnabled(encrypted)
        if encrypted and not cfg.get("password"):
            self.encryption_hint.setText("无法读取备份密码。请重新设置密码后再备份。")
        elif encrypted:
            self.encryption_hint.setText(
                "新备份将加密文件内容，文件名仍可见。旧备份仍需原密码，请妥善保存。"
            )
        else:
            self.encryption_hint.setText("普通 ZIP 未加密，可能包含聊天记录和知识库。请妥善保管。")
        strict = bool(self.config.section("privacy").get("require_dpapi"))
        self.require_dpapi_cb.setChecked(strict)
        if secret_store.protection_available():
            self.dpapi_hint.setText("Windows 凭据加密（DPAPI）可用。")
        elif strict:
            self.dpapi_hint.setText("⚠ Windows DPAPI 不可用，已阻止明文保存凭据。")
        else:
            self.dpapi_hint.setText("⚠ Windows DPAPI 不可用，部分凭据可能以明文保存。")

    def _save_protection(self, section: str, **changes) -> None:
        old = self.config.section(section)
        try:
            self.config.update_section(section, **changes)
            self.config.save()
        except Exception as exc:
            self.config.update_section(section, **{key: old.get(key) for key in changes})
            QMessageBox.warning(self, "保存失败", f"已保留原设置。\n{exc}")

    def _set_require_dpapi(self, checked: bool) -> None:
        self._save_protection("privacy", require_dpapi=checked)
        self._refresh_protection()

    def _set_backup_encryption(self, enabled: bool) -> None:
        try:
            if not enabled:
                confirm = QMessageBox.question(
                    self, "关闭备份加密",
                    "将清除本机保存的备份密码，此后的新备份不再加密。"
                    "已有加密备份仍需原密码才能恢复。确定关闭吗？",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
                )
                if confirm == QMessageBox.Yes:
                    self._save_protection("backup", encrypt=False, password="")
                return
            if not secret_store.protection_available():
                QMessageBox.warning(self, "无法保存备份密码", "请先恢复 Windows DPAPI 加密功能。")
                return
            password, accepted = QInputDialog.getText(
                self, "设置备份密码",
                "请输入新密码。密码仅用于新备份，遗失后无法找回。", QLineEdit.Password,
            )
            if not accepted:
                return
            if not password.strip():
                QMessageBox.warning(self, "未保存", "备份密码不能为空。")
                return
            repeat, accepted = QInputDialog.getText(
                self, "确认备份密码", "请再次输入新密码。", QLineEdit.Password,
            )
            if not accepted:
                return
            if repeat != password:
                QMessageBox.warning(self, "未保存", "两次输入的密码不一致，请重新设置。")
                return
            self._save_protection("backup", encrypt=True, password=password)
        finally:
            self._refresh_protection()

    # ---- 时间校准 -------------------------------------------------------
    def _load_clock_settings(self) -> None:
        section = self.config.section("clock")
        if str(section.get("source", "system")) == "network":
            self.clock_network_rb.setChecked(True)
        else:
            self.clock_system_rb.setChecked(True)
        self.clock_sync_cb.setChecked(bool(section.get("sync_on_start", True)))
        self.clock_fix_cb.setChecked(bool(section.get("fix_system_time", True)))
        try:
            threshold = int(section.get("notice_threshold", 60))
        except (TypeError, ValueError):
            threshold = 60
        self.clock_threshold_spin.setValue(max(5, min(3600, threshold)))
        self._refresh_clock_status()

    def _refresh_clock_status(self) -> None:
        status = clock.status()
        mode = status["mode_text"]
        if not status["synced"]:
            detail = (f"（上次失败：{status['error']}）" if status["error"]
                      else "（正在后台核对…）")
            self.clock_status_label.setText(f"尚未校准　·　基准：{mode}{detail}")
            return
        when = (status["synced_at"] or "").replace("T", " ")
        self.clock_status_label.setText(
            f"基准：{mode}　·　{status['offset_text']}　·　"
            f"核对时间 {when}（来源 {status['source']}）"
        )

    def _on_clock_source(self, checked: bool = False) -> None:
        if self.clock_network_rb.isChecked():
            mode = "network"
        elif self.clock_system_rb.isChecked():
            mode = "system"
        else:
            return  # 单选切换过程中的空档，忽略
        self._update_clock_cfg(source=mode)
        clock.set_mode(mode)
        self._refresh_clock_status()

    def _update_clock_cfg(self, **kw) -> None:
        self.config.update_section("clock", **kw)
        self.config.save()

    def _on_clock_sync_toggled(self, checked: bool) -> None:
        self._update_clock_cfg(sync_on_start=checked)

    def _on_clock_fix_toggled(self, checked: bool) -> None:
        self._update_clock_cfg(fix_system_time=checked)

    def _on_clock_threshold(self, value: int) -> None:
        self._update_clock_cfg(notice_threshold=value)

    def _do_clock_sync(self) -> None:
        """网络校准最长 10 秒：放后台线程，界面不冻结。"""
        self.clock_sync_btn.setEnabled(False)
        self.clock_status_label.setText("正在读取网络标准时间…")
        threading.Thread(target=self._clock_sync_worker, name="clock-sync-ui",
                         daemon=True).start()

    def _clock_sync_worker(self) -> None:
        try:
            ok = clock.sync()
            status = clock.status()
            payload = {"kind": "sync", "ok": ok,
                       "offset": status["offset_text"],
                       "error": clock.last_error()}
        except Exception as exc:
            payload = {"kind": "sync", "ok": False, "error": str(exc)}
        try:
            self._clock_job_done.emit(payload)
        except RuntimeError:
            log.debug("设置页已销毁，时间校准结果不再回传")

    def _do_fix_system_time(self) -> None:
        confirm = QMessageBox.question(
            self, "同步系统时钟",
            "这会调用 Windows 时间服务（w32tm /resync）修改系统时钟，需要管理员权限。\n"
            "是否继续？"
        )
        if confirm != QMessageBox.Yes:
            return
        self.clock_fix_btn.setEnabled(False)
        self.clock_status_label.setText("正在同步系统时钟（最长 30 秒）…")
        threading.Thread(target=self._clock_fix_worker, name="clock-fix-ui",
                         daemon=True).start()

    def _clock_fix_worker(self) -> None:
        try:
            ok, message = resync_system_time()
            if ok:
                # 系统时钟已改：清掉偏移，再按新的系统时间校准一次
                clock.reset()
                clock.sync()
            payload = {"kind": "fix", "ok": ok, "message": message}
        except Exception as exc:
            payload = {"kind": "fix", "ok": False, "message": str(exc)}
        try:
            self._clock_job_done.emit(payload)
        except RuntimeError:
            log.debug("设置页已销毁，系统时钟同步结果不再回传")

    def _on_clock_job_done(self, payload: dict) -> None:
        self.clock_sync_btn.setEnabled(True)
        self.clock_fix_btn.setEnabled(True)
        self._refresh_clock_status()
        if payload.get("kind") == "sync":
            if payload.get("ok"):
                QMessageBox.information(self, "校准完成", payload.get("offset") or "")
            else:
                QMessageBox.warning(
                    self, "校准失败",
                    f"没能取到网络时间，继续使用本机时间。\n{payload.get('error') or ''}")
            return
        if payload.get("ok"):
            QMessageBox.information(self, "系统时钟已同步",
                                    payload.get("message") or "")
        else:
            QMessageBox.warning(self, "同步失败", payload.get("message") or "")

    # ---- 微信授权（wxautox4 激活码套餐） ---------------------------------
    def _load_license_settings(self) -> None:
        self.activation_edit.setText(wxauto_license.activation_code(self.config))

    def _start_license_check(self) -> None:
        """后台探测授权状态：CLI 子进程可能慢，绝不能在界面线程同步跑。"""
        self.license_status_label.setText("正在检测授权状态…")
        threading.Thread(target=self._license_check_worker, name="wxauto-license-check",
                         daemon=True).start()

    def _license_check_worker(self) -> None:
        try:
            ok, message = wxauto_license.check_activation()
        except Exception as exc:
            ok, message = False, f"检测失败（{exc}）"
        detail = message or ("已激活" if ok else "未激活")
        # 成功与失败都按「授权状态：<原因>」展示，避免把「无法检测」误报成「未激活」
        try:
            self._license_check_done.emit(f"授权状态：{detail}")
        except RuntimeError:
            log.debug("设置页已销毁，微信授权状态不再回填")

    def _on_license_check_done(self, text: str) -> None:
        try:
            self.license_status_label.setText(text)
        except RuntimeError:
            log.debug("设置页已销毁，微信授权状态不再回填")

    def _do_activate(self) -> None:
        """先保存激活码（落盘加密），再在后台线程尝试激活；激活本身不影响保存。"""
        code = self.activation_edit.text().strip()
        if not code:
            QMessageBox.information(self, "提示", "请先粘贴激活码套餐。")
            return
        try:
            self.config.update_section("wechat", activation_code=code)
            self.config.save()
        except Exception as exc:
            log.warning("保存微信激活码失败：%s", exc)
            QMessageBox.warning(self, "保存失败", f"激活码没能保存：\n{exc}")
            return
        self.activation_save_btn.setEnabled(False)
        self.license_notice_btn.setEnabled(False)
        self.license_status_label.setText("正在激活…")
        threading.Thread(target=self._license_activate_worker, args=(code,),
                         name="wxauto-license-activate", daemon=True).start()

    def _license_activate_worker(self, code: str) -> None:
        try:
            ok, message = wxauto_license.activate(code)
        except Exception as exc:
            ok, message = False, f"激活失败（{exc}）"
        try:
            self._license_activate_done.emit(bool(ok), str(message))
        except RuntimeError:
            log.debug("设置页已销毁，微信激活结果不再回传")

    def _on_license_activate_done(self, ok: bool, message: str) -> None:
        try:
            self.activation_save_btn.setEnabled(True)
            self.license_notice_btn.setEnabled(True)
            if ok:
                self.license_status_label.setText("激活成功，重启软件后生效")
                if self._ask_restart(message):
                    wxauto_license.restart_application()
                return
            self.license_status_label.setText(f"激活未完成 · {message}")
            QMessageBox.warning(
                self, "激活未完成",
                f"{message}\n\n激活码已保存，可稍后重启软件或再点一次「保存并激活」重试。"
            )
        except RuntimeError:
            log.debug("设置页已销毁，微信激活结果不再回调")

    def _ask_restart(self, message: str = "") -> bool:
        """激活成功后问要不要立刻重启；返回是否选择「立即重启」。"""
        box = QMessageBox(self)
        box.setWindowTitle("激活成功")
        box.setIcon(QMessageBox.Information)
        box.setText("激活成功，请重启软件生效。")
        if message:
            box.setInformativeText(message[:300])
        restart_btn = box.addButton("立即重启", QMessageBox.AcceptRole)
        later_btn = box.addButton("稍后", QMessageBox.RejectRole)
        box.setDefaultButton(later_btn)
        box.exec()
        return box.clickedButton() is restart_btn

    def _show_license_notice(self) -> None:
        """「查看授权说明」：不管是否已提醒过，用户主动点就再展示一次。"""
        WxautoNoticeDialog(self.config, self).exec()

    def _refresh_storage_hint(self) -> None:
        if paths.storage_fallback():
            self.storage_hint.setText(
                f"⚠ {paths.storage_note()}（当前实际使用 {paths.storage_root()}）"
            )
        else:
            self.storage_hint.setText(f"当前使用：{paths.storage_root()}")

    def _on_retention(self, value: int) -> None:
        self._update_backup_cfg(retention_months=value)

    def _on_dir(self) -> None:
        self._update_backup_cfg(dir=self.dir_edit.text().strip())

    def _on_storage(self) -> None:
        text = self.storage_edit.text().strip() or paths.DEFAULT_STORAGE_ROOT
        if text == self.config.storage_root() and Path(text) == paths.storage_root():
            return  # 没改动：不写盘、不弹框
        self.storage_edit.setText(text)
        self.config.update_section("storage", root=text)
        self.config.save()
        root = paths.set_storage_root(text)
        self._refresh_storage_hint()
        QMessageBox.information(
            self, "存储位置已更新",
            f"日志与图片将写入：\n{root}\n\n"
            "已打开的日志文件会在重启后切换到新位置；"
            "历史日志仍留在原目录，不会自动搬移。"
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
            protection = ("文件内容已加密。" if self.config.section("backup").get("encrypt")
                          else "此备份未加密，请妥善保管。")
            QMessageBox.information(self, "备份完成", f"已备份到：\n{p}\n\n{protection}")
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
        try:
            encrypted = self.backup.is_encrypted(path)
        except Exception as exc:
            QMessageBox.critical(self, "无法打开备份", str(exc))
            return
        password = None
        if encrypted:
            password, accepted = QInputDialog.getText(
                self, "恢复加密备份", "请输入创建这份备份时使用的密码。", QLineEdit.Password,
            )
            if not accepted:
                return
            if not password:
                QMessageBox.warning(self, "未恢复", "备份密码不能为空。")
                return
        if self.config.section("backup").get("encrypt"):
            safety_note = "恢复前的安全备份将使用本机当前设置的备份密码加密。"
        elif encrypted:
            safety_note = "恢复前的安全备份将使用本次输入的密码加密，请妥善保存密码。"
        else:
            safety_note = "恢复前将自动生成一份未加密的安全备份。"
        confirm = QMessageBox.question(
            self, "确认恢复",
            "将用备份覆盖对应的消息记录、活动日志和知识库文件，并补回缺失的项目和话题。"
            "保留本机当前的模型设置、API Key 和其他偏好。\n\n"
            f"{safety_note}\n\n是否继续？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if confirm != QMessageBox.Yes:
            return
        try:
            safety = self.backup.restore(path, password=password)
        except ValueError as exc:
            QMessageBox.critical(self, "恢复失败", str(exc))
            return
        except Exception as exc:
            log.exception("恢复失败")
            QMessageBox.critical(self, "恢复失败", describe_error(exc))
            return
        if self.messages is not None:
            self.messages.reload()
        if self._on_data_changed is not None:
            self._on_data_changed()
        self._refresh_list()
        report = self.backup.last_report
        detail = f"已恢复 {report.get('restored', 0)} 个文件"
        if report.get("skipped"):
            detail += f"，跳过 {report.get('skipped')} 个"
        warn = ""
        if report.get("warnings"):
            warn = "\n\n注意事项：\n- " + "\n- ".join(report["warnings"][:5])
        QMessageBox.information(
            self, "恢复完成",
            f"{detail}。\n恢复前安全备份：\n{safety}{warn}"
        )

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

    def _do_export_diagnostics(self) -> None:
        """导出诊断包：只含脱敏后的环境/配置/日志，同步写（日志不大，几十秒内）。"""
        default = str(Path.home() / f"yeccsh-diagnostics-{datetime.now():%Y%m%d}.zip")
        path, _ = QFileDialog.getSaveFileName(
            self, "导出诊断包", default, "Zip 压缩包 (*.zip)"
        )
        if not path:
            return
        try:
            total = diagnostics.total_log_bytes()
        except Exception:  # 统计只是提示用，失败就不提示
            log.debug("统计日志大小失败", exc_info=True)
            total = 0
        if total > diagnostics.WARN_LOG_BYTES:
            confirm = QMessageBox.question(
                self, "日志较大",
                f"日志共约 {total / 1024 / 1024:.0f} MB，导出需要一点时间。\n是否继续？"
            )
            if confirm != QMessageBox.Yes:
                return
        try:
            result = diagnostics.export_bundle(path, self.config)
        except Exception as exc:
            log.exception("导出诊断包失败")
            QMessageBox.critical(self, "导出诊断包失败", describe_error(exc))
            return
        QMessageBox.information(
            self, "诊断包已导出",
            f"已导出到：\n{result['path']}\n\n"
            f"包含 {result['files']} 个文件，含脱敏日志和配置摘要。\n"
            "分享前请检查日志中的路径、联系人、文件名和其他个人信息。"
        )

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
        self.load()
        self.stream_cb.toggled.connect(self._on_stream_toggled)
        self.history_spin.valueChanged.connect(self._on_history_changed)

    def _providers(self) -> list[dict]:
        return self.config.get("providers") or []

    def load(self) -> None:
        active = self.config.get("active_provider") or ""
        self.provider_list.blockSignals(True)
        self.provider_list.clear()
        providers = self._providers()
        for p in providers:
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
        if not (0 <= row < len(providers)):
            return
        removed = providers.pop(row)
        self.config.set("providers", providers)
        if self.config.get("active_provider") == removed.get("id") or not providers:
            # 保持「当前使用」与列表一致：删掉当前项后指向第一个（或清空）
            first_id = providers[0].get("id", "") if providers else ""
            self.config.set("active_provider", first_id)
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
    "daily_log": "每天 18:00 生成当日工作日志；错过的会在启动后补做",
    "auto_backup": "每天 18:05 自动备份数据，并按保留期清理旧备份",
    "weekly_summary": "每周日 18:30 生成周总结；错过会在启动后补做",
    "monthly_summary": "每月末 19:00 生成月总结；上月缺失会在启动后补做",
    "knowledge": "文档入库、正文索引与检索；同时控制微信文件是否自动入库",
    "wechat": "实时读取微信消息（需安装 wxauto 并登录微信 PC 版）",
}


class SkillsPage(QWidget):
    """内置技能开关（直接控制定时任务、备份与微信/知识库行为）。"""

    def __init__(self, config: Config, scheduler=None, wechat=None, knowledge=None,
                 wechat_switch=None):
        super().__init__()
        self.config = config
        self.scheduler = scheduler
        self.wechat = wechat
        self.knowledge = knowledge
        self._wechat_switch = wechat_switch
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

    def _set_checked(self, skill_id: str, enabled: bool) -> None:
        self.skill_list.blockSignals(True)
        for i in range(self.skill_list.count()):
            item = self.skill_list.item(i)
            if item.data(Qt.UserRole) == skill_id:
                item.setCheckState(Qt.Checked if enabled else Qt.Unchecked)
        self.skill_list.blockSignals(False)
        self.config.set_skill_enabled(skill_id, enabled)

    def _on_item_changed(self, item: QListWidgetItem) -> None:
        skill_id = item.data(Qt.UserRole)
        enabled = item.checkState() == Qt.Checked
        self.config.set_skill_enabled(skill_id, enabled)

        if skill_id == "wechat":
            # 微信开关是「立即可用」的：未安装或启动失败时把勾选回滚，不留下假状态
            if enabled and self._wechat_switch is not None:
                if not self._wechat_switch(True):
                    self._set_checked("wechat", False)
                    self.config.update_section("wechat", enabled=False)
                    self.config.save()
                    return
            elif not enabled:
                if self._wechat_switch is not None:
                    self._wechat_switch(False)
            self.config.update_section("wechat", enabled=enabled)
            self.config.save()

        if self.scheduler is not None:
            self.scheduler.reload_jobs()
        log.info("技能 %s -> %s", skill_id, "启用" if enabled else "停用")


class StatusPage(QWidget):
    """工作台状态概览。"""

    _count_ready = Signal(str)

    def __init__(self, config: Config, backup: BackupService, wechat,
                 knowledge, scheduler, messages, current_project: str):
        super().__init__()
        self._counting = False
        self._count_ready.connect(self._on_count_ready)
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
        refresh = QPushButton("刷新状态")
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

        if not self.wechat.installed_checked():
            # wxauto 的导入会初始化 UIA，可能卡很久：不能在设置界面同步探测
            s["wechat"].setText("检测中…（后台探测 wxauto，稍后刷新）")
        else:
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

        stats = self.knowledge.stats()
        s["knowledge"].setText(
            f"{stats['total']} 份（已索引正文 {stats['indexed']} 份"
            + (f"，未索引 {stats['missing']} 份" if stats["missing"] else "")
            + "）"
        )
        if self.messages is None:
            s["messages"].setText("—")
        else:
            cached = self.messages.cached_total_count()
            if cached is None:
                # 首次统计要扫整份 JSONL：后台算，别让设置窗口卡住
                s["messages"].setText("统计中…")
                if not self._counting:
                    self._counting = True
                    threading.Thread(target=self._count_worker, name="msg-count",
                                     daemon=True).start()
            else:
                s["messages"].setText(f"{cached} 条")

        runs = self.scheduler.next_run_times()
        scheduled = [k for k in runs if k != "catch_up"]
        s["scheduler"].setText(
            "；".join(f"{k} → {runs[k]}" for k in scheduled) if scheduled else "无已排定任务"
        )
        s["next_run"].setText(
            f"补做检查：{runs.get('catch_up', '未排定')}" if "catch_up" in runs else "—"
        )

    def _count_worker(self) -> None:
        try:
            total = self.messages.total_count()
            text = f"{total} 条"
        except Exception as exc:
            log.warning("统计消息条数失败：%s", exc)
            text = "统计失败"
        try:
            self._count_ready.emit(text)
        except RuntimeError:
            log.debug("设置页已销毁，消息条数不再回填")

    def _on_count_ready(self, text: str) -> None:
        self._counting = False
        label = self.labels.get("messages")
        if label is not None:
            label.setText(text)


class _SettingsStack(QStackedWidget):
    """只按当前页计算滚动范围，避免较长的数据页撑开其他页面。"""

    def minimumSizeHint(self):
        page = self.currentWidget()
        return page.minimumSizeHint() if page else super().minimumSizeHint()

    def heightForWidth(self, width):
        page = self.currentWidget()
        return page.heightForWidth(width) if page else -1


class SettingsDialog(QDialog):
    PAGES = [
        ("display", "显示设置"),
        ("data", "数据设置"),
        ("models", "模型设置"),
        ("analysis", "本地分析"),
        ("telegram", "Telegram"),
        ("tools", "Agent 工具"),
        ("mcp", "MCP 服务"),
        ("skills", "技能"),
        ("status", "工作台"),
    ]

    def __init__(self, config: Config, backup: BackupService, app: QApplication,
                 parent=None, page: str = "display", wechat=None, knowledge=None,
                 scheduler=None, messages=None, current_project: str = "",
                 wechat_switch=None, telegram=None, telegram_listen=None):
        super().__init__(parent)
        self.config = config
        self._knowledge = knowledge
        # 恢复备份等会改动磁盘数据的操作会把它置为 True，主窗口据此重载缓存
        self.data_changed = False
        self.setWindowTitle("设置")
        self.resize(920, 640)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.nav = QListWidget()
        self.nav.setObjectName("settingsNav")
        self.nav.setAccessibleName("设置分类")
        self.nav.setMinimumWidth(160)
        self.nav.setMaximumWidth(220)
        layout.addWidget(self.nav, 1)

        detail = QVBoxLayout()
        detail.setContentsMargins(8, 20, 8, 8)
        detail.setSpacing(0)
        title = QLabel()
        title.setObjectName("pageTitle")
        title.setContentsMargins(16, 0, 16, 0)
        detail.addWidget(title)
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.viewport().setAutoFillBackground(False)
        self.stack = _SettingsStack()
        scroll.setWidget(self.stack)
        self.stack.setAutoFillBackground(False)
        detail.addWidget(scroll, 1)
        layout.addLayout(detail, 4)

        context = {
            "backup": backup, "app": app, "wechat": wechat, "knowledge": knowledge,
            "scheduler": scheduler, "messages": messages,
            "current_project": current_project, "wechat_switch": wechat_switch,
            "telegram": telegram, "telegram_listen": telegram_listen,
        }
        for key, label in self.PAGES:
            self.nav.addItem(label)
            self.stack.addWidget(self._build_page(key, context))

        def show_page(index: int) -> None:
            self.stack.setCurrentIndex(index)
            title.setText(self.PAGES[index][1])
            self.stack.updateGeometry()
            scroll.verticalScrollBar().setValue(0)
            scroll.horizontalScrollBar().setValue(0)

        self.nav.currentRowChanged.connect(show_page)
        self.stack.currentChanged.connect(self.nav.setCurrentRow)
        self.select_page(page)

    def _mark_data_changed(self) -> None:
        self.data_changed = True
        # 恢复出来的知识库清单可能是旧格式，且正文缓存还指向恢复前的内容
        if self._knowledge is not None:
            try:
                self._knowledge.reset_cache()
                self._knowledge.migrate()
            except Exception:
                log.exception("恢复后刷新知识库状态失败")

    def _build_page(self, key: str, ctx: dict) -> QWidget:
        if key == "display":
            return DisplayPage(self.config, ctx["app"])
        if key == "data":
            return DataPage(self.config, ctx["backup"], ctx["messages"],
                            self._mark_data_changed)
        if key == "models":
            return ModelsPage(self.config)
        if key == "analysis":
            return LocalAnalysisPage(self.config, ctx["messages"])
        if key == "telegram":
            service = ctx.get("telegram")
            if service is None:
                return QLabel("Telegram 服务不可用（请从主界面打开设置）")
            page = TelegramPage(self.config, service)
            page.set_listen_action(ctx.get("telegram_listen"))
            return page
        if key == "tools":
            return ToolsPage(self.config)
        if key == "mcp":
            from .mcp_page import MCPPage
            return MCPPage(self.config, getattr(self.parent(), "mcp_client", None))
        if key == "skills":
            return SkillsPage(self.config, ctx["scheduler"], ctx["wechat"],
                              ctx["knowledge"], ctx["wechat_switch"])
        return StatusPage(self.config, ctx["backup"], ctx["wechat"], ctx["knowledge"],
                          ctx["scheduler"], ctx["messages"], ctx["current_project"])

    def select_page(self, key: str) -> None:
        for i, (k, _) in enumerate(self.PAGES):
            if k == key:
                self.nav.setCurrentRow(i)
                return
        self.nav.setCurrentRow(0)


TOOL_HINTS = {
    "list_dir": "列出文件与子目录",
    "read_file": "读取文本（最大 1 MB，最多 8000 字）",
    "search_knowledge": "检索知识库文档",
    "list_projects": "查看项目与话题数量",
    "recent_activity": "查看近期活动记录",
    "write_file": "写入或追加文件",
    "run_command": "执行命令（30 秒超时）",
    "send_wechat_message": "发送微信消息",
}

_READ_TOOLS = ["list_dir", "read_file", "search_knowledge", "list_projects", "recent_activity"]
_WRITE_TOOLS = ["write_file", "run_command", "send_wechat_message"]


class ToolsPage(QWidget):
    """Agent 工具开关：只读默认开，有副作用的默认关且逐次确认。"""

    def __init__(self, config: Config):
        super().__init__()
        self.config = config

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)

        intro = QLabel("开启后，模型可以主动使用你选中的工具。文件读写仅限工作目录。")
        intro.setWordWrap(True)
        intro.setObjectName("hint")
        layout.addWidget(intro)

        self.enabled_cb = QCheckBox("允许 Agent 调用工具")
        layout.addWidget(self.enabled_cb)

        read_group = QGroupBox("只读工具")
        read_layout = QVBoxLayout(read_group)
        self.read_boxes: dict[str, QCheckBox] = {}
        for name in _READ_TOOLS:
            box = QCheckBox(f"{name}　—　{TOOL_HINTS[name]}")
            read_layout.addWidget(box)
            self.read_boxes[name] = box
        layout.addWidget(read_group)

        kb_group = QGroupBox("聊天与知识库")
        kb_layout = QVBoxLayout(kb_group)
        self.auto_knowledge = QCheckBox("提问时自动引用知识库摘录")
        self.all_projects = QCheckBox("允许检索其他项目的知识库")
        for box in (self.auto_knowledge, self.all_projects):
            kb_layout.addWidget(box)
        detail = QLabel("关闭知识库检索会同时停止自动引用。活动记录限当前项目，可能包含微信和 Telegram 正文。使用云端模型时，工具结果会发送到对应服务。")
        detail.setWordWrap(True)
        detail.setObjectName("hint")
        kb_layout.addWidget(detail)
        layout.addWidget(kb_group)

        write_group = QGroupBox("每次执行前都需确认")
        write_layout = QVBoxLayout(write_group)
        warn = QLabel("这些操作会修改文件或发出消息。命令可以访问工作目录之外的内容。")
        warn.setObjectName("hint")
        warn.setWordWrap(True)
        write_layout.addWidget(warn)
        self.write_boxes: dict[str, QCheckBox] = {}
        for name in _WRITE_TOOLS:
            box = QCheckBox(f"{name}　—　{TOOL_HINTS[name]}")
            write_layout.addWidget(box)
            self.write_boxes[name] = box
        layout.addWidget(write_group)

        form_group = QGroupBox("范围与上限")
        form = QFormLayout(form_group)
        dir_row = QHBoxLayout()
        self.workdir_edit = QLineEdit()
        self.workdir_edit.setPlaceholderText(f"默认 {paths.app_data_dir() / 'agent_workdir'}")
        browse = QPushButton("浏览…")
        dir_row.addWidget(self.workdir_edit, 1)
        dir_row.addWidget(browse)
        form.addRow("工作目录：", dir_row)
        self.rounds_spin = QSpinBox()
        self.rounds_spin.setRange(0, 20)
        self.rounds_spin.setSuffix(" 轮")
        self.rounds_spin.setButtonSymbols(QSpinBox.NoButtons)
        self.rounds_spin.setToolTip("一次提问最多允许的工具往返轮数，0 表示不允许调用工具")
        form.addRow("工具轮数上限：", self.rounds_spin)
        layout.addWidget(form_group)
        layout.addStretch(1)

        self.load()
        self.auto_knowledge.toggled.connect(lambda v: self._update(auto_knowledge=v))
        self.all_projects.toggled.connect(lambda v: self._update(all_projects=v))
        self.enabled_cb.toggled.connect(self._on_enabled)
        for name, box in {**self.read_boxes, **self.write_boxes}.items():
            box.toggled.connect(lambda checked, n=name: self._on_tool_toggled(n, checked))
        self.workdir_edit.editingFinished.connect(self._on_workdir)
        self.rounds_spin.valueChanged.connect(self._on_rounds)
        browse.clicked.connect(self._choose_workdir)

    # ---- 载入 / 保存 ----------------------------------------------------
    def load(self) -> None:
        cfg = self.config.section("tools")
        self.enabled_cb.setChecked(bool(cfg.get("enabled", True)))
        for name, box in {**self.read_boxes, **self.write_boxes}.items():
            default = name in _READ_TOOLS
            box.setChecked(bool(cfg.get(name, default)))
        self.auto_knowledge.setChecked(bool(cfg.get("auto_knowledge", True)))
        self.all_projects.setChecked(bool(cfg.get("all_projects", False)))
        self.workdir_edit.setText(str(cfg.get("workdir") or ""))
        try:
            rounds = int(cfg.get("max_rounds", 5))
        except (TypeError, ValueError):
            rounds = 5  # 配置里被写成非数字时不至于让整个设置窗口打不开
        self.rounds_spin.setValue(max(0, min(20, rounds)))
        self._sync_enabled_state()

    def _sync_enabled_state(self) -> None:
        active = self.enabled_cb.isChecked()
        for box in {**self.read_boxes, **self.write_boxes}.values():
            box.setEnabled(active)
        self.workdir_edit.setEnabled(active)
        self.rounds_spin.setEnabled(active)
        allow_kb = active and self.read_boxes["search_knowledge"].isChecked()
        self.auto_knowledge.setEnabled(allow_kb)
        self.all_projects.setEnabled(allow_kb)

    def _update(self, **kw) -> None:
        self.config.update_section("tools", **kw)
        self.config.save()

    def _on_enabled(self, checked: bool) -> None:
        self._update(enabled=checked)
        self._sync_enabled_state()

    def _on_tool_toggled(self, name: str, checked: bool) -> None:
        self._update(**{name: checked})
        self._sync_enabled_state()

    def _on_workdir(self) -> None:
        self._update(workdir=self.workdir_edit.text().strip())

    def _on_rounds(self, value: int) -> None:
        self._update(max_rounds=value)

    def _choose_workdir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "选择 Agent 允许操作的工作目录",
            self.workdir_edit.text() or str(Path.home()),
        )
        if chosen:
            self.workdir_edit.setText(chosen)
            self._on_workdir()
