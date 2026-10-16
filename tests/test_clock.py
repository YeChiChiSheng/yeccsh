"""时间校准：偏差计算、校准失败降级、系统时间同步。"""
from __future__ import annotations

import http.server
import threading
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import pytest

from yeccsh.services.clock import (
    NOTICE_THRESHOLD_SECONDS,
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


# ---------------- 基本行为 ----------------
def test_clock_starts_uncalibrated():
    c = Clock()
    assert c.offset_seconds() == 0
    assert c.synced() is False
    assert c.status()["needs_attention"] is False
    # 未校准时就是本机时间
    assert abs((c.now() - datetime.now()).total_seconds()) < 1


def test_clock_applies_offset():
    c = Clock()
    c.set_offset(120)
    assert c.offset_seconds() == 120
    assert abs((c.now() - (datetime.now() + timedelta(seconds=120))).total_seconds()) < 1
    assert c.synced() is True
    assert c.status()["needs_attention"] is True


def test_clock_negative_offset():
    c = Clock()
    c.set_offset(-3600)
    assert c.status()["offset_text"].startswith("网络时间比本机时间慢")


def test_today_uses_offset():
    c = Clock()
    c.set_offset(0)
    today = c.today()
    assert today == datetime.now().date()
    # 偏移一天后「今天」应该跟着变
    c.set_offset(25 * 3600)
    assert c.today() == today + timedelta(days=1)


def test_reset_clears_state():
    c = Clock()
    c.set_offset(300)
    c.reset()
    assert c.offset_seconds() == 0 and c.synced() is False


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


def test_sync_rejects_absurd_skew(time_server, monkeypatch):
    """偏差大到不可信（服务器时间戳被垃圾网关改过）时应拒绝采纳。"""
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


# ---------------- 文案与系统同步 ----------------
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
    import yeccsh.services.clock as clock_module

    def boom(*args, **kwargs):
        raise FileNotFoundError("没有 w32tm")

    monkeypatch.setattr(clock_module.subprocess, "run", boom)
    ok, message = resync_system_time(timeout=1)
    assert ok is False
    assert "w32tm" in message


def test_resync_system_time_reports_success(monkeypatch):
    import yeccsh.services.clock as clock_module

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
    import yeccsh.services.clock as clock_module

    class Completed:
        returncode = 5
        stdout = "".encode("gbk")
        stderr = "拒绝访问。(0x80070005)".encode("gbk")

    monkeypatch.setattr(clock_module.subprocess, "run", lambda *a, **k: Completed())
    monkeypatch.setattr(clock_module.os, "name", "nt")
    ok, message = resync_system_time(timeout=1)
    assert ok is False
    assert "管理员" in message


def test_resync_system_time_on_other_platform(monkeypatch):
    import yeccsh.services.clock as clock_module

    monkeypatch.setattr(clock_module.os, "name", "posix")
    ok, message = resync_system_time(timeout=1)
    assert ok is False and "Windows" in message


# ---------------- 校准真的被各处用上 ----------------

def test_activity_log_uses_calibrated_clock(monkeypatch):
    """活动日志的时间戳必须来自校准后的时钟，否则日报/周报的日期会错。"""
    import yeccsh.services.activity as activity_module

    fake = Clock()
    fake.set_offset(3600)  # 校准结果：本机比网络慢 1 小时
    monkeypatch.setattr(activity_module, "clock", fake)

    entry = activity_module.log_activity("p1", "wechat", "校准后的记录")
    logged = datetime.fromisoformat(entry["ts"])
    delta = (logged - datetime.now()).total_seconds()
    assert 3500 < delta < 3700, f"时间戳应为校准后的时间，实际偏差 {delta:.0f} 秒"


def test_message_timestamp_uses_calibrated_clock(monkeypatch, tmp_path):
    import yeccsh.services.messages as messages_module

    fake = Clock()
    fake.set_offset(-7200)
    monkeypatch.setattr(messages_module, "clock", fake)

    store = messages_module.MessageStore(tmp_path / "m.jsonl")
    record = store.append("s1", {"direction": "me", "content": "x"})
    logged = datetime.fromisoformat(record["ts"])
    delta = (logged - datetime.now()).total_seconds()
    assert -7300 < delta < -7100


def test_summarize_output_path_uses_calibrated_clock(monkeypatch):
    import yeccsh.services.summarize as summarize_module

    fake = Clock()
    fake.set_offset(26 * 3600)  # 网络时间比本机快一天多：日报日期应跟着变
    monkeypatch.setattr(summarize_module, "clock", fake)

    expected = (datetime.now() + timedelta(hours=26)).date()
    assert summarize_module.output_path("daily").name == f"{expected:%Y-%m-%d}.md"
