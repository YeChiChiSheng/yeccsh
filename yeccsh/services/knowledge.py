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
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from .. import paths
from . import activity, extract
from .clock import clock

log = logging.getLogger(__name__)

_SPLIT_RE = re.compile(r"[\s,，、。;；:：!！?？/\\|\-—()（）\[\]【】{}\"'“”‘’]+")
_CJK_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")

# 索引文本缓存上限（字符数）。单份文档最多 200 万字符，这里留出十几份的空间；
# 超限后按 LRU 淘汰，避免一次检索把整库读进内存。
_CACHE_CHARS = 32_000_000

# Windows 路径长度上限（不含长路径前缀）留出余量
_MAX_PATH_LENGTH = 240

# 清单读-改-写全程串行；微信轮询线程与 UI 线程都会入库
_manifest_lock = threading.RLock()

# 清单条目的 id 只允许 uuid4().hex[:8] 这种形式。manifest.json 是纯文本，
# 可能被手工编辑或被其它程序篡改，拼路径前一律先校验，避免拼出知识库之外的路径。
_ID_RE = re.compile(r"^[0-9a-f]{8}$", re.IGNORECASE)


def _valid_id(doc_id) -> bool:
    """id 是否合规（8 位十六进制）。"""
    return isinstance(doc_id, str) and _ID_RE.fullmatch(doc_id) is not None


class _TextCache:
    """带锁的 LRU 文本缓存（检索线程与 UI 线程都会碰）。"""

    def __init__(self, limit: int = _CACHE_CHARS):
        self._limit = limit
        self._items: OrderedDict[str, str] = OrderedDict()
        self._chars = 0
        self._lock = threading.RLock()

    def get(self, key: str) -> str | None:
        with self._lock:
            value = self._items.get(key)
            if value is None:
                return None
            self._items.move_to_end(key)
            return value

    def put(self, key: str, value: str) -> None:
        with self._lock:
            if key in self._items:
                self._chars -= len(self._items.pop(key))
            self._items[key] = value
            self._chars += len(value)
            while self._chars > self._limit and len(self._items) > 1:
                _, evicted = self._items.popitem(last=False)
                self._chars -= len(evicted)

    def drop(self, key: str) -> None:
        with self._lock:
            value = self._items.pop(key, None)
            if value is not None:
                self._chars -= len(value)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._chars = 0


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
        self.migrate()

    def enabled(self) -> bool:
        return self.config.skill_enabled("knowledge", True)

    def reset_cache(self) -> None:
        """丢弃正文缓存（恢复备份后必须调用，否则检索到的还是旧内容）。"""
        self._cache.clear()

    # ---- 清单 ----------------------------------------------------------
    def _load_manifest(self) -> list[dict]:
        if not self._manifest_path.exists():
            return []
        try:
            data = json.loads(self._manifest_path.read_text(encoding="utf-8"))
            if not isinstance(data, list):
                raise ValueError("清单根节点不是数组")
            return [d for d in data if isinstance(d, dict)]
        except Exception as exc:
            # 损坏的清单绝不静默当空清单用（那会在下次保存时抹掉全部条目）
            log.error("知识库清单损坏：%s", exc)
            self.corrupt_backup = self._quarantine()
            return self._rebuild_manifest()

    def _quarantine(self) -> str:
        stamp = clock.now().strftime("%Y%m%d_%H%M%S")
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
                "added_at": clock.now().isoformat(timespec="seconds"),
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

    def migrate(self) -> int:
        """兼容旧版本/旧备份的清单：补齐 id、indexed、chars 字段。

        公开方法：恢复备份之后也要再调一次，否则旧条目会缺 id 而后续操作报错。
        """
        changed = 0
        with _manifest_lock:
            manifest = self._load_manifest()
            for d in manifest:
                if not _valid_id(d.get("id")):
                    d["id"] = uuid.uuid4().hex[:8]
                    changed += 1
                if "indexed" not in d:
                    index_path = self._index_path(d["id"])
                    if index_path is not None and index_path.exists():
                        try:
                            d["chars"] = len(index_path.read_text(encoding="utf-8", errors="ignore"))
                            d["indexed"] = True
                        except OSError as exc:
                            log.warning("读取索引失败（%s）：%s", d.get("name"), exc)
                            d["indexed"] = False
                            d["chars"] = 0
                    else:
                        d["indexed"] = False
                        d["chars"] = 0
                        d["index_note"] = "旧版本条目：尚未建立正文索引，可右键重新抽取"
                    changed += 1
            if changed:
                self._save_manifest(manifest)
                log.info("知识库清单已迁移（%d 处变更，共 %d 条）", changed, len(manifest))
        return changed

    def _index_path(self, doc_id: str) -> Path | None:
        """索引文本路径；id 不合规时返回 None（调用方一律按「未索引」处理）。"""
        if not _valid_id(doc_id):
            log.warning("知识库条目 id 不合规，拒绝拼接索引路径：%r", doc_id)
            return None
        return paths.knowledge_text_dir() / f"{doc_id}.txt"

    @staticmethod
    def _ensure_id(entry: dict) -> bool:
        """补齐缺失或不合规的 id（旧版本清单 / 被篡改的清单）。"""
        if not _valid_id(entry.get("id")):
            entry["id"] = uuid.uuid4().hex[:8]
            return True
        return False

    @staticmethod
    def _entry_source(entry: dict) -> Path | None:
        """清单条目的原件路径，必须真实落在 knowledge 目录内。

        `path` 同样来自 manifest.json，可能被篡改指向应用配置或任意文件；
        越界条目一律返回 None，调用方既不能读、也不能抽正文、更不能删。
        """
        raw = str(entry.get("path") or "").strip()
        if not raw:
            return None
        try:
            candidate = Path(raw).resolve()
            root = paths.knowledge_dir().resolve()
        except (OSError, ValueError) as exc:
            log.warning("知识库条目路径无法解析（%s）：%s", entry.get("name"), exc)
            return None
        if not candidate.is_relative_to(root):
            log.warning("知识库条目路径越界，已跳过：%s（%s）", entry.get("name"), raw)
            return None
        return candidate

    # ---- 入库 ----------------------------------------------------------
    def _register(self, dest: Path, project_id: str) -> dict:
        entry = {
            "id": uuid.uuid4().hex[:8],
            "name": dest.name,
            "path": str(dest),
            "project_id": project_id,
            "added_at": clock.now().isoformat(timespec="seconds"),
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
        self._ensure_id(entry)
        if extract.too_large(source):
            entry["indexed"] = False
            entry["chars"] = 0
            entry["index_note"] = (
                f"文件过大（超过 {extract.MAX_FILE_BYTES // 1024 // 1024} MB），未建立正文索引"
            )
            return False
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
        index_path = self._index_path(entry.get("id") or "")
        if index_path is None:
            entry["indexed"] = False
            entry["chars"] = 0
            entry["index_note"] = "条目 id 不合规，未建立正文索引（可重新入库修复）"
            return False
        try:
            # 独立的 MCP 进程也会读索引，避免它读到一半写入的正文。
            tmp = index_path.with_suffix(f".{uuid.uuid4().hex}.tmp")
            tmp.write_text(text, encoding="utf-8")
            tmp.replace(index_path)
        except OSError as exc:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                log.warning("索引临时文件清理失败")
            log.error("写入索引文本失败（%s）：%s", source.name, exc)
            entry["indexed"] = False
            entry["chars"] = 0
            entry["index_note"] = f"索引写入失败：{exc}"
            return False
        entry["indexed"] = True
        entry["chars"] = len(text)
        entry.pop("index_note", None)
        return True

    def _unique_dest(self, src: Path) -> Path:
        """选一个不冲突的目标路径（用独占创建避免两个线程撞名）。"""
        base = paths.knowledge_dir() / src.name
        for attempt in range(20):
            candidate = (base if attempt == 0
                         else base.with_name(f"{base.stem}_{uuid.uuid4().hex[:6]}{base.suffix}"))
            if len(str(candidate)) > _MAX_PATH_LENGTH:
                raise RuntimeError(
                    f"文件名过长，可能导致 Windows 无法保存：{candidate.name}"
                )
            return candidate
        raise RuntimeError("无法为文档分配唯一文件名")

    def add_document(self, src: str | Path, project_id: str = "default") -> dict:
        src = Path(src)
        if not src.exists():
            raise FileNotFoundError(src)
        base = paths.knowledge_dir() / src.name
        if len(str(base)) > _MAX_PATH_LENGTH:
            raise RuntimeError(f"文件名过长，可能导致 Windows 无法保存：{src.name}")

        dest = None
        for attempt in range(20):
            candidate = (base if attempt == 0
                         else base.with_name(f"{base.stem}_{uuid.uuid4().hex[:6]}{base.suffix}"))
            try:
                # 独占创建 + 流式复制：两个线程同时入库同名文件也不会互相覆盖
                with open(src, "rb") as fin, open(candidate, "xb") as fout:
                    shutil.copyfileobj(fin, fout)
                dest = candidate
                break
            except FileExistsError:
                continue
            except OSError as exc:
                raise RuntimeError(f"复制文件失败：{exc}") from exc
        if dest is None:
            raise RuntimeError("知识库目录里同名文档过多，无法入库")
        return self._register(dest, project_id)

    def add_text(self, text: str, project_id: str = "default") -> dict:
        name = f"text_{uuid.uuid4().hex[:8]}.md"
        dest = paths.knowledge_dir() / name
        dest.write_text(text, encoding="utf-8")
        return self._register(dest, project_id)

    def _refresh_index(self, entry: dict) -> bool:
        path = self._entry_source(entry)
        if path is None or not path.exists():
            entry["indexed"] = False
            entry["chars"] = 0
            entry["index_note"] = ("原始文件已不存在" if path is not None
                                   else "原始文件路径无效或不在知识库目录内")
            ok = False
        else:
            ok = self._build_index(entry, path)
        doc_id = entry["id"]
        self._cache.drop(doc_id)
        if not ok:
            index_path = self._index_path(doc_id)
            if index_path is not None:
                try:
                    index_path.unlink(missing_ok=True)
                except OSError:
                    log.warning("未能清理失效的索引：%s", doc_id)
        return ok

    def reindex(self, doc_id: str) -> bool:
        """重新抽取某份文档的正文（解析在锁外做，不阻塞其它线程）。"""
        with _manifest_lock:
            manifest = self._load_manifest()
            entry = next((d for d in manifest if d.get("id") == doc_id), None)
            if entry is None:
                return False
            if self._ensure_id(entry):
                doc_id = entry["id"]
                self._save_manifest(manifest)

        ok = self._refresh_index(entry)
        with _manifest_lock:
            manifest = self._load_manifest()
            for i, d in enumerate(manifest):
                if d.get("id") == doc_id:
                    manifest[i] = entry
                    break
            else:
                # 索引期间文档已被删除，不能把快照写回清单。
                return False
            self._save_manifest(manifest)
        return ok

    def reindex_all(self, only_missing: bool = True) -> dict:
        """批量重建正文索引，返回 {total, done, failed}。

        解析（可能很慢）全程在锁外做，只在开始/结束时短暂加锁，
        避免把微信轮询线程阻塞在清单锁上。
        """
        with _manifest_lock:
            snapshot = [dict(d) for d in self._load_manifest()]

        stats = {"total": 0, "done": 0, "failed": 0}
        updates: dict[str, dict] = {}
        for entry in snapshot:
            if only_missing and entry.get("indexed"):
                continue
            stats["total"] += 1
            # 缺 id / id 不合规的条目也要能参与重建：先补一个合法 id，
            # 否则下面回写 updates 时会 KeyError 打断整批重建。
            original_id = str(entry.get("id") or "")
            changed = self._ensure_id(entry)
            if self._refresh_index(entry):
                stats["done"] += 1
            else:
                stats["failed"] += 1
            # 回写按清单里的原 id 命中；id 是本次补出来的条目才用新 id
            updates[original_id if (changed and original_id) else entry["id"]] = entry

        if updates:
            with _manifest_lock:
                manifest = self._load_manifest()
                for i, d in enumerate(manifest):
                    replacement = updates.get(d.get("id") or "")
                    if replacement is not None:
                        manifest[i] = replacement
                self._save_manifest(manifest)
        log.info("批量重建索引：%s", stats)
        return stats

    def list_documents(self) -> list[dict]:
        with _manifest_lock:
            return self._load_manifest()

    def remove_document(self, doc_id: str) -> bool:
        """删除知识库文档。

        先删原件，删得掉才从清单里移除 —— 否则原件会被 Windows 占用而永远留在磁盘上，
        用户既看不到也删不掉，重建清单时还会「复活」。
        """
        with _manifest_lock:
            manifest = self._load_manifest()
            entry = next((d for d in manifest if d.get("id") == doc_id), None)
            if entry is None:
                return False

        original = self._entry_source(entry)
        if original is not None and original.exists():
            try:
                original.unlink()
            except OSError as exc:
                log.warning("删除知识库原件失败（%s）：%s", original, exc)
                return False
        index_path = self._index_path(doc_id)
        if index_path is not None:
            try:
                index_path.unlink(missing_ok=True)
            except OSError as exc:
                log.warning("删除索引文本失败（%s）：%s", doc_id, exc)

        with _manifest_lock:
            manifest = self._load_manifest()
            keep = [d for d in manifest if d.get("id") != doc_id]
            if len(keep) == len(manifest):
                return False
            self._save_manifest(keep)
        self._cache.drop(doc_id)
        return True

    # ---- 检索 ----------------------------------------------------------
    def _document_text(self, doc: dict) -> str | None:
        """重建失败后即使旧索引文件仍被占用，也不能再提供旧正文。"""
        if doc.get("indexed") is not True:
            return None
        doc_id = doc.get("id") or ""
        if not doc_id:
            return None
        cached = self._cache.get(doc_id)
        if cached is not None:
            return cached
        source = self._index_path(doc_id)
        if source is None or not source.exists():
            return None
        try:
            text = source.read_text(encoding="utf-8", errors="ignore")
        except OSError as exc:
            log.warning("读取索引失败（%s）：%s", doc.get("name"), exc)
            return None
        self._cache.put(doc_id, text)
        return text

    def search(self, query: str, limit: int = 5, project_id: str | None = None) -> list[dict]:
        """先限定项目，再读索引和排序。未指定项目时检索全部文档。"""
        manifest = self.list_documents()
        if project_id is not None:
            if not project_id:
                return []
            manifest = [d for d in manifest
                        if d.get("project_id") == project_id and not d.get("rebuilt")]
        return rank_documents(manifest, query, limit, self._document_text)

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


def rank_documents(manifest: list[dict], query: str, limit: int,
                   read_text: Callable[[dict], str | None]) -> list[dict]:
    """只对调用方已授权的文档评分。桌面端与只读 MCP 进程各自负责读索引。"""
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

        text = read_text(d)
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
