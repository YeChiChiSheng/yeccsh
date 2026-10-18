"""模型接入：流式解析、错误处理、provider 选择。"""
from __future__ import annotations

import http.server
import json
import threading

import pytest

from yeccsh.services.models import (
    OllamaProvider,
    OpenAICompatibleProvider,
    ProviderError,
    active_provider,
    build_provider,
)


class FakeAPI(http.server.BaseHTTPRequestHandler):
    responses: dict[str, tuple[bytes, str]] = {}
    statuses: dict[str, int] = {}
    locations: dict[str, str] = {}

    def _respond(self):
        body, ctype = self.responses.get(self.path, (b"{}", "application/json"))
        status = self.statuses.get(self.path, 200)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if self.path in self.locations:
            self.send_header("Location", self.locations[self.path])
        self.end_headers()
        self.wfile.write(body)

    do_GET = _respond
    do_POST = _respond

    def log_message(self, *args):  # 静音
        pass


@pytest.fixture
def fake_api():
    FakeAPI.responses = {}
    FakeAPI.statuses = {}
    FakeAPI.locations = {}
    # 用多线程服务器：单线程的 HTTPServer 在连续请求时会偶发连接被中止
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeAPI)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


def set_response(path: str, body: bytes | str, ctype="application/json"):
    if isinstance(body, str):
        body = body.encode("utf-8")
    FakeAPI.responses[path] = (body, ctype)


def test_openai_stream_collects_deltas(fake_api):
    set_response(
        "/chat/completions",
        'data: {"choices":[{"delta":{"content":"你"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"好"}}]}\n\n'
        'data: [DONE]\n\n',
        "text/event-stream",
    )
    provider = OpenAICompatibleProvider({"base_url": fake_api, "model": "m", "api_key": "k"})
    chunks: list[str] = []
    result = provider.chat([{"role": "user", "content": "hi"}], on_delta=chunks.append)
    assert result == "你好"
    assert chunks == ["你", "好"]


def test_openai_non_stream(fake_api):
    set_response("/chat/completions",
                 json.dumps({"choices": [{"message": {"content": "完整回答"}}]}))
    provider = OpenAICompatibleProvider({"base_url": fake_api, "model": "m"})
    assert provider.chat([{"role": "user", "content": "hi"}]) == "完整回答"


def test_stream_with_html_body_raises(fake_api):
    """回归：代理返回 HTML 错误页时不能静默返回空串。"""
    set_response("/chat/completions", "<html>502 Bad Gateway</html>", "text/html")
    provider = OpenAICompatibleProvider({"base_url": fake_api, "model": "m"})
    with pytest.raises(ProviderError) as err:
        provider.chat([{"role": "user", "content": "hi"}], on_delta=lambda c: None)
    assert "不是有效的流式数据" in str(err.value)


def test_local_stream_refuses_redirect(fake_api):
    """回归：本地模型地址不能跟随 30x，否则消息可能被带到云端。"""
    FakeAPI.statuses["/chat/completions"] = 302
    FakeAPI.locations["/chat/completions"] = "https://api.example.com/v1/chat/completions"
    provider = OpenAICompatibleProvider({"base_url": fake_api, "model": "m"})
    with pytest.raises(ProviderError) as err:
        provider.chat([{"role": "user", "content": "hi"}], on_delta=lambda c: None)
    assert "重定向" in str(err.value)


def test_stream_flag_with_full_json_completion(fake_api):
    """回归：网关忽略 stream:true、返回整份 JSON 时，不能显示「模型返回为空」。"""
    set_response("/chat/completions",
                 json.dumps({"choices": [{"message": {"content": "完整回答"}}]}))
    provider = OpenAICompatibleProvider({"base_url": fake_api, "model": "m"})
    chunks: list[str] = []
    result = provider.chat([{"role": "user", "content": "hi"}], on_delta=chunks.append)
    assert result == "完整回答"
    assert chunks == ["完整回答"]


def test_stream_with_empty_body_raises(fake_api):
    set_response("/chat/completions", "", "text/event-stream")
    provider = OpenAICompatibleProvider({"base_url": fake_api, "model": "m"})
    with pytest.raises(ProviderError):
        provider.chat([{"role": "user", "content": "hi"}], on_delta=lambda c: None)


def test_stream_error_payload_raises(fake_api):
    set_response("/chat/completions",
                 'data: {"error": {"message": "额度不足"}}\n\n', "text/event-stream")
    provider = OpenAICompatibleProvider({"base_url": fake_api, "model": "m"})
    with pytest.raises(ProviderError) as err:
        provider.chat([{"role": "user", "content": "hi"}], on_delta=lambda c: None)
    assert "额度不足" in str(err.value)


def test_non_stream_error_payload_raises(fake_api):
    set_response("/chat/completions", json.dumps({"error": {"message": "未授权"}}))
    provider = OpenAICompatibleProvider({"base_url": fake_api, "model": "m"})
    with pytest.raises(ProviderError) as err:
        provider.chat([{"role": "user", "content": "hi"}])
    assert "未授权" in str(err.value)


def test_non_json_body_raises(fake_api):
    set_response("/chat/completions", "<html>login</html>", "text/html")
    provider = OpenAICompatibleProvider({"base_url": fake_api, "model": "m"})
    with pytest.raises(ProviderError) as err:
        provider.chat([{"role": "user", "content": "hi"}])
    assert "不是合法 JSON" in str(err.value)


def test_list_models(fake_api):
    set_response("/models", json.dumps({"data": [{"id": "m1"}, {"id": "m2"}]}))
    provider = OpenAICompatibleProvider({"base_url": fake_api})
    assert provider.list_models() == ["m1", "m2"]


def test_list_models_error(fake_api):
    set_response("/models", json.dumps({"error": "密钥无效"}))
    provider = OpenAICompatibleProvider({"base_url": fake_api})
    with pytest.raises(ProviderError):
        provider.list_models()


def test_ollama_stream(fake_api):
    set_response("/api/chat",
                 '{"message":{"content":"哈"},"done":false}\n'
                 '{"message":{"content":"喽"},"done":true}\n',
                 "application/x-ndjson")
    provider = OllamaProvider({"base_url": fake_api, "model": "llama3"})
    chunks: list[str] = []
    assert provider.chat([{"role": "user", "content": "hi"}], on_delta=chunks.append) == "哈喽"
    assert chunks == ["哈", "喽"]


def test_ollama_non_stream_and_error(fake_api):
    set_response("/api/chat", json.dumps({"message": {"content": "本地回答"}}))
    provider = OllamaProvider({"base_url": fake_api, "model": "llama3"})
    assert provider.chat([]) == "本地回答"

    set_response("/api/chat", json.dumps({"error": "model not found"}))
    with pytest.raises(ProviderError):
        provider.chat([])


def test_connection_error_is_friendly():
    provider = OpenAICompatibleProvider({"base_url": "http://127.0.0.1:1", "model": "m"})
    with pytest.raises(ProviderError) as err:
        provider.chat([])
    text = str(err.value)
    assert "无法连接" in text or "timed out" in text.lower() or "拒绝" in text


def test_build_provider_types():
    assert isinstance(build_provider({"type": "ollama"}), OllamaProvider)
    assert isinstance(build_provider({"type": "openai"}), OpenAICompatibleProvider)
    assert isinstance(build_provider({}), OpenAICompatibleProvider)


def test_active_provider_prefers_marked(config):
    config.set("providers", [
        {"id": "a", "name": "第一个", "type": "openai", "model": "m1"},
        {"id": "b", "name": "第二个", "type": "openai", "model": "m2"},
    ])
    assert active_provider(config).cfg["name"] == "第一个"
    config.set("active_provider", "b")
    assert active_provider(config).cfg["name"] == "第二个"
    config.set("active_provider", "不存在")
    assert active_provider(config).cfg["name"] == "第一个"
    config.set("providers", [])
    assert active_provider(config) is None


def test_base_url_trailing_slash_stripped():
    provider = OpenAICompatibleProvider({"base_url": "https://api.deepseek.com/", "model": "m"})
    assert provider.base_url == "https://api.deepseek.com"
