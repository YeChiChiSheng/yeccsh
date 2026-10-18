"""定时任务：每日 18:00 日志、18:05 自动备份、每周日 18:30 总结、每月末 19:00 总结。

- 受「技能」开关控制：技能页停用后不再排定对应任务。
- 支持漏跑补做：启动 10 秒后检查当天/昨天/本周/上月的成果文件，缺失或需要刷新的补做一次。
"""
from __future__ import annotations

import logging
import sys
import threading
from datetime import date, datetime, time, timedelta

from apscheduler.executors.base import BaseExecutor, run_job
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

from . import activity, summarize
from .backup import BackupService
from .clock import clock

log = logging.getLogger(__name__)


class DaemonThreadExecutor(BaseExecutor):
    """每个任务一个 daemon 线程。

    APScheduler 自带的线程池用的是非 daemon 线程：退出时只要还有一个模型请求
    在跑（最长 300 秒），Python 就会一直等它，进程看起来「关了又没关」。
    这里用 daemon 线程，退出时直接结束，未完成的任务下次启动会靠补做机制补上。
    """

    def _do_submit_job(self, job, run_times) -> None:
        def target() -> None:
            try:
                events = run_job(job, job._jobstore_alias, run_times,
                                 self._logger.name)
            except BaseException:
                exc, tb = sys.exc_info()[1:]
                self._run_job_error(job.id, exc, tb)
            else:
                self._run_job_success(job.id, events)

        threading.Thread(target=target, daemon=True,
                         name=f"job-{job.id}").start()

# 由技能开关控制的 job id
JOB_IDS = ("daily_log", "auto_backup", "weekly_summary", "monthly_summary")
# 补做日报时向前回溯的天数上限（出差回来也能把缺的日报补齐）
_BACKFILL_DAYS = 30


def _sunday_reference(now: datetime) -> datetime:
    """最近一个（含今天的）周日 18:30，用于对齐周报的时间窗口与文件名。"""
    days = (now.weekday() + 1) % 7
    return (now - timedelta(days=days)).replace(hour=18, minute=30, second=0, microsecond=0)


def _month_end(moment: datetime) -> date:
    next_month = (moment.replace(day=28) + timedelta(days=4)).replace(day=1)
    return (next_month - timedelta(days=1)).date()


class TaskScheduler:
    def __init__(self, config):
        self.config = config
        self._scheduler = BackgroundScheduler(
            executors={"default": DaemonThreadExecutor()},
            job_defaults={"misfire_grace_time": 3600, "coalesce": True, "max_instances": 1},
        )
        # 同一类任务（补做与 cron 是不同 job）不能并发跑
        self._locks: dict[str, threading.Lock] = {}

    # ---- 生命周期 --------------------------------------------------------
    def start(self) -> None:
        self.reload_jobs()
        if not self._scheduler.running:
            self._scheduler.start()
        self._schedule_catch_up()

    def shutdown(self) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)

    def _run_locked(self, key: str, func, *args) -> None:
        """同一个任务正在跑时跳过重复执行（启动补做 vs 18:00 cron）。"""
        lock = self._locks.setdefault(key, threading.Lock())
        if not lock.acquire(blocking=False):
            log.info("任务 %s 正在运行，跳过本次重复执行", key)
            return
        try:
            func(*args)
        finally:
            lock.release()

    @property
    def running(self) -> bool:
        return self._scheduler.running

    def reload_jobs(self) -> None:
        """按技能开关重建任务列表（技能页改动后调用）。"""
        definitions = [
            ("daily_log", CronTrigger(hour=18, minute=0), self._daily),
            ("auto_backup", CronTrigger(hour=18, minute=5), self._auto_backup),
            ("weekly_summary", CronTrigger(day_of_week="sun", hour=18, minute=30), self._weekly),
            ("monthly_summary", CronTrigger(day="last", hour=19, minute=0), self._monthly),
        ]
        enabled: set[str] = set()
        for skill_id, trigger, func in definitions:
            if not self.config.skill_enabled(skill_id, True):
                continue
            enabled.add(skill_id)
            if self._scheduler.get_job(skill_id) is None:
                self._scheduler.add_job(func, trigger, id=skill_id)
                log.info("已排定定时任务：%s", skill_id)
        for job in self._scheduler.get_jobs():
            if job.id in JOB_IDS and job.id not in enabled:
                self._scheduler.remove_job(job.id)
                log.info("技能已停用，移除定时任务：%s", job.id)

    def next_run_times(self) -> dict[str, str]:
        result = {}
        for job in self._scheduler.get_jobs():
            run = getattr(job, "next_run_time", None)
            result[job.id] = run.strftime("%Y-%m-%d %H:%M:%S") if run else "未排定"
        return result

    # ---- 漏跑补做 --------------------------------------------------------
    def _schedule_catch_up(self) -> None:
        if self._scheduler.get_job("catch_up") is not None:
            return
        # 注意：这里用本机时间，因为 APScheduler 的触发时刻按系统时钟走；
        # 校准后的时间用来判断「今天是哪一天」，不用来定时。
        self._scheduler.add_job(
            self._catch_up,
            DateTrigger(run_date=datetime.now() + timedelta(seconds=10)),
            id="catch_up",
        )

    def _catch_up(self) -> None:
        """补做因关机/休眠错过的任务。"""
        now = clock.now()
        projects = self.config.get("projects", [])
        try:
            if self.config.skill_enabled("daily_log", True):
                if now.hour >= 18 and not summarize.output_path("daily", now).exists():
                    log.info("补做每日工作日志：%s", now.date())
                    self._daily()
                self._backfill_daily(projects, now)

            if self.config.skill_enabled("auto_backup", True) and not self._backed_up_today():
                log.info("今日尚无备份，补做一次")
                self._auto_backup()

            if self.config.skill_enabled("weekly_summary", True):
                sunday = _sunday_reference(now)
                if sunday <= now and not summarize.output_path("weekly", sunday).exists():
                    log.info("补做每周工作总结：%s", sunday.date())
                    self._weekly(sunday)

            if self.config.skill_enabled("monthly_summary", True):
                last_month_end = now.replace(
                    day=1, hour=0, minute=0, second=0, microsecond=0
                ) - timedelta(seconds=1)
                if not summarize.output_path("monthly", last_month_end).exists():
                    log.info("补做上个月总结：%s", last_month_end.strftime("%Y-%m"))
                    self._monthly(last_month_end)
                # 用独立的 if：上月与本月都可能缺失，不能因为补了上月就跳过本月
                if now.date() == _month_end(now) and now.hour >= 19:
                    if not summarize.output_path("monthly", now).exists():
                        log.info("补做本月总结：%s", now.strftime("%Y-%m"))
                        self._monthly(now)
        except Exception:
            log.exception("补做定时任务失败")

    def _backfill_daily(self, projects: list[dict], now: datetime) -> None:
        """补出「有活动但缺日报」的历史日期，并刷新昨天的日报（纳入 18:00 之后的活动）。

        一次性读取最近 _BACKFILL_DAYS 天的活动，避免逐天全量扫描日志文件。
        """
        earliest = datetime.combine((now - timedelta(days=_BACKFILL_DAYS)).date(), time.min)
        try:
            entries = activity.read_activities(since=earliest.isoformat(),
                                               until=now.isoformat())
        except Exception as exc:
            log.warning("读取最近 %d 天的活动记录失败：%s", _BACKFILL_DAYS, exc)
            return
        days_with_activity = {(e.get("ts") or "")[:10] for e in entries}

        for offset in range(1, _BACKFILL_DAYS + 1):
            day = (now - timedelta(days=offset)).date()
            if day.isoformat() not in days_with_activity:
                continue
            out = summarize.output_path("daily", day)
            if out.exists():
                if offset > 1:
                    continue
                # 昨天：只有日报生成之后又有新活动时才刷新，
                # 否则每次启动都会重写一遍并往活动日志里刷一条「生成日报」的噪音
                try:
                    last_ts = max((e.get("ts") or "") for e in entries
                                  if (e.get("ts") or "")[:10] == day.isoformat())
                    if last_ts and out.stat().st_mtime >= datetime.fromisoformat(last_ts).timestamp():
                        continue
                except (OSError, ValueError):
                    pass
            log.info("补做/刷新 %s 的每日工作日志", day)
            summarize.daily_log(projects, day)

    def _backed_up_today(self) -> bool:
        """今天是否已经备份过：看备份文件名里的日期戳（比 mtime 稳，
        复制/移动过来的备份也不会被误判成「今天备份过」）。"""
        try:
            backups = BackupService(self.config).list_backups()
        except Exception as exc:
            log.warning("检查今日备份失败：%s", exc)
            return False
        stamp = clock.now().strftime("%Y%m%d")
        return any(stamp in p.name for p in backups)

    # ---- 任务体 ----------------------------------------------------------
    def _daily(self) -> None:
        self._run_locked("daily_log", self._daily_body)

    def _daily_body(self) -> None:
        try:
            summarize.daily_log(self.config.get("projects", []))
        except Exception:
            log.exception("每日日志生成失败")
        self._local_analysis()

    def _local_analysis(self) -> None:
        """日报之后用本地模型做一份消息摘要。

        只在「本地分析」开启且确实配了本地模型时执行；失败只记日志，不影响日报。
        """
        from .analyzer import LocalModelError, MessageAnalyzer
        from .messages import MessageStore

        section = self.config.section("analysis")
        if not section.get("enabled", True) or not section.get("daily_summary", False):
            return
        analyzer = MessageAnalyzer(self.config, messages=MessageStore())
        ok, note = analyzer.available()
        if not ok:
            log.info("跳过本地消息分析：%s", note)
            return
        try:
            result = analyzer.analyze_today()
            analyzer.save(result)
        except LocalModelError as exc:
            log.warning("本地消息分析未完成：%s", exc)
        except Exception:
            log.exception("本地消息分析异常")

    def _auto_backup(self) -> None:
        self._run_locked("auto_backup", self._auto_backup_body)

    def _auto_backup_body(self) -> None:
        try:
            backup = BackupService(self.config)
            cfg = self.config.section("backup")
            if cfg.get("auto_backup", True):
                backup.backup_today("auto")
            months = int(cfg.get("retention_months", 12) or 0)
            if months > 0:
                backup.prune(months)
        except Exception:
            log.exception("自动备份失败")

    def _weekly(self, reference: datetime | None = None) -> None:
        self._run_locked("weekly_summary", self._weekly_body, reference)

    def _weekly_body(self, reference: datetime | None = None) -> None:
        try:
            summarize.weekly_summary(self.config.get("projects", []), reference)
        except Exception:
            log.exception("每周总结生成失败")

    def _monthly(self, reference: datetime | None = None) -> None:
        self._run_locked("monthly_summary", self._monthly_body, reference)

    def _monthly_body(self, reference: datetime | None = None) -> None:
        try:
            summarize.monthly_summary(self.config.get("projects", []), reference)
        except Exception:
            log.exception("每月总结生成失败")
