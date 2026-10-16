"""知识库：文档入库、正文抽取索引与检索。"""
from __future__ import annotations

import json
import logging
import math
import re
import shutil
import uuid
from collections import OrderedDict
from datetime import datetime
from pathlib import Path

from .. import paths
from . import activity, extract

log = logging.getLogger(__name__)

_SPLIT_RE = re.compile(r"[\s,，、。;；:：!！?？/\\|\-—()（）\[\]【】{}\"'“”‘’]+")

# 索引文本缓存上限（字符数），避免一次检索把大量文档读进内存
_CACHE_CHARS = 8_000_000


class _TextCache:
    def __init__(self, limit: int = _CACHE_CHARS):
        self._limit = limit
        self._items: OrderedDict[str, str] = OrderedDict()
        self._chars = 0

    def get(self, key: str) -> str | None:
        value = self._items.get(key)
        if value is None:
            return None
        self._items.move_to_end(key)
        return value

    def put(self, key: str, value: str) -> None:
        if key in self._items:
            self._chars -= len(self._items.pop(key))
        self._items[key] = value
        self._chars += len(value)
        while self._chars > self._limit and len(self._items) > 1:
            _, evicted = self._items.popitem(last=False)
            self._chars -= len(evicted)

    def drop(self, key: str) -> None:
        value = self._items.pop(key, None)
        if value is not None:
            self._chars -= len(value)


def tokenize(query: str) -> list[str]:
    """把查询串拆成关键词（中英文混排都能用）。"""
    query = (query or "").strip().lower()
    if not query:
        return []
    tokens = [t for t in _SPLIT_RE.split(query) if t]
    result: list[str] = []
    for t in tokens:
        if t not in result:
            result.append(t)
    return result[:8]


class KnowledgeService:
    def __init__(self, config):
        self.config = config
        self._manifest_path = paths.knowledge_dir() / "manifest.json"
        self._cache = _TextCache()

    def enabled(self) -> bool:
        return self.config.skill_enabled("knowledge", True)

    # ---- 清单 ----------------------------------------------------------
    def _load_manifest(self) -> list[dict]:
        if not self._manifest_path.exists():
            return []
        try:
            data = json.loads(self._manifest_path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception as exc:
            log.error("知识库清单损坏（%s），已忽略：%s", self._manifest_path, exc)
            return []

    def _save_manifest(self, manifest: list[dict]) -> None:
        self._manifest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._manifest_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._manifest_path)

    def _index_path(self, doc_id: str) -> Path:
        return paths.knowledge_text_dir() / f"{doc_id}.txt"

    def _register(self, dest: Path, project_id: str) -> dict:
        doc_id = uuid.uuid4().hex[:8]
        entry = {
            "id": doc_id,
            "name": dest.name,
            "path": str(dest),
            "project_id": project_id,
            "added_at": datetime.now().isoformat(timespec="seconds"),
            "indexed": False,
            "chars": 0,
        }

        text = extract.extract_text(dest)
        if text is None:
            entry["index_note"] = (
                "该格式不支持正文抽取，仅能按文件名检索"
                if not extract.supports(dest)
                else "正文抽取失败，仅能按文件名检索"
            )
        elif not text.strip():
            entry["index_note"] = "未抽取到文本（可能是扫描件或空文档）"
        else:
            try:
                self._index_path(doc_id).write_text(text, encoding="utf-8")
                entry["indexed"] = True
                entry["chars"] = len(text)
            except OSError as exc:
                log.error("写入索引文本失败（%s）：%s", dest.name, exc)
                entry["index_note"] = f"索引写入失败：{exc}"

        manifest = self._load_manifest()
        manifest.append(entry)
        self._save_manifest(manifest)
        activity.log_activity(project_id, "knowledge", f"文档入库：{dest.name}")
        return entry

    # ---- 入库 ----------------------------------------------------------
    def add_document(self, src: str | Path, project_id: str = "default") -> dict:
        src = Path(src)
        if not src.exists():
            raise FileNotFoundError(src)
        dest = paths.knowledge_dir() / src.name
        if dest.exists():
            dest = paths.knowledge_dir() / f"{src.stem}_{uuid.uuid4().hex[:6]}{src.suffix}"
        shutil.copy2(src, dest)
        return self._register(dest, project_id)

    def add_text(self, text: str, project_id: str = "default") -> dict:
        name = f"text_{uuid.uuid4().hex[:8]}.md"
        dest = paths.knowledge_dir() / name
        dest.write_text(text, encoding="utf-8")
        return self._register(dest, project_id)

    def reindex(self, doc_id: str) -> bool:
        """重新抽取某份文档的正文（导入失败或安装了新解析库后使用）。"""
        manifest = self._load_manifest()
        for d in manifest:
            if d.get("id") != doc_id:
                continue
            path = Path(d.get("path", ""))
            if not path.exists():
                d["index_note"] = "原始文件已不存在"
                self._save_manifest(manifest)
                return False
            text = extract.extract_text(path)
            if not text or not text.strip():
                d["indexed"] = False
                d["chars"] = 0
                d["index_note"] = "重新抽取后仍无文本（可能是扫描件）"
                self._save_manifest(manifest)
                return False
            self._index_path(doc_id).write_text(text, encoding="utf-8")
            self._cache.drop(doc_id)
            d["indexed"] = True
            d["chars"] = len(text)
            d.pop("index_note", None)
            self._save_manifest(manifest)
            return True
        return False

    def list_documents(self) -> list[dict]:
        return self._load_manifest()

    def remove_document(self, doc_id: str) -> bool:
        """删除知识库文档（清单 + 原件 + 索引文本）。"""
        manifest = self._load_manifest()
        keep = []
        removed_path = None
        for d in manifest:
            if d.get("id") == doc_id:
                removed_path = d.get("path")
            else:
                keep.append(d)
        if removed_path is None:
            return False
        self._save_manifest(keep)
        self._cache.drop(doc_id)
        for target in (Path(removed_path), self._index_path(doc_id)):
            try:
                target.unlink(missing_ok=True)
            except OSError as exc:
                log.warning("删除知识库文件失败（%s）：%s", target, exc)
        return True

    # ---- 检索 ----------------------------------------------------------
    def _document_text(self, doc: dict) -> str | None:
        doc_id = doc.get("id") or ""
        cached = self._cache.get(doc_id)
        if cached is not None:
            return cached
        source = self._index_path(doc_id) if doc.get("indexed") else None
        if source is None or not source.exists():
            return None
        try:
            text = source.read_text(encoding="utf-8", errors="ignore")
        except OSError as exc:
            log.warning("读取索引失败（%s）：%s", doc.get("name"), exc)
            return None
        self._cache.put(doc_id, text)
        return text

    def search(self, query: str, limit: int = 5) -> list[dict]:
        """按文件名与正文检索，返回带评分与片段的文档列表。"""
        manifest = self._load_manifest()
        tokens = tokenize(query)
        if not tokens:
            return manifest[:limit]

        whole = (query or "").strip().lower()
        scored: list[dict] = []
        for d in manifest:
            name = (d.get("name") or "").lower()
            score = 0.0
            snippet = ""

            for token in tokens:
                if token in name:
                    score += 2.0
            if whole and whole in name:
                score += 3.0

            text = self._document_text(d)
            if text:
                low = text.lower()
                hits = 0
                first_pos = -1
                for token in tokens:
                    count = low.count(token)
                    if count:
                        hits += count
                        pos = low.find(token)
                        if pos >= 0 and (first_pos < 0 or pos < first_pos):
                            first_pos = pos
                if hits:
                    score += min(6.0, 1.0 + math.log2(hits + 1))
                    if whole and whole in low:
                        score += 4.0
                    if first_pos >= 0:
                        start = max(0, first_pos - 60)
                        snippet = text[start:first_pos + 440].replace("\n", " ").strip()
            if score > 0:
                item = dict(d)
                item["score"] = round(score, 2)
                item["snippet"] = snippet
                scored.append(item)

        scored.sort(key=lambda x: -x["score"])
        return scored[:limit]

    # ---- 概览 ----------------------------------------------------------
    def stats(self) -> dict:
        manifest = self._load_manifest()
        indexed = sum(1 for d in manifest if d.get("indexed"))
        return {
            "total": len(manifest),
            "indexed": indexed,
            "chars": sum(int(d.get("chars") or 0) for d in manifest),
        }
