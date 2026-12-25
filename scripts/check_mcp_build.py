"""用临时授权和实际打包的服务端验证 stdio 握手、检索和权限撤销。"""
import asyncio
import json
import sys
import tempfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def verify(exe: Path, appdata: Path) -> None:
    root = appdata / "yeccsh"
    config = {
        "mcp": {"server_enabled": True, "shared_projects": ["test"]},
        "skills": [{"id": "knowledge", "enabled": True}],
        "projects": [{"id": "test", "name": "测试"}],
    }
    docs = [{"id": "1234abcd", "project_id": "test", "name": "example.txt", "indexed": True}]
    manifest = root / "data" / "knowledge" / "manifest.json"
    index = root / "data" / "knowledge_text" / "1234abcd.txt"
    manifest.parent.mkdir(parents=True)
    index.parent.mkdir()
    manifest.write_text(json.dumps(docs), encoding="utf-8")
    index.write_text("会议纪要", encoding="utf-8")
    settings = root / "config.json"
    settings.write_text(json.dumps(config), encoding="utf-8")
    server = StdioServerParameters(command=str(exe), env={"APPDATA": str(appdata)}, cwd=appdata)
    async with asyncio.timeout(45), stdio_client(server) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            names = {tool.name for tool in (await session.list_tools()).tools}
            if names != {"list_projects", "search_knowledge"}:
                raise RuntimeError(f"工具清单异常 {names}")
            args = {"project_id": "test", "query": "会议"}
            result = await session.call_tool("search_knowledge", args)
            expected = {"result": [{"name": "example.txt", "snippet": "会议纪要"}]}
            if result.isError or result.structuredContent != expected:
                raise RuntimeError("已授权项目检索失败")
            settings.write_text("{}", encoding="utf-8")
            if not (await session.call_tool("search_knowledge", args)).isError:
                raise RuntimeError("撤销授权后仍能检索")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="yeccsh-mcp-build-") as folder:
        asyncio.run(verify(Path(sys.argv[1]).resolve(strict=True), Path(folder)))
