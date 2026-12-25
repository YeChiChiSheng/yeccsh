"""Agent 工具执行层：把模型发出的工具调用落到本机操作上。

安全边界：
- 只读工具（列目录/读文件/检索知识库/查项目）默认开启；
- 有副作用的工具（写文件/执行命令/发微信）默认关闭，开启后**每次执行前都要人工确认**；
- 文件类工具的路径必须落在工作目录之内，越界直接拒绝；
- 应用自身数据目录、默认存储根、凭据类文件与疑似密钥内容一律拒绝读取；
- 注意：`run_command` 是真正的命令执行，工作目录只是默认目录，**不能**限制命令能碰什么。
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import signal
import subprocess
import tempfile
import threading
from datetime import datetime, timedelta
from pathlib import Path

from .. import paths
from . import activity
from .clock import clock
from .redact import looks_like_secret, redact_secrets
from .mcp_client import available_tools

log = logging.getLogger(__name__)

if os.name == "nt":
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.GetDriveTypeW.argtypes = [ctypes.c_wchar_p]
    _kernel32.GetDriveTypeW.restype = ctypes.c_uint
    _DRIVE_REMOTE = 4
else:  # pragma: no cover - 非 Windows 不走盘符检查
    _kernel32 = None
    _DRIVE_REMOTE = -1

# 单次读取/写入的字符与字节上限
MAX_READ_CHARS = 8000
MAX_FILE_BYTES = 1024 * 1024
MAX_OUTPUT_CHARS = 4000
MAX_DIR_ENTRIES = 200
COMMAND_TIMEOUT = 30

# 只读 vs 有副作用
READ_TOOLS = ("list_dir", "read_file", "search_knowledge", "list_projects", "recent_activity")
WRITE_TOOLS = ("write_file", "run_command", "send_wechat_message")

# 凭据类文件名：即使在工作目录内也不允许读给模型。
# 名单要覆盖常见工具的真实文件名：数据库客户端、密码管理器、云 CLI、浏览器配置……
_SENSITIVE_NAME = re.compile(
    r"^(\.env(\..+)?|\.envrc|\.npmrc|\.pypirc|\.netrc|_netrc|\.git-credentials|"
    r"\.pgpass|\.my\.cnf|\.vault-token|\.htpasswd|\.authinfo|"
    r"id_rsa|id_dsa|id_ecdsa|id_ed25519|"
    r"credentials?(\.json|\.txt|\.xml|\.ini|\.cfg|\.config|\.ya?ml|\.toml)?|"
    r"secrets?(\.json|\.ya?ml|\.toml|\.ini|\.txt)?|"
    r"passwords?(\.txt|\.json|\.csv)?|passwd|"
    r"login[ .]data|cookies(\.sqlite)?|web[ .]data|key[34]\.db|"
    r"signons\.sqlite|secring\.gpg|local state|logins\.json|wallet\.dat|"
    r"application_default_credentials\.json|client[_-]secret.*\.json|"
    r"service[_-]account.*\.json|.*\.(pem|key|p12|pfx|jks|keystore|ppk|"
    r"token|secret|kdbx|kdb|ovpn|mobileconfig|tfstate))$",
    re.IGNORECASE,
)

# 这些目录通常整目录都是凭据
_SENSITIVE_DIRS = (".aws", ".kube", ".docker", ".ssh", ".gnupg", ".azure",
                   ".password-store", ".mozilla", ".thunderbird", ".terraform.d")

# 这些「父目录 + 文件名」组合也整份拒绝（GitHub CLI 的 hosts.yml 等）
_SENSITIVE_PAIRS = (
    ("gh", "hosts.yml"), ("gh", "hosts.yaml"),
    ("gcloud", "credentials.db"),
    ("gcloud", "access_tokens.db"),
    ("microsoft", "privacy"),
)

# 内容侧兜底：文件名可以随便改，真实密钥的“长相”改不了。
# 具体模式集中在 redact.py，这里只调用统一判定。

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
        "description": ("读取工作目录内的文本文件内容（只读，超过上限会截断；"
                        "凭据类文件与应用自身数据一律拒绝）"),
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
        "description": ("在本机执行一条命令（有副作用，需用户确认；默认超时 30 秒）。"
                        "工作目录只是命令的默认目录，不构成沙箱，请谨慎批准。"),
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
    """跨线程的确认请求：后台线程发到界面线程，等待用户点「是/否」。

    `decide()` 是幂等的：只认第一个决定，超时由界面线程关掉对话框后调用。
    """

    def __init__(self, name: str, args: dict, summary: str, timeout: float = 180.0):
        self.name = name
        self.args = args
        self.summary = summary
        self.timeout = timeout
        self.approved = False
        self.timed_out = False
        self.settled = False
        self._event = threading.Event()

    def decide(self, approved: bool) -> bool:
        """记录决定。已经有结果时返回 False（说明是过期操作）。"""
        if self.settled:
            return False
        self.approved = bool(approved)
        self.settled = True
        self._event.set()
        return True

    def mark_timeout(self) -> None:
        if self.settled:
            return
        self.timed_out = True
        self.settled = True
        self._event.set()

    def wait(self, timeout: float | None = None) -> bool:
        return self._event.wait(self.timeout if timeout is None else timeout)


def _short(text: str, limit: int = 120) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit] + "…"


def _decode_command_output(data: bytes) -> str:
    """命令输出在中文 Windows 上通常是 GBK。

    两种编码都可能「解码成功但结果是乱码」（GBK 字节序列有时恰好是合法 UTF-8），
    所以两个都试，取中文占比更高的那个；平手时保留 UTF-8。
    """
    if not data:
        return ""
    candidates: list[str] = []
    for encoding in ("utf-8", "gbk"):
        try:
            candidates.append(data.decode(encoding))
        except (UnicodeDecodeError, LookupError):
            continue
    if not candidates:
        return data.decode("utf-8", "ignore")
    if len(candidates) == 1:
        return candidates[0]

    def cjk_ratio(text: str) -> float:
        if not text:
            return 0.0
        return sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff") / len(text)

    utf8_text, gbk_text = candidates[0], candidates[1]
    return gbk_text if cjk_ratio(gbk_text) > cjk_ratio(utf8_text) + 0.1 else utf8_text


def _kill_process_tree(pid: int) -> None:
    """结束整棵进程树（shell=True 时 cmd.exe 的孙进程也要清掉）。"""
    try:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                       capture_output=True, timeout=10)
        return
    except Exception as exc:
        log.debug("taskkill 失败（%s）：%s", pid, exc)
    try:
        os.kill(pid, signal.SIGTERM)
    except Exception:
        pass


def _looks_binary(sample: bytes) -> bool:
    if not sample:
        return False
    bad = sum(1 for b in sample if b == 0 or b < 9 or 13 < b < 32)
    return bad / len(sample) > 0.02


# 纯数字字符串（"8000"）与整数（8000）必须收敛成同一个参数
_INT_TEXT = re.compile(r"^[+-]?\d+$")


def _normalize_value(value, key: str | None, resolve_path):
    if isinstance(value, dict):
        return {k: _normalize_value(value[k], k, resolve_path) for k in sorted(value)}
    if isinstance(value, (list, tuple)):
        return [_normalize_value(item, None, resolve_path) for item in value]
    if isinstance(value, str):
        text = value.strip()
        if key == "path" and resolve_path is not None:
            try:
                return os.path.normcase(str(resolve_path(text)))
            except Exception:
                # 越界/数据流等会被 resolve() 拒绝，这里只求「同一写法同一结果」
                return os.path.normcase(
                    os.path.abspath(os.path.expanduser(text))
                )
        if _INT_TEXT.match(text):
            try:
                return int(text)
            except ValueError:
                return text
        return text
    return value


def normalize_call_args(args: dict, resolve_path=None) -> dict:
    """把工具参数归一化成稳定形态，供「同一调用」判重使用。

    - 字符串去首尾空白；纯数字字符串转 int（`"8000"` 与 `8000` 不再分裂）；
    - 名为 `path` 的字段用 `resolve_path` 归一化（大小写、`./`、尾随空格、
      8.3 短名都会收敛到同一个真实路径）；
    - dict 按 key 排序，list 保持顺序。
    """
    if not isinstance(args, dict):
        return {}
    return {k: _normalize_value(args[k], k, resolve_path) for k in sorted(args)}


def call_key(name: str, args: dict, resolve_path=None) -> str:
    """同一 (工具, 参数) 的判重键：参数写法不同也要落到同一个键上。"""
    normalized = normalize_call_args(args, resolve_path)
    return f"{name}:{json.dumps(normalized, ensure_ascii=False, sort_keys=True)}"


class ToolRegistry:
    def __init__(self, config, knowledge=None, wechat=None, confirmer=None, *,
                 project_id="default", mcp_client=None):
        self.config = config
        self.knowledge = knowledge
        self.wechat = wechat
        self.confirmer = confirmer
        self.project_id = project_id
        self.mcp_client = mcp_client
        self.routes = available_tools(config) if mcp_client else {}

    # ---- 配置 ----------------------------------------------------------
    def tools_enabled(self) -> bool:
        return bool(self.config.section("tools").get("enabled", True))

    def is_allowed(self, name: str) -> bool:
        section = self.config.section("tools")
        if not section.get("enabled", True):
            return False
        return bool(section.get(name, name in READ_TOOLS))

    def max_rounds(self) -> int:
        raw = self.config.section("tools").get("max_rounds", 5)
        try:
            return max(0, min(20, int(raw)))
        except (TypeError, ValueError):
            return 5

    def workdir(self) -> Path:
        """文件类工具允许操作的范围。

        未配置时默认使用应用数据目录下的 `agent_workdir`，**不再默认打开整个用户
        主目录**：主目录里有 .ssh、.aws、浏览器配置、各种 token 文件，一旦模型被
        提示注入，读文件工具就能把整个家目录翻一遍。
        配置的目录不可用时同样退回 agent_workdir，避免沙箱范围意外变大。
        """
        configured = str(self.config.section("tools").get("workdir") or "").strip()
        if configured:
            base = Path(configured).expanduser()
            try:
                base.mkdir(parents=True, exist_ok=True)
                return base.resolve()
            except OSError as exc:
                log.warning("配置的工作目录不可用（%s），回退到应用数据目录：%s", configured, exc)
        base = paths.app_data_dir() / "agent_workdir"
        try:
            base.mkdir(parents=True, exist_ok=True)
        except OSError:
            base = paths.app_data_dir()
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
        if self.tools_enabled():
            current = available_tools(self.config)
            for alias, (server, tool) in self.routes.items():
                if current.get(alias) != (server, tool):
                    continue
                specs.append({"type": "function", "function": {
                    "name": alias, "description": f"MCP · {server['name']} · {tool['name']} "
                                                  + str(tool.get("description", ""))[:500],
                    "parameters": tool["schema"],
                }})
        return specs

    # ---- 执行 ----------------------------------------------------------
    def call_key(self, name: str, args: dict) -> str:
        """工具调用判重键（参数按本 registry 的工作目录归一化）。"""
        if name in self.routes:
            return f"{name}:{json.dumps(args, sort_keys=True, ensure_ascii=False)}"
        return call_key(name, args, self.resolve)

    def call(self, name: str, args: dict) -> tuple[bool, str]:
        """执行工具，返回 (是否成功, 给模型看的文本结果)。"""
        args = args or {}
        if name in self.routes:
            return self._call_mcp(name, args)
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

    def _call_mcp(self, name, args):
        route = self.routes[name]
        server, tool = route
        if not self.tools_enabled() or available_tools(self.config).get(name) != route:
            return False, "MCP 工具已停用。"
        target = server.get("url") or server.get("command")
        summary = (f"MCP · {server['name']} / {tool['name']}\n{target}\n"
                   "以下参数会交给外部服务，调用结果会发给当前模型。\n"
                   + _short(json.dumps(args, ensure_ascii=False), 350))
        if not self._confirm(name, args, summary):
            return False, "未授权本次 MCP 调用。"
        if not self.tools_enabled() or available_tools(self.config).get(name) != route:
            return False, "MCP 工具设置已经更改，请重新提问。"
        return self.mcp_client.call(server, tool["name"], args)

    def _confirm(self, name: str, args: dict, summary: str = "") -> bool:
        summary = summary or self.describe(name, args)
        if self.confirmer is None:
            log.warning("没有确认通道，拒绝执行有副作用的工具：%s", name)
            return False
        try:
            if isinstance(self.confirmer, str):
                return False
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
            return (f"执行命令：{args.get('command')}\n"
                    "（工作目录只是默认目录：命令可以读写本机任意文件，包括凭据）")
        if name == "send_wechat_message":
            return (f"发送微信给「{args.get('contact')}」：\n"
                    f"{_short(args.get('text'), 200)}")
        return f"{name} {args}"

    # ---- 路径安全 ------------------------------------------------------
    def resolve(self, raw: str) -> Path:
        base = self.workdir()
        text = str(raw or ".").strip().strip('"').strip("'")
        if text.startswith("\\\\?\\"):  # 长路径前缀会让后续比较失效，先规范化掉
            text = text[4:]
            if text.lower().startswith("unc\\"):
                text = "\\\\" + text[4:]
        self._reject_stream(text)
        self._reject_remote_path(text)
        candidate = Path(text).expanduser()
        if candidate.root and not candidate.drive:
            # \\foo / \foo 会覆盖掉工作目录前缀，落到当前盘根
            raise ToolError("不支持以反斜杠开头的根路径，请使用工作目录内的相对路径")
        if candidate.is_absolute() and candidate.drive and base.drive \
                and candidate.drive.lower() != base.drive.lower():
            # 先于 resolve() 拒绝：跨盘符可能是映射到远程的网络盘，
            # 一旦 resolve 就会发起 SMB 连接（可能泄露 NTLM 哈希或卡住）
            raise ToolError("只允许访问工作目录所在的磁盘")
        if not candidate.is_absolute():
            candidate = base / candidate
        try:
            resolved = candidate.resolve()
        except OSError as exc:
            raise ToolError(f"路径无法解析：{exc}") from exc
        if resolved != base and not resolved.is_relative_to(base):
            raise ToolError(f"路径超出允许范围（仅限 {base}）")
        return resolved

    @staticmethod
    def _reject_remote_path(text: str) -> None:
        """在触碰文件系统之前拒绝 UNC / 网络驱动器路径。

        `Path.resolve()` 对 `\\\\server\\share\\x` 会立刻发起 SMB 连接，哪怕后面
        的边界检查会拒绝它 —— 连接本身已经泄露了 NetNTLMv2 响应，还可能把
        工具线程卡住几十秒。
        """
        if text.startswith(("\\\\", "//")):
            raise ToolError("不支持 UNC/网络共享路径（会触发对外连接），请使用本机文件")
        prefix = text[:2]
        if (len(prefix) == 2 and prefix[1] == ":" and prefix[0].isalpha()
                and _kernel32 is not None):
            try:
                drive_type = _kernel32.GetDriveTypeW(f"{prefix}\\")
            except Exception:
                return
            if drive_type == _DRIVE_REMOTE:
                raise ToolError("不允许访问网络映射驱动器，请使用本机文件")

    @staticmethod
    def _reject_stream(text: str) -> None:
        """拒绝 NTFS 备用数据流写法（`文件:流`）。

        `resolve()` 会原样保留 `hosts:ads` 这种后缀，而 `.env:hidden` 的名字
        匹配不上凭据文件名规则，等于绕过整道文件名检查，所以这里统一拦掉。
        盘符后的 `X:` 除外，其余位置出现 `:` 一律拒绝。
        """
        rest = text[2:] if len(text) >= 2 and text[1] == ":" and text[0].isalpha() else text
        if ":" in rest:
            raise ToolError("不支持 NTFS 数据流路径（形如 文件:流），请改用普通文件路径")

    def _reject_sensitive(self, target: Path, check_content: bool = False) -> None:
        """应用自身数据、凭据类文件、疑似密钥内容都不允许交给模型。"""
        try:
            if target.is_relative_to(paths.app_data_dir()):
                raise ToolError("应用自身的数据目录（配置、消息、知识库）不开放给模型读取")
            if target.is_relative_to(paths.storage_root()):
                raise ToolError("应用的日志/图片目录不开放给模型读取")
        except OSError:
            pass

        if _SENSITIVE_NAME.match(target.name):
            raise ToolError("该文件属于凭据/密钥类文件，出于安全考虑不允许读取")

        lowered = [p.lower() for p in target.parts]
        for dirname in _SENSITIVE_DIRS:
            if dirname in lowered:
                raise ToolError(f"该文件位于 {dirname} 目录（通常存放凭据），不允许读取")
        parts = [p.lower() for p in target.parts]
        for parent, name in _SENSITIVE_PAIRS:
            if name in parts and parent in parts:
                raise ToolError(f"该文件位于 {parent} 配置目录（通常存放凭据），不允许读取")

        if not check_content or not target.is_file():
            return
        try:
            size = target.stat().st_size
            # 扫描范围必须覆盖所有可能被返回的字节：read_file 最多返回 MAX_READ_CHARS 个字符
            # （中文可能是字节数的三倍），所以 1 MB 以内的文件整份扫描；超过 1 MB 的
            # read_file 本来就会拒绝读取，不必再扫。
            if 0 < size <= MAX_FILE_BYTES:
                sample = target.read_bytes().decode("utf-8", "ignore")
                if looks_like_secret(sample):
                    raise ToolError("文件内容疑似包含密钥/令牌，已拒绝返回给模型")
        except OSError:
            return

    # ---- 只读工具 ------------------------------------------------------
    def _do_list_dir(self, args: dict) -> str:
        target = self.resolve(args.get("path", "."))
        # 列目录同样受凭据保护：.ssh / 应用数据目录这类整目录都不能给模型看，
        # 这里不扫内容（只列文件名），内容侧由 read_file 负责。
        self._reject_sensitive(target)
        if not target.exists():
            raise ToolError(f"目录不存在：{target}")
        if target.is_file():
            try:
                size = target.stat().st_size
            except OSError:
                size = -1
            return f"{target.name} 是文件（{size} 字节）"

        entries: list[str] = []
        truncated = False
        try:
            with os.scandir(target) as it:  # 边遍历边截断，不排序也不物化整个目录
                for item in it:
                    try:
                        if item.is_dir():
                            entries.append(f"[目录] {item.name}/")
                        else:
                            entries.append(f"{item.name}  ({item.stat().st_size} 字节)")
                    except OSError:
                        entries.append(item.name)
                    if len(entries) >= MAX_DIR_ENTRIES:
                        truncated = True
                        break
        except OSError as exc:
            raise ToolError(f"无法列出目录：{exc}") from exc
        if not entries:
            return f"{target} 是空目录"
        head = f"{target} 下共 {len(entries)} 项" + ("（已达显示上限，未排序）" if truncated else "") + "："
        return head + "\n" + "\n".join(entries)

    def _do_read_file(self, args: dict) -> str:
        target = self.resolve(args.get("path", ""))
        self._reject_sensitive(target, check_content=True)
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
        if _looks_binary(raw[:8192]):
            raise ToolError("这是二进制文件，无法作为文本读取")

        text = None
        for encoding in ("utf-8", "gbk"):  # 不再无条件试 utf-16：它几乎总能“解码成功”产出乱码
            try:
                text = raw.decode(encoding)
                break
            except (UnicodeDecodeError, LookupError):
                continue
        if text is None:
            raise ToolError("文件编码无法识别（既不是 UTF-8 也不是 GBK），无法作为文本读取")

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
        if not self.knowledge.enabled():
            raise ToolError("用户在技能设置里关闭了知识库")
        query = str(args.get("query") or "").strip()
        if not query:
            raise ToolError("检索关键词不能为空")
        try:
            limit = int(args.get("limit") or 5)
        except (TypeError, ValueError):
            limit = 5
        pid = None if self.config.section("tools").get("all_projects") else self.project_id
        hits = self.knowledge.search(query, limit=max(1, min(limit, 10)), project_id=pid)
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
        since = (clock.now() - timedelta(days=days)).isoformat(timespec="seconds")
        entries = [e for e in activity.read_activities(since=since)
                   if e.get("project") == self.project_id][-limit:]
        if not entries:
            return f"最近 {days} 天没有活动记录。"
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
        self._reject_sensitive(target)
        if target.is_dir():
            raise ToolError("目标是目录，无法写入")
        content = str(args.get("content") or "")
        mode = "overwrite" if str(args.get("mode") or "").lower() == "overwrite" else "append"
        if len(content.encode("utf-8", "ignore")) > MAX_FILE_BYTES:
            raise ToolError(f"内容过大（上限 {MAX_FILE_BYTES} 字节）")
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            if mode == "overwrite":
                # 原子写：先写同目录临时文件再替换，中途失败不会留下半截文件
                tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
                tmp.write_text(content, encoding="utf-8")
                os.replace(tmp, target)
            else:
                needs_break = target.exists() and target.stat().st_size > 0
                with open(target, "a", encoding="utf-8") as f:
                    if needs_break:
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
        proc = None
        try:
            with tempfile.TemporaryFile() as sink:
                # 输出直接落临时文件：一条 `dir /s C:\` 也不会把几百 MB 堆进内存
                proc = subprocess.Popen(
                    command, shell=True, cwd=str(self.workdir()),
                    stdout=sink, stderr=subprocess.STDOUT,
                )
                try:
                    code = proc.wait(timeout=COMMAND_TIMEOUT)
                except subprocess.TimeoutExpired:
                    _kill_process_tree(proc.pid)
                    activity.log_activity(
                        "system", "tool",
                        f"Agent 执行命令超时：{_short(redact_secrets(command), 80)}")
                    raise ToolError(f"命令执行超过 {COMMAND_TIMEOUT} 秒，已终止（含子进程）")
                sink.seek(0)
                raw = sink.read(MAX_OUTPUT_CHARS * 4 + 1024)
        except OSError as exc:
            if proc is not None and proc.poll() is None:
                _kill_process_tree(proc.pid)
            raise ToolError(f"命令无法执行：{exc}") from exc

        # 命令输出先脱敏再交给模型：`env`、`type config` 之类的命令会把密钥
        # 原样打出来，而这段文本会进入云端模型的上下文和活动日志。
        text = redact_secrets(_decode_command_output(raw))
        activity.log_activity(
            "system", "tool",
            f"Agent 执行命令（退出码 {code}）：{_short(redact_secrets(command), 80)}")
        if not text.strip():
            return f"退出码：{code}\n（没有输出）"
        if len(text) > MAX_OUTPUT_CHARS:
            text = text[:MAX_OUTPUT_CHARS] + "\n…（输出已截断）"
        return f"退出码：{code}\n输出：\n{text}"

    def _do_send_wechat_message(self, args: dict) -> str:
        contact = str(args.get("contact") or "").strip()
        text = str(args.get("text") or "")
        if not contact or not text:
            raise ToolError("联系人和内容都不能为空")
        if self.wechat is None:
            raise ToolError("微信服务不可用")
        try:
            self.wechat.send_message(contact, text)
        except RuntimeError as exc:
            raise ToolError(str(exc)) from exc
        activity.log_activity(
            "system", "tool",
            f"Agent 发送微信给 {contact}：{_short(redact_secrets(text), 80)}")
        return f"已发送给「{contact}」：{_short(text, 100)}"


def build_registry(config, knowledge=None, wechat=None, confirmer=None, *,
                   project_id="default", mcp_client=None) -> ToolRegistry:
    return ToolRegistry(config, knowledge=knowledge, wechat=wechat, confirmer=confirmer,
                        project_id=project_id, mcp_client=mcp_client)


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
