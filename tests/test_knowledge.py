"""知识库：索引建立、检索、清单损坏保护、旧数据迁移。"""
from __future__ import annotations

import json

import yeccsh.paths as paths
from yeccsh.services.knowledge import KnowledgeService, tokenize


def write_doc(tmp_path, name: str, text: str):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def test_add_document_builds_index(config, tmp_path):
    kb = KnowledgeService(config)
    entry = kb.add_document(write_doc(tmp_path, "笔记.txt", "会议纪要：讨论预算与排期。"), "default")
    assert entry["indexed"] is True
    assert entry["chars"] > 0
    assert "index_note" not in entry
    assert (paths.knowledge_text_dir() / f"{entry['id']}.txt").exists()


def test_search_hits_file_name(config, tmp_path):
    kb = KnowledgeService(config)
    kb.add_document(write_doc(tmp_path, "预算表.txt", "无关内容"), "default")
    hits = kb.search("预算表")
    assert hits and hits[0]["name"] == "预算表.txt"


def test_search_hits_body_with_natural_chinese(config, tmp_path):
    """回归：中文问句没有空格，整句当一个 token 会永远搜不到。"""
    kb = KnowledgeService(config)
    kb.add_document(write_doc(tmp_path, "会议.txt", "会议纪要：讨论了预算与排期问题。"), "default")
    kb.add_document(write_doc(tmp_path, "其他.txt", "今天天气不错。"), "default")
    hits = kb.search("会议纪要里提到了什么内容")
    assert hits, "中文自然语言查询应能命中正文"
    assert hits[0]["name"] == "会议.txt"
    assert "预算" in hits[0]["snippet"]


def test_search_multi_keyword_and_no_match(config, tmp_path):
    kb = KnowledgeService(config)
    kb.add_document(write_doc(tmp_path, "a.txt", "苹果 香蕉 橙子"), "default")
    assert kb.search("香蕉 橙子")
    assert kb.search("完全不存在的词汇zzz") == []


def test_unsupported_format_is_marked(config, tmp_path):
    kb = KnowledgeService(config)
    binary = tmp_path / "x.bin"
    binary.write_bytes(b"\x00\x01\x02")
    entry = kb.add_document(binary, "default")
    assert entry["indexed"] is False
    assert "不支持" in entry["index_note"]
    assert kb.search("x")[0]["name"] == "x.bin"  # 仍能按文件名检索


def test_empty_document_marked_unindexed(config, tmp_path):
    kb = KnowledgeService(config)
    entry = kb.add_document(write_doc(tmp_path, "空.txt", "   "), "default")
    assert entry["indexed"] is False
    assert "未抽取到文本" in entry["index_note"]


def test_add_text_and_remove(config, tmp_path):
    kb = KnowledgeService(config)
    entry = kb.add_text("知识库里的纯文本：苹果 香蕉", "default")
    assert kb.search("香蕉")
    assert kb.remove_document(entry["id"]) is True
    assert kb.search("香蕉") == []
    assert not (paths.knowledge_text_dir() / f"{entry['id']}.txt").exists()
    assert kb.remove_document("不存在的id") is False


def test_duplicate_names_do_not_overwrite(config, tmp_path):
    kb = KnowledgeService(config)
    src = write_doc(tmp_path, "同名.txt", "第一版内容")
    first = kb.add_document(src, "default")
    src.write_text("第二版内容", encoding="utf-8")
    second = kb.add_document(src, "default")
    assert first["path"] != second["path"]
    assert len(kb.list_documents()) == 2


def test_manifest_corruption_is_quarantined_and_rebuilt(config, tmp_path):
    """回归：清单损坏不能被当成空清单，否则下次保存会抹掉全部条目。"""
    kb = KnowledgeService(config)
    entry = kb.add_document(write_doc(tmp_path, "重要.txt", "别丢了我"), "default")

    manifest = paths.knowledge_dir() / "manifest.json"
    manifest.write_text("{ 坏掉的清单", encoding="utf-8")

    kb2 = KnowledgeService(config)
    docs = kb2.list_documents()
    assert kb2.corrupt_backup, "损坏的清单应留档"
    assert (paths.knowledge_dir() / f"manifest.bad-").exists() or list(
        paths.knowledge_dir().glob("manifest.bad-*.json"))
    names = [d["name"] for d in docs]
    assert "重要.txt" in names, "重建后原件仍应出现在清单里"
    rebuilt = next(d for d in docs if d["name"] == "重要.txt")
    assert rebuilt["indexed"] is False
    assert "重新抽取" in rebuilt["index_note"]
    # 重建 + 重新索引后正文可搜
    assert kb2.reindex(rebuilt["id"]) is True
    assert kb2.search("别丢了我")
    # 原条目还在（只是 id 变了）
    assert entry["name"] == rebuilt["name"]


def test_legacy_manifest_entries_get_migrated(config, tmp_path):
    """旧版本清单没有 indexed 字段，迁移后应能检索正文。"""
    kb = KnowledgeService(config)
    entry = kb.add_document(write_doc(tmp_path, "旧文档.txt", "旧文档里有独特词槐树"), "default")

    manifest = paths.knowledge_dir() / "manifest.json"
    legacy = json.loads(manifest.read_text(encoding="utf-8"))
    for d in legacy:
        d.pop("indexed", None)
        d.pop("chars", None)
    manifest.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")

    kb2 = KnowledgeService(config)
    migrated = next(d for d in kb2.list_documents() if d["name"] == "旧文档.txt")
    assert migrated["indexed"] is True
    assert kb2.search("槐树"), "迁移后应能搜到旧文档正文"


def test_manifest_without_id_gets_one(config, tmp_path):
    paths.knowledge_dir().mkdir(parents=True, exist_ok=True)
    manifest = paths.knowledge_dir() / "manifest.json"
    manifest.write_text(json.dumps([{"name": "无id.txt", "path": "x", "project_id": "default"}]),
                        encoding="utf-8")
    kb = KnowledgeService(config)
    doc = kb.list_documents()[0]
    assert doc["id"]


def test_reindex_all(config, tmp_path):
    kb = KnowledgeService(config)
    kb.add_document(write_doc(tmp_path, "a.txt", "内容甲"), "default")
    kb.add_document(write_doc(tmp_path, "b.txt", "内容乙"), "default")
    stats = kb.reindex_all()
    assert stats["total"] == 0, "已索引的文档默认不重复处理"

    manifest = paths.knowledge_dir() / "manifest.json"
    docs = json.loads(manifest.read_text(encoding="utf-8"))
    for d in docs:
        d["indexed"] = False
        d["chars"] = 0
    manifest.write_text(json.dumps(docs, ensure_ascii=False), encoding="utf-8")

    stats = KnowledgeService(config).reindex_all()
    assert stats["total"] == 2 and stats["done"] == 2 and stats["failed"] == 0


def test_stats(config, tmp_path):
    kb = KnowledgeService(config)
    kb.add_document(write_doc(tmp_path, "ok.txt", "有内容"), "default")
    binary = tmp_path / "no.bin"
    binary.write_bytes(b"\x00")
    kb.add_document(binary, "default")
    stats = kb.stats()
    assert stats["total"] == 2 and stats["indexed"] == 1 and stats["missing"] == 1


def test_tokenize_splits_chinese():
    tokens = tokenize("会议纪要里提到了什么")
    assert "会议纪要里提到了什么" in tokens
    assert "会议" in tokens and "纪要" in tokens
    assert len(tokens) <= 16


def test_tokenize_handles_latin_and_empty():
    assert tokenize("") == []
    assert tokenize("  ") == []
    tokens = tokenize("budget report 2026")
    assert "budget" in tokens and "report" in tokens and "2026" in tokens


def test_search_respects_limit(config, tmp_path):
    kb = KnowledgeService(config)
    for i in range(6):
        kb.add_document(write_doc(tmp_path, f"f{i}.txt", "共同关键词 内容"), "default")
    assert len(kb.search("共同关键词", limit=3)) == 3
