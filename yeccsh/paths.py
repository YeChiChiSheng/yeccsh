"""应用数据目录与常用路径。

配置/知识库/备份放在 %APPDATA%/yeccsh 下；日志与图片默认放 %APPDATA%/yeccsh/storage，
该根目录可配置，不可写时也会回退到同一位置。
"""
from __future__ import annotations

import os
from pathlib import Path

APP_NAME = "yeccsh"


def _default_storage_root() -> str:
    """默认存储根：放在用户 APPDATA 下，避免依赖机器上可能不存在的盘符。

    旧配置里显式写了 `storage.root` 的继续用旧值（不做强制迁移）。
    """
    base = os.environ.get("APPDATA")
    root = Path(base) / APP_NAME if base else Path.home() / f".{APP_NAME}"
    return str(root / "storage")


DEFAULT_STORAGE_ROOT = _default_storage_root()

# 已设置的外部存储根目录；None 表示尚未探测（此时按默认值懒探测）
_storage_root: Path | None = None
# 是否由回退产生（配置的目录不可用）
_storage_fallback = False
_storage_note = ""
_created: set[Path] = set()


def _ensure(path: Path) -> Path:
    if path not in _created:
        path.mkdir(parents=True, exist_ok=True)
        _created.add(path)
    return path


def app_data_dir() -> Path:
    """返回 %APPDATA%/yeccsh（不存在则创建）。"""
    base = os.environ.get("APPDATA")
    if base:
        root = Path(base) / APP_NAME
    else:
        root = Path.home() / f".{APP_NAME}"
    return _ensure(root)


def config_file() -> Path:
    return app_data_dir() / "config.json"


def data_dir() -> Path:
    return _ensure(app_data_dir() / "data")


def knowledge_dir() -> Path:
    return _ensure(data_dir() / "knowledge")


def knowledge_text_dir() -> Path:
    """知识库文档抽取出的纯文本目录。"""
    return _ensure(data_dir() / "knowledge_text")


def messages_file() -> Path:
    """话题消息落盘文件（JSONL，按 session 归档）。"""
    return data_dir() / "messages.jsonl"


def activity_file() -> Path:
    """当前活动记录文件（超过阈值后归档到 archive/）。"""
    return data_dir() / "activity.jsonl"


def activity_archive_dir() -> Path:
    return _ensure(data_dir() / "archive")


def analysis_dir() -> Path:
    """本地模型分析结果的存放目录。"""
    return _ensure(data_dir() / "analysis")


def _writable(path: Path) -> bool:
    """探测目录是否可创建且可写（不留下残留文件）。"""
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".yeccsh_write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except Exception:
        return False


def set_storage_root(configured: str | os.PathLike | None = None) -> Path:
    """设置日志/图片存储根目录。

    优先使用配置值（默认为 %APPDATA%/yeccsh/storage），不可写时回退到同一位置。
    可通过 storage_note() 取得回退说明，用于提示用户。
    """
    global _storage_root, _storage_fallback, _storage_note

    preferred = Path(str(configured).strip()) if configured else Path(DEFAULT_STORAGE_ROOT)
    fallback = app_data_dir() / "storage"

    if _writable(preferred):
        _storage_root, _storage_fallback = preferred, False
        _storage_note = f"存储根目录：{preferred}"
    elif _writable(fallback):
        _storage_root, _storage_fallback = fallback, True
        _storage_note = f"目录 {preferred} 不可写，已回退到 {fallback}"
    else:  # 极端情况：连应用数据目录都不可写
        _storage_root, _storage_fallback = app_data_dir(), True
        _storage_note = f"目录 {preferred} 与 {fallback} 均不可写，已回退到 {app_data_dir()}"
    _created.discard(_storage_root)
    return _storage_root


def storage_root() -> Path:
    if _storage_root is None:
        set_storage_root(None)
    assert _storage_root is not None
    return _storage_root


def storage_fallback() -> bool:
    return _storage_fallback


def storage_note() -> str:
    return _storage_note


def logs_dir() -> Path:
    return _ensure(storage_root() / "logs")


def media_dir() -> Path:
    return _ensure(storage_root() / "images")


def backups_dir() -> Path:
    return _ensure(app_data_dir() / "backups")
