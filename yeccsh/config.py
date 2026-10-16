"""配置管理：JSON 持久化 + 默认值合并 + 损坏文件保护。"""
from __future__ import annotations

import json
import logging
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from . import paths
from .services.clock import clock

log = logging.getLogger(__name__)

# 备份/导出时替换敏感字段的占位符
SECRET_PLACEHOLDER = "__REDACTED__"

PROJECT_COLORS = [
    "#4E9CFF", "#46A758", "#E5A000", "#D8488A",
    "#8E4EC6", "#00A6A6", "#E5484D", "#5B8DEF",
]

DEFAULTS: dict[str, Any] = {
    "theme": "dark",           # dark | light
    "font_family": "Microsoft YaHei",  # 默认微软雅黑
    "font_size": 10,           # 磅
    "projects": [
        {"id": "default", "name": "默认项目", "color": PROJECT_COLORS[0]},
    ],
    "sessions": [],            # 话题列表
    "storage": {
        "root": paths.DEFAULT_STORAGE_ROOT,   # 日志/图片根目录
    },
    "backup": {
        "dir": "",             # 空 = 默认 %APPDATA%/yeccsh/backups
        "retention_months": 12,
        "auto_backup": True,
        "include_knowledge": True,   # 备份是否包含知识库原件（文件很大时可关掉）
    },
    "privacy": {
        # 关闭后不再把消息正文写进活动日志（消息本身仍会保存到话题记录）
        "log_message_content": True,
    },
    "chat": {
        "history_turns": 10,   # 每轮对话携带的历史轮数
        "stream": True,        # 流式输出
    },
    "tools": {
        "enabled": True,       # 总开关：关掉后模型只能聊天
        "notice_shown": False,  # 是否已向用户说明过工具权限范围
        "list_dir": True,      # 只读类工具（默认开启）
        "read_file": True,
        "search_knowledge": True,
        "list_projects": True,
        "recent_activity": True,
        "write_file": False,   # 有副作用的工具（默认关闭，开启后每次执行前仍需确认）
        "run_command": False,
        "send_wechat_message": False,
        "max_rounds": 5,       # 一次提问最多允许的工具往返轮数
        "workdir": "",         # 文件类工具允许操作的根目录，空 = 用户主目录
    },
    "clock": {
        # 启动时读取标准时间，核对本机时钟准不准
        "sync_on_start": True,
        # 软件内的时间基准：system = 跟随系统时间（默认）；network = 用网络时间偏移兜底
        "source": "system",
        # 偏差过大时自动校正系统时钟（需要管理员权限）
        "fix_system_time": True,
        # 偏差超过多少秒才提醒并触发校正
        "notice_threshold": 60,
    },
    "analysis": {
        "enabled": True,           # 启用本地消息分析（只用本机/局域网模型）
        "provider_id": "",         # 用哪个模型做分析，空 = 自动选第一个本地模型
        "daily_summary": False,    # 每天生成工作日志时附带一份本地模型摘要
        "max_messages": 200,       # 单次分析最多喂多少条消息
        "max_chars": 12000,        # 提示词字符上限
    },
    "telegram": {
        "enabled": False,
        "api_id": "",              # my.telegram.org 申请
        "api_hash": "",
        "phone": "",               # 首次登录用（+86…）
        "proxy": "",               # 例如 socks5://127.0.0.1:7897
        "sync_history": True,      # 启动监听时补同步最近历史
        "history_limit": 100,
    },
    "providers": [],           # 大模型接入配置
    "skills": [
        {"id": "daily_log", "name": "每日工作日志", "enabled": True},
        {"id": "auto_backup", "name": "自动备份与清理", "enabled": True},
        {"id": "weekly_summary", "name": "每周工作总结", "enabled": True},
        {"id": "monthly_summary", "name": "每月工作总结", "enabled": True},
        {"id": "knowledge", "name": "知识库", "enabled": True},
        {"id": "wechat", "name": "微信消息接入", "enabled": False},
    ],
    "wechat": {
        "enabled": False,
        "auto_download_docs": True,
    },
}


class Config:
    def __init__(self, path: Path | None = None):
        self._path = Path(path) if path else paths.config_file()
        self._lock = threading.RLock()
        self.load_error = ""
        self._data = self._load()
        self._ensure_skills()

    def _ensure_skills(self) -> None:
        """补齐默认技能项，并顺手清掉历史脏数据（非 dict 的元素）。"""
        raw = self._data.get("skills")
        skills = [s for s in raw if isinstance(s, dict)] if isinstance(raw, list) else []
        known = {s.get("id") for s in skills}
        for default_skill in DEFAULTS["skills"]:
            if default_skill["id"] not in known:
                skills.append(dict(default_skill))
        self._data["skills"] = skills

    # ---- 载入 / 保存 -------------------------------------------------
    def _load(self) -> dict[str, Any]:
        data = json.loads(json.dumps(DEFAULTS))
        if not self._path.exists():
            return data
        try:
            raw = self._path.read_text(encoding="utf-8")
            loaded = json.loads(raw)
            if not isinstance(loaded, dict):
                raise ValueError("配置根节点必须是 JSON 对象")
            self._merge(data, loaded)
        except Exception as exc:
            # 损坏的配置先改名留档（绝不静默覆盖用户数据），再回退默认值
            self.load_error = self._quarantine(exc)
        return data

    def _quarantine(self, exc: Exception) -> str:
        stamp = clock.now().strftime("%Y%m%d_%H%M%S")
        bad = self._path.with_name(f"{self._path.stem}.bad-{stamp}{self._path.suffix}")
        try:
            self._path.rename(bad)
            note = f"配置文件损坏，已备份为 {bad.name} 并回退默认设置（原因：{exc}）"
        except Exception as rename_exc:
            note = f"配置文件损坏且无法备份（{rename_exc}），已回退默认设置（原因：{exc}）"
        log.error("%s", note)
        return note

    @staticmethod
    def _merge(base: dict, override: dict) -> dict:
        for key, value in override.items():
            if isinstance(value, dict) and isinstance(base.get(key), dict):
                Config._merge(base[key], value)
            elif isinstance(value, list) and isinstance(base.get(key), list):
                # 列表整体替换（项目/会话/模型等列表以保存的为准）
                base[key] = value
            else:
                base[key] = value
        return base

    def save(self) -> None:
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._data, f, ensure_ascii=False, indent=2)
            tmp.replace(self._path)

    # ---- 通用访问 -----------------------------------------------------
    @property
    def data(self) -> dict[str, Any]:
        return self._data

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def section(self, key: str) -> dict[str, Any]:
        """返回某个配置段的副本，避免调用方直接改动内部字典。"""
        value = self._data.get(key)
        return dict(value) if isinstance(value, dict) else {}

    def update_section(self, key: str, **values) -> dict[str, Any]:
        with self._lock:
            section = self._data.get(key)
            if not isinstance(section, dict):
                section = {}
                self._data[key] = section
            section.update(values)
            return dict(section)

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            self._data[key] = value

    def update(self, mapping: dict) -> None:
        with self._lock:
            self._merge(self._data, mapping)

    # ---- 存储 / 隐私 ---------------------------------------------------
    def storage_root(self) -> str:
        return str(self.section("storage").get("root") or paths.DEFAULT_STORAGE_ROOT)

    def log_message_content(self) -> bool:
        return bool(self.section("privacy").get("log_message_content", True))

    def chat_history_turns(self) -> int:
        try:
            return max(0, min(50, int(self.section("chat").get("history_turns", 10))))
        except (TypeError, ValueError):
            return 10

    def chat_stream(self) -> bool:
        return bool(self.section("chat").get("stream", True))

    # ---- 技能 ---------------------------------------------------------
    def skill_enabled(self, skill_id: str, default: bool = True) -> bool:
        for s in self._data.get("skills") or []:
            if not isinstance(s, dict):
                continue  # 历史脏数据（字符串元素）不能让设置页/调度器崩掉
            if s.get("id") == skill_id:
                return bool(s.get("enabled", default))
        return default

    def set_skill_enabled(self, skill_id: str, enabled: bool) -> None:
        skills = [s for s in (self._data.get("skills") or []) if isinstance(s, dict)]
        found = False
        for s in skills:
            if s.get("id") == skill_id:
                s["enabled"] = enabled
                found = True
        if not found:
            skills.append({"id": skill_id, "name": skill_id, "enabled": enabled})
        self.set("skills", skills)
        self.save()

    # ---- 项目 ---------------------------------------------------------
    def get_projects(self) -> list[dict]:
        return self._data.get("projects", [])

    def add_project(self, name: str) -> dict:
        color = PROJECT_COLORS[len(self.get_projects()) % len(PROJECT_COLORS)]
        project = {"id": uuid.uuid4().hex[:8], "name": name, "color": color}
        self._data.setdefault("projects", []).append(project)
        self.save()
        return project

    def remove_project(self, project_id: str) -> bool:
        projects = self.get_projects()
        if len(projects) <= 1:
            return False
        self._data["projects"] = [p for p in projects if p.get("id") != project_id]
        self.save()
        return True

    def rename_project(self, project_id: str, name: str) -> None:
        for p in self.get_projects():
            if p.get("id") == project_id:
                p["name"] = name
        self.save()

    # ---- 话题（会话） --------------------------------------------------
    def get_sessions(self, project_id: str | None = None) -> list[dict]:
        sessions = self._data.get("sessions", [])
        if project_id is None:
            return sessions
        return [s for s in sessions if s.get("project_id") == project_id]

    def find_session(self, session_id: str) -> dict | None:
        for s in self._data.get("sessions", []):
            if s.get("id") == session_id:
                return s
        return None

    def find_session_by_contact(self, contact: str) -> dict | None:
        for s in self._data.get("sessions", []):
            if s.get("contact") == contact:
                return s
        return None

    def add_session(self, project_id: str, title: str, contact: str | None = None) -> dict:
        session = {
            "id": uuid.uuid4().hex[:8],
            "project_id": project_id,
            "title": title,
            "contact": contact,
            "created_at": clock.now().isoformat(timespec="seconds"),
        }
        self._data.setdefault("sessions", []).append(session)
        self.save()
        return session

    def remove_session(self, session_id: str) -> None:
        sessions = [s for s in self._data.get("sessions", []) if s.get("id") != session_id]
        self._data["sessions"] = sessions
        self.save()
