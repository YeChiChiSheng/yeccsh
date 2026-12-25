"""Telegram 接入：走官方 MTProto 协议（Telethon）监听并同步消息。

与微信那条路（wxauto 走 Windows UI 自动化）的本质区别：
这里依赖的是 Telegram **官方公开发布的协议**，不依赖客户端界面，
不会因为客户端升级而失效。代价是首次需要用 api_id/api_hash 登录一次。

线程模型（Telethon 是 asyncio 库，而项目其余部分是同步 + Qt）：
- 在独立线程里跑一个 asyncio 事件循环；
- 需要交互时（验证码、两步验证密码）用 PromptRequest 把问题抛给界面线程并等待回答；
- 新消息通过 on_message 回调（实际是 Qt 信号）交回主线程。

登录凭据（StringSession）用 Windows DPAPI 加密后存到 %APPDATA%\\yeccsh\\telegram.session.enc，
刻意放在 data/ 之外，因此不会被备份或导出。
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import threading
from datetime import datetime
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from .. import paths, secret_store
from .clock import clock

log = logging.getLogger(__name__)

# 代理支持的协议（Telethon/PySocks 不支持 https 代理；不要在这里放行）
_PROXY_SCHEMES = ("socks5", "socks4", "http")

# 退出登录时留给「服务端吊销授权」的时间上界（秒）：界面线程不能无限等
_REVOKE_TIMEOUT = 10.0


class TelegramError(Exception):
    """Telegram 接入错误（会把原因显示给用户）。"""


def _import_telethon():
    try:
        from telethon import TelegramClient, events
        from telethon.errors import SessionPasswordNeededError
        from telethon.sessions import StringSession
    except ImportError as exc:  # pragma: no cover - 依赖缺失时的清晰提示
        raise TelegramError(
            "未安装 telethon，请执行：pip install telethon python-socks"
        ) from exc
    return TelegramClient, events, SessionPasswordNeededError, StringSession


def _has_proxy_support() -> bool:
    """Telethon 1.45 只有在装了 python-socks 时才会真正使用 proxy 参数。"""
    try:
        import python_socks  # noqa: F401
        return True
    except ImportError:
        return False


def parse_proxy(raw: str):
    """把 `socks5://127.0.0.1:7897` 这类字符串转成 Telethon 需要的元组。

    Telethon 的元组顺序是
    `(proxy_type, addr, port, rdns, username, password)`。
    旧实现返回的是 5 元组 `(scheme, host, port, username, password)`，
    带认证的代理会把用户名塞进 rdns、密码塞进 username，认证必然失败。

    返回 6 元组或 None；格式不对抛 TelegramError。
    """
    text = str(raw or "").strip()
    if not text:
        return None
    if "://" not in text:
        text = "socks5://" + text
    parsed = urlparse(text)
    scheme = (parsed.scheme or "").lower()
    if scheme not in _PROXY_SCHEMES:
        raise TelegramError(
            f"不支持的代理协议：{scheme}（可用 {'/'.join(_PROXY_SCHEMES)}；"
            "Telethon 不支持 https 代理）")
    if not parsed.hostname or not parsed.port:
        raise TelegramError("代理地址需要写成 协议://主机:端口，例如 socks5://127.0.0.1:7897")
    return (scheme, parsed.hostname, int(parsed.port), True,
            parsed.username or None, parsed.password or None)


def _proxy_display(proxy) -> str:
    """日志里只显示代理的协议/主机/端口，绝不写用户名密码。"""
    if not proxy:
        return "无"
    return f"{proxy[0]}://{proxy[1]}:{proxy[2]}"


def encrypt_secret(text: str) -> bytes:
    """用当前 Windows 用户的凭据加密（只有同一用户能解开）。

    实际实现委托 `secret_store.protect_bytes`（同一套 DPAPI + `PLAIN:` 兼容格式），
    这里保留字节接口是为了 `telegram.session.enc` 的旧文件继续可读。
    """
    return secret_store.protect_bytes(text.encode("utf-8"), "yeccsh-telegram")


def decrypt_secret(blob: bytes) -> str:
    try:
        return secret_store.unprotect_bytes(blob).decode("utf-8", "ignore")
    except secret_store.SecretError as exc:
        raise TelegramError(f"无法解密登录凭据（{exc}）") from exc


class PromptRequest:
    """在 asyncio 线程里向界面线程索取输入（验证码 / 两步验证密码）。"""

    def __init__(self, kind: str, message: str, timeout: float = 300.0):
        self.kind = kind
        self.message = message
        self.timeout = timeout
        self.value = ""
        self.cancelled = False
        self.settled = False
        self._event = threading.Event()

    def answer(self, value: str) -> None:
        if self.settled:
            return
        self.value = value or ""
        self.settled = True
        self._event.set()

    def cancel(self) -> None:
        if self.settled:
            return
        self.cancelled = True
        self.settled = True
        self._event.set()

    def wait(self, timeout: float | None = None) -> bool:
        return self._event.wait(self.timeout if timeout is None else timeout)


class TelegramService:
    def __init__(self, config):
        self.config = config
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._client = None
        self._handler = None
        self._listening = False
        self._on_message: Callable[[dict], None] | None = None
        self._prompt_handler: Callable[[PromptRequest], None] | None = None
        self._lock = threading.RLock()
        self._authorized = False
        self._me = ""
        self._last_error = ""
        self._last_message_at = ""
        # 导入 telethon 不算便宜：缓存探测结果，避免每次刷新状态都重新 import
        self._installed_checked = False
        self._installed = False

    # ---- 配置与状态 -----------------------------------------------------
    def section(self) -> dict:
        return self.config.section("telegram")

    def enabled(self) -> bool:
        return bool(self.section().get("enabled", False))

    def installed(self) -> bool:
        if self._installed_checked:
            return self._installed
        try:
            _import_telethon()
            self._installed = True
        except TelegramError:
            self._installed = False
        self._installed_checked = True
        return self._installed

    def credentials(self) -> tuple[str, str]:
        section = self.section()
        api_id = str(section.get("api_id") or "").strip()
        api_hash = str(section.get("api_hash") or "").strip()
        return api_id, api_hash

    def configured(self) -> bool:
        api_id, api_hash = self.credentials()
        return bool(api_id and api_hash and str(self.section().get("phone") or "").strip())

    def session_file(self) -> Path:
        return paths.app_data_dir() / "telegram.session.enc"

    def has_session(self) -> bool:
        return self.session_file().exists()

    def authorized(self) -> bool:
        return self._authorized

    def listening(self) -> bool:
        return self._listening

    def status(self) -> dict:
        api_id, api_hash = self.credentials()
        if not self.installed():
            note = "未安装 telethon（pip install telethon python-socks）"
        elif self._authorized:
            # 已登录时登录状态最重要，优先显示
            note = f"已登录：{self._me}" if self._me else "已登录"
            if self._last_error:
                note = f"异常：{self._last_error}"
            elif self._listening:
                note += "　·　监听中"
            else:
                note += "　·　未监听"
        elif not (api_id and api_hash):
            note = "需要 api_id / api_hash（my.telegram.org 申请）"
        elif not self.has_session():
            note = "尚未登录（点「登录 Telegram」）"
        else:
            note = "有登录凭据，尚未连接（点「登录 Telegram」检查）"
        return {
            "installed": self.installed(),
            "configured": bool(api_id and api_hash),
            "has_session": self.has_session(),
            "authorized": self._authorized,
            "listening": self._listening,
            "user": self._me,
            "note": note,
            "last_message_at": self._last_message_at,
            "last_error": self._last_error,
        }

    def set_prompt_handler(self, handler: Callable[[PromptRequest], None] | None) -> None:
        """界面层注入：收到 PromptRequest 后弹输入框，并把结果写回 request。"""
        self._prompt_handler = handler

    # ---- asyncio 桥 -----------------------------------------------------
    def _ensure_loop(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            loop = asyncio.new_event_loop()
            self._loop = loop
            self._thread = threading.Thread(target=self._run_loop, args=(loop,),
                                            name="tg-loop", daemon=True)
            self._thread.start()
            log.debug("Telegram 事件循环已启动")

    def _run_loop(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        # 循环对象显式传进来：stop() 可能在本线程启动前就把 self._loop 收走了
        loop = loop or self._loop
        if loop is None:
            return
        asyncio.set_event_loop(loop)
        try:
            loop.run_forever()
        finally:
            _drain_loop(loop)

    def _submit(self, coro, timeout: float = 90.0):
        """在 asyncio 线程里跑一个协程并等结果（供同步代码调用）。"""
        self._ensure_loop()
        loop = self._loop
        if loop is None or loop.is_closed():
            # 与 stop() 并发时循环可能刚被收走，这里不能 assert 崩掉
            _close_coro(coro)
            raise TelegramError("Telegram 事件循环已关闭")
        try:
            future = asyncio.run_coroutine_threadsafe(coro, loop)
        except RuntimeError as exc:      # 循环在提交的瞬间被关掉
            _close_coro(coro)
            raise TelegramError("Telegram 事件循环已关闭") from exc
        try:
            return future.result(timeout)
        except TimeoutError as exc:
            raise TelegramError(f"操作超时（{timeout:.0f} 秒）") from exc

    def _spawn(self, coro) -> None:
        """在 asyncio 线程里跑协程但不等待（用于持续监听）。"""
        self._ensure_loop()
        assert self._loop is not None
        asyncio.run_coroutine_threadsafe(coro, self._loop)

    def _ask(self, kind: str, message: str) -> str | None:
        """在 asyncio 线程里向界面要输入；无人处理或用户取消时返回 None。"""
        if self._prompt_handler is None:
            raise TelegramError("没有可用的界面输入通道，无法完成登录")
        request = PromptRequest(kind, message)
        try:
            self._prompt_handler(request)
        except RuntimeError as exc:  # 界面已销毁
            raise TelegramError(f"界面不可用：{exc}") from exc
        if not request.wait() or request.cancelled:
            return None
        return request.value.strip()

    # ---- 登录凭据 -------------------------------------------------------
    def _load_session(self) -> str:
        path = self.session_file()
        if not path.exists():
            return ""
        try:
            return decrypt_secret(path.read_bytes())
        except TelegramError:
            raise
        except Exception as exc:
            raise TelegramError(f"读取登录凭据失败：{exc}") from exc

    def _save_session(self, value: str) -> None:
        path = self.session_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        encrypted = encrypt_secret(value)
        if self.config.section("privacy").get("require_dpapi"):
            secret_store.require_protected(encrypted)
        tmp.write_bytes(encrypted)
        tmp.replace(path)
        log.info("Telegram 登录凭据已保存（DPAPI 加密）")

    def forget_session(self, timeout: float = _REVOKE_TIMEOUT) -> None:
        """退出登录：先请服务端吊销授权，再删本地凭据并丢掉内存客户端。

        吊销是「最佳努力」：没有网络、凭据已失效、客户端不支持都只记日志，
        本地凭据照样删除，下次必须重新登录。总耗时上界约 timeout + 3 秒，
        从界面线程调用也不会卡死。
        """
        with self._lock:
            client = self._client
            self._client = None
            self._handler = None
            self._authorized = False
            self._me = ""
            self._last_error = ""
        # 界面上的「退出登录」会先 stop()，此时客户端已被收走；只要本地凭据还在，
        # 就按凭据临时重建一个连接去吊销，否则服务端那条授权会一直有效。
        rebuild = (client is None and self.has_session()
                   and self.configured() and self.installed())
        if client is not None or rebuild:
            try:
                self._submit(self._revoke_async(client), timeout=timeout)
            except Exception as exc:
                log.warning("向 Telegram 吊销登录失败（本地凭据仍会删除）：%s", exc)
        self._shutdown_loop()
        with self._lock:
            self.session_file().unlink(missing_ok=True)
        log.info("Telegram 登录凭据已删除")

    async def _revoke_async(self, client) -> None:
        """尽力让服务端吊销这次登录（client 为 None 时按本地凭据重建一个）。"""
        created = client is None
        if created:
            client = await self._ensure_client()
        try:
            logout = getattr(client, "log_out", None)
            if logout is None:          # 假客户端 / 老版本没有这个方法
                log.debug("客户端不支持 log_out，跳过服务端吊销")
                return
            result = logout()
            if inspect.isawaitable(result):
                await asyncio.wait_for(result, _REVOKE_TIMEOUT)
        finally:
            self._client = None
            if created:
                try:
                    await client.disconnect()
                except Exception as exc:
                    log.debug("断开临时 Telegram 连接时出错：%s", exc)

    # ---- 连接与登录 -----------------------------------------------------
    async def _ensure_client(self):
        TelegramClient, _events, _pw, StringSession = _import_telethon()
        api_id, api_hash = self.credentials()
        if not (api_id and api_hash):
            raise TelegramError("请先填写 api_id 与 api_hash（在 my.telegram.org 申请）")
        if self._client is None:
            session = self._load_session()
            proxy = parse_proxy(self.section().get("proxy") or "")
            if proxy and not _has_proxy_support():
                # 没有 python-socks 时 Telethon 只打一条警告然后忽略代理，
                # 表现为「配置了代理仍然连不上」，这里直接给出明确原因
                raise TelegramError(
                    "已填写 Telegram 代理，但缺少 python-socks 依赖：\n"
                    "  pip install python-socks\n"
                    "（缺少时 Telethon 会忽略代理，连接仍会失败）")
            kwargs = {"proxy": proxy} if proxy else {}
            self._client = TelegramClient(
                StringSession(session), int(api_id), api_hash, **kwargs
            )
            log.info("Telegram 客户端已创建（代理：%s）", _proxy_display(proxy))
        if not self._client.is_connected():
            await self._client.connect()
        return self._client

    async def _login_async(self, phone: str) -> dict:
        _TelegramClient, _events, SessionPasswordNeededError, _StringSession = _import_telethon()
        client = await self._ensure_client()
        if await client.is_user_authorized():
            me = await client.get_me()
            self._authorized = True
            self._me = self._display_name(me)
            self._last_error = ""
            self._save_session(client.session.save())
            return {"ok": True, "user": self._me, "note": "已登录"}

        sent = await client.send_code_request(phone)
        # 等用户输入是阻塞操作：放到工作线程里等，不能把 asyncio 事件循环卡住
        # （否则收消息、断连、其它协程全都停摆）
        code = await asyncio.to_thread(
            self._ask, "code",
            f"Telegram 已把登录验证码发送到 {phone}，"
            "请填写（如发到了已登录设备的 App 里，就看那条消息）：")
        if code is None:
            raise TelegramError("已取消登录")
        try:
            await client.sign_in(phone=phone, code=code,
                                 phone_code_hash=getattr(sent, "phone_code_hash", None))
        except SessionPasswordNeededError:
            password = await asyncio.to_thread(
                self._ask, "password", "该账号开启了两步验证，请填写密码：")
            if password is None:
                raise TelegramError("已取消登录")
            await client.sign_in(password=password)

        me = await client.get_me()
        self._authorized = True
        self._me = self._display_name(me)
        self._last_error = ""
        self._save_session(client.session.save())
        return {"ok": True, "user": self._me, "note": "登录成功"}

    async def _check_async(self) -> dict:
        client = await self._ensure_client()
        if await client.is_user_authorized():
            me = await client.get_me()
            self._authorized = True
            self._me = self._display_name(me)
            self._save_session(client.session.save())
            return {"ok": True, "user": self._me, "note": "已登录"}
        self._authorized = False
        return {"ok": False, "user": "", "note": "需要登录"}

    def login(self, phone: str, timeout: float = 300.0) -> dict:
        """同步登录（应放在后台线程里调用，因为要等用户输入验证码）。"""
        if not self.installed():
            raise TelegramError("未安装 telethon，请执行：pip install telethon python-socks")
        if not self.configured():
            raise TelegramError("请先填写 api_id、api_hash 与手机号")
        try:
            result = self._submit(self._login_async(phone), timeout=timeout)
            log.info("Telegram 登录结果：%s", result.get("note"))
            return result
        except TelegramError:
            raise
        except Exception as exc:
            self._last_error = str(exc)
            log.warning("Telegram 登录失败：%s", exc)
            raise TelegramError(_friendly(exc)) from exc

    def check_login(self, timeout: float = 30.0) -> dict:
        """检查本地凭据是否还有效（不触发验证码流程）。"""
        if not self.has_session() or not self.configured():
            return {"ok": False, "user": "", "note": "尚未登录"}
        try:
            return self._submit(self._check_async(), timeout=timeout)
        except Exception as exc:
            self._last_error = str(exc)
            return {"ok": False, "user": "", "note": _friendly(exc)}

    @staticmethod
    def _display_name(entity) -> str:
        if entity is None:
            return ""
        name = " ".join(filter(None, [getattr(entity, "first_name", ""),
                                      getattr(entity, "last_name", "")])).strip()
        return name or getattr(entity, "username", "") or str(getattr(entity, "id", ""))

    # ---- 监听 -----------------------------------------------------------
    def start_listening(self, on_message: Callable[[dict], None]) -> bool:
        if not self.installed():
            raise TelegramError("未安装 telethon，请执行：pip install telethon python-socks")
        if not self.configured():
            raise TelegramError("请先填写 api_id、api_hash 与手机号")
        with self._lock:
            if self._listening:
                return True
            self._on_message = on_message
            self._listening = True
        self._spawn(self._listen_async())
        log.info("Telegram 监听已启动")
        return True

    async def _listen_async(self) -> None:
        _TelegramClient, events, _pw, _StringSession = _import_telethon()
        try:
            client = await self._ensure_client()
            if not await client.is_user_authorized():
                raise TelegramError("尚未登录，请先点「登录 Telegram」")
            me = await client.get_me()
            self._authorized = True
            self._me = self._display_name(me)
            self._last_error = ""
            self._save_session(client.session.save())
            log.info("Telegram 已连接：%s", self._me)

            # 设置里承诺的「补同步最近消息」：拉取每个会话最近 N 条，
            # 用上次同步时间过滤，避免每次启动把旧消息重复入库
            try:
                await self._sync_history_async(client)
            except Exception as exc:
                log.warning("Telegram 历史补同步失败（不影响实时监听）：%s", exc)

            # 监听协程异常退出后会复用同一个 client 重启：不先摘掉旧 handler
            # 就会注册两次，同一条消息入库两次
            if self._handler is not None:
                try:
                    client.remove_event_handler(self._handler)
                except Exception as exc:
                    log.debug("移除旧的 Telegram 消息处理器失败：%s", exc)
                self._handler = None

            @client.on(events.NewMessage)
            async def on_new(event):  # noqa: ANN001
                try:
                    record = await self._event_to_record(event)
                    if record and self._on_message is not None:
                        self._last_message_at = record.get("ts") or ""
                        self._on_message(record)
                except Exception:
                    log.exception("处理 Telegram 消息失败")

            self._handler = on_new
            await client.run_until_disconnected()
        except TelegramError as exc:
            self._last_error = str(exc)
            log.warning("Telegram 监听终止：%s", exc)
        except Exception as exc:  # 网络/凭据问题
            self._last_error = _friendly(exc)
            log.warning("Telegram 监听异常：%s", exc)
        finally:
            with self._lock:
                self._listening = False

    def stop(self, timeout: float = 15.0) -> None:
        """停止监听：断开连接 → 收掉事件循环线程 → 清掉内存客户端（可重复调用）。"""
        with self._lock:
            self._listening = False
            client, self._client = self._client, None
            self._handler = None
            loop_alive = self._loop is not None and self._thread is not None
        if client is None and not loop_alive:
            log.debug("Telegram 监听未运行，无需停止")
            return
        if client is not None and loop_alive:
            try:
                self._submit(self._disconnect_async(client), timeout=timeout)
            except Exception as exc:
                log.debug("断开 Telegram 连接时出错：%s", exc)
        self._shutdown_loop()
        log.info("Telegram 监听已停止")

    def _shutdown_loop(self) -> None:
        """关闭 asyncio 线程：先在锁内收走引用，再让循环停下并等线程退出。"""
        with self._lock:
            loop, self._loop = self._loop, None
            thread, self._thread = self._thread, None
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(loop.stop)
        except RuntimeError as exc:      # 循环已经关掉了
            log.debug("停止 Telegram 事件循环时出错：%s", exc)
        if thread is not None and thread is not threading.current_thread():
            thread.join(3.0)             # 有上界，不会把界面线程挂住
            if thread.is_alive():
                log.warning("Telegram 事件循环线程未在 3 秒内退出")
        log.debug("Telegram 事件循环已关闭")

    async def _disconnect_async(self, client=None) -> None:
        client = client if client is not None else self._client
        if client is not None:
            await client.disconnect()

    # ---- 消息转换与数据 -------------------------------------------------
    async def _event_to_record(self, event) -> dict | None:  # noqa: ANN001
        message = getattr(event, "message", None)
        if message is None:
            return None
        sender = ""
        try:
            sender = self._display_name(await event.get_sender())
        except Exception:
            sender = str(getattr(event, "sender_id", "") or "")
        chat = ""
        try:
            chat = self._display_name(await event.get_chat())
        except Exception:
            chat = str(getattr(event, "chat_id", "") or "")

        content = getattr(message, "message", "") or ""
        mtype = "text"
        img = None
        if getattr(message, "photo", None) is not None:
            mtype = "image"
            img = await self._download(message)
        elif getattr(message, "document", None) is not None:
            mtype = "file"
        elif getattr(message, "voice", None) is not None:
            mtype = "voice"

        return {
            "sender": sender or chat or "Telegram",
            "chat": chat,
            "chat_id": str(getattr(event, "chat_id", None) or getattr(message, "chat_id", "") or ""),
            "content": content,
            "type": mtype,
            "direction": "out" if getattr(event, "out", False) else "in",
            "ts": self._iso(getattr(message, "date", None)),
            "img": img,
        }

    async def _download(self, message) -> str | None:
        """下载图片到媒体目录（失败不影响消息同步）。"""
        try:
            target = paths.media_dir()
            path = await self._client.download_media(message, file=str(target))
            return str(path) if path else None
        except Exception as exc:
            log.warning("下载 Telegram 媒体失败：%s", exc)
            return None

    @staticmethod
    def _iso(value) -> str:
        if isinstance(value, datetime):
            try:
                return value.astimezone().isoformat(timespec="seconds")
            except Exception:
                return value.isoformat(timespec="seconds")
        return clock.now().isoformat(timespec="seconds")

    def send_message(self, chat: str, text: str, timeout: float = 60.0) -> None:
        """给指定会话发一条消息（供 Agent 工具使用）。"""
        if not chat or not text:
            raise TelegramError("会话与内容都不能为空")
        self._submit(self._send_async(chat, text), timeout=timeout)
        log.info("已通过 Telegram 发送消息给 %s", chat)

    async def _send_async(self, chat: str, text: str) -> None:
        client = await self._ensure_client()
        if not await client.is_user_authorized():
            raise TelegramError("尚未登录 Telegram")
        entity = chat
        try:
            entity = await client.get_entity(chat)
        except Exception as exc:
            raise TelegramError(f"找不到会话「{chat}」：{exc}") from exc
        await client.send_message(entity, text)

    async def _message_to_record(self, message, chat_name: str) -> dict:
        """把 Telethon 的 Message 转成消息管线使用的记录（历史同步用）。"""
        sender = ""
        try:
            sender = self._display_name(await message.get_sender())
        except Exception:
            sender = chat_name
        mtype = "text"
        if getattr(message, "photo", None) is not None:
            mtype = "image"
        elif getattr(message, "document", None) is not None:
            mtype = "file"
        elif getattr(message, "voice", None) is not None:
            mtype = "voice"
        return {
            "sender": sender or chat_name,
            "chat": chat_name,
            "chat_id": str(getattr(message, "chat_id", "") or ""),
            "content": getattr(message, "message", "") or "",
            "type": mtype,
            "direction": "out" if getattr(message, "out", False) else "in",
            "ts": self._iso(getattr(message, "date", None)),
            # 历史同步不下载媒体：一次拉几百条会把磁盘和网络打满
            "img": None,
        }

    async def _sync_history_async(self, client) -> None:
        """补同步最近历史：每个会话最多 history_limit 条，只取上次同步之后的新消息。

        用 `telegram.last_sync_at` 做水位线，避免每次启动重复入库；
        首次运行（没有水位线）会拉一次最近消息，之后只补增量。
        """
        section = self.section()
        if not section.get("sync_history", True):
            return
        try:
            limit = int(section.get("history_limit", 100) or 0)
        except (TypeError, ValueError):
            limit = 100
        if limit <= 0:
            return
        limit = max(1, min(limit, 1000))
        since_dt: datetime | None = None
        since_raw = str(section.get("last_sync_at") or "")
        if since_raw:
            try:
                since_dt = datetime.fromisoformat(since_raw)
            except ValueError:
                since_dt = None

        synced = 0
        latest: datetime | None = None
        async for dialog in client.iter_dialogs(limit=20):
            chat_name = dialog.name or self._display_name(dialog.entity)
            try:
                async for message in client.iter_messages(dialog.entity, limit=limit):
                    message_dt = getattr(message, "date", None)
                    if isinstance(message_dt, datetime):
                        aware = (message_dt.astimezone() if message_dt.tzinfo
                                 else message_dt)
                        if since_dt is not None:
                            watermark = (since_dt.astimezone() if since_dt.tzinfo
                                         else since_dt)
                            if aware <= watermark:
                                continue
                        if latest is None or aware > latest:
                            latest = aware
                    record = await self._message_to_record(message, chat_name)
                    if not record["chat_id"]:
                        record["chat_id"] = str(getattr(dialog, "id", "") or "")
                    if self._on_message is not None:
                        self._on_message(record)
                        synced += 1
            except Exception as exc:
                log.warning("补同步会话「%s」失败：%s", chat_name, exc)
        if latest is not None:
            try:
                self.config.update_section(
                    "telegram", last_sync_at=latest.isoformat(timespec="seconds"))
                self.config.save()
            except Exception as exc:
                log.warning("保存 Telegram 同步水位失败：%s", exc)
        log.info("Telegram 历史补同步完成：%d 条", synced)

    def list_dialogs(self, limit: int = 50, timeout: float = 60.0) -> list[dict]:
        """列出最近会话（供界面选择要同步的会话）。"""
        return self._submit(self._dialogs_async(limit), timeout=timeout)

    async def _dialogs_async(self, limit: int) -> list[dict]:
        client = await self._ensure_client()
        if not await client.is_user_authorized():
            raise TelegramError("尚未登录 Telegram")
        dialogs = []
        async for dialog in client.iter_dialogs(limit=max(1, min(limit, 200))):
            dialogs.append({
                "id": dialog.id,
                "name": dialog.name or "",
                "unread": getattr(dialog, "unread_count", 0),
                "is_group": bool(getattr(dialog, "is_group", False)),
                "is_user": bool(getattr(dialog, "is_user", False)),
            })
        return dialogs


def _close_coro(coro) -> None:
    """丢掉一个没能提交的协程，避免出现 "never awaited" 警告。"""
    try:
        coro.close()
    except Exception:
        pass


def _drain_loop(loop: asyncio.AbstractEventLoop) -> None:
    """事件循环停下后收尾：取消残留任务（监听协程）再关掉循环。"""
    try:
        pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.run_until_complete(loop.shutdown_asyncgens())
    except Exception as exc:             # 收尾失败不该影响调用者
        log.debug("收尾 Telegram 事件循环时出错：%s", exc)
    finally:
        try:
            loop.close()
        except Exception:
            pass


def _friendly(exc: Exception) -> str:
    text = str(exc)
    lowered = text.lower()
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return "连接 Telegram 超时：请检查网络或填写代理（例如 socks5://127.0.0.1:7897）"
    if "api_id" in lowered or "api hash" in lowered or "api_hash" in lowered:
        return f"api_id / api_hash 无效：{text}"
    if "proxy" in lowered or "connection" in lowered or "timed out" in lowered:
        return f"无法连接 Telegram（如需代理请在设置里填写）：{text}"
    if "flood" in lowered:
        return f"请求过于频繁，Telegram 要求稍后再试：{text}"
    return text


# 全局单例（与其它服务一致）
_service: TelegramService | None = None


def get_service(config) -> TelegramService:
    global _service
    if _service is None:
        _service = TelegramService(config)
    return _service
