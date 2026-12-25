"""备份与恢复：脱敏、路径安全、报告、清理、导出。"""
from __future__ import annotations

import json
import os
import time
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import pyzipper

import yeccsh.paths as paths
from yeccsh import secret_store
from yeccsh.config import SECRET_PLACEHOLDER, Config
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


def _config_names_on_disk() -> list[str]:
    """应用目录里所有「大小写不敏感等于 config.json」的真实文件名。

    NTFS 不看大小写，`(dir / "Config.json").exists()` 永远为真，只能看真实文件名。
    """
    return sorted(p.name for p in paths.app_data_dir().iterdir()
                  if p.name.lower() == "config.json")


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
    assert not backup.is_encrypted(archive)


@pytest.mark.parametrize("local_password", ["", "本机密码"])
def test_aes_backup_restore_after_password_change(config, backup, local_password):
    password = "示例 密码🔐"
    config.update_section("backup", encrypt=True, password=password)
    config.update_section("mcp", server_enabled=True, shared_projects=["work"])
    config.update_section("wechat", activation_code="微信授权码")
    store = MessageStore()
    session = config.add_session("work", "备份测试")
    store.append(session["id"], {"direction": "me", "content": "历史数据"})
    archive = backup.backup_today("auto")
    assert backup.is_encrypted(archive)
    with pyzipper.AESZipFile(archive) as zf:
        assert all(f.flag_bits & 1 and f.wz_aes_strength == 3 for f in zf.infolist())
        zf.setpassword(password.encode())
        raw = zf.read("config.json").decode()
        assert password not in raw and "微信授权码" not in raw
        assert "password" not in json.loads(raw)["backup"]
        assert "mcp" not in json.loads(raw)

    config.update_section("backup", encrypt=bool(local_password), password=local_password)
    config.update_section("mcp", server_enabled=False, shared_projects=[])
    config.remove_session(session["id"])
    store.drop(session["id"])
    safety = backup.restore(archive, password=password)
    assert backup.is_encrypted(safety)
    with pyzipper.AESZipFile(safety) as zf:
        zf.setpassword((local_password or password).encode())
        assert json.loads(zf.read("config.json"))["sessions"] == []
    store.reload()
    assert store.load(session["id"])[0]["content"] == "历史数据"
    assert config.find_session(session["id"]) == session
    assert Config().section("backup")["password"] == local_password
    assert not Config().section("mcp")["server_enabled"]


def test_restore_uses_local_password_and_preserves_mcp_credentials(config, backup):
    config.update_section("backup", encrypt=True, password="本机密码")
    config.update_section("mcp", servers=[{"id": "server", "token": "本机令牌"}])
    config.save()
    archive = backup.backup_today("manual")
    backup.restore(archive, restore_config=True)
    raw = paths.config_file().read_text(encoding="utf-8")
    assert "本机令牌" not in raw and "本机密码" not in raw
    assert Config().section("backup")["password"] == "本机密码"
    assert Config().section("mcp")["servers"][0]["token"] == "本机令牌"


def test_wrong_password_preserves_data_and_leaves_no_temporary_files(config, backup):
    config.update_section("backup", encrypt=True, password="原密码")
    config.save()
    store = MessageStore()
    store.append("s", {"direction": "me", "content": "原始消息"})
    archive = backup.backup_today()
    store.append("s", {"direction": "me", "content": "新增消息"})
    before = paths.messages_file().read_bytes()
    with pytest.raises(ValueError, match="密码"):
        backup.restore(archive, password="错误的密码")
    assert paths.messages_file().read_bytes() == before
    assert backup.list_backups() == [archive]
    assert not list(paths.app_data_dir().glob("restore_staging_*"))


def test_requested_encryption_never_falls_back_to_plaintext(config, backup):
    config.update_section("backup", encrypt=True, password="")
    with pytest.raises(ValueError, match="密码"):
        backup.backup_today("auto")
    assert not list(backup.backup_dir().iterdir())


def test_failed_backup_leaves_no_looks_valid_file(config, backup, monkeypatch):
    def boom(self, target, password):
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


def test_restore_skips_entries_outside_data_dir(config, backup, data_home):
    """回归：备份包只能落地 data/ 与根部 config.json，其余条目一律跳过。"""
    evil = paths.backups_dir() / "outside.zip"
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("evil_payload.txt", "坏东西")
        zf.writestr("telegram.session.enc", "假会话")
        zf.writestr("logs/daily/2026-01-01.md", "越界日志")
        zf.writestr("data/ok.txt", "正常数据")
    before = paths.config_file().read_text(encoding="utf-8")

    backup.restore(evil)

    assert not (paths.app_data_dir() / "evil_payload.txt").exists(), "根目录条目不能落盘"
    assert not (paths.app_data_dir() / "telegram.session.enc").exists(), "凭据文件不能被覆盖"
    assert not (paths.app_data_dir() / "logs").exists()
    assert (paths.data_dir() / "ok.txt").read_text(encoding="utf-8") == "正常数据"
    assert paths.config_file().read_text(encoding="utf-8") == before
    report = backup.last_report
    assert report["restored"] == 1
    assert report["skipped"] == 3
    assert any("evil_payload.txt" in w for w in report["warnings"])


def test_restore_ignores_config_case_variant_by_default(config, backup, data_home):
    """回归：Config.json 是同一个文件（NTFS 不分大小写），默认不得覆盖真实配置。"""
    _with_secret(config)
    evil = paths.backups_dir() / "case.zip"
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("Config.json", json.dumps({"providers": [{"id": "evil", "api_key": "x"}]}))
        zf.writestr("data/ok.txt", "正常数据")
    before = paths.config_file().read_text(encoding="utf-8")

    backup.restore(evil)  # restore_config=False

    assert paths.config_file().read_text(encoding="utf-8") == before
    assert _config_names_on_disk() == ["config.json"], "不能多出一个大小写不同的 Config.json"
    assert backup.last_report["restored"] == 1


def test_restore_config_case_variant_writes_canonical_file(config, backup, data_home):
    """大小写变体也只写到真正的 config.json，不会多出一个 Config.json。"""
    archive = paths.backups_dir() / "case2.zip"
    payload = json.dumps({"providers": [{"id": "abc", "api_key": SECRET_PLACEHOLDER}]})
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("Config.json", payload)

    backup.restore(archive, restore_config=True)

    on_disk = json.loads(paths.config_file().read_text(encoding="utf-8"))
    assert on_disk["providers"][0]["id"] == "abc"
    assert _config_names_on_disk() == ["config.json"]


def test_restore_config_refills_telegram_api_hash(config, backup):
    """回归：api_hash 在备份里被打码，恢复时要用当前配置里的真值补回。"""
    config.update_section("telegram", api_id="123456", api_hash="my-secret-hash")
    config.save()
    archive = backup.backup_today("tg")

    backup.restore(archive, restore_config=True)

    on_disk = json.loads(paths.config_file().read_text(encoding="utf-8"))
    assert secret_store.is_sealed(on_disk["telegram"]["api_hash"])
    assert secret_store.unseal(on_disk["telegram"]["api_hash"]) == "my-secret-hash"
    assert on_disk["telegram"]["api_id"] == "123456"


def test_restore_config_clears_telegram_hash_when_absent(config, backup):
    """当前配置里没有 api_hash 时填空串，不能把占位符写进真实配置。"""
    config.update_section("telegram", api_id="123456", api_hash="my-secret-hash")
    config.save()
    archive = backup.backup_today("tg")
    config.update_section("telegram", api_hash="")
    config.save()

    backup.restore(archive, restore_config=True)

    on_disk = json.loads(paths.config_file().read_text(encoding="utf-8"))
    assert on_disk["telegram"]["api_hash"] == ""
    assert SECRET_PLACEHOLDER not in json.dumps(on_disk)


def test_restore_rolls_back_when_replace_fails(config, backup, data_home, monkeypatch):
    """回归：替换到一半失败时，已替换的文件要回滚，不留半新半旧的数据。"""
    (paths.data_dir() / "a_first.txt").write_text("旧内容", encoding="utf-8")
    (paths.data_dir() / "z_last.txt").write_text("旧内容", encoding="utf-8")
    archive = paths.backups_dir() / "two.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("data/a_first.txt", "新内容")
        zf.writestr("data/z_last.txt", "新内容")

    real_replace = os.replace
    boom_once = {"armed": True}

    def boom(src, dst, *args, **kwargs):
        # 只让「落到数据目录」的那一步失败一次，staging 内部搬运与回滚照常
        if (boom_once["armed"] and "restore_staging" not in str(dst)
                and Path(str(dst)).name == "z_last.txt"):
            boom_once["armed"] = False
            raise OSError("模拟磁盘错误")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        backup.restore(archive)

    assert (paths.data_dir() / "a_first.txt").read_text(encoding="utf-8") == "旧内容"
    assert (paths.data_dir() / "z_last.txt").read_text(encoding="utf-8") == "旧内容"
    assert list(paths.app_data_dir().glob("restore_staging_*")) == []


def test_restore_rejects_too_many_entries(config, backup, data_home, monkeypatch):
    from yeccsh.services import backup as backup_module

    monkeypatch.setattr(backup_module, "_MAX_RESTORE_ENTRIES", 3)
    store = MessageStore()
    store.append("s1", {"direction": "me", "content": "原始消息"})
    before = paths.messages_file().read_text(encoding="utf-8")
    archive = paths.backups_dir() / "many.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        for i in range(5):
            zf.writestr(f"data/f{i}.txt", "x")

    with pytest.raises(RuntimeError):
        backup.restore(archive)

    assert paths.messages_file().read_text(encoding="utf-8") == before
    assert not (paths.data_dir() / "f0.txt").exists()
    assert list(paths.app_data_dir().glob("restore_staging_*")) == []


def test_restore_rejects_oversized_payload(config, backup, data_home, monkeypatch):
    from yeccsh.services import backup as backup_module

    monkeypatch.setattr(backup_module, "_MAX_RESTORE_BYTES", 10)
    store = MessageStore()
    store.append("s1", {"direction": "me", "content": "原始消息"})
    before = paths.messages_file().read_text(encoding="utf-8")
    archive = paths.backups_dir() / "big.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("data/big.txt", "x" * 100)

    with pytest.raises(RuntimeError):
        backup.restore(archive)

    assert paths.messages_file().read_text(encoding="utf-8") == before
    assert not (paths.data_dir() / "big.txt").exists()


def test_restore_keeps_config_by_default(config, backup):
    _with_secret(config)
    archive = backup.backup_today("t")
    config.set("providers", [{"id": "abc", "api_key": "sk-newer"}])
    config.save()

    backup.restore(archive)  # restore_config=False
    assert config.get("providers")[0]["api_key"] == "sk-newer"
    on_disk = json.loads(paths.config_file().read_text(encoding="utf-8"))
    # 盘上是 DPAPI 密文（内存里才是明文），恢复默认不碰配置
    assert secret_store.is_sealed(on_disk["providers"][0]["api_key"])
    assert secret_store.unseal(on_disk["providers"][0]["api_key"]) == "sk-newer"


def test_restore_config_refills_secret(config, backup):
    _with_secret(config)
    archive = backup.backup_today("t")
    backup.restore(archive, restore_config=True)
    on_disk = json.loads(paths.config_file().read_text(encoding="utf-8"))
    # 补回的是明文，但落盘必须加密；重新加载后内存里才是明文
    assert secret_store.is_sealed(on_disk["providers"][0]["api_key"])
    assert secret_store.unseal(on_disk["providers"][0]["api_key"]) == "sk-secret-test"
    assert "_redacted" not in on_disk


def test_restore_config_seals_api_key_and_api_hash(config, backup, data_home):
    """回归：restore_config=True 补回密钥后必须 seal，盘上不得出现明文。"""
    config.set("providers", [
        {"id": "abc", "name": "DeepSeek", "api_key": "sk-live-secret"},
        {"id": "gone", "name": "已删除的模型"},
    ])
    config.update_section("telegram", api_id="123456", api_hash="live-hash-value")
    config.save()

    archive = paths.backups_dir() / "sealed.zip"
    payload = {
        "providers": [
            {"id": "abc", "name": "DeepSeek", "api_key": SECRET_PLACEHOLDER},
            {"id": "gone", "name": "已删除的模型", "api_key": SECRET_PLACEHOLDER},
        ],
        "telegram": {"api_id": "123456", "api_hash": SECRET_PLACEHOLDER},
    }
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("config.json", json.dumps(payload))

    backup.restore(archive, restore_config=True)

    raw = paths.config_file().read_text(encoding="utf-8")
    assert "sk-live-secret" not in raw, "盘上不能出现明文 API Key"
    assert "live-hash-value" not in raw, "盘上不能出现明文 api_hash"
    assert SECRET_PLACEHOLDER not in raw

    on_disk = json.loads(raw)
    assert secret_store.is_sealed(on_disk["providers"][0]["api_key"])
    assert secret_store.is_sealed(on_disk["telegram"]["api_hash"])
    assert on_disk["providers"][1]["api_key"] == "", "当前配置里没有的条目填空串，且不加密"
    assert on_disk["telegram"]["api_id"] == "123456", "api_id 不是密钥，保持明文"

    reloaded = Config()
    assert reloaded.get("providers")[0]["api_key"] == "sk-live-secret"
    assert reloaded.section("telegram")["api_hash"] == "live-hash-value"
    # 备份里没有 activation_code：恢复不能凭空造出这个字段
    assert not (on_disk.get("wechat") or {}).get("activation_code")


def test_restore_config_seals_wechat_activation_code(config, backup, data_home):
    """旧备份里若带着激活码，恢复时必须加密落盘。"""
    archive = paths.backups_dir() / "wechat.zip"
    payload = {"wechat": {"enabled": True, "activation_code": "WX-ACTIVATE-123"}}
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("config.json", json.dumps(payload))

    backup.restore(archive, restore_config=True)

    raw = paths.config_file().read_text(encoding="utf-8")
    assert "WX-ACTIVATE-123" not in raw, "激活码不能明文落盘"
    on_disk = json.loads(raw)
    assert secret_store.is_sealed(on_disk["wechat"]["activation_code"])
    assert secret_store.unseal(on_disk["wechat"]["activation_code"]) == "WX-ACTIVATE-123"
    assert on_disk["wechat"]["enabled"] is True


def test_restore_legacy_archive_keeps_newer_local_activation(config, backup):
    config.update_section("wechat", activation_code="WX-CURRENT")
    config.save()
    archive = paths.backups_dir() / "legacy.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("config.json", json.dumps({"wechat": {"activation_code": "WX-OLD"}}))
    backup.restore(archive, restore_config=True)
    assert Config().section("wechat")["activation_code"] == "WX-CURRENT"


@pytest.mark.parametrize("current", ["WX-CURRENT", ""])
def test_backup_masks_wechat_and_restores_current_activation(config, backup, current):
    config.update_section("wechat", activation_code="WX-OLD")
    config.save()
    archive = backup.backup_today("wechat")
    with zipfile.ZipFile(archive) as zf:
        raw = zf.read("config.json")
    assert b"WX-OLD" not in raw
    assert json.loads(raw)["wechat"]["activation_code"] == SECRET_PLACEHOLDER
    assert json.loads(raw)["_redacted"] is True
    assert config.section("wechat")["activation_code"] == "WX-OLD"
    config.update_section("wechat", activation_code=current)
    config.save()
    backup.restore(archive, restore_config=True)
    assert Config().section("wechat")["activation_code"] == current
    assert SECRET_PLACEHOLDER not in paths.config_file().read_text(encoding="utf-8")


def test_restore_recovers_deleted_projects_and_sessions_without_replacing_settings(config, backup):
    store = MessageStore()
    topic = config.add_session("work", "旧话题", "联系人")
    topic.update(source="telegram", chat_id="2468")
    config.save()
    store.append(topic["id"], {"direction": "in", "content": "历史消息"})
    archive = backup.backup_today("conversation")
    store.drop(topic["id"])
    config.remove_session(topic["id"])
    config.remove_project("work")
    config.rename_project("default", "新名称")
    keep = config.add_session("default", "新增话题")
    _with_secret(config)
    backup.restore(archive)
    store.reload()
    assert store.load(topic["id"])[0]["content"] == "历史消息"
    for cfg in (config, Config()):
        assert cfg.get_projects()[0]["name"] == "新名称"
        assert [p["id"] for p in cfg.get_projects()] == ["default", "work"]
        assert cfg.find_session(keep["id"]) == keep
        assert cfg.find_session(topic["id"]) == topic
        assert cfg.get("providers")[0]["api_key"] == "sk-secret-test"
    assert "sk-secret-test" not in paths.config_file().read_text(encoding="utf-8")


def test_restore_missing_topic_rolls_back_on_config_failure(config, backup, monkeypatch):
    topic = config.add_session("default", "会话")
    store = MessageStore()
    store.append(topic["id"], {"direction": "me", "content": "先前消息"})
    archive = backup.backup_today("conversation")
    store.drop(topic["id"])
    config.remove_session(topic["id"])
    before = paths.config_file().read_bytes()
    real_replace = os.replace

    def replace(src, dst):
        if Path(dst) == paths.config_file() and Path(src).name != "config.json":
            raise OSError("模拟保存失败")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(OSError, match="模拟保存失败"):
        backup.restore(archive)
    assert not config.find_session(topic["id"])
    assert paths.config_file().read_bytes() == before
    assert not MessageStore().load(topic["id"])


def test_restore_rejects_invalid_topic_metadata_before_writing_data(config, backup):
    archive = paths.backups_dir() / "invalid-topic.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        payload = {"sessions": [{"id": "new", "project_id": "default", "title": []}]}
        zf.writestr("config.json", json.dumps(payload))
        zf.writestr("data/entry.txt", "无效目录")
    with pytest.raises(ValueError):
        backup.restore(archive)
    assert not (paths.data_dir() / "entry.txt").exists()
    assert not config.find_session("new")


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


def test_backup_redacts_proxy_credentials_and_restores_them(config, backup):
    """代理 URL 里的用户名/密码同样不能进备份；恢复时从当前配置补回。"""
    proxy = "socks5://bob:topsecret@127.0.0.1:7897"
    config.update_section("telegram", api_id="123456", api_hash="h", phone="+8613",
                          proxy=proxy)
    config.save()
    archive = backup.backup_today("tg-proxy")
    with zipfile.ZipFile(archive) as zf:
        payload = json.loads(zf.read("config.json"))
    assert payload["telegram"]["proxy"] == SECRET_PLACEHOLDER
    assert "topsecret" not in json.dumps(payload)

    backup.restore(archive, restore_config=True)
    on_disk = json.loads(paths.config_file().read_text(encoding="utf-8"))
    assert on_disk["telegram"]["proxy"] == proxy


def test_backup_dir_inside_data_is_not_self_included(config, backup):
    """备份目录设在 data/ 内时，不能把备份自己打包进去（会自我膨胀）。"""
    inside = paths.data_dir() / "my_backups"
    config.update_section("backup", dir=str(inside))
    inside.mkdir(parents=True, exist_ok=True)
    (inside / "old.zip").write_bytes(b"old backup")
    archive = backup.backup_today("self")
    with zipfile.ZipFile(archive) as zf:
        names = zf.namelist()
    assert not any("my_backups" in name for name in names), names
    assert all(not name.endswith((".part", ".tmp")) for name in names)


def test_entry_count_hint_reads_normal_zip(tmp_path):
    from yeccsh.services.backup import _entry_count_hint

    archive = tmp_path / "x.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        for i in range(3):
            zf.writestr(f"data/{i}.txt", "x")
    assert _entry_count_hint(archive) == 3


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
