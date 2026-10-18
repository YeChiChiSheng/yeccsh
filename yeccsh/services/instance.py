"""单实例：Windows 命名互斥量负责「互斥」，本地 socket 只负责「唤起已有窗口」。

为什么不是只用 QLocalServer：
QLocalServer 在 Windows 上允许多个同名 server 同时 listen（实测 PySide6 6.11）。
两份程序会同时写 config.json（固定 .tmp 名）与 messages.jsonl，并各自跑定时任务，
正是要防止的数据损坏。所以真正的锁换成系统命名互斥量：

- `CreateMutexW` 创建的命名互斥量是跨进程的；第二个进程会得到
  ERROR_ALREADY_EXISTS，据此安静退出（并尽力通知第一个实例显示窗口）。
- 进程退出（包括被强杀）时系统自动回收互斥量，不会像共享内存那样留下
  「有实例在跑」的幽灵锁。

QLocalServer 仍然保留：第二次双击时用它把已有窗口唤到前台。它监听失败不影响
单实例保证（互斥量已经拿到了），只记日志。
"""
from __future__ import annotations

import ctypes
import logging
import os
import tempfile
import time

from PySide6.QtCore import QLockFile, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

log = logging.getLogger(__name__)

INSTANCE_KEY = "yeccsh-single-instance"

_ERROR_ALREADY_EXISTS = 183

if os.name == "nt":
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL,
                                       wintypes.LPCWSTR]
    _kernel32.CreateMutexW.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL


class InstanceError(RuntimeError):
    """没能建立单实例互斥（权限不足、系统调用失败等）。

    这种情况绝不能当成「我是主实例」继续跑：两个进程会同时写同一个配置文件，
    而 config 落盘用的是固定的 .tmp 名，互相覆盖只会丢数据。
    """


class InstanceServer(QLocalServer):
    """主实例持有者：排空唤醒连接，并在关闭时释放跨进程互斥量。

    对端连上之后必须由服务端 `nextPendingConnection()` 把连接取走，
    否则待处理连接会一直堆在队列里（Qt 的上限是 maxPendingConnections），
    堆满以后第二次双击启动就唤不醒窗口了。所以这里收到 newConnection 就排空，再发 activated。
    """

    activated = Signal()

    def __init__(self, mutex_handle=None, lock_file: QLockFile | None = None,
                 parent=None):
        super().__init__(parent)
        self._mutex_handle = mutex_handle
        self._lock_file = lock_file
        self.newConnection.connect(self._drain)

    def _drain(self) -> None:
        took = False
        while True:
            connection = self.nextPendingConnection()
            if connection is None:
                break
            took = True
            connection.disconnectFromServer()
            connection.deleteLater()
        if took:
            self.activated.emit()

    def close(self) -> None:
        """关掉唤醒通道并释放互斥量（可重复调用）。"""
        super().close()
        handle, self._mutex_handle = self._mutex_handle, None
        if handle and os.name == "nt":
            try:
                _kernel32.CloseHandle(handle)
            except Exception:  # pragma: no cover - 释放失败只能交给系统回收
                log.debug("释放单实例互斥量失败", exc_info=True)
        lock_file, self._lock_file = self._lock_file, None
        if lock_file is not None:
            try:
                lock_file.unlock()
            except Exception:  # pragma: no cover
                log.debug("释放单实例锁文件失败", exc_info=True)


def notify_existing(key: str = INSTANCE_KEY, timeout: int = 800) -> bool:
    """通知已有实例把窗口显示出来。没有实例在跑时返回 False。"""
    socket = QLocalSocket()
    socket.connectToServer(key)
    if not socket.waitForConnected(timeout):
        socket.abort()
        return False
    try:
        socket.write(b"show")
        socket.flush()
        socket.waitForBytesWritten(timeout)
    except Exception as exc:  # 对端已关也不影响判断
        log.debug("通知已有实例时出错：%s", exc)
    finally:
        socket.disconnectFromServer()
    return True


def _notify_with_retry(key: str, attempts: int = 3, delay: float = 0.25) -> bool:
    """已有实例正在启动时，它可能还没来得及监听 socket：稍等再试几次。"""
    for attempt in range(attempts):
        if notify_existing(key):
            return True
        if attempt + 1 < attempts:
            time.sleep(delay)
    return False


def _create_mutex(key: str):
    """创建命名互斥量。返回句柄；已有实例持有时返回 None；创建失败抛 InstanceError。"""
    if os.name != "nt":
        return None
    name = f"Local\\{key}"
    handle = _kernel32.CreateMutexW(None, True, name)
    if not handle:
        error = ctypes.get_last_error()
        raise InstanceError(f"无法创建单实例互斥量（系统错误 {error}）。")
    if ctypes.get_last_error() == _ERROR_ALREADY_EXISTS:
        _kernel32.CloseHandle(handle)
        return None
    return handle


def _acquire_lock_file(key: str) -> QLockFile | None:
    """非 Windows 平台的兜底：锁文件同样能跨进程互斥。"""
    lock = QLockFile(os.path.join(tempfile.gettempdir(), f"{key}.lock"))
    lock.setStaleLockTime(30_000)
    if lock.tryLock(200):
        return lock
    error = lock.error()
    if error == QLockFile.LockFailedError:
        # 有其它进程正在持有；删掉残留锁不是我们该做的事
        return None
    if error == QLockFile.PermissionError:
        raise InstanceError("没有权限创建单实例锁文件。")
    raise InstanceError(f"无法创建单实例锁文件（错误码 {error}）。")


def acquire(key: str = INSTANCE_KEY, on_activate=None) -> InstanceServer | None:
    """尝试成为唯一实例。

    返回 InstanceServer 表示「本次是主实例」，收到唤醒时发 activated；
    返回 None 表示「已有实例，已请它显示窗口」，本次启动应当安静退出。
    `on_activate` 是旧签名的回调，等价于连接 activated，保留给老调用方。

    互斥由命名互斥量保证；QLocalServer 监听失败只影响「第二次双击能否唤起窗口」，
    不影响本次启动（日志里会明确记下来）。
    """
    lock_file = None
    if os.name == "nt":
        mutex = _create_mutex(key)
        if mutex is None:
            if _notify_with_retry(key):
                log.info("已有实例在运行，已请求它显示窗口")
            else:
                log.warning("检测到已有实例，但未能唤醒它的窗口（可能仍在启动）")
            return None
    else:
        lock_file = _acquire_lock_file(key)
        if lock_file is None:
            if _notify_with_retry(key):
                log.info("已有实例在运行，已请求它显示窗口")
            else:
                log.warning("检测到已有实例，但未能唤醒它的窗口（可能仍在启动）")
            return None
        mutex = None

    QLocalServer.removeServer(key)  # 清掉上次崩溃可能残留的名字
    server = InstanceServer(mutex_handle=mutex, lock_file=lock_file)
    if not server.listen(key):
        # 互斥量已经拿到，单实例仍然成立；只是这次没法被第二次双击唤醒
        log.warning("单实例互斥已生效，但唤醒通道监听失败（%s）：%s",
                    server.errorString(), key)
    if on_activate is not None:
        server.activated.connect(on_activate)
    return server
