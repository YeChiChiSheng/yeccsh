"""活动日志：以 JSONL 形式记录应用内事件，供每日/每周/每月总结使用。

写入 %APPDATA%/yeccsh/data/activity.jsonl；文件超过阈值时自动把旧记录按月份
归档到 data/archive/activity-YYYY-MM.jsonl。读取时按 since 只打开相关月份的文件。
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import paths

log = logging.getLogger(__name__)

# 单个 activity.jsonl 达到该大小后触发归档
_ARCHIVE_THRESHOLD = 8 * 1024 * 1024
_lock = threading.RLock()


def log_activity(project_id: str, category: str, content: str, extra: dict | None = None) -> dict:
    entry = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "project": project_id or "system",
        "category": category or "other",
        "content": content or "",
        "extra": extra or {},
    }
    path = paths.activity_file()
    with _lock:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError as exc:
            log.error("活动日志写入失败：%s", exc)
            return entry
        _maybe_archive(path)
    return entry


def _maybe_archive(path: Path) -> None:
    """超过阈值时，把当前文件内容按月归档并清空当前文件。"""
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
        for month, lines in buckets.items():
            target = archive_dir / f"activity-{month}.jsonl"
            with open(target, "a", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            if keep:
                f.write("\n".join(keep) + "\n")
        tmp.replace(path)
        log.info("活动日志已归档 %d 个月份记录", len(buckets))
    except Exception as exc:
        log.warning("活动日志归档失败：%s", exc)


def _month_of(line: str) -> str | None:
    try:
        ts = json.loads(line).get("ts") or ""
    except Exception:
        return None
    return ts[:7] if len(ts) >= 7 and ts[4] == "-" else None


def read_activities(since: str | None = None, until: str | None = None) -> list[dict[str, Any]]:
    """读取活动记录。

    since/until 为 ISO 时间字符串；归档文件按月命名，读取时按月份跳过不相关文件，
    避免每次都把全部历史读进内存。
    """
    months = _month_range(since, until)
    paths_to_read: list[Path] = []

    archive_dir = paths.activity_archive_dir()
    if archive_dir.exists():
        for p in sorted(archive_dir.glob("activity-*.jsonl")):
            month = p.stem.split("activity-", 1)[-1]
            if months and month not in months:
                continue
            if since and month < since[:7]:
                continue
            if until and month > until[:7]:
                continue
            paths_to_read.append(p)
    paths_to_read.append(paths.activity_file())

    entries: list[dict[str, Any]] = []
    for p in paths_to_read:
        if not p.exists():
            continue
        try:
            with open(p, "r", encoding="utf-8") as f:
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
                    entries.append(entry)
        except OSError as exc:
            log.error("读取活动日志失败（%s）：%s", p.name, exc)
    entries.sort(key=lambda e: e.get("ts", ""))
    return entries


def _month_range(since: str | None, until: str | None) -> set[str]:
    """列出 since~until 覆盖的月份集合；两者都为空时返回空集（表示全部）。"""
    if not since and not until:
        return set()
    try:
        start = datetime.fromisoformat(since[:19]) if since else None
        end = datetime.fromisoformat(until[:19]) if until else datetime.now()
    except ValueError:
        return set()
    if start is None:
        return set()
    months: set[str] = set()
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        months.add(f"{year:04d}-{month:02d}")
        month += 1
        if month > 12:
            year, month = year + 1, 1
        if len(months) > 1200:
            break
    return months
