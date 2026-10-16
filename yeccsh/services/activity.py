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
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from .. import paths
from .clock import clock

log = logging.getLogger(__name__)

# 单个 activity.jsonl 达到该大小后触发归档
_ARCHIVE_THRESHOLD = 8 * 1024 * 1024
_write_lock = threading.RLock()
_archive_lock = threading.RLock()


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
    # 归档放在写锁之外：它可能要读写几十万行，不能让后面的写入排队等着
    _maybe_archive(path)
    return entry


def _line_key(line: str) -> str:
    return hashlib.md5(line.encode("utf-8", "ignore")).hexdigest()


def _existing_keys(target: Path) -> set[str]:
    keys: set[str] = set()
    if not target.exists():
        return keys
    try:
        with open(target, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    keys.add(_line_key(line))
    except OSError as exc:
        log.warning("读取归档失败（%s）：%s", target.name, exc)
    return keys


def _maybe_archive(path: Path) -> None:
    """超过阈值时，把当前文件内容按月归档（去重）并清空当前文件。"""
    try:
        if not path.exists() or path.stat().st_size < _ARCHIVE_THRESHOLD:
            return
    except OSError:
        return
    with _archive_lock:
        try:
            if not path.exists() or path.stat().st_size < _ARCHIVE_THRESHOLD:
                return
            buckets: dict[str, list[str]] = {}
            keep: list[str] = []
            with open(path, "r", encoding="utf-8") as f:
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

            # 归档已落盘（去重过的）之后再清空当前文件；两步之间崩溃只会造成重复写入，
            # 而重复写入会被上面的去重吃掉，因此整个归档是幂等的。
            tmp = path.with_name(f"{path.name}.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                if keep:
                    f.write("\n".join(keep) + "\n")
            tmp.replace(path)
            log.info("活动日志已归档 %d 条（%d 个月份）", written, len(buckets))
        except Exception as exc:
            log.warning("活动日志归档失败：%s", exc)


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
        with open(path, "r", encoding="utf-8") as f:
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
        paths_to_read.append(paths.activity_file())

        entries: list[dict[str, Any]] = []
        for p in paths_to_read:
            entries.extend(_iter_file(p, since, until))

    entries.sort(key=lambda e: e.get("ts", ""))
    if limit is not None and limit >= 0:
        entries = entries[-limit:] if limit else []
    return entries
