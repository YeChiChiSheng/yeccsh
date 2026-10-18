"""每日/每周/每月总结：按「项目 -> 分类」生成树状 Markdown。"""
from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta
from pathlib import Path

from .. import paths
from . import activity
from .clock import clock

log = logging.getLogger(__name__)


def project_name(projects, project_id) -> str:
    for p in projects or []:
        if p.get("id") == project_id:
            return p.get("name") or project_id
    if project_id == "default":
        return "默认项目"
    return project_id or "未分类"


# 兼容旧调用名
_project_name = project_name


def build_tree(entries: list[dict], projects: list[dict]) -> dict:
    """把活动记录组织成 {项目: {分类: [记录, ...]}} 的树。"""
    tree: dict = {}
    for e in entries:
        pid = e.get("project") or "未分类"
        cat = e.get("category") or "其他"
        tree.setdefault(pid, {}).setdefault(cat, []).append(e)
    return tree


def render_markdown(tree: dict, title: str, projects: list[dict]) -> str:
    lines = [f"# {title}", "", f"> 生成时间：{clock.now().strftime('%Y-%m-%d %H:%M:%S')}", ""]
    if not tree:
        lines += ["暂无记录。", ""]
    for pid in sorted(tree):
        categories = tree[pid]
        total = sum(len(v) for v in categories.values())
        lines.append(f"## {project_name(projects, pid)}（{total} 条）")
        for cat in sorted(categories):
            lines.append(f"### {cat}")
            for e in categories[cat]:
                ts = (e.get("ts") or "")[5:16].replace("T", " ")
                content = (e.get("content") or "").replace("\n", " ").strip()
                lines.append(f"- `{ts}` {content}")
        lines.append("")
    return "\n".join(lines)


def output_path(kind: str, stamp: datetime | date | None = None) -> Path:
    stamp = stamp or clock.now()
    if kind == "daily":
        return paths.logs_dir() / "daily" / f"{stamp:%Y-%m-%d}.md"
    if kind == "weekly":
        return paths.logs_dir() / "weekly" / f"week_{stamp:%Y-%m-%d}.md"
    return paths.logs_dir() / "monthly" / f"month_{stamp:%Y-%m}.md"


def _without_summary_entries(entries: list[dict]) -> list[dict]:
    """报告不引用自己的生成记录，避免「生成日报」这类条目混进报告正文。"""
    return [e for e in entries if (e.get("category") or "") != "summary"]


def _write(kind: str, title: str, entries: list[dict], projects: list[dict],
           stamp: datetime | date | None = None) -> Path:
    entries = _without_summary_entries(entries)
    tree = build_tree(entries, projects)
    markdown = render_markdown(tree, title, projects)
    out = output_path(kind, stamp)
    out.parent.mkdir(parents=True, exist_ok=True)
    # 原子写：补做与 cron 万一同时触发，也不会互相看到半截文件
    tmp = out.with_name(f"{out.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(markdown, encoding="utf-8")
        os.replace(tmp, out)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    log.info("已生成 %s：%s（%d 条记录）", kind, out.name, len(entries))
    return out


def daily_log(projects: list[dict], day: date | None = None) -> Path:
    day = day or clock.now().date()
    start = datetime.combine(day, datetime.min.time())
    end = datetime.combine(day, datetime.max.time())
    entries = activity.read_activities(start.isoformat(), end.isoformat())
    out = _write("daily", f"每日工作日志 · {day:%Y-%m-%d}", entries, projects, day)
    activity.log_activity("system", "summary", f"生成每日工作日志：{out.name}")
    return out


def weekly_summary(projects: list[dict], reference: datetime | None = None) -> Path:
    reference = reference or clock.now()
    since = reference - timedelta(days=7)
    entries = activity.read_activities(since.isoformat(), reference.isoformat())
    out = _write("weekly", f"每周工作总结 · 截至 {reference:%Y-%m-%d}",
                 entries, projects, reference)
    activity.log_activity("system", "summary", f"生成每周工作总结：{out.name}")
    return out


def monthly_summary(projects: list[dict], reference: datetime | None = None) -> Path:
    """生成月度总结。reference 指定所属月份（默认当前时刻）。"""
    reference = reference or clock.now()
    month_start = reference.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    next_month = (month_start + timedelta(days=32)).replace(day=1)
    month_end = min(reference, next_month - timedelta(seconds=1))
    entries = activity.read_activities(month_start.isoformat(), month_end.isoformat())
    out = _write("monthly", f"每月工作总结 · {month_start:%Y-%m}",
                 entries, projects, month_start)
    activity.log_activity("system", "summary", f"生成每月工作总结：{out.name}")
    return out
