"""微信授权提醒窗口：说明本软件依赖 wxauto4 监听微信消息。

首次运行时展示一次（`ui.wxauto_notice_shown` 记录是否已展示）。用户点「关闭」或
直接关窗口只回到主界面，绝不退出软件；设置页的「查看授权说明」也复用这个窗口。
"""
from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QVBoxLayout,
)

log = logging.getLogger(__name__)

ASSET_NAME = "wxauto_main_web.webp"
ASSET_SIZE = (1200, 454)
TITLE = "微信授权提醒"

# 文案逐字固定（需求方指定），不要改动标点
LINE_ONE = "本软件使用wxauto4以实现微信信息监听，"
LINE_TWO = "请去https://wxauto.org/以获取激活码套餐"

# 需求指定 10 磅：显式设 QFont，不跟随系统/主题外的默认字号
POINT_SIZE = 10


def asset_path() -> Path:
    """提醒窗口顶部图片的位置。

    源码运行时是仓库根目录下的 `assets/`；打包发行版里由 PyInstaller 把
    `assets/wxauto_main_web.webp` 作为数据文件带进 `_MEIPASS`，两者相对层级一致。
    """
    return Path(__file__).resolve().parents[2] / "assets" / ASSET_NAME


def _centered_label(text: str) -> QLabel:
    label = QLabel(text)
    font = QFont(label.font())
    font.setPointSize(POINT_SIZE)
    label.setFont(font)
    label.setAlignment(Qt.AlignCenter)
    label.setWordWrap(True)
    return label


class WxautoNoticeDialog(QDialog):
    """顶部图片 + 两行说明 + 「关闭」按钮的提醒窗口。"""

    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.config = config
        self._marked = False
        self.setWindowTitle(TITLE)
        self.setWindowFlag(Qt.WindowContextHelpButtonHint, False)

        layout = QVBoxLayout(self)

        self.image_label = QLabel()
        # 原尺寸显示：图片多大就多大，不缩放、不拉伸
        self.image_label.setScaledContents(False)
        self.image_label.setAlignment(Qt.AlignCenter)
        self._pixmap = QPixmap(str(asset_path()))
        if self._pixmap.isNull():
            log.warning("缺少提醒窗口图片：%s", asset_path())
            self.image_label.setText(f"（缺少图片 assets/{ASSET_NAME}）")
        else:
            self.image_label.setPixmap(self._pixmap)
        layout.addWidget(self.image_label, 0, Qt.AlignHCenter)

        self.line_one_label = _centered_label(LINE_ONE)
        self.line_two_label = _centered_label(LINE_TWO)
        layout.addWidget(self.line_one_label)
        layout.addWidget(self.line_two_label)

        self.buttons = QDialogButtonBox(QDialogButtonBox.Close)
        self.close_btn = self.buttons.button(QDialogButtonBox.Close)
        self.close_btn.setText("关闭")
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

    # ---- 展示状态 -------------------------------------------------------
    def _mark_shown(self) -> None:
        """记住「已经提醒过」，下次启动不再弹；写盘失败只告警。"""
        if self._marked:
            return
        self._marked = True
        try:
            self.config.update_section("ui", wxauto_notice_shown=True)
            self.config.save()
        except Exception:
            log.warning("记录微信授权提醒已展示状态失败", exc_info=True)

    def reject(self) -> None:  # noqa: D102 - Qt 槽
        # 关闭只是回到主界面：这里只写「已展示过」，绝不调用 QApplication.quit()
        self._mark_shown()
        super().reject()


def show_notice_if_needed(config, parent=None) -> bool:
    """首次运行展示一次提醒，返回是否真的展示过。

    已展示过、或已经填过激活码，都不再打扰用户。
    """
    if config is None:
        return False
    if bool(config.section("ui").get("wxauto_notice_shown", False)):
        return False
    if str(config.section("wechat").get("activation_code") or "").strip():
        return False
    dialog = WxautoNoticeDialog(config, parent)
    dialog.exec()
    return True
