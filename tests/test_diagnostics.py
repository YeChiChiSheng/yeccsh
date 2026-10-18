"""诊断包：环境信息、脱敏配置、脱敏日志、清单与失败清理。"""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

import yeccsh
import yeccsh.paths as paths
from yeccsh.services import diagnostics
from yeccsh.services.diagnostics import export_bundle
from yeccsh.services.messages import MessageStore

# 像真密钥的假值：脱敏正则要求 sk- 之后至少 16 位
FAKE_KEY = "sk-test-0123456789abcdef"
FAKE_LOG_SECRET = "sk-log-0123456789abcdef"


def _with_secrets(config) -> None:
    config.set("providers", [{
        "id": "abc", "name": "DeepSeek", "type": "openai",
        "base_url": "https://api.deepseek.com", "model": "deepseek-chat",
        "api_key": FAKE_KEY,
    }])
    config.update_section("telegram", api_id="123456", api_hash="abcdef0123456789",
                          phone="+8613800138000")
    config.save()


def _write_log(name: str, content: str) -> Path:
    path = paths.logs_dir() / name
    path.write_text(content, encoding="utf-8")
    return path


def _read(archive: Path, name: str) -> str:
    with zipfile.ZipFile(archive) as zf:
        return zf.read(name).decode("utf-8")


def test_export_bundle_contains_environment_config_manifest(config, tmp_path):
    _with_secrets(config)
    dest = tmp_path / "out" / "diag.zip"
    result = export_bundle(dest, config)

    assert result["path"] == str(dest)
    assert dest.exists()
    names = zipfile.ZipFile(dest).namelist()
    assert "environment.txt" in names
    assert "config.redacted.json" in names
    assert "manifest.txt" in names
    assert result["files"] == len(names)
    assert result["bytes"] == dest.stat().st_size

    env = _read(dest, "environment.txt")
    assert yeccsh.__version__ in env
    assert "Python 版本" in env
    assert "是否打包发行版" in env
    assert "依赖版本" in env


def test_config_has_no_plaintext_secrets(config, tmp_path):
    _with_secrets(config)
    dest = tmp_path / "diag.zip"
    export_bundle(dest, config)
    text = _read(dest, "config.redacted.json")

    assert FAKE_KEY not in text
    assert "abcdef0123456789" not in text
    assert "+8613800138000" not in text
    # 排障有用的字段还在
    payload = json.loads(text)
    assert payload["providers"][0]["model"] == "deepseek-chat"
    assert payload["providers"][0]["base_url"] == "https://api.deepseek.com"
    assert payload["providers"][0]["api_key"] == ""
    assert payload["telegram"]["api_hash"] == ""
    assert payload["telegram"]["phone"] == ""
    assert payload["telegram"]["api_id"] == "123456"   # api_id 不是机密
    assert payload["theme"] in ("dark", "light")


def test_config_values_are_redacted_by_text_pass(config, tmp_path):
    """配置里的自由文本也过一遍脱敏，且结果仍是合法 JSON。"""
    config.set("custom_note", "接口报错：api_key=abcdef123456 被拒绝")
    config.save()
    dest = tmp_path / "diag.zip"
    export_bundle(dest, config)
    text = _read(dest, "config.redacted.json")
    assert "abcdef123456" not in text
    assert json.loads(text)["custom_note"].startswith("接口报错")


def test_json_fallback_when_text_pass_breaks_json(config, tmp_path, monkeypatch):
    """整段脱敏万一吃掉引号，也要退回逐值脱敏，保证 JSON 仍可解析。"""
    real = diagnostics.redact_secrets
    monkeypatch.setattr(
        diagnostics, "redact_secrets",
        lambda text: real(text).replace('"theme"', "theme"),
    )
    dest = tmp_path / "diag.zip"
    export_bundle(dest, config)
    payload = json.loads(_read(dest, "config.redacted.json"))
    assert payload["theme"] in ("dark", "light")
    assert payload["providers"] == []


def test_logs_are_redacted_and_rotated_files_included(config, tmp_path):
    _write_log("yeccsh.log", f"2026-01-01 INFO 启动，key={FAKE_LOG_SECRET}\n")
    _write_log("yeccsh.log.1", f"2026-01-02 WARNING 旧日志 key {FAKE_LOG_SECRET}\n")
    dest = tmp_path / "diag.zip"
    export_bundle(dest, config)

    names = zipfile.ZipFile(dest).namelist()
    assert "logs/yeccsh.log" in names
    assert "logs/yeccsh.log.1" in names
    for name in ("logs/yeccsh.log", "logs/yeccsh.log.1"):
        text = _read(dest, name)
        assert FAKE_LOG_SECRET not in text
        assert "***" in text


def test_bundle_excludes_messages_knowledge_and_backups(config, tmp_path):
    MessageStore().append("s-diag", {"direction": "me", "content": "不能让诊断包带走的正文"})
    paths.knowledge_dir().joinpath("笔记.md").write_text("机密知识库内容", encoding="utf-8")
    paths.backups_dir().joinpath("yeccsh_backup_x.zip").write_bytes(b"zip")
    paths.media_dir().joinpath("screen.png").write_bytes(b"png")
    _write_log("yeccsh.log", "普通日志\n")

    dest = tmp_path / "diag.zip"
    export_bundle(dest, config)
    names = zipfile.ZipFile(dest).namelist()
    joined = "\n".join(names)
    assert "messages.jsonl" not in joined
    assert "knowledge/" not in joined
    assert "backups/" not in joined
    assert "images/" not in joined
    assert all(n.startswith(("logs/", "environment", "config.", "manifest")) for n in names)


def test_oversized_single_log_is_skipped_and_manifested(config, tmp_path, monkeypatch):
    assert diagnostics.MAX_LOG_BYTES == 5 * 1024 * 1024
    monkeypatch.setattr(diagnostics, "MAX_LOG_BYTES", 1024)
    big = _write_log("yeccsh.log", "x" * (8 * 1024))
    small = _write_log("yeccsh.log.1", "小日志\n")

    dest = tmp_path / "diag.zip"
    export_bundle(dest, config)
    names = zipfile.ZipFile(dest).namelist()
    assert "logs/yeccsh.log" not in names
    assert "logs/yeccsh.log.1" in names
    manifest = _read(dest, "manifest.txt")
    assert big.name in manifest
    assert "超过单文件上限" in manifest
    assert small.name in manifest


def test_default_limit_skips_real_6mb_log(config, tmp_path, monkeypatch):
    """不靠 monkeypatch 常量：真实生成 6 MB 日志，确认默认上限就够用。"""
    big = _write_log("yeccsh.log", "0" * (6 * 1024 * 1024))
    dest = tmp_path / "diag.zip"
    export_bundle(dest, config)
    assert "logs/yeccsh.log" not in zipfile.ZipFile(dest).namelist()
    assert big.name in _read(dest, "manifest.txt")


def test_unwritable_target_raises_and_leaves_nothing(config, tmp_path):
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("我是文件不是目录", encoding="utf-8")
    dest = blocker / "diag.zip"

    with pytest.raises(OSError):
        export_bundle(dest, config)
    assert not dest.exists()
    assert not list(tmp_path.glob("**/*.part"))


def test_write_failure_cleans_partial_file(config, tmp_path, monkeypatch):
    dest = tmp_path / "diag.zip"

    def boom(self, name, data, *args, **kwargs):
        raise OSError("磁盘满了")

    monkeypatch.setattr(zipfile.ZipFile, "writestr", boom)
    with pytest.raises(OSError):
        export_bundle(dest, config)
    assert not dest.exists()
    assert not list(tmp_path.glob("*.part")), "失败后不应残留 .part 半成品"
    assert not list(tmp_path.glob(".yeccsh_diag_*")), "探测文件也要清掉"


def test_binary_log_is_skipped_not_corrupted(config, tmp_path):
    (paths.logs_dir() / "yeccsh.log.2").write_bytes(b"\xff\xfe\x00\x01binary")
    _write_log("yeccsh.log", "正常日志\n")
    dest = tmp_path / "diag.zip"
    export_bundle(dest, config)
    names = zipfile.ZipFile(dest).namelist()
    assert "logs/yeccsh.log.2" not in names
    assert "不是 UTF-8" in _read(dest, "manifest.txt")


def test_export_uses_given_logs_dir(config, tmp_path):
    other = tmp_path / "other_logs"
    other.mkdir()
    (other / "yeccsh.log").write_text(f"key={FAKE_LOG_SECRET}\n", encoding="utf-8")
    _write_log("yeccsh.log", "不该被打包的默认目录日志\n")
    dest = tmp_path / "diag.zip"
    export_bundle(dest, config, logs_dir=other)
    text = _read(dest, "logs/yeccsh.log")
    assert FAKE_LOG_SECRET not in text
    assert "不该被打包" not in text


def test_settings_data_page_button_exports_bundle(config, tmp_path, monkeypatch, qtbot):
    """按钮 → 选路径 → 生成 zip → 弹提示，整条 UI 链路走一遍。"""
    from PySide6.QtWidgets import QFileDialog, QMessageBox

    from yeccsh.services.backup import BackupService
    from yeccsh.ui.settings_dialog import DataPage

    _write_log("yeccsh.log", f"key={FAKE_LOG_SECRET}\n")
    dest = tmp_path / "from_ui.zip"
    monkeypatch.setattr(QFileDialog, "getSaveFileName",
                        lambda *a, **k: (str(dest), "Zip 压缩包 (*.zip)"))
    shown: dict[str, str] = {}

    def fake_info(parent, title, text, *args, **kwargs):
        shown["title"] = title
        shown["text"] = text

    monkeypatch.setattr(QMessageBox, "information", fake_info)

    page = DataPage(config, BackupService(config))
    qtbot.addWidget(page)
    page.diagnostics_btn.click()

    assert dest.exists()
    assert "诊断包" in shown["title"]
    assert str(dest) in shown["text"]
    names = zipfile.ZipFile(dest).namelist()
    assert "environment.txt" in names and "config.redacted.json" in names
    assert FAKE_LOG_SECRET not in _read(dest, "logs/yeccsh.log")

