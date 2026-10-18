"""大模型接入：本地 Ollama 与 OpenAI 兼容 API（流式输出 + 工具调用）。"""
from __future__ import annotations

import ipaddress
import json
import logging
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlparse

log = logging.getLogger(__name__)

_LOCAL_HOSTS = ("localhost",)
_ULA_V6 = ipaddress.ip_network("fc00::/7")


def _is_local_url(url: str) -> bool:
    """基址是否指向本机/局域网（判定规则与 analyzer.is_local_address 一致）。"""
    try:
        host = (urlparse(str(url or "")).hostname or "").strip().lower()
    except ValueError:
        return False
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host in _LOCAL_HOSTS
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    if isinstance(ip, ipaddress.IPv6Address):
        # 只认回环 / 链路本地 / 未指定 / ULA。
        # 6to4（2002::/16）与 Teredo（2001::/32）虽然 is_private 为真，
        # 却可以路由到公网，必须排除。
        return (ip.is_loopback or ip.is_link_local or ip.is_unspecified
                or ip in _ULA_V6)
    return ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_unspecified


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """本地模型地址禁止跟随 30x：重定向目标可能是云端。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ProviderError(
            f"本地模型服务返回重定向（HTTP {code} → {newurl}），"
            "为避免把消息发到本机之外，已拒绝跟随。"
        )


_LOCAL_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), _NoRedirect()
)


def _urlopen(request: urllib.request.Request, timeout: float):
    """本地地址用「无代理、禁重定向」的 opener，云端地址保持系统默认行为。"""
    if _is_local_url(request.full_url):
        return _LOCAL_OPENER.open(request, timeout=timeout)
    return urllib.request.urlopen(request, timeout=timeout)

DeltaCallback = Callable[[str], None]
ParseCallback = Callable[[dict, dict], str]


class ProviderError(Exception):
    """模型接入错误。"""


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict


@dataclass
class ChatResult:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    provider: str = "openai"

    def assistant_message(self) -> dict:
        """把本轮助手输出转成可以回填进 messages 的格式。"""
        if self.provider == "openai":
            return {
                "role": "assistant",
                "content": self.content or "",
                "tool_calls": [
                    {"id": call.id, "type": "function",
                     "function": {"name": call.name,
                                  "arguments": json.dumps(call.arguments, ensure_ascii=False)}}
                    for call in self.tool_calls
                ],
            }
        return {
            "role": "assistant",
            "content": self.content or "",
            "tool_calls": [
                {"function": {"name": call.name, "arguments": call.arguments}}
                for call in self.tool_calls
            ],
        }

    def tool_message(self, call_id: str, content: str) -> dict:
        if self.provider == "openai":
            return {"role": "tool", "tool_call_id": call_id, "content": content}
        return {"role": "tool", "content": content}


def _loads_arguments(raw: Any) -> dict:
    """模型给的 arguments 可能是 JSON 字符串或已经是 dict，宽松解析。"""
    if isinstance(raw, dict):
        return raw
    text = str(raw or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except (json.JSONDecodeError, ValueError):
        return {"_raw": text}


def _friendly_error(exc: Exception) -> str:
    msg = str(exc)
    if "timed out" in msg.lower() or "timeout" in msg.lower():
        return ("请求超时：模型响应过慢或网络不稳定。请稍后重试；"
                "若为本地模型（Ollama 等），请确认服务已启动。")
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", "")
        return f"无法连接：{reason or msg}。请检查 Base URL 与网络。"
    return msg


def _http_json(method: str, url: str, payload: dict | None = None,
               api_key: str | None = None, timeout: int = 15,
               retries: int = 1) -> Any:
    """发一个 JSON 请求。

    连接层的抖动（本地服务刚起来、网络瞬断）会重试一次；HTTP 状态码错误不重试，
    因为那已经是服务端的明确回答。
    """
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")

    body = ""
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with _urlopen(request, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", "ignore")
            last_error = None
            break
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "ignore")[:300]
            except Exception:
                pass
            raise ProviderError(f"HTTP {exc.code} {exc.reason} {detail}") from exc
        except Exception as exc:
            last_error = exc
            if attempt < retries:
                log.debug("%s 请求失败（第 %d 次尝试），稍后重试：%s", url, attempt + 1, exc)
                time.sleep(0.4 * (attempt + 1))

    if last_error is not None:
        raise ProviderError(_friendly_error(last_error)) from last_error

    try:
        return json.loads(body)
    except (json.JSONDecodeError, ValueError) as exc:
        hint = body.strip()[:200] or "(空响应)"
        raise ProviderError(f"响应不是合法 JSON：{hint}") from exc


def _stream_lines(request: urllib.request.Request, on_delta: DeltaCallback | None,
                  parse: ParseCallback, timeout: int = 300,
                  retries: int = 1, full_parse: ParseCallback | None = None
                  ) -> tuple[str, dict]:
    """读取 SSE / NDJSON 流式响应。

    parse(data, acc) 负责累积工具调用并返回本行的文本分片；
    full_parse(data, acc) 处理「要求 stream:true，网关却返回整份 JSON completion」
    的情况：OpenAI 的 delta 解析在这种响应上只能得到空串，必须回退到 message 解析。

    连接层抖动（本地服务刚起来、连接被中止）会重试一次 —— 但**只在还没流出任何内容时**，
    否则用户会看到重复的文字。
    """
    chunks: list[str] = []

    def once() -> tuple[str, dict]:
        acc: dict = {}
        raw_preview: list[str] = []
        parsed = 0
        saw_done = False
        saw_full = False
        with _urlopen(request, timeout=timeout) as resp:
            for raw_line in resp:
                line = raw_line.decode("utf-8", "ignore").strip()
                if not line:
                    continue
                if not chunks and len(raw_preview) < 3:
                    raw_preview.append(line[:80])
                if line.startswith("data:"):
                    line = line[5:].strip()
                if not line:
                    continue
                if line == "[DONE]":
                    saw_done = True
                    break
                try:
                    data = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                if not isinstance(data, dict):
                    continue
                parsed += 1
                error = data.get("error")
                if error:
                    raise ProviderError(f"模型返回错误：{error}")
                chunk = parse(data, acc)
                if not chunk and full_parse is not None:
                    # 非流式完成响应（choices[0].message 而不是 delta）
                    chunk = full_parse(data, acc)
                    if chunk:
                        saw_full = True
                if chunk:
                    chunks.append(chunk)
                    if on_delta is not None:
                        on_delta(chunk)
                if data.get("done") is True or saw_full:
                    break

        if parsed == 0 and not saw_done:
            preview = " | ".join(raw_preview)[:200] or "(空响应)"
            raise ProviderError(f"响应不是有效的流式数据（可能是代理/网关拦截）：{preview}")
        return "".join(chunks), acc

    last_error: ProviderError | None = None
    for attempt in range(retries + 1):
        try:
            return once()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "ignore")[:300]
            except Exception:
                pass
            raise ProviderError(f"HTTP {exc.code} {exc.reason} {detail}") from exc
        except ProviderError as exc:
            last_error = exc
            if attempt < retries and not chunks:
                log.debug("流式请求失败（第 %d 次尝试），稍后重试：%s", attempt + 1, exc)
                time.sleep(0.4 * (attempt + 1))
                continue
            raise
        except Exception as exc:
            # 连接被拒绝/重置/超时走的是这条分支。此前这里直接抛错，
            # 导致「默认流式聊天」实际上一次都不重试。
            last_error = ProviderError(_friendly_error(exc))
            if attempt < retries and not chunks:
                log.debug("流式连接失败（第 %d 次尝试），稍后重试：%s",
                          attempt + 1, exc)
                time.sleep(0.4 * (attempt + 1))
                continue
            raise last_error from exc
    raise last_error or ProviderError("流式请求失败")


def _tool_calls_from_openai(raw_calls: list) -> list[ToolCall]:
    calls = []
    for i, tc in enumerate(raw_calls or []):
        fn = (tc or {}).get("function") or {}
        calls.append(ToolCall(
            id=tc.get("id") or f"call_{i}",
            name=fn.get("name") or "",
            arguments=_loads_arguments(fn.get("arguments")),
        ))
    return calls


def _tool_calls_from_ollama(raw_calls: list) -> list[ToolCall]:
    calls = []
    for i, tc in enumerate(raw_calls or []):
        fn = (tc or {}).get("function") or {}
        calls.append(ToolCall(
            id=f"call_{i}",
            name=fn.get("name") or "",
            arguments=_loads_arguments(fn.get("arguments")),
        ))
    return calls


class OllamaProvider:
    type = "ollama"

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.base_url = (cfg.get("base_url") or "http://127.0.0.1:11434").rstrip("/")

    def list_models(self) -> list[str]:
        data = _http_json("GET", f"{self.base_url}/api/tags")
        if isinstance(data, dict) and data.get("error"):
            raise ProviderError(f"模型返回错误：{data['error']}")
        return [m.get("name") for m in data.get("models", [])]

    @staticmethod
    def _parse_stream(data: dict, acc: dict) -> str:
        message = data.get("message") or {}
        for i, tc in enumerate(message.get("tool_calls") or []):
            acc[i] = tc
        return message.get("content") or ""

    def chat_with_tools(self, messages: list[dict], on_delta: DeltaCallback | None = None,
                        tools: list[dict] | None = None, **kwargs) -> ChatResult:
        payload: dict = {
            "model": self.cfg.get("model") or "llama3",
            "messages": messages,
            "stream": on_delta is not None,
        }
        if tools:
            payload["tools"] = tools
        url = f"{self.base_url}/api/chat"
        if on_delta is None:
            data = _http_json("POST", url, payload, timeout=300)
            if isinstance(data, dict) and data.get("error"):
                raise ProviderError(f"模型返回错误：{data['error']}")
            message = data.get("message") or {}
            return ChatResult(content=message.get("content") or "",
                              tool_calls=_tool_calls_from_ollama(message.get("tool_calls")),
                              provider="ollama")
        request = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        text, acc = _stream_lines(request, on_delta, self._parse_stream)
        return ChatResult(content=text,
                          tool_calls=_tool_calls_from_ollama([acc[k] for k in sorted(acc)]),
                          provider="ollama")

    def chat(self, messages: list[dict], on_delta: DeltaCallback | None = None,
             **kwargs) -> str:
        return self.chat_with_tools(messages, on_delta=on_delta).content


class OpenAICompatibleProvider:
    type = "openai"

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.base_url = (cfg.get("base_url") or "https://api.openai.com/v1").rstrip("/")
        self.api_key = cfg.get("api_key") or ""

    def list_models(self) -> list[str]:
        data = _http_json("GET", f"{self.base_url}/models", api_key=self.api_key)
        if isinstance(data, dict) and data.get("error"):
            raise ProviderError(f"模型返回错误：{data['error']}")
        return [m.get("id") for m in data.get("data", [])]

    @staticmethod
    def _parse_stream(data: dict, acc: dict) -> str:
        delta = ((data.get("choices") or [{}])[0]).get("delta") or {}
        for tc in delta.get("tool_calls") or []:
            index = tc.get("index", 0)
            slot = acc.setdefault(index, {"id": "", "function": {"name": "", "arguments": ""}})
            if tc.get("id"):
                slot["id"] = tc["id"]
            fn = tc.get("function") or {}
            if fn.get("name"):
                slot["function"]["name"] = fn["name"]
            if fn.get("arguments"):
                slot["function"]["arguments"] += fn["arguments"]
        return delta.get("content") or ""

    @staticmethod
    def _parse_full(data: dict, acc: dict) -> str:
        """网关忽略 stream:true、直接返回整份 completion 时的解析。"""
        message = ((data.get("choices") or [{}])[0]).get("message") or {}
        for i, tc in enumerate(message.get("tool_calls") or []):
            acc[i] = tc
        return message.get("content") or ""

    def chat_with_tools(self, messages: list[dict], on_delta: DeltaCallback | None = None,
                        tools: list[dict] | None = None, **kwargs) -> ChatResult:
        payload: dict = {
            "model": self.cfg.get("model") or "gpt-4o-mini",
            "messages": messages,
            "stream": on_delta is not None,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        url = f"{self.base_url}/chat/completions"
        if on_delta is None:
            data = _http_json("POST", url, payload, api_key=self.api_key, timeout=300)
            if isinstance(data, dict) and data.get("error"):
                raise ProviderError(f"模型返回错误：{data['error']}")
            message = ((data.get("choices") or [{}])[0]).get("message") or {}
            return ChatResult(content=message.get("content") or "",
                              tool_calls=_tool_calls_from_openai(message.get("tool_calls")),
                              provider="openai")

        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST",
        )
        text, acc = _stream_lines(request, on_delta, self._parse_stream,
                                  full_parse=self._parse_full)
        return ChatResult(content=text,
                          tool_calls=_tool_calls_from_openai([acc[k] for k in sorted(acc)]),
                          provider="openai")

    def chat(self, messages: list[dict], on_delta: DeltaCallback | None = None,
             **kwargs) -> str:
        return self.chat_with_tools(messages, on_delta=on_delta).content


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
