"""Telegram 接入：代理解析、凭据加密、状态机、消息转换（不联网）。"""
from __future__ import annotations

import asyncio
import time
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
    scheme, host, port, rdns, _user, _pw = parse_proxy(raw)
    assert (scheme, host, port) == expected
    assert rdns is True


def test_parse_proxy_with_auth():
    """Telethon 需要 6 元组：认证信息必须在 username/password 位上。"""
    scheme, host, port, rdns, user, password = parse_proxy(
        "socks5://bob:secret@127.0.0.1:7897")
    assert (scheme, host, port, rdns, user, password) == (
        "socks5", "127.0.0.1", 7897, True, "bob", "secret")


def test_parse_proxy_rejects_https():
    with pytest.raises(TelegramError):
        parse_proxy("https://127.0.0.1:8080")


def test_proxy_without_python_socks_is_reported(service, config, monkeypatch):
    """回归：缺 python-socks 时 Telethon 会静默忽略代理，必须提前报错。"""
    import yeccsh.services.telegram as telegram_module

    config.update_section("telegram", api_id="123", api_hash="abc",
                          phone="+8613", proxy="socks5://127.0.0.1:7897")
    monkeypatch.setattr(telegram_module, "_import_telethon",
                        lambda: (object, object(), Exception, object))
    monkeypatch.setattr(telegram_module, "_has_proxy_support", lambda: False)
    monkeypatch.setattr(service, "_load_session", lambda: "")

    with pytest.raises(TelegramError) as err:
        asyncio.run(service._ensure_client())
    assert "python-socks" in str(err.value)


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


class _HistoryMessage:
    def __init__(self, content, when):
        self.message = content
        self.date = when
        self.photo = None
        self.document = None
        self.voice = None
        self.out = False

    async def get_sender(self):
        return SimpleNamespace(first_name="张三", last_name="")


def test_message_to_record(service):
    message = _HistoryMessage("历史消息", datetime(2026, 10, 18, 12, 0,
                                                  tzinfo=timezone.utc))
    message.chat_id = -321
    record = asyncio.run(service._message_to_record(message, "客户群"))
    assert record["chat_id"] == "-321"
    assert record["sender"] == "张三"
    assert record["chat"] == "客户群"
    assert record["content"] == "历史消息"
    assert record["type"] == "text"
    assert record["direction"] == "in"
    assert record["ts"].startswith("2026-10-18")


def test_history_sync_uses_watermark(service, config):
    """历史补同步只补水位线之后的消息，避免每次启动重复入库。"""
    from types import SimpleNamespace as NS

    config.update_section("telegram", sync_history=True, history_limit=10,
                          last_sync_at="2026-10-18T00:00:00+00:00")
    old = _HistoryMessage("旧消息", datetime(2026, 10, 17, 12, 0,
                                            tzinfo=timezone.utc))
    new = _HistoryMessage("新消息", datetime(2026, 10, 18, 12, 0,
                                            tzinfo=timezone.utc))

    class FakeClient:
        async def iter_dialogs(self, limit):
            yield NS(name="客户群", entity=object(), id=-321)

        def iter_messages(self, entity, limit):
            async def gen():
                for message in (old, new):
                    yield message
            return gen()

    received: list[dict] = []
    service._on_message = received.append
    asyncio.run(service._sync_history_async(FakeClient()))

    assert [r["content"] for r in received] == ["新消息"]
    assert received[0]["chat_id"] == "-321"
    saved = config.section("telegram").get("last_sync_at")
    assert saved and saved.startswith("2026-10-18")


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
    assert record["chat_id"] == "2"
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


# ---------------- 监听协程（假 Telethon，不联网） ----------------
class _FakeListenClient:
    """假客户端：run_until_disconnected 里触发一条实时消息后返回。"""

    def __init__(self):
        self.handlers: list = []
        self.connected = False
        self.session = SimpleNamespace(save=lambda: "fake-session")

    def is_connected(self):
        return self.connected

    async def connect(self):
        self.connected = True

    async def is_user_authorized(self):
        return True

    async def get_me(self):
        return SimpleNamespace(first_name="测试", last_name="账号",
                               username="", id=1)

    def on(self, event):
        def decorator(func):
            self.handlers.append(func)
            return func
        return decorator

    def remove_event_handler(self, handler):
        if handler in self.handlers:
            self.handlers.remove(handler)

    async def run_until_disconnected(self):
        # 模拟连接建立后收到一条实时消息，然后连接结束
        await self.handlers[-1](_fake_event(
            text="实时消息", sender_name="张三", chat_name="项目群"))

    async def disconnect(self):
        self.connected = False


def test_listen_async_registers_handler_and_delivers_messages(service, config,
                                                              monkeypatch):
    """监听协程：注册 NewMessage handler、转换并回调实时消息、结束后复位状态。"""
    import yeccsh.services.telegram as telegram_module

    config.update_section("telegram", api_id="123", api_hash="abc",
                          phone="+8613", sync_history=False)
    client = _FakeListenClient()

    async def fake_ensure_client():
        return client

    monkeypatch.setattr(service, "_ensure_client", fake_ensure_client)
    monkeypatch.setattr(service, "_save_session", lambda value: None)
    monkeypatch.setattr(
        telegram_module, "_import_telethon",
        lambda: (object, SimpleNamespace(NewMessage=object()), Exception, object))

    received: list[dict] = []
    service._on_message = received.append
    service._listening = True

    asyncio.run(service._listen_async())

    assert len(client.handlers) == 1, "NewMessage handler 必须注册一次"
    assert [r["content"] for r in received] == ["实时消息"]
    assert received[0]["chat"] == "项目群"
    assert received[0]["direction"] == "in"
    assert service.listening() is False, "协程结束后应复位监听标志"
    assert service.authorized() is True
    assert service._me == "测试 账号"


# ---------------- 停止与退出登录（假客户端，不联网） ----------------
class _FakeClient:
    """假 Telethon 客户端：只记录 disconnect / log_out 调用。"""

    def __init__(self, *, supports_logout: bool = True, logout_error=None):
        self.disconnects = 0
        self.logouts = 0
        self._logout_error = logout_error
        if supports_logout:
            self.log_out = self._log_out    # 不支持的客户端压根没有这个属性

    def is_connected(self) -> bool:
        return True

    async def disconnect(self) -> None:
        self.disconnects += 1

    async def _log_out(self) -> None:
        self.logouts += 1
        if self._logout_error is not None:
            raise self._logout_error


def test_stop_shuts_down_loop_and_is_idempotent(service):
    client = _FakeClient()
    service._client = client
    service._handler = object()
    service._listening = True
    service._ensure_loop()
    thread = service._thread
    assert thread is not None and thread.is_alive()

    service.stop()

    assert client.disconnects == 1, "停止监听应先断开连接"
    assert thread.is_alive() is False, "tg-loop 线程必须退出，不能残留"
    assert service._thread is None
    assert service._loop is None
    assert service._client is None, "下次连接应重新建客户端"
    assert service._handler is None
    assert service.listening() is False

    started = time.monotonic()
    service.stop()          # 幂等：没有 client / loop 时立刻返回
    service.stop()
    assert time.monotonic() - started < 1.0, "重复 stop() 不该再等 15 秒"


def test_listen_after_stop_rebuilds_loop(service, config, monkeypatch):
    """stop() 之后必须还能重新启动（stop 不能把服务做成一次性的）。"""
    config.update_section("telegram", api_id="123", api_hash="abc", phone="+8613")
    monkeypatch.setattr(service, "installed", lambda: True)

    async def fake_listen():
        return None

    monkeypatch.setattr(service, "_listen_async", fake_listen)

    service._client = _FakeClient()
    service._ensure_loop()
    first = service._thread
    service.stop()
    assert first is not None and first.is_alive() is False
    assert service._thread is None

    service.start_listening(lambda msg: None)
    try:
        assert service._thread is not None and service._thread.is_alive()
        assert service._thread is not first, "应重新起一条事件循环线程"
        assert service._loop is not None
    finally:
        service.stop()


def test_forget_session_revokes_on_server_and_drops_client(service, data_home):
    service._save_session("session-value")
    fake = _FakeClient()
    service._client = fake
    service._authorized = True
    service._me = "张三"
    service._last_error = "旧错误"
    service._ensure_loop()

    service.forget_session()

    assert fake.logouts == 1, "退出登录要让服务端吊销授权，否则凭据会被重新写回"
    assert service._client is None
    assert service._thread is None
    assert service.has_session() is False
    assert service.authorized() is False
    assert service._me == ""
    assert service._last_error == ""


def test_forget_session_rebuilds_client_after_stop(service, config, data_home,
                                                   monkeypatch):
    """界面上的顺序是 stop() → forget_session()，吊销要在重建的连接上完成。"""
    config.update_section("telegram", api_id="123", api_hash="abc", phone="+8613")
    service._save_session("session-value")
    monkeypatch.setattr(service, "installed", lambda: True)
    fake = _FakeClient()

    async def fake_ensure_client():
        service._client = fake
        return fake

    monkeypatch.setattr(service, "_ensure_client", fake_ensure_client)
    service._client = None              # stop() 之后客户端已经被收走

    service.forget_session()

    assert fake.logouts == 1, "没有内存客户端时也要按本地凭据去吊销"
    assert fake.disconnects == 1, "吊销用的临时连接用完要断开"
    assert service._client is None
    assert service.has_session() is False


def test_forget_session_without_logout_support(service, data_home):
    service._save_session("session-value")
    fake = _FakeClient(supports_logout=False)
    service._client = fake
    service._ensure_loop()

    service.forget_session()        # 不支持 log_out 也不能抛异常

    assert service._client is None
    assert service.has_session() is False


def test_forget_session_survives_logout_failure(service, data_home):
    service._save_session("session-value")
    fake = _FakeClient(logout_error=RuntimeError("网络断了"))
    service._client = fake
    service._ensure_loop()

    service.forget_session()        # 吊销失败只记日志

    assert fake.logouts == 1
    assert service._client is None
    assert service.has_session() is False, "吊销失败也要删掉本地凭据"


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
