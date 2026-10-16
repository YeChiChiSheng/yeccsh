"""单实例：本地 socket 方案（换成它的原因是共享内存会在异常退出后误判）。"""
from __future__ import annotations

import pytest
from PySide6.QtNetwork import QLocalServer

from yeccsh.services.instance import acquire, notify_existing


@pytest.fixture
def key():
    name = "yeccsh-test-instance"
    QLocalServer.removeServer(name)
    yield name
    QLocalServer.removeServer(name)


def test_first_launch_becomes_primary(qapp, key):
    server = acquire(key=key)
    assert server is not None, "首个实例应成为主实例"
    assert notify_existing(key) is True, "注册后应能通知到"
    server.close()
    QLocalServer.removeServer(key)


def test_notify_without_instance_returns_false(qapp, key):
    assert notify_existing(key, timeout=200) is False


def test_second_launch_notifies_existing_and_exits(qapp, key):
    activated: list[int] = []
    server = acquire(key=key, on_activate=lambda: activated.append(1))
    assert server is not None

    # 模拟用户第二次双击
    second = acquire(key=key)
    assert second is None, "已有实例在跑时不应再成为主实例"

    server.waitForNewConnection(1000)
    qapp.processEvents()
    assert activated == [1], "第二次启动应触发「显示已有窗口」"


def test_can_start_again_after_previous_exit(qapp, key):
    """上一个实例退出后名字会被回收，不会像共享内存那样把用户永远挡在外面。"""
    server = acquire(key=key)
    assert server is not None
    server.close()
    QLocalServer.removeServer(key)

    again = acquire(key=key)
    assert again is not None, "上一实例退出后应能重新启动"
    again.close()
    QLocalServer.removeServer(key)


def test_activate_callback_is_wired(qapp, key):
    """主实例关掉窗口后仍能响应第二次启动（回调每次新连接都会触发）。"""
    calls: list[int] = []
    server = acquire(key=key, on_activate=lambda: calls.append(1))
    assert server is not None
    for _ in range(2):
        assert notify_existing(key) is True
        server.waitForNewConnection(1000)
        qapp.processEvents()
    assert calls == [1, 1]
    server.close()
    QLocalServer.removeServer(key)
