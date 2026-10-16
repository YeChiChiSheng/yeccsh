"""知识库：文档入库、正文抽取索引与检索。"""
from __future__ import annotations

import json
import logging
import math
import re
import shutil
import threading
import uuid
from collections import OrderedDict
from datetime import datetime
from pathlib import Path

from .. import paths
from . import activity, extract

log = logging.getLogger(__name__)

_SPLIT_RE = re.compile(r"[\s,，、。;；:：!！?？/\\|\-—()（）\[\]【】{}\"'“”‘’]+")
_CJK_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")

# 索引文本缓存上限（字符数），避免一次检索把大量文档读进内存
_CACHE_CHARS = 8_000_000

# 清单读-改-写全程串行；微信轮询线程与 UI 线程都会入库
_manifest_lock = threading.RLock()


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


def tokenize(query: str, max_tokens: int = 16) -> list[str]:
    """把查询串拆成关键词。中文没有词间空格，长串额外补 2-gram，避免整句只能精确匹配。"""
    text = (query or "").strip().lower()
    if not text:
        return []
    tokens: list[str] = []

    def add(token: str) -> None:
        if token and token not in tokens and len(tokens) < max_tokens:
            tokens.append(token)

    for piece in _SPLIT_RE.split(text):
        if not piece:
            continue
        add(piece)
        if _CJK_RE.search(piece) and len(piece) >= 3:
            for i in range(len(piece) - 1):
                add(piece[i:i + 2])
    return tokens


class KnowledgeService:
    def __init__(self, config):
        self.config = config
        self._manifest_path = paths.knowledge_dir() / "manifest.json"
        self._cache = _TextCache()
        self.corrupt_backup: str = ""
        self._migrate_manifest()

    def enabled(self) -> bool:
        return self.config.skill_enabled("knowledge", True)

    # ---- 清单 ----------------------------------------------------------
    def _load_manifest(self) -> list[dict]:
        if not self._manifest_path.exists():
            return []
        try:
            data = json.loads(self._manifest_path.read_text(encoding="utf-8"))
            if not isinstance(data, list):
                raise ValueError("清单根节点不是数组")
            return data
        except Exception as exc:
            # 损坏的清单绝不静默当空清单用（那会在下次保存时抹掉全部条目）
            log.error("知识库清单损坏：%s", exc)
            self.corrupt_backup = self._quarantine()
            return self._rebuild_manifest()

    def _quarantine(self) -> str:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        bad = self._manifest_path.with_name(f"manifest.bad-{stamp}.json")
        try:
            self._manifest_path.rename(bad)
            return str(bad)
        except OSError as exc:
            log.error("清单留档失败：%s", exc)
            return ""

    def _rebuild_manifest(self) -> list[dict]:
        """清单损坏后，按 knowledge 目录里的原件重建条目（正文需重新抽取）。"""
        manifest: list[dict] = []
        try:
            files = sorted(p for p in paths.knowledge_dir().iterdir()
                           if p.is_file() and not p.name.startswith("manifest"))
        except OSError as exc:
            log.error("重建清单时无法列出目录：%s", exc)
            return manifest
        for p in files:
            if p.suffix == ".tmp":
                continue
            manifest.append({
                "id": uuid.uuid4().hex[:8],
                "name": p.name,
                "path": str(p),
                "project_id": "default",
                "added_at": datetime.now().isoformat(timespec="seconds"),
                "indexed": False,
                "chars": 0,
                "index_note": "清单损坏后重建，请在右键菜单里重新抽取正文",
                "rebuilt": True,
            })
        log.warning("已按目录重建知识库清单，共 %d 条", len(manifest))
        self._save_manifest(manifest)
        return manifest

    def _save_manifest(self, manifest: list[dict]) -> None:
        self._manifest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._manifest_path.with_name(f"manifest.{uuid.uuid4().hex[:8]}.tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(manifest, f, ensure_ascii=False, indent=2)
                f.flush()
            tmp.replace(self._manifest_path)
        except OSError as exc:
            log.error("保存知识库清单失败：%s", exc)
            tmp.unlink(missing_ok=True)
            raise

    def _migrate_manifest(self) -> None:
        """兼容旧版本清单：补齐 id / indexed / chars 字段，使正文可检索。"""
        with _manifest_lock:
            manifest = self._load_manifest()
            changed = False
            for d in manifest:
                if not d.get("id"):
                    d["id"] = uuid.uuid4().hex[:8]
                    changed = True
                if "indexed" not in d:
                    idx = self._index_path(d["id"])
                    d["indexed"] = idx.exists()
                    d["chars"] = idx.stat().st_size if idx.exists() else 0
                    if not d["indexed"]:
                        d["index_note"] = "旧版本条目：尚未建立正文索引，可右键重新抽取"
                    changed = True
            if changed:
                self._save_manifest(manifest)
                log.info("知识库清单已迁移（%d 条）", len(manifest))

    def _index_path(self, doc_id: str) -> Path:
        return paths.knowledge_text_dir() / f"{doc_id}.txt"

    # ---- 入库 ----------------------------------------------------------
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
        self._build_index(entry, dest)

        with _manifest_lock:
            manifest = self._load_manifest()
            manifest.append(entry)
            self._save_manifest(manifest)
        activity.log_activity(project_id, "knowledge", f"文档入库：{dest.name}")
        return entry

    def _build_index(self, entry: dict, source: Path) -> bool:
        """抽取正文写入索引文件；结果写回 entry 的 indexed/chars/index_note。"""
        text = extract.extract_text(source)
        if text is None:
            entry["indexed"] = False
            entry["chars"] = 0
            entry["index_note"] = (
                "该格式不支持正文抽取，仅能按文件名检索"
                if not extract.supports(source)
                else "正文抽取失败，仅能按文件名检索"
            )
            return False
        if not text.strip():
            entry["indexed"] = False
            entry["chars"] = 0
            entry["index_note"] = "未抽取到文本（可能是扫描件或空文档）"
            return False
        try:
            self._index_path(entry["id"]).write_text(text, encoding="utf-8")
        except OSError as exc:
            log.error("写入索引文本失败（%s）：%s", source.name, exc)
            entry["indexed"] = False
            entry["chars"] = 0
            entry["index_note"] = f"索引写入失败：{exc}"
            return False
        entry["indexed"] = True
        entry["chars"] = len(text)
        entry.pop("index_note", None)
        return True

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
        """重新抽取某份文档的正文。"""
        with _manifest_lock:
            manifest = self._load_manifest()
            for d in manifest:
                if d.get("id") != doc_id:
                    continue
                path = Path(d.get("path", ""))
                if not path.exists():
                    d["indexed"] = False
                    d["chars"] = 0
                    d["index_note"] = "原始文件已不存在"
                    self._save_manifest(manifest)
                    return False
                ok = self._build_index(d, path)
                self._cache.drop(doc_id)
                self._save_manifest(manifest)
                return ok
        return False

    def reindex_all(self, only_missing: bool = True) -> dict:
        """批量重建正文索引，返回 {total, done, failed}。"""
        stats = {"total": 0, "done": 0, "failed": 0}
        with _manifest_lock:
            manifest = self._load_manifest()
            for d in manifest:
                if only_missing and d.get("indexed"):
                    continue
                path = Path(d.get("path", ""))
                stats["total"] += 1
                if not path.exists():
                    d["indexed"] = False
                    d["index_note"] = "原始文件已不存在"
                    stats["failed"] += 1
                    continue
                if self._build_index(d, path):
                    stats["done"] += 1
                    self._cache.drop(d.get("id") or "")
                else:
                    stats["failed"] += 1
            self._save_manifest(manifest)
        log.info("批量重建索引：%s", stats)
        return stats

    def list_documents(self) -> list[dict]:
        with _manifest_lock:
            return self._load_manifest()

    def remove_document(self, doc_id: str) -> bool:
        """删除知识库文档（清单 + 原件 + 索引文本）。"""
        with _manifest_lock:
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
        """读正文索引：只看索引文件是否存在，不受清单标志位影响（兼容旧条目）。"""
        doc_id = doc.get("id") or ""
        if not doc_id:
            return None
        cached = self._cache.get(doc_id)
        if cached is not None:
            return cached
        source = self._index_path(doc_id)
        if not source.exists():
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
        with _manifest_lock:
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
            first_pos = -1

            name_hits = sum(1 for t in tokens if t in name)
            if name_hits:
                score += 1.0 + 2.0 * name_hits
            if whole and whole in name:
                score += 3.0

            text = self._document_text(d)
            if text:
                low = text.lower()
                matched = 0
                hits = 0
                for token in tokens:
                    count = low.count(token)
                    if count:
                        matched += 1
                        hits += count
                        pos = low.find(token)
                        if pos >= 0 and (first_pos < 0 or pos < first_pos):
                            first_pos = pos
                if matched:
                    # 命中关键词比例 + 命中次数（对数压缩，避免长文档刷分）
                    score += 1.0 + 3.0 * (matched / len(tokens))
                    score += min(3.0, math.log2(hits + 1))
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
        with _manifest_lock:
            manifest = self._load_manifest()
        indexed = sum(1 for d in manifest if d.get("indexed"))
        return {
            "total": len(manifest),
            "indexed": indexed,
            "missing": len(manifest) - indexed,
            "chars": sum(int(d.get("chars") or 0) for d in manifest),
        }
