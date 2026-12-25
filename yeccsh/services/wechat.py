"""微信接入（wxauto4 / wxautox4 / 旧版 wxauto）：消息监听 / 文档入库 / 联系人归类。"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from .. import paths
from ..config import Config
from . import activity

log = logging.getLogger(__name__)

_DOC_EXTENSIONS = (
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".txt", ".md", ".csv", ".zip", ".rar", ".7z",
)

_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp")

# 轮询连续失败多少次后判定为「异常」并尝试重建连接
_FAILURE_THRESHOLD = 5

# 两次重建连接的最小间隔（秒）：微信没登录时避免每轮都疯狂重连
_RECOVER_INTERVAL = 30.0

# 自动入库文件的大小上限：复制与建索引之前就拦住超大文件
_MAX_AUTO_FILE_BYTES = 50 * 1024 * 1024

_MODULE_CANDIDATES = ("wxautox4", "wxauto4", "wxauto")


class WeChatService:
    def __init__(self, config: Config):
        self.config = config
        self._wx = None
        self._module = None
        self._module_checked = False
        self._knowledge = None
        self._listening = False
        self._thread: threading.Thread | None = None
        self._on_message = None
        self._last_error = ""
        self._failures = 0
        self._last_message_at = ""
        # 构造 WeChat() 可能耗时数秒（UIA 初始化）：用单独一把锁串行化构造，
        # 绝不能持有 _lock —— 否则停止监听/退出会被一起拖住
        self._construct_lock = threading.Lock()
        self._recovering = False
        self._last_recover_at = 0.0
        self._lock = threading.RLock()
        # wxauto4 回调模式下已订阅的会话；新建会话需要定期补订阅
        self._subscribed: set[str] = set()

    # ---- 基础状态 -------------------------------------------------------
    def set_knowledge(self, knowledge) -> None:
        self._knowledge = knowledge

    @property
    def listening(self) -> bool:
        return self._listening

    def installed(self) -> bool:
        """是否装了 wxauto。探测结果（含失败）会被缓存，避免 UI 定时刷新时反复重新导入。"""
        if self._module is not None:
            return True
        if self._module_checked:
            return False
        for name in _MODULE_CANDIDATES:
            try:
                self._module = __import__(name, fromlist=["WeChat"])
                log.info("已加载微信接入模块：%s", name)
                self._module_checked = True
                return True
            except ImportError:
                continue
            except Exception as exc:
                log.warning("导入 %s 失败：%s", name, exc)
                continue
        self._module_checked = True
        log.info("未检测到 wxauto 模块（pip install wxauto4 / wxautox4）")
        return False

    def recheck_installed(self) -> bool:
        """装完 wxauto 后不必重启：清掉探测缓存重新检查。"""
        with self._lock:
            self._module = None
            self._module_checked = False
        return self.installed()

    def installed_checked(self) -> bool:
        """是否已经探测过 wxauto（界面据此决定是显示「检测中」还是结果）。"""
        return self._module_checked or self._module is not None

    def enabled(self) -> bool:
        return bool(self.config.section("wechat").get("enabled", False))

    def status(self) -> dict:
        if not self.installed():
            return {"installed": False, "running": False, "listening": False,
                    "last_error": "", "last_message_at": "",
                    "note": "未安装 wxauto，请运行 pip install wxauto4"}
        if self._wx is not None:
            note = "已接入"
            if self._last_error:
                note = f"运行异常：{self._last_error}"
            return {"installed": True, "running": True, "listening": self._listening,
                    "last_error": self._last_error,
                    "last_message_at": self._last_message_at, "note": note}
        return {"installed": True, "running": False, "listening": False,
                "last_error": self._last_error, "last_message_at": self._last_message_at,
                "note": self._last_error or "未启动（请先登录微信 PC 版）"}

    def start(self) -> bool:
        if not self.installed():
            self._last_error = "未安装 wxauto（pip install wxauto4）"
            log.error("%s", self._last_error)
            return False
        with self._lock:
            if self._wx is not None:
                return True
        # 构造在 _construct_lock 里做，且不持有 _lock：
        # stop_listening / status 等只拿 _lock，不会被 UIA 初始化卡住
        with self._construct_lock:
            with self._lock:
                if self._wx is not None:
                    return True
            cls = self._module.WeChat
            wx = None
            error = ""
            try:
                try:
                    wx = cls(ads=False)
                except TypeError:
                    wx = cls()
            except Exception as exc:
                error = str(exc)
            with self._lock:
                if wx is not None and self._wx is None:
                    self._wx = wx
                if self._wx is not None:
                    self._last_error = ""
                elif error:
                    self._last_error = error
            if self._wx is not None:
                log.info("微信客户端已连接")
                return True
            log.warning("连接微信失败：%s", error)
            return False

    # ---- 联系人 ---------------------------------------------------------
    def get_contacts(self) -> list[str]:
        if not self.installed():
            return []
        if not self._wx and not self.start():
            return []
        try:
            sessions = self._wx.GetSession() or []
        except Exception as exc:
            log.warning("读取微信会话列表失败：%s", exc)
            return []
        names = []
        for s in sessions:
            name = self._session_name(s)
            if name:
                names.append(name)
        return names

    @staticmethod
    def _session_name(session) -> str:
        for attr in ("nickname", "name", "title", "text", "info"):
            try:
                v = getattr(session, attr, None)
                if isinstance(v, str) and v.strip():
                    return v.strip()
                if isinstance(v, dict):
                    for k in ("nickname", "name", "remark"):
                        if v.get(k):
                            return str(v[k])
            except Exception as exc:
                log.debug("解析会话对象属性 %s 失败：%s", attr, exc)
        try:
            v = str(session).strip()
            if v and not v.startswith("<"):
                return v
        except Exception as exc:
            log.debug("会话对象字符串化失败：%s", exc)
        return ""

    def project_for_contact(self, contact: str) -> str:
        return self.config.project_for_contact(contact)

    def categorize_contacts(self) -> dict[str, list[str]]:
        projects = self.config.get_projects() or []
        result: dict[str, list[str]] = {p.get("id"): [] for p in projects}
        for name in self.get_contacts():
            result.setdefault(self.project_for_contact(name), []).append(name)
        return result

    # ---- 消息 -----------------------------------------------------------
    def get_new_messages(self, limit: int = 50) -> list[dict]:
        """兜底拉取（仅在没有 GetNextNewMessage 的版本上用）。取最新的 limit 条。"""
        if not self.installed():
            return []
        if not self._wx and not self.start():
            return []
        messages: list[dict] = []
        try:
            if hasattr(self._wx, "GetNextNewMessage"):
                while len(messages) < limit:
                    raw = self._wx.GetNextNewMessage()
                    if not raw:
                        break
                    messages.append(self._normalize_message(raw))
            elif hasattr(self._wx, "GetAllMessage"):
                history = list(self._wx.GetAllMessage() or [])
                # 新消息在列表尾部，必须取尾部；取头部会永远读不到新消息
                for raw in history[-limit:]:
                    messages.append(self._normalize_message(raw))
        except Exception as exc:
            log.warning("拉取微信消息失败：%s", exc)
        return messages

    @staticmethod
    def _content_kind(raw, raw_type: str) -> str:
        """按消息对象类名判定内容类型（wxauto 的 .type 是发送方类型，不是内容类型）。"""
        cls = type(raw).__name__.lower()
        for key, kind in (("image", "image"), ("file", "file"), ("document", "file"),
                          ("video", "video"), ("voice", "voice"), ("audio", "voice"),
                          ("location", "location"), ("merge", "file"), ("quote", "quote")):
            if key in cls:
                return kind
        if "recall" in cls:
            return "recall"
        if "sys" in cls:
            return "system"
        if "time" in cls:
            return "time"
        return "text"

    def _normalize_message(self, raw) -> dict:
        if isinstance(raw, dict):
            return raw
        sender = getattr(raw, "sender", "") or ""
        content = getattr(raw, "content", "") or ""
        raw_type = str(getattr(raw, "type", "") or "")
        if not isinstance(content, str):
            content = str(content)
        cls_name = type(raw).__name__
        direction = "out" if "Self" in cls_name else "in"
        return {
            "sender": sender,
            "chat_id": str(getattr(raw, "chat_id", "") or ""),
            "content": content,
            "type": self._content_kind(raw, raw_type),
            "sender_type": raw_type,
            "direction": direction,
            "_obj": raw,
        }

    # ---- 监听 -----------------------------------------------------------
    def start_listening(self, on_message=None) -> bool:
        with self._lock:
            if self._listening:
                return True
            if self._thread is not None and self._thread.is_alive():
                self._last_error = "上一次监听线程仍未退出，请稍后再试"
                log.warning("%s", self._last_error)
                return False
        # 连接在 _lock 之外完成：构造微信客户端可能很慢
        if self._wx is None and not self.start():
            raise RuntimeError(self._last_error or "微信未登录")
        with self._lock:
            if self._listening:
                return True
            wx = self._wx
            if wx is None:
                self._listening = False
                raise RuntimeError(self._last_error or "微信未登录")
            self._on_message = on_message
            self._listening = True
            self._failures = 0

            if hasattr(wx, "GetNextNewMessage"):
                self._thread = threading.Thread(target=self._poll_new_messages,
                                                name="wx-poll", daemon=True)
                self._thread.start()
            elif hasattr(wx, "AddListenChat") and hasattr(wx, "StartListening"):
                self._subscribed = set()
                self._subscribe_contacts()
                try:
                    wx.StartListening()
                except Exception as exc:
                    log.warning("启动微信监听回调失败：%s", exc)
                # 回调模式只在启动时订阅一次，之后新建的会话永远收不到消息：
                # 起一个低频线程补订阅（1 秒粒度检查停止标志，能及时退出）
                self._thread = threading.Thread(target=self._refresh_subscriptions,
                                                name="wx-listen-refresh", daemon=True)
                self._thread.start()
            else:
                self._thread = threading.Thread(target=self._poll_loop,
                                                name="wx-poll-fallback", daemon=True)
                self._thread.start()
        log.info("微信监听已启动")
        return True

    def stop_listening(self) -> None:
        with self._lock:
            self._listening = False
            thread = self._thread
        if self._wx is not None and hasattr(self._wx, "StopListening"):
            try:
                self._wx.StopListening(remove=True)
            except Exception as exc:
                log.debug("停止微信监听回调失败：%s", exc)
        if thread is not None:
            thread.join(timeout=3)
            if thread.is_alive():
                # 不置空 self._thread，start_listening 会因此拒绝重复启动
                self._last_error = "监听线程未在 3 秒内退出（微信可能无响应），已停止接收新消息"
                log.warning("%s", self._last_error)
                log.info("微信监听已停止（线程仍在退出中）")
                return
            with self._lock:
                if self._thread is thread:
                    self._thread = None
        log.info("微信监听已停止")

    def send_message(self, contact: str, text: str) -> None:
        """给微信联系人发一条消息（供 Agent 工具调用）。失败抛 RuntimeError。"""
        if not contact or not text:
            raise RuntimeError("联系人和内容都不能为空")
        if not self.installed():
            raise RuntimeError("未安装 wxauto，无法发送微信消息")
        if not self._wx and not self.start():
            raise RuntimeError(self.status().get("note") or "微信未登录")
        wx = self._wx
        try:
            if not hasattr(wx, "SendMsg"):
                raise RuntimeError("当前 wxauto 版本不支持发送消息")
            try:
                response = wx.SendMsg(text, contact)
            except TypeError:
                wx.ChatWith(contact)
                response = wx.SendMsg(text)
            # wxauto4 返回 WxResponse：忽略它会把「发送失败」报成成功
            self._raise_on_send_failure(response)
        except RuntimeError:
            raise
        except Exception as exc:
            raise RuntimeError(f"发送失败：{exc}") from exc
        log.info("已发送微信消息给 %s", contact)

    @staticmethod
    def _raise_on_send_failure(response) -> None:
        if response is None:
            return
        success = getattr(response, "is_success", None)
        if success is None:
            success = getattr(response, "success", None)
        if callable(success):
            try:
                success = success()
            except Exception:
                success = None
        if success is False:
            detail = getattr(response, "message", "") or str(response)
            raise RuntimeError(f"发送失败：{detail}")

    def _dispatch(self, msg: dict) -> None:
        self._last_message_at = datetime.now().isoformat(timespec="seconds")
        if msg.get("type") == "image" and not msg.get("img"):
            # 图片下载放在监听线程做，避免界面线程做磁盘 IO
            path = self.download_media(msg.get("_obj"))
            if path:
                msg["img"] = path
        if self._on_message is not None:
            try:
                self._on_message(msg)
            except Exception:
                log.exception("消息回调处理失败")
        self._handle_auto_download(msg)

    def _listen_callback(self, message, chat=None) -> None:
        msg = self._normalize_message(message)
        if chat is not None:
            if not msg.get("chat_id"):
                msg["chat_id"] = str(getattr(chat, "chat_id", "") or "")
            who = getattr(chat, "who", "") or ""
            if who:
                msg["chat"] = who
                if not msg.get("sender"):
                    msg["sender"] = who
        self._dispatch(msg)

    def _subscribe_contacts(self) -> None:
        """把还没订阅的会话补进 AddListenChat（回调模式下新会话不会自动收到）。"""
        wx = self._wx
        if wx is None or not hasattr(wx, "AddListenChat"):
            return
        for name in self.get_contacts():
            if not name or name in self._subscribed:
                continue
            try:
                wx.AddListenChat(name, self._listen_callback)
                self._subscribed.add(name)
                log.debug("已订阅微信会话：%s", name)
            except Exception as exc:
                log.warning("订阅会话 %s 失败：%s", name, exc)

    def _refresh_subscriptions(self) -> None:
        """低频补订阅：每 30 秒检查一次新会话，停止时最多 1 秒内退出。"""
        while self._listening:
            for _ in range(30):
                if not self._listening:
                    return
                time.sleep(1.0)
            try:
                self._subscribe_contacts()
            except Exception as exc:
                log.debug("刷新微信会话订阅失败：%s", exc)

    def _poll_new_messages(self) -> None:
        while self._listening:
            try:
                wx = self._wx
                if wx is None:
                    # 客户端已被 _recover 丢弃且还没重建好，算一次失败继续计数
                    raise RuntimeError("微信客户端未连接")
                while True:
                    result = wx.GetNextNewMessage()
                    if not result:
                        break
                    chat, msgs = self._unpack_new_messages(result)
                    for raw in msgs:
                        msg = self._normalize_message(raw)
                        if isinstance(result, dict) and result.get("chat_id"):
                            msg["chat_id"] = str(result["chat_id"])
                        if chat:
                            msg["chat"] = chat
                            if not msg.get("sender"):
                                msg["sender"] = chat
                        self._dispatch(msg)
                self._note_success()
            except Exception as exc:
                self._note_failure("轮询微信消息失败", exc)
            time.sleep(1.0)

    def _note_success(self) -> None:
        if self._failures:
            log.info("微信监听已恢复正常（此前连续失败 %d 次）", self._failures)
        self._failures = 0
        # 恢复正常后重置冷却，下次故障可以立即重建
        self._last_recover_at = 0.0
        if self._last_error:
            self._last_error = ""

    def _note_failure(self, what: str, exc: Exception) -> None:
        self._failures += 1
        if self._failures == 1:
            log.warning("%s：%s", what, exc)
        elif self._failures == _FAILURE_THRESHOLD:
            log.error("%s（已连续失败 %d 次）：%s", what, self._failures, exc)
        if self._failures >= _FAILURE_THRESHOLD:
            # 状态文案每轮都刷新，重建由 _recover 自己按冷却时间控制
            self._last_error = f"{what}（已连续失败 {self._failures} 次）：{exc}"
            self._recover()

    def _recover(self) -> bool:
        """重建微信客户端：微信重启 / 掉线 / UIA 失效后自动恢复（在轮询线程里调用）。"""
        with self._lock:
            if not self._listening or self._recovering:
                return False
            now = time.monotonic()
            if self._last_recover_at and now - self._last_recover_at < _RECOVER_INTERVAL:
                return False  # 冷却期内只更新状态，不重连
            self._recovering = True
            self._last_recover_at = now
            self._wx = None  # 丢掉坏掉的客户端，交给 start() 重新构造
        ok = False
        try:
            # 构造 WeChat 可能耗时数秒，必须在锁外做；start() 自己会拿锁
            ok = self.start()
        except Exception as exc:
            log.warning("重建微信连接失败：%s", exc)
            with self._lock:
                self._last_error = f"重建微信连接失败：{exc}"
        finally:
            with self._lock:
                self._recovering = False
        if ok:
            with self._lock:
                self._failures = 0
                self._last_error = ""
                # 新客户端没有旧客户端的订阅，交给刷新线程重新补
                self._subscribed = set()
            log.info("微信监听已重建连接")
        else:
            log.warning("微信连接重建失败，%.0f 秒后重试", _RECOVER_INTERVAL)
        return ok

    @staticmethod
    def _unpack_new_messages(result):
        if isinstance(result, dict):
            return (result.get("chat_name") or ""), (result.get("msg") or [])
        if isinstance(result, (list, tuple)):
            return "", result
        return "", []

    def _poll_loop(self) -> None:
        seen: deque[str] = deque(maxlen=500)
        seen_set: set[str] = set()
        while self._listening:
            try:
                if self._wx is None:
                    raise RuntimeError("微信客户端未连接")
                for msg in self.get_new_messages(limit=20):
                    key = repr((msg.get("chat_id") or msg.get("chat"), msg.get("sender"),
                                msg.get("content"), msg.get("type")))
                    if key in seen_set:
                        continue
                    if len(seen) == seen.maxlen:
                        seen_set.discard(seen[0])
                    seen.append(key)
                    seen_set.add(key)
                    self._dispatch(msg)
                self._note_success()
            except Exception as exc:
                self._note_failure("轮询微信消息失败", exc)
            time.sleep(1.0)

    # ---- 媒体下载 -------------------------------------------------------
    def download_media(self, obj) -> str | None:
        """下载图片/文件消息，返回本地文件路径（尽力而为）。"""
        if obj is None or not hasattr(obj, "download"):
            return None
        save_dir = self._media_save_dir()
        before: set[Path] = set()
        try:
            if save_dir.exists():
                before = set(save_dir.iterdir())
        except OSError as exc:
            log.warning("读取媒体目录失败：%s", exc)
        p = None
        try:
            p = obj.download()
        except Exception as exc:
            log.warning("下载消息媒体失败：%s", exc)
            p = None
        if p and isinstance(p, (str, Path)) and Path(p).exists():
            return str(p)
        if save_dir.exists():
            try:
                after = set(save_dir.iterdir())
                for f in sorted(after - before, key=lambda x: x.stat().st_mtime, reverse=True):
                    if f.is_file():
                        return str(f)
            except OSError as exc:
                log.warning("匹配下载文件失败：%s", exc)
        return None

    def _media_save_dir(self) -> Path:
        d = paths.media_dir()
        for mod_name in ("wxautox4", "wxauto4"):
            try:
                mod = __import__(f"{mod_name}.param", fromlist=["WxParam"])
                mod.WxParam.DEFAULT_SAVE_PATH = str(d)
            except Exception as exc:
                log.debug("设置 %s 下载目录失败：%s", mod_name, exc)
                continue
        return d

    # ---- 文档自动入库 ---------------------------------------------------
    def _handle_auto_download(self, msg: dict) -> None:
        if not self.config.section("wechat").get("auto_download_docs", True):
            return
        if self._knowledge is None:
            return
        if not self._knowledge.enabled():
            log.debug("知识库技能已停用，跳过自动入库")
            return

        mtype = str(msg.get("type") or "").lower()
        if mtype in ("system", "time", "recall"):
            return

        # 只有真正的文件消息才入库。文本消息的内容永远不能被当成路径：
        # 联系人发来一句 `C:\Users\me\passwords.txt` 就会把本机文件复制进知识库，
        # 之后任意一次检索都可能把它注入云端模型的上下文。
        if mtype != "file":
            return

        obj = msg.get("_obj")
        incoming = msg.get("direction", "in") != "out"
        if obj is not None and hasattr(obj, "download"):
            try:
                try:
                    p = obj.download(dir_path=str(paths.knowledge_dir()))
                except TypeError:
                    p = obj.download()
                if p:
                    self._register_file(Path(p), msg, incoming)
            except Exception as exc:
                log.warning("微信文件下载失败：%s", exc)
            return

        path = self._extract_file_path(msg)
        if not path:
            return
        self._register_file(Path(path), msg, incoming)

    def _register_file(self, p: Path, msg: dict, incoming: bool = True) -> None:
        if not p.exists() or not p.is_file():
            return
        if p.suffix.lower() in _IMAGE_EXTENSIONS:
            log.debug("跳过图片文件自动入库：%s", p.name)
            return
        if p.suffix.lower() not in _DOC_EXTENSIONS:
            log.debug("跳过不支持自动入库的扩展名：%s", p.name)
            return
        if p.is_symlink():
            log.warning("跳过符号链接文件自动入库：%s", p)
            return
        try:
            if p.stat().st_size > _MAX_AUTO_FILE_BYTES:
                log.warning("文件超过自动入库上限（%d 字节），已跳过：%s",
                            _MAX_AUTO_FILE_BYTES, p)
                return
        except OSError as exc:
            log.warning("读取文件大小失败，跳过自动入库（%s）：%s", p, exc)
            return
        # 显式路径可能指向应用自己的数据目录（配置、消息、备份）：
        # 下载得到的文件本来就落在 knowledge_dir，是允许的
        try:
            if p.is_relative_to(paths.app_data_dir()) and \
                    not p.is_relative_to(paths.knowledge_dir()):
                log.warning("拒绝把应用数据目录内的文件自动入库：%s", p)
                return
        except OSError:
            pass
        try:
            project_id = self.project_for_contact(msg.get("chat") or msg.get("sender") or "")
            entry = self._knowledge.add_document(p, project_id)
            who = "收到" if incoming else "发出"
            activity.log_activity(project_id, "wechat", f"微信{who}文件自动入库：{p.name}")
            log.info("微信文件已入库（%s）：%s（项目 %s）", who, entry.get("name"), project_id)
        except Exception:
            log.exception("微信文件入库失败：%s", p.name)

    @staticmethod
    def _extract_file_path(msg: dict) -> str | None:
        """只接受消息对象上明确给出的本地文件字段，绝不解析文本内容。

        UNC/相对路径/非绝对路径一律拒绝：UNC 在 exists() 时就会发起 SMB 连接。
        """
        for key in ("file", "file_path", "path"):
            val = msg.get(key)
            if not val:
                continue
            text = str(val).strip().strip('"').strip("'")
            if not text:
                continue
            if text.startswith(("\\\\", "//")):
                log.warning("拒绝微信消息里的 UNC 文件路径：%s", text)
                return None
            candidate = Path(text)
            if not candidate.is_absolute() or not candidate.drive:
                log.warning("拒绝微信消息里的非绝对文件路径：%s", text)
                return None
            return text
        return None
