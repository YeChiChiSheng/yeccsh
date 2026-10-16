"""大模型接入：本地 Ollama 与 OpenAI 兼容 API（含流式输出）。"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from typing import Any, Callable

log = logging.getLogger(__name__)

DeltaCallback = Callable[[str], None]


class ProviderError(Exception):
    """模型接入错误。"""


def _http_json(method: str, url: str, payload: dict | None = None,
               api_key: str | None = None, timeout: int = 15) -> Any:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "ignore")[:300]
        except Exception:
            pass
        raise ProviderError(f"HTTP {exc.code} {exc.reason} {body}") from exc
    except Exception as exc:
        raise ProviderError(_friendly_error(exc)) from exc


def _friendly_error(exc: Exception) -> str:
    msg = str(exc)
    if "timed out" in msg.lower() or "timeout" in msg.lower():
        return ("请求超时：模型响应过慢或网络不稳定。请稍后重试；"
                "若为本地模型（Ollama 等），请确认服务已启动。")
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", "")
        return f"无法连接：{reason or msg}。请检查 Base URL 与网络。"
    return msg


def _stream_lines(request: urllib.request.Request, on_delta: DeltaCallback | None,
                  extract: Callable[[dict], str], timeout: int = 300) -> str:
    """读取 SSE / NDJSON 流式响应，逐块回调并返回全文。"""
    chunks: list[str] = []
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            for raw_line in resp:
                line = raw_line.decode("utf-8", "ignore").strip()
                if not line:
                    continue
                if line.startswith("data:"):
                    line = line[5:].strip()
                if not line or line == "[DONE]":
                    if line == "[DONE]":
                        break
                    continue
                try:
                    data = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                chunk = extract(data)
                if chunk:
                    chunks.append(chunk)
                    if on_delta is not None:
                        on_delta(chunk)
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "ignore")[:300]
        except Exception:
            pass
        raise ProviderError(f"HTTP {exc.code} {exc.reason} {body}") from exc
    except Exception as exc:
        raise ProviderError(_friendly_error(exc)) from exc
    return "".join(chunks)


class OllamaProvider:
    type = "ollama"

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.base_url = (cfg.get("base_url") or "http://127.0.0.1:11434").rstrip("/")

    def list_models(self) -> list[str]:
        data = _http_json("GET", f"{self.base_url}/api/tags")
        return [m.get("name") for m in data.get("models", [])]

    def chat(self, messages: list[dict], on_delta: DeltaCallback | None = None,
             **kwargs) -> str:
        payload = {
            "model": self.cfg.get("model") or "llama3",
            "messages": messages,
            "stream": on_delta is not None,
        }
        url = f"{self.base_url}/api/chat"
        if on_delta is None:
            data = _http_json("POST", url, payload, timeout=300)
            return (data.get("message") or {}).get("content", "")
        request = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        return _stream_lines(
            request, on_delta,
            lambda d: ((d.get("message") or {}).get("content") or ""),
        )


class OpenAICompatibleProvider:
    type = "openai"

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.base_url = (cfg.get("base_url") or "https://api.openai.com/v1").rstrip("/")
        self.api_key = cfg.get("api_key") or ""

    def list_models(self) -> list[str]:
        data = _http_json("GET", f"{self.base_url}/models", api_key=self.api_key)
        return [m.get("id") for m in data.get("data", [])]

    def chat(self, messages: list[dict], on_delta: DeltaCallback | None = None,
             **kwargs) -> str:
        payload = {
            "model": self.cfg.get("model") or "gpt-4o-mini",
            "messages": messages,
            "stream": on_delta is not None,
        }
        url = f"{self.base_url}/chat/completions"
        if on_delta is None:
            data = _http_json("POST", url, payload, api_key=self.api_key, timeout=300)
            return (data.get("choices") or [{}])[0].get("message", {}).get("content", "")

        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST",
        )

        def extract(data: dict) -> str:
            choices = data.get("choices") or [{}]
            delta = choices[0].get("delta") or {}
            return delta.get("content") or ""

        return _stream_lines(request, on_delta, extract)


def build_provider(cfg: dict):
    if (cfg.get("type") or "openai") == "ollama":
        return OllamaProvider(cfg)
    return OpenAICompatibleProvider(cfg)


def active_provider(config) -> object | None:
    """返回当前启用的模型 provider：优先 active_provider 指定的，否则第一个。"""
    providers = config.get("providers") or []
    if not providers:
        return None
    active_id = config.get("active_provider")
    if active_id:
        for p in providers:
            if p.get("id") == active_id:
                return build_provider(p)
    return build_provider(providers[0])
