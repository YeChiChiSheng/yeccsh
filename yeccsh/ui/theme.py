"""共享主题、字体与工具栏图标。"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from functools import lru_cache

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPalette, QPixmap
from PySide6.QtSvg import QSvgRenderer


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
    selection: str
    selection_fg: str


DARK = Palette(
    name="dark",
    bg="#1b1c20",
    panel="#23252b",
    panel_alt="#30333b",
    border="#3d404a",
    fg="#f1f3f7",
    fg_muted="#a9afbb",
    accent="#71b1ff",
    selection="#1d3e69",
    selection_fg="#d3e7ff",
)

LIGHT = Palette(
    name="light",
    bg="#ffffff",
    panel="#f3f5f8",
    panel_alt="#e7ebf1",
    border="#d9dee7",
    fg="#1c2029",
    fg_muted="#606975",
    accent="#0065d9",
    selection="#e0ebff",
    selection_fg="#0055be",
)

PALETTES = {"dark": DARK, "light": LIGHT}


def get_palette(name: str) -> Palette:
    return PALETTES.get(name, DARK)


_PATHS = {
    "plus": "M12 4v16M4 12h16",
    "play": "M7 4v16l13-8Z",
    "halt": "M5 5h14v14H5Z",
    "reset": "M20 8a9 9 0 1 0 0 8M20 3v6h-6",
    "import": "M12 2v13m-5-5 5 5 5-5M4 15v4q0 2 2 2h12q2 0 2-2v-4",
    "chat": "M8 19 3 22l1-6a9 8 0 1 1 4 3Z",
    "document": "M5 4q0-2 2-2h7l5 5v13q0 2-2 2H7q-2 0-2-2ZM14 2v6h5M9 12h6m-6 4h5",
    "settings": "M4 6h9m4 0h3M4 12h3m4 0h9M4 18h9m4 0h3"
                "M13 6a2 2 0 1 0 4 0 2 2 0 1 0-4 0M7 12a2 2 0 1 0 4 0 2 2 0 1 0-4 0"
                "M13 18a2 2 0 1 0 4 0 2 2 0 1 0-4 0",
    "send": "M12 20V4m-7 7 7-7 7 7",
    "stop": "M6 6h12v12H6Z",
    "conversation": "M13 4H8a6 6 0 0 0-6 6v2a6 6 0 0 0 4 5.65V22l5-4h3a6 6 0 0 0 6-6"
                    "M7 10h.1m4 0h.1M19 1q0 5 4 5-4 0-4 5 0-5-4-5 4 0 4-5Z",
}


@lru_cache
def symbol(name: str, size: int = 16) -> QIcon:
    color = "#ffffff" if name in ("send", "stop") else "#3985e6"
    weight = 1.25 if size > 24 else 1.85
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
           f'<path d="{_PATHS[name]}" fill="none" stroke="{color}" stroke-width="{weight}" '
           'stroke-linecap="round" stroke-linejoin="round"/></svg>')
    pm = QPixmap(size * 3, size * 3)
    pm.fill(Qt.transparent)
    with QPainter(pm) as painter:
        QSvgRenderer(svg.encode()).render(painter)
    return QIcon(pm)



_QSS = """
QWidget { color: @@FG@@; }
QLabel, QScrollArea { background: transparent; }
QWidget#mainWindow, QDialog { background: @@BG@@; }
QFrame#sidebar, QListWidget#settingsNav { background: @@PANEL@@; }
QFrame#topBar { background: @@BG@@; border-bottom: 1px solid @@BORDER@@; }
QFrame#connections { border-top: 1px solid @@BORDER@@; }
QLabel#logo { font: bold 16pt "Segoe UI"; }
QLabel#clock, QLabel#hint, QLabel#sectionTitle { color: @@FG_MUTED@@; }
QLabel#clock { font-size: @@CLOCK@@pt; }
QLabel#sidebarTitle { font-weight: 600; padding-left: 6px; }
QLabel#pageTitle { font-size: @@TITLE@@pt; font-weight: 600; }
QLabel#welcomeTitle { font-size: @@WELCOME@@pt; font-weight: 600; }
QFrame#card, QFrame#composer {
    background: @@PANEL@@;
    border: 1px solid @@BORDER@@;
    border-radius: 16px;
}
QPushButton, QToolButton {
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 6px 12px;
    min-height: 18px;
    background: @@PANEL_ALT@@;
}
QToolButton { padding: 6px 9px; }
QFrame#topBar QToolButton, QPushButton#link, QFrame#connections QToolButton {
    background: transparent;
    padding: 6px 8px;
}
QFrame#connections QToolButton, QPushButton#link { color: @@ACCENT@@; }
QFrame#topBar QToolButton#projectTab { padding: 6px 14px 6px 10px; }
QToolButton::menu-indicator { subcontrol-position: center right; }
QToolButton#projectTab::menu-button { border: none; width: 22px; }
QPushButton#model { background: @@PANEL@@; border-radius: 14px; color: @@FG_MUTED@@; }
QPushButton:hover, QToolButton:hover, QFrame#topBar QToolButton:hover,
QPushButton#link:hover, QFrame#connections QToolButton:hover, QPushButton#model:hover {
    background: @@PANEL_ALT@@;
    border-color: @@BORDER@@;
}
QPushButton:pressed, QToolButton:pressed, QToolButton#projectTab:checked,
QFrame#topBar QToolButton:pressed, QPushButton#link:pressed {
    background: @@SELECTION@@;
    color: @@SELECTION_FG@@;
}
QPushButton#primary {
    background: #0065d9;
    color: white;
    padding: 7px 16px;
    border-radius: 10px;
    font-weight: 600;
}
QPushButton#primary:hover { background: #005bc6; }
QPushButton#primary:pressed { background: #004fa8; }
QPushButton:disabled, QToolButton:disabled, QPushButton#primary:disabled {
    background: @@PANEL_ALT@@;
    color: @@FG_MUTED@@;
}
QMenu { background: @@BG@@; border: 1px solid @@BORDER@@; padding: 5px; }
QMenu::item { padding: 7px 26px 7px 12px; border-radius: 6px; }
QMenu::item:selected { background: @@SELECTION@@; color: @@SELECTION_FG@@; }
QMenu::separator { height: 1px; background: @@BORDER@@; margin: 4px 8px; }
QLineEdit, QTextEdit, QPlainTextEdit, QSpinBox, QComboBox {
    background: @@BG@@;
    border: 1px solid @@BORDER@@;
    border-radius: 8px;
    padding: 6px 9px;
    selection-background-color: @@SELECTION@@;
    selection-color: @@SELECTION_FG@@;
    placeholder-text-color: @@FG_MUTED@@;
}
QTextEdit#conversation {
    border: 1px solid transparent;
    padding: 4px 0;
    font-size: @@BODY@@pt;
}
QFrame#composer QLineEdit {
    background: transparent;
    border-color: transparent;
    font-size: @@BODY@@pt;
}
QComboBox QAbstractItemView {
    background: @@BG@@;
    border: 1px solid @@BORDER@@;
    selection-background-color: @@SELECTION@@;
    selection-color: @@SELECTION_FG@@;
}
QListWidget {
    background: @@BG@@;
    border: 1px solid @@BORDER@@;
    border-radius: 9px;
    padding: 4px;
}
QListWidget#settingsNav {
    border: none;
    border-right: 1px solid @@BORDER@@;
    border-radius: 0;
    padding: 18px 10px;
}
QFrame#sidebar QListWidget {
    background: transparent;
    border-color: transparent;
    padding: 0;
}
QListWidget { font-size: @@SIZE@@pt; }
QListWidget::item { padding: 5px 10px; border-radius: 8px; }
QListWidget::item:hover { background: @@PANEL_ALT@@; }
QListWidget::item:selected { background: @@SELECTION@@; color: @@SELECTION_FG@@; }
QGroupBox {
    background: @@PANEL@@;
    border: none;
    border-radius: 12px;
    margin-top: 8px;
    padding: @@GROUP@@px 6px 6px;
}
QGroupBox::title {
    subcontrol-origin: padding;
    subcontrol-position: top left;
    left: 15px;
    top: 10px;
}
QCheckBox, QRadioButton { spacing: 8px; padding: 4px 0; }
QCheckBox::indicator:unchecked, QRadioButton::indicator:unchecked {
    background: @@BG@@;
    border: 1px solid @@FG_MUTED@@;
    border-radius: 4px;
    width: 14px;
    height: 14px;
}
QRadioButton::indicator:unchecked { border-radius: 8px; }
QScrollBar:vertical { background: transparent; width: 10px; }
QScrollBar:horizontal { background: transparent; height: 10px; }
QScrollBar::handle {
    background: @@BORDER@@;
    border-radius: 4px;
    min-height: 24px;
    min-width: 24px;
}
QScrollBar::handle:hover { background: @@FG_MUTED@@; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QToolTip {
    background: @@BG@@;
    color: @@FG@@;
    border: 1px solid @@BORDER@@;
    padding: 4px 8px;
}
QSplitter::handle { background: @@BORDER@@; }
QPushButton:focus, QToolButton:focus, QLineEdit:focus, QTextEdit:focus,
QPlainTextEdit:focus, QSpinBox:focus, QComboBox:focus, QListWidget:focus,
QFrame#sidebar QListWidget:focus, QFrame#composer QLineEdit:focus,
QFrame#topBar QToolButton:focus, QFrame#connections QToolButton:focus,
QPushButton#link:focus, QPushButton#model:focus, QTextEdit#conversation:focus {
    border-color: @@ACCENT@@;
}
QPushButton#primary:focus { border-color: white; }
"""


def qss(pal: Palette, size: int = 10) -> str:
    values = dict(asdict(pal), title=max(14, size + 3), welcome=max(18, size + 6),
                  body=size + 1, group=2 * size + 8, size=size, clock=min(12, size))
    sheet = _QSS
    for key, value in values.items():
        sheet = sheet.replace(f"@@{key.upper()}@@", str(value))
    return sheet


def apply_theme(app, theme_name: str, font_family: str = "", font_size: int = 10) -> None:
    pal = get_palette(theme_name)
    size = int(font_size or 10)
    app.setFont(QFont(font_family or "Microsoft YaHei", size))
    colors = app.palette()
    colors.setColor(QPalette.Accent, QColor("#0065d9"))
    colors.setColor(QPalette.Highlight, QColor("#0065d9"))
    colors.setColor(QPalette.Window, QColor(pal.bg))
    colors.setColor(QPalette.Base, QColor(pal.bg))
    colors.setColor(QPalette.Text, QColor(pal.fg))
    colors.setColor(QPalette.WindowText, QColor(pal.fg))
    app.setPalette(colors)
    app.setStyleSheet(qss(pal, size))
