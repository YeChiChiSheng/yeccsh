"""活动日志：写入、按月读取、归档幂等。"""
from __future__ import annotations

import json

import yeccsh.paths as paths
from yeccsh.services import activity


def test_log_and_read(data_home):
    activity.log_activity("p1", "wechat", "收到消息A")
    activity.log_activity("p1", "knowledge", "文档入库B", {"doc": "x"})
    entries = activity.read_activities()
    assert len(entries) == 2
    assert entries[0]["content"] == "收到消息A"
    assert entries[1]["extra"] == {"doc": "x"}


def test_since_until_filter(data_home):
    activity.log_activity("p1", "wechat", "现在")
    assert activity.read_activities(since="2999-01-01") == []
    assert activity.read_activities(until="1999-01-01") == []
    assert len(activity.read_activities(since="2000-01-01")) == 1


def test_archive_is_idempotent(data_home, monkeypatch):
    """归档跑两次不应产生重复记录（回归：先追加后截断之间的崩溃窗口）。"""
    monkeypatch.setattr(activity, "_ARCHIVE_THRESHOLD", 10)
    for i in range(5):
        activity.log_activity("p1", "x", f"记录{i}")
    activity.flush_archives()
    archives = list(paths.activity_archive_dir().glob("activity-*.jsonl"))
    assert archives, "超过阈值后应产生归档文件"

    before = activity.read_activities()
    # 手动再触发一次归档（模拟崩溃后重跑）
    activity._maybe_archive(paths.activity_file())
    monkeypatch.setattr(activity, "_ARCHIVE_THRESHOLD", 1)
    activity.log_activity("p1", "x", "再触发一次归档")
    activity.flush_archives()
    after = activity.read_activities()

    contents = [e["content"] for e in after]
    assert len(contents) == len(set(contents)), f"出现重复记录：{contents}"
    assert set(e["content"] for e in before) <= set(contents)


def test_unparsable_lines_are_kept(data_home, monkeypatch):
    path = paths.activity_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("不是JSON的行\n", encoding="utf-8")
    monkeypatch.setattr(activity, "_ARCHIVE_THRESHOLD", 1)
    activity.log_activity("p1", "x", "触发归档" * 5)
    activity.flush_archives()
    assert "不是JSON的行" in path.read_text(encoding="utf-8")


def test_records_with_extra_month_buckets(data_home):
    path = paths.activity_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {"ts": "2026-01-05T10:00:00", "project": "p", "category": "c", "content": "一月"},
        {"ts": "2026-02-05T10:00:00", "project": "p", "category": "c", "content": "二月"},
    ]
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                    encoding="utf-8")
    assert [e["content"] for e in activity.read_activities(since="2026-02-01")] == ["二月"]
    assert [e["content"] for e in activity.read_activities(until="2026-01-31")] == ["一月"]


def test_append_during_archive_is_not_lost(data_home, monkeypatch):
    """回归：归档期间其它线程 append 的记录不能被整文件替换吞掉。"""
    monkeypatch.setattr(activity, "_ARCHIVE_THRESHOLD", 1)
    activity.log_activity("p", "c", "旧记录")
    activity.log_activity("p", "c", "归档期间的新记录")
    activity.flush_archives()
    contents = [e["content"] for e in activity.read_activities()]
    assert "旧记录" in contents
    assert "归档期间的新记录" in contents, contents


def test_rotating_files_are_visible_before_archive_finishes(data_home, monkeypatch):
    """轮转后、归档完成前，记录仍然要能被读到（日报不能漏）。"""
    monkeypatch.setattr(activity, "_ARCHIVE_THRESHOLD", 1)
    activity.log_activity("p", "c", "轮转中的记录")
    # 不调用 flush：read_activities 必须把 rotating 文件也算上
    contents = [e["content"] for e in activity.read_activities()]
    assert "轮转中的记录" in contents
    activity.flush_archives()


def test_read_after_archive_merges_months(data_home, monkeypatch):
    path = paths.activity_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {"ts": "2025-12-01T09:00:00", "project": "p", "category": "c", "content": "去年"},
        {"ts": "2026-03-01T09:00:00", "project": "p", "category": "c", "content": "今年"},
    ]
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                    encoding="utf-8")
    monkeypatch.setattr(activity, "_ARCHIVE_THRESHOLD", 1)
    activity.log_activity("p", "c", "触发归档")
    activity.flush_archives()
    assert [e["content"] for e in activity.read_activities()] == \
        ["去年", "今年", "触发归档"]
    assert [e["content"] for e in activity.read_activities(since="2026-01-01")] == \
        ["今年", "触发归档"]
