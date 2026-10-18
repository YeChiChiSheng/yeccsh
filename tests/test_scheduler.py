"""定时任务：技能开关、补做、备份独立任务。"""
from __future__ import annotations

import json
from datetime import datetime as real_datetime

import pytest

import yeccsh.paths as paths
import yeccsh.services.scheduler as scheduler_module
import yeccsh.services.summarize as summarize_module
from yeccsh.services import activity, summarize
from yeccsh.services.backup import BackupService
from yeccsh.services.scheduler import TaskScheduler, _month_end, _sunday_reference


class Frozen(real_datetime):
    """把 now() 冻结到 2026-10-31 20:00（周六、月末）。"""


class FrozenClock:
    """把 clock.now() 固定在某个时刻，用来替代真实（校准后的）时钟。"""

    def __init__(self, moment):
        self._moment = moment

    def now(self):
        return self._moment


@pytest.fixture
def frozen(monkeypatch):
    """把 scheduler 与 summarize 用的时钟冻结到 2026-10-31 20:00。"""
    moment = real_datetime(2026, 10, 31, 20, 0, 0)
    fake = FrozenClock(moment)
    monkeypatch.setattr(scheduler_module, "clock", fake)
    monkeypatch.setattr(summarize_module, "clock", fake)
    return moment


def _write_activity(day: str, content: str = "活动"):
    path = paths.activity_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"ts": f"{day}T10:00:00", "project": "default", "category": "x", "content": content}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def test_default_jobs_include_backup(config, scheduler):
    scheduler.reload_jobs()
    assert set(scheduler.next_run_times()) == {
        "daily_log", "auto_backup", "weekly_summary", "monthly_summary"}


def test_disabling_daily_log_keeps_backup_job(config, scheduler):
    """回归：关掉「每日工作日志」不应把自动备份一起关掉。"""
    scheduler.reload_jobs()
    config.set_skill_enabled("daily_log", False)
    scheduler.reload_jobs()
    jobs = set(scheduler.next_run_times())
    assert "daily_log" not in jobs
    assert "auto_backup" in jobs
    assert "weekly_summary" in jobs


def test_disabling_backup_skill_removes_job(config, scheduler):
    config.set_skill_enabled("auto_backup", False)
    scheduler.reload_jobs()
    assert "auto_backup" not in scheduler.next_run_times()
    config.set_skill_enabled("auto_backup", True)
    scheduler.reload_jobs()
    assert "auto_backup" in scheduler.next_run_times()


def test_start_and_shutdown(config, scheduler):
    scheduler.start()
    try:
        assert scheduler.running
        assert "catch_up" in scheduler.next_run_times()
    finally:
        scheduler.shutdown()
    assert not scheduler.running


def test_catch_up_generates_today_daily(config, scheduler, frozen):
    scheduler._catch_up()
    assert summarize.output_path("daily", real_datetime(2026, 10, 31)).exists()


def test_catch_up_backfills_yesterday(config, scheduler, frozen):
    _write_activity("2026-10-30", "昨天的活动")
    scheduler._catch_up()
    out = summarize.output_path("daily", real_datetime(2026, 10, 30))
    assert out.exists()
    assert "昨天的活动" in out.read_text(encoding="utf-8")


def test_catch_up_skips_days_without_activity(config, scheduler, frozen):
    _write_activity("2026-10-30", "只有昨天有活动")
    scheduler._catch_up()
    assert not summarize.output_path("daily", real_datetime(2026, 10, 29)).exists()


def test_catch_up_weekly_uses_sunday_1830(config, scheduler, frozen):
    scheduler._catch_up()
    sunday = real_datetime(2026, 10, 25)
    assert summarize.output_path("weekly", sunday).exists(), "应补出本周日 18:30 的周报"


def test_catch_up_monthly_previous_month(config, scheduler, frozen):
    scheduler._catch_up()
    assert (paths.logs_dir() / "monthly" / "month_2026-09.md").exists()


def test_catch_up_generates_both_missing_months(config, scheduler, frozen):
    """回归：上月与本月都缺失时，不能因为补了上月就跳过本月。"""
    scheduler._catch_up()
    monthly = paths.logs_dir() / "monthly"
    assert (monthly / "month_2026-09.md").exists()
    assert (monthly / "month_2026-10.md").exists()


def test_job_lock_prevents_duplicate_daily_run(config, scheduler, monkeypatch):
    """启动补做与 18:00 cron 是不同 job，同一任务不能并发跑两次。"""
    calls = {"n": 0}

    def fake_daily(projects):
        calls["n"] += 1
        return None

    monkeypatch.setattr(summarize_module, "daily_log", fake_daily)
    lock = scheduler._locks.setdefault("daily_log", scheduler_module.threading.Lock())
    lock.acquire()
    try:
        scheduler._daily()
    finally:
        lock.release()
    assert calls["n"] == 0, "同一任务已在运行时必须跳过"

    scheduler._daily()
    assert calls["n"] == 1


def test_scheduler_uses_daemon_executor(config, scheduler):
    """退出时不能被正在跑的模型请求拖住：执行器线程必须是 daemon。"""
    assert isinstance(scheduler._scheduler._executors["default"],
                      scheduler_module.DaemonThreadExecutor)


def test_catch_up_backs_up_when_missing_today(config, scheduler, frozen):
    _write_activity("2026-10-31", "今天有活动")
    scheduler._catch_up()
    assert BackupService(config).list_backups(), "今天没备份过时应补做一次"


def test_catch_up_does_not_backup_twice(config, scheduler):
    """今天已经有备份时不再补做（用真实时间：文件名里的日期戳才是判据）。"""
    backup = BackupService(config)
    backup.backup_today("auto")
    before = len(backup.list_backups())
    scheduler._catch_up()
    assert len(BackupService(config).list_backups()) == before


def test_catch_up_skips_disabled_skills(config, scheduler, frozen):
    for skill in ("daily_log", "weekly_summary", "monthly_summary", "auto_backup"):
        config.set_skill_enabled(skill, False)
    scheduler._catch_up()
    assert not summarize.output_path("daily", real_datetime(2026, 10, 31)).exists()
    assert not list(paths.logs_dir().rglob("*.md")) if paths.logs_dir().exists() else True


def test_month_end_helper():
    assert _month_end(real_datetime(2026, 2, 10)).day == 28
    assert _month_end(real_datetime(2024, 2, 10)).day == 29
    assert _month_end(real_datetime(2026, 10, 10)).day == 31


def test_sunday_reference_aligns_to_1830():
    ref = _sunday_reference(real_datetime(2026, 11, 2, 9, 15))  # 周一
    assert ref == real_datetime(2026, 11, 1, 18, 30)
    ref2 = _sunday_reference(real_datetime(2026, 11, 1, 20, 0))  # 周日晚上
    assert ref2 == real_datetime(2026, 11, 1, 18, 30)
    ref3 = _sunday_reference(real_datetime(2026, 11, 1, 10, 0))  # 周日 10 点，还没到点
    assert ref3 == real_datetime(2026, 11, 1, 18, 30)


def test_reload_jobs_is_idempotent(config, scheduler):
    scheduler.reload_jobs()
    first = scheduler.next_run_times()
    scheduler.reload_jobs()
    assert scheduler.next_run_times() == first


def test_daily_log_window(config):
    _write_activity("2026-10-29", "前一天")
    _write_activity("2026-10-30", "当天")
    out = summarize.daily_log(config.get_projects(), real_datetime(2026, 10, 30).date())
    text = out.read_text(encoding="utf-8")
    assert "当天" in text and "前一天" not in text


def test_weekly_summary_window(config):
    _write_activity("2026-10-29", "本周内")
    _write_activity("2026-10-01", "很久以前")
    out = summarize.weekly_summary(config.get_projects(), real_datetime(2026, 10, 30))
    text = out.read_text(encoding="utf-8")
    assert "本周内" in text and "很久以前" not in text


def test_monthly_summary_covers_whole_month(config):
    _write_activity("2026-09-05", "九月初")
    _write_activity("2026-09-28", "九月末")
    _write_activity("2026-08-30", "八月")
    out = summarize.monthly_summary(config.get_projects(), real_datetime(2026, 9, 30))
    text = out.read_text(encoding="utf-8")
    assert "九月初" in text and "九月末" in text and "八月" not in text
    assert out.name == "month_2026-09.md"


def test_monthly_output_name():
    assert summarize.output_path("monthly", real_datetime(2026, 3, 15)).name == "month_2026-03.md"
    assert summarize.output_path("weekly", real_datetime(2026, 3, 15)).name == "week_2026-03-15.md"
    assert summarize.output_path("daily", real_datetime(2026, 3, 15)).name == "2026-03-15.md"


def test_summary_marks_records_by_project(config):
    activity.log_activity("work", "wechat", "客户消息")
    out = summarize.daily_log(config.get_projects(), real_datetime.now().date())
    assert "工作" in out.read_text(encoding="utf-8")
