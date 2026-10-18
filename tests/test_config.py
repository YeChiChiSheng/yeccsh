"""配置层：损坏保护、技能补齐、默认值合并、密钥加密落盘。"""
from __future__ import annotations

import base64
import json
import os
import zipfile

import pytest

import yeccsh.paths as paths
from yeccsh import secret_store
from yeccsh.config import DEFAULTS, SECRET_PLACEHOLDER, Config


def test_defaults_when_no_file(data_home):
    cfg = Config()
    assert cfg.get("theme") == "dark"
    assert not cfg.load_error
    assert cfg.storage_root() == paths.DEFAULT_STORAGE_ROOT


def test_corrupt_config_is_quarantined(data_home):
    paths.config_file().write_text("{ 坏掉的 JSON", encoding="utf-8")
    cfg = Config()
    assert cfg.get("theme") == "dark"
    assert "已备份为" in cfg.load_error
    bad = list(paths.app_data_dir().glob("config.bad-*.json"))
    assert len(bad) == 1
    assert "坏掉的 JSON" in bad[0].read_text(encoding="utf-8")


def test_corrupt_config_never_overwrites_user_file(data_home):
    original = '{"theme": "light", "projects": ['
    paths.config_file().write_text(original, encoding="utf-8")
    cfg = Config()
    cfg.save()  # 回退后保存，不应破坏留档
    archived = list(paths.app_data_dir().glob("config.bad-*.json"))
    assert archived and archived[0].read_text(encoding="utf-8") == original


def test_non_object_config_is_treated_as_corrupt(data_home):
    paths.config_file().write_text("[1, 2, 3]", encoding="utf-8")
    cfg = Config()
    assert cfg.load_error
    assert cfg.get("theme") == "dark"


def test_new_defaults_are_merged_into_old_config(data_home):
    paths.config_file().write_text(
        json.dumps({"theme": "light", "providers": [], "skills": [
            {"id": "daily_log", "name": "每日工作日志", "enabled": False}]}),
        encoding="utf-8",
    )
    cfg = Config()
    assert cfg.get("theme") == "light"
    # 旧配置缺失的新字段回落到默认值
    assert cfg.section("privacy").get("log_message_content") is True
    assert cfg.chat_history_turns() == 10
    assert cfg.storage_root() == paths.DEFAULT_STORAGE_ROOT


def test_missing_skills_are_backfilled(data_home):
    paths.config_file().write_text(
        json.dumps({"skills": [{"id": "daily_log", "name": "每日工作日志", "enabled": False}]}),
        encoding="utf-8",
    )
    cfg = Config()
    ids = [s["id"] for s in cfg.get("skills")]
    assert "daily_log" in ids
    assert "auto_backup" in ids and "wechat" in ids
    # 用户自己的开关状态不能被默认值覆盖
    assert cfg.skill_enabled("daily_log", True) is False


def test_skill_toggle_persists(config):
    config.set_skill_enabled("knowledge", False)
    assert Config().skill_enabled("knowledge", True) is False
    config.set_skill_enabled("knowledge", True)
    assert Config().skill_enabled("knowledge", True) is True


def test_section_returns_copy(config):
    section = config.section("backup")
    section["retention_months"] = 99
    assert config.section("backup").get("retention_months") != 99


def test_chat_settings_clamped(config):
    config.update_section("chat", history_turns=999)
    assert config.chat_history_turns() == 50
    config.update_section("chat", history_turns=-5)
    assert config.chat_history_turns() == 0
    config.update_section("chat", history_turns="乱七八糟")
    assert config.chat_history_turns() == 10


def test_projects_and_sessions(config):
    project = config.add_project("新项目")
    assert config.get_projects()[-1]["id"] == project["id"]
    session = config.add_session(project["id"], "话题A", contact="客户-张三")
    assert config.find_session(session["id"])["title"] == "话题A"
    assert config.find_session_by_contact("客户-张三")["id"] == session["id"]
    config.remove_session(session["id"])
    assert config.find_session(session["id"]) is None
    assert config.find_session_by_contact("客户-张三") is None


def test_last_project_cannot_be_removed(config):
    assert config.remove_project("work") is True
    assert config.remove_project("default") is False


def test_defaults_contain_expected_skill_ids():
    ids = {s["id"] for s in DEFAULTS["skills"]}
    assert {"daily_log", "auto_backup", "weekly_summary",
            "monthly_summary", "knowledge", "wechat"} <= ids


def test_secret_placeholder_is_distinct():
    assert SECRET_PLACEHOLDER and SECRET_PLACEHOLDER != ""


# ---------------- 字段类型校验与写盘安全（回归补充） ----------------

def _bad_files():
    return sorted(paths.app_data_dir().glob("config.bad-*.json"))


def _tmp_file():
    return paths.config_file().with_suffix(".tmp")


@pytest.mark.parametrize("payload, key", [
    ({"theme": "light", "providers": 5}, "providers"),
    ({"theme": "light", "chat": []}, "chat"),
    ({"theme": "light", "projects": [1, 2]}, "projects"),
    ({"theme": "light", "sessions": "x"}, "sessions"),
    # skills 整个不是列表仍然算损坏（只是元素级脏数据另有宽容处理，见下面两个用例）
    ({"theme": "light", "skills": "x"}, "skills"),
    ({"theme": "light", "storage": "D:/别处"}, "storage"),
])
def test_wrong_field_types_are_quarantined(data_home, payload, key):
    """字段类型错误的合法 JSON 也算损坏：留档 + 提示 + 回退默认值。"""
    original = json.dumps(payload, ensure_ascii=False)
    paths.config_file().write_text(original, encoding="utf-8")

    cfg = Config()

    assert f"配置字段类型不正确：{key}" in cfg.load_error
    assert cfg.get("theme") == "dark", "必须整体回退默认值，不能留下坏字段"
    bad = _bad_files()
    assert len(bad) == 1
    assert bad[0].read_text(encoding="utf-8") == original, "原内容不能丢"

    cfg.save()  # 回退后保存，不得破坏留档
    assert _bad_files()[0].read_text(encoding="utf-8") == original
    assert cfg.data == Config().data, "回退后应与全新默认配置一致"


def test_dirty_skill_entries_are_filtered_not_quarantined(data_home, caplog):
    """回归：skills 里的字符串元素是历史脏数据，只丢该项，不能把整份配置判成损坏。"""
    paths.config_file().write_text(
        json.dumps({"theme": "light", "skills": ["daily_log"]}),
        encoding="utf-8",
    )
    with caplog.at_level("WARNING", logger="yeccsh.config"):
        cfg = Config()

    assert not cfg.load_error, "元素级脏数据不该让整份配置回退默认值"
    assert cfg.get("theme") == "light", "用户其它设置必须原样保留"
    assert "已丢弃" in caplog.text, "过滤脏数据应留下告警"
    skills = cfg.get("skills")
    assert all(isinstance(s, dict) for s in skills), "非 dict 元素必须被过滤掉"
    # 默认技能照旧补齐
    assert "daily_log" in [s["id"] for s in skills]
    assert not _bad_files(), "不该出现 config.bad-* 留档"


def test_dirty_skill_entries_keep_settings_and_round_trip(data_home):
    """回归：脏数据旁边还有合法技能项时，过滤后保存再读回应仍是那一条。"""
    paths.config_file().write_text(
        json.dumps({
            "skills": ["daily_log", {"id": "weekly", "enabled": True}],
            "theme": "light",
            "chat": {"history_turns": 7},
        }),
        encoding="utf-8",
    )
    cfg = Config()

    assert not cfg.load_error
    assert cfg.get("theme") == "light", "设置不能因为一条脏数据就全丢"
    assert cfg.chat_history_turns() == 7
    assert cfg.skill_enabled("weekly") is True
    assert not _bad_files()

    cfg.save()
    again = Config()
    assert not again.load_error
    weekly = [s for s in again.get("skills") if s.get("id") == "weekly"]
    assert len(weekly) == 1
    assert weekly[0]["enabled"] is True
    assert all(isinstance(s, dict) for s in again.get("skills"))


def test_unknown_extra_keys_are_not_corrupt(data_home):
    """不认识的额外键原样放行（向前兼容），不能判成损坏。"""
    paths.config_file().write_text(
        json.dumps({"theme": "light", "my_extra": 123, "自定义段": {"a": 1}}),
        encoding="utf-8",
    )
    cfg = Config()
    assert not cfg.load_error
    assert cfg.get("theme") == "light"
    assert cfg.get("my_extra") == 123
    assert cfg.get("自定义段") == {"a": 1}
    assert not _bad_files()


def test_save_failure_removes_tmp_and_keeps_original(data_home, monkeypatch):
    """fsync 失败：删掉 .tmp，原 config.json 不能被破坏。"""
    cfg = Config()
    cfg.set("providers", [{"id": "abc", "api_key": "sk-明文"}])
    cfg.save()
    before = paths.config_file().read_text(encoding="utf-8")

    def boom(*_args, **_kwargs):
        raise OSError("模拟断电")

    monkeypatch.setattr(os, "fsync", boom)
    cfg.set("theme", "light")
    with pytest.raises(OSError):
        cfg.save()

    assert not _tmp_file().exists(), "失败后不能留下半截 .tmp"
    assert paths.config_file().read_text(encoding="utf-8") == before


def test_save_failure_mid_dump_leaves_no_tmp(data_home, monkeypatch):
    """json.dump 写到一半失败：同样清掉 .tmp，原配置保持可用。"""
    cfg = Config()
    cfg.set("theme", "light")
    cfg.save()
    before = paths.config_file().read_text(encoding="utf-8")

    def half_dump(obj, fp, **kwargs):
        fp.write('{"theme": "ligh')
        raise OSError("磁盘写满")

    monkeypatch.setattr(json, "dump", half_dump)
    cfg.set("theme", "dark")
    with pytest.raises(OSError):
        cfg.save()

    assert not _tmp_file().exists()
    assert paths.config_file().read_text(encoding="utf-8") == before
    assert json.loads(before)["theme"] == "light"


def test_save_round_trips(data_home):
    cfg = Config()
    cfg.set("theme", "light")
    cfg.update_section("chat", history_turns=7)
    cfg.set("providers", [{"id": "abc", "name": "假模型", "api_key": "sk-x"}])
    cfg.save()
    assert not _tmp_file().exists()

    again = Config()
    assert not again.load_error
    assert again.get("theme") == "light"
    assert again.chat_history_turns() == 7
    assert again.get("providers")[0]["api_key"] == "sk-x"


# ---------------- BOM 与标量类型修复 ----------------

def test_utf8_bom_config_is_not_treated_as_corrupt(data_home):
    """编辑器另存为「UTF-8 带 BOM」时，不能把整份配置判坏并回退默认。"""
    payload = json.dumps({"theme": "light", "chat": {"history_turns": 7}},
                         ensure_ascii=False)
    paths.config_file().write_text("﻿" + payload, encoding="utf-8")

    cfg = Config()
    assert not cfg.load_error, cfg.load_error
    assert cfg.get("theme") == "light"
    assert cfg.chat_history_turns() == 7
    assert not _bad_files()


def test_bad_scalars_are_repaired_without_losing_settings(data_home):
    """回归：font_size='12pt'、retention_months=null 不能让启动/设置页崩。"""
    paths.config_file().write_text(json.dumps({
        "theme": "light",
        "font_size": "12pt",
        "backup": {"retention_months": None, "auto_backup": "yes"},
        "chat": {"history_turns": "7", "stream": 1},
        "tools": {"max_rounds": 3.0},
    }, ensure_ascii=False), encoding="utf-8")

    cfg = Config()
    assert not cfg.load_error, "标量可以安全修正，不该整份回退"
    assert cfg.get("theme") == "light", "用户其它设置必须保留"
    assert cfg.get("font_size") == DEFAULTS["font_size"]
    assert cfg.section("backup")["retention_months"] == 12
    assert cfg.section("backup")["auto_backup"] is True
    assert cfg.section("chat")["history_turns"] == 7, "数字字符串可以安全转换"
    assert cfg.section("chat")["stream"] is True
    assert cfg.section("tools")["max_rounds"] == 3
    assert not _bad_files()


# ---------------- 密钥加密落盘（DPAPI） ----------------
def _plain_provider(key: str = "sk-live-secret") -> dict:
    return {"id": "abc", "name": "假模型", "api_key": key}


def _disk_json() -> dict:
    return json.loads(paths.config_file().read_text(encoding="utf-8"))


def _disk_text() -> str:
    return paths.config_file().read_text(encoding="utf-8")


def test_api_key_is_not_plaintext_on_disk(data_home):
    cfg = Config()
    cfg.set("providers", [_plain_provider()])
    cfg.save()

    raw = _disk_text()
    assert "sk-live-secret" not in raw, "API Key 不能明文落盘"
    stored = _disk_json()["providers"][0]["api_key"]
    assert stored.startswith(("dpapi:", "plain:"))
    assert secret_store.unseal(stored) == "sk-live-secret"


def test_api_key_is_plaintext_in_memory_after_reload(data_home):
    cfg = Config()
    cfg.set("providers", [_plain_provider()])
    cfg.save()

    again = Config()
    assert not again.load_error
    # 内存里所有调用方拿到的仍是明文
    assert again.data["providers"][0]["api_key"] == "sk-live-secret"


def test_telegram_api_hash_is_encrypted_on_disk(data_home):
    cfg = Config()
    cfg.update_section("telegram", api_id="123456", api_hash="tg-secret-hash")
    cfg.save()

    raw = _disk_text()
    assert "tg-secret-hash" not in raw
    on_disk = _disk_json()["telegram"]
    assert secret_store.is_sealed(on_disk["api_hash"])
    assert on_disk["api_id"] == "123456", "api_id 不是密钥，保持可读便于排查"
    assert Config().section("telegram")["api_hash"] == "tg-secret-hash"


def test_legacy_plaintext_config_is_migrated_on_load(data_home):
    """旧版配置（无前缀明文）加载后：值不变、内存明文、盘上自动加密。"""
    paths.config_file().write_text(json.dumps({
        "theme": "light",
        "providers": [{"id": "abc", "name": "旧模型", "api_key": "sk-legacy"}],
        "telegram": {"api_id": "123", "api_hash": "legacy-hash"},
    }, ensure_ascii=False), encoding="utf-8")

    cfg = Config()

    assert not cfg.load_error
    assert cfg.get("theme") == "light"
    assert cfg.data["providers"][0]["api_key"] == "sk-legacy"
    assert cfg.section("telegram")["api_hash"] == "legacy-hash"

    raw = _disk_text()
    assert "sk-legacy" not in raw and "legacy-hash" not in raw, "启动时应就地加密"
    on_disk = _disk_json()
    assert secret_store.is_sealed(on_disk["providers"][0]["api_key"])
    assert secret_store.is_sealed(on_disk["telegram"]["api_hash"])
    assert secret_store.unseal(on_disk["providers"][0]["api_key"]) == "sk-legacy"


def test_migrated_config_survives_second_load(data_home):
    paths.config_file().write_text(json.dumps(
        {"providers": [{"id": "abc", "api_key": "sk-legacy"}]}), encoding="utf-8")
    Config()                       # 第一次加载：迁移

    again = Config()               # 第二次加载：读密文，不应再改写
    assert again.data["providers"][0]["api_key"] == "sk-legacy"
    assert "sk-legacy" not in _disk_text()


def test_empty_secret_stays_empty_on_disk(data_home):
    cfg = Config()
    cfg.set("providers", [{"id": "abc", "api_key": ""}])
    cfg.update_section("telegram", api_hash="")
    cfg.save()

    on_disk = _disk_json()
    assert on_disk["providers"][0]["api_key"] == ""
    assert on_disk["telegram"]["api_hash"] == ""


def test_tmp_file_never_holds_plaintext(data_home, monkeypatch):
    """.tmp 是写盘中间态，里面也不能出现明文密钥。"""
    cfg = Config()
    cfg.set("providers", [_plain_provider("sk-tmp-secret")])
    seen: dict[str, str] = {}

    def inspect_then_fail(fd):
        seen["raw"] = _tmp_file().read_text(encoding="utf-8")
        raise OSError("模拟断电")

    monkeypatch.setattr(os, "fsync", inspect_then_fail)
    with pytest.raises(OSError):
        cfg.save()

    assert "sk-tmp-secret" not in seen["raw"]
    assert not _tmp_file().exists()


def test_undecryptable_secret_is_reported_and_kept_on_disk(data_home, caplog):
    """密文解不开（换了 Windows 用户/机器）：不清空、不静默、不被后续保存抹掉。"""
    broken = "dpapi:" + base64.b64encode(b"not-a-real-ciphertext").decode("ascii")
    paths.config_file().write_text(json.dumps({
        "providers": [{"id": "abc", "name": "坏密钥", "api_key": broken}],
        "telegram": {"api_id": "123", "api_hash": broken},
    }, ensure_ascii=False), encoding="utf-8")

    with caplog.at_level("ERROR", logger="yeccsh.config"):
        cfg = Config()

    assert "无法解密" in caplog.text
    # 最差退回「未配置模型」：内存里是空值，但盘上的密文不能被抹掉
    assert cfg.data["providers"][0]["api_key"] == ""
    assert cfg.section("telegram")["api_hash"] == ""

    cfg.set("theme", "light")
    cfg.save()
    on_disk = _disk_json()
    assert on_disk["providers"][0]["api_key"] == broken
    assert on_disk["telegram"]["api_hash"] == broken
    assert on_disk["theme"] == "light"


def test_migration_failure_does_not_block_startup(data_home, monkeypatch, caplog):
    """迁移时写盘失败只告警，配置照常可用。"""
    paths.config_file().write_text(json.dumps(
        {"providers": [{"id": "abc", "api_key": "sk-legacy"}]}), encoding="utf-8")

    def boom(*_args, **_kwargs):
        raise OSError("磁盘只读")

    monkeypatch.setattr(os, "fsync", boom)
    with caplog.at_level("WARNING", logger="yeccsh.config"):
        cfg = Config()

    assert not cfg.load_error
    assert cfg.data["providers"][0]["api_key"] == "sk-legacy"
    assert "迁移" in caplog.text


def test_backup_zip_redacts_secrets_and_restore_reencrypts(data_home):
    """备份包只留占位符；恢复写盘后重新加载会把密钥再加密回去。"""
    from yeccsh.services.backup import BackupService

    cfg = Config()
    cfg.set("providers", [_plain_provider("sk-backup-secret")])
    cfg.update_section("telegram", api_id="123456", api_hash="tg-backup-hash")
    cfg.save()

    backup = BackupService(cfg)
    archive = backup.backup_today("secret")
    with zipfile.ZipFile(archive) as zf:
        payload = json.loads(zf.read("config.json"))
    assert payload["providers"][0]["api_key"] == SECRET_PLACEHOLDER
    assert payload["telegram"]["api_hash"] == SECRET_PLACEHOLDER
    assert "sk-backup-secret" not in json.dumps(payload)
    assert "tg-backup-hash" not in json.dumps(payload)

    backup.restore(archive, restore_config=True)

    # 恢复是直接落盘的（_restore_secrets 按内存明文补回），重新加载后应再次加密
    again = Config()
    assert again.data["providers"][0]["api_key"] == "sk-backup-secret"
    assert again.section("telegram")["api_hash"] == "tg-backup-hash"
    raw = _disk_text()
    assert "sk-backup-secret" not in raw
    assert "tg-backup-hash" not in raw
