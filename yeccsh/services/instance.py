"""单实例：用本地 socket，而不是共享内存。

两者的区别在「异常退出」这一种情况：
- 共享内存段在进程被强杀后，仍可能被判成「有实例在跑」，于是用户双击后只看到一句
  「应用已在运行」，而托盘里根本没有图标 —— 完全被挡住；
- 本地 socket 的名字由系统回收，进程没了名字就没了。

顺带实现了更符合直觉的第二个行为：再次双击时不再只弹一句提示就退出，
而是让已经开着的那个窗口弹到前台。
"""
from __future__ import annotations

import logging

from PySide6.QtNetwork import QLocalServer, QLocalSocket

log = logging.getLogger(__name__)

INSTANCE_KEY = "yeccsh-single-instance"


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


def acquire(key: str = INSTANCE_KEY, on_activate=None) -> QLocalServer | None:
    """尝试成为唯一实例。

    返回 QLocalServer 表示「本次是主实例」；返回 None 表示「已有实例，已请它显示窗口」。
    监听失败时仍返回 server（宁可允许并存，也不要让用户起不来）。
    """
    if notify_existing(key):
        log.info("已有实例在运行，已请求它显示窗口")
        return None

    QLocalServer.removeServer(key)  # 清掉上次崩溃可能残留的名字
    server = QLocalServer()
    if not server.listen(key):
        log.warning("单实例监听失败（%s），本次启动仍继续", server.errorString())
        return server
    if on_activate is not None:
        server.newConnection.connect(on_activate)
    return server
