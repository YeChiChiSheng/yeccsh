"""时间校准：启动时核对本机时间，并让软件内的时间与系统时间保持一致。

两种工作方式（设置 → 数据设置 → 时间校准 里可选）：

1. `system`（默认）—— **软件内时间直接跟随系统时间**。
   启动时读一次网络标准时间（HTTP `Date` 头）来判断本机准不准；
   偏差超过阈值就校正系统时钟（`w32tm /resync`，需要管理员权限）。
   校正成功后软件与系统、与其它程序看到的是同一个时间。

2. `network` —— **用网络时间偏移兜底**。
   当本机时钟改不动（没有管理员权限、时间服务被禁用等）时使用：
   软件内部记录的时间戳按网络时间走，保证活动日志、日报日期不出错。
   代价是软件记录的时间可能与系统显示的时间不一致。

任何情况下校准失败都不会影响应用运行，只会退回系统时间。
"""
from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Iterable

log = logging.getLogger(__name__)

# 用于读取标准时间的站点（只发 HEAD 请求取 Date 头，不下载内容）
DEFAULT_TIME_SOURCES = (
    "https://www.baidu.com",
    "https://www.aliyun.com",
    "https://www.microsoft.com",
)

# 时间基准
SOURCE_SYSTEM = "system"
SOURCE_NETWORK = "network"

# 偏差超过这个秒数才值得提醒/校正（秒级误差对记录没影响）
NOTICE_THRESHOLD_SECONDS = 60
# 偏差超过这个量级就认为校准结果不可信（例如本机时间差了几个月）
SANITY_LIMIT_SECONDS = 7 * 24 * 3600


class Clock:
    def __init__(self) -> None:
        self._offset = 0.0
        self._mode = SOURCE_SYSTEM
        self._synced_at: datetime | None = None
        self._source = ""
        self._last_error = ""
        self._lock = threading.RLock()

    # ---- 时间基准 -------------------------------------------------------
    def set_mode(self, mode: str) -> None:
        """system = 直接用系统时间；network = 用网络时间偏移。"""
        normalized = SOURCE_NETWORK if str(mode) == SOURCE_NETWORK else SOURCE_SYSTEM
        with self._lock:
            if self._mode != normalized:
                log.info("时间基准切换为：%s", normalized)
            self._mode = normalized

    def mode(self) -> str:
        with self._lock:
            return self._mode

    # ---- 读取 ----------------------------------------------------------
    def _now(self) -> datetime:
        """当前系统时间。测试可替换它，避免用例依赖真实时钟（跨午夜会翻车）。"""
        return datetime.now()

    def now(self) -> datetime:
        """当前时间。跟随系统时就是系统时间；网络模式下是校准后的时间。"""
        with self._lock:
            mode, offset = self._mode, self._offset
        current = self._now()
        if mode == SOURCE_SYSTEM or not offset:
            return current
        return current + timedelta(seconds=offset)

    def today(self) -> date:
        return self.now().date()

    def offset_seconds(self) -> float:
        with self._lock:
            return self._offset

    def synced(self) -> bool:
        with self._lock:
            return self._synced_at is not None and not self._offset == 0.0

    def last_error(self) -> str:
        with self._lock:
            return self._last_error

    def set_offset(self, seconds: float, source: str = "手动") -> None:
        """直接设置偏差（供测试与手动校准使用）。"""
        with self._lock:
            self._offset = float(seconds)
            self._synced_at = self._now()
            self._source = source
            self._last_error = ""

    def reset(self) -> None:
        """清掉偏差（系统时钟被校正过之后应该调用）。"""
        with self._lock:
            self._offset = 0.0
            self._synced_at = None
            self._source = ""
            self._last_error = ""

    def status(self) -> dict:
        with self._lock:
            offset = self._offset
            synced_at = self._synced_at
            source = self._source
            error = self._last_error
            mode = self._mode
        return {
            "mode": mode,
            "mode_text": "跟随系统时间" if mode == SOURCE_SYSTEM else "使用网络时间偏移",
            "offset": offset,
            "offset_text": describe_offset(offset),
            "synced": synced_at is not None,
            "synced_at": synced_at.isoformat(timespec="seconds") if synced_at else "",
            "source": source,
            "error": error,
            "needs_attention": abs(offset) >= NOTICE_THRESHOLD_SECONDS,
        }

    # ---- 校准 ----------------------------------------------------------
    def sync(self, sources: Iterable[str] | None = None, timeout: float = 4.0,
             total_timeout: float = 10.0) -> bool:
        """读取网络标准时间并记录偏差。任一来源成功即返回 True；全部失败保持原状。

        总耗时有上限：断网时不能让「正在校准…」一直挂着。
        """
        deadline = time.monotonic() + total_timeout
        for url in (tuple(sources) if sources else DEFAULT_TIME_SOURCES):
            if time.monotonic() >= deadline:
                with self._lock:
                    self._last_error = self._last_error or "等待时间来源响应超时"
                break
            try:
                if self._sync_once(url, timeout):
                    return True
            except Exception as exc:
                with self._lock:
                    self._last_error = f"{url}: {exc}"
                log.debug("时间校准来源失败（%s）：%s", url, exc)
        log.info("时间校准未成功，继续使用本机时间（%s）", self.last_error())
        return False

    def _sync_once(self, url: str, timeout: float) -> bool:
        request = urllib.request.Request(
            url, method="HEAD", headers={"User-Agent": "yeccsh-clock/1.0"},
        )
        before = datetime.now(timezone.utc)
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            header = resp.headers.get("Date")
        after = datetime.now(timezone.utc)

        if not header:
            raise ValueError("响应里没有 Date 头")
        server = parsedate_to_datetime(header)
        if server.tzinfo is None:
            server = server.replace(tzinfo=timezone.utc)

        # 用请求往返的中点近似「本机在服务器发出响应那一刻的时间」
        local_mid = before + (after - before) / 2
        offset = (server - local_mid).total_seconds()
        if abs(offset) > SANITY_LIMIT_SECONDS:
            raise ValueError(f"偏差过大（{offset:.0f} 秒），忽略这次结果")

        with self._lock:
            self._offset = offset
            self._synced_at = datetime.now()
            self._source = url
            self._last_error = ""
        log.info("时间已核对：本机偏差 %.1f 秒（来源 %s）", offset, url)
        return True

    def sync_async(self, sources: Iterable[str] | None = None) -> threading.Thread:
        """后台校准，不阻塞启动。"""
        thread = threading.Thread(target=self.sync, args=(sources,),
                                  name="clock-sync", daemon=True)
        thread.start()
        return thread


def describe_offset(offset: float) -> str:
    """把偏差说成人话。"""
    if offset == 0:
        return "与本机时间一致"
    direction = "快" if offset > 0 else "慢"
    seconds = abs(offset)
    if seconds < 1:
        return "与本机时间相差不到 1 秒"
    if seconds < 60:
        return f"网络时间比本机时间{direction} {seconds:.0f} 秒"
    if seconds < 3600:
        return f"网络时间比本机时间{direction} {seconds / 60:.1f} 分钟"
    if seconds < 86400:
        return f"网络时间比本机时间{direction} {seconds / 3600:.1f} 小时"
    return f"网络时间比本机时间{direction} {seconds / 86400:.1f} 天"


def resync_system_time(timeout: int = 30) -> tuple[bool, str]:
    """调用 Windows 时间服务同步系统时钟（需要管理员权限）。

    返回 (是否成功, 给用户看的说明)。
    """
    if os.name != "nt":
        return False, "系统时间同步目前只支持 Windows"
    try:
        completed = subprocess.run(["w32tm", "/resync"],
                                   capture_output=True, timeout=timeout)
    except FileNotFoundError:
        return False, "系统里没有 w32tm 命令，无法同步"
    except subprocess.TimeoutExpired:
        return False, "同步超时（Windows 时间服务可能没有运行）"
    except Exception as exc:
        return False, f"同步失败：{exc}"

    raw = (completed.stdout or b"") + (completed.stderr or b"")
    text = ""
    for encoding in ("gbk", "utf-8"):
        try:
            text = raw.decode(encoding).strip()
            break
        except (UnicodeDecodeError, LookupError):
            continue
    if not text:
        text = (raw.decode("utf-8", "ignore")).strip()

    if completed.returncode == 0:
        return True, text or "系统时间已同步"
    denied = "拒绝访问" in text or "denied" in text.lower() or completed.returncode == 5
    hint = "（需要以管理员身份运行本程序）" if denied else ""
    return False, (text or f"w32tm 退出码 {completed.returncode}") + hint


# 全局单例：所有需要「当前时间」的地方都用它
clock = Clock()
