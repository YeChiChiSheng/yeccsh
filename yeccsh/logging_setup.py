"""统一日志：写入存储根目录下的 logs，并在控制台（调试模式）同步输出。"""
from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler

from . import paths

_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
_configured = False


def setup_logging(level: int = logging.INFO) -> logging.Logger:
    """初始化根日志器。重复调用只生效一次。"""
    global _configured
    root = logging.getLogger()
    if _configured:
        return root

    root.setLevel(level)
    formatter = logging.Formatter(_FORMAT)

    try:
        log_dir = paths.logs_dir()
        handler: logging.Handler = RotatingFileHandler(
            log_dir / "yeccsh.log", maxBytes=5 * 1024 * 1024,
            backupCount=5, encoding="utf-8",
        )
        handler.setFormatter(formatter)
        root.addHandler(handler)
    except Exception:  # 日志目录不可写时不能拖垮应用
        pass

    # pythonw.exe 下 sys.stderr 为 None，需判空后再加控制台输出
    if sys.stderr is not None:
        stream = logging.StreamHandler(sys.stderr)
        stream.setFormatter(formatter)
        root.addHandler(stream)

    _configured = True
    root.info("日志已初始化，目录 %s", paths.logs_dir())
    if paths.storage_fallback():
        root.warning("%s", paths.storage_note())
    return root


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
