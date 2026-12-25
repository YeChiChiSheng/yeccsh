"""数据设置中的备份密码、隐私开关与恢复确认。"""
from unittest.mock import Mock

import pytest
from PySide6.QtWidgets import QFileDialog, QInputDialog, QLineEdit, QMessageBox

from yeccsh import paths, secret_store
from yeccsh.config import Config
from yeccsh.services.backup import BackupService
from yeccsh.services.messages import MessageStore
from yeccsh.ui.settings_dialog import DataPage


@pytest.fixture
def page(config, monkeypatch, qtbot):
    monkeypatch.setattr(DataPage, "_start_license_check", lambda self: None)
    for method in ("warning", "critical", "information", "question"):
        monkeypatch.setattr(QMessageBox, method, Mock(return_value=QMessageBox.Yes))
    widget = DataPage(config, BackupService(config), MessageStore(), Mock())
    qtbot.addWidget(widget)
    return widget


def _prompt(monkeypatch, *answers):
    prompts = iter(answers)

    def get_text(parent, title, label, echo):
        assert echo == QLineEdit.Password
        answer = next(prompts)
        return (answer or ""), answer is not None

    monkeypatch.setattr(QInputDialog, "getText", get_text)


def test_backup_password_lifecycle(page, config, monkeypatch):
    assert not page.encrypt_cb.isChecked() and not page.password_btn.isEnabled()
    assert "未加密" in page.encryption_hint.text()
    _prompt(monkeypatch, "初始密码", "初始密码", " 新密码 ", " 新密码 ")
    page.encrypt_cb.click()
    assert Config().section("backup")["password"] == "初始密码"
    assert "初始密码" not in paths.config_file().read_text(encoding="utf-8")
    assert page.password_btn.isEnabled()
    page.password_btn.click()
    assert Config().section("backup")["password"] == " 新密码 "
    QMessageBox.question.return_value = QMessageBox.No
    page.encrypt_cb.click()
    assert page.encrypt_cb.isChecked() and config.section("backup")["encrypt"]
    QMessageBox.question.return_value = QMessageBox.Yes
    page.encrypt_cb.click()
    assert not Config().section("backup")["encrypt"]
    assert Config().section("backup")["password"] == ""
    assert not page.password_btn.isEnabled()


@pytest.mark.parametrize("answers", [(None,), ("   ",), ("abc", None), ("abc", "abd")])
def test_invalid_or_cancelled_password_is_not_saved(page, config, monkeypatch, answers):
    save = Mock()
    monkeypatch.setattr(config, "save", save)
    _prompt(monkeypatch, *answers)
    page.encrypt_cb.click()
    assert not page.encrypt_cb.isChecked() and not page.password_btn.isEnabled()
    assert not config.section("backup")["encrypt"]
    save.assert_not_called()


def test_save_error_restores_previous_password_and_privacy(page, config, monkeypatch):
    _prompt(monkeypatch, "旧密码", "旧密码", "新密码", "新密码")
    page.encrypt_cb.click()
    monkeypatch.setattr(config, "save", Mock(side_effect=OSError("磁盘空间不足")))
    page.password_btn.click()
    page.require_dpapi_cb.click()
    assert page.encrypt_cb.isChecked() and config.section("backup")["password"] == "旧密码"
    assert not page.require_dpapi_cb.isChecked() and not config.section("privacy")["require_dpapi"]
    assert QMessageBox.warning.call_count == 2


def test_dpapi_warning_and_strict_mode(page, config, monkeypatch):
    monkeypatch.setattr(secret_store, "_load_win32crypt", lambda: None)
    page._refresh_protection()
    assert "明文" in page.dpapi_hint.text()
    page.encrypt_cb.click()
    assert not page.encrypt_cb.isChecked()
    QMessageBox.warning.assert_called_once()
    page.require_dpapi_cb.click()
    assert Config().section("privacy")["require_dpapi"]
    assert "已阻止" in page.dpapi_hint.text()


def test_restore_encrypted_backup_via_dialog(page, config, monkeypatch):
    session = config.add_session("work", "待恢复")
    sid = session["id"]
    page.messages.append(sid, {"direction": "me", "content": "备份消息"})
    _prompt(monkeypatch, "备份密码", "备份密码", None, "错误密码", "备份密码")
    page.encrypt_cb.click()
    page.backup_btn.click()
    archive, = page.backup.list_backups()
    assert page.backup.is_encrypted(archive)
    page.encrypt_cb.click()
    config.remove_session(sid)
    page.messages.drop(sid)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(archive), ""))
    page.restore_btn.click()  # 取消
    assert not config.find_session(sid)
    QMessageBox.critical.assert_not_called()
    page.restore_btn.click()  # 密码错误
    assert not config.find_session(sid)
    QMessageBox.critical.assert_called_once()
    assert "密码" in QMessageBox.critical.call_args.args[2]
    page.restore_btn.click()
    assert "本次输入的密码" in QMessageBox.question.call_args.args[2]
    assert config.find_session(sid) and page.messages.load(sid)[0]["content"] == "备份消息"
    assert not config.section("backup")["encrypt"]
    assert config.section("backup")["password"] == ""
    assert page.backup_list.count() == 2
    assert all(page.backup.is_encrypted(path) for path in page.backup.list_backups())
    page._on_data_changed.assert_called_once()


def test_plain_backup_warning_and_declining_restore(page, monkeypatch):
    page.backup_btn.click()
    assert "未加密" in QMessageBox.information.call_args.args[2]
    archive, = page.backup.list_backups()
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(archive), ""))
    _prompt(monkeypatch)
    QMessageBox.question.return_value = QMessageBox.No
    page.restore_btn.click()
    assert "未加密" in QMessageBox.question.call_args.args[2]
    page._on_data_changed.assert_not_called()
    assert page.backup.list_backups() == [archive]
