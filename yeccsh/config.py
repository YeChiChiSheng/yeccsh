"""配置管理：JSON 持久化 + 默认值合并 + 损坏文件保护。"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from . import paths, secret_store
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
        "encrypt": False,
        "password": "",
        "include_knowledge": True,   # 备份是否包含知识库原件（文件很大时可关掉）
    },
    "privacy": {
        # 关闭后不再把消息正文写进活动日志（消息本身仍会保存到话题记录）
        "log_message_content": True,
        "require_dpapi": False,
    },
    "chat": {
        "history_turns": 10,   # 每轮对话携带的历史轮数
        "stream": True,        # 流式输出
    },
    "mcp": {
        "servers": [],
        "server_enabled": False,
        "shared_projects": [],
    },
    "tools": {
        "auto_knowledge": True,
        "all_projects": False,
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
        "last_sync_at": "",        # 上次历史补同步的水位线（避免重复入库）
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
        # wxautox4 激活码套餐（密钥，落盘走 DPAPI 加密）
        "activation_code": "",
    },
    "ui": {
        # 首次运行向导是否已经走过（点「稍后配置」也算走过，避免每次启动都弹）
        "onboarded": False,
        # 微信授权提醒窗口是否已经展示过（只提醒一次，关闭不等于退出软件）
        "wxauto_notice_shown": False,
    },
    "update": {
        "repo": "YeChiChiSheng/yeccsh",   # GitHub 仓库；空 = 不检查
        "check_on_start": False,  # 启动时检查（默认关，避免无谓联网）
    },
}


class Config:
    def __init__(self, path: Path | None = None):
        self._path = Path(path) if path else paths.config_file()
        # 锁必须先建：迁移明文密钥时会调用 save()，而 save() 要拿这把锁（RLock 可重入）
        self._lock = threading.RLock()
        self.load_error = ""
        self._needs_sealing = False
        self._undecryptable: dict[tuple[str, str], str] = {}
        self._data = self._load()
        self._ensure_skills()
        if self._needs_sealing:
            self._migrate_secrets()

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
        self._needs_sealing = False
        if not self._path.exists():
            return data
        try:
            # utf-8-sig：编辑器另存为「UTF-8 带 BOM」时不能把整份配置判成损坏
            raw = self._path.read_text(encoding="utf-8-sig")
            loaded = json.loads(raw)
            if not isinstance(loaded, dict):
                raise ValueError("配置根节点必须是 JSON 对象")
            self._merge(data, loaded)
            self._validate(data)
            # 盘上是密文，内存里必须是明文（调用方都按明文用）
            self._needs_sealing = self._unseal_secrets(data)
        except Exception as exc:
            # 损坏的配置先改名留档（绝不静默覆盖用户数据），再回退默认值
            data = json.loads(json.dumps(DEFAULTS))
            self._needs_sealing = False
            self._undecryptable.clear()
            self.load_error = self._quarantine(exc)
        return data

    # ---- 敏感字段的加密 / 解密 -----------------------------------------
    @staticmethod
    def _secret_entries(data: dict) -> list[tuple[tuple[str, str], dict, str]]:
        """列出模型、消息平台、备份和 MCP 的敏感字段。

        返回 (稳定标识, 所在字典, 键名)。标识用于把「解不开的密文」和条目对上；
        用户改名/换 id 后就不再对应，按重新填写处理，不恢复旧密文。
        """
        entries: list[tuple[tuple[str, str], dict, str]] = []
        for provider in data.get("providers") or []:
            if not isinstance(provider, dict):
                continue
            ident = str(provider.get("id") or provider.get("name") or "")
            entries.append((("provider", ident), provider, "api_key"))
        telegram = data.get("telegram")
        if isinstance(telegram, dict):
            entries.append((("telegram", ""), telegram, "api_hash"))
        wechat = data.get("wechat")
        if isinstance(wechat, dict):
            # 激活码套餐也算密钥：一样加密落盘，旧配置里的明文会自动迁移
            entries.append((("wechat", ""), wechat, "activation_code"))
        backup = data.get("backup")
        if isinstance(backup, dict):
            entries.append((("backup", ""), backup, "password"))
        servers = (data.get("mcp") or {}).get("servers")
        if isinstance(servers, list):
            for server in servers:
                if isinstance(server, dict) and server.get("id"):
                    ident = str(server["id"])
                    for field in ("token", "arguments"):
                        entries.append((("mcp_" + field, ident), server, field))
        return entries

    def _unseal_secrets(self, data: dict) -> bool:
        """把盘上的密文换成明文，返回「是否有字段仍以明文落盘」（需要迁移）。

        解不开的 `dpapi:` 密文（换了 Windows 用户/机器）不静默丢弃：内存里按空值
        处理（该模型即视为未配置），原密文记下来，下次保存时原样写回盘上，
        避免被一次无关的设置保存顺手抹掉。
        """
        pending = False
        for ident, holder, key in self._secret_entries(data):
            value = holder.get(key)
            if not isinstance(value, str) or not value:
                continue
            if secret_store.needs_sealing(value):
                pending = True
            try:
                holder[key] = secret_store.unseal(value)
            except secret_store.SecretError as exc:
                log.error("配置项 %s 无法解密（%s）：请在设置里重新填写", key, exc)
                holder[key] = ""
                self._undecryptable[ident] = value
                if ident[0].startswith("mcp_"):
                    # 不能用空参数或缺失的令牌启动先前授权的服务。
                    holder["enabled"] = False
                    holder["tools"] = []
        return pending

    def _sealed_payload(self) -> dict[str, Any]:
        """深拷贝一份配置，把敏感字段换成密文（内存里的明文不受影响）。"""
        payload = json.loads(json.dumps(self._data))
        for ident, holder, key in self._secret_entries(payload):
            value = holder.get(key)
            if not isinstance(value, str):
                continue
            if value:
                holder[key] = secret_store.seal(value)
                if (ident[0] == "backup" or ident[0].startswith("mcp_")
                        or self.section("privacy").get("require_dpapi")):
                    secret_store.require_protected(holder[key])
            elif ident in self._undecryptable:
                # 内存是空值但盘上有解不开的密文：原样留着，别把用户密钥写丢
                holder[key] = self._undecryptable[ident]
        return payload

    def _migrate_secrets(self) -> None:
        """旧配置里的明文密钥就地加密；失败只告警（下次保存会再试），不阻断启动。"""
        try:
            self.save()
            log.info("配置里的明文密钥已迁移为 DPAPI 密文")
        except Exception as exc:
            log.warning("迁移配置里的明文密钥失败（下次保存时再试）：%s", exc)

    @staticmethod
    def _validate(data: dict) -> None:
        """校验已知结构的类型：类型错就不是「能用」的配置，直接判为损坏。

        只校验 DEFAULTS 里已知的段与列表（未知的额外键原样放行，方便向前兼容），
        这样 providers/sessions 之类被写成非列表时，不会再在 models/设置页里崩掉。

        skills 是唯一的例外：历史上它的列表里混进过字符串元素（旧版本的脏数据），
        这些元素在 skill_enabled/set_skill_enabled 里本来就被跳过。若因此把整份配置
        判成损坏，用户会莫名其妙「设置全丢」，所以这里只就地过滤掉非法元素并告警。
        """
        for key, default in DEFAULTS.items():
            value = data.get(key, default)
            if isinstance(default, dict):
                # 已知配置段必须是对象，否则 section() 会静默吞成默认值
                if not isinstance(value, dict):
                    raise ValueError(f"配置字段类型不正确：{key}")
                # 段内标量（font_size / retention_months 等）逐个修正：
                # "12pt"、null 这类型错误会让启动或设置页直接崩
                Config._repair_scalars(value, default)
            elif isinstance(default, list):
                if not isinstance(value, list):
                    raise ValueError(f"配置字段类型不正确：{key}")
                if key == "skills":
                    cleaned = [s for s in value if isinstance(s, dict)]
                    if len(cleaned) != len(value):
                        log.warning(
                            "配置里的技能列表含 %d 条非法元素（应为对象），已丢弃",
                            len(value) - len(cleaned),
                        )
                        data[key] = cleaned
                elif any(not isinstance(i, dict) for i in value):
                    # 其它已知列表必须是对象数组（元素是字符串等脏数据一律判损坏）
                    raise ValueError(f"配置字段类型不正确：{key}")
            else:
                # 顶层标量（theme / font_family 等）
                fixed = Config._coerce_scalar(value, default)
                if type(fixed) is not type(value) or fixed != value:
                    log.warning("配置字段 %s 的值 %r 类型不正确，已修正为 %r",
                                key, value, fixed)
                data[key] = fixed

    @staticmethod
    def _repair_scalars(section: dict, defaults: dict) -> None:
        """把已知段里的标量修正成默认值的类型（无法转换就用默认值）。"""
        for key, default in defaults.items():
            if key not in section:
                continue
            value = section[key]
            if isinstance(default, dict):
                if not isinstance(value, dict):
                    raise ValueError(f"配置字段类型不正确：{key}")
                Config._repair_scalars(value, default)
                continue
            if isinstance(default, list):
                continue  # 列表由外层校验/整体替换
            fixed = Config._coerce_scalar(value, default)
            if type(fixed) is not type(value) or fixed != value:
                log.warning("配置字段 %s 的值 %r 类型不正确，已修正为 %r",
                            key, value, fixed)
            section[key] = fixed

    @staticmethod
    def _coerce_scalar(value: Any, default: Any) -> Any:
        """按默认值的类型修正标量；无法安全转换时回落到默认值。"""
        if isinstance(default, bool):
            return value if isinstance(value, bool) else default
        if isinstance(default, int):
            if isinstance(value, bool):
                return default
            if isinstance(value, int):
                return value
            if isinstance(value, float):
                return int(value) if value.is_integer() else default
            if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
                try:
                    return int(value.strip())
                except ValueError:
                    return default
            return default
        if isinstance(default, float):
            if isinstance(value, bool):
                return default
            if isinstance(value, (int, float)):
                return float(value)
            if isinstance(value, str):
                try:
                    return float(value.strip())
                except ValueError:
                    return default
            return default
        if isinstance(default, str):
            return value if isinstance(value, str) else default
        return value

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
            # 写盘用的是「密钥已加密」的副本：.tmp 与 config.json 里都不会出现明文
            payload = self._sealed_payload()
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False, indent=2)
                    # 先落盘到磁盘再改名，断电时不会留下空文件或半截文件
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self._path)
            except Exception:
                # 写盘失败：删掉 .tmp，原 config.json 保持不动
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    log.warning("清理临时配置文件失败：%s", tmp, exc_info=True)
                raise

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

    def project_for_contact(self, contact: str) -> str:
        """优先按关键词匹配。默认项目被删除后，改用第一个现存项目。"""
        projects = self.get_projects()
        for project in projects:
            keywords = project.get("keywords") or [project.get("name", "")]
            if contact and any(k and k in contact for k in keywords):
                return project["id"]
        if projects and not any(p.get("id") == "default" for p in projects):
            return projects[0]["id"]
        return "default"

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
        # 以后用旧备份补回此项目时，需要重新获得共享授权。
        shared = self.section("mcp").get("shared_projects")
        if isinstance(shared, list) and project_id in shared:
            self.update_section("mcp", shared_projects=[p for p in shared if p != project_id])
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

    def find_session_by_contact(self, contact: str, *, source: str = "",
                                chat_id: str = "") -> dict | None:
        """有会话 ID 时按平台和 ID 识别，不能凭同名认领旧版的无来源记录。"""
        for s in self._data.get("sessions", []):
            if source and s.get("source") != source:
                continue
            if source and (chat_id or s.get("chat_id")):
                if chat_id == s.get("chat_id"):
                    return s
            elif s.get("contact") == contact:
                return s
        return None

    def add_session(self, project_id: str, title: str, contact: str | None = None, *,
                    source: str = "", chat_id: str = "") -> dict:
        session = {
            "id": uuid.uuid4().hex[:8],
            "project_id": project_id,
            "title": title,
            "contact": contact,
            "created_at": clock.now().isoformat(timespec="seconds"),
        }
        if source:
            session["source"] = source
            if chat_id:
                session["chat_id"] = chat_id
        with self._lock:
            self._data.setdefault("sessions", []).append(session)
            self.save()
        return session

    def remove_session(self, session_id: str) -> None:
        with self._lock:
            sessions = [s for s in self._data.get("sessions", []) if s.get("id") != session_id]
            self._data["sessions"] = sessions
            self.save()
