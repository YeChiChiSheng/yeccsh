"""检查更新：版本号解析、GitHub API 解析、版本比较、后台线程与设置页集成。

全部用例都不联网：`urllib.request.urlopen` 一律换成假对象。
"""
from __future__ import annotations

import json
import threading
import urllib.error

import pytest
from PySide6.QtCore import QObject, Signal

from yeccsh import __version__
from yeccsh.services import update as update_service
from yeccsh.services.update import (
    EMPTY_REPO_ERROR,
    UpdateChecker,
    UpdateError,
    check,
    latest_release,
    parse_version,
)

REPO = "owner/yeccsh"


class FakeResponse:
    """urlopen 的假返回值：支持 with 语句与 read()。"""

    def __init__(self, body: str):
        self._body = body.encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def fake_release(tag: str = "v0.2.0", notes: str = "修复若干问题",
                 url: str = "https://github.com/owner/yeccsh/releases/tag/v0.2.0"):
    return {
        "tag_name": tag,
        "html_url": url,
        "published_at": "2026-01-02T03:04:05Z",
        "body": notes,
    }


def install_urlopen(monkeypatch, payload: dict | str):
    """把 urlopen 换成返回固定 JSON 的假实现，并记录请求。"""
    seen: list = []

    def fake_urlopen(request, timeout=None):
        seen.append(request)
        body = payload if isinstance(payload, str) else json.dumps(payload)
        return FakeResponse(body)

    monkeypatch.setattr(update_service.urllib.request, "urlopen", fake_urlopen)
    return seen


# ---- 版本号解析 ---------------------------------------------------------
def test_parse_version_accepts_common_forms():
    assert parse_version("v1.2.3") == (1, 2, 3)
    assert parse_version("1.2.3") == (1, 2, 3)
    assert parse_version("1.2.3-beta.1") == (1, 2, 3)
    assert parse_version("v0.1.0") == (0, 1, 0)


def test_parse_version_tolerates_garbage():
    assert parse_version("") == ()
    assert parse_version(None) == ()
    assert parse_version("0.1") == (0, 1)
    assert parse_version("v0.1.0-rc1") == (0, 1, 0)


# ---- check：未配置更新源 -------------------------------------------------
def test_check_without_repo_does_not_touch_network(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("未配置更新源时不应发起任何网络请求")

    monkeypatch.setattr(update_service.urllib.request, "urlopen", boom)
    result = check("0.1.0", "")
    assert result["available"] is False
    assert result["error"] == EMPTY_REPO_ERROR
    assert "未配置更新源" in result["error"]
    assert result["latest"] == ""
    assert result["current"] == "0.1.0"


def test_check_with_blank_repo_also_skips_network(monkeypatch):
    monkeypatch.setattr(
        update_service.urllib.request, "urlopen",
        lambda *a, **k: pytest.fail("空白 repo 不应联网"),
    )
    assert check("0.1.0", "   ")["available"] is False


# ---- latest_release -----------------------------------------------------
def test_latest_release_parses_github_payload(monkeypatch):
    seen = install_urlopen(monkeypatch, fake_release())
    release = latest_release(REPO)
    assert release["tag"] == "v0.2.0"
    assert release["version"] == (0, 2, 0)
    assert release["url"].endswith("/releases/tag/v0.2.0")
    assert release["published_at"] == "2026-01-02T03:04:05Z"
    assert release["notes"] == "修复若干问题"

    request = seen[0]
    assert request.full_url == f"https://api.github.com/repos/{REPO}/releases/latest"
    assert request.get_header("User-agent") == "yeccsh-updater"
    assert request.get_header("Accept") == "application/vnd.github+json"


def test_latest_release_truncates_notes(monkeypatch):
    install_urlopen(monkeypatch, fake_release(notes="长" * 3000))
    assert len(latest_release(REPO)["notes"]) == update_service.NOTES_LIMIT


def test_latest_release_404_raises_update_error(monkeypatch):
    def not_found(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 404, "Not Found", None, None)

    monkeypatch.setattr(update_service.urllib.request, "urlopen", not_found)
    with pytest.raises(UpdateError) as excinfo:
        latest_release(REPO)
    assert "没有已发布的版本" in str(excinfo.value)


def test_latest_release_bad_json_raises_update_error(monkeypatch):
    install_urlopen(monkeypatch, "<html>这不是 JSON</html>")
    with pytest.raises(UpdateError) as excinfo:
        latest_release(REPO)
    assert "JSON" in str(excinfo.value)


def test_latest_release_network_error_raises_update_error(monkeypatch):
    def offline(request, timeout=None):
        raise urllib.error.URLError("getaddrinfo failed")

    monkeypatch.setattr(update_service.urllib.request, "urlopen", offline)
    with pytest.raises(UpdateError) as excinfo:
        latest_release(REPO)
    assert "无法连接 GitHub" in str(excinfo.value)


# ---- check：版本比较 ----------------------------------------------------
def test_check_reports_newer_release(monkeypatch):
    install_urlopen(monkeypatch, fake_release("v0.2.0"))
    result = check("0.1.0", REPO)
    assert result["available"] is True
    assert result["latest"] == "0.2.0"
    assert result["current"] == "0.1.0"
    assert result["url"].endswith("/releases/tag/v0.2.0")
    assert result["error"] == ""


def test_check_same_version_is_not_newer(monkeypatch):
    install_urlopen(monkeypatch, fake_release("v0.1.0"))
    result = check("0.1.0", REPO)
    assert result["available"] is False
    assert result["latest"] == "0.1.0"
    assert result["error"] == ""


def test_check_older_remote_is_not_newer(monkeypatch):
    install_urlopen(monkeypatch, fake_release("v0.0.9"))
    assert check("0.1.0", REPO)["available"] is False


def test_check_turns_errors_into_message(monkeypatch):
    def offline(request, timeout=None):
        raise urllib.error.URLError("网络不可达")

    monkeypatch.setattr(update_service.urllib.request, "urlopen", offline)
    result = check("0.1.0", REPO)
    assert result["available"] is False
    assert "无法连接 GitHub" in result["error"]


# ---- UpdateChecker：后台线程 --------------------------------------------
def test_update_checker_emits_result_from_thread(qtbot, monkeypatch):
    monkeypatch.setattr(
        update_service, "check",
        lambda current, repo: {"available": True, "current": current,
                               "latest": "0.2.0", "url": "u", "error": ""},
    )
    checker = UpdateChecker()
    with qtbot.waitSignal(checker.finished, timeout=3000) as blocker:
        assert checker.check_async("0.1.0", REPO) is True
    assert blocker.args[0]["available"] is True
    assert blocker.args[0]["latest"] == "0.2.0"
    assert checker.busy() is False


def test_update_checker_ignores_reentrant_call(qtbot, monkeypatch):
    gate = threading.Event()

    def slow_check(current, repo):
        gate.wait(5)
        return {"available": False, "current": current, "latest": "0.1.0",
                "url": "", "error": ""}

    monkeypatch.setattr(update_service, "check", slow_check)
    checker = UpdateChecker()
    # 先连好接收方再发起检查：否则信号可能在等信号之前就发完了
    results: list[dict] = []
    checker.finished.connect(results.append)
    assert checker.check_async("0.1.0", REPO) is True
    assert checker.check_async("0.1.0", REPO) is False
    gate.set()
    qtbot.waitUntil(lambda: bool(results), timeout=3000)
    assert results[0]["latest"] == "0.1.0"
    assert checker.busy() is False


def test_update_checker_survives_check_exception(qtbot, monkeypatch):
    def broken(current, repo):
        raise RuntimeError("意外错误")

    monkeypatch.setattr(update_service, "check", broken)
    checker = UpdateChecker()
    with qtbot.waitSignal(checker.finished, timeout=3000) as blocker:
        checker.check_async("0.1.0", REPO)
    assert "意外错误" in blocker.args[0]["error"]
    assert blocker.args[0]["available"] is False


# ---- 设置页集成 ---------------------------------------------------------
class FakeChecker(QObject):
    """同步回调的假检查器：不进线程，方便断言界面文案。"""

    finished = Signal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.calls: list[tuple[str, str]] = []
        self.result = {"available": False, "current": "0.1.0", "latest": "",
                       "url": "", "error": ""}

    def check_async(self, current, repo):
        self.calls.append((current, repo))
        self.finished.emit(dict(self.result))
        return True


@pytest.fixture
def display_page(config, qapp, qtbot, monkeypatch):
    from yeccsh.ui import settings_dialog as settings

    monkeypatch.setattr(settings, "UpdateChecker", FakeChecker)
    page = settings.DisplayPage(config, qapp)
    qtbot.addWidget(page)
    return page


def test_display_page_loads_update_settings(config, qapp, qtbot, monkeypatch):
    from yeccsh.ui import settings_dialog as settings

    config.update_section("update", repo="owner/yeccsh", check_on_start=True)
    config.save()
    monkeypatch.setattr(settings, "UpdateChecker", FakeChecker)
    page = settings.DisplayPage(config, qapp)
    qtbot.addWidget(page)
    assert page.repo_edit.text() == "owner/yeccsh"
    assert page.repo_edit.placeholderText() == "owner/repo"
    assert page.check_on_start.isChecked() is True
    assert page.status_label.objectName() == "hint"


def test_display_page_persists_update_settings(display_page, config):
    page = display_page
    page.repo_edit.setText("owner/yeccsh")
    page.repo_edit.editingFinished.emit()
    page.check_on_start.setChecked(True)
    section = config.section("update")
    assert section["repo"] == "owner/yeccsh"
    assert section["check_on_start"] is True


def test_display_page_saves_repo_when_hidden(display_page, config):
    """直接关窗口（焦点没离开输入框）也要把仓库名存下来。"""
    page = display_page
    page.show()
    page.repo_edit.setText("owner/hidden")
    page.hide()
    assert config.section("update")["repo"] == "owner/hidden"


def test_display_page_shows_new_version(display_page, config, monkeypatch):
    from yeccsh.ui import settings_dialog as settings

    page = display_page
    page._update_checker.result = {"available": True, "current": "0.1.0",
                                   "latest": "0.2.0",
                                   "url": "https://github.com/owner/yeccsh/releases",
                                   "error": ""}
    shown: list[tuple[str, str, str]] = []
    monkeypatch.setattr(settings.DisplayPage, "_notify_new_version",
                        lambda self, latest, current, url: shown.append((latest, current, url)))

    page.repo_edit.setText("owner/yeccsh")
    page.check_btn.click()

    assert config.section("update")["repo"] == "owner/yeccsh"
    assert page._update_checker.calls == [(__version__, "owner/yeccsh")]
    assert "发现新版本 0.2.0" in page.status_label.text()
    assert page.check_btn.isEnabled() is True
    assert shown == [("0.2.0", "0.1.0", "https://github.com/owner/yeccsh/releases")]


def test_display_page_shows_up_to_date(display_page, monkeypatch):
    from yeccsh.ui import settings_dialog as settings

    page = display_page
    page._update_checker.result = {"available": False, "current": "0.1.0",
                                   "latest": "0.1.0", "url": "", "error": ""}
    monkeypatch.setattr(settings.DisplayPage, "_notify_new_version",
                        lambda self, latest, current, url: pytest.fail("已最新时不该弹窗"))
    page.repo_edit.setText("owner/yeccsh")
    page.check_btn.click()
    assert page.status_label.text() == "已是最新版本 0.1.0"


def test_display_page_shows_error_and_reenables_button(display_page):
    page = display_page
    page._update_checker.result = {"available": False, "current": "0.1.0", "latest": "",
                                   "url": "", "error": "无法连接 GitHub：网络不可达"}
    page.repo_edit.setText("owner/yeccsh")
    page.check_btn.click()
    assert page.status_label.text() == "无法连接 GitHub：网络不可达"
    assert page.check_btn.isEnabled() is True


def test_display_page_empty_repo_shows_hint(display_page):
    page = display_page
    page.repo_edit.clear()                      # 默认仓库已预填，这里显式清空测空仓库提示
    page.repo_edit.editingFinished.emit()
    page._update_checker.result = {"available": False, "current": "0.1.0", "latest": "",
                                   "url": "", "error": EMPTY_REPO_ERROR}
    page.check_btn.click()
    assert page._update_checker.calls == [(__version__, "")]
    assert page.status_label.text() == EMPTY_REPO_ERROR
