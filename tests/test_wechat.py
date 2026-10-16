"""微信接入：内容类型判定、归类、消息归一化、状态与线程保护。"""
from __future__ import annotations

import threading
import time

import pytest

from yeccsh.services.wechat import WeChatService


class FakeMessage:
    def __init__(self, content="", sender="张三", mtype="friend", cls=None):
        self.content = content
        self.sender = sender
        self.type = mtype
        if cls:
            self.__class__ = cls


def make_image_msg(content=""):
    Image = type("Image", (FakeMessage,), {})
    return Image(content=content)


def make_file_msg(content=""):
    File = type("File", (FakeMessage,), {})
    return File(content=content)


def test_project_for_contact_by_keyword(config):
    svc = WeChatService(config)
    assert svc.project_for_contact("客户-张三") == "work"
    assert svc.project_for_contact("甲方李四") == "work"
    assert svc.project_for_contact("老王") == "default"
    assert svc.project_for_contact("") == "default"


def test_content_kind_detection(config):
    svc = WeChatService(config)
    assert svc._normalize_message(make_image_msg())["type"] == "image"
    assert svc._normalize_message(make_file_msg())["type"] == "file"
    assert svc._normalize_message(FakeMessage("你好"))["type"] == "text"
    Recall = type("RecallMessage", (FakeMessage,), {})
    assert svc._normalize_message(Recall())["type"] == "recall"


def test_normalize_keeps_sender_type_and_direction(config):
    svc = WeChatService(config)
    Friend = type("FriendMessage", (FakeMessage,), {})
    msg = svc._normalize_message(Friend("在吗", sender="老王"))
    assert msg["direction"] == "in"
    assert msg["sender_type"] == "friend"
    Self = type("SelfMessage", (FakeMessage,), {})
    assert svc._normalize_message(Self("我发的"))["direction"] == "out"


def test_get_new_messages_takes_tail_with_getallmessage(config):
    """回归：兜底拉取必须取最新消息，取头部会导致永远收不到新消息。"""
    class FakeWx:
        def GetAllMessage(self):
            return [FakeMessage(f"msg{i}", sender="群") for i in range(30)]

    svc = WeChatService(config)
    svc._module = object()
    svc._module_checked = True
    svc._wx = FakeWx()
    contents = [m["content"] for m in svc.get_new_messages(limit=5)]
    assert contents == ["msg25", "msg26", "msg27", "msg28", "msg29"]


def test_get_new_messages_prefers_next_new_message(config):
    class FakeWx:
        def __init__(self):
            self.calls = 0

        def GetNextNewMessage(self):
            self.calls += 1
            return FakeMessage(f"新{self.calls}") if self.calls <= 3 else None

    svc = WeChatService(config)
    svc._module = object()
    svc._module_checked = True
    svc._wx = FakeWx()
    assert [m["content"] for m in svc.get_new_messages(limit=10)] == ["新1", "新2", "新3"]


def test_status_shape_and_install_cache(config):
    svc = WeChatService(config)
    svc._module_checked = True  # 假装没装，避免测试真的去 import wxauto
    status = svc.status()
    assert status["installed"] is False
    assert set(status) >= {"installed", "running", "listening", "last_error",
                           "last_message_at", "note"}
    assert svc.installed() is False
    assert svc._module_checked is True


def test_recheck_installed_resets_cache(config, monkeypatch):
    svc = WeChatService(config)
    svc._module_checked = True
    calls = {"n": 0}

    def fake_import(name, *args, **kwargs):
        calls["n"] += 1
        raise ImportError("没装")

    monkeypatch.setattr("builtins.__import__", fake_import)
    assert svc.recheck_installed() is False
    assert calls["n"] >= 1


def test_start_listening_without_module_raises(config):
    svc = WeChatService(config)
    svc._module_checked = True
    with pytest.raises(RuntimeError):
        svc.start_listening(lambda m: None)


def test_listening_thread_lifecycle(config, monkeypatch):
    class FakeWx:
        def __init__(self):
            self.released = threading.Event()

        def GetNextNewMessage(self):
            self.released.wait(0.05)
            return None

    svc = WeChatService(config)
    svc._module = object()
    svc._module_checked = True
    svc._wx = FakeWx()
    received = []
    assert svc.start_listening(received.append) is True
    assert svc.listening is True
    time.sleep(0.05)
    svc.stop_listening()
    assert svc.listening is False
    assert svc._thread is None


def test_start_listening_rejects_when_thread_alive(config):
    svc = WeChatService(config)
    svc._module = object()
    svc._module_checked = True
    blocker = threading.Event()

    class FakeWx:
        def GetNextNewMessage(self):
            blocker.wait(2)
            return None

    svc._wx = FakeWx()
    svc.start_listening(lambda m: None)
    # 用一个永不退出的线程模拟「上一次监听还没退」
    stuck = threading.Thread(target=blocker.wait, args=(2,))
    stuck.start()
    svc._thread = stuck
    svc._listening = False
    assert svc.start_listening(lambda m: None) is False
    blocker.set()
    stuck.join(1)


def test_extract_file_path(config):
    svc = WeChatService(config)
    assert svc._extract_file_path({"file": "C:/a/b.pdf"}) == "C:/a/b.pdf"
    assert svc._extract_file_path({"content": "  报告.docx  "}) == "报告.docx"
    assert svc._extract_file_path({"content": "普通聊天"}) is None
    assert svc._extract_file_path({}) is None


def test_download_media_without_download_method(config):
    svc = WeChatService(config)
    assert svc.download_media(None) is None
    assert svc.download_media(object()) is None


def test_download_media_uses_returned_path(config, tmp_path, monkeypatch):
    svc = WeChatService(config)
    monkeypatch.setattr(type(svc), "_media_save_dir", lambda self: tmp_path)
    target = tmp_path / "pic.png"
    target.write_bytes(b"x")

    class Obj:
        def download(self):
            return str(target)

    assert svc.download_media(Obj()) == str(target)


def test_auto_download_respects_knowledge_skill(config, services, tmp_path):
    config.set_skill_enabled("knowledge", False)
    svc = services["wechat"]
    svc.set_knowledge(services["knowledge"])
    doc = tmp_path / "合同.pdf"
    doc.write_bytes(b"%PDF-1.4 fake")
    svc._handle_auto_download({"type": "file", "content": "合同.pdf",
                               "file": str(doc), "direction": "in", "sender": "客户-张三"})
    assert services["knowledge"].list_documents() == []


def test_auto_download_registers_file(config, services, tmp_path):
    svc = services["wechat"]
    svc.set_knowledge(services["knowledge"])
    doc = tmp_path / "合同.txt"
    doc.write_text("合同内容", encoding="utf-8")
    svc._handle_auto_download({"type": "file", "content": "合同.txt",
                               "file": str(doc), "direction": "in", "sender": "客户-张三"})
    docs = services["knowledge"].list_documents()
    assert len(docs) == 1
    assert docs[0]["project_id"] == "work", "应按联系人归类到对应项目"
