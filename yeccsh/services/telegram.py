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
import logging
import threading
from datetime import datetime
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from .. import paths
from .clock import clock

log = logging.getLogger(__name__)

# 代理支持的协议
_PROXY_SCHEMES = ("socks5", "socks4", "http", "https")


class TelegramError(Exception):
    """Telegram 接入错误（会把原因显示给用户）。"""


def _import_telethon():
    try:
        from telethon import TelegramClient, events
        from telethon.errors import SessionPasswordNeededError
        from telethon.sessions import StringSession
    except ImportError as exc:  # pragma: no cover - 依赖缺失时的清晰提示
        raise TelegramError(
            "未安装 telethon，请执行：pip install telethon pysocks"
        ) from exc
    return TelegramClient, events, SessionPasswordNeededError, StringSession


def parse_proxy(raw: str):
    """把 `socks5://127.0.0.1:7897` 这类字符串转成 Telethon 需要的元组。

    返回 (scheme, host, port, username, password) 或 None；格式不对抛 TelegramError。
    """
    text = str(raw or "").strip()
    if not text:
        return None
    if "://" not in text:
        text = "socks5://" + text
    parsed = urlparse(text)
    scheme = (parsed.scheme or "").lower()
    if scheme not in _PROXY_SCHEMES:
        raise TelegramError(f"不支持的代理协议：{scheme}（可用 {'/'.join(_PROXY_SCHEMES)}）")
    if not parsed.hostname or not parsed.port:
        raise TelegramError("代理地址需要写成 协议://主机:端口，例如 socks5://127.0.0.1:7897")
    return (scheme, parsed.hostname, int(parsed.port),
            parsed.username or None, parsed.password or None)


def encrypt_secret(text: str) -> bytes:
    """用当前 Windows 用户的凭据加密（只有同一用户能解开）。"""
    data = text.encode("utf-8")
    try:
        import win32crypt
        return win32crypt.CryptProtectData(data, "yeccsh-telegram", None, None, None, 0)
    except Exception as exc:  # 非 Windows 或 pywin32 缺失
        log.warning("DPAPI 不可用（%s），登录凭据将以明文保存", exc)
        return b"PLAIN:" + data


def decrypt_secret(blob: bytes) -> str:
    if blob.startswith(b"PLAIN:"):
        return blob[6:].decode("utf-8", "ignore")
    try:
        import win32crypt
        _, data = win32crypt.CryptUnprotectData(blob, None, None, None, 0)
        return data.decode("utf-8", "ignore")
    except Exception as exc:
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

    # ---- 配置与状态 -----------------------------------------------------
    def section(self) -> dict:
        return self.config.section("telegram")

    def enabled(self) -> bool:
        return bool(self.section().get("enabled", False))

    def installed(self) -> bool:
        try:
            _import_telethon()
            return True
        except TelegramError:
            return False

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
            note = "未安装 telethon（pip install telethon pysocks）"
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
            self._loop = asyncio.new_event_loop()
            self._thread = threading.Thread(target=self._run_loop, name="tg-loop",
                                            daemon=True)
            self._thread.start()
            log.debug("Telegram 事件循环已启动")

    def _run_loop(self) -> None:
        assert self._loop is not None
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _submit(self, coro, timeout: float = 90.0):
        """在 asyncio 线程里跑一个协程并等结果（供同步代码调用）。"""
        self._ensure_loop()
        assert self._loop is not None
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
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
        tmp.write_bytes(encrypt_secret(value))
        tmp.replace(path)
        log.info("Telegram 登录凭据已保存（DPAPI 加密）")

    def forget_session(self) -> None:
        """退出登录：删除本地凭据。"""
        with self._lock:
            self.session_file().unlink(missing_ok=True)
            self._authorized = False
            self._me = ""
        log.info("Telegram 登录凭据已删除")

    # ---- 连接与登录 -----------------------------------------------------
    async def _ensure_client(self):
        TelegramClient, _events, _pw, StringSession = _import_telethon()
        api_id, api_hash = self.credentials()
        if not (api_id and api_hash):
            raise TelegramError("请先填写 api_id 与 api_hash（在 my.telegram.org 申请）")
        if self._client is None:
            session = self._load_session()
            proxy = parse_proxy(self.section().get("proxy") or "")
            kwargs = {"proxy": proxy} if proxy else {}
            self._client = TelegramClient(
                StringSession(session), int(api_id), api_hash, **kwargs
            )
            log.info("Telegram 客户端已创建（代理：%s）", proxy or "无")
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
        code = self._ask("code", f"Telegram 已把登录验证码发送到 {phone}，"
                                 "请填写（如发到了已登录设备的 App 里，就看那条消息）：")
        if code is None:
            raise TelegramError("已取消登录")
        try:
            await client.sign_in(phone=phone, code=code,
                                 phone_code_hash=getattr(sent, "phone_code_hash", None))
        except SessionPasswordNeededError:
            password = self._ask("password", "该账号开启了两步验证，请填写密码：")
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
            raise TelegramError("未安装 telethon，请执行：pip install telethon pysocks")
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
            raise TelegramError("未安装 telethon，请执行：pip install telethon pysocks")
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

    def stop(self) -> None:
        with self._lock:
            self._listening = False
        client = self._client
        if client is not None:
            try:
                self._submit(self._disconnect_async(), timeout=15)
            except Exception as exc:
                log.debug("断开 Telegram 连接时出错：%s", exc)
        log.info("Telegram 监听已停止")

    async def _disconnect_async(self) -> None:
        if self._client is not None:
            await self._client.disconnect()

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

    def fetch_history(self, chat: str, limit: int = 100, timeout: float = 120.0) -> list[dict]:
        """拉取某个会话的历史消息（用于首次同步）。"""
        return self._submit(self._history_async(chat, limit), timeout=timeout)

    async def _history_async(self, chat: str, limit: int) -> list[dict]:
        client = await self._ensure_client()
        if not await client.is_user_authorized():
            raise TelegramError("尚未登录 Telegram")
        entity = await client.get_entity(chat)
        chat_name = self._display_name(entity)
        out: list[dict] = []
        async for message in client.iter_messages(entity, limit=max(1, min(limit, 1000))):
            sender = ""
            try:
                sender = self._display_name(await message.get_sender())
            except Exception:
                sender = chat_name
            out.append({
                "sender": sender or chat_name,
                "chat": chat_name,
                "content": getattr(message, "message", "") or "",
                "type": "text",
                "direction": "out" if getattr(message, "out", False) else "in",
                "ts": self._iso(getattr(message, "date", None)),
            })
        out.reverse()
        return out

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
