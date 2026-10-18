"""密钥落盘保护：DPAPI 封装、格式兼容、失败处理。"""
from __future__ import annotations

import base64
import sys

import pytest

from yeccsh import secret_store


@pytest.fixture(autouse=True)
def reset_warning_flag(monkeypatch):
    """「只告警一次」的标志是模块级的：每个用例都从没告警过的状态开始。"""
    monkeypatch.setattr(secret_store, "_warned", False)


# ---------------- 字符串接口 ----------------
def test_roundtrip():
    sealed = secret_store.seal("sk-abcdef")
    assert sealed.startswith(("dpapi:", "plain:"))
    assert secret_store.is_sealed(sealed) is True
    assert secret_store.unseal(sealed) == "sk-abcdef"


def test_seal_hides_plaintext_when_dpapi_available():
    if secret_store._load_win32crypt() is None:
        pytest.skip("当前环境没有 DPAPI")
    sealed = secret_store.seal("sk-abcdef")
    assert sealed.startswith("dpapi:"), sealed
    assert "sk-abcdef" not in sealed
    assert secret_store.needs_sealing(sealed) is False, "已是密文，不需要再迁移"


def test_plain_prefix_is_accepted():
    """DPAPI 不可用时写下的 plain: 值必须能读回明文。"""
    assert secret_store.unseal("plain:sk-plain") == "sk-plain"
    assert secret_store.is_sealed("plain:sk-plain") is True
    # 不是 dpapi: 就算「还可以再加密一次」（DPAPI 装上后会自动升级）
    assert secret_store.needs_sealing("plain:sk-plain") is True


def test_legacy_plaintext_without_prefix_is_returned_as_is():
    assert secret_store.unseal("sk-legacy") == "sk-legacy"
    assert secret_store.is_sealed("sk-legacy") is False
    assert secret_store.needs_sealing("sk-legacy") is True


@pytest.mark.parametrize("value", [
    "dpapi:这不是base64",
    "dpapi:" + base64.b64encode(b"garbage-not-ciphertext").decode("ascii"),
    "dpapi:",
])
def test_corrupt_ciphertext_raises(value):
    """解不开必须抛错，不能静默返回空（否则会被当成「没配置密钥」）。"""
    with pytest.raises(secret_store.SecretError):
        secret_store.unseal(value)


def test_empty_values():
    assert secret_store.seal("") == ""
    assert secret_store.unseal("") == ""
    assert secret_store.is_sealed("") is False
    assert secret_store.needs_sealing("") is False


@pytest.mark.parametrize("value,expected", [
    ("", False),
    ("sk-a", True),
    ("plain:sk-a", True),
    ("dpapi:QUJD", False),
])
def test_needs_sealing(value, expected):
    assert secret_store.needs_sealing(value) is expected


# ---------------- DPAPI 缺失时的退回 ----------------
def test_missing_win32crypt_falls_back_to_plain_once(monkeypatch, caplog):
    monkeypatch.setattr(secret_store, "_load_win32crypt", lambda: None)

    with caplog.at_level("WARNING", logger="yeccsh.secret_store"):
        assert secret_store.seal("sk-fallback") == "plain:sk-fallback"
        assert secret_store.seal("sk-second") == "plain:sk-second"

    assert caplog.text.count("DPAPI 不可用") == 1, "只应告警一次"
    assert secret_store._warned is True
    assert secret_store.unseal("plain:sk-fallback") == "sk-fallback"


def test_import_failure_of_win32crypt_is_tolerated(monkeypatch, caplog):
    """真实链路：sys.modules 里把 win32crypt 置 None，import 会失败。"""
    monkeypatch.setitem(sys.modules, "win32crypt", None)

    with caplog.at_level("WARNING", logger="yeccsh.secret_store"):
        assert secret_store.seal("sk-no-dpapi") == "plain:sk-no-dpapi"

    assert "DPAPI 不可用" in caplog.text
    with pytest.raises(secret_store.SecretError):
        secret_store.unseal("dpapi:AAAA")


# ---------------- 字节接口（Telegram 登录凭据） ----------------
def test_byte_roundtrip():
    blob = secret_store.protect_bytes("登录凭据".encode("utf-8"))
    assert isinstance(blob, bytes)
    assert secret_store.unprotect_bytes(blob) == "登录凭据".encode("utf-8")


def test_legacy_plain_bytes_are_accepted():
    """旧版 telegram.session.enc 的明文标记是大写的 PLAIN:。"""
    assert secret_store.unprotect_bytes(b"PLAIN:session-token") == b"session-token"


def test_protect_bytes_falls_back_without_dpapi(monkeypatch):
    monkeypatch.setattr(secret_store, "_load_win32crypt", lambda: None)
    assert secret_store.protect_bytes(b"abc") == b"PLAIN:abc"
    assert secret_store.unprotect_bytes(b"PLAIN:abc") == b"abc"


def test_unprotect_rejects_garbage():
    with pytest.raises(secret_store.SecretError):
        secret_store.unprotect_bytes(b"\x00\x01 not-a-valid-ciphertext")
