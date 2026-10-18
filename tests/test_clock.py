"""时间校准：时间基准、偏差计算、校准失败降级、系统时钟校正。"""
from __future__ import annotations

import http.server
import threading
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import pytest

import yeccsh.services.clock as clock_module
from yeccsh.services.clock import (
    NOTICE_THRESHOLD_SECONDS,
    SOURCE_NETWORK,
    SOURCE_SYSTEM,
    Clock,
    describe_offset,
    resync_system_time,
)


class FakeTimeServer(http.server.BaseHTTPRequestHandler):
    """只回一个 Date 头（可选带指定偏差）。"""

    skew_seconds = 0.0

    def do_HEAD(self):
        # 注意用 send_response_only：send_response 会自动补一个真实时间的 Date 头，
        # 那样就测不出偏移了
        self.send_response_only(200)
        self.send_header("Date", format_datetime(
            datetime.now(timezone.utc) + timedelta(seconds=self.skew_seconds)))
        self.end_headers()

    do_GET = do_HEAD

    def log_message(self, *args):
        pass


@pytest.fixture
def time_server():
    FakeTimeServer.skew_seconds = 0.0
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeTimeServer)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(autouse=True)
def _reset_global_clock():
    """全局 clock 是单例，测试之间必须复位。"""
    clock_module.clock.reset()
    clock_module.clock.set_mode(SOURCE_SYSTEM)
    yield
    clock_module.clock.reset()
    clock_module.clock.set_mode(SOURCE_SYSTEM)


# ---------------- 时间基准 ----------------
def test_default_mode_follows_system_time():
    c = Clock()
    assert c.mode() == SOURCE_SYSTEM
    assert c.status()["mode_text"] == "跟随系统时间"
    # 跟随系统时，即使有偏差也直接用系统时间
    c.set_offset(3600)
    assert abs((c.now() - datetime.now()).total_seconds()) < 1


def test_network_mode_applies_offset():
    c = Clock()
    c.set_mode(SOURCE_NETWORK)
    c.set_offset(120)
    assert c.mode() == SOURCE_NETWORK
    assert abs((c.now() - (datetime.now() + timedelta(seconds=120))).total_seconds()) < 1
    assert c.status()["mode_text"] == "使用网络时间偏移"


def test_network_mode_negative_offset():
    c = Clock()
    c.set_mode(SOURCE_NETWORK)
    c.set_offset(-3600)
    assert c.status()["offset_text"].startswith("网络时间比本机时间慢")


def test_mode_switching_is_immediate():
    c = Clock()
    c.set_offset(600)
    assert abs((c.now() - datetime.now()).total_seconds()) < 1  # 跟随系统
    c.set_mode(SOURCE_NETWORK)
    assert (c.now() - datetime.now()).total_seconds() > 590      # 切到网络偏移
    c.set_mode(SOURCE_SYSTEM)
    assert abs((c.now() - datetime.now()).total_seconds()) < 1   # 切回来


def test_set_mode_normalizes_unknown_values():
    c = Clock()
    c.set_mode("乱七八糟")
    assert c.mode() == SOURCE_SYSTEM
    c.set_mode(SOURCE_NETWORK)
    assert c.mode() == SOURCE_NETWORK


def test_today_uses_offset_only_in_network_mode():
    c = Clock()
    # 固定「现在」为中午：否则 23:00 之后跑 +25 小时会跨过两个午夜，断言必然失败
    base = datetime(2026, 1, 1, 12, 0, 0)
    c._now = lambda: base
    today = base.date()
    c.set_offset(25 * 3600)
    assert c.today() == today, "跟随系统时间时「今天」就是系统的今天"
    c.set_mode(SOURCE_NETWORK)
    assert c.today() == today + timedelta(days=1)


def test_reset_clears_state():
    c = Clock()
    c.set_mode(SOURCE_NETWORK)
    c.set_offset(300)
    c.reset()
    assert c.offset_seconds() == 0 and c.synced() is False
    assert c.mode() == SOURCE_NETWORK, "reset 只清偏差，不该改基准"


# ---------------- 校准 ----------------
def test_sync_reads_http_date(time_server):
    c = Clock()
    assert c.sync(sources=[time_server], timeout=3) is True
    assert abs(c.offset_seconds()) < 5, "本机与假服务器时间应几乎一致"
    assert c.status()["source"] == time_server
    assert c.last_error() == ""


def test_sync_detects_skew(time_server):
    FakeTimeServer.skew_seconds = 300.0
    c = Clock()
    assert c.sync(sources=[time_server], timeout=3) is True
    assert 290 < c.offset_seconds() < 310
    assert "快" in c.status()["offset_text"]


def test_sync_negative_skew(time_server):
    FakeTimeServer.skew_seconds = -600.0
    c = Clock()
    assert c.sync(sources=[time_server], timeout=3) is True
    assert -610 < c.offset_seconds() < -590
    assert c.status()["needs_attention"] is True


def test_sync_failure_keeps_previous_state():
    c = Clock()
    c.set_offset(42)
    ok = c.sync(sources=["http://127.0.0.1:1"], timeout=1)
    assert ok is False
    assert c.offset_seconds() == 42, "校准失败不应清掉已有偏差"
    assert c.last_error(), "应记录失败原因"


def test_sync_rejects_absurd_skew(time_server):
    """偏差大到不可信（响应头被垃圾网关改过）时应拒绝采纳。"""
    FakeTimeServer.skew_seconds = 200 * 24 * 3600.0
    c = Clock()
    assert c.sync(sources=[time_server], timeout=3) is False
    assert c.offset_seconds() == 0


def test_sync_async_does_not_block(time_server):
    c = Clock()
    thread = c.sync_async(sources=[time_server])
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert c.status()["synced"] is True


# ---------------- 文案与系统时钟校正 ----------------
def test_describe_offset_texts():
    assert "一致" in describe_offset(0)
    assert "不到 1 秒" in describe_offset(0.4)
    assert "30 秒" in describe_offset(30)
    assert "5.0 分钟" in describe_offset(300)
    assert "2.0 小时" in describe_offset(7200)
    assert "1.0 天" in describe_offset(86400)


def test_notice_threshold_is_sane():
    assert 5 <= NOTICE_THRESHOLD_SECONDS <= 600


def test_resync_system_time_handles_missing_command(monkeypatch):
    def boom(*args, **kwargs):
        raise FileNotFoundError("没有 w32tm")

    monkeypatch.setattr(clock_module.subprocess, "run", boom)
    monkeypatch.setattr(clock_module.os, "name", "nt")
    ok, message = resync_system_time(timeout=1)
    assert ok is False
    assert "w32tm" in message


def test_resync_system_time_reports_success(monkeypatch):
    class Completed:
        returncode = 0
        stdout = "正在发送时间同步命令…\n命令成功完成。".encode("gbk")
        stderr = b""

    monkeypatch.setattr(clock_module.subprocess, "run", lambda *a, **k: Completed())
    monkeypatch.setattr(clock_module.os, "name", "nt")
    ok, message = resync_system_time(timeout=1)
    assert ok is True
    assert "成功" in message


def test_resync_system_time_hints_on_permission_error(monkeypatch):
    class Completed:
        returncode = 5
        stdout = b""
        stderr = "拒绝访问。(0x80070005)".encode("gbk")

    monkeypatch.setattr(clock_module.subprocess, "run", lambda *a, **k: Completed())
    monkeypatch.setattr(clock_module.os, "name", "nt")
    ok, message = resync_system_time(timeout=1)
    assert ok is False
    assert "管理员" in message


def test_resync_system_time_on_other_platform(monkeypatch):
    monkeypatch.setattr(clock_module.os, "name", "posix")
    ok, message = resync_system_time(timeout=1)
    assert ok is False and "Windows" in message


# ---------------- 校准结果真的被各处用上（网络基准下） ----------------
def _network_clock(offset: float) -> Clock:
    c = Clock()
    c.set_mode(SOURCE_NETWORK)
    c.set_offset(offset)
    return c


def test_activity_log_uses_calibrated_clock(data_home, monkeypatch):
    """网络基准下，活动日志的时间戳必须来自校准后的时钟。"""
    import yeccsh.services.activity as activity_module

    fake = _network_clock(3600)  # 本机比网络慢 1 小时
    monkeypatch.setattr(activity_module, "clock", fake)

    entry = activity_module.log_activity("p1", "wechat", "校准后的记录")
    logged = datetime.fromisoformat(entry["ts"])
    delta = (logged - datetime.now()).total_seconds()
    assert 3500 < delta < 3700, f"时间戳应为校准后的时间，实际偏差 {delta:.0f} 秒"


def test_activity_log_follows_system_in_default_mode(data_home, monkeypatch):
    """默认（跟随系统）模式下，时间戳就是系统时间。"""
    import yeccsh.services.activity as activity_module

    fake = Clock()
    fake.set_offset(3600)  # 即便有偏差，跟随系统时不生效
    monkeypatch.setattr(activity_module, "clock", fake)

    entry = activity_module.log_activity("p1", "wechat", "跟随系统")
    delta = (datetime.fromisoformat(entry["ts"]) - datetime.now()).total_seconds()
    assert abs(delta) < 2


def test_message_timestamp_uses_calibrated_clock(monkeypatch, tmp_path):
    import yeccsh.services.messages as messages_module

    fake = _network_clock(-7200)
    monkeypatch.setattr(messages_module, "clock", fake)

    store = messages_module.MessageStore(tmp_path / "m.jsonl")
    record = store.append("s1", {"direction": "me", "content": "x"})
    logged = datetime.fromisoformat(record["ts"])
    delta = (logged - datetime.now()).total_seconds()
    assert -7300 < delta < -7100


def test_summarize_output_path_uses_calibrated_clock(monkeypatch):
    import yeccsh.services.summarize as summarize_module

    fake = _network_clock(26 * 3600)  # 网络时间比本机快一天多：日报日期应跟着变
    monkeypatch.setattr(summarize_module, "clock", fake)

    expected = (datetime.now() + timedelta(hours=26)).date()
    assert summarize_module.output_path("daily").name == f"{expected:%Y-%m-%d}.md"
