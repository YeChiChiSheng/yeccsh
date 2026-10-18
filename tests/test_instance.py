"""单实例：本地 socket 方案（换成它的原因是共享内存会在异常退出后误判）。"""
from __future__ import annotations

import os
import subprocess
import sys
import uuid

import pytest
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from yeccsh.services import instance
from yeccsh.services.instance import InstanceError, InstanceServer, acquire, notify_existing


@pytest.fixture
def key():
    # 名字带上进程号与随机串：同时跑多份 pytest 时不至于抢同一个管道名
    name = f"yeccsh-test-instance-{os.getpid()}-{uuid.uuid4().hex[:8]}"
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


def test_second_acquire_is_rejected_by_named_mutex(qapp, key, monkeypatch):
    """回归：Windows 上同名 QLocalServer 可以同时监听，真正的互斥必须靠命名互斥量。"""
    # 即便唤醒通道可用，第二个实例也必须被互斥量挡住
    monkeypatch.setattr(instance, "_notify_with_retry", lambda *a, **k: True)
    first = acquire(key=key)
    assert first is not None
    try:
        assert acquire(key=key) is None, "互斥量已被占用时不能再成为主实例"
    finally:
        first.close()
        QLocalServer.removeServer(key)


def test_mutex_is_released_after_close(qapp, key):
    """进程退出（这里是 close）后互斥量必须释放，下一次双击能正常启动。"""
    first = acquire(key=key)
    assert first is not None
    first.close()
    QLocalServer.removeServer(key)

    again = acquire(key=key)
    assert again is not None, "上一实例释放互斥量后应能重新启动"
    again.close()
    QLocalServer.removeServer(key)


def test_listen_failure_still_primary_when_mutex_held(qapp, key, monkeypatch):
    """互斥量已经拿到时，唤醒 socket 监听失败不应阻止启动（只影响二次唤醒）。"""
    monkeypatch.setattr(QLocalServer, "listen", lambda self, name: False)
    monkeypatch.setattr(QLocalServer, "errorString", lambda self: "拒绝访问。")

    server = acquire(key=key)
    try:
        assert server is not None, "单实例互斥已生效，不能因此拒绝启动"
        assert server.isListening() is False
    finally:
        server.close()
        QLocalServer.removeServer(key)


def test_mutex_creation_failure_raises(qapp, key, monkeypatch):
    """真的拿不到互斥量时必须明确报错，而不是伪装成主实例。"""
    def boom(name):
        raise InstanceError("无法创建单实例互斥量（模拟权限不足）。")

    monkeypatch.setattr(instance, "_create_mutex", boom)
    with pytest.raises(InstanceError) as exc:
        acquire(key=key)
    assert "权限不足" in str(exc.value)


def test_secondary_retries_notification_while_primary_starts(qapp, key, monkeypatch):
    """输家应多等几次再放弃：赢家可能只是还没来得及监听 socket。"""
    first = acquire(key=key)
    assert first is not None
    answers = iter([False, False, True])
    calls = {"n": 0}

    def fake_notify(*args, **kwargs):
        calls["n"] += 1
        return next(answers)

    monkeypatch.setattr(instance, "notify_existing", fake_notify)
    try:
        assert acquire(key=key) is None
        assert calls["n"] == 3, "应在第三次通知成功后才放弃"
    finally:
        first.close()
        QLocalServer.removeServer(key)


def test_cross_process_secondary_is_rejected(qapp, key):
    """真实跨进程验证：另一个 Python 进程拿不到同名互斥量。"""
    first = acquire(key=key)
    assert first is not None
    script = (
        "import os, sys\n"
        "os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')\n"
        "from PySide6.QtCore import QCoreApplication\n"
        "app = QCoreApplication([])\n"
        "from yeccsh.services.instance import acquire\n"
        f"server = acquire(key={key!r})\n"
        "print('secondary' if server is None else 'primary')\n"
        "if server is not None:\n"
        "    server.close()\n"
    )
    env = dict(os.environ)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
    try:
        result = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True,
            timeout=30, env=env,
        )
    finally:
        first.close()
        QLocalServer.removeServer(key)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("secondary")


def test_connections_are_taken_off_the_pending_queue(qapp, key):
    """回归：服务端必须把连接取走，否则待处理连接会堆满上限，唤醒随之失效。"""
    activated: list[int] = []
    server = acquire(key=key, on_activate=lambda: activated.append(1))
    assert server is not None

    clients = []
    try:
        for i in range(3, 0, -1):
            # 故意保持连接不关：服务端若从不 nextPendingConnection，它会一直堆在队列里
            client = QLocalSocket()
            client.connectToServer(key)
            assert client.waitForConnected(1000)
            for _ in range(200):
                qapp.processEvents()
                if len(activated) == 3 - i + 1:
                    break
            assert len(activated) == 3 - i + 1, "新连接应触发一次唤醒"
            assert server.hasPendingConnections() is False, "连接必须被取走，不能堆在队列里"
            clients.append(client)
    finally:
        for client in clients:
            client.disconnectFromServer()
        server.close()
        QLocalServer.removeServer(key)


def test_wakeup_keeps_working_after_many_launches(qapp, key):
    """连点很多次「再启动」也要一直能唤醒，不能被待处理连接的上限卡住。"""
    activated: list[int] = []
    server = acquire(key=key, on_activate=lambda: activated.append(1))
    assert server is not None

    rounds = server.maxPendingConnections() + 2
    try:
        for i in range(rounds):
            assert notify_existing(key, timeout=100) is True
            for _ in range(200):
                qapp.processEvents()
                if len(activated) == i + 1:
                    break
            assert len(activated) == i + 1, f"第 {i + 1} 次唤醒没触发"
            assert server.hasPendingConnections() is False, "连接必须被取走"
        assert activated == [1] * rounds
    finally:
        server.close()
        QLocalServer.removeServer(key)
