"""本地消息分析：只用**本地**模型对消息做摘要与要点提取。

隐私前提（硬性检查，不是提示）：
- 只接受「本机或局域网」的模型服务（localhost / 127.0.0.1 / 10.x / 172.16-31.x / 192.168.x）；
  这些必须是 IP 字面量，域名一律拒绝（不做 DNS 解析，避免 10.evil.com 这类绕过）；
- 云端 provider（如 api.deepseek.com）会被直接拒绝执行 —— 消息内容不会离开本机。

失败不影响主流程：模型不可用、超时或输出无法解析时返回 None，只记日志。
"""
from __future__ import annotations

import ipaddress
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from .. import paths
from . import activity
from .clock import clock
from .models import build_provider

log = logging.getLogger(__name__)

# 非 IP 字面量里唯一允许的主机名（精确匹配，大小写不敏感）
_LOCAL_HOSTS = ("localhost",)
# IPv6 只允许这几类地址。不能用 is_private：Python 把 6to4（2002::/16）
# 和 Teredo（2001::/32）也算作 private，但它们可以路由到公网。
_ULA_V6 = ipaddress.ip_network("fc00::/7")
# 输入给模型的默认上限，避免一次把几个月聊天记录塞进去
DEFAULT_MAX_MESSAGES = 200
DEFAULT_MAX_CHARS = 12000

# 这些词表示「本节没有内容」
_EMPTY_WORDS = {"无", "（无）", "(无)", "没有", "暂无", "n/a", "N/A", "无。", "-"}

_SYSTEM_PROMPT = (
    "你是一个只在本机运行的助理。用户会给你一段聊天记录，"
    "请用简体中文总结，不要编造记录里没有的信息。\n"
    "严格按下面的格式输出，不要添加其它内容：\n"
    "摘要：<一句话>\n"
    "要点：\n- <要点一>\n- <要点二>\n"
    "待办：\n- <需要用户跟进的事项，没有就写「无」>"
)

# 分节标记：摘要/总结、要点/重点、待办/待跟进/需要跟进
_SECTION_RE = re.compile(r"(摘要|总结|要点|重点|待办|待跟进|需要跟进)\s*[：:]")
_SECTION_KIND = {
    "摘要": "summary", "总结": "summary",
    "要点": "bullets", "重点": "bullets",
    "待办": "todos", "待跟进": "todos", "需要跟进": "todos",
}
_BULLET_RE = re.compile(r"^\s*(?:[-*·•]|\d+[.、)])\s*")


class LocalModelError(Exception):
    """本地模型不可用或不允许使用。"""


def _as_ip(host: str):
    """把 host 解析成 ipaddress 对象；不是 IP 字面量时返回 None。

    IPv4-mapped IPv6（::ffff:127.0.0.1）先取内嵌的 IPv4，否则会被当成公网 IPv6。
    """
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None
    mapped = getattr(ip, "ipv4_mapped", None)
    return mapped or ip


def is_local_address(url: str) -> bool:
    """地址是否指向本机或局域网。云端域名一律返回 False。

    只认 IP 字面量与 localhost，**不做 DNS 解析**：像 10.evil.com 这种
    「前缀看起来像内网、实际解析到公网」的域名必须拒绝，否则消息会被带出本机。
    """
    try:
        host = (urlparse(str(url or "")).hostname or "").strip().lower()
    except ValueError:
        # 畸形地址（如 http://[::1].evil.com）按不可信处理
        return False
    if not host:
        return False
    ip = _as_ip(host)
    if ip is None:
        # 非 IP 字面量：只有 localhost 算本地（精确匹配，不接受 127.0.0.1.evil.com 之类）
        return host in _LOCAL_HOSTS
    if isinstance(ip, ipaddress.IPv6Address):
        # 只认回环 / 链路本地 / 未指定 / ULA。
        # 6to4、Teredo、NAT64 等地址 is_private 可能为真，但实际能出公网。
        return (ip.is_loopback or ip.is_link_local or ip.is_unspecified
                or ip in _ULA_V6)
    return (ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_unspecified)


def pick_local_provider(config) -> dict | None:
    """选出一个本地 provider：优先设置里指定的，否则第一个地址在本地/局域网的。"""
    providers = config.get("providers") or []
    wanted = str(config.section("analysis").get("provider_id") or "")
    if wanted:
        for p in providers:
            if p.get("id") == wanted:
                if not is_local_address(p.get("base_url") or ""):
                    raise LocalModelError(
                        f"指定的分析模型不是本地地址（{p.get('base_url')}），已拒绝把消息发给它"
                    )
                return p
        raise LocalModelError("设置里指定的分析模型已经不存在了，请重新选择")
    for p in providers:
        if is_local_address(p.get("base_url") or ""):
            return p
    return None


@dataclass
class AnalysisResult:
    title: str
    summary: str = ""
    bullets: list[str] = field(default_factory=list)
    todos: list[str] = field(default_factory=list)
    raw: str = ""
    model: str = ""
    message_count: int = 0
    created_at: str = ""

    def to_markdown(self, footer: str = "") -> str:
        lines = [f"# {self.title}", ""]
        if self.created_at:
            lines.append(f"> 生成时间：{self.created_at}　·　模型：{self.model or '未知'}"
                         f"　·　消息 {self.message_count} 条")
            lines.append("")
        if self.summary:
            lines += [f"**摘要**：{self.summary}", ""]
        if self.bullets:
            lines.append("**要点**")
            lines += [f"- {b}" for b in self.bullets]
            lines.append("")
        if self.todos:
            lines.append("**待办**")
            lines += [f"- {t}" for t in self.todos]
            lines.append("")
        if footer:
            lines += ["---", footer, ""]
        return "\n".join(lines)


def build_prompt(records: list[dict], max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """把消息记录拼成提示词（从最新往前取，保证看到的是最近的内容）。"""
    lines: list[str] = []
    total = 0
    for record in reversed(records):
        content = (record.get("content") or "").strip()
        if not content:
            continue
        who = record.get("sender") or record.get("name") or ""
        direction = record.get("direction")
        if direction == "me":
            who = "我"
        elif direction == "assistant":
            who = "助手"
        elif direction == "out":
            who = f"我→{who or '对方'}"
        elif not who:
            who = "对方"
        ts = (record.get("ts") or "")[5:16].replace("T", " ")
        line = f"[{ts}] {who}: {content}"
        if total + len(line) > max_chars:
            break
        lines.append(line)
        total += len(line)
    lines.reverse()
    return "\n".join(lines)


def _clean_items(body: str) -> list[str]:
    items: list[str] = []
    for raw_line in (body or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        line = _BULLET_RE.sub("", line).strip()
        line = line.strip("。 ").strip() if line in _EMPTY_WORDS else line
        if not line or line in _EMPTY_WORDS:
            continue
        items.append(line)
    return items


def parse_reply(text: str) -> tuple[str, list[str], list[str]]:
    """解析模型输出：摘要 / 要点 / 待办。

    按标记切分而不是按行：模型常把「摘要：… 要点：- 甲」写在同一行。
    完全不符合格式时也不丢内容（正文会被当作要点）。
    """
    text = (text or "").strip()
    if not text:
        return "", [], []

    matches = list(_SECTION_RE.finditer(text))
    if not matches:
        items = _clean_items(text)
        if not items:
            return "", [], []
        return items[0], items[1:9] if len(items) > 1 else items[:8], []

    sections: dict[str, list[str]] = {"summary": [], "bullets": [], "todos": []}
    for index, match in enumerate(matches):
        kind = _SECTION_KIND.get(match.group(1))
        if kind is None:
            continue
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        sections[kind].extend(_clean_items(text[start:end]))

    summary = sections["summary"][0] if sections["summary"] else ""
    bullets = sections["bullets"][:10]
    todos = sections["todos"][:10]

    if not summary and bullets:
        summary = bullets.pop(0)
    if not summary and todos:
        summary = todos.pop(0)
    if not bullets and not todos and not summary:
        # 标记存在但没有可用内容：整段当要点
        bullets = _clean_items(text)[:8]
    return summary, bullets, todos


class MessageAnalyzer:
    def __init__(self, config, messages=None):
        self.config = config
        self.messages = messages

    # ---- 状态 ----------------------------------------------------------
    def section(self) -> dict:
        return self.config.section("analysis")

    def enabled(self) -> bool:
        return bool(self.section().get("enabled", True))

    def available(self) -> tuple[bool, str]:
        """返回 (能否分析, 说明)。"""
        if not self.enabled():
            return False, "本地消息分析已关闭"
        try:
            cfg = pick_local_provider(self.config)
        except LocalModelError as exc:
            return False, str(exc)
        if cfg is None:
            return False, ("还没有配置本地模型（设置 → 模型设置 里加一个 Ollama "
                           "或本地 OpenAI 兼容接口）")
        name = cfg.get("name") or cfg.get("model") or "本地模型"
        return True, f"将使用本地模型「{name}」（{cfg.get('base_url')}）"

    def provider(self):
        """按配置构造本地 provider；任何非本地地址都拒绝。"""
        cfg = pick_local_provider(self.config)
        if cfg is None:
            raise LocalModelError("没有可用的本地模型")
        return build_provider(cfg), cfg

    def max_messages(self) -> int:
        try:
            raw = self.section().get("max_messages", DEFAULT_MAX_MESSAGES)
            return max(10, min(2000, int(raw)))
        except (TypeError, ValueError):
            return DEFAULT_MAX_MESSAGES

    def max_chars(self) -> int:
        try:
            raw = self.section().get("max_chars", DEFAULT_MAX_CHARS)
            return max(1000, min(60000, int(raw)))
        except (TypeError, ValueError):
            return DEFAULT_MAX_CHARS

    # ---- 分析 ----------------------------------------------------------
    def analyze_records(self, records: list[dict], title: str) -> AnalysisResult:
        """对一批消息做本地摘要。失败抛 LocalModelError / ProviderError。"""
        trimmed = [r for r in records if (r.get("content") or "").strip()]
        if not trimmed:
            raise LocalModelError("没有可分析的消息内容")
        trimmed = trimmed[-self.max_messages():]
        prompt = build_prompt(trimmed, self.max_chars())
        if not prompt.strip():
            raise LocalModelError("消息内容为空，没什么可分析的")

        provider, cfg = self.provider()
        messages = [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": f"以下是聊天记录，请总结：\n\n{prompt}"},
        ]
        log.info("开始本地分析：%s（%d 条消息，模型 %s）",
                 title, len(trimmed), cfg.get("name") or cfg.get("model"))
        reply = provider.chat(messages)
        if not (reply or "").strip():
            raise LocalModelError("本地模型返回了空内容")

        summary, bullets, todos = parse_reply(reply)
        return AnalysisResult(
            title=title, summary=summary, bullets=bullets, todos=todos,
            raw=reply, model=cfg.get("name") or cfg.get("model") or "",
            message_count=len(trimmed),
            created_at=clock.now().isoformat(timespec="seconds"),
        )

    def analyze_session(self, session_id: str, title: str) -> AnalysisResult:
        if self.messages is None:
            raise LocalModelError("消息服务不可用")
        return self.analyze_records(self.messages.load(session_id), title)

    def analyze_today(self) -> AnalysisResult:
        """分析今天的全部消息。"""
        if self.messages is None:
            raise LocalModelError("消息服务不可用")
        since = clock.now().replace(hour=0, minute=0, second=0,
                                   microsecond=0).isoformat(timespec="seconds")
        records = [r for r in self.messages.all_records() if (r.get("ts") or "") >= since]
        return self.analyze_records(records, f"今日消息摘要 · {clock.now():%Y-%m-%d}")

    # ---- 落盘 ----------------------------------------------------------
    def save(self, result: AnalysisResult, project_id: str = "system") -> Path:
        out_dir = paths.analysis_dir()
        safe_title = re.sub(r"[\\/:*?\"<>|]", "_", result.title)[:60].strip() or "分析"
        stamp = clock.now().strftime("%Y-%m-%d_%H%M%S")
        out = out_dir / f"{stamp}_{safe_title}.md"
        footer = "> 本摘要由本机运行的模型生成，消息内容没有发送到云端。"
        out.write_text(result.to_markdown(footer), encoding="utf-8")
        activity.log_activity(
            project_id, "analysis",
            f"本地模型分析：{result.title}（{result.message_count} 条消息，模型 {result.model}）",
        )
        log.info("本地分析已保存：%s", out)
        return out
