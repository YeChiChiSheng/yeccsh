"""微信授权（wxautox4 激活码套餐）：安装探测 / 激活 / 检测 / 重启。

发行版不内置 wxauto4/wxautox4，用户需要自己安装并购买激活码套餐（wxauto.org）。
这里只做三件轻量的事：
- `activate`：优先在本进程里 import wxautox4 调 `authenticate`，拿不到模块就退到 CLI；
- `check_activation`：只用 CLI 子进程 `wxautox4 auth check`，绝不 import wxautox4
  （导入会初始化 UI 自动化，可能卡住界面线程几十秒）；
- `restart_application`：起一个新的自己再退出当前进程。

调用方（设置页）必须把这些函数放在后台线程里跑，本模块不做线程调度。
激活码属于密钥：绝不写进日志。
"""
from __future__ import annotations

import importlib.util
import locale
import logging
import shutil
import subprocess
import sys

from PySide6.QtCore import QProcess
from PySide6.QtWidgets import QApplication

log = logging.getLogger(__name__)

# CLI 名字（安装 wxautox4 后进 PATH）；模块名依次尝试
CLI_NAME = "wxautox4"
MODULE_CANDIDATES = ("wxautox4", "wxauto4")

NOT_INSTALLED = (
    "未安装 wxautox4：请先到 https://wxauto.org/ 安装并购买激活码套餐。"
    "如果已安装但本软件检测不到，请在命令行运行：wxautox4 auth activate <激活码>"
)

# Windows 下起子进程时不弹黑框（其它平台没有这个常量）
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# 提示信息里保留的 CLI 输出长度：够看清原因，又不至于把整屏日志塞进弹窗
_OUTPUT_LIMIT = 300

CHECK_TIMEOUT = 20


def activation_code(config) -> str:
    """读配置里保存的激活码套餐（内存里是明文，落盘由 config 负责加密）。"""
    if config is None:
        return ""
    return str(config.section("wechat").get("activation_code") or "").strip()


def installed() -> bool:
    """是否装了 wxautox4 或 wxauto4（只查模块，不导入、不初始化 UI 自动化）。"""
    for name in MODULE_CANDIDATES:
        try:
            if importlib.util.find_spec(name) is not None:
                return True
        except Exception:  # 模块存在但父级导入失败等：当作没装，不阻断调用方
            log.debug("探测模块 %s 失败", name, exc_info=True)
    return False


def _text(value) -> str:
    """把子进程输出转成字符串（编码按 UTF-8 / 本地编码 / GBK 依次尝试）。"""
    if not isinstance(value, (bytes, bytearray)):
        return str(value or "")
    for encoding in ("utf-8", locale.getpreferredencoding(False), "gbk"):
        if not encoding:
            continue
        try:
            return bytes(value).decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return bytes(value).decode("utf-8", "replace")


def _tail(proc) -> str:
    """子进程输出的最后 300 字（stdout + stderr），去掉多余空白。"""
    parts = [_text(getattr(proc, "stdout", b"")), _text(getattr(proc, "stderr", b""))]
    output = "\n".join(p.strip() for p in parts if p and p.strip())
    output = output.strip()
    return output[-_OUTPUT_LIMIT:] if output else ""


def _run(exe: str, args: list[str], timeout: float) -> subprocess.CompletedProcess | None:
    """起 CLI 子进程；超时/起不来返回 None（原因由调用方组织成中文提示）。"""
    try:
        return subprocess.run(
            [exe, *args],
            capture_output=True,
            timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        log.warning("wxautox4 %s 超时（%s 秒）", " ".join(args), timeout)
    except Exception as exc:
        log.warning("运行 wxautox4 %s 失败：%s", " ".join(args), exc)
    return None


def _authenticate_in_process(code: str) -> tuple[bool, str, bool]:
    """在本进程里 import wxautox4 并调 authenticate。

    返回 (是否成功, 中文说明, 模块是否可用)。模块不可用时调用方退到 CLI。
    """
    try:
        import wxautox4  # noqa: PLC0415 - 可选依赖，装不上就得走 CLI
    except Exception as exc:
        return False, f"本进程无法导入 wxautox4（{exc}）", False
    try:
        wxautox4.authenticate(code)
    except Exception as exc:
        return False, f"激活失败：{exc}", True
    return True, "激活成功", True


def activate(code: str, timeout: float = 40) -> tuple[bool, str]:
    """用激活码套餐激活 wxautox4，返回 (是否成功, 中文说明)。

    **必须在后台线程调用**：import wxautox4 会初始化 UI 自动化，还可能弹授权界面。
    失败原因直接展示给用户；激活码本身不进日志。
    """
    value = str(code or "").strip()
    if not value:
        return False, "激活码不能为空"

    ok, message, available = _authenticate_in_process(value)
    if ok:
        log.info("wxautox4 激活成功（进程内 authenticate）")
        return True, message
    if available:
        # 模块能用但激活本身失败：再走 CLI 意义不大，直接把原因给用户
        log.info("wxautox4 进程内激活失败：%s", message)
        return False, message

    exe = shutil.which(CLI_NAME)
    if not exe:
        log.info("未找到 %s 命令行，无法激活", CLI_NAME)
        return False, NOT_INSTALLED

    proc = _run(exe, ["auth", "activate", value], timeout)
    if proc is None:
        return False, f"运行 wxautox4 命令行失败或超时（{timeout:g} 秒），请重试"
    detail = _tail(proc)
    if proc.returncode == 0:
        log.info("wxautox4 激活成功（命令行）")
        return True, detail or "激活成功"
    log.info("wxautox4 命令行激活失败，退出码 %s", proc.returncode)
    return False, detail or f"激活失败（wxautox4 退出码 {proc.returncode}）"


def check_activation() -> tuple[bool, str]:
    """尽力判断当前是否已激活：只调 CLI `wxautox4 auth check`，不 import wxautox4。

    拿不到结论时返回 (False, 中文原因)，不抛异常。
    """
    exe = shutil.which(CLI_NAME)
    if not exe:
        return False, "无法检测（未安装 wxautox4）"
    proc = _run(exe, ["auth", "check"], CHECK_TIMEOUT)
    if proc is None:
        return False, "无法检测（wxautox4 命令行没有响应）"
    detail = _tail(proc)
    if proc.returncode == 0:
        return True, detail or "已激活"
    return False, detail or "未激活或已过期"


def restart_application() -> None:
    """重新启动本程序：先起一份新的自己，成功后再退出当前进程。

    打包后（sys.frozen）不带命令行参数；源码运行沿用当前 sys.argv。
    起不来就只告警、不退出，避免用户点了「立即重启」发现软件直接关了。
    """
    program = sys.executable
    arguments = [] if getattr(sys, "frozen", False) else list(sys.argv)
    try:
        result = QProcess.startDetached(program, arguments)
        started = bool(result[0]) if isinstance(result, tuple) else bool(result)
    except Exception as exc:
        log.warning("重启软件失败：%s", exc)
        return
    if not started:
        log.warning("重启软件失败：起不了新进程（%s）", program)
        return
    log.info("已启动新的进程，退出当前进程")
    QApplication.quit()
