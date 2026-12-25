"""数据备份 / 恢复 / 保留期清理 / Markdown 导出。"""
from __future__ import annotations

import calendar
import json
import logging
import os
import re
import shutil
import struct
import zipfile
from datetime import datetime
from pathlib import Path

import pyzipper

from .. import paths, secret_store
from ..config import SECRET_PLACEHOLDER, Config
from . import activity
from .clock import clock
from .redact import redact_url_credentials

log = logging.getLogger(__name__)

_BACKUP_PREFIX = "yeccsh_backup"

# 恢复时的基本防护：条目数 / 解压总字节上限（防止备份包把磁盘撑满）
_MAX_RESTORE_ENTRIES = 10000
_MAX_RESTORE_BYTES = 2 * 1024 * 1024 * 1024
_MAX_CONFIG_BYTES = 32 * 1024 * 1024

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


def _entry_count_hint(path: Path) -> int | None:
    """不解析中央目录，直接从 EOCD / ZIP64 EOCD 读条目总数。

    解析不到就返回 None（交给后续常规检查），不因为探测失败拒绝正常备份。
    """
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            f.seek(max(0, size - 65557 - 56))
            tail = f.read()
            index = tail.rfind(b"PK\x05\x06")
            if index < 0:
                return None
            total = struct.unpack_from("<H", tail, index + 10)[0]
            if total != 0xFFFF:          # 不是 ZIP64 的哨兵值
                return int(total)
            locator = tail.rfind(b"PK\x06\x07", 0, index)
            if locator < 0:
                return None
            offset = struct.unpack_from("<Q", tail, locator + 8)[0]
            f.seek(offset)
            record = f.read(56)
            if len(record) < 40 or not record.startswith(b"PK\x06\x06"):
                return None
            return int(struct.unpack_from("<Q", record, 32)[0])
    except (OSError, struct.error):
        return None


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


def _seal_in_place(holder: dict, key: str) -> None:
    """把明文密钥就地换成落盘格式；空串、占位符、已是密文的原样保留。"""
    value = holder.get(key)
    if not isinstance(value, str) or not value or value == SECRET_PLACEHOLDER:
        return
    if not secret_store.is_sealed(value):
        holder[key] = secret_store.seal(value)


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
    def backup_today(self, tag: str = "manual", *, fallback_password: str = "") -> Path:
        """把当前配置 + 数据目录打包成一个 zip 备份（配置中的密钥会被打码）。"""
        settings = self.config.section("backup")
        password = fallback_password
        if settings.get("encrypt"):
            password = settings.get("password") or ""
            if not password:
                raise ValueError("已启用备份加密，请先设置备份密码。")
        ts = clock.now().strftime("%Y%m%d_%H%M%S_%f")
        target = self.backup_dir() / f"{_BACKUP_PREFIX}_{tag}_{ts}.zip"
        # 先写 .part，成功后再改名：中断时不会留下一个「像有效备份」的坏 zip
        part = target.with_name(target.name + ".part")
        try:
            self._write_archive(part, password)
            os.replace(part, target)
        except Exception:
            part.unlink(missing_ok=True)
            raise
        activity.log_activity("system", "backup", f"备份数据：{target.name}")
        log.info("已生成备份：%s", target)
        return target

    def _redacted_config(self) -> str:
        """密钥和本机 MCP 授权不随备份迁移，包括已加密的备份。"""
        data = json.loads(json.dumps(self.config.data))
        data.pop("mcp", None)
        data.get("backup", {}).pop("password", None)
        redacted = False
        for _, holder, key in Config._secret_entries(data):
            if holder.get(key):
                holder[key] = SECRET_PLACEHOLDER
                redacted = True
        telegram = data.get("telegram")
        if isinstance(telegram, dict):
            proxy = str(telegram.get("proxy") or "")
            if proxy and redact_url_credentials(proxy) != proxy:
                # 代理地址可能写成 socks5://user:password@host:port：整段打码，
                # 恢复时再从当前配置补回，避免凭据进备份文件
                telegram["proxy"] = SECRET_PLACEHOLDER
                redacted = True
        data["_redacted"] = redacted
        return json.dumps(data, ensure_ascii=False, indent=2)

    def _write_archive(self, target: Path, password: str) -> None:
        include_knowledge = bool(self.config.section("backup").get("include_knowledge", True))
        backup_root = self.backup_dir().absolute()
        writer = pyzipper.AESZipFile if password else zipfile.ZipFile
        with writer(target, "w", zipfile.ZIP_DEFLATED) as zf:
            if password:
                zf.setpassword(password.encode("utf-8"))
                zf.setencryption(pyzipper.WZ_AES, nbits=256)
            if paths.config_file().exists():
                zf.writestr("config.json", self._redacted_config())
            data_root = paths.data_dir()
            if data_root.exists():
                for p in sorted(data_root.rglob("*")):
                    if not p.is_file() or p.name.endswith((".tmp", ".part")):
                        continue
                    if p.absolute().is_relative_to(backup_root):
                        # 用户把备份目录设到了 data/ 里：不能把正在写的 .part
                        # 和旧备份再打包进去，否则备份会自我膨胀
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
    @staticmethod
    def is_encrypted(archive_path: str | Path) -> bool:
        archive = Path(archive_path)
        if not archive.exists():
            raise FileNotFoundError(f"备份文件不存在：{archive}")
        if not zipfile.is_zipfile(archive):
            raise zipfile.BadZipFile(f"不是有效的备份文件：{archive.name}")
        count = _entry_count_hint(archive)
        if count is not None and count > _MAX_RESTORE_ENTRIES:
            raise RuntimeError(f"备份包条目过多（{count} 个，上限 {_MAX_RESTORE_ENTRIES}）")
        with zipfile.ZipFile(archive) as zf:
            return any(info.flag_bits & 1 for info in zf.infolist())

    def restore(self, archive_path: str | Path, restore_config: bool = False,
                *, password: str | None = None) -> Path:
        """从备份恢复数据，返回恢复前生成的安全备份路径。

        只接受 `data/` 下的文件，以及根部的 `config.json`
        （仅显式 restore_config=True 时替换设置）。其它条目
        一律跳过并记入报告 —— 备份包不能把文件写到数据目录之外，
        否则 Config.json / telegram.session.enc 之类能绕过保护覆盖真实数据。

        先在 staging 目录里完整解压，全部成功后才逐个原子替换到数据目录；
        替换前把原有的同名文件挪进 staging/previous，任何一步失败都先回滚
        再抛异常，所以中途失败时原数据毫发无损，不会出现「恢复了一半」。

        默认只补回缺失的项目和话题，保留当前所有设置。
        结束后请调用 MessageStore.reload() 与 KnowledgeService.reset_cache()。
        """
        archive = Path(archive_path)
        encrypted = self.is_encrypted(archive)
        if encrypted:
            if password is None:
                password = self.config.section("backup").get("password")
            if not password:
                raise ValueError("该备份已加密，请输入备份密码。")
        data_root = paths.data_dir()
        data_root_resolved = data_root.resolve()
        staging = paths.app_data_dir() / f"restore_staging_{os.getpid()}"
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)
        new_dir = staging / "new"                  # 待落地的文件（相对 data/ 的路径）
        previous_dir = staging / "previous"        # 被换掉的原文件，回滚用

        restored = 0
        skipped = 0
        extracted = 0
        warnings: list[str] = []
        config_payload: str | None = None
        catalog: dict | None = None
        reader = pyzipper.AESZipFile if encrypted else zipfile.ZipFile
        try:
            with reader(archive, "r") as zf:
                if encrypted:
                    zf.setpassword(password.encode("utf-8"))
                infos = [info for info in zf.infolist() if not info.is_dir()]
                self._check_limits(infos)
                for info in infos:
                    rel = _safe_relative(info.filename)
                    if rel is None:
                        log.warning("跳过不安全的备份条目：%s", info.filename)
                        warnings.append(f"跳过不安全条目：{info.filename}")
                        skipped += 1
                        continue
                    parts = rel.parts
                    if parts[0].lower() == "config.json" and len(parts) == 1:
                        if info.file_size > _MAX_CONFIG_BYTES:
                            raise ValueError("备份配置超过 32 MB，已放弃恢复。")
                        try:
                            payload = zf.read(info).decode("utf-8-sig")
                        except (OSError, ValueError, zipfile.BadZipFile) as exc:
                            log.warning("读取备份配置失败：%s", exc)
                            raise RuntimeError(
                                f"读取备份里的配置失败（{info.filename}）：{exc}；"
                                "已放弃恢复，原数据未改动"
                            ) from exc
                        if restore_config:
                            config_payload = self._restore_secrets(payload)
                        else:
                            catalog = json.loads(payload)
                            if not isinstance(catalog, dict):
                                raise ValueError("备份配置格式错误")
                        continue
                    if parts[0].lower() != "data" or len(parts) < 2:
                        # 数据目录之外的东西一律不写（telegram.session.enc 等凭据就放在那里）
                        log.warning("跳过数据目录之外的备份条目：%s", info.filename)
                        warnings.append(f"跳过数据目录之外的条目：{info.filename}")
                        skipped += 1
                        continue
                    rel_data = Path(*parts[1:])
                    if not (data_root / rel_data).resolve().is_relative_to(data_root_resolved):
                        log.warning("跳过越界的备份条目：%s", info.filename)
                        warnings.append(f"跳过越界条目：{info.filename}")
                        skipped += 1
                        continue
                    staged = new_dir / rel_data
                    try:
                        staged.parent.mkdir(parents=True, exist_ok=True)
                        with zf.open(info) as src, open(staged, "wb") as dst:
                            shutil.copyfileobj(src, dst)
                    except (OSError, ValueError, zipfile.BadZipFile) as exc:
                        log.warning("解压条目失败（%s）：%s", info.filename, exc)
                        raise RuntimeError(
                            f"解压备份失败（{info.filename}）：{exc}；已放弃恢复，原数据未改动"
                        ) from exc
                    # zip 头部声明的长度可以撒谎，按真实解压出的字节再核一次上限
                    extracted += staged.stat().st_size
                    if extracted > _MAX_RESTORE_BYTES:
                        raise RuntimeError(
                            f"备份包解压后过大（已超过 {_MAX_RESTORE_BYTES} 字节），"
                            "已放弃恢复，原数据未改动"
                        )

            # 全部解压成功后再备份本机数据。恢复加密包时，安全备份也需加密。
            safety = self.backup_today(
                "pre_restore", fallback_password=password if encrypted else ""
            )
            with self.config._lock:
                additions = self._missing_catalog(catalog) if catalog else {}
                restored = self._apply(new_dir, previous_dir, data_root, config_payload, additions)
        except (pyzipper.BadZipFile, RuntimeError) as exc:
            if isinstance(exc, pyzipper.BadZipFile) or str(exc).startswith("Bad password for file"):
                raise ValueError("备份密码不正确或压缩包损坏，已放弃恢复。") from exc
            raise
        finally:
            shutil.rmtree(staging, ignore_errors=True)

        self.last_report = {"restored": restored, "skipped": skipped,
                            "warnings": warnings[:10], "archive": archive.name}
        activity.log_activity("system", "restore",
                              f"恢复备份：{archive.name}（{restored} 个文件，跳过 {skipped} 个）")
        log.info("恢复完成：%s，写入 %d 个文件，跳过 %d 个", archive.name, restored, skipped)
        return safety

    def _missing_catalog(self, incoming: dict) -> dict:
        """只合并已知的项目和话题字段。相同 ID 优先保留本机记录。"""
        additions = {}
        for section, fields in (
            ("projects", ("id", "name", "color")),
            ("sessions", ("id", "project_id", "title", "contact", "created_at", "source", "chat_id")),
        ):
            rows = incoming.get(section, [])
            if not isinstance(rows, list):
                raise ValueError(f"备份目录格式错误（{section}）")
            current = self.config.get(section, [])
            known = {row["id"] for row in current if row.get("id")}
            missing = []
            for row in rows:
                ident = row.get("id") if isinstance(row, dict) else None
                if not isinstance(ident, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", ident):
                    raise ValueError(f"备份目录标识无效（{section}）")
                if ident in known:
                    continue
                record = {k: row[k] for k in fields if k in row}
                if any(not isinstance(v, str) and not (k == "contact" and v is None)
                       for k, v in record.items()):
                    raise ValueError(f"备份目录字段无效（{section}）")
                if section == "projects" and "keywords" in row:
                    keywords = row["keywords"]
                    if not isinstance(keywords, list) or not all(isinstance(k, str) for k in keywords):
                        raise ValueError("备份项目关键词无效")
                    record["keywords"] = keywords
                if section == "sessions" and not record.get("project_id"):
                    raise ValueError("备份话题缺少项目标识")
                known.add(ident)
                missing.append(record)
            if missing:
                additions[section] = current + missing
        return additions

    @staticmethod
    def _check_limits(infos: list[zipfile.ZipInfo]) -> None:
        """条目数 / 解压总字节数上限：超限直接拒绝，避免备份包把磁盘撑满。"""
        if len(infos) > _MAX_RESTORE_ENTRIES:
            raise RuntimeError(
                f"备份包条目过多（{len(infos)} 个，上限 {_MAX_RESTORE_ENTRIES}），"
                "已放弃恢复，原数据未改动"
            )
        total = sum(max(0, info.file_size) for info in infos)
        if total > _MAX_RESTORE_BYTES:
            raise RuntimeError(
                f"备份包解压后过大（{total} 字节，上限 {_MAX_RESTORE_BYTES}），"
                "已放弃恢复，原数据未改动"
            )

    def _apply(self, new_dir: Path, previous_dir: Path, data_root: Path,
               config_payload: str | None, catalog: dict) -> int:
        """把 staging 里的文件原子替换到位，返回实际写入的文件数。

        替换前先把已存在的目标文件挪进 previous/（保留相对路径）；
        任何一步失败都把 previous/ 里的文件挪回去，再抛出原异常。
        """
        applied: list[Path] = []
        stashed: list[tuple[Path, Path]] = []

        def replace_with(source: Path, target: Path, key: Path) -> None:
            target.parent.mkdir(parents=True, exist_ok=True)
            keep = previous_dir / key
            if target.exists():
                keep.parent.mkdir(parents=True, exist_ok=True)
                os.replace(target, keep)
                stashed.append((target, keep))
            os.replace(source, target)
            applied.append(target)

        try:
            for source in sorted(new_dir.rglob("*")):
                if not source.is_file():
                    continue
                rel = source.relative_to(new_dir)
                replace_with(source, data_root / rel, Path("data") / rel)
            if config_payload is not None:
                staged = previous_dir.parent / "config.new"
                staged.write_text(config_payload, encoding="utf-8")
                replace_with(staged, paths.config_file(), Path("config.json"))
            elif catalog:
                # 配置是最后一步；Config.save 自带原子替换，失败时还原内存与数据文件。
                previous = {key: self.config.get(key) for key in catalog}
                self.config.update(catalog)
                try:
                    self.config.save()
                except Exception:
                    self.config.update(previous)
                    raise
        except Exception:
            for target in reversed(applied):
                try:
                    target.unlink(missing_ok=True)
                except OSError as exc:
                    log.error("回滚失败（删除 %s）：%s", target, exc)
            for target, keep in reversed(stashed):
                try:
                    os.replace(keep, target)
                except OSError as exc:
                    log.error("回滚失败（还原 %s）：%s", target, exc)
            raise
        return len(applied) + bool(catalog)

    def _restore_secrets(self, payload: str) -> str:
        """复用本机受保护的凭据，旧版备份中的明文密钥重新加密。"""
        incoming = json.loads(payload)
        if not isinstance(incoming, dict):
            raise ValueError("备份配置格式错误")
        # 本机权限及加密选项不从备份导入。直接沿用受保护的落盘格式。
        current = self.config._sealed_payload()
        incoming["mcp"] = current["mcp"]
        incoming["backup"] = current["backup"]
        incoming["privacy"] = current["privacy"]
        Config._validate(incoming)
        if current["wechat"].get("activation_code"):
            incoming.setdefault("wechat", {})["activation_code"] = current["wechat"]["activation_code"]
        known = {ident: holder.get(key, "")
                 for ident, holder, key in Config._secret_entries(current)}
        for ident, holder, key in Config._secret_entries(incoming):
            if holder.get(key) == SECRET_PLACEHOLDER:
                holder[key] = known.get(ident, "")
            _seal_in_place(holder, key)
            if current["privacy"].get("require_dpapi") and holder.get(key):
                secret_store.require_protected(holder[key])
        telegram = incoming.get("telegram")
        if isinstance(telegram, dict) and telegram.get("proxy") == SECRET_PLACEHOLDER:
            telegram["proxy"] = self.config.section("telegram").get("proxy") or ""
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
