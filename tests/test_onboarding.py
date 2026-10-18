"""首次运行向导：写模型、开只读工具、稍后配置、密钥不落明文。"""
from __future__ import annotations

import yeccsh.paths as paths
from yeccsh.ui.onboarding import FirstRunDialog


def test_accept_writes_provider_and_tools(config, qtbot):
    dlg = FirstRunDialog(config)
    qtbot.addWidget(dlg)
    dlg.name_edit.setText("本地 Ollama")
    dlg.base_url_edit.setText("http://127.0.0.1:11434")
    dlg.model_edit.setText("qwen2.5:7b")
    dlg.api_key_edit.setText("sk-" + "onboard-secret")

    dlg.accept()

    providers = config.get("providers")
    assert len(providers) == 1
    provider = providers[0]
    assert provider["type"] == "ollama"
    assert provider["model"] == "qwen2.5:7b"
    assert provider["api_key"] == "sk-" + "onboard-secret"
    assert config.get("active_provider") == provider["id"]
    assert config.section("ui")["onboarded"] is True
    tools = config.section("tools")
    assert tools["enabled"] is True
    for name in ("list_dir", "read_file", "search_knowledge",
                 "list_projects", "recent_activity"):
        assert tools[name] is True
    # 磁盘上不能出现明文密钥
    assert "onboard-secret" not in paths.config_file().read_text("utf-8")


def test_cloud_url_uses_openai_type(config, qtbot):
    dlg = FirstRunDialog(config)
    qtbot.addWidget(dlg)
    dlg.base_url_edit.setText("https://api.example.com/v1")
    dlg.model_edit.setText("example-chat")
    dlg.accept()

    provider = config.get("providers")[0]
    assert provider["type"] == "openai"
    assert provider["name"] == "云端模型"


def test_skip_marks_onboarded_without_provider(config, qtbot):
    dlg = FirstRunDialog(config)
    qtbot.addWidget(dlg)

    dlg.reject()

    assert config.get("providers") == []
    assert config.section("ui")["onboarded"] is True


def test_blank_address_skips_provider(config, qtbot):
    dlg = FirstRunDialog(config)
    qtbot.addWidget(dlg)
    dlg.base_url_edit.setText("   ")
    dlg.model_edit.setText("")

    assert dlg.apply_to_config() is None
    assert config.get("providers") == []
    assert config.section("ui")["onboarded"] is True
