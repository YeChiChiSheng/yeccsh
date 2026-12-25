"""供本机 MCP 客户端启动的只读 stdio 服务，不初始化 Qt 或桌面端存储服务。"""
from __future__ import annotations

import json
import os
import sys
from collections import Counter
from contextlib import redirect_stdout
from pathlib import Path, PureWindowsPath

from yeccsh.paths import APP_NAME
from yeccsh.services.knowledge import _valid_id, rank_documents, tokenize


def _root() -> Path:
    # paths.app_data_dir() 会创建目录。服务端只读已有文件，不运行配置或清单迁移。
    base = os.environ.get("APPDATA")
    return Path(base) / APP_NAME if base else Path.home() / f".{APP_NAME}"


def _read(root: Path, *parts: str) -> str:
    path = root
    try:
        for part in parts:
            path = path / part
            if path.is_symlink() or path.is_junction():
                raise PermissionError
        return path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError):
        raise RuntimeError("无法读取本机共享数据。") from None


def _projects(root: Path) -> dict[str, str]:
    """每次调用都重新读取授权，不在服务进程里保留配置或解密凭据。"""
    try:
        data = json.loads(_read(root, "config.json"))
        mcp = data["mcp"]
        shared = mcp["shared_projects"]
        projects = data["projects"]
        skills = data["skills"]
        if (mcp["server_enabled"] is not True or not isinstance(shared, list)
                or not isinstance(projects, list) or not isinstance(skills, list)):
            raise ValueError
        knowledge = [s for s in skills if isinstance(s, dict) and s.get("id") == "knowledge"]
        if len(knowledge) != 1 or knowledge[0].get("enabled") is not True:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise PermissionError("请在 yeccsh 中启用本机 MCP 服务与知识库，并授权项目。") from None
    allowed = {}
    for project in projects:
        if not isinstance(project, dict):
            continue
        pid, name = project.get("id"), project.get("name")
        if (isinstance(pid, str) and pid and pid in shared
                and isinstance(name, str) and name.strip()):
            if pid in allowed:
                raise PermissionError("项目标识重复，请检查项目配置。")
            allowed[pid] = name
    return allowed


def list_projects() -> list[dict[str, str]]:
    """列出共享给本机 MCP 客户端的项目 ID 和名称。"""
    return [{"id": pid, "name": name} for pid, name in _projects(_root()).items()]


def search_knowledge(project_id: str, query: str, limit: int = 5) -> list[dict[str, str]]:
    """在一个已授权项目中检索知识库。返回标题和参考摘录，最多 10 条。"""
    root = _root()
    if project_id not in _projects(root):
        raise PermissionError("该项目未共享。")
    if len(query) > 512 or not tokenize(query) or not 1 <= limit <= 10:
        raise ValueError("请输入有效的检索词（最多 512 字），返回数量为 1 至 10。")
    raw = _read(root, "data", "knowledge", "manifest.json")
    if not raw:
        return []
    try:
        docs = json.loads(raw)
        if not isinstance(docs, list) or not all(isinstance(d, dict) for d in docs):
            raise ValueError
    except ValueError:
        raise RuntimeError("知识库清单不可用，请在桌面应用中检查。") from None

    # Windows 文件名不区分大小写。重复 ID 的正文归属不明，不能分享。
    counts = Counter(d["id"].lower() for d in docs if _valid_id(d.get("id")))
    selected = []
    for doc in docs:
        name, doc_id = doc.get("name"), doc.get("id")
        if (doc.get("project_id") == project_id and not doc.get("rebuilt")
                and _valid_id(doc_id) and counts[doc_id.lower()] == 1
                and isinstance(name, str) and name and PureWindowsPath(name).name == name):
            selected.append(doc)

    def read_index(doc: dict) -> str | None:
        if doc.get("indexed") is not True:
            return None
        return _read(root, "data", "knowledge_text", f"{doc['id']}.txt")

    hits = rank_documents(selected, query, limit, read_index)
    if project_id not in _projects(root):
        raise PermissionError("该项目已取消共享。")
    return [{"name": hit["name"], "snippet": hit["snippet"]} for hit in hits]


def main() -> None:
    from mcp.server.fastmcp import FastMCP
    from mcp.types import ToolAnnotations

    server = FastMCP("yeccsh", log_level="WARNING")
    readonly = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    server.add_tool(list_projects, annotations=readonly)
    server.add_tool(search_knowledge, annotations=readonly)
    # SDK 会关闭包装的 stdout.buffer，PyInstaller 退出时仍要刷新原始输出流。
    with os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8") as output:
        with redirect_stdout(output):
            server.run(transport="stdio")


if __name__ == "__main__":
    main()
