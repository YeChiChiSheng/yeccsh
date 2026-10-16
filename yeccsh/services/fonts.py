"""枚举 Windows 系统已安装字体（注册表 + Fonts 目录兜底）。"""
from __future__ import annotations

import os
import re
from pathlib import Path

# 注册表值名常见后缀（含无空格写法，以及 120 DPI 变体）
_FONT_SUFFIXES = (
    " (TrueType)", "(TrueType)",
    " (OpenType)", "(OpenType)",
    " (All res)", "(All res)",
    " (120)", "(120)",
)

# 常用中文字体的友好显示名（Qt 需用英文族名解析才稳定）
FONT_DISPLAY_NAMES = {
    "Microsoft YaHei": "微软雅黑",
    "Microsoft YaHei UI": "微软雅黑 UI",
    "SimSun": "宋体",
    "NSimSun": "新宋体",
    "SimHei": "黑体",
    "KaiTi": "楷体",
    "FangSong": "仿宋",
    "DengXian": "等线",
    "Microsoft JhengHei": "微软正黑体",
}

# 栅格字体末尾的字号列表，如 'MS Serif 8,10,12,14,18,24' -> 'MS Serif'
_SIZE_LIST_RE = re.compile(r"\s*\d+(?:\s*,\s*\d+)*\s*$")


def _registry_font_names() -> set[str]:
    names: set[str] = set()
    try:
        import winreg
    except ImportError:  # 非 Windows 平台
        return names

    keys = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"),
    ]
    for hive, sub_key in keys:
        try:
            with winreg.OpenKey(hive, sub_key) as key:
                index = 0
                while True:
                    try:
                        value_name, _, _ = winreg.EnumValue(key, index)
                    except OSError:
                        break
                    names.add(value_name)
                    index += 1
        except OSError:
            continue
    return names


def _split_font_name(name: str) -> list[str]:
    """拆解注册表条目：去后缀、去字号列表，再按 '&' 拆分合并族名。"""
    lowered = name.lower()
    for suffix in _FONT_SUFFIXES:
        if lowered.endswith(suffix.lower()):
            name = name[: -len(suffix)].strip()
            break
    name = _SIZE_LIST_RE.sub("", name).strip()
    return [p.strip() for p in name.split("&") if p.strip()]


def display_name(family: str) -> str:
    return FONT_DISPLAY_NAMES.get(family, family)


def list_fonts() -> list[str]:
    """返回排序后的可用字体族名称列表。"""
    names: set[str] = set()
    for raw in _registry_font_names():
        for family in _split_font_name(raw):
            if family:
                names.add(family)

    # 兜底：补充注册表未列出的字体文件（跳过纯小写文件名，避免 msyh 之类噪声）
    registered = {n.lower() for n in names}
    windir = Path(os.environ.get("WINDIR", r"C:\Windows"))
    fonts_dir = windir / "Fonts"
    try:
        for p in fonts_dir.iterdir():
            if p.suffix.lower() not in (".ttf", ".otf", ".ttc"):
                continue
            stem = p.stem
            if stem.lower() in registered:
                continue
            if stem == stem.lower():
                continue
            names.add(stem)
    except OSError:
        pass

    return sorted(names)


def default_font_family() -> str:
    fonts = list_fonts()
    for candidate in ("Microsoft YaHei", "Microsoft YaHei UI", "Segoe UI"):
        if candidate in fonts:
            return candidate
    return "Microsoft YaHei"
