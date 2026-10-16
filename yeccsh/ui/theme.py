"""黑白主题（深色/浅色）与全局字体应用。"""
from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtGui import QFont


@dataclass(frozen=True)
class Palette:
    name: str
    bg: str
    panel: str
    panel_alt: str
    border: str
    fg: str
    fg_muted: str
    accent: str
    accent_hover: str
    selection: str
    selection_fg: str
    danger: str
    ok: str


DARK = Palette(
    name="dark",
    bg="#1e1f22",
    panel="#26282c",
    panel_alt="#2b2d31",
    border="#3a3d42",
    fg="#d7dadd",
    fg_muted="#8b8e93",
    accent="#4e9cff",
    accent_hover="#6aabff",
    selection="#33507a",
    selection_fg="#ffffff",
    danger="#e5484d",
    ok="#46a758",
)

LIGHT = Palette(
    name="light",
    bg="#ffffff",
    panel="#f3f4f6",
    panel_alt="#e9ebee",
    border="#d6d9de",
    fg="#1f2328",
    fg_muted="#6b7280",
    accent="#0a6cff",
    accent_hover="#2f7fff",
    selection="#cfe2ff",
    selection_fg="#1f2328",
    danger="#d9342b",
    ok="#2f9e44",
)

PALETTES = {"dark": DARK, "light": LIGHT}


def get_palette(name: str) -> Palette:
    return PALETTES.get(name, DARK)


_QSS = """
QWidget {
    color: @@FG@@;
}
QLabel {
    background-color: transparent;
}
QWidget#mainWindow {
    background-color: @@BG@@;
}
QMainWindow, QDialog {
    background-color: @@BG@@;
}
QFrame#topBar {
    background-color: @@PANEL@@;
    border-bottom: 1px solid @@BORDER@@;
}
QLabel#logo {
    color: @@ACCENT@@;
    font-weight: 700;
    font-size: 15px;
}
QLabel#clock {
    color: @@FG_MUTED@@;
}
QLabel#sectionTitle {
    color: @@FG_MUTED@@;
    font-weight: 600;
}
QFrame#card {
    background-color: @@PANEL@@;
    border: 1px solid @@BORDER@@;
    border-radius: 8px;
}
QToolButton {
    background-color: transparent;
    color: @@FG@@;
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 6px 12px;
}
QToolButton:hover {
    background-color: @@PANEL_ALT@@;
    border-color: @@BORDER@@;
}
QToolButton:checked {
    background-color: @@SELECTION@@;
    color: @@SELECTION_FG@@;
}
QToolButton:pressed {
    background-color: @@SELECTION@@;
}
QToolButton#projectTab:hover {
    background-color: transparent;
    border-color: @@BORDER@@;
    color: @@ACCENT@@;
}
QToolButton#projectTab:checked {
    background-color: transparent;
    border-color: @@ACCENT@@;
    color: @@ACCENT@@;
}
QToolButton#projectTab:pressed {
    background-color: transparent;
}
QFrame#topBar QToolButton::menu-indicator {
    background-color: transparent;
    border: none;
}
QPushButton {
    background-color: @@PANEL_ALT@@;
    color: @@FG@@;
    border: 1px solid @@BORDER@@;
    border-radius: 6px;
    padding: 6px 14px;
}
QPushButton:hover {
    background-color: @@BORDER@@;
}
QPushButton:pressed {
    background-color: @@SELECTION@@;
    color: @@SELECTION_FG@@;
}
QPushButton#primary {
    background-color: @@ACCENT@@;
    color: #ffffff;
    border: none;
}
QPushButton#primary:hover {
    background-color: @@ACCENT_HOVER@@;
}
QMenu {
    background-color: @@PANEL@@;
    color: @@FG@@;
    border: 1px solid @@BORDER@@;
    border-radius: 6px;
    padding: 4px;
}
QMenu::item {
    padding: 6px 24px 6px 12px;
    border-radius: 4px;
}
QMenu::item:selected {
    background-color: @@SELECTION@@;
    color: @@SELECTION_FG@@;
}
QMenu::separator {
    height: 1px;
    background-color: @@BORDER@@;
    margin: 4px 8px;
}
QLineEdit, QTextEdit, QPlainTextEdit, QSpinBox, QDoubleSpinBox, QComboBox {
    background-color: @@PANEL_ALT@@;
    color: @@FG@@;
    border: 1px solid @@BORDER@@;
    border-radius: 6px;
    padding: 5px 8px;
    selection-background-color: @@SELECTION@@;
    selection-color: @@SELECTION_FG@@;
}
QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus, QSpinBox:focus, QComboBox:focus {
    border-color: @@ACCENT@@;
}
QComboBox::drop-down {
    border: none;
    width: 24px;
}
QComboBox QAbstractItemView {
    background-color: @@PANEL@@;
    color: @@FG@@;
    border: 1px solid @@BORDER@@;
    selection-background-color: @@SELECTION@@;
    selection-color: @@SELECTION_FG@@;
}
QListWidget, QTreeWidget, QTableWidget {
    background-color: @@PANEL@@;
    color: @@FG@@;
    border: 1px solid @@BORDER@@;
    border-radius: 6px;
}
QListWidget::item, QTreeWidget::item {
    padding: 6px 8px;
    border-radius: 4px;
}
QListWidget::item:selected, QTreeWidget::item:selected {
    background-color: @@SELECTION@@;
    color: @@SELECTION_FG@@;
}
QHeaderView::section {
    background-color: @@PANEL_ALT@@;
    color: @@FG_MUTED@@;
    border: none;
    border-bottom: 1px solid @@BORDER@@;
    padding: 6px;
}
QTabWidget::pane {
    border: 1px solid @@BORDER@@;
    border-radius: 6px;
}
QTabBar::tab {
    background-color: transparent;
    color: @@FG_MUTED@@;
    padding: 8px 16px;
    border: none;
    border-bottom: 2px solid transparent;
}
QTabBar::tab:selected {
    color: @@FG@@;
    border-bottom: 2px solid @@ACCENT@@;
}
QTabBar::tab:hover {
    color: @@FG@@;
}
QGroupBox {
    border: 1px solid @@BORDER@@;
    border-radius: 6px;
    margin-top: 12px;
    padding-top: 10px;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 4px;
    color: @@FG_MUTED@@;
}
QCheckBox, QRadioButton {
    color: @@FG@@;
    spacing: 8px;
}
QScrollBar:vertical {
    background-color: transparent;
    width: 10px;
    margin: 0;
}
QScrollBar::handle:vertical {
    background-color: @@BORDER@@;
    border-radius: 5px;
    min-height: 24px;
}
QScrollBar::handle:vertical:hover {
    background-color: @@FG_MUTED@@;
}
QScrollBar:horizontal {
    background-color: transparent;
    height: 10px;
}
QScrollBar::handle:horizontal {
    background-color: @@BORDER@@;
    border-radius: 5px;
    min-width: 24px;
}
QScrollBar::add-line, QScrollBar::sub-line {
    width: 0;
    height: 0;
}
QToolTip {
    background-color: @@PANEL@@;
    color: @@FG@@;
    border: 1px solid @@BORDER@@;
    padding: 4px 8px;
}
QStatusBar {
    background-color: @@PANEL@@;
    color: @@FG_MUTED@@;
}
QSplitter::handle {
    background-color: @@BORDER@@;
}
"""


def qss(pal: Palette) -> str:
    return (
        _QSS
        .replace("@@BG@@", pal.bg)
        .replace("@@PANEL@@", pal.panel)
        .replace("@@PANEL_ALT@@", pal.panel_alt)
        .replace("@@BORDER@@", pal.border)
        .replace("@@FG@@", pal.fg)
        .replace("@@FG_MUTED@@", pal.fg_muted)
        .replace("@@ACCENT@@", pal.accent)
        .replace("@@ACCENT_HOVER@@", pal.accent_hover)
        .replace("@@SELECTION@@", pal.selection)
        .replace("@@SELECTION_FG@@", pal.selection_fg)
        .replace("@@DANGER@@", pal.danger)
        .replace("@@OK@@", pal.ok)
    )


def apply_theme(app, theme_name: str, font_family: str = "", font_size: int = 10) -> None:
    pal = get_palette(theme_name)
    app.setStyleSheet(qss(pal))
    # 默认字体：微软雅黑（Qt 用英文族名 Microsoft YaHei 解析最稳定）
    family = font_family or "Microsoft YaHei"
    font = QFont(family)
    font.setPointSize(int(font_size or 10))
    app.setFont(font)
