"""数据备份 / 恢复 / 保留期清理 / Markdown 导出。"""
from __future__ import annotations

import calendar
import json
import logging
import os
import re
import shutil
import zipfile
from datetime import datetime
from pathlib import Path

from .. import paths
from ..config import SECRET_PLACEHOLDER, Config
from . import activity
from .clock import clock

log = logging.getLogger(__name__)

_BACKUP_PREFIX = "yeccsh_backup"

# Windows 保留设备名，作为文件名写不进去（或被吞掉）
_RESERVED_NAME = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$", re.IGNORECASE)


def describe_error(exc: Exception) -> str:
    """把数据操作异常转成对用户可读的提示。"""
    return (
        f"{exc}\n\n"
        "可能原因：\n"
        "- 目标目录不存在或没有写权限（可在 设置 → 数据设置 中更换位置）\n"
        "- 磁盘空间不足\n"
        "- 文件正被其他程序占用"
    )


def _months_ago(now: datetime, months: int) -> datetime:
    """按日历月回退，避免「30 天/月」在长周期上累积误差。"""
    total = now.year * 12 + (now.month - 1) - months
    year, month = divmod(total, 12)
    day = min(now.day, calendar.monthrange(year, month + 1)[1])
    return now.replace(year=year, month=month + 1, day=day)


def _safe_relative(name: str) -> Path | None:
    """校验压缩包内的相对路径，拒绝一切花样越界与 Windows 特例。"""
    if not name or "\x00" in name:
        return None
    rel = Path(name.replace("\\", "/"))
    if rel.is_absolute() or rel.drive or rel.root:
        return None
    for part in rel.parts:
        if part in ("", ".", ".."):
            return None
        if ":" in part:                     # 备用数据流 / 盘符
            return None
        if part != part.rstrip(" ."):       # 尾随点号/空格会被 Windows 规范化后覆盖别的文件
            return None
        if any(ord(ch) < 32 for ch in part):
            return None
        if _RESERVED_NAME.match(part):      # CON / NUL / COM1 ...
            return None
    return rel


class BackupService:
    def __init__(self, config: Config):
        self.config = config
        # 最近一次恢复的报告，供界面展示
        self.last_report: dict = {}

    def backup_dir(self) -> Path:
        """本地备份位置：优先使用用户配置，否则用默认目录。"""
        configured = self.config.section("backup").get("dir", "")
        p = Path(configured) if configured else paths.backups_dir()
        p.mkdir(parents=True, exist_ok=True)
        return p

    # ---- 备份 ----------------------------------------------------------
    def backup_today(self, tag: str = "manual") -> Path:
        """把当前配置 + 数据目录打包成一个 zip 备份（配置中的密钥会被打码）。"""
        ts = clock.now().strftime("%Y%m%d_%H%M%S")
        target = self.backup_dir() / f"{_BACKUP_PREFIX}_{tag}_{ts}.zip"
        # 先写 .part，成功后再改名：中断时不会留下一个「像有效备份」的坏 zip
        part = target.with_name(target.name + ".part")
        try:
            self._write_archive(part)
            os.replace(part, target)
        except Exception:
            part.unlink(missing_ok=True)
            raise
        activity.log_activity("system", "backup", f"备份数据：{target.name}")
        log.info("已生成备份：%s", target)
        return target

    def _redacted_config(self) -> str:
        """导出配置并打码敏感字段（API Key / Telegram api_hash 不写进备份文件）。"""
        data = json.loads(json.dumps(self.config.data))
        redacted = False
        for provider in data.get("providers") or []:
            if provider.get("api_key"):
                provider["api_key"] = SECRET_PLACEHOLDER
                redacted = True
        telegram = data.get("telegram")
        if isinstance(telegram, dict) and telegram.get("api_hash"):
            telegram["api_hash"] = SECRET_PLACEHOLDER
            redacted = True
        data["_redacted"] = redacted
        return json.dumps(data, ensure_ascii=False, indent=2)

    def _write_archive(self, target: Path) -> None:
        include_knowledge = bool(self.config.section("backup").get("include_knowledge", True))
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
            if paths.config_file().exists():
                zf.writestr("config.json", self._redacted_config())
            data_root = paths.data_dir()
            if data_root.exists():
                for p in sorted(data_root.rglob("*")):
                    if not p.is_file() or p.name.endswith(".tmp"):
                        continue
                    rel = p.relative_to(data_root)
                    if not include_knowledge and rel.parts and rel.parts[0] == "knowledge" \
                            and rel.name != "manifest.json":
                        # 排除知识库原件（可能很大），但清单必须留下，否则恢复后列表全空
                        continue
                    zf.write(p, str(Path("data") / rel))

    def list_backups(self) -> list[Path]:
        def mtime(p: Path) -> float:
            try:
                return p.stat().st_mtime
            except OSError:
                return 0.0

        return sorted(
            (p for p in self.backup_dir().glob(f"{_BACKUP_PREFIX}_*.zip")
             if not p.name.endswith(".part")),
            key=mtime,
            reverse=True,
        )

    # ---- 恢复 ----------------------------------------------------------
    def restore(self, archive_path: str | Path, restore_config: bool = False) -> Path:
        """从备份恢复数据，返回恢复前生成的安全备份路径。

        先在 staging 目录里完整解压，全部成功后才逐个原子替换到数据目录；
        中途失败时原数据毫发无损，不会出现「恢复了一半」的半截文件。

        restore_config=False（默认）时不覆盖当前配置，避免误伤 API Key 等设置。
        结束后请调用 MessageStore.reload() 与 KnowledgeService.reset_cache()。
        """
        archive = Path(archive_path)
        if not archive.exists():
            raise FileNotFoundError(f"备份文件不存在：{archive}")
        if not zipfile.is_zipfile(archive):
            raise zipfile.BadZipFile(f"不是有效的备份文件：{archive.name}")
        safety = self.backup_today("pre_restore")
        root = paths.app_data_dir()
        staging = root / f"restore_staging_{os.getpid()}"
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)

        restored = 0
        skipped = 0
        warnings: list[str] = []
        config_payload: str | None = None
        try:
            with zipfile.ZipFile(archive, "r") as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    rel = _safe_relative(info.filename)
                    if rel is None:
                        log.warning("跳过不安全的备份条目：%s", info.filename)
                        warnings.append(f"跳过不安全条目：{info.filename}")
                        skipped += 1
                        continue
                    try:
                        if rel.parts[0] == "config.json":
                            if restore_config:
                                payload = zf.read(info).decode("utf-8", "ignore")
                                config_payload = self._restore_secrets(payload)
                            continue
                        target = staging / rel
                        if not target.resolve().is_relative_to(staging.resolve()):
                            log.warning("跳过越界的备份条目：%s", info.filename)
                            warnings.append(f"跳过越界条目：{info.filename}")
                            skipped += 1
                            continue
                        target.parent.mkdir(parents=True, exist_ok=True)
                        with zf.open(info) as src, open(target, "wb") as dst:
                            shutil.copyfileobj(src, dst)
                        restored += 1
                    except (OSError, ValueError, zipfile.BadZipFile) as exc:
                        log.warning("解压条目失败（%s）：%s", info.filename, exc)
                        raise RuntimeError(
                            f"解压备份失败（{info.filename}）：{exc}；已放弃恢复，原数据未改动"
                        ) from exc

            # 全部解压成功后才动原数据
            for staged in staging.rglob("*"):
                if not staged.is_file():
                    continue
                rel = staged.relative_to(staging)
                target = root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(staged, target)
            if config_payload is not None:
                (root / "config.json").write_text(config_payload, encoding="utf-8")
        finally:
            shutil.rmtree(staging, ignore_errors=True)

        self.last_report = {"restored": restored, "skipped": skipped,
                            "warnings": warnings[:10], "archive": archive.name}
        activity.log_activity("system", "restore",
                              f"恢复备份：{archive.name}（{restored} 个文件，跳过 {skipped} 个）")
        log.info("恢复完成：%s，写入 %d 个文件，跳过 %d 个", archive.name, restored, skipped)
        return safety

    def _restore_secrets(self, payload: str) -> str:
        """把备份中被占位符替换的密钥，用当前配置里同一条目的密钥补回。"""
        try:
            incoming = json.loads(payload)
        except (json.JSONDecodeError, ValueError):
            return payload
        if not isinstance(incoming, dict):
            return payload
        current = {
            (p.get("id") or p.get("name") or ""): (p.get("api_key") or "")
            for p in (self.config.get("providers") or [])
        }
        for provider in incoming.get("providers") or []:
            if provider.get("api_key") != SECRET_PLACEHOLDER:
                continue
            key = provider.get("id") or provider.get("name") or ""
            provider["api_key"] = current.get(key, "")
        incoming.pop("_redacted", None)
        return json.dumps(incoming, ensure_ascii=False, indent=2)

    # ---- 清理 ----------------------------------------------------------
    def prune(self, months: int) -> int:
        """清理超过保留期的备份，返回删除数量。months<=0 表示不清理。"""
        if not months or months <= 0:
            return 0
        cutoff = _months_ago(clock.now(), months)
        removed = 0
        for p in self.list_backups():
            try:
                mtime = datetime.fromtimestamp(p.stat().st_mtime)
            except OSError:
                continue
            if mtime < cutoff:
                try:
                    p.unlink()
                    removed += 1
                    log.info("已清理过期备份：%s", p.name)
                except OSError as exc:
                    log.warning("清理备份失败（%s）：%s", p.name, exc)
        return removed

    # ---- 导出 ----------------------------------------------------------
    def export_markdown(self, dest: str | Path | None = None,
                        include_messages: bool = True) -> Path:
        """导出活动记录（可选）：项目 → 分类树状 Markdown + 话题对话记录。"""
        from .messages import MessageStore
        from .summarize import build_tree, render_markdown

        if dest is None:
            dest = paths.app_data_dir() / f"yeccsh_export_{clock.now():%Y%m%d_%H%M%S}.md"
        dest = Path(dest)
        projects = self.config.get("projects", [])
        entries = activity.read_activities()
        tree = build_tree(entries, projects)
        sections = [render_markdown(tree, "yeccsh 数据导出", projects)]

        if include_messages:
            store = MessageStore()
            sessions = self.config.get("sessions") or []
            if sessions:
                sections.append(self._render_transcripts(store, sessions, projects))

        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("\n\n".join(sections), encoding="utf-8")
        activity.log_activity("system", "export", f"导出 Markdown：{dest}")
        log.info("已导出 Markdown：%s", dest)
        return dest

    def _render_transcripts(self, store, sessions: list[dict], projects: list[dict]) -> str:
        from .summarize import project_name

        lines = ["# 话题对话记录", ""]
        by_project: dict[str, list[dict]] = {}
        for s in sessions:
            by_project.setdefault(s.get("project_id") or "default", []).append(s)
        for pid, items in sorted(by_project.items()):
            lines.append(f"## {project_name(projects, pid)}")
            lines.append("")
            for s in items:
                records = store.load(s.get("id") or "")
                title = s.get("title") or "未命名"
                created = (s.get("created_at") or "").replace("T", " ")
                lines.append(f"### {title}（{created}，{len(records)} 条）")
                lines.append("")
                for r in records:
                    ts = (r.get("ts") or "").replace("T", " ")
                    who = _speaker(r)
                    content = (r.get("content") or "").replace("\n", " ").strip()
                    img = r.get("img")
                    suffix = f"（图片：{img}）" if img else ""
                    lines.append(f"- `{ts}` **{who}**：{content}{suffix}")
                lines.append("")
        return "\n".join(lines)


def _speaker(record: dict) -> str:
    direction = record.get("direction")
    if direction == "me":
        return "我"
    if direction == "assistant":
        return "助手"
    if direction == "out":
        return f"我 → {record.get('sender') or record.get('chat') or ''}"
    return record.get("sender") or record.get("chat") or "对方"
