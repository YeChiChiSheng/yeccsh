"""消息落盘：追加、惰性缓存、清空重写、失败透出。"""
from __future__ import annotations

import json

import yeccsh.paths as paths
from yeccsh.services.messages import MessageStore


def test_append_and_reload(data_home):
    store = MessageStore()
    store.append("s1", {"direction": "me", "content": "你好"})
    store.append("s1", {"direction": "assistant", "content": "你好，我是助手"})
    store.append("s2", {"direction": "in", "sender": "张三", "content": "文件在这"})

    assert store.count("s1") == 2
    assert store.count("s2") == 1
    assert store.total_count() == 3

    reopened = MessageStore()
    assert [r["content"] for r in reopened.load("s1")] == ["你好", "你好，我是助手"]


def test_non_whitelisted_fields_are_dropped(data_home):
    store = MessageStore()
    store.append("s1", {"direction": "in", "content": "x", "_obj": object(),
                        "chat": "张三", "img": ""})
    record = store.load("s1")[0]
    assert "_obj" not in record
    assert record["chat"] == "张三"
    assert "img" not in record  # 空值不写
    assert record["ts"]


def test_timestamp_is_added(data_home):
    store = MessageStore()
    record = store.append("s1", {"direction": "me", "content": "x"})
    assert len(record["ts"]) == 19


def test_clear_rewrites_from_disk_not_memory(data_home):
    """回归：清空某个话题时，不能把磁盘上「内存缓存里没有」的消息一起抹掉。"""
    store = MessageStore()
    store.append("s1", {"direction": "me", "content": "内存里的"})

    # 模拟外部（例如恢复备份）直接改了磁盘：新增了 s2 的消息
    with open(paths.messages_file(), "a", encoding="utf-8") as f:
        f.write(json.dumps({"session_id": "s2", "direction": "in",
                            "content": "磁盘上新增的", "ts": "2026-01-01T00:00:00"},
                           ensure_ascii=False) + "\n")

    assert store.clear("s1") == 1
    still = MessageStore()
    assert still.count("s1") == 0
    assert still.count("s2") == 1, "清空 s1 不应影响磁盘上的 s2"
    assert still.load("s2")[0]["content"] == "磁盘上新增的"


def test_reload_picks_up_external_changes(data_home):
    store = MessageStore()
    store.append("s1", {"direction": "me", "content": "旧"})
    assert store.count("s1") == 1

    with open(paths.messages_file(), "a", encoding="utf-8") as f:
        f.write(json.dumps({"session_id": "s1", "direction": "me", "content": "恢复进来的"},
                           ensure_ascii=False) + "\n")
    assert store.count("s1") == 1  # 缓存还没刷新

    store.reload()
    assert store.count("s1") == 2
    assert [r["content"] for r in store.load("s1")] == ["旧", "恢复进来的"]


def test_drop_and_total_count(data_home):
    store = MessageStore()
    store.append("a", {"direction": "me", "content": "1"})
    store.append("b", {"direction": "me", "content": "2"})
    store.append("b", {"direction": "me", "content": "3"})
    assert store.drop("b") == 2
    assert store.total_count() == 1


def test_unsaved_record_is_flagged(data_home, monkeypatch):
    store = MessageStore()

    def boom(*args, **kwargs):
        raise OSError("磁盘已满")

    monkeypatch.setattr("builtins.open", boom)
    record = store.append("s1", {"direction": "me", "content": "写不进去"})
    assert record.get("_unsaved") is True
    assert "磁盘已满" in store.last_error


def test_broken_lines_are_skipped(data_home):
    store = MessageStore()
    store.append("s1", {"direction": "me", "content": "好行"})
    with open(paths.messages_file(), "a", encoding="utf-8") as f:
        f.write("这不是 JSON\n\n")
        f.write(json.dumps({"no_session": True}) + "\n")
    reopened = MessageStore()
    assert reopened.count("s1") == 1
    assert reopened.total_count() == 1


def test_empty_session_id_is_safe(data_home):
    store = MessageStore()
    assert store.count("") == 0
    assert store.load("") == []
    assert store.clear("") == 0


def test_clear_aborts_when_read_fails(data_home, monkeypatch):
    """回归：读取失败时绝不能重写文件，否则可能清空全部话题。"""
    store = MessageStore()
    store.append("s1", {"direction": "me", "content": "必须保留"})
    before = paths.messages_file().read_text(encoding="utf-8")

    def boom(self, strict=False):
        raise OSError("模拟磁盘读取失败")
        yield  # pragma: no cover

    monkeypatch.setattr(MessageStore, "_iter_lines", boom)
    assert store.clear("s1") == -1
    assert "读取" in store.last_error
    assert paths.messages_file().read_text(encoding="utf-8") == before


def test_partial_multibyte_tail_does_not_crash(data_home):
    """文件尾部有半截多字节字符时，载入/统计不能抛 UnicodeDecodeError。"""
    store = MessageStore()
    store.append("s1", {"direction": "me", "content": "完整行"})
    with open(paths.messages_file(), "ab") as f:
        f.write(b"\xe4\xb8")  # 半个 UTF-8 汉字

    reopened = MessageStore()
    assert reopened.count("s1") == 1
    assert [r["content"] for r in reopened.load("s1")] == ["完整行"]
    assert reopened.total_count() == 1
