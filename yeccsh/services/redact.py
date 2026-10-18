"""密钥识别与脱敏：工具输出、活动日志、备份配置共用的模式。

两条独立防线：
1. `looks_like_secret(text)`：内容里是否出现真实密钥的「长相」。用于拒绝把文件
   内容返回给模型 —— 宁可误拒普通文本，也不要把密钥交给云端模型。
2. `redact_secrets(text)`：把识别到的密钥替换成 `***`。用于命令输出、工具活动
   日志等仍要保留其它信息的地方。
"""
from __future__ import annotations

import re

REDACTED = "***"

# 常见的令牌前缀（云厂商 / 代码托管 / 聊天机器人 / 包仓库）
_TOKEN_PATTERNS = (
    r"sk-[A-Za-z0-9_\-]{16,}",                    # OpenAI / Anthropic 风格
    r"sk_live_[A-Za-z0-9]{16,}",                  # Stripe
    r"rk_live_[A-Za-z0-9]{16,}",
    r"gh[pousr]_[A-Za-z0-9]{20,}",                # GitHub
    r"github_pat_[A-Za-z0-9_]{20,}",
    r"glpat-[A-Za-z0-9_\-]{20,}",                 # GitLab
    r"xox[baprs]-[A-Za-z0-9\-]{10,}",             # Slack
    r"AKIA[0-9A-Z]{16}",                          # AWS access key
    r"AIza[0-9A-Za-z_\-]{35}",                    # Google API key
    r"ya29\.[0-9A-Za-z_\-]{20,}",                 # Google OAuth
    r"GOCSPX-[0-9A-Za-z_\-]{20,}",                # Google OAuth client secret
    r"hvs\.[A-Za-z0-9_\-]{20,}",                  # HashiCorp Vault
    r"hv[sb]\.[A-Za-z0-9_\-]{20,}",
    r"npm_[A-Za-z0-9]{20,}",                      # npm
    r"pypi-[A-Za-z0-9_\-]{20,}",                  # PyPI
    r"SG\.[A-Za-z0-9_\-]{16,}\.[A-Za-z0-9_\-]{16,}",  # SendGrid
    r"dop_v1_[a-f0-9]{40,}",                      # DigitalOcean
    r"shpat_[a-f0-9]{32,}",                       # Shopify
    r"Bearer\s+[A-Za-z0-9._\-]{20,}",             # 通用 Bearer
)

# `password=...` / `client_secret: "..."` 这类赋值（不区分大小写）
_ASSIGNMENT = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|"
    r"secret[_-]?key|private[_-]?key|client[_-]?secret|oauth[_-]?token|"
    r"refresh[_-]?token|access[_-]?token|auth[_-]?token)\b"
    r"(\s*[:=]\s*)"
    r"(\"[^\"]{4,}\"|'[^']{4,}'|[^\s,;\"']{6,})",
)

# URL 里的用户名/密码（postgres://user:pass@host、https://user:token@host）
_URL_CREDENTIALS = re.compile(
    r"\b([a-z][a-z0-9+.\-]*://)([^/\s:@]+):([^/\s@]+)@", re.IGNORECASE
)

_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?"
    r"-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
# 只有头、没有尾（文件被截断）也要认出来
_PRIVATE_KEY_HEADER = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----", re.IGNORECASE)

_TOKEN_RE = re.compile("|".join(_TOKEN_PATTERNS), re.IGNORECASE)


def looks_like_secret(text: str) -> bool:
    """文本里是否出现密钥形态。用于决定「不把这份内容交给模型」。"""
    if not text:
        return False
    return bool(
        _TOKEN_RE.search(text)
        or _ASSIGNMENT.search(text)
        or _URL_CREDENTIALS.search(text)
        or _PRIVATE_KEY_HEADER.search(text)
    )


def redact_secrets(text: str) -> str:
    """把文本里的密钥替换成 `***`，保留其余可读内容。"""
    if not text:
        return text
    text = _PRIVATE_KEY.sub("[私钥已脱敏]", text)
    text = _PRIVATE_KEY_HEADER.sub("[私钥已脱敏]", text)
    text = _URL_CREDENTIALS.sub(r"\1***:***@", text)
    text = _TOKEN_RE.sub(REDACTED, text)
    text = _ASSIGNMENT.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", text)
    return text


def redact_url_credentials(url: str) -> str:
    """只处理 URL 里的凭据（备份配置里的代理地址用）。"""
    if not url:
        return url
    return _URL_CREDENTIALS.sub(r"\1***:***@", str(url))
