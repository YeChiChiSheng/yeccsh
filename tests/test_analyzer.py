"""本地消息分析：隐私边界（绝不发给云端）、提示词构建、输出解析、落盘。"""
from __future__ import annotations

import pytest

import yeccsh.paths as paths
from yeccsh.services import activity
from yeccsh.services.analyzer import (
    LocalModelError,
    MessageAnalyzer,
    build_prompt,
    is_local_address,
    parse_reply,
    pick_local_provider,
)
from yeccsh.services.messages import MessageStore

CLOUD = {"id": "cloud", "name": "DeepSeek", "type": "openai",
         "base_url": "https://api.deepseek.com", "model": "deepseek-chat", "api_key": "sk-x"}
OLLAMA = {"id": "local", "name": "本地 Ollama", "type": "ollama",
          "base_url": "http://127.0.0.1:11434", "model": "qwen2.5:7b"}
LAN = {"id": "lan", "name": "家里服务器", "type": "openai",
       "base_url": "http://192.168.1.20:8000/v1", "model": "qwen2.5"}


# ---------------- 隐私边界 ----------------
@pytest.mark.parametrize("url", [
    "http://127.0.0.1:11434",
    "http://localhost:1234/v1",
    "http://0.0.0.0:8000",
    "http://[::1]:11434",
    "http://10.0.0.5:8000/v1",
    "http://192.168.1.20:8000/v1",
    "http://172.16.5.5:1234",
    "http://172.31.255.1:1234",
    "http://169.254.10.10:8000",
    "http://[fd00::1]:8000",            # IPv6 ULA 属于局域网
    "http://[fe80::1]:8000",            # IPv6 链路本地
])
def test_local_addresses_are_accepted(url):
    assert is_local_address(url) is True


@pytest.mark.parametrize("url", [
    "https://api.deepseek.com",
    "https://api.openai.com/v1",
    "http://8.8.8.8:8000",
    "http://172.32.1.1:1234",     # 172.32 已经不属于私有网段
    "http://172.15.1.1:1234",
    "https://my-server.example.com",
    "",
    None,
])
def test_remote_addresses_are_rejected(url):
    assert is_local_address(url) is False


@pytest.mark.parametrize("url", [
    "http://10.evil.com/v1",          # 前缀像内网，实际是公网域名
    "http://192.168.evil.com",
    "http://172.16.attacker.net/v1",
    "http://10.0.0.1.evil.com",
    "http://169.254.evil.com",
    "http://127.0.0.1.evil.com",
    "http://localhost.evil.com",
    "http://[::1].evil.com",
])
def test_hostname_prefix_cannot_fake_local(url):
    """回归：内网网段前缀的公网域名不能被当成本地地址（不做 DNS 解析）。"""
    assert is_local_address(url) is False


@pytest.mark.parametrize("url", [
    "http://172.16.5.5:1234",           # 真局域网仍然放行
    "http://192.168.31.10:8000/v1",
    "http://169.254.10.10:8000",
    "http://[::ffff:127.0.0.1]:8000",   # IPv4-mapped IPv6 按内嵌 IPv4 判断
    "http://[::ffff:192.168.1.20]:8000",
])
def test_lan_and_mapped_addresses_still_accepted(url):
    assert is_local_address(url) is True


@pytest.mark.parametrize("url", [
    "http://[2002:7f00:1::1]:8000",                 # 6to4：is_private 为真，但能出公网
    "http://[2001:0:4136:e378:8000:63bf:3fff:fdd2]:8000",  # Teredo
    "http://[64:ff9b::7f00:1]:8000",                # NAT64
    "http://[100::1]:8000",                         # discard-only
])
def test_special_ipv6_addresses_are_not_local(url):
    """回归：6to4/Teredo/NAT64 不能因为 is_private 为真就被当成本地。"""
    assert is_local_address(url) is False


def test_pick_prefers_configured_local(config):
    config.set("providers", [CLOUD, OLLAMA])
    assert pick_local_provider(config)["id"] == "local"


def test_pick_returns_none_without_local(config):
    config.set("providers", [CLOUD])
    assert pick_local_provider(config) is None


def test_pick_accepts_lan_server(config):
    config.set("providers", [CLOUD, LAN])
    assert pick_local_provider(config)["id"] == "lan"


def test_pick_refuses_when_configured_provider_is_cloud(config):
    """最关键的隐私护栏：设置里指到云端也必须拒绝，而不是照做。"""
    config.set("providers", [CLOUD, OLLAMA])
    config.update_section("analysis", provider_id="cloud")
    with pytest.raises(LocalModelError) as err:
        pick_local_provider(config)
    assert "不是本地地址" in str(err.value)


def test_pick_reports_missing_configured_provider(config):
    config.set("providers", [OLLAMA])
    config.update_section("analysis", provider_id="没这个id")
    with pytest.raises(LocalModelError):
        pick_local_provider(config)


# ---------------- 可用性说明 ----------------
def test_available_explains_when_no_local_model(config):
    analyzer = MessageAnalyzer(config)
    config.set("providers", [CLOUD])
    ok, note = analyzer.available()
    assert ok is False
    assert "本地模型" in note


def test_available_when_local_present(config):
    config.set("providers", [CLOUD, OLLAMA])
    analyzer = MessageAnalyzer(config)
    ok, note = analyzer.available()
    assert ok is True
    assert "本地 Ollama" in note


def test_available_when_disabled(config):
    config.set("providers", [OLLAMA])
    config.update_section("analysis", enabled=False)
    analyzer = MessageAnalyzer(config)
    ok, note = analyzer.available()
    assert ok is False and "关闭" in note


# ---------------- 提示词构建 ----------------
def test_build_prompt_marks_speakers():
    records = [
        {"ts": "2026-10-17T09:00:00", "direction": "in", "sender": "客户-张三",
         "content": "合同发你了"},
        {"ts": "2026-10-17T09:01:00", "direction": "me", "content": "收到"},
        {"ts": "2026-10-17T09:02:00", "direction": "out", "sender": "客户-张三",
         "content": "明天回复"},
    ]
    prompt = build_prompt(records)
    assert "客户-张三: 合同发你了" in prompt
    assert "我: 收到" in prompt
    assert "我→客户-张三: 明天回复" in prompt
    assert prompt.index("合同发你了") < prompt.index("明天回复"), "应按时间顺序"


def test_build_prompt_respects_char_limit():
    records = [{"ts": "2026-10-17T09:00:00", "direction": "in", "sender": "A",
                "content": "内容" * 100} for _ in range(50)]
    prompt = build_prompt(records, max_chars=500)
    assert len(prompt) < 1200


def test_build_prompt_skips_empty_content():
    records = [{"ts": "2026-10-17T09:00:00", "direction": "in", "sender": "A", "content": ""},
               {"ts": "2026-10-17T09:00:01", "direction": "in", "sender": "A", "content": "有内容"}]
    assert build_prompt(records).strip().endswith("有内容")


# ---------------- 输出解析 ----------------
def test_parse_reply_standard_format():
    reply = ("摘要：客户确认了合同，需要明天回复价格。\n"
             "要点：\n- 合同已收到\n- 价格待定\n"
             "待办：\n- 明天回复报价\n- 把合同存进知识库")
    summary, bullets, todos = parse_reply(reply)
    assert "客户确认了合同" in summary
    assert bullets == ["合同已收到", "价格待定"]
    assert todos == ["明天回复报价", "把合同存进知识库"]


def test_parse_reply_filters_empty_todos():
    reply = "摘要：没什么事。\n要点：\n- 闲聊\n待办：\n- 无"
    summary, bullets, todos = parse_reply(reply)
    assert todos == []
    assert bullets == ["闲聊"]


def test_parse_reply_without_markers_keeps_content():
    """模型不按格式输出时也不能把内容丢掉。"""
    reply = "客户发了合同\n价格还没定\n明天要回复"
    summary, bullets, todos = parse_reply(reply)
    assert summary == "客户发了合同"
    assert "价格还没定" in bullets and "明天要回复" in bullets


def test_parse_reply_within_line_sections():
    reply = "摘要：一句话。要点：- 甲\n- 乙\n待办：- 丙"
    summary, bullets, todos = parse_reply(reply)
    assert "一句话" in summary
    assert "甲" in bullets
    assert todos == ["丙"]


def test_parse_reply_empty_input():
    assert parse_reply("") == ("", [], [])
    assert parse_reply(None) == ("", [], [])


# ---------------- 分析与落盘 ----------------
def _fake_provider_installed(monkeypatch, analyzer, reply):
    class FakeProvider:
        def __init__(self):
            self.seen_messages = None

        def chat(self, messages, on_delta=None, **kwargs):
            self.seen_messages = messages
            return reply

    provider = FakeProvider()
    monkeypatch.setattr(analyzer, "provider", lambda: (provider, OLLAMA))
    return provider


def test_analyze_records_uses_local_provider(config, monkeypatch):
    config.set("providers", [CLOUD, OLLAMA])
    analyzer = MessageAnalyzer(config)
    provider = _fake_provider_installed(
        monkeypatch, analyzer,
        "摘要：客户确认合同。\n要点：\n- 合同已收到\n待办：\n- 明天回复",
    )
    records = [{"ts": "2026-10-17T09:00:00", "direction": "in", "sender": "客户-张三",
                "content": "合同发你了"}]
    result = analyzer.analyze_records(records, "测试话题")

    assert result.summary == "客户确认合同。"
    assert result.bullets == ["合同已收到"]
    assert result.todos == ["明天回复"]
    assert result.message_count == 1
    assert result.model == "本地 Ollama"
    # 提示词里带着原始消息，且走的是本地 provider
    joined = " ".join(m["content"] for m in provider.seen_messages)
    assert "合同发你了" in joined


def test_analyze_records_rejects_cloud_only(config, monkeypatch):
    config.set("providers", [CLOUD])
    analyzer = MessageAnalyzer(config)
    with pytest.raises(LocalModelError):
        analyzer.analyze_records(
            [{"ts": "2026-10-17T09:00:00", "direction": "in", "content": "机密内容"}],
            "话题",
        )


def test_analyze_records_empty_input(config, monkeypatch):
    config.set("providers", [OLLAMA])
    analyzer = MessageAnalyzer(config)
    with pytest.raises(LocalModelError):
        analyzer.analyze_records([], "话题")
    with pytest.raises(LocalModelError):
        analyzer.analyze_records([{"direction": "in", "content": "   "}], "话题")


def test_analyze_records_rejects_empty_model_reply(config, monkeypatch):
    config.set("providers", [OLLAMA])
    analyzer = MessageAnalyzer(config)
    _fake_provider_installed(monkeypatch, analyzer, "   ")
    with pytest.raises(LocalModelError):
        analyzer.analyze_records([{"ts": "2026-10-17T09:00:00", "direction": "in",
                                   "content": "内容"}], "话题")


def test_analyze_records_limits_message_count(config, monkeypatch):
    config.set("providers", [OLLAMA])
    config.update_section("analysis", max_messages=5)  # 低于下限
    analyzer = MessageAnalyzer(config)
    assert analyzer.max_messages() == 10, "过小的配置值应被夹到合理下限"

    config.update_section("analysis", max_messages=12)
    provider = _fake_provider_installed(monkeypatch, analyzer, "摘要：略")
    records = [{"ts": f"2026-10-17T09:{i:02d}:00", "direction": "in", "sender": "A",
                "content": f"第{i}条"} for i in range(20)]
    result = analyzer.analyze_records(records, "话题")
    assert result.message_count == 12, "应按上限截取"
    assert "第19条" in provider.seen_messages[1]["content"], "应保留最新的"


def test_analyze_session_reads_store(config, monkeypatch, tmp_path):
    config.set("providers", [OLLAMA])
    store = MessageStore(tmp_path / "m.jsonl")
    store.append("s1", {"direction": "in", "sender": "客户", "content": "合同发你了"})
    analyzer = MessageAnalyzer(config, messages=store)
    _fake_provider_installed(monkeypatch, analyzer, "摘要：收到了合同。\n要点：\n- 合同")
    result = analyzer.analyze_session("s1", "客户话题")
    assert result.message_count == 1


def test_save_writes_file_and_activity(config, monkeypatch):
    config.set("providers", [OLLAMA])
    analyzer = MessageAnalyzer(config)
    _fake_provider_installed(monkeypatch, analyzer,
                             "摘要：一句话。\n要点：\n- 甲\n待办：\n- 乙")
    result = analyzer.analyze_records(
        [{"ts": "2026-10-17T09:00:00", "direction": "in", "sender": "A", "content": "内容"}],
        "今天的消息",
    )
    out = analyzer.save(result, project_id="work")
    assert out.exists()
    text = out.read_text(encoding="utf-8")
    assert "一句话。" in text and "甲" in text and "乙" in text
    assert "没有发送到云端" in text, "结果里应注明未上云"
    assert out.parent == paths.analysis_dir()
    assert any("本地模型分析" in (e.get("content") or "")
               for e in activity.read_activities())


def test_save_sanitizes_title(config, monkeypatch, tmp_path):
    config.set("providers", [OLLAMA])
    analyzer = MessageAnalyzer(config)
    _fake_provider_installed(monkeypatch, analyzer, "摘要：x")
    result = analyzer.analyze_records(
        [{"ts": "2026-10-17T09:00:00", "direction": "in", "sender": "A", "content": "内容"}],
        '非法/字符:测试*标题?',
    )
    out = analyzer.save(result)
    assert out.exists()
    assert not any(ch in out.name for ch in '\\/:*?"<>|')
