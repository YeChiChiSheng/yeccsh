"""用隔离的应用目录和真实 stdio 子进程验证本机只读共享。"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from yeccsh import paths
from yeccsh.mcp_server import list_projects, search_knowledge
from yeccsh.services.knowledge import KnowledgeService


@pytest.fixture
def shared(config):
    config.update_section("mcp", server_enabled=True, shared_projects=["work"])
    config.save()
    kb = KnowledgeService(config)
    kb.add_text("预算 私人记录 " * 8, "default")
    kb.add_text("预算 公开摘录", "work")
    return kb


def test_missing_settings_do_not_create_files(tmp_path, monkeypatch):
    data_home = tmp_path / "fresh"
    monkeypatch.setenv("APPDATA", str(data_home))
    with pytest.raises(PermissionError):
        list_projects()
    assert not data_home.exists()


def test_requires_enabled_service_project_and_skill(config):
    with pytest.raises(PermissionError):
        list_projects()
    config.update_section("mcp", server_enabled=True, shared_projects=["unknown"])
    config.save()
    assert list_projects() == []
    with pytest.raises(PermissionError):
        search_knowledge("unknown", "记录")
    config.update_section("mcp", shared_projects=["work"])
    config.set_skill_enabled("knowledge", False)
    config.save()
    with pytest.raises(PermissionError):
        search_knowledge("work", "记录")


def test_invalid_permissions_are_rejected(config):
    config.update_section("mcp", server_enabled="false", shared_projects=["work"])
    config.save()
    with pytest.raises(PermissionError):
        list_projects()
    config.update_section("mcp", server_enabled=True, shared_projects="work")
    config.save()
    with pytest.raises(PermissionError):
        list_projects()
    config.update_section("mcp", shared_projects=["work"])
    config.set("skills", [{"id": "knowledge", "enabled": 1}])
    config.save()
    with pytest.raises(PermissionError):
        list_projects()


def test_revocation_during_search_discards_results(config, shared, monkeypatch):
    from yeccsh import mcp_server

    rank = mcp_server.rank_documents

    def revoke(*args):
        result = rank(*args)
        config.update_section("mcp", shared_projects=[])
        config.save()
        return result

    monkeypatch.setattr(mcp_server, "rank_documents", revoke)
    with pytest.raises(PermissionError):
        search_knowledge("work", "预算")


def test_only_shared_project_is_read(shared, monkeypatch):
    private, public = shared.list_documents()
    private_path = shared._index_path(private["id"])
    read_text = Path.read_text

    def check_read(path, *args, **kwargs):
        assert path != private_path
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", check_read)
    assert list_projects() == [{"id": "work", "name": "工作"}]
    assert search_knowledge("work", "预算", limit=1) == [
        {"name": public["name"], "snippet": "预算 公开摘录"}
    ]
    with pytest.raises(PermissionError):
        search_knowledge("default", "预算")
    with pytest.raises(ValueError):
        search_knowledge("work", "，")
    with pytest.raises(ValueError):
        search_knowledge("work", "预算", limit=11)


def test_unknown_or_recovered_ownership_is_excluded(shared):
    private, public = shared.list_documents()
    path = paths.knowledge_dir() / "manifest.json"
    for updates in ({"rebuilt": True}, {"project_id": None}, {"id": private["id"].upper()},
                    {"name": "example/notes.txt"}, {"indexed": False}):
        path.write_text(json.dumps([private, {**public, **updates}]), encoding="utf-8")
        assert search_knowledge("work", "预算") == []


def test_broken_files_are_never_repaired_by_server(shared):
    manifest = paths.knowledge_dir() / "manifest.json"
    manifest.write_text("broken", encoding="utf-8")
    with pytest.raises(RuntimeError):
        search_knowledge("work", "预算")
    assert manifest.read_text(encoding="utf-8") == "broken"
    paths.config_file().write_text("broken", encoding="utf-8")
    with pytest.raises(PermissionError):
        list_projects()
    assert paths.config_file().read_text(encoding="utf-8") == "broken"


def test_stdio_tools_follow_live_permissions(config, data_home, shared):
    params = StdioServerParameters(
        command=sys.executable, args=["-B", "-m", "yeccsh.mcp_server"],
        cwd=Path(__file__).resolve().parents[1], env={"APPDATA": str(data_home)},
    )

    async def run():
        async with asyncio.timeout(30), stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                assert {t.name for t in tools} == {"list_projects", "search_knowledge"}
                assert all(t.annotations.readOnlyHint for t in tools)
                result = await session.call_tool("list_projects", {})
                assert not result.isError
                assert result.structuredContent["result"] == [{"id": "work", "name": "工作"}]
                args = {"project_id": "work", "query": "预算"}
                result = await session.call_tool("search_knowledge", args)
                assert not result.isError
                assert result.structuredContent["result"] == [
                    {"name": shared.list_documents()[1]["name"], "snippet": "预算 公开摘录"}
                ]
                config.update_section("mcp", shared_projects=[])
                config.save()
                assert (await session.call_tool("search_knowledge", args)).isError
                config.update_section("mcp", server_enabled=False)
                config.save()
                assert (await session.call_tool("list_projects", {})).isError

    asyncio.run(run())
