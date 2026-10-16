"""端到端：接入本地模型（Ollama 协议）并用它对消息做分析。

用一个按 Ollama 协议响应的真实 HTTP 服务来验证整条链路：
列模型 → 构造 provider → 分析消息 → 落盘，并确认消息只发给了本地服务。
"""
from __future__ import annotations

import http.server
import json
import threading

import pytest

import yeccsh.paths as paths
from yeccsh.services import activity
from yeccsh.services.analyzer import LocalModelError, MessageAnalyzer
from yeccsh.services.messages import MessageStore
from yeccsh.services.models import build_provider

REPLY = ("摘要：客户确认了合同，需要明天回复报价。\n"
         "要点：\n- 合同已收到\n- 价格还没定\n"
         "待办：\n- 明天回复报价")

DEEPSEEK = {"id": "cloud", "name": "DeepSeek（测试用）", "type": "openai",
            "base_url": "https://api.deepseek.com", "model": "deepseek-chat",
            "api_key": "sk-test"}


class FakeOllama(http.server.BaseHTTPRequestHandler):
    """按 Ollama 协议应答的最小服务。"""

    requests: list[dict] = []
    reply_text = REPLY

    def _send(self, payload: dict, code: int = 200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/api/tags"):
            self._send({"models": [{"name": "qwen2.5:7b"}, {"name": "llama3.1:8b"}]})
        else:
            self._send({"error": "not found"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw)
        except (ValueError, TypeError):
            payload = {"_raw": raw.decode("utf-8", "ignore")}
        FakeOllama.requests.append(payload)
        if self.path.startswith("/api/chat"):
            self._send({
                "model": "qwen2.5:7b",
                "message": {"role": "assistant", "content": FakeOllama.reply_text},
                "done": True,
            })
        else:
            self._send({"error": "not found"}, 404)

    def log_message(self, *args):
        pass


@pytest.fixture
def ollama_server():
    FakeOllama.requests = []
    FakeOllama.reply_text = REPLY
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeOllama)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def local_cfg(ollama_server):
    return {"id": "local", "name": "本机 Ollama", "type": "ollama",
            "base_url": ollama_server, "model": "qwen2.5:7b"}


@pytest.fixture
def store(tmp_path):
    s = MessageStore(tmp_path / "messages.jsonl")
    s.append("s1", {"direction": "in", "sender": "客户-张三", "content": "合同发你了，价格明天定"})
    s.append("s1", {"direction": "me", "content": "收到，我看看"})
    s.append("s2", {"direction": "out", "sender": "客户-张三", "content": "明天回复你报价"})
    return s


# ---------------- 接入本地模型 ----------------
def test_ollama_provider_lists_models(local_cfg):
    """项目内置的 Ollama provider 能直接连上本地服务并列出模型。"""
    provider = build_provider(local_cfg)
    assert provider.list_models() == ["qwen2.5:7b", "llama3.1:8b"]


def test_ollama_provider_chat(local_cfg):
    provider = build_provider(local_cfg)
    reply = provider.chat([{"role": "user", "content": "你好"}])
    assert "客户确认了合同" in reply
    assert FakeOllama.requests[-1]["model"] == "qwen2.5:7b"
    assert FakeOllama.requests[-1]["stream"] is False


# ---------------- 本地分析全链路 ----------------
def test_local_analysis_end_to_end(config, local_cfg, store):
    config.set("providers", [DEEPSEEK, local_cfg])
    analyzer = MessageAnalyzer(config, messages=store)

    ok, note = analyzer.available()
    assert ok is True
    assert "本机 Ollama" in note

    result = analyzer.analyze_today()
    assert result.summary == "客户确认了合同，需要明天回复报价。"
    assert result.bullets == ["合同已收到", "价格还没定"]
    assert result.todos == ["明天回复报价"]
    assert result.message_count == 3
    assert result.model == "本机 Ollama"

    path = analyzer.save(result, project_id="default")
    text = path.read_text(encoding="utf-8")
    assert "客户确认了合同" in text
    assert "明天回复报价" in text
    assert "没有发送到云端" in text
    assert path.parent == paths.analysis_dir()
    assert any("本地模型分析" in (e.get("content") or "")
               for e in activity.read_activities())


def test_messages_are_sent_to_local_service_only(config, local_cfg, store):
    """消息内容确实送到了本地服务，而不是云端。"""
    config.set("providers", [DEEPSEEK, local_cfg])
    MessageAnalyzer(config, messages=store).analyze_today()

    assert len(FakeOllama.requests) == 1, "只应有一次推理请求"
    sent = json.dumps(FakeOllama.requests[0], ensure_ascii=False)
    assert "合同发你了" in sent, "消息正文应送到本地服务"
    assert "明天回复你报价" in sent


def test_analysis_refused_when_only_cloud_configured(config, store, ollama_server):
    """只剩云端模型时必须拒绝，而不是偷偷把消息发出去。"""
    config.set("providers", [DEEPSEEK])
    analyzer = MessageAnalyzer(config, messages=store)
    ok, note = analyzer.available()
    assert ok is False
    assert "本地模型" in note
    with pytest.raises(LocalModelError):
        analyzer.analyze_today()
    assert FakeOllama.requests == [], "云端配置下不该有任何本地推理请求"


def test_analysis_prefers_local_over_cloud(config, local_cfg, store):
    """同时配了云端和本地时，自动挑本地那个。"""
    config.set("providers", [DEEPSEEK, local_cfg])
    result = MessageAnalyzer(config, messages=store).analyze_today()
    assert result.model == "本机 Ollama"


def test_analysis_respects_pinned_local_provider(config, local_cfg, store):
    config.set("providers", [DEEPSEEK, local_cfg])
    config.update_section("analysis", provider_id="local")
    result = MessageAnalyzer(config, messages=store).analyze_today()
    assert result.model == "本机 Ollama"


def test_analysis_handles_model_failure_gracefully(config, local_cfg, store):
    """模型返回垃圾/空内容时给出明确错误，不写坏文件。"""
    FakeOllama.reply_text = ""
    config.set("providers", [local_cfg])
    analyzer = MessageAnalyzer(config, messages=store)
    with pytest.raises(LocalModelError):
        analyzer.analyze_today()
    assert list(paths.analysis_dir().glob("*")) == []
