"""微信接入：内容类型判定、归类、消息归一化、状态与线程保护。"""
from __future__ import annotations

import threading
import time
import types

import pytest

from yeccsh.services import wechat as wechat_module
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
    config.remove_project("default")
    assert svc.project_for_contact("老王") == "work"
    assert svc.project_for_contact("") == "work"


def test_listen_callback_preserves_chat_id(config):
    from types import SimpleNamespace

    svc = WeChatService(config)
    received = []
    svc._on_message = received.append
    svc._listen_callback(FakeMessage("新消息"), SimpleNamespace(who="群", chat_id="wx-group"))
    assert received[0]["chat_id"] == "wx-group"
    assert received[0]["chat"] == "群"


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
    # 回归：文本内容永远不能被当成文件路径
    assert svc._extract_file_path({"content": "  报告.docx  "}) is None
    assert svc._extract_file_path({"content": "C:\\Users\\me\\passwords.txt"}) is None
    assert svc._extract_file_path({"content": "普通聊天"}) is None
    assert svc._extract_file_path({}) is None


def test_extract_file_path_rejects_unc_and_relative(config):
    svc = WeChatService(config)
    assert svc._extract_file_path({"file": r"\\attacker\share\x.pdf"}) is None
    assert svc._extract_file_path({"file": "relative/报告.pdf"}) is None


def test_text_message_is_never_ingested(config, services, tmp_path):
    """回归：联系人发来一个本机路径字符串，不能把该文件复制进知识库。"""
    svc = services["wechat"]
    svc.set_knowledge(services["knowledge"])
    secret = tmp_path / "passwords.txt"
    secret.write_text("password=hunter2", encoding="utf-8")
    svc._handle_auto_download({
        "type": "text", "content": str(secret), "direction": "in", "sender": "客户-张三",
    })
    assert services["knowledge"].list_documents() == []


def test_unc_file_message_is_not_ingested(config, services):
    """UNC 路径在 exists() 时就会发起 SMB 连接，必须在入库前拒绝。"""
    svc = services["wechat"]
    svc.set_knowledge(services["knowledge"])
    svc._handle_auto_download({
        "type": "file", "file": r"\\attacker\share\报告.pdf",
        "direction": "in", "sender": "客户-张三",
    })
    assert services["knowledge"].list_documents() == []


def test_send_message_surfaces_wxauto_failure(config):
    """回归：wxauto4 的 SendMsg 返回值被忽略过，发送失败会被报成成功。"""
    svc = WeChatService(config)

    class FakeWx:
        def SendMsg(self, text, contact):
            return types.SimpleNamespace(is_success=False, message="对方已开启好友验证")

    svc._module = object()
    svc._module_checked = True
    svc._wx = FakeWx()
    with pytest.raises(RuntimeError) as err:
        svc.send_message("老王", "你好")
    assert "发送失败" in str(err.value)
    assert "好友验证" in str(err.value)


def test_send_message_accepts_success_response(config):
    svc = WeChatService(config)

    class FakeWx:
        def SendMsg(self, text, contact):
            return types.SimpleNamespace(is_success=True)

    svc._module = object()
    svc._module_checked = True
    svc._wx = FakeWx()
    svc.send_message("老王", "你好")  # 不抛异常即可


def test_stop_is_not_blocked_by_slow_client_construction(config):
    """回归：WeChat() 构造在锁内时，停止监听/退出会被 UIA 初始化拖住。"""
    svc = WeChatService(config)
    started = threading.Event()
    release = threading.Event()

    class SlowWeChat:
        def __init__(self, *args, **kwargs):
            started.set()
            release.wait(5)

    svc._module = types.SimpleNamespace(WeChat=SlowWeChat)
    svc._module_checked = True
    worker = threading.Thread(target=svc.start, daemon=True)
    worker.start()
    assert started.wait(2), "构造应已开始"

    began = time.monotonic()
    svc.stop_listening()
    elapsed = time.monotonic() - began
    release.set()
    worker.join(2)
    assert elapsed < 1.0, f"stop_listening 被构造阻塞了 {elapsed:.1f} 秒"


def test_subscribe_contacts_picks_up_new_sessions(config):
    """回归：回调模式下 AddListenChat 只在启动时订阅一次，新会话收不到消息。"""
    svc = WeChatService(config)

    class FakeWx:
        def __init__(self):
            self.names = ["客户-张三"]
            self.subscribed: list[str] = []

        def GetSession(self):
            return [types.SimpleNamespace(name=n) for n in self.names]

        def AddListenChat(self, name, callback):
            self.subscribed.append(name)

    svc._module = object()
    svc._module_checked = True
    fake = FakeWx()
    svc._wx = fake

    svc._subscribe_contacts()
    svc._subscribe_contacts()
    assert fake.subscribed == ["客户-张三"], "已订阅的会话不能重复订阅"

    fake.names.append("新客户-李四")
    svc._subscribe_contacts()
    assert fake.subscribed == ["客户-张三", "新客户-李四"]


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


# ---- 轮询失败后自动重建连接 ---------------------------------------------

class _FastTime:
    """把轮询线程里的 sleep 换成空转，避免回归用例真的等 1 秒。"""

    def __init__(self):
        self._t = 0.0

    def sleep(self, _seconds=0.0):
        pass

    def monotonic(self):
        self._t += 0.001
        return self._t


def install_fake_module(svc):
    """把 svc._module 换成假 wxauto 模块，返回统计构造次数的字典。"""
    stat = {"created": 0}

    class FakeWeChat:
        def __init__(self, *args, **kwargs):
            stat["created"] += 1
            self.pending = []

        def GetNextNewMessage(self):
            return self.pending.pop(0) if self.pending else None

    svc._module = types.SimpleNamespace(WeChat=FakeWeChat)
    svc._module_checked = True
    return stat


def _fail(svc, times=None):
    for _ in range(wechat_module._FAILURE_THRESHOLD if times is None else times):
        svc._note_failure("轮询微信消息失败", RuntimeError("UIA 失效"))


def test_failures_rebuild_client(config, monkeypatch):
    """连续失败到阈值：丢掉坏客户端、重新构造、计数与错误一起清零。"""
    monkeypatch.setattr(wechat_module, "_RECOVER_INTERVAL", 0.0)
    svc = WeChatService(config)
    stat = install_fake_module(svc)
    broken = object()
    svc._wx = broken
    svc._listening = True
    _fail(svc)
    assert stat["created"] == 1, "应重新构造一次微信客户端"
    assert svc._wx is not broken and svc._wx is not None
    assert svc._failures == 0
    assert svc._last_error == ""


def test_recover_respects_cooldown(config):
    """冷却期内继续失败只更新状态文案，不重复构造客户端。"""
    svc = WeChatService(config)
    stat = install_fake_module(svc)
    svc._wx = object()
    svc._listening = True
    _fail(svc)
    assert stat["created"] == 1
    rebuilt = svc._wx
    _fail(svc)
    assert stat["created"] == 1, "冷却期内不应重复重建"
    assert svc._wx is rebuilt
    assert svc._last_error, "冷却期内仍要写失败状态"


def test_recover_skipped_when_not_listening(config):
    """没在监听就不重建（用户已停止监听）。"""
    svc = WeChatService(config)
    stat = install_fake_module(svc)
    svc._wx = object()
    svc._listening = False
    _fail(svc)
    assert stat["created"] == 0
    assert svc._wx is not None


@pytest.mark.parametrize("behavior", ["raise", "false"])
def test_recover_failure_keeps_error(config, monkeypatch, behavior):
    """重建失败不崩：错误保留，随后一次成功即清空错误并继续轮询。"""
    monkeypatch.setattr(wechat_module, "_RECOVER_INTERVAL", 0.0)
    svc = WeChatService(config)
    stat = install_fake_module(svc)
    svc._wx = object()
    svc._listening = True

    def broken_start():
        if behavior == "raise":
            raise RuntimeError("微信未登录")
        return False

    monkeypatch.setattr(svc, "start", broken_start)
    _fail(svc)
    assert stat["created"] == 0
    assert svc._last_error, "重建失败后错误信息应保留"
    assert svc._failures >= wechat_module._FAILURE_THRESHOLD
    # 轮询线程继续跑：下一次成功就恢复正常
    svc._note_success()
    assert svc._last_error == ""
    assert svc._failures == 0


def test_poll_thread_dispatches_after_rebuild(config, monkeypatch):
    """真实轮询线程：重建后继续分发新消息。"""
    monkeypatch.setattr(wechat_module, "_RECOVER_INTERVAL", 0.0)
    monkeypatch.setattr(wechat_module, "time", _FastTime())
    svc = WeChatService(config)
    received = []
    got = threading.Event()
    stat = {"created": 0}

    class RecoveredWx:
        def __init__(self, *args, **kwargs):
            stat["created"] += 1
            self.sent = False

        def GetNextNewMessage(self):
            if self.sent:
                return None
            self.sent = True
            return {"chat_name": "张三", "msg": [FakeMessage("重建后的消息")]}

    class BrokenWx:
        def GetNextNewMessage(self):
            raise RuntimeError("UIA 失效")

    svc._module = types.SimpleNamespace(WeChat=RecoveredWx)
    svc._module_checked = True
    svc._wx = BrokenWx()

    def on_message(msg):
        received.append(msg["content"])
        got.set()

    try:
        assert svc.start_listening(on_message) is True
        assert got.wait(5), "重建后应继续分发新消息"
    finally:
        svc.stop_listening()
    assert stat["created"] == 1
    assert received[0] == "重建后的消息"
