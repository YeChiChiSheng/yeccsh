"""Telegram 接入：代理解析、凭据加密、状态机、消息转换（不联网）。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from yeccsh.services.clock import clock
from yeccsh.services.telegram import (
    PromptRequest,
    TelegramError,
    TelegramService,
    decrypt_secret,
    encrypt_secret,
    get_service,
    parse_proxy,
)


@pytest.fixture
def service(config) -> TelegramService:
    return TelegramService(config)


# ---------------- 代理解析 ----------------
@pytest.mark.parametrize("raw,expected", [
    ("socks5://127.0.0.1:7897", ("socks5", "127.0.0.1", 7897)),
    ("127.0.0.1:7897", ("socks5", "127.0.0.1", 7897)),          # 只写地址默认按 socks5
    ("http://127.0.0.1:8080", ("http", "127.0.0.1", 8080)),
    ("socks4://127.0.0.1:1080", ("socks4", "127.0.0.1", 1080)),
])
def test_parse_proxy_accepts_common_forms(raw, expected):
    scheme, host, port, _user, _pw = parse_proxy(raw)
    assert (scheme, host, port) == expected


def test_parse_proxy_with_auth():
    scheme, host, port, user, password = parse_proxy("socks5://bob:secret@127.0.0.1:7897")
    assert (scheme, host, port, user, password) == ("socks5", "127.0.0.1", 7897, "bob", "secret")


def test_parse_proxy_empty_means_direct():
    assert parse_proxy("") is None
    assert parse_proxy("   ") is None


@pytest.mark.parametrize("raw", ["ftp://127.0.0.1:21", "socks5://127.0.0.1", "socks5://:7897"])
def test_parse_proxy_rejects_bad_input(raw):
    with pytest.raises(TelegramError):
        parse_proxy(raw)


# ---------------- 凭据加密 ----------------
def test_secret_roundtrip():
    blob = encrypt_secret("session-string-abcdef")
    assert isinstance(blob, bytes)
    assert decrypt_secret(blob) == "session-string-abcdef"


def test_decrypt_rejects_garbage():
    with pytest.raises(TelegramError):
        decrypt_secret(b"\x00\x01\x02 not-a-valid-ciphertext")


def test_session_file_roundtrip(service, data_home):
    assert service.has_session() is False
    assert service._load_session() == ""

    service._save_session("my-session-value")
    assert service.has_session() is True
    assert service._load_session() == "my-session-value"
    # 文件名刻意不在 data/ 下，因此不会被备份打包
    assert "data" not in service.session_file().parts

    service.forget_session()
    assert service.has_session() is False


def test_session_file_is_not_plaintext_on_disk(service, data_home):
    service._save_session("secret-session-token")
    raw = service.session_file().read_bytes()
    if raw.startswith(b"PLAIN:"):
        pytest.skip("当前环境没有 DPAPI（非 Windows 或 pywin32 缺失）")
    assert b"secret-session-token" not in raw, "登录凭据不能明文落盘"


# ---------------- 状态机 ----------------
def test_status_when_not_configured(service):
    status = service.status()
    assert status["configured"] is False
    assert status["authorized"] is False
    assert status["listening"] is False
    assert "api_id" in status["note"]
    assert service.configured() is False
    assert service.enabled() is False


def test_configured_requires_all_three(config, service):
    config.update_section("telegram", api_id="123", api_hash="abc")
    assert service.configured() is False, "缺手机号还不算配置完成"
    config.update_section("telegram", phone="+8613800000000")
    assert service.configured() is True


def test_status_before_login(service, config):
    config.update_section("telegram", api_id="123", api_hash="abc", phone="+8613")
    status = service.status()
    assert status["configured"] is True
    assert "尚未登录" in status["note"]


def test_status_when_logged_in(service):
    service._authorized = True
    service._me = "张三"
    service._listening = True
    status = service.status()
    assert status["authorized"] is True
    assert "张三" in status["note"]
    assert "监听中" in status["note"]


def test_status_surfaces_error(service):
    service._authorized = True
    service._me = "张三"
    service._last_error = "无法连接 Telegram"
    assert "异常" in service.status()["note"]


# ---------------- 前置检查与交互桥 ----------------
def test_start_listening_requires_credentials(service):
    with pytest.raises(TelegramError) as err:
        service.start_listening(lambda msg: None)
    assert "api_id" in str(err.value) or "telethon" in str(err.value)


def test_send_message_validates_input(service):
    with pytest.raises(TelegramError):
        service.send_message("", "内容")
    with pytest.raises(TelegramError):
        service.send_message("某人", "")


def test_ask_without_prompt_handler(service):
    with pytest.raises(TelegramError) as err:
        service._ask("code", "验证码？")
    assert "输入通道" in str(err.value)


def test_ask_returns_answer(service):
    seen = {}

    def handler(request: PromptRequest) -> None:
        seen["kind"] = request.kind
        request.answer(" 12345 ")

    service.set_prompt_handler(handler)
    assert service._ask("code", "验证码？") == "12345"
    assert seen["kind"] == "code"


def test_ask_returns_none_when_cancelled(service):
    service.set_prompt_handler(lambda request: request.cancel())
    assert service._ask("code", "验证码？") is None


def test_prompt_request_decisions_are_final():
    request = PromptRequest("code", "验证码？", timeout=0.05)
    request.answer("123")
    request.cancel()          # 过期操作不应改变结果
    assert request.wait(0.5) is True
    assert request.value == "123"
    assert request.cancelled is False

    other = PromptRequest("code", "验证码？", timeout=0.05)
    assert other.wait() is False, "没人处理时应超时"
    assert other.cancelled is False


# ---------------- 消息转换 ----------------
def _fake_event(**kwargs):
    """构造一个形状类似 Telethon 事件的假对象。"""
    message = SimpleNamespace(
        message=kwargs.get("text", ""),
        date=kwargs.get("date"),
        photo=object() if kwargs.get("photo") else None,
        document=object() if kwargs.get("document") else None,
        voice=object() if kwargs.get("voice") else None,
    )

    async def get_sender():
        return SimpleNamespace(first_name=kwargs.get("sender_name", ""),
                               last_name="", username="", id=1)

    async def get_chat():
        return SimpleNamespace(first_name=kwargs.get("chat_name", ""),
                               last_name="", username="", id=2)

    return SimpleNamespace(message=message, out=kwargs.get("out", False),
                           sender_id=1, chat_id=2,
                           get_sender=get_sender, get_chat=get_chat)


def test_event_to_record_maps_text_message(service):
    event = _fake_event(text="合同发你了", out=False, sender_name="客户-张三",
                        chat_name="项目群", date=datetime(2026, 10, 17, 9, 30,
                                                          tzinfo=timezone.utc))
    record = asyncio.run(service._event_to_record(event))
    assert record["sender"] == "客户-张三"
    assert record["chat"] == "项目群"
    assert record["content"] == "合同发你了"
    assert record["direction"] == "in"
    assert record["type"] == "text"
    assert record["ts"].startswith("2026-10-17")


def test_event_to_record_marks_outgoing(service):
    event = _fake_event(text="收到", out=True, sender_name="我", chat_name="项目群")
    record = asyncio.run(service._event_to_record(event))
    assert record["direction"] == "out"


def test_event_to_record_detects_file(service):
    event = _fake_event(text="", document=True, sender_name="客户", chat_name="项目群")
    record = asyncio.run(service._event_to_record(event))
    assert record["type"] == "file"


def test_event_to_record_without_message(service):
    assert asyncio.run(service._event_to_record(SimpleNamespace(message=None))) is None


def test_event_to_record_falls_back_to_chat_name(service):
    """拿不到发送者姓名时用会话名兜底，而不是留下空字段。"""
    event = _fake_event(text="在吗", sender_name="", chat_name="项目群")

    async def broken_get_sender():
        raise RuntimeError("sender 不可用")

    event.get_sender = broken_get_sender
    record = asyncio.run(service._event_to_record(event))
    assert record["sender"] == "1"      # 退化为 sender_id
    assert record["chat"] == "项目群"


def test_display_name_prefers_full_name():
    entity = SimpleNamespace(first_name="张", last_name="三", username="zhangsan", id=1)
    assert TelegramService._display_name(entity) == "张 三"
    entity2 = SimpleNamespace(first_name="", last_name="", username="zhangsan", id=1)
    assert TelegramService._display_name(entity2) == "zhangsan"
    assert TelegramService._display_name(None) == ""


def test_iso_handles_datetime_and_missing():
    moment = datetime(2026, 10, 17, 9, 30, tzinfo=timezone.utc)
    assert TelegramService._iso(moment).startswith("2026-10-17")
    assert TelegramService._iso(None).startswith(clock.now().strftime("%Y-%m-%d"))
    assert TelegramService._iso("乱七八糟").startswith(clock.now().strftime("%Y-%m-%d"))


def test_friendly_messages():
    from yeccsh.services.telegram import _friendly

    assert "代理" in _friendly(TimeoutError("timed out"))
    assert "稍后再试" in _friendly(Exception("FLOOD_WAIT_30"))
    assert "api_id" in _friendly(Exception("The api_id/api_hash combination is invalid"))


# ---------------- 单例 ----------------
def test_get_service_returns_singleton(config):
    import yeccsh.services.telegram as module

    module._service = None
    try:
        first = get_service(config)
        second = get_service(config)
        assert first is second
    finally:
        module._service = None
