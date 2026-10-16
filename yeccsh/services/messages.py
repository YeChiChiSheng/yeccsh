"""话题消息持久化：JSONL 落盘，按会话分组读回。

文件位置：%APPDATA%/yeccsh/data/messages.jsonl
每行一条消息，字段白名单化，保证只写入可 JSON 序列化的内容。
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

# 允许落盘的字段（微信原始对象等其他内容一律丢弃）
_FIELDS = ("ts", "direction", "sender", "name", "content", "type", "img", "chat")


class MessageStore:
    def __init__(self, path: Path | None = None):
        self._path = Path(path) if path else paths.messages_file()
        self._lock = threading.RLock()
        self._cache: dict[str, list[dict[str, Any]]] | None = None

    # ---- 内部 ----------------------------------------------------------
    def _clean(self, session_id: str, msg: dict) -> dict[str, Any]:
        record = {"session_id": session_id}
        for key in _FIELDS:
            value = msg.get(key)
            if value not in (None, ""):
                record[key] = value if isinstance(value, str) else str(value)
        record.setdefault("ts", datetime.now().isoformat(timespec="seconds"))
        return record

    def _read_file(self) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        if not self._path.exists():
            return grouped
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except (json.JSONDecodeError, ValueError):
                        continue  # 单行损坏不影响其余记录
                    if not isinstance(record, dict):
                        continue
                    sid = record.get("session_id")
                    if sid:
                        grouped.setdefault(sid, []).append(record)
        except OSError as exc:
            log.error("读取消息文件失败：%s", exc)
        return grouped

    def _all(self) -> dict[str, list[dict[str, Any]]]:
        if self._cache is None:
            self._cache = self._read_file()
        return self._cache

    def _rewrite(self, grouped: dict[str, list[dict[str, Any]]]) -> None:
        """整体重写消息文件（清空/删除话题时使用），原子替换。"""
        tmp = self._path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            for sid, records in grouped.items():
                for record in records:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
        tmp.replace(self._path)
        self._cache = grouped

    # ---- 对外接口 ------------------------------------------------------
    def append(self, session_id: str, msg: dict) -> dict[str, Any]:
        """追加一条消息并立即落盘。"""
        record = self._clean(session_id, msg)
        with self._lock:
            grouped = self._all()  # 先确保缓存已加载，避免写盘后重复计入
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with open(self._path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
            except OSError as exc:
                log.error("消息落盘失败（会话 %s）：%s", session_id, exc)
            grouped.setdefault(session_id, []).append(record)
        return record

    def load(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._all().get(session_id or "", []))

    def count(self, session_id: str) -> int:
        with self._lock:
            return len(self._all().get(session_id or "", []))

    def clear(self, session_id: str) -> int:
        """清空某话题的消息，返回删除条数。"""
        with self._lock:
            grouped = self._all()
            removed = len(grouped.get(session_id, []))
            if not removed:
                return 0
            grouped.pop(session_id, None)
            self._rewrite(grouped)
            return removed

    def drop(self, session_id: str) -> int:
        return self.clear(session_id)

    def all_records(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for records in self._all().values() for r in records]

    def reload(self) -> None:
        with self._lock:
            self._cache = None
