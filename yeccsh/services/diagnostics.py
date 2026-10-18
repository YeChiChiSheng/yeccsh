"""导出诊断包：环境信息 + 脱敏后的配置 + 脱敏后的日志。

发行版用户反馈问题需要日志与环境，但日志里可能夹着 API Key，配置里有密钥与
手机号，数据目录里还有消息正文和知识库原件。这个模块只打包「排障够用」的部分：

- `environment.txt`：版本、Python、平台、是否冻结、依赖版本 —— 全是可以公开的；
- `config.redacted.json`：配置结构（模型名、base_url、主题、工具开关……），
  密钥字段先显式清空，再对整段文本过一遍 `redact_secrets()` 兜底；
- `logs/`：`paths.logs_dir()` 下的 `*.log` 与轮转文件，逐个脱敏后写入；
- `manifest.txt`：打包清单（含被跳过的文件），方便对方确认收到了什么。

**不会**打包 `data/`（消息、知识库、备份、图片、活动记录）。任何一个超过
`MAX_LOG_BYTES` 的日志文件会被跳过并写进 manifest，不做截断。
"""
from __future__ import annotations

import importlib.metadata
import json
import logging
import os
import platform
import re
import sys
import zipfile
from pathlib import Path

from .. import __version__, paths
from ..config import Config
from .clock import clock
from .redact import redact_secrets

log = logging.getLogger(__name__)

# 单个日志文件的上限：超过就跳过（诊断不需要几百 MB 的日志，也避免 zip 卡住）
MAX_LOG_BYTES = 5 * 1024 * 1024
# 日志总量提示阈值：超过时界面先问一句再导（同步导出，避免用户以为卡死）
WARN_LOG_BYTES = 50 * 1024 * 1024

# 排障时最常看的依赖（缺失不算错误，写成「未安装」即可）
_DEPENDENCIES = (
    ("PySide6", "PySide6"),
    ("APScheduler", "APScheduler"),
    ("pypdf", "pypdf"),
    ("python-docx", "python-docx"),
    ("openpyxl", "openpyxl"),
    ("python-pptx", "python-pptx"),
    ("telethon", "telethon"),
    ("python-socks", "python-socks"),
    ("PySocks", "PySocks"),
    ("pywin32", "pywin32"),
    ("wxauto4", "wxauto4"),
)

# 需要显式清空的机密字段：providers[].api_key 与 telegram 的 api_hash/phone
_TELEGRAM_SECRETS = ("api_hash", "phone")

# 日志文件名：yeccsh.log、yeccsh.log.1（RotatingFileHandler 的轮转命名）
_LOG_NAME_RE = re.compile(r"\.log(\.\d+)?$", re.IGNORECASE)


def _dependency_versions() -> list[tuple[str, str]]:
    """读取依赖的已安装版本；没装或读不到版本都记成「未安装」。"""
    rows: list[tuple[str, str]] = []
    for label, package in _DEPENDENCIES:
        try:
            version = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            version = "未安装"
        except Exception:  # 元数据损坏等异常不能让诊断包导不出来
            version = "未知"
        rows.append((label, version))
    return rows


def environment_text() -> str:
    """应用 / 运行时 / 依赖版本，全部是可公开的环境信息。"""
    frozen = bool(getattr(sys, "frozen", False))
    lines = [
        "yeccsh 诊断信息",
        f"生成时间：{clock.now():%Y-%m-%d %H:%M:%S}",
        f"应用版本：{__version__}",
        f"Python 版本：{platform.python_version()}（{platform.python_implementation()}）",
        f"平台：{platform.platform()}",
        f"系统架构：{platform.machine() or '未知'} / {platform.architecture()[0]}",
        f"是否打包发行版：{'是' if frozen else '否（从源码运行）'}",
        f"存储根目录：{paths.storage_root()}",
        f"日志目录：{paths.logs_dir()}",
        "",
        "依赖版本：",
    ]
    for label, version in _dependency_versions():
        lines.append(f"  {label}: {version}")
    return "\n".join(lines) + "\n"


def _cleared_config(config: Config) -> dict:
    """配置的深拷贝，并把机密字段显式清空（结构保留，方便看设置是否符合预期）。"""
    data = json.loads(json.dumps(config.data, default=str))
    for provider in data.get("providers") or []:
        if isinstance(provider, dict) and "api_key" in provider:
            provider["api_key"] = ""
    telegram = data.get("telegram")
    if isinstance(telegram, dict):
        for key in _TELEGRAM_SECRETS:
            if key in telegram:
                telegram[key] = ""
    return data


def _redact_values(node):
    """逐值脱敏（只在整段文本脱敏破坏 JSON 时才用到）。"""
    if isinstance(node, dict):
        return {k: _redact_values(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_redact_values(v) for v in node]
    if isinstance(node, str):
        return redact_secrets(node)
    return node


def redacted_config_text(config: Config) -> str:
    """导出配置文本：先清空机密字段，再整段脱敏；结果必须仍是合法 JSON。

    整段 `redact_secrets()` 可能把 `"token": "abcdef"` 这类赋值连引号一起换成
    裸 `***`（正则本来是为纯文本设计的），那样 JSON 就坏了。所以脱敏后校验一次，
    不合法就退回「逐值脱敏」——机密字段此时已经是空串，双保险仍然生效。
    """
    data = _cleared_config(config)
    text = redact_secrets(json.dumps(data, ensure_ascii=False, indent=2))
    try:
        json.loads(text)
    except ValueError:
        log.debug("整段脱敏后配置不是合法 JSON，改为逐值脱敏")
        text = json.dumps(_redact_values(data), ensure_ascii=False, indent=2)
    return text


def log_files(logs_dir: Path | None = None) -> list[Path]:
    """日志目录下的 `*.log` 与轮转文件（不递归，绝不进 data/）。"""
    root = Path(logs_dir) if logs_dir is not None else paths.logs_dir()
    try:
        if not root.is_dir():
            return []
        items = [p for p in root.iterdir() if p.is_file() and _LOG_NAME_RE.search(p.name)]
    except OSError as exc:
        log.warning("读取日志目录失败：%s", exc)
        return []
    # 当前日志在前，轮转文件按名字排（yeccsh.log.1 / .2 …）
    return sorted(items, key=lambda p: (p.name.count("."), p.name))


def total_log_bytes(logs_dir: Path | None = None) -> int:
    """日志总量（含会被跳过的大文件），界面用来决定是否先提示。"""
    total = 0
    for path in log_files(logs_dir):
        try:
            total += path.stat().st_size
        except OSError:
            continue
    return total


def _ensure_writable(directory: Path) -> None:
    """目标目录必须能创建且能写文件；否则抛 OSError（不留下探测文件）。"""
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise OSError(f"目标目录不可用：{directory}（{exc}）") from exc
    probe = directory / f".yeccsh_diag_{os.getpid()}.tmp"
    try:
        probe.write_bytes(b"")
    except OSError as exc:
        raise OSError(f"目标目录不可写：{directory}（{exc}）") from exc
    finally:
        try:
            probe.unlink(missing_ok=True)
        except OSError:
            pass


def _read_log_text(path: Path) -> tuple[str | None, int]:
    """读日志并按需脱敏；返回（脱敏后文本或 None, 原始字节数）。

    None 表示不是 UTF-8 文本日志（二进制/编码错乱），调用方跳过并在 manifest 记录。
    """
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, len(raw)
    return redact_secrets(text), len(raw)


def _human(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / 1024 / 1024:.1f} MB"


def export_bundle(dest: str | Path, config: Config,
                  logs_dir: Path | None = None) -> dict:
    """把环境信息、脱敏配置与脱敏日志打包成 zip，返回统计信息。

    返回 `{"path": str, "files": int, "bytes": int}`：`files` 是 zip 内的条目数
    （含 environment.txt / config.redacted.json / manifest.txt），`bytes` 是
    生成的 zip 文件大小。目标目录不可写时抛 `OSError`；写入过程失败会删掉
    半成品，不会留下一个「看起来像诊断包」的坏 zip。
    """
    target = Path(dest)
    _ensure_writable(target.parent)
    root = Path(logs_dir) if logs_dir is not None else paths.logs_dir()

    # 先写 .part，成功后改名：中途失败时用户拿到的是一个完整文件或什么都没有
    part = target.with_name(target.name + ".part")
    listing: list[tuple[str, int, str]] = []   # (包内路径, 写入字节, 备注)
    skipped: list[tuple[str, int, str]] = []   # (包内路径, 原始字节, 原因)

    try:
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED) as zf:
            env = environment_text()
            zf.writestr("environment.txt", env)
            listing.append(("environment.txt", len(env.encode("utf-8")), ""))

            cfg_text = redacted_config_text(config)
            zf.writestr("config.redacted.json", cfg_text)
            listing.append(("config.redacted.json", len(cfg_text.encode("utf-8")),
                            "密钥字段已清空并脱敏"))

            for path in log_files(root):
                arcname = f"logs/{path.name}"
                try:
                    size = path.stat().st_size
                except OSError as exc:
                    skipped.append((arcname, 0, f"无法读取（{exc}）"))
                    continue
                if size > MAX_LOG_BYTES:
                    skipped.append((arcname, size,
                                    f"超过单文件上限 {_human(MAX_LOG_BYTES)}"))
                    continue
                try:
                    text, raw_size = _read_log_text(path)
                except OSError as exc:
                    skipped.append((arcname, size, f"无法读取（{exc}）"))
                    continue
                if text is None:
                    skipped.append((arcname, raw_size, "不是 UTF-8 文本日志，未打包"))
                    continue
                zf.writestr(arcname, text)
                listing.append((arcname, len(text.encode("utf-8")), "已脱敏"))

            manifest = _render_manifest(listing, skipped)
            zf.writestr("manifest.txt", manifest)
            listing.append(("manifest.txt", len(manifest.encode("utf-8")), ""))

        os.replace(part, target)
    except Exception:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            log.warning("清理诊断包半成品失败：%s", part)
        raise

    size = target.stat().st_size
    log.info("已生成诊断包：%s（%d 个文件，%s）", target, len(listing), _human(size))
    return {"path": str(target), "files": len(listing), "bytes": size}


def _render_manifest(listing: list[tuple[str, int, str]],
                     skipped: list[tuple[str, int, str]]) -> str:
    """清单：打包了什么、多大、跳过了什么、为什么。"""
    total = sum(item[1] for item in listing)
    lines = [
        "yeccsh 诊断包清单",
        f"生成时间：{clock.now():%Y-%m-%d %H:%M:%S}",
        f"应用版本：{__version__}",
        "",
        "本包内容：环境信息、脱敏后的配置、脱敏后的日志。",
        "不含消息正文、知识库、备份文件、图片，也不含任何 API Key。",
        "",
        f"已打包文件（不含本清单，{len(listing)} 个，合计 {_human(total)}）：",
    ]
    width = max([len(name) for name, _, _ in listing] + [10])
    for name, size, note in listing:
        suffix = f"  # {note}" if note else ""
        lines.append(f"  {name:<{width}}  {_human(size):>9}{suffix}")

    if skipped:
        lines.append("")
        lines.append(f"跳过 {len(skipped)} 个文件：")
        width = max(len(name) for name, _, _ in skipped)
        for name, size, reason in skipped:
            lines.append(f"  {name:<{width}}  {_human(size):>9}  {reason}")
    return "\n".join(lines) + "\n"
