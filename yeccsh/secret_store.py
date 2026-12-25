"""密钥落盘保护：用 Windows DPAPI 加密，内存里一律是明文。

分工：
- `seal` / `unseal` 面向**字符串**，用于 config.json 里的 API Key、Telegram `api_hash`；
- `protect_bytes` / `unprotect_bytes` 面向**字节**，供 Telegram 登录凭据
  （telegram.session.enc）这类二进制文件使用，格式与旧版本完全一致。

盘上格式：
- `dpapi:<base64>`：当前 Windows 用户才能解开（DPAPI 绑定用户，换用户/换机器解不开）；
- `plain:<原文>`：系统没有 DPAPI（非 Windows / 缺 pywin32）时的退回格式，会告警一次；
- 不带前缀：历史版本留下的明文，`unseal` 原样返回，由调用方在下次保存时迁移。

`unseal` 遇到解不开的 `dpapi:` 密文会抛 `SecretError`，绝不静默返回空字符串 ——
否则调用方会把「密钥读不出来」误当成「没配置密钥」。
"""
from __future__ import annotations

import base64
import binascii
import logging

log = logging.getLogger(__name__)

DPAPI_PREFIX = "dpapi:"
PLAIN_PREFIX = "plain:"

# DPAPI 的 description 只用于调试可读性，不参与加解密
_DESCRIPTION = "yeccsh-secret"

# 旧版本 telegram.session.enc 里的明文标记（大写、字节级），新格式仍沿用
_LEGACY_PLAIN_BYTES = b"PLAIN:"

# 模块级标志：DPAPI 不可用只在第一次告警，避免每次保存都刷日志
_warned = False


class SecretError(Exception):
    """密文无法解开：格式损坏、DPAPI 不可用，或密文来自其它 Windows 用户/机器。"""


def require_protected(value: str | bytes) -> None:
    if (isinstance(value, bytes) and value.startswith(_LEGACY_PLAIN_BYTES)
            or isinstance(value, str) and value.startswith(PLAIN_PREFIX)):
        raise SecretError("Windows DPAPI 加密不可用，已阻止将凭据保存为明文。")


def protection_available() -> bool:
    return seal("yeccsh").startswith(DPAPI_PREFIX)


def _load_win32crypt():
    """返回 win32crypt 模块；不可用时返回 None（不在这里告警，便于统一只告警一次）。"""
    try:
        import win32crypt  # noqa: PLC0415 - 可选依赖，延迟导入
        return win32crypt
    except Exception:  # ImportError，或动态库加载失败
        return None


def _warn_fallback(reason: str) -> None:
    global _warned
    if _warned:
        return
    _warned = True
    log.warning("DPAPI 不可用（%s），敏感字段将以 plain: 前缀明文保存", reason)


# ---- 字节接口（Telegram 登录凭据） --------------------------------------
def protect_bytes(data: bytes, description: str = _DESCRIPTION) -> bytes:
    """用当前 Windows 用户的凭据加密字节；DPAPI 不可用时退回 `b"PLAIN:" + data`。"""
    module = _load_win32crypt()
    if module is not None:
        try:
            return module.CryptProtectData(
                data, description, None, None, None, 0
            )
        except Exception as exc:
            _warn_fallback(exc)
    else:
        _warn_fallback("找不到 win32crypt（缺少 pywin32 或非 Windows 系统）")
    return _LEGACY_PLAIN_BYTES + data


def unprotect_bytes(blob: bytes) -> bytes:
    """解开 DPAPI 密文；`PLAIN:` 前缀视为明文，其余解不开一律抛 SecretError。"""
    if blob.startswith(_LEGACY_PLAIN_BYTES):
        return blob[len(_LEGACY_PLAIN_BYTES):]
    module = _load_win32crypt()
    if module is None:
        raise SecretError("系统没有可用的 DPAPI（win32crypt），无法解开密文")
    try:
        _, data = module.CryptUnprotectData(blob, None, None, None, 0)
    except Exception as exc:
        raise SecretError(
            f"密文无法解开（损坏，或来自其它 Windows 用户/机器）：{exc}"
        ) from exc
    return data


# ---- 字符串接口（config.json 里的密钥字段） ------------------------------
def seal(text: str) -> str:
    """把明文加密成 `dpapi:<base64>`；空串保持空串。"""
    value = "" if text is None else str(text)
    if not value:
        return ""
    blob = protect_bytes(value.encode("utf-8"))
    if blob.startswith(_LEGACY_PLAIN_BYTES):
        return PLAIN_PREFIX + value
    return DPAPI_PREFIX + base64.b64encode(blob).decode("ascii")


def unseal(value: str) -> str:
    """解开 `dpapi:` / `plain:`；无前缀视为历史明文原样返回。"""
    text = "" if value is None else str(value)
    if not text:
        return ""
    if text.startswith(PLAIN_PREFIX):
        return text[len(PLAIN_PREFIX):]
    if not text.startswith(DPAPI_PREFIX):
        return text  # 历史版本直接写的明文
    payload = text[len(DPAPI_PREFIX):]
    try:
        blob = base64.b64decode(payload.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError, ValueError) as exc:
        raise SecretError(f"密文不是有效的 base64：{exc}") from exc
    return unprotect_bytes(blob).decode("utf-8", "ignore")


def is_sealed(value: str) -> bool:
    """是否已经带落盘格式前缀（`dpapi:` 或 `plain:`），即可以直接写盘。"""
    text = "" if value is None else str(value)
    return text.startswith(DPAPI_PREFIX) or text.startswith(PLAIN_PREFIX)


def needs_sealing(value: str) -> bool:
    """非空且还不是 `dpapi:` 密文 —— 历史明文，或 fallback 留下的 `plain:`。"""
    text = "" if value is None else str(value)
    return bool(text) and not text.startswith(DPAPI_PREFIX)
