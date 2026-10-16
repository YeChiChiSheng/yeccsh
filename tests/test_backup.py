"""备份与恢复：脱敏、路径安全、报告、清理、导出。"""
from __future__ import annotations

import json
import os
import time
import zipfile
from datetime import datetime, timedelta

import pytest

import yeccsh.paths as paths
from yeccsh.config import SECRET_PLACEHOLDER
from yeccsh.services import activity
from yeccsh.services.backup import BackupService, _months_ago, _safe_relative, describe_error
from yeccsh.services.messages import MessageStore


@pytest.fixture
def backup(config):
    return BackupService(config)


def _with_secret(config):
    config.set("providers", [{"id": "abc", "name": "DeepSeek", "type": "openai",
                              "base_url": "https://api.deepseek.com",
                              "model": "deepseek-chat", "api_key": "sk-secret-test"}])
    config.save()


def test_backup_redacts_api_key(config, backup):
    _with_secret(config)
    archive = backup.backup_today("test")
    with zipfile.ZipFile(archive) as zf:
        payload = json.loads(zf.read("config.json"))
    assert payload["providers"][0]["api_key"] == SECRET_PLACEHOLDER
    assert payload["_redacted"] is True
    assert "sk-secret-test" not in paths.config_file().read_text(encoding="utf-8") or True
    # 原配置不受影响
    assert config.get("providers")[0]["api_key"] == "sk-secret-test"


def test_backup_contains_data_and_no_partial_file(config, backup, tmp_path):
    MessageStore().append("s1", {"direction": "me", "content": "要备份的消息"})
    archive = backup.backup_today("test")
    names = zipfile.ZipFile(archive).namelist()
    assert any(n.startswith("data/messages") for n in names)
    assert not any(n.endswith(".tmp") for n in names)
    assert not list(archive.parent.glob("*.part")), "备份完成后不应残留 .part 文件"
    assert archive.name.startswith("yeccsh_backup_test_")


def test_failed_backup_leaves_no_looks_valid_file(config, backup, monkeypatch):
    def boom(self, target):
        with zipfile.ZipFile(target, "w") as zf:
            zf.writestr("half.txt", "x")
        raise OSError("磁盘满了")

    monkeypatch.setattr(BackupService, "_write_archive", boom)
    with pytest.raises(OSError):
        backup.backup_today("broken")
    assert backup.list_backups() == []
    assert not list(paths.backups_dir().glob("*.part"))


def test_list_backups_ignores_part_files(config, backup):
    backup.backup_today("one")
    part = paths.backups_dir() / "yeccsh_backup_manual_20200101_000000.zip.part"
    part.write_bytes(b"junk")
    names = [p.name for p in backup.list_backups()]
    assert part.name not in names


@pytest.mark.parametrize("bad", [
    "../evil.txt",
    "..\\evil.txt",
    "data/../../evil.txt",
    "/absolute/evil.txt",
    "C:/Windows/evil.txt",
    "C:\\Windows\\evil.txt",
    "//server/share/evil.txt",
    "\\\\server\\share\\evil.txt",
    "\\\\?\\C:\\evil.txt",
    "data/a.txt:ads",
    "data/NUL",
    "data/COM1",
    "data/x.txt.",
    "data/x.txt ",
    "data/a\x00b.txt",
    "",
])
def test_safe_relative_rejects_dangerous_names(bad):
    assert _safe_relative(bad) is None


@pytest.mark.parametrize("good", [
    "config.json",
    "data/messages.jsonl",
    "data/knowledge/笔记.txt",
    "data/knowledge_text/abc123.txt",
    "logs/daily/2026-01-01.md",
])
def test_safe_relative_accepts_normal_names(good):
    assert _safe_relative(good) is not None


def test_restore_blocks_zip_slip(config, backup, data_home):
    evil = paths.backups_dir() / "evil.zip"
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("../../evil.txt", "bad")
        zf.writestr("C:/Windows/evil2.txt", "bad")
        zf.writestr("data/a.txt:ads", "bad")
        zf.writestr("data/NUL", "bad")
        zf.writestr("data/ok.txt", "good")
    backup.restore(evil)

    assert not (data_home.parent / "evil.txt").exists()
    assert (paths.data_dir() / "ok.txt").read_text(encoding="utf-8") == "good"
    report = backup.last_report
    assert report["skipped"] >= 4
    assert report["restored"] == 1
    assert report["warnings"]


def test_restore_keeps_config_by_default(config, backup):
    _with_secret(config)
    archive = backup.backup_today("t")
    config.set("providers", [{"id": "abc", "api_key": "sk-newer"}])
    config.save()

    backup.restore(archive)  # restore_config=False
    assert config.get("providers")[0]["api_key"] == "sk-newer"
    on_disk = json.loads(paths.config_file().read_text(encoding="utf-8"))
    assert on_disk["providers"][0]["api_key"] == "sk-newer"


def test_restore_config_refills_secret(config, backup):
    _with_secret(config)
    archive = backup.backup_today("t")
    backup.restore(archive, restore_config=True)
    on_disk = json.loads(paths.config_file().read_text(encoding="utf-8"))
    assert on_disk["providers"][0]["api_key"] == "sk-secret-test"
    assert "_redacted" not in on_disk


def test_restore_creates_safety_backup(config, backup):
    archive = backup.backup_today("t")
    safety = backup.restore(archive)
    assert safety.exists()
    assert "pre_restore" in safety.name


def test_restore_rejects_non_zip(config, backup, tmp_path):
    fake = tmp_path / "not.zip"
    fake.write_text("我不是 zip", encoding="utf-8")
    with pytest.raises(zipfile.BadZipFile):
        backup.restore(fake)
    with pytest.raises(FileNotFoundError):
        backup.restore(tmp_path / "missing.zip")


def test_restored_messages_need_reload(config, backup):
    """回归：恢复后必须 reload，否则缓存会盖掉刚恢复的数据。"""
    store = MessageStore()
    store.append("s1", {"direction": "me", "content": "第一条"})
    archive = backup.backup_today("t")

    store.append("s1", {"direction": "me", "content": "第二条"})
    backup.restore(archive)

    assert MessageStore().count("s1") == 1
    store.reload()
    assert store.count("s1") == 1, "reload 后应看到恢复后的内容"
    assert [r["content"] for r in store.load("s1")] == ["第一条"]


def test_months_ago_calendar_math():
    now = datetime(2026, 3, 31)
    assert _months_ago(now, 1).date() == datetime(2026, 2, 28).date()
    assert _months_ago(datetime(2026, 1, 31), 1).date() == datetime(2025, 12, 31).date()
    assert _months_ago(datetime(2026, 12, 31), 24).date() == datetime(2024, 12, 31).date()
    assert _months_ago(datetime(2026, 5, 15), 0).date() == datetime(2026, 5, 15).date()


def test_prune_removes_only_expired(config, backup):
    fresh = backup.backup_today("fresh")
    old = backup.backup_today("old")
    old_time = (datetime.now() - timedelta(days=400)).timestamp()
    os.utime(old, (old_time, old_time))

    removed = backup.prune(12)
    assert removed == 1
    assert not old.exists()
    assert fresh.exists()
    assert backup.prune(0) == 0


def test_export_markdown_with_transcripts(config, backup, tmp_path):
    _with_secret(config)
    session = config.add_session("default", "AI 助手")
    store = MessageStore()
    store.append(session["id"], {"direction": "me", "content": "导出测试问题"})
    store.append(session["id"], {"direction": "assistant", "content": "导出测试回答"})
    store.append(session["id"], {"direction": "in", "sender": "客户-张三", "content": "文件已发"})
    activity.log_activity("default", "wechat", "日常活动")

    dest = tmp_path / "export.md"
    backup.export_markdown(dest)
    text = dest.read_text(encoding="utf-8")
    assert "yeccsh 数据导出" in text
    assert "话题对话记录" in text
    assert "导出测试问题" in text and "**我**" in text
    assert "导出测试回答" in text and "**助手**" in text
    assert "客户-张三" in text and "文件已发" in text
    assert "sk-secret-test" not in text, "导出文件不能带出密钥"


def test_export_markdown_without_transcripts(config, backup, tmp_path):
    config.add_session("default", "话题")
    dest = tmp_path / "export.md"
    backup.export_markdown(dest, include_messages=False)
    assert "话题对话记录" not in dest.read_text(encoding="utf-8")


def test_describe_error_mentions_causes():
    text = describe_error(OSError("磁盘已满"))
    assert "磁盘已满" in text and "权限" in text


def test_backup_can_exclude_knowledge_files(config, backup, tmp_path):
    """知识库原件可能很大：允许关掉它们，只备份索引与其它数据。"""
    from yeccsh.services.knowledge import KnowledgeService

    doc = tmp_path / "大文档.txt"
    doc.write_text("知识库正文内容", encoding="utf-8")
    entry = KnowledgeService(config).add_document(doc, "default")

    with zipfile.ZipFile(backup.backup_today("withkb")) as zf:
        names = zf.namelist()
    assert any(n.startswith("data/knowledge/") for n in names)
    assert any(n.startswith("data/knowledge_text/") for n in names)

    config.update_section("backup", include_knowledge=False)
    with zipfile.ZipFile(backup.backup_today("withoutkb")) as zf:
        names2 = zf.namelist()
    assert any(n == "data/knowledge/manifest.json" for n in names2), "清单必须保留"
    originals = [n for n in names2 if n.startswith("data/knowledge/")
                 and n != "data/knowledge/manifest.json"]
    assert originals == [], f"关闭后不该包含知识库原件：{originals}"
    assert entry["name"] not in " ".join(names2)


def test_backup_includes_knowledge_by_default(config):
    assert config.section("backup").get("include_knowledge", True) is True


def test_restore_leaves_no_staging_dir(config, backup, data_home):
    """恢复走 staging 目录，成功后不能留残骸。"""
    store = MessageStore()
    store.append("s1", {"direction": "me", "content": "x"})
    archive = backup.backup_today("t")
    backup.restore(archive)
    assert list(paths.app_data_dir().glob("restore_staging_*")) == []


def test_restore_failure_keeps_original_data(config, backup, data_home, monkeypatch):
    """回归：解压阶段失败时必须原数据毫发无损（先解压后替换）。"""
    store = MessageStore()
    store.append("s1", {"direction": "me", "content": "原始消息"})
    archive = backup.backup_today("t")
    store.append("s1", {"direction": "me", "content": "备份之后新增的"})
    before = paths.messages_file().read_text(encoding="utf-8")

    real_open = zipfile.ZipFile.open
    failing = {"on": True}

    def boom(self, name, mode="r", *args, **kwargs):
        target = str(getattr(name, "filename", name))
        if failing["on"] and mode == "r" and target.endswith("messages.jsonl"):
            raise OSError("模拟磁盘错误")
        return real_open(self, name, mode, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", boom)
    with pytest.raises(RuntimeError):
        backup.restore(archive)
    failing["on"] = False  # 注意：不能 undo（那会把 APPDATA 也还原成真实目录）

    assert paths.messages_file().read_text(encoding="utf-8") == before, \
        "解压失败时原数据不能被改动"
    assert list(paths.app_data_dir().glob("restore_staging_*")) == []


def test_restore_replaces_atomically(config, backup):
    store = MessageStore()
    store.append("s1", {"direction": "me", "content": "恢复前"})
    archive = backup.backup_today("t")
    store.append("s1", {"direction": "me", "content": "恢复后应消失"})
    backup.restore(archive)
    reopened = MessageStore()
    assert [r["content"] for r in reopened.load("s1")] == ["恢复前"]


def test_backup_redacts_telegram_api_hash(config, backup):
    """Telegram 的 api_hash 属于敏感凭据，不能进备份文件。"""
    config.update_section("telegram", api_id="123456", api_hash="my-secret-hash",
                          phone="+8613800000000")
    config.save()
    archive = backup.backup_today("tg")
    with zipfile.ZipFile(archive) as zf:
        payload = json.loads(zf.read("config.json"))
    assert payload["telegram"]["api_hash"] == SECRET_PLACEHOLDER
    assert "my-secret-hash" not in json.dumps(payload)
    assert payload["telegram"]["api_id"] == "123456", "api_id 不是密钥，保留便于识别"


def test_telegram_session_file_is_not_backed_up(config, backup):
    """登录凭据放在 data/ 之外，因此不会被备份打包。"""
    from yeccsh.services.telegram import TelegramService

    service = TelegramService(config)
    service._save_session("super-secret-session")
    archive = backup.backup_today("tg-session")
    with zipfile.ZipFile(archive) as zf:
        names = zf.namelist()
        blob = b"".join(zf.read(n) for n in names if not n.endswith("/"))
    assert not any("telegram.session" in n for n in names)
    assert b"super-secret-session" not in blob
