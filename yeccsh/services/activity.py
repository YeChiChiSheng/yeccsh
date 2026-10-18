"""活动日志：以 JSONL 形式记录应用内事件，供每日/每周/每月总结使用。

写入 %APPDATA%/yeccsh/data/activity.jsonl；文件超过阈值时把旧记录按月份归档到
data/archive/activity-YYYY-MM.jsonl。归档按行内容去重，重复执行不会产生重复记录。

锁的两级设计：
- `_write_lock` 只保护「追加一行」，临界区极短，微信轮询线程不会被归档拖住；
- `_archive_lock` 保护归档与读取，保证读取时不会读到归档的中间状态。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from .. import paths
from .clock import clock

log = logging.getLogger(__name__)

# 单个 activity.jsonl 达到该大小后触发归档
_ARCHIVE_THRESHOLD = 8 * 1024 * 1024
# 轮转出来的文件前缀：归档线程按顺序处理它们
_ROTATE_PREFIX = "activity.rotating-"
_write_lock = threading.RLock()
_archive_lock = threading.RLock()
_archiver_start_lock = threading.Lock()
_archiver_thread: threading.Thread | None = None


def log_activity(project_id: str, category: str, content: str, extra: dict | None = None) -> dict:
    entry = {
        "ts": clock.now().isoformat(timespec="seconds"),
        "project": project_id or "system",
        "category": category or "other",
        "content": content or "",
        "extra": extra or {},
    }
    path = paths.activity_file()
    with _write_lock:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError as exc:
            log.error("活动日志写入失败：%s", exc)
            return entry
    # 归档放在写锁之外：它可能要读写几十万行，不能让后面的写入排队等着；
    # 真正的处理在后台线程里做，避免微信消息触发的归档卡住界面线程。
    _maybe_archive(path, wait=False)
    return entry


def _line_key(line: str) -> str:
    return hashlib.md5(line.encode("utf-8", "ignore")).hexdigest()


def _existing_keys(target: Path) -> set[str]:
    keys: set[str] = set()
    if not target.exists():
        return keys
    try:
        with open(target, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if line:
                    keys.add(_line_key(line))
    except OSError as exc:
        log.warning("读取归档失败（%s）：%s", target.name, exc)
    return keys


def _rotating_files() -> list[Path]:
    data_dir = paths.activity_file().parent
    try:
        return sorted(data_dir.glob(f"{_ROTATE_PREFIX}*.jsonl"))
    except OSError:
        return []


def _maybe_archive(path: Path, wait: bool = True) -> None:
    """超过阈值时先把当前文件原子改名成 rotating 文件，再交给归档线程处理。

    原子改名发生在 `_write_lock` + `_archive_lock` 里，只持续一瞬间：
    - 其它线程之后的 append 会写进新创建的 activity.jsonl，不会在「读后替换」
      的窗口里丢失；
    - 读取方持有 `_archive_lock`，看到的要么是改名前的文件，要么是改名后的
      新文件 + rotating 文件（read_activities 会把两者都读上）。
    wait=True 供测试与需要立即完成的调用方使用；log_activity 用 wait=False。
    """
    try:
        if not path.exists() or path.stat().st_size < _ARCHIVE_THRESHOLD:
            return
    except OSError:
        return
    rotated: Path | None = None
    # 加锁顺序固定为 _archive_lock -> _write_lock，与 _process_rotated 一致，
    # 避免与归档线程互相等待
    with _archive_lock:
        with _write_lock:
            try:
                if not path.exists() or path.stat().st_size < _ARCHIVE_THRESHOLD:
                    return
                rotated = path.with_name(
                    f"{_ROTATE_PREFIX}{os.getpid()}-{time.time_ns()}.jsonl")
                os.replace(path, rotated)
                # 立即建好空文件：避免 append/读取方在改名与下次写入之间
                # 找不到 activity.jsonl
                path.touch()
            except OSError as exc:
                log.warning("活动日志轮转失败：%s", exc)
                return
    if rotated is not None:
        if wait:
            flush_archives()
        else:
            _ensure_archiver()


def _ensure_archiver() -> None:
    global _archiver_thread
    with _archiver_start_lock:
        if _archiver_thread is not None and _archiver_thread.is_alive():
            return
        thread = threading.Thread(target=_archive_worker, name="activity-archive",
                                  daemon=True)
        _archiver_thread = thread
        thread.start()


def flush_archives(timeout: float = 30.0) -> None:
    """等待所有轮转文件归档完成（测试与「立即读取」场景使用）。"""
    _ensure_archiver()
    thread = _archiver_thread
    if thread is not None:
        thread.join(timeout)


def _archive_worker() -> None:
    """把 rotating 文件逐个月份归档；处理失败则保留文件，下次再试。"""
    while True:
        with _archive_lock:
            files = _rotating_files()
            if not files:
                return
            for rotated in files:
                try:
                    _process_rotated(rotated)
                except Exception as exc:
                    log.warning("活动日志归档失败（%s）：%s", rotated.name, exc)
                    return


def _process_rotated(rotated: Path) -> None:
    buckets: dict[str, list[str]] = {}
    keep: list[str] = []
    with open(rotated, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line.strip():
                continue
            month = _month_of(line)
            if month is None:
                keep.append(line)
            else:
                buckets.setdefault(month, []).append(line)

    archive_dir = paths.activity_archive_dir()
    written = 0
    for month, lines in buckets.items():
        target = archive_dir / f"activity-{month}.jsonl"
        seen = _existing_keys(target)
        fresh = [line for line in lines if _line_key(line) not in seen]
        if not fresh:
            continue
        with open(target, "a", encoding="utf-8") as f:
            f.write("\n".join(fresh) + "\n")
        written += len(fresh)

    # 无法解析的行原样留在当前文件里（绝不能因为归档丢掉数据）。
    # 用 append 而不是整文件替换：归档期间新写入的记录不能被覆盖。
    if keep:
        with _write_lock:
            with open(paths.activity_file(), "a", encoding="utf-8") as f:
                f.write("\n".join(keep) + "\n")
    rotated.unlink(missing_ok=True)
    log.info("活动日志已归档 %d 条（%d 个月份）", written, len(buckets))


def _month_of(line: str) -> str | None:
    try:
        ts = json.loads(line).get("ts") or ""
    except Exception:
        return None
    return ts[:7] if len(ts) >= 7 and ts[4] == "-" else None


def _iter_file(path: Path, since: str | None, until: str | None) -> Iterable[dict[str, Any]]:
    if not path.exists():
        return
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                ts = entry.get("ts", "")
                if since and ts < since:
                    continue
                if until and ts > until:
                    continue
                yield entry
    except OSError as exc:
        log.error("读取活动日志失败（%s）：%s", path.name, exc)


def read_activities(since: str | None = None, until: str | None = None,
                    limit: int | None = None) -> list[dict[str, Any]]:
    """读取活动记录（按时间升序）。

    since/until 为 ISO 时间字符串；归档文件按月命名，读取时按月份跳过不相关文件。
    limit 只保留最近的若干条，用于界面展示类调用。
    不做语义去重：同一秒里内容相同的两条记录是合法数据，不能吞掉。
    """
    with _archive_lock:
        paths_to_read: list[Path] = []
        archive_dir = paths.activity_archive_dir()
        if archive_dir.exists():
            for p in sorted(archive_dir.glob("activity-*.jsonl")):
                month = p.stem.split("activity-", 1)[-1]
                if since and month < since[:7]:
                    continue
                if until and month > until[:7]:
                    continue
                paths_to_read.append(p)
        # 正在归档（已轮转、还没处理完）的文件也要读上，否则这段时间里
        # 的日报/摘要会漏掉刚写入的记录
        paths_to_read.extend(_rotating_files())
        paths_to_read.append(paths.activity_file())

        entries: list[dict[str, Any]] = []
        for p in paths_to_read:
            entries.extend(_iter_file(p, since, until))

    entries.sort(key=lambda e: e.get("ts", ""))
    if limit is not None and limit >= 0:
        entries = entries[-limit:] if limit else []
    return entries
