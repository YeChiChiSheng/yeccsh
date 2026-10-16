"""Agent 工具执行层：把模型发出的工具调用落到本机操作上。

安全边界：
- 只读工具（列目录/读文件/检索知识库/查项目）默认开启；
- 有副作用的工具（写文件/执行命令/发微信）默认关闭，开启后**每次执行前都要人工确认**；
- 所有文件类操作的路径必须落在工作目录之内，越界直接拒绝。
"""
from __future__ import annotations

import json
import logging
import subprocess
import threading
from datetime import datetime, timedelta
from pathlib import Path

from . import activity

log = logging.getLogger(__name__)

# 单次读取/写入的字符与字节上限
MAX_READ_CHARS = 8000
MAX_FILE_BYTES = 1024 * 1024
MAX_OUTPUT_CHARS = 4000
MAX_DIR_ENTRIES = 200
COMMAND_TIMEOUT = 30

# 只读 vs 有副作用
READ_TOOLS = ("list_dir", "read_file", "search_knowledge", "list_projects", "recent_activity")
WRITE_TOOLS = ("write_file", "run_command", "send_wechat_message")

_DEFINITIONS: dict[str, dict] = {
    "list_dir": {
        "description": "列出工作目录内某个目录的文件与子目录（只读）",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "相对工作目录的路径，默认当前目录"},
            },
        },
    },
    "read_file": {
        "description": "读取工作目录内的文本文件内容（只读，超过上限会截断）",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "相对工作目录的文件路径"},
                "max_chars": {"type": "integer", "description": "最多返回多少字符，默认 8000"},
            },
            "required": ["path"],
        },
    },
    "search_knowledge": {
        "description": "在用户的知识库里检索文档（按文件名与正文）",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索关键词或问题"},
                "limit": {"type": "integer", "description": "返回条数，默认 5"},
            },
            "required": ["query"],
        },
    },
    "list_projects": {
        "description": "列出用户当前的工作项目及其话题数量",
        "parameters": {"type": "object", "properties": {}},
    },
    "recent_activity": {
        "description": "读取最近几天的活动记录（微信消息、文档入库、对话等摘要）",
        "parameters": {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "description": "回溯天数，默认 1"},
                "limit": {"type": "integer", "description": "最多返回条数，默认 50"},
            },
        },
    },
    "write_file": {
        "description": "把内容写入工作目录内的文件（有副作用，需用户确认）",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "相对工作目录的文件路径"},
                "content": {"type": "string", "description": "要写入的内容"},
                "mode": {"type": "string", "enum": ["append", "overwrite"],
                         "description": "append 追加（默认），overwrite 覆盖"},
            },
            "required": ["path", "content"],
        },
    },
    "run_command": {
        "description": "在本机执行一条命令（有副作用，需用户确认；默认超时 30 秒）",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "要执行的命令行"},
            },
            "required": ["command"],
        },
    },
    "send_wechat_message": {
        "description": "通过微信发送一条消息给指定联系人（有副作用，需用户确认）",
        "parameters": {
            "type": "object",
            "properties": {
                "contact": {"type": "string", "description": "微信联系人名称"},
                "text": {"type": "string", "description": "要发送的内容"},
            },
            "required": ["contact", "text"],
        },
    },
}


class ToolError(Exception):
    """工具执行失败（会把原因回给模型）。"""


class ToolApproval:
    """跨线程的确认请求：后台线程发到界面线程，等待用户点「是/否」。"""

    def __init__(self, name: str, args: dict, summary: str):
        self.name = name
        self.args = args
        self.summary = summary
        self.approved = False
        self._event = threading.Event()

    def decide(self, approved: bool) -> None:
        self.approved = bool(approved)
        self._event.set()

    def wait(self, timeout: float = 180.0) -> bool:
        return self._event.wait(timeout)


def _short(text: str, limit: int = 120) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit] + "…"


class ToolRegistry:
    def __init__(self, config, knowledge=None, wechat=None, confirmer=None):
        self.config = config
        self.knowledge = knowledge
        self.wechat = wechat
        self.confirmer = confirmer

    # ---- 配置 ----------------------------------------------------------
    def tools_enabled(self) -> bool:
        return bool(self.config.section("tools").get("enabled", True))

    def is_allowed(self, name: str) -> bool:
        section = self.config.section("tools")
        if not section.get("enabled", True):
            return False
        return bool(section.get(name, name in READ_TOOLS))

    def max_rounds(self) -> int:
        try:
            return max(0, min(20, int(self.config.section("tools").get("max_rounds", 5))))
        except (TypeError, ValueError):
            return 5

    def workdir(self) -> Path:
        configured = str(self.config.section("tools").get("workdir") or "").strip()
        base = Path(configured).expanduser() if configured else Path.home()
        try:
            base.mkdir(parents=True, exist_ok=True)
        except OSError:
            base = Path.home()
        return base.resolve()

    def specs(self) -> list[dict]:
        """按开关生成给模型的工具清单。"""
        specs = []
        for name, definition in _DEFINITIONS.items():
            if not self.is_allowed(name):
                continue
            specs.append({
                "type": "function",
                "function": {
                    "name": name,
                    "description": definition["description"],
                    "parameters": definition["parameters"],
                },
            })
        return specs

    # ---- 执行 ----------------------------------------------------------
    def call(self, name: str, args: dict) -> tuple[bool, str]:
        """执行工具，返回 (是否成功, 给模型看的文本结果)。"""
        args = args or {}
        if name not in _DEFINITIONS:
            return False, f"未知工具：{name}"
        if not self.is_allowed(name):
            return False, f"工具 {name} 已被用户关闭，无法使用。"

        if name in WRITE_TOOLS:
            if not self._confirm(name, args):
                return False, "用户拒绝执行该操作。"

        try:
            handler = getattr(self, f"_do_{name}")
            return True, handler(args)
        except ToolError as exc:
            log.info("工具 %s 被拒绝/失败：%s", name, exc)
            return False, f"执行失败：{exc}"
        except Exception as exc:
            log.exception("工具 %s 执行异常", name)
            return False, f"执行异常：{exc}"

    def _confirm(self, name: str, args: dict) -> bool:
        summary = self.describe(name, args)
        if self.confirmer is None:
            log.warning("没有确认通道，拒绝执行有副作用的工具：%s", name)
            return False
        try:
            return bool(self.confirmer(name, args, summary))
        except Exception:
            log.exception("确认流程出错，按拒绝处理")
            return False

    @staticmethod
    def describe(name: str, args: dict) -> str:
        if name == "write_file":
            content = str(args.get("content") or "")
            mode = "覆盖" if str(args.get("mode") or "").lower() == "overwrite" else "追加"
            return (f"写入文件：{args.get('path')}（{mode}，{len(content)} 字）\n"
                    f"内容预览：{_short(content, 200)}")
        if name == "run_command":
            return f"执行命令：{args.get('command')}"
        if name == "send_wechat_message":
            return (f"发送微信给「{args.get('contact')}」：\n"
                    f"{_short(args.get('text'), 200)}")
        return f"{name} {args}"

    # ---- 路径安全 ------------------------------------------------------
    def resolve(self, raw: str) -> Path:
        base = self.workdir()
        text = str(raw or ".").strip().strip('"').strip("'")
        candidate = Path(text).expanduser()
        if not candidate.is_absolute():
            candidate = base / candidate
        try:
            resolved = candidate.resolve()
        except OSError as exc:
            raise ToolError(f"路径无法解析：{exc}") from exc
        if resolved != base and not resolved.is_relative_to(base):
            raise ToolError(f"路径超出允许范围（仅限 {base}）")
        return resolved

    # ---- 只读工具 ------------------------------------------------------
    def _do_list_dir(self, args: dict) -> str:
        target = self.resolve(args.get("path", "."))
        if not target.exists():
            raise ToolError(f"目录不存在：{target}")
        if target.is_file():
            return f"{target.name} 是文件（{target.stat().st_size} 字节）"
        entries = []
        try:
            for item in sorted(target.iterdir(), key=lambda p: (p.is_file(), p.name.lower())):
                if item.is_dir():
                    entries.append(f"[目录] {item.name}/")
                else:
                    try:
                        size = item.stat().st_size
                    except OSError:
                        size = -1
                    entries.append(f"{item.name}  ({size} 字节)")
                if len(entries) >= MAX_DIR_ENTRIES:
                    entries.append("…（还有更多，已截断）")
                    break
        except OSError as exc:
            raise ToolError(f"无法列出目录：{exc}") from exc
        if not entries:
            return f"{target} 是空目录"
        return f"{target} 下共 {len(entries)} 项：\n" + "\n".join(entries)

    def _do_read_file(self, args: dict) -> str:
        target = self.resolve(args.get("path", ""))
        if not target.exists():
            raise ToolError(f"文件不存在：{target}")
        if not target.is_file():
            raise ToolError(f"不是文件：{target}")
        try:
            size = target.stat().st_size
        except OSError as exc:
            raise ToolError(f"无法读取文件信息：{exc}") from exc
        if size > MAX_FILE_BYTES:
            raise ToolError(f"文件过大（{size} 字节，上限 {MAX_FILE_BYTES}）")
        try:
            raw = target.read_bytes()
        except OSError as exc:
            raise ToolError(f"读取失败：{exc}") from exc
        if b"\x00" in raw[:2048]:
            raise ToolError("这是二进制文件，无法作为文本读取")
        text = None
        for encoding in ("utf-8", "gbk", "utf-16"):
            try:
                text = raw.decode(encoding)
                break
            except (UnicodeDecodeError, LookupError):
                continue
        if text is None:
            text = raw.decode("utf-8", "ignore")

        try:
            limit = int(args.get("max_chars") or MAX_READ_CHARS)
        except (TypeError, ValueError):
            limit = MAX_READ_CHARS
        limit = max(200, min(limit, MAX_READ_CHARS))
        if len(text) > limit:
            return text[:limit] + f"\n…（已截断，共 {len(text)} 字符）"
        return text or "（文件为空）"

    def _do_search_knowledge(self, args: dict) -> str:
        if self.knowledge is None:
            raise ToolError("知识库不可用")
        query = str(args.get("query") or "").strip()
        if not query:
            raise ToolError("检索关键词不能为空")
        try:
            limit = int(args.get("limit") or 5)
        except (TypeError, ValueError):
            limit = 5
        hits = self.knowledge.search(query, limit=max(1, min(limit, 10)))
        if not hits:
            return f"知识库里没有找到与「{query}」相关的内容。"
        lines = [f"命中 {len(hits)} 份文档："]
        for h in hits:
            snippet = (h.get("snippet") or "").strip()
            lines.append(f"- 《{h.get('name')}》(相关度 {h.get('score')})"
                         + (f"：{snippet}" if snippet else "（仅文件名匹配）"))
        return "\n".join(lines)

    def _do_list_projects(self, args: dict) -> str:
        projects = self.config.get_projects() or []
        if not projects:
            return "当前没有任何项目。"
        lines = []
        for p in projects:
            sessions = self.config.get_sessions(p.get("id"))
            keywords = "、".join(p.get("keywords") or []) or "（未设置）"
            lines.append(f"- {p.get('name')}（id={p.get('id')}，话题 {len(sessions)} 个，"
                         f"归类关键词：{keywords}）")
        return "\n".join(lines)

    def _do_recent_activity(self, args: dict) -> str:
        try:
            days = int(args.get("days") or 1)
        except (TypeError, ValueError):
            days = 1
        days = max(1, min(days, 30))
        try:
            limit = int(args.get("limit") or 50)
        except (TypeError, ValueError):
            limit = 50
        limit = max(1, min(limit, 200))
        since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
        entries = activity.read_activities(since=since)
        if not entries:
            return f"最近 {days} 天没有活动记录。"
        entries = entries[-limit:]
        projects = {p.get("id"): p.get("name") for p in (self.config.get_projects() or [])}
        lines = [f"最近 {days} 天的活动（{len(entries)} 条）："]
        for e in entries:
            project = projects.get(e.get("project"), e.get("project") or "未分类")
            ts = (e.get("ts") or "")[5:16].replace("T", " ")
            lines.append(f"- {ts} [{project}/{e.get('category')}] {_short(e.get('content'), 100)}")
        return "\n".join(lines)

    # ---- 有副作用的工具 -------------------------------------------------
    def _do_write_file(self, args: dict) -> str:
        target = self.resolve(args.get("path", ""))
        if target.is_dir():
            raise ToolError("目标是目录，无法写入")
        content = str(args.get("content") or "")
        mode = "overwrite" if str(args.get("mode") or "").lower() == "overwrite" else "append"
        if len(content.encode("utf-8", "ignore")) > MAX_FILE_BYTES:
            raise ToolError(f"内容过大（上限 {MAX_FILE_BYTES} 字节）")
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            if mode == "overwrite":
                target.write_text(content, encoding="utf-8")
            else:
                with open(target, "a", encoding="utf-8") as f:
                    if target.exists() and target.stat().st_size > 0:
                        f.write("\n")
                    f.write(content)
        except OSError as exc:
            raise ToolError(f"写入失败：{exc}") from exc
        activity.log_activity("system", "tool", f"Agent 写入文件：{target.name}（{mode}）")
        return f"已{'覆盖' if mode == 'overwrite' else '追加'}写入 {target}（{len(content)} 字）"

    def _do_run_command(self, args: dict) -> str:
        command = str(args.get("command") or "").strip()
        if not command:
            raise ToolError("命令不能为空")
        try:
            completed = subprocess.run(
                command, shell=True, cwd=str(self.workdir()), timeout=COMMAND_TIMEOUT,
                capture_output=True,
            )
        except subprocess.TimeoutExpired:
            activity.log_activity("system", "tool", f"Agent 执行命令超时：{_short(command, 80)}")
            raise ToolError(f"命令执行超过 {COMMAND_TIMEOUT} 秒，已终止")
        except OSError as exc:
            raise ToolError(f"命令无法执行：{exc}") from exc
        out = (completed.stdout or b"").decode("utf-8", "ignore")
        err = (completed.stderr or b"").decode("utf-8", "ignore")
        activity.log_activity("system", "tool",
                              f"Agent 执行命令（退出码 {completed.returncode}）：{_short(command, 80)}")
        parts = [f"退出码：{completed.returncode}"]
        if out.strip():
            parts.append("标准输出：\n" + out[:MAX_OUTPUT_CHARS])
        if err.strip():
            parts.append("错误输出：\n" + err[:MAX_OUTPUT_CHARS])
        if not out.strip() and not err.strip():
            parts.append("（没有输出）")
        return "\n".join(parts)

    def _do_send_wechat_message(self, args: dict) -> str:
        contact = str(args.get("contact") or "").strip()
        text = str(args.get("text") or "")
        if not contact or not text:
            raise ToolError("联系人和内容都不能为空")
        if self.wechat is None:
            raise ToolError("微信服务不可用")
        if not self.wechat.installed():
            raise ToolError("未安装 wxauto，无法发送微信消息")
        if not self.wechat._wx and not self.wechat.start():
            raise ToolError(self.wechat.status().get("note") or "微信未登录")

        wx = self.wechat._wx
        try:
            if hasattr(wx, "SendMsg"):
                try:
                    wx.SendMsg(text, contact)
                except TypeError:
                    wx.ChatWith(contact)
                    wx.SendMsg(text)
            else:
                raise ToolError("当前 wxauto 版本不支持发送消息")
        except ToolError:
            raise
        except Exception as exc:
            raise ToolError(f"发送失败：{exc}") from exc
        activity.log_activity("system", "tool", f"Agent 发送微信给 {contact}：{_short(text, 80)}")
        return f"已发送给「{contact}」：{_short(text, 100)}"


def build_registry(config, knowledge=None, wechat=None, confirmer=None, enabled=None) -> ToolRegistry:
    return ToolRegistry(config, knowledge=knowledge, wechat=wechat, confirmer=confirmer)


def tool_json_specs(registry: ToolRegistry) -> list[dict]:
    return registry.specs()


def parse_arguments(raw: str) -> dict:
    """把模型给的 arguments 字符串解析成 dict（宽松处理）。"""
    if isinstance(raw, dict):
        return raw
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except (json.JSONDecodeError, ValueError):
        return {"_raw": text}
