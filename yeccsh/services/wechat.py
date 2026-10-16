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

# 轮询连续失败多少次后判定为「异常」
_FAILURE_THRESHOLD = 5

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
        self._lock = threading.RLock()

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
            if self._wx is None:
                cls = self._module.WeChat
                try:
                    try:
                        self._wx = cls(ads=False)
                    except TypeError:
                        self._wx = cls()
                    log.info("微信客户端已连接")
                except Exception as exc:
                    self._last_error = str(exc)
                    log.warning("连接微信失败：%s", exc)
                    return False
        return True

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
        """按项目关键词把联系人归类到项目；无法匹配时归入 default。"""
        if not contact:
            return "default"
        projects = self.config.get_projects() or []
        for p in projects:
            keywords = p.get("keywords") or [p.get("name", "")]
            if any(k and k in contact for k in keywords):
                return p.get("id") or "default"
        return "default"

    def categorize_contacts(self) -> dict[str, list[str]]:
        projects = self.config.get_projects() or []
        result: dict[str, list[str]] = {p.get("id"): [] for p in projects}
        result.setdefault("default", [])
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
            if not self._wx and not self.start():
                raise RuntimeError(self._last_error or "微信未登录")
            self._on_message = on_message
            self._listening = True
            self._failures = 0

            if hasattr(self._wx, "GetNextNewMessage"):
                self._thread = threading.Thread(target=self._poll_new_messages,
                                                name="wx-poll", daemon=True)
                self._thread.start()
            elif hasattr(self._wx, "AddListenChat") and hasattr(self._wx, "StartListening"):
                for name in self.get_contacts():
                    try:
                        self._wx.AddListenChat(name, self._listen_callback)
                    except Exception as exc:
                        log.warning("订阅会话 %s 失败：%s", name, exc)
                try:
                    self._wx.StartListening()
                except Exception as exc:
                    log.warning("启动微信监听回调失败：%s", exc)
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
                wx.SendMsg(text, contact)
            except TypeError:
                wx.ChatWith(contact)
                wx.SendMsg(text)
        except RuntimeError:
            raise
        except Exception as exc:
            raise RuntimeError(f"发送失败：{exc}") from exc
        log.info("已发送微信消息给 %s", contact)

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
            who = getattr(chat, "who", "") or ""
            if who:
                msg["chat"] = who
                if not msg.get("sender"):
                    msg["sender"] = who
        self._dispatch(msg)

    def _poll_new_messages(self) -> None:
        while self._listening:
            try:
                while True:
                    result = self._wx.GetNextNewMessage()
                    if not result:
                        break
                    chat, msgs = self._unpack_new_messages(result)
                    for raw in msgs:
                        msg = self._normalize_message(raw)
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
        if self._last_error:
            self._last_error = ""

    def _note_failure(self, what: str, exc: Exception) -> None:
        self._failures += 1
        if self._failures == 1:
            log.warning("%s：%s", what, exc)
        elif self._failures == _FAILURE_THRESHOLD:
            self._last_error = f"{what}（已连续失败 {self._failures} 次）：{exc}"
            log.error("%s", self._last_error)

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
                for msg in self.get_new_messages(limit=20):
                    key = repr((msg.get("sender"), msg.get("content"), msg.get("type")))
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

        obj = msg.get("_obj")
        incoming = msg.get("direction", "in") != "out"
        if mtype == "file" and obj is not None and hasattr(obj, "download"):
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
        p = Path(path)
        if p.exists() and p.is_file() and p.suffix.lower() in _DOC_EXTENSIONS:
            self._register_file(p, msg, incoming)

    def _register_file(self, p: Path, msg: dict, incoming: bool = True) -> None:
        if not p.exists() or not p.is_file():
            return
        if p.suffix.lower() in _IMAGE_EXTENSIONS:
            log.debug("跳过图片文件自动入库：%s", p.name)
            return
        try:
            project_id = self.project_for_contact(msg.get("sender") or msg.get("chat") or "")
            entry = self._knowledge.add_document(p, project_id)
            who = "收到" if incoming else "发出"
            activity.log_activity(project_id, "wechat", f"微信{who}文件自动入库：{p.name}")
            log.info("微信文件已入库（%s）：%s（项目 %s）", who, entry.get("name"), project_id)
        except Exception:
            log.exception("微信文件入库失败：%s", p.name)

    @staticmethod
    def _extract_file_path(msg: dict) -> str | None:
        for key in ("file", "file_path", "path"):
            val = msg.get(key)
            if val:
                return str(val)
        content = msg.get("content", "")
        if isinstance(content, str):
            content = content.strip().strip('"').strip("'")
            low = content.lower()
            if len(content) < 500 and any(low.endswith(ext) for ext in _DOC_EXTENSIONS):
                return content
        return None
