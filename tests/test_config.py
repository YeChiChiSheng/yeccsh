"""配置层：损坏保护、技能补齐、默认值合并。"""
from __future__ import annotations

import json

import yeccsh.paths as paths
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
