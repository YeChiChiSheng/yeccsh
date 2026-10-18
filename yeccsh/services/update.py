"""检查更新：只读取 GitHub 最新 Release 的版本号，不下载、不安装、不改配置。

访问范围严格限制在 `https://api.github.com/repos/{owner}/{repo}/releases/latest`，
带一个能表明身份的 User-Agent（GitHub API 要求），不跟随任何其它地址。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import urllib.error
import urllib.request

from PySide6.QtCore import QObject, Signal

log = logging.getLogger(__name__)

API_ROOT = "https://api.github.com/repos"
USER_AGENT = "yeccsh-updater"
NOTES_LIMIT = 2000

# repo 为空时统一用这句：调用方（设置页/启动检查）直接拿 error 展示
EMPTY_REPO_ERROR = "未配置更新源（设置里填 GitHub 仓库，如 owner/repo）"


class UpdateError(Exception):
    """检查更新失败。消息是中文、可直接展示给用户。"""


def parse_version(text: str) -> tuple[int, ...]:
    """把版本号解析成数字元组，便于比较。

    `v0.1.0` / `0.1.0` / `0.1.0-beta.1` 都只取数字部分（预发布标识忽略），
    解析不出任何数字时返回空元组。
    """
    raw = str(text or "").strip()
    core = re.split(r"[-+]", raw, maxsplit=1)[0].lstrip("vV")
    numbers: list[int] = []
    for piece in core.split("."):
        if not piece.isdigit():
            break
        numbers.append(int(piece))
    return tuple(numbers)


def _version_text(text: str, parsed: tuple[int, ...] | None = None) -> str:
    """把版本号显示成人看的形式（0.1.0 而不是 (0, 1, 0)）。"""
    numbers = parse_version(text) if parsed is None else parsed
    return ".".join(str(n) for n in numbers) if numbers else str(text or "").strip()


def latest_release(repo: str, timeout: float = 8.0) -> dict:
    """读取 GitHub 上最新的正式 Release。

    返回 `{"tag", "version", "url", "published_at", "notes"}`；
    网络错误、404、非 JSON 一律抛 `UpdateError`。`notes` 截断到 2000 字。
    """
    name = str(repo or "").strip().strip("/")
    if not name:
        raise UpdateError(EMPTY_REPO_ERROR)
    url = f"{API_ROOT}/{name}/releases/latest"
    request = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
    })
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise UpdateError(
                f"更新源里没有已发布的版本（{name} 没有 Release，或仓库名写错）"
            ) from exc
        if exc.code in (401, 403, 429):
            raise UpdateError("GitHub 接口访问受限（可能是频率限制），请稍后再试") from exc
        raise UpdateError(f"访问 GitHub 失败（HTTP {exc.code}）") from exc
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        raise UpdateError(f"无法连接 GitHub：{reason}") from exc
    except (TimeoutError, OSError) as exc:
        raise UpdateError("连接 GitHub 超时，请检查网络后重试") from exc

    try:
        data = json.loads(body)
    except ValueError as exc:
        raise UpdateError("GitHub 返回的内容不是合法 JSON") from exc
    if not isinstance(data, dict):
        raise UpdateError("GitHub 返回的数据格式不正确")

    tag = str(data.get("tag_name") or "").strip()
    if not tag:
        raise UpdateError("GitHub 返回的数据里没有版本号（tag_name）")
    version = parse_version(tag)
    if not version:
        raise UpdateError(f"无法识别版本号：{tag}")
    return {
        "tag": tag,
        "version": version,
        "url": str(data.get("html_url") or ""),
        "published_at": str(data.get("published_at") or ""),
        "notes": str(data.get("body") or "")[:NOTES_LIMIT],
    }


def check(current_version: str, repo: str, timeout: float = 8.0) -> dict:
    """比较本机版本与远端最新版本。

    返回 `{"available", "current", "latest", "url", "error"}`；
    未配置更新源或出错时 `available=False` 且 `error` 是中文提示（不抛异常）。
    """
    current = _version_text(current_version)
    empty = {"available": False, "current": current, "latest": "", "url": "",
             "error": EMPTY_REPO_ERROR}
    if not str(repo or "").strip():
        return empty
    try:
        release = latest_release(repo, timeout=timeout)
    except UpdateError as exc:
        return {"available": False, "current": current, "latest": "", "url": "",
                "error": str(exc)}
    except Exception as exc:  # 兜底：界面层只需要一句能看的话
        log.exception("检查更新时发生未预期的错误")
        return {"available": False, "current": current, "latest": "", "url": "",
                "error": f"检查更新失败：{exc}"}

    latest = tuple(release.get("version") or ())
    latest_text = _version_text(release.get("tag", ""), latest)
    known = parse_version(current_version)
    available = bool(latest) and bool(known) and latest > known
    return {
        "available": available,
        "current": current,
        "latest": latest_text,
        "url": str(release.get("url") or ""),
        "error": "",
    }


class UpdateChecker(QObject):
    """后台线程检查更新，结果经 `finished` 信号回到界面线程。

    同一时间只允许一次检查：重复调用会被忽略（返回 False），避免连点按钮时
    起一串线程。
    """

    finished = Signal(dict)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._lock = threading.Lock()
        self._busy = False

    def busy(self) -> bool:
        with self._lock:
            return self._busy

    def check_async(self, current: str, repo: str) -> bool:
        """发起一次后台检查；已有检查在跑时返回 False 并忽略本次请求。"""
        with self._lock:
            if self._busy:
                return False
            self._busy = True
        threading.Thread(target=self._run, args=(current, repo),
                         name="update-check", daemon=True).start()
        return True

    def _run(self, current: str, repo: str) -> None:
        result = {"available": False, "current": _version_text(current), "latest": "",
                  "url": "", "error": "检查更新失败"}
        try:
            result = check(current, repo)
        except Exception as exc:
            log.exception("检查更新失败")
            result = {"available": False, "current": _version_text(current), "latest": "",
                      "url": "", "error": f"检查更新失败：{exc}"}
        finally:
            with self._lock:
                self._busy = False
        try:
            self.finished.emit(result)
        except RuntimeError:
            log.debug("设置页已销毁，更新检查结果不再回传")
