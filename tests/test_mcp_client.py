"""模拟聊天、连接与配置，不连接任何真实账号或远程地址。"""
import asyncio
import json
import sys
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox

from yeccsh import paths, secret_store
from yeccsh.config import Config
from yeccsh.services.mcp_client import MCPClient, validate_server
from yeccsh.services.models import ChatResult
from yeccsh.services.tools import build_registry
from yeccsh.ui.main_window import MainWindow
from yeccsh.ui.mcp_page import MCPPage, ServerDialog
from yeccsh.ui.settings_dialog import ToolsPage


def server():
    return dict(id="abc", name="示例", transport="http", url="https://example.com/mcp",
                token="sample-test-token", enabled=True, tools=[dict(
                    name="echo", description="内容", schema={"type": "object"}, allowed=True)])


def test_server_config_dpapi_and_backup(config, services):
    from zipfile import ZipFile
    sample = dict(server(), arguments="locally-protected")
    config.update_section("mcp", servers=[sample])
    config.save()
    text = paths.config_file().read_text(encoding="utf-8")
    assert sample["token"] not in text and sample["arguments"] not in text
    assert Config().section("mcp")["servers"] == [sample]
    with ZipFile(services["backup"].backup_today()) as archive:
        assert "mcp" not in json.loads(archive.read("config.json"))


@pytest.mark.parametrize("settings", [
    {"mcp": {"servers": [server()]}},
    {"backup": {"encrypt": True, "password": "fake-pass"}},
    {"privacy": {"require_dpapi": True}, "wechat": {"activation_code": "sample"}},
])
def test_refuse_plaintext_when_required(config, monkeypatch, settings):
    monkeypatch.setattr(secret_store, "_load_win32crypt", lambda: None)
    before = paths.config_file().read_bytes()
    config.update(settings)
    with pytest.raises(secret_store.SecretError):
        config.save()
    assert paths.config_file().read_bytes() == before


def test_namespace_approval_and_revocation(config):
    first = server()
    second = dict(first, id="abc2", name="另一服务")
    config.update_section("mcp", servers=[first, second])
    client = Mock()
    client.call.return_value = (True, "好")
    denied = build_registry(config, mcp_client=client)
    aliases = list(denied.routes)
    assert len(aliases) == 2 and all(len(a) <= 64 for a in aliases)
    assert not denied.call(aliases[0], {})[0]
    assert not denied.call("mcp_unknown", {})[0]
    client.call.assert_not_called()
    confirm = Mock(return_value=True)
    registry = build_registry(config, mcp_client=client, confirmer=confirm)
    assert registry.call(aliases[1], {"id": "001"}) == (True, "好")
    client.call.assert_called_once_with(second, "echo", {"id": "001"})
    assert "另一服务" in confirm.call_args.args[-1]
    assert "sample-test-token" not in str(registry.specs())
    config.update_section("mcp", servers=[])
    assert not registry.call(aliases[1], {})[0]
    client.call.assert_called_once()
    assert registry.call_key(aliases[1], {"n": 1}) != registry.call_key(aliases[1], {"n": "01"})


@pytest.mark.parametrize("url", ["http://example.com/mcp", "file://server", "https://a:b@host",
                                 "https://example.com/mcp?token=sample"])
def test_http_rules(url):
    with pytest.raises(ValueError):
        validate_server(dict(server(), url=url))


def test_dialog_and_permissions(config, monkeypatch, qtbot):
    page = MCPPage(config)
    qtbot.addWidget(page)
    assert not page.sharing.isChecked() and not page.entries
    page.projects.item(1).setCheckState(Qt.Checked)
    page.sharing.click()
    assert Config().section("mcp")["shared_projects"] == ["work"]
    assert Config().section("mcp")["server_enabled"] is True
    dialog = ServerDialog(page)
    qtbot.addWidget(dialog)
    dialog.transport.setCurrentIndex(1)
    dialog.url.setText("https://example.com/mcp")
    dialog.name.setText("test")
    tools = [dict(server()["tools"][0], allowed=False)]
    monkeypatch.setattr(dialog.client, "discover", lambda _: tools)
    with qtbot.waitSignal(dialog.tested, timeout=2000):
        dialog.test.click()
    assert dialog.tools.count() == 1 and not dialog.enabled.isChecked()
    dialog.enabled.setChecked(True)
    dialog._save()
    assert dialog.value is None
    dialog.tools.item(0).setCheckState(Qt.Checked)
    dialog._save()
    assert dialog.value["enabled"] and dialog.value["tools"][0]["allowed"]
    page._save(servers=[dialog.value])
    assert len(page.entries) == 1
    edit = ServerDialog(page, dialog.value)
    qtbot.addWidget(edit)
    edit.url.setText("https://different.example/mcp")
    assert not edit.enabled.isChecked() and not edit.tools.count()
    monkeypatch.setattr(config, "save", Mock(side_effect=OSError()))
    monkeypatch.setattr(QMessageBox, "warning", Mock())
    page.sharing.click()
    assert page.sharing.isChecked() and config.section("mcp")["server_enabled"]


def test_chat_knowledge_scoped_and_switches(config, services, scheduler, qtbot):
    services["wechat"]._module_checked = True
    window = MainWindow(config, services, scheduler)
    qtbot.addWidget(window)
    window._new_topic("default")
    window._stream_session = window._current_session_id
    kb = services["knowledge"]
    kb.add_text("预算 project-A", "default")
    kb.add_text("预算 project-B", "work")
    provider = Mock()
    provider.chat_with_tools.return_value = ChatResult(content="ok")
    registry = build_registry(config, knowledge=kb, project_id="default")
    def chat():
        window._compose_and_run(provider, "预算", None, [], registry)
        return str(provider.chat_with_tools.call_args.args[0])
    assert "project-A" in chat() and "project-B" not in chat()
    assert "project-B" not in registry.call("search_knowledge", {"query": "预算"})[1]
    page = ToolsPage(config)
    qtbot.addWidget(page)
    page.all_projects.click()
    assert "project-B" in chat()
    page.auto_knowledge.click()
    assert "project-A" not in chat()
    page.auto_knowledge.click()
    page.enabled_cb.click()
    assert "project-A" not in chat()
    assert not page.auto_knowledge.isEnabled()
    page.enabled_cb.click()
    page.read_boxes["search_knowledge"].click()
    assert "project-A" not in chat()


def test_cancel_inflight_call(monkeypatch):
    started = threading.Event()
    async def wait(*args):
        started.set()
        await asyncio.sleep(30)
    monkeypatch.setattr("yeccsh.services.mcp_client._exchange", wait)
    client = MCPClient()
    results = []
    thread = threading.Thread(target=lambda: results.append(client.call(server(), "echo", {})))
    thread.start()
    assert started.wait(2)
    client.cancel()
    thread.join(3)
    assert not thread.is_alive() and results[0][0] is False and "取消" in results[0][1]


def test_copy_stdio_command_for_windowed_python(monkeypatch):
    from yeccsh.ui.mcp_page import local_command
    monkeypatch.setattr(sys, "executable", str(Path(sys.executable).with_name("pythonw.exe")))
    command = local_command()
    assert Path(command["command"]).name == "python.exe"
    assert command["args"] == ["-m", "yeccsh.mcp_server"]
    assert (Path(command["cwd"]) / "yeccsh" / "mcp_server.py").is_file()


def test_client_stdio_roundtrip(config, tmp_path):
    config.update_section("mcp", server_enabled=True, shared_projects=["work"])
    config.save()
    script = tmp_path/"service.py"
    script.write_text("import sys\nsys.path.insert(0, " + repr(str(Path(__file__).resolve().parents[1]))
                      + ")\nfrom yeccsh.mcp_server import main\nmain()\n", encoding="utf-8")
    data = dict(transport="stdio", command=sys.executable, name="本机",
                arguments=str(script))
    client = MCPClient()
    assert {x["name"] for x in client.discover(data)} == {"list_projects", "search_knowledge"}
    ok, output = client.call(data, "list_projects", {})
    assert ok and "work" in output
    assert client.recent()[0][2:] == ("list_projects", True)


def test_restore_deleted_project_needs_fresh_consent(config, services):
    config.update_section("mcp", server_enabled=True, shared_projects=["work", "default"])
    config.save()
    backup = services["backup"].backup_today()
    assert config.remove_project("work")
    services["backup"].restore(backup)
    loaded = Config()
    assert "work" in [p["id"] for p in loaded.get_projects()]
    assert loaded.section("mcp")["shared_projects"] == ["default"]


def test_mcp_recheck_after_confirmation(config):
    config.update_section("mcp", servers=[server()])
    client = Mock()

    def confirm(*_):
        config.update_section("mcp", servers=[])
        return True

    registry = build_registry(config, mcp_client=client, confirmer=confirm)
    name = next(iter(registry.routes))
    assert not registry.call(name, {"value": "test"})[0]
    client.call.assert_not_called()
    assert name not in str(registry.specs())


def test_unreadable_credentials_disable_mcp(config, monkeypatch):
    config.update_section("mcp", servers=[server()])
    config.save()
    monkeypatch.setattr(secret_store, "_load_win32crypt", lambda: None)
    loaded = Config().section("mcp")["servers"][0]
    assert not loaded["enabled"] and not loaded["tools"] and not loaded["token"]


def test_streamable_http_roundtrip(data_home):
    """真实 TCP 连接只监听本机随机端口，检查令牌、工具发现和唯一一次执行。"""
    import socket
    import time
    import uvicorn
    from mcp.server.fastmcp import FastMCP

    service = FastMCP("test", stateless_http=True, json_response=True, log_level="WARNING")
    seen = []
    calls = []

    @service.tool()
    def echo(value: str) -> str:
        calls.append(value)
        return value

    app = service.streamable_http_app()

    async def record_auth(scope, receive, send):
        if scope["type"] == "http":
            seen.append(dict(scope["headers"]).get(b"authorization"))
        await app(scope, receive, send)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        runner = uvicorn.Server(uvicorn.Config(record_auth, log_config=None, ws="none"))
        thread = threading.Thread(target=runner.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not runner.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(.02)
            assert runner.started
            entry = dict(server(), url=f"http://127.0.0.1:{port}/mcp")
            client = MCPClient()
            found = client.discover(entry)
            assert len(found) == 1 and found[0]["name"] == "echo" and not found[0]["allowed"]
            assert client.call(entry, "echo", {"value": "回声"}) == (True, "回声")
            assert calls == ["回声"]
            assert seen and set(seen) == {b"Bearer sample-test-token"}
        finally:
            runner.should_exit = True
            thread.join(5)
        assert not thread.is_alive()
