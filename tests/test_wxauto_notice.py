"""微信授权提醒窗口 + wxautox4 激活服务 + 设置页「微信授权」组。

真实激活需要有效授权码与已安装的 wxautox4，这里一律用 monkeypatch 的假模块/假子进程，
不联网、不起真实进程、不弹真实模态框。
"""
from __future__ import annotations

import json
import sys

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QLineEdit, QMessageBox

from yeccsh import paths
from yeccsh.config import Config
from yeccsh.services import wxauto_license
from yeccsh.ui.wxauto_notice import (
    LINE_ONE,
    LINE_TWO,
    POINT_SIZE,
    WxautoNoticeDialog,
    asset_path,
    show_notice_if_needed,
)

NEED_ASSET = pytest.mark.skipif(
    not asset_path().exists(), reason="缺少 assets/wxauto_main_web.webp"
)

FAKE_EXE = r"C:\Tools\wxautox4.exe"


class FakeProc:
    """假的 subprocess.CompletedProcess。"""

    def __init__(self, returncode=0, stdout=b"", stderr=b""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


# ---------------- 提醒窗口 ----------------

@NEED_ASSET
def test_notice_dialog_shows_image_at_original_size(config, qtbot):
    dlg = WxautoNoticeDialog(config)
    qtbot.addWidget(dlg)
    pix = dlg.image_label.pixmap()
    assert pix is not None and not pix.isNull()
    assert (pix.width(), pix.height()) == (1200, 454)
    assert dlg.image_label.hasScaledContents() is False, "图片必须原尺寸显示，不缩放"


def test_notice_dialog_text_and_font(config, qtbot):
    dlg = WxautoNoticeDialog(config)
    qtbot.addWidget(dlg)
    assert dlg.windowTitle() == "微信授权提醒"
    for label, text in ((dlg.line_one_label, LINE_ONE), (dlg.line_two_label, LINE_TWO)):
        assert label.text() == text
        assert label.font().pointSize() == POINT_SIZE == 10
        assert label.alignment() & Qt.AlignHCenter
    assert dlg.close_btn.text() == "关闭"


def test_close_button_marks_shown_without_quitting(config, qtbot, monkeypatch):
    quit_calls: list[int] = []
    monkeypatch.setattr(QApplication, "quit",
                        staticmethod(lambda *a, **k: quit_calls.append(1)))
    dlg = WxautoNoticeDialog(config)
    qtbot.addWidget(dlg)
    dlg.show()
    dlg.close_btn.click()
    assert config.section("ui").get("wxauto_notice_shown") is True
    assert quit_calls == [], "关闭提醒窗口只能回到主界面，不能退出软件"


def test_reject_marks_shown_without_quitting(config, qtbot, monkeypatch):
    quit_calls: list[int] = []
    monkeypatch.setattr(QApplication, "quit",
                        staticmethod(lambda *a, **k: quit_calls.append(1)))
    dlg = WxautoNoticeDialog(config)
    qtbot.addWidget(dlg)
    dlg.show()
    dlg.reject()
    assert config.section("ui").get("wxauto_notice_shown") is True
    assert quit_calls == []


def test_notice_shown_flag_survives_reload(config):
    dlg = WxautoNoticeDialog(config)
    dlg.reject()
    assert Config().section("ui").get("wxauto_notice_shown") is True


@pytest.fixture
def exec_calls(monkeypatch):
    calls: list[WxautoNoticeDialog] = []
    monkeypatch.setattr(WxautoNoticeDialog, "exec",
                        lambda self: calls.append(self) or 0)
    return calls


def test_show_notice_if_needed_shows_once(config, exec_calls):
    assert show_notice_if_needed(config) is True
    assert len(exec_calls) == 1


def test_show_notice_if_needed_skips_when_already_shown(config, exec_calls):
    config.update_section("ui", wxauto_notice_shown=True)
    assert show_notice_if_needed(config) is False
    assert exec_calls == []


def test_show_notice_if_needed_skips_when_code_saved(config, exec_calls):
    config.update_section("wechat", activation_code="已买好的套餐码")
    assert show_notice_if_needed(config) is False
    assert exec_calls == []


# ---------------- 激活服务 ----------------

def test_installed_detects_either_module(monkeypatch):
    def fake_find_spec(name):
        return object() if name == "wxauto4" else None

    monkeypatch.setattr(wxauto_license.importlib.util, "find_spec", fake_find_spec)
    assert wxauto_license.installed() is True
    monkeypatch.setattr(wxauto_license.importlib.util, "find_spec", lambda name: None)
    assert wxauto_license.installed() is False


def test_activation_code_reads_config(config):
    config.update_section("wechat", activation_code="  CODE-X  ")
    assert wxauto_license.activation_code(config) == "CODE-X"


def test_activate_uses_authenticate_in_process(monkeypatch):
    seen = {}

    class FakeModule:
        @staticmethod
        def authenticate(code):
            seen["code"] = code

    monkeypatch.setitem(sys.modules, "wxautox4", FakeModule)
    ok, message = wxauto_license.activate("CODE-1")
    assert ok is True
    assert seen["code"] == "CODE-1"
    assert "成功" in message


def test_activate_reports_authenticate_error(monkeypatch):
    class FakeModule:
        @staticmethod
        def authenticate(code):
            raise RuntimeError("授权码已过期")

    monkeypatch.setitem(sys.modules, "wxautox4", FakeModule)
    ok, message = wxauto_license.activate("CODE-2")
    assert ok is False
    assert "授权码已过期" in message


def test_activate_falls_back_to_cli(monkeypatch):
    # sys.modules 里放 None 会让 import 直接失败，模拟「没装模块但有 exe」
    monkeypatch.setitem(sys.modules, "wxautox4", None)
    calls = {}

    def fake_run(cmd, **kwargs):
        calls["cmd"] = cmd
        calls["kwargs"] = kwargs
        return FakeProc(returncode=0, stdout="激活成功：Plus 套餐".encode())

    monkeypatch.setattr(wxauto_license.shutil, "which",
                        lambda name: FAKE_EXE if name == "wxautox4" else None)
    monkeypatch.setattr(wxauto_license.subprocess, "run", fake_run)

    ok, message = wxauto_license.activate("CODE-3", timeout=7)
    assert ok is True
    assert calls["cmd"] == [FAKE_EXE, "auth", "activate", "CODE-3"]
    assert calls["kwargs"]["capture_output"] is True
    assert calls["kwargs"]["timeout"] == 7
    assert "Plus" in message


def test_activate_cli_failure_returns_output(monkeypatch):
    monkeypatch.setitem(sys.modules, "wxautox4", None)
    monkeypatch.setattr(wxauto_license.shutil, "which", lambda name: FAKE_EXE)
    monkeypatch.setattr(
        wxauto_license.subprocess, "run",
        lambda cmd, **kw: FakeProc(returncode=2, stderr="授权码无效".encode()),
    )
    ok, message = wxauto_license.activate("CODE-4")
    assert ok is False
    assert "授权码无效" in message


def test_activate_without_anything_reports_chinese_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "wxautox4", None)
    monkeypatch.setattr(wxauto_license.shutil, "which", lambda name: None)
    ok, message = wxauto_license.activate("CODE-5")
    assert ok is False
    assert "未安装" in message and "wxautox4" in message


def test_activate_rejects_empty_code():
    ok, message = wxauto_license.activate("   ")
    assert ok is False
    assert "不能为空" in message


def test_activate_does_not_log_code(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "wxautox4", None)
    monkeypatch.setattr(wxauto_license.shutil, "which", lambda name: None)
    with caplog.at_level("DEBUG", logger=wxauto_license.__name__):
        wxauto_license.activate("CODE-SECRET-LOG")
    assert "CODE-SECRET-LOG" not in caplog.text


def test_check_activation_uses_cli_subprocess(monkeypatch):
    calls = {}
    monkeypatch.setitem(sys.modules, "wxautox4", None)  # auth check 绝不该 import 模块
    monkeypatch.setattr(wxauto_license.shutil, "which", lambda name: FAKE_EXE)

    def fake_run(cmd, **kwargs):
        calls["cmd"] = cmd
        calls["kwargs"] = kwargs
        return FakeProc(returncode=0, stdout="已激活，有效期至 2027-01-01".encode())

    monkeypatch.setattr(wxauto_license.subprocess, "run", fake_run)
    ok, message = wxauto_license.check_activation()
    assert ok is True
    assert calls["cmd"] == [FAKE_EXE, "auth", "check"]
    assert "2027" in message


def test_check_activation_without_exe_does_not_raise(monkeypatch):
    monkeypatch.setattr(wxauto_license.shutil, "which", lambda name: None)
    ok, message = wxauto_license.check_activation()
    assert ok is False
    assert "无法检测" in message


@pytest.fixture
def restart_spy(monkeypatch):
    """记录 restart_application 起的新进程参数与是否退出当前进程。"""
    spy = {"calls": [], "quit": 0}

    def fake_start_detached(program, arguments):
        spy["calls"].append((program, list(arguments)))
        return True, 4321

    monkeypatch.setattr(wxauto_license.QProcess, "startDetached",
                        staticmethod(fake_start_detached))
    monkeypatch.setattr(QApplication, "quit",
                        staticmethod(lambda *a, **k: spy.__setitem__("quit", spy["quit"] + 1)))
    return spy


def test_restart_from_source_reuses_argv(restart_spy, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["app.py", "--page", "data"])
    monkeypatch.delattr(sys, "frozen", raising=False)
    wxauto_license.restart_application()
    assert restart_spy["calls"] == [(sys.executable, ["app.py", "--page", "data"])]
    assert restart_spy["quit"] == 1


def test_restart_from_frozen_build_has_no_arguments(restart_spy, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "argv", ["yeccsh.exe", "--ignored"])
    wxauto_license.restart_application()
    assert restart_spy["calls"] == [(sys.executable, [])]
    assert restart_spy["quit"] == 1


def test_restart_keeps_running_when_launch_fails(monkeypatch):
    monkeypatch.setattr(wxauto_license.QProcess, "startDetached",
                        staticmethod(lambda program, arguments: (False, 0)))
    monkeypatch.setattr(QApplication, "quit",
                        staticmethod(lambda *a, **k: pytest.fail("起不来新进程时不能退出")))
    wxauto_license.restart_application()


# ---------------- 设置页「微信授权」组 ----------------

@pytest.fixture
def data_page(config, qtbot, monkeypatch):
    from yeccsh.services.backup import BackupService
    from yeccsh.ui.settings_dialog import DataPage

    # 检测走后台线程：先换成假结果，避免真的去探测本机安装
    monkeypatch.setattr(wxauto_license, "check_activation",
                        lambda: (False, "假检测：未激活"))
    page = DataPage(config, BackupService(config))
    qtbot.addWidget(page)
    return page


def test_activation_code_is_password_field(data_page, config):
    config.update_section("wechat", activation_code="CODE-SAVED")
    data_page._load_license_settings()
    assert data_page.activation_edit.echoMode() == QLineEdit.Password
    assert data_page.activation_edit.text() == "CODE-SAVED"
    assert data_page.activation_edit.placeholderText() == "粘贴激活码套餐"


def test_license_status_comes_from_background_check(data_page, qtbot):
    data_page._start_license_check()
    qtbot.waitUntil(lambda: "未激活" in data_page.license_status_label.text(),
                    timeout=3000)


def test_save_activation_code_is_encrypted_on_disk(data_page, config, qtbot, monkeypatch):
    monkeypatch.setattr(wxauto_license, "activate",
                        lambda code, timeout=40: (False, "假失败：授权码无效"))
    warned: list[tuple] = []
    monkeypatch.setattr(QMessageBox, "warning",
                        staticmethod(lambda *a, **k: warned.append(a)))

    data_page.activation_edit.setText("CODE-SECRET-1")
    data_page._do_activate()

    assert config.section("wechat")["activation_code"] == "CODE-SECRET-1"
    raw = paths.config_file().read_text(encoding="utf-8")
    assert "CODE-SECRET-1" not in raw, "激活码不能明文落盘"
    on_disk = json.loads(raw)["wechat"]["activation_code"]
    assert on_disk.startswith(("dpapi:", "plain:"))
    # 失败的激活回到界面线程后弹警告，并提示激活码已保存
    qtbot.waitUntil(lambda: warned != [], timeout=3000)
    assert "激活码已保存" in warned[0][2]
    assert data_page.activation_save_btn.isEnabled() is True


def test_save_activation_code_success_offers_restart(data_page, config, qtbot, monkeypatch):
    from yeccsh.ui.settings_dialog import DataPage

    monkeypatch.setattr(wxauto_license, "activate",
                        lambda code, timeout=40: (True, "激活成功"))
    restarted: list[int] = []
    monkeypatch.setattr(wxauto_license, "restart_application",
                        lambda: restarted.append(1))
    monkeypatch.setattr(DataPage, "_ask_restart", lambda self, message="": True)

    data_page.activation_edit.setText("CODE-OK")
    data_page._do_activate()
    qtbot.waitUntil(lambda: restarted == [1], timeout=3000)
    assert "激活成功" in data_page.license_status_label.text()


def test_restart_can_be_postponed(data_page, monkeypatch):
    from yeccsh.ui.settings_dialog import DataPage

    restarted: list[int] = []
    monkeypatch.setattr(wxauto_license, "restart_application",
                        lambda: restarted.append(1))
    monkeypatch.setattr(DataPage, "_ask_restart", lambda self, message="": False)
    data_page._on_license_activate_done(True, "激活成功")
    assert restarted == []
    assert data_page.activation_save_btn.isEnabled() is True


def test_empty_code_is_not_saved(data_page, config, monkeypatch):
    infos: list[tuple] = []
    monkeypatch.setattr(QMessageBox, "information",
                        staticmethod(lambda *a, **k: infos.append(a)))
    data_page.activation_edit.setText("   ")
    data_page._do_activate()
    assert config.section("wechat")["activation_code"] == ""
    assert infos != []


def test_notice_button_opens_dialog(data_page, monkeypatch):
    opened: list[WxautoNoticeDialog] = []
    monkeypatch.setattr(WxautoNoticeDialog, "exec",
                        lambda self: opened.append(self) or 0)
    data_page.license_notice_btn.click()
    assert len(opened) == 1
    assert opened[0].config is data_page.config


def test_plaintext_activation_code_is_migrated(data_home):
    """旧配置里的明文激活码：载入即加密落盘（与 API Key 同样处理）。"""
    path = paths.config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"wechat": {"activation_code": "CODE-LEGACY"}}),
                    encoding="utf-8")

    cfg = Config()
    assert cfg.section("wechat")["activation_code"] == "CODE-LEGACY"
    raw = path.read_text(encoding="utf-8")
    assert "CODE-LEGACY" not in raw
    assert json.loads(raw)["wechat"]["activation_code"].startswith(("dpapi:", "plain:"))
