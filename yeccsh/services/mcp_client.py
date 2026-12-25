"""由聊天工作线程和设置页工作线程调用的 MCP 客户端。按需连接，调用后关闭。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import threading
from collections import deque
from contextlib import AsyncExitStack
from pathlib import Path
from urllib.parse import urlsplit

from .clock import clock
from .redact import redact_secrets


def validate_server(server: dict) -> None:
    if not server.get("name", "").strip() or len(server["name"]) > 50:
        raise ValueError("请填写 1–50 个字符的服务器名称。")
    if server.get("transport") == "stdio":
        path = Path(server.get("command", ""))
        if not path.is_absolute() or str(path).startswith("\\\\") or path.suffix.lower() != ".exe":
            raise ValueError("请选择可信的本地 .exe 程序，使用完整路径。")
        if os.name == "nt":
            import ctypes
            if ctypes.windll.kernel32.GetDriveTypeW(path.anchor) == 4:  # DRIVE_REMOTE
                raise ValueError("不能使用网络映射驱动器，请选择可信的本机程序。")
        if not path.is_file():
            raise ValueError("找不到启动程序，请检查路径。")
        if not isinstance(server.get("arguments", ""), str):
            raise ValueError("请每行输入一个启动参数。")
    elif server.get("transport") == "http":
        raw = server.get("url", "")
        if "\\" in raw or any(c.isspace() for c in raw):
            raise ValueError("地址不能包含空格、换行或反斜杠。")
        url = urlsplit(raw)
        local = url.hostname in ("localhost", "127.0.0.1", "::1")
        if (not url.hostname or url.username is not None or url.query or url.fragment
                or not (url.scheme == "https" or local and url.scheme == "http")):
            raise ValueError("请使用 HTTPS 或本机 HTTP 地址，不要在地址中包含凭据、查询参数或片段。")
        if any(c in server.get("token", "") for c in "\r\n"):
            raise ValueError("访问令牌只能填写一行。")
    else:
        raise ValueError("不支持的 MCP 连接类型。")


def available_tools(config) -> dict:
    """仅注册已测试且逐个勾选的工具。模型不能决定命令、地址或工具路由。"""
    servers = config.section("mcp").get("servers")
    routes = {}
    if not isinstance(servers, list):
        return routes
    for server in servers:
        if not isinstance(server, dict) or server.get("enabled") is not True:
            continue
        tools = server.get("tools")
        if not isinstance(tools, list) or not server.get("id"):
            continue
        for tool in tools:
            if (not isinstance(tool, dict) or tool.get("allowed") is not True
                    or not isinstance(tool.get("name"), str) or not tool["name"]
                    or not isinstance(tool.get("schema"), dict)):
                continue
            tag = hashlib.sha256(f"{server['id']}:{tool['name']}".encode()).hexdigest()[:12]
            label = re.sub(r"[^A-Za-z0-9_-]", "_", tool["name"])[:46]
            routes[f"mcp_{tag}_{label}"] = (server, tool)
    return routes


async def _exchange(server, tool, args):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.client.streamable_http import streamable_http_client
    from mcp.types import PaginatedRequestParams

    validate_server(server)
    async with AsyncExitStack() as stack:
        if server["transport"] == "stdio":
            params = StdioServerParameters(
                command=server["command"], args=server.get("arguments", "").splitlines(),
                cwd=str(Path(server["command"]).parent),
            )
            err = stack.enter_context(open(os.devnull, "w"))
            read, write = await stack.enter_async_context(stdio_client(params, errlog=err))
        else:
            import httpx
            headers = {}
            if token := server.get("token"):
                headers["Authorization"] = "Bearer " + token
            client = await stack.enter_async_context(httpx.AsyncClient(
                headers=headers, follow_redirects=False, trust_env=False, timeout=30))
            read, write, _ = await stack.enter_async_context(
                streamable_http_client(server["url"], http_client=client))
        session = await stack.enter_async_context(ClientSession(read, write))
        await session.initialize()
        if tool is not None:
            result = await session.call_tool(tool, args)
            text = "\n".join(x.text for x in result.content if x.type == "text")
            if not text and result.structuredContent is not None:
                text = json.dumps(result.structuredContent, ensure_ascii=False)
            return not result.isError, redact_secrets(text[:8000]) or "没有可展示的文本结果。"
        found = []
        cursor = None
        for _ in range(10):
            page = await session.list_tools(params=PaginatedRequestParams(cursor=cursor))
            for item in page.tools:
                if len(found) >= 128:
                    raise ValueError("服务工具过多，请精简至 128 个以内。")
                found.append({"name": item.name, "description": (item.description or "")[:500],
                              "schema": item.inputSchema, "allowed": False})
            cursor = page.nextCursor
            if not cursor:
                return found
        raise ValueError("工具列表分页过多。")


class MCPClient:
    def __init__(self):
        self._pending = set()
        self._lock = threading.Lock()
        self._recent = deque(maxlen=30)

    def cancel(self):
        with self._lock:
            for task in self._pending:
                task.get_loop().call_soon_threadsafe(task.cancel)

    def recent(self):
        with self._lock:
            return list(self._recent)

    async def _run(self, server, tool=None, args=None, timeout=30):
        task = asyncio.current_task()
        with self._lock:
            self._pending.add(task)
        try:
            async with asyncio.timeout(timeout):
                return await _exchange(server, tool, args)
        finally:
            with self._lock:
                self._pending.discard(task)

    def discover(self, server):
        validate_server(server)
        try:
            return asyncio.run(self._run(server, timeout=15))
        except asyncio.CancelledError:
            raise ValueError("已取消连接。") from None
        except TimeoutError:
            raise ValueError("连接超时，请检查服务是否可用。") from None
        except Exception:
            raise ValueError("无法读取工具列表，请核对程序、参数、服务地址或授权。") from None

    def call(self, server, tool, args):
        try:
            ok, text = asyncio.run(self._run(server, tool, args))
        except asyncio.CancelledError:
            ok, text = False, "已取消等待，外部操作可能已执行。"
        except TimeoutError:
            ok, text = False, "MCP 操作超时，请核实执行结果，避免重复操作。"
        except Exception:
            ok, text = False, "MCP 调用失败，请检查服务和工具权限。"
        with self._lock:
            self._recent.appendleft((clock.now().strftime("%H:%M:%S"), server["name"], tool, ok))
        return ok, text
