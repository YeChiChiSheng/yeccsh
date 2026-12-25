"""话题消息持久化：JSONL 落盘，按会话分组读回。

文件位置：%APPDATA%/yeccsh/data/messages.jsonl
- 每行一条消息，字段白名单化，保证只写入可 JSON 序列化的内容。
- 内存里按会话惰性缓存（LRU，只保留最近访问的若干话题），避免长年运行后整份文件常驻。
- 清空/删除会话时流式重写文件，不依赖内存快照；无法解析的行原样保留，不顺手删掉。
"""
from __future__ import annotations

import json
import logging
import os
import threading
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import paths
from .clock import clock

log = logging.getLogger(__name__)

# 允许落盘的字段（微信原始对象等其他内容一律丢弃）
_FIELDS = ("ts", "direction", "sender", "name", "content", "type", "img", "chat", "source", "chat_id")
# 内存里最多缓存多少个话题的消息
_MAX_CACHED_SESSIONS = 20


class MessageStore:
    def __init__(self, path: Path | None = None):
        self._path = Path(path) if path else paths.messages_file()
        self._lock = threading.RLock()
        self._sessions: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()
        self._counts: dict[str, int] | None = None
        self.last_error = ""

    # ---- 内部 ----------------------------------------------------------
    def _clean(self, session_id: str, msg: dict) -> dict[str, Any]:
        record = {"session_id": session_id}
        for key in _FIELDS:
            value = msg.get(key)
            if value not in (None, ""):
                record[key] = value if isinstance(value, str) else str(value)
        record.setdefault("ts", clock.now().isoformat(timespec="seconds"))
        return record

    def _iter_lines(self, strict: bool = False):
        """逐行产出 (原始行, 记录或 None)。None 表示该行无法解析或不合法。

        strict=True 时读取失败会抛出 OSError（而不是静默结束）：清空/删除话题
        依赖「完整读回再重写」，读失败还继续重写会把整个文件清空。
        读取用 errors="replace"：文件尾部若有半截多字节字符，不能因此让
        载入/统计/日报全部抛异常。
        """
        if not self._path.exists():
            return
        try:
            with open(self._path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    raw = line.strip()
                    if not raw:
                        continue
                    try:
                        record = json.loads(raw)
                    except (json.JSONDecodeError, ValueError):
                        yield raw, None
                        continue
                    if isinstance(record, dict) and record.get("session_id"):
                        yield raw, record
                    else:
                        yield raw, None
        except OSError as exc:
            log.error("读取消息文件失败：%s", exc)
            if strict:
                raise

    def _iter_records(self):
        for _, record in self._iter_lines():
            if record is not None:
                yield record

    def _scan(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for record in self._iter_records():
            sid = record["session_id"]
            counts[sid] = counts.get(sid, 0) + 1
        self._counts = counts
        return counts

    def _session_count(self, session_id: str) -> int:
        sid = session_id or ""
        if sid in self._sessions:
            return len(self._sessions[sid])
        if self._counts is None:
            self._scan()
        return (self._counts or {}).get(sid, 0)

    def _cache_session(self, session_id: str, records: list[dict[str, Any]]) -> None:
        self._sessions[session_id] = records
        self._sessions.move_to_end(session_id)
        while len(self._sessions) > _MAX_CACHED_SESSIONS:
            self._sessions.popitem(last=False)

    def _rewrite_without(self, session_id: str) -> int:
        """流式重写：跳过指定会话的行，其余（含无法解析的行）原样写回。原子替换。

        读取必须是严格模式：中途读失败时直接抛 OSError，由 clear() 放弃本次
        重写。否则「读到一半」的临时文件会把 messages.jsonl 整个替换掉。
        """
        removed = 0
        tmp = self._path.with_name(f"messages.{os.getpid()}.tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as out:
                for raw, record in self._iter_lines(strict=True):
                    if record is not None and record.get("session_id") == session_id:
                        removed += 1
                        continue
                    out.write(raw + "\n")
            tmp.replace(self._path)
        except Exception:
            # 失败时删掉半截临时文件，原文件保持不动
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                log.warning("清理消息临时文件失败：%s", tmp)
            raise
        return removed

    # ---- 对外接口 ------------------------------------------------------
    def append(self, session_id: str, msg: dict) -> dict[str, Any]:
        """追加一条消息并立即落盘。

        落盘失败时会在返回的记录里带 `_unsaved=True` 并设置 last_error；
        这类记录不进内存缓存、也不参与计数，避免界面条数与磁盘不一致。
        """
        record = self._clean(session_id, msg)
        with self._lock:
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with open(self._path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
                self.last_error = ""
            except OSError as exc:
                self.last_error = str(exc)
                record["_unsaved"] = True
                log.error("消息落盘失败（会话 %s）：%s", session_id, exc)
                return record

            sid = session_id or ""
            if sid in self._sessions:
                self._sessions[sid].append(record)
                self._sessions.move_to_end(sid)
            if self._counts is not None:
                self._counts[sid] = self._counts.get(sid, 0) + 1
        return record

    def load(self, session_id: str) -> list[dict[str, Any]]:
        sid = session_id or ""
        with self._lock:
            cached = self._sessions.get(sid)
            if cached is not None:
                self._sessions.move_to_end(sid)
                return list(cached)
            records = [r for r in self._iter_records() if r.get("session_id") == sid]
            self._cache_session(sid, records)
            if self._counts is not None:
                self._counts[sid] = len(records)
            return list(records)

    def count(self, session_id: str) -> int:
        with self._lock:
            return self._session_count(session_id)

    def total_count(self) -> int:
        with self._lock:
            if self._counts is None:
                self._scan()
            return sum((self._counts or {}).values())

    def cached_total_count(self) -> int | None:
        """已经统计过就返回总数；没统计过返回 None（界面据此决定是否后台扫描）。"""
        with self._lock:
            if self._counts is None:
                return None
            return sum(self._counts.values())

    def clear(self, session_id: str) -> int:
        """清空某话题的消息，返回删除条数；读取失败返回 -1（文件保持原样）。"""
        sid = session_id or ""
        with self._lock:
            if self._path.exists():
                try:
                    removed = self._rewrite_without(sid)
                except OSError as exc:
                    self.last_error = f"读取消息文件失败，已放弃清空：{exc}"
                    log.error("清空话题 %s 失败，消息文件未改动：%s", sid, exc)
                    return -1
            else:
                removed = 0
            self._sessions.pop(sid, None)
            if self._counts is not None:
                self._counts[sid] = 0
            self.last_error = ""
            return removed

    def drop(self, session_id: str) -> int:
        return self.clear(session_id)

    def all_records(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._iter_records()]

    def reload(self) -> None:
        """丢弃内存缓存，下次访问重新从磁盘读取（恢复备份后必须调用）。"""
        with self._lock:
            self._sessions.clear()
            self._counts = None
