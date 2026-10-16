"""主窗口与设置窗口：流式状态机、消息落盘、归类、异常复位。"""
from __future__ import annotations

import pytest
from PySide6.QtCore import Qt

from yeccsh.services.messages import MessageStore
from yeccsh.ui.main_window import MainWindow


class FakeProvider:
    """不联网的假模型：可选产生流式分片。"""

    def __init__(self, reply="回答", chunks=()):
        self.cfg = {"id": "fake", "name": "假模型", "model": "fake-model"}
        self.reply = reply
        self.chunks = list(chunks)
        self.seen_messages: list[dict] | None = None
        self.seen_delta = False

    def chat(self, messages, on_delta=None, **kwargs):
        self.seen_messages = messages
        if on_delta is not None:
            self.seen_delta = True
            for c in self.chunks:
                on_delta(c)
            return "".join(self.chunks) or self.reply
        return self.reply


@pytest.fixture
def window(config, services, scheduler, qtbot):
    services["wechat"]._module_checked = True  # 别真的去探测/连接微信
    win = MainWindow(config, services, scheduler)
    qtbot.addWidget(win)
    win.show()
    return win


def stream(win, session_id, chunks, final):
    """模拟一次完整的流式生成。"""
    win._stream_session = session_id
    win._stream_text = []
    win._stream_rendered = False
    win._chat_busy = True
    win.send_btn.setEnabled(False)
    for chunk in chunks:
        win._on_chat_delta(chunk)
    win._append_reply(final)


def test_window_builds(window):
    assert len(window._project_buttons) == 2
    assert window.topic_list.count() == 0
    assert "微信监听" in window.wechat_status_label.text()


def test_new_topic_is_selected(window):
    window._new_topic(None)
    assert window._current_session_id
    assert window.topic_list.currentItem() is not None
    assert window.topic_list.count() == 1


def test_message_rendered_and_persisted(window, services):
    window._new_topic(None)
    sid = window._current_session_id
    window._store_and_show(sid, {"direction": "me", "content": "测试提问", "type": "text"})
    assert "测试提问" in window.chat_display.toPlainText()
    assert services["messages"].count(sid) == 1
    assert MessageStore().count(sid) == 1


def test_messages_survive_new_window(window, config, services, scheduler, qtbot):
    window._new_topic(None)
    sid = window._current_session_id
    window._store_and_show(sid, {"direction": "me", "content": "重启前的消息", "type": "text"})

    reopened = MainWindow(config, services, scheduler)
    qtbot.addWidget(reopened)
    reopened._reload_topics()
    reopened._select_topic(sid)
    assert "重启前的消息" in reopened.chat_display.toPlainText()


def test_stream_is_rendered_once(window, services):
    window._new_topic(None)
    sid = window._current_session_id
    stream(window, sid, ["流式", "回复"], "流式回复")
    text = window.chat_display.toPlainText()
    assert "流式回复" in text
    assert text.count("助手") == 1, f"助手标题重复：{text.count('助手')}"
    assert services["messages"].count(sid) == 1
    assert window.send_btn.isEnabled() and not window._chat_busy


def test_non_stream_reply_is_rendered(window, services):
    window._new_topic(None)
    sid = window._current_session_id
    stream(window, sid, [], "非流式回复")
    assert "非流式回复" in window.chat_display.toPlainText()
    assert services["messages"].count(sid) == 1


def test_stream_after_topic_switch_renders_full_text(window, services):
    """回归：生成中切走再切回，回复不能被截断（界面与落盘必须一致）。"""
    stream_reply = "先说的话后说的话"
    window._new_topic(None)
    sid = window._current_session_id
    window._new_topic(None)
    other = window._current_session_id
    window._select_topic(sid)

    window._stream_session = sid
    window._stream_text = []
    window._stream_rendered = False
    window._chat_busy = True
    window._on_chat_delta("先说的话")
    window._select_topic(other)          # 生成中切走
    window._on_chat_delta("后说的话")     # 切回来之前的分片不入屏
    window._append_reply(stream_reply)

    window._select_topic(sid)
    assert stream_reply in window.chat_display.toPlainText()
    assert services["messages"].load(sid)[-1]["content"] == stream_reply


def test_empty_reply_is_visible(window, services):
    window._new_topic(None)
    sid = window._current_session_id
    stream(window, sid, [], "")
    assert "模型返回为空" in window.chat_display.toPlainText()
    assert "空内容" in window.hint_label.text()
    assert window.send_btn.isEnabled()


def test_failed_reply_shows_hint(window, services):
    window._new_topic(None)
    sid = window._current_session_id
    stream(window, sid, [], "[调用失败] 连接超时")
    assert "调用失败" in window.chat_display.toPlainText()
    assert "连接超时" in window.hint_label.text()
    assert window.send_btn.isEnabled()


def test_deleted_topic_discards_reply(window, services):
    window._new_topic(None)
    sid = window._current_session_id

    window._stream_session = sid
    window._stream_text = []
    window._chat_busy = True
    window.config.remove_session(sid)
    services["messages"].drop(sid)
    window._append_reply("迟到的回复")

    assert services["messages"].count(sid) == 0
    assert "未保存" in window.hint_label.text()


def test_reload_topics_invalidates_moved_session(window):
    """回归：话题被归类迁走后，界面不能还认为它在「当前话题」上。"""
    window._new_topic(None)
    sid = window._current_session_id
    session = window.config.find_session(sid)
    session["project_id"] = "work"
    window.config.save()

    window._reload_topics()
    assert window._current_session_id is None
    assert window.chat_display.toPlainText() == ""
    assert "未选择" in window.topic_info_label.text()


def test_wechat_message_does_not_steal_current_topic(window):
    window._new_topic(None)
    sid = window._current_session_id
    window._on_wechat_event({"direction": "in", "sender": "客户-张三",
                             "content": "新消息来了", "type": "text"})
    assert window._current_session_id == sid
    assert "客户-张三" in window.hint_label.text()
    assert "工作" in window.hint_label.text()


def test_wechat_message_classified_and_saved(window, config, services):
    window._on_wechat_event({"direction": "in", "sender": "客户-张三",
                             "content": "合同已发", "type": "text"})
    contact_sid = next((s["id"] for s in config.get_sessions("work")
                        if s.get("contact") == "客户-张三"), None)
    assert contact_sid
    assert services["messages"].count(contact_sid) == 1
    assert "合同已发" in services["messages"].load(contact_sid)[0]["content"]


def test_wechat_first_message_selects_topic_when_nothing_selected(window):
    window._on_wechat_event({"direction": "in", "sender": "老王",
                             "content": "在吗", "type": "text"})
    assert window._current_session_id, "当前没有选中话题时应自动选中新消息话题"


def test_privacy_switch_omits_content(window, config):
    from yeccsh.services import activity

    config.update_section("privacy", log_message_content=False)
    window._log_wechat("work", "客户-张三", "绝密内容不该出现")
    texts = [e.get("content", "") for e in activity.read_activities()]
    assert not any("绝密内容不该出现" in t for t in texts)
    assert any("正文未记录" in t for t in texts)

    config.update_section("privacy", log_message_content=True)
    window._log_wechat("work", "客户-张三", "可以记录了")
    assert any("可以记录了" in e.get("content", "") for e in activity.read_activities())


def test_send_chat_failure_resets_button(window, monkeypatch):
    """回归：准备阶段异常不能让发送按钮永久禁用。"""
    window.config.set("providers", [{"id": "x", "name": "假", "type": "openai",
                                     "base_url": "http://127.0.0.1:1",
                                     "model": "m", "api_key": "k"}])
    window.config.save()
    window.chat_input.setText("你好")

    def boom():
        raise OSError("磁盘写入失败")

    monkeypatch.setattr(window, "_ensure_default_topic", boom)
    window._send_chat()
    assert window.send_btn.isEnabled() and not window._chat_busy
    assert "发送失败" in window.hint_label.text()


def test_send_chat_defers_heavy_work_to_worker(window, config, services, monkeypatch):
    """回归：发消息不该在界面线程里检索知识库、读历史（文档多了会卡界面）。"""
    captured: dict = {}

    def fake_run(provider, text, context, history, registry=None):
        captured["text"] = text
        captured["context"] = context
        captured["history"] = history
        captured["registry"] = registry

    monkeypatch.setattr(window, "_run_chat", fake_run)
    window.config.set("providers", [{"id": "x", "name": "假", "type": "openai",
                                     "base_url": "http://127.0.0.1:1",
                                     "model": "m", "api_key": "k"}])
    window.config.save()

    window.chat_input.setText("会议纪要里说了什么")
    window._send_chat()
    assert captured["text"] == "会议纪要里说了什么"
    assert captured["context"] is None, "知识库检索应交给工作线程"
    assert captured["history"] is None, "历史组装应交给工作线程"
    assert captured["registry"] is not None
    # 用户消息必须已经落盘：工作线程要靠它组装历史
    assert any(m.get("content") == "会议纪要里说了什么"
               for m in services["messages"].load(window._current_session_id))


def test_history_is_limited(window, config, services):
    window._new_topic(None)
    sid = window._current_session_id
    config.update_section("chat", history_turns=1)
    for i in range(6):
        window._store_and_show(sid, {"direction": "me", "content": f"问题{i}"})
        services["messages"].append(sid, {"direction": "assistant", "content": f"回答{i}"})
    history = window._history_messages(sid)
    assert len(history) <= 2
    assert history[-1]["content"] == "回答5"


def test_history_truncates_long_messages(window, config, services):
    window._new_topic(None)
    sid = window._current_session_id
    services["messages"].append(sid, {"direction": "me", "content": "长" * 9000})
    history = window._history_messages(sid)
    assert len(history[0]["content"]) <= 2100


def test_unindexed_document_is_marked(window, config, services, tmp_path):
    binary = tmp_path / "扫描件.bin"
    binary.write_bytes(b"\x00\x01")
    services["knowledge"].add_document(binary, "default")
    window._reload_docs()
    texts = [window.doc_list.item(i).text() for i in range(window.doc_list.count())]
    assert any("（未索引）" in t for t in texts)


def test_unsaved_message_hint(window, monkeypatch):
    window._new_topic(None)
    sid = window._current_session_id
    monkeypatch.setattr(window.messages, "last_error", "磁盘满了")
    monkeypatch.setattr(window.messages, "append",
                        lambda sid_, msg: {**msg, "session_id": sid_, "ts": "2026-01-01T00:00:00",
                                           "_unsaved": True})
    window._store_and_show(sid, {"direction": "me", "content": "写不进去"})
    assert "未能写入磁盘" in window.hint_label.text()


def test_image_message_uses_preloaded_path(window, config, services, tmp_path):
    """图片由监听线程下载好，界面只负责显示（回归：UI 线程做磁盘 IO）。"""
    pic = tmp_path / "pic.png"
    pic.write_bytes(b"\x89PNG\r\n\x1a\n")
    window._on_wechat_event({"direction": "in", "sender": "老王", "content": "",
                             "type": "image", "img": str(pic)})
    sid = window._current_session_id
    record = services["messages"].load(sid)[-1]
    assert record["img"] == str(pic)
    assert record["type"] == "image"


def test_settings_dialog_pages_and_skill_toggle(window, config, services, scheduler, qapp):
    from yeccsh.ui.settings_dialog import SettingsDialog

    dlg = SettingsDialog(config, services["backup"], qapp, window, page="skills",
                         wechat=services["wechat"], knowledge=services["knowledge"],
                         scheduler=scheduler, messages=services["messages"],
                         current_project="默认项目")
    keys = [k for k, _ in SettingsDialog.PAGES]
    assert dlg.stack.count() == len(keys)
    assert dlg.nav.currentRow() == keys.index("skills")
    assert dlg.data_changed is False

    skills_page = dlg.stack.widget(keys.index("skills"))
    for i in range(skills_page.skill_list.count()):
        item = skills_page.skill_list.item(i)
        if item.data(Qt.UserRole) == "auto_backup":
            item.setCheckState(Qt.Unchecked)
    assert "auto_backup" not in scheduler.next_run_times()
    assert config.skill_enabled("auto_backup", True) is False

    for i in range(skills_page.skill_list.count()):
        item = skills_page.skill_list.item(i)
        if item.data(Qt.UserRole) == "auto_backup":
            item.setCheckState(Qt.Checked)
    assert "auto_backup" in scheduler.next_run_times()

    dlg._mark_data_changed()
    assert dlg.data_changed is True


def test_status_page_reports_state(window, config, services, scheduler, qapp):
    from yeccsh.ui.settings_dialog import SettingsDialog

    services["messages"].append("s1", {"direction": "me", "content": "x"})
    dlg = SettingsDialog(config, services["backup"], qapp, window, page="status",
                         wechat=services["wechat"], knowledge=services["knowledge"],
                         scheduler=scheduler, messages=services["messages"],
                         current_project="默认项目")
    status = dlg.stack.widget([k for k, _ in SettingsDialog.PAGES].index("status"))
    status.refresh()
    assert str(services["messages"].total_count()) in status.labels["messages"].text()
    assert "份" in status.labels["knowledge"].text()
    assert status.labels["storage"].text()


def test_models_page_delete_keeps_active_consistent(window, config, services,
                                                    scheduler, qapp):
    from yeccsh.ui.settings_dialog import SettingsDialog

    config.set("providers", [
        {"id": "a", "name": "A", "type": "openai", "model": "m1"},
        {"id": "b", "name": "B", "type": "openai", "model": "m2"},
    ])
    config.set("active_provider", "a")
    config.save()
    dlg = SettingsDialog(config, services["backup"], qapp, window, page="models",
                         wechat=services["wechat"], knowledge=services["knowledge"],
                         scheduler=scheduler, messages=services["messages"],
                         current_project="默认项目")
    page = dlg.stack.widget(2)
    page.provider_list.setCurrentRow(0)
    page._delete()
    assert config.get("active_provider") == "b"
    assert config.get("providers")[0]["id"] == "b"

    page.provider_list.setCurrentRow(0)
    page._delete()
    assert config.get("active_provider") == ""
    assert page.provider_list.count() == 0


# ---------------- Agent 工具链 ----------------

def test_tool_events_render_and_persist(window, services):
    window._new_topic(None)
    sid = window._current_session_id
    window._stream_session = sid
    window._on_tool_event({"phase": "start", "name": "read_file",
                           "args": {"path": "笔记.txt"}})
    window._on_tool_event({"phase": "done", "name": "read_file", "ok": True,
                           "output": "这是文件内容"})
    text = window.chat_display.toPlainText()
    assert "read_file" in text and "笔记.txt" in text and "这是文件内容" in text
    records = services["messages"].load(sid)
    assert [r["direction"] for r in records] == ["tool", "tool"]
    assert "🔧" in records[0]["content"] and "✓" in records[1]["content"]


def test_failed_tool_event_marks_failure(window, services):
    window._new_topic(None)
    sid = window._current_session_id
    window._stream_session = sid
    window._on_tool_event({"phase": "done", "name": "run_command", "ok": False,
                           "output": "用户拒绝执行该操作。"})
    assert "✗" in services["messages"].load(sid)[0]["content"]


def test_tool_output_is_truncated(window, services):
    window._new_topic(None)
    sid = window._current_session_id
    window._stream_session = sid
    window._on_tool_event({"phase": "done", "name": "read_file", "ok": True,
                           "output": "长" * 1000})
    record = services["messages"].load(sid)[0]
    assert len(record["content"]) < 300


def test_tool_note_is_persisted_without_double_render(window, services):
    """模型调用工具前说的话要落盘；流式已经显示过时不再重复插入。"""
    window._new_topic(None)
    sid = window._current_session_id
    window._stream_session = sid
    window._current_session_id = sid
    window._stream_rendered = True  # 模拟流式已经把它显示出来了

    window._on_tool_event({"phase": "note", "text": "我先查一下"})
    records = services["messages"].load(sid)
    assert [r["direction"] for r in records] == ["assistant"]
    assert records[0]["content"] == "我先查一下"
    assert "我先查一下" not in window.chat_display.toPlainText(), "已显示过就不该再插一遍"

    # 界面上还没出现过时（例如非流式）应渲染出来
    window._stream_rendered = False
    window._on_tool_event({"phase": "note", "text": "第二句"})
    assert "第二句" in window.chat_display.toPlainText()
    assert len(services["messages"].load(sid)) == 2


def test_describe_tool_args(window):
    assert "path=a.txt" in window._describe_tool_args({"path": "a.txt"})
    assert "query=预算" in window._describe_tool_args({"query": "预算"})
    assert window._describe_tool_args({}) == ""
    assert len(window._describe_tool_args({"other": "x" * 200})) < 90


def test_confirm_handler_approves_and_rejects(window, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from yeccsh.services.tools import ToolApproval

    monkeypatch.setattr(QMessageBox, "exec", lambda self: QMessageBox.Yes)
    approved = ToolApproval("write_file", {"path": "a", "content": "x"}, "写入 a")
    window._handle_confirm(approved)
    assert approved.approved is True and approved.wait(0.1) is True

    monkeypatch.setattr(QMessageBox, "exec", lambda self: QMessageBox.No)
    rejected = ToolApproval("run_command", {"command": "x"}, "执行 x")
    window._handle_confirm(rejected)
    assert rejected.approved is False and rejected.wait(0.1) is True


def test_tool_call_confirmation_times_out_without_ui(window, monkeypatch):
    """没人处理确认请求时不能永远卡住：超时按拒绝处理。"""
    monkeypatch.setattr(window, "_confirm_request", type("S", (), {"emit": lambda *a: None})())
    monkeypatch.setattr("yeccsh.ui.main_window.ToolApproval.wait",
                        lambda self, timeout=180: False)
    assert window._confirm_tool_call("run_command", {"command": "x"}, "执行 x") is False


def test_run_chat_tool_loop(window, config, services, tmp_path, qtbot):
    """完整走一遍：模型要调工具 → 执行 → 再把结果喂回模型 → 得到最终回答。"""
    from yeccsh.services.models import ChatResult, ToolCall
    from yeccsh.services.tools import ToolRegistry

    config.update_section("tools", workdir=str(tmp_path), enabled=True)
    (tmp_path / "笔记.txt").write_text("会议纪要：预算与排期。", encoding="utf-8")

    class ToolProvider:
        def __init__(self):
            self.cfg = {"name": "假模型", "model": "fake"}
            self.seen: list[list[dict]] = []
            self.tool_specs = None

        def chat_with_tools(self, messages, on_delta=None, tools=None):
            self.seen.append([dict(m) for m in messages])
            self.tool_specs = tools
            if len(self.seen) == 1:
                return ChatResult(content="", provider="openai", tool_calls=[
                    ToolCall(id="c1", name="read_file", arguments={"path": "笔记.txt"}),
                ])
            return ChatResult(content="笔记里写的是预算与排期。", provider="openai")

    window._new_topic(None)
    sid = window._current_session_id
    window._stream_session = sid
    window._stream_text = []
    window._stream_rendered = False
    window._chat_busy = True

    provider = ToolProvider()
    registry = ToolRegistry(config, knowledge=services["knowledge"],
                            wechat=services["wechat"], confirmer=lambda *a: True)
    window._run_chat(provider, "笔记里写了什么", "", [], registry)
    qtbot.wait(200)

    # 工具清单被传给了模型，且只包含只读工具
    assert provider.tool_specs
    assert "read_file" in {s["function"]["name"] for s in provider.tool_specs}

    # 第二次请求带上了工具执行结果
    second = provider.seen[1]
    assert any(m.get("role") == "tool" and "预算与排期" in str(m.get("content"))
               for m in second)

    records = services["messages"].load(sid)
    contents = [r["content"] for r in records]
    assert any("read_file" in c for c in contents), "工具调用过程应落盘"
    assert any("预算与排期" in c for c in contents), "最终回答应落盘"
    assert window.send_btn.isEnabled() and not window._chat_busy


def test_run_chat_without_tools_when_disabled(window, config, services, qtbot):
    from yeccsh.services.models import ChatResult
    from yeccsh.services.tools import ToolRegistry

    config.update_section("tools", enabled=False)

    class P:
        def __init__(self):
            self.cfg = {"name": "假模型"}
            self.tools = "未调用"

        def chat_with_tools(self, messages, on_delta=None, tools=None):
            self.tools = tools
            return ChatResult(content="不查文件也能回答。")

    window._new_topic(None)
    window._stream_session = window._current_session_id
    window._stream_text = []
    window._stream_rendered = False
    window._chat_busy = True
    provider = P()
    window._run_chat(provider, "问题", "", [],
                     ToolRegistry(config, confirmer=lambda *a: True))
    qtbot.wait(200)
    assert provider.tools is None, "工具关闭时不应把工具清单发给模型"
    assert "不查文件也能回答。" in window.chat_display.toPlainText()


def test_tool_process_not_in_history(window, config, services):
    window._new_topic(None)
    sid = window._current_session_id
    services["messages"].append(sid, {"direction": "tool", "content": "🔧 调用 read_file"})
    services["messages"].append(sid, {"direction": "assistant", "content": "回答"})
    history = window._history_messages(sid)
    assert [m["content"] for m in history] == ["回答"]


def test_tools_page_settings_persist(window, config, services, scheduler, qapp):
    from yeccsh.ui.settings_dialog import SettingsDialog

    dlg = SettingsDialog(config, services["backup"], qapp, window, page="tools",
                         wechat=services["wechat"], knowledge=services["knowledge"],
                         scheduler=scheduler, messages=services["messages"],
                         current_project="默认项目")
    page = dlg.stack.widget([k for k, _ in SettingsDialog.PAGES].index("tools"))
    assert page.enabled_cb.isChecked() is True
    assert page.read_boxes["read_file"].isChecked() is True
    assert page.write_boxes["run_command"].isChecked() is False

    page.write_boxes["write_file"].setChecked(True)
    assert config.section("tools").get("write_file") is True

    page.rounds_spin.setValue(3)
    assert config.section("tools").get("max_rounds") == 3

    page.enabled_cb.setChecked(False)
    assert config.section("tools").get("enabled") is False
    assert page.read_boxes["read_file"].isEnabled() is False


# ---------------- 微信初始化的异步化（避免启动卡死） ----------------

def test_wechat_detection_is_async(config, services, scheduler, qtbot, monkeypatch):
    """回归：wxauto 导入会初始化 UIA、可能长时间不返回，必须放后台线程。"""
    svc = services["wechat"]
    monkeypatch.setattr(svc, "installed_checked", lambda: False)
    monkeypatch.setattr(svc, "installed", lambda: False)

    win = MainWindow(config, services, scheduler)
    qtbot.addWidget(win)
    assert win._wechat_detecting is True, "构造窗口时不应同步阻塞在 wxauto 导入上"
    assert "检测中" in win.wechat_status_label.text()
    assert win.wechat_toggle_btn.isEnabled() is False

    qtbot.waitUntil(lambda: not win._wechat_detecting, timeout=5000)
    assert "未检测到 wxauto" in win.hint_label.text()
    assert "重新检测" in win.wechat_toggle_btn.text()
    assert win.wechat_toggle_btn.isEnabled() is True


def test_wechat_detection_skipped_when_disabled(window):
    assert window._wechat_detecting is False
    assert "未安装" in window.wechat_status_label.text()


def test_clicking_wechat_button_while_detecting(window):
    window._wechat_detecting = True
    window._toggle_wechat_listening()
    assert "正在检测" in window.hint_label.text()


def test_wechat_detect_timeout_releases_ui(window, monkeypatch):
    window._wechat_detecting = True
    window.wechat_status_label.setText("微信监听：检测中…")
    window._on_wechat_detect_timeout()
    assert window._wechat_detecting is False
    assert "超时" in window.hint_label.text()
    assert window.wechat_toggle_btn.isEnabled() is True


def test_late_detection_result_still_applied(window):
    """看门狗超时后后台线程才返回：结果仍要生效。"""
    window._wechat_detecting = True
    window._on_wechat_detect_timeout()
    window._on_wechat_detected(False)
    assert window._wechat_detecting is False
    assert "未检测到 wxauto" in window.hint_label.text()


def test_max_rounds_zero_means_no_tools_at_all(window, config, services, qtbot):
    """轮数上限 0 表示不允许调用工具：连工具清单都不该发给模型。"""
    from yeccsh.services.models import ChatResult
    from yeccsh.services.tools import ToolRegistry

    config.update_section("tools", enabled=True, max_rounds=0)

    class P:
        def __init__(self):
            self.cfg = {"name": "假模型"}
            self.tools = "未设置"

        def chat_with_tools(self, messages, on_delta=None, tools=None):
            self.tools = tools
            return ChatResult(content="直接用已有知识回答。")

    window._new_topic(None)
    window._stream_session = window._current_session_id
    window._stream_text = []
    window._stream_rendered = False
    window._chat_busy = True
    provider = P()
    window._run_chat(provider, "问题", "", [],
                     ToolRegistry(config, confirmer=lambda *a: True))
    qtbot.wait(200)
    assert provider.tools is None, "轮数上限为 0 时不应把工具清单发给模型"


def test_max_rounds_limits_loop(window, config, services, qtbot):
    """模型一直要调工具时，循环必须在轮数上限内停下并给出说明。"""
    from yeccsh.services.models import ChatResult, ToolCall
    from yeccsh.services.tools import ToolRegistry

    config.update_section("tools", enabled=True, max_rounds=2, workdir=str(config.storage_root()))

    class AlwaysTools:
        def __init__(self):
            self.cfg = {"name": "假模型"}
            self.calls = 0

        def chat_with_tools(self, messages, on_delta=None, tools=None):
            self.calls += 1
            return ChatResult(content="", provider="openai", tool_calls=[
                ToolCall(id=f"c{self.calls}", name="list_projects", arguments={})])

    window._new_topic(None)
    window._stream_session = window._current_session_id
    window._stream_text = []
    window._stream_rendered = False
    window._chat_busy = True
    provider = AlwaysTools()
    window._run_chat(provider, "一直调工具", "", [],
                     ToolRegistry(config, confirmer=lambda *a: True))
    qtbot.wait(300)
    assert provider.calls == 3, f"上限 2 时应最多请求 3 次，实际 {provider.calls}"
    assert "上限" in window.chat_display.toPlainText()
    assert window.send_btn.isEnabled()


def test_data_page_toggles_persist(window, config, services, scheduler, qapp):
    from yeccsh.ui.settings_dialog import SettingsDialog

    dlg = SettingsDialog(config, services["backup"], qapp, window, page="data",
                         wechat=services["wechat"], knowledge=services["knowledge"],
                         scheduler=scheduler, messages=services["messages"],
                         current_project="默认项目")
    page = dlg.stack.widget(1)
    assert page.include_knowledge_cb.isChecked() is True

    page.include_knowledge_cb.setChecked(False)
    assert config.section("backup").get("include_knowledge") is False

    page.log_content_cb.setChecked(False)
    assert config.log_message_content() is False
    page.log_content_cb.setChecked(True)
    assert config.log_message_content() is True


def test_storage_field_does_not_write_when_unchanged(window, config, services,
                                                     scheduler, qapp, monkeypatch):
    """回归：只是点进输入框再点走，不应弹框也不该改配置。"""
    from PySide6.QtWidgets import QMessageBox

    from yeccsh.ui.settings_dialog import SettingsDialog

    dlg = SettingsDialog(config, services["backup"], qapp, window, page="data",
                         wechat=services["wechat"], knowledge=services["knowledge"],
                         scheduler=scheduler, messages=services["messages"],
                         current_project="默认项目")
    page = dlg.stack.widget(1)

    called = {"n": 0}
    monkeypatch.setattr(QMessageBox, "information",
                        lambda *a, **k: called.__setitem__("n", called["n"] + 1))
    before = config.section("storage")
    page._on_storage()  # 内容没变
    assert called["n"] == 0
    assert config.section("storage") == before


def test_tools_notice_is_shown_once(config, services, scheduler, qtbot):
    """升级后用户应知情：第一次启用工具时明确说明权限范围与工作目录。"""
    config.update_section("tools", enabled=True, notice_shown=False)
    win = MainWindow(config, services, scheduler)
    qtbot.addWidget(win)
    assert "Agent 工具已启用" in win.hint_label.text()
    assert config.section("tools").get("notice_shown") is True

    second = MainWindow(config, services, scheduler)
    qtbot.addWidget(second)
    assert "Agent 工具已启用" not in second.hint_label.text()


def test_tools_notice_skipped_when_disabled(config, services, scheduler, qtbot):
    config.update_section("tools", enabled=False, notice_shown=False)
    win = MainWindow(config, services, scheduler)
    qtbot.addWidget(win)
    assert "Agent 工具已启用" not in win.hint_label.text()
    assert config.section("tools").get("notice_shown") is False


def test_tools_notice_mentions_write_tools_when_enabled(config, services, scheduler, qtbot):
    config.update_section("tools", enabled=True, notice_shown=False, run_command=True)
    win = MainWindow(config, services, scheduler)
    qtbot.addWidget(win)
    assert "run_command" in win.hint_label.text()
    assert "逐次确认" in win.hint_label.text()


def test_run_chat_looks_up_knowledge_in_worker(window, config, services, qtbot, tmp_path):
    """工作线程自己检索知识库（context=None 时），界面线程不参与。"""
    from yeccsh.services.models import ChatResult

    config.set_skill_enabled("knowledge", True)
    doc = tmp_path / "会议.txt"
    doc.write_text("会议纪要：预算与排期。", encoding="utf-8")
    services["knowledge"].add_document(doc, "default")

    class P:
        def __init__(self):
            self.cfg = {"name": "假模型"}
            self.seen = None

        def chat_with_tools(self, messages, on_delta=None, tools=None):
            self.seen = messages
            return ChatResult(content="好的")

    window._new_topic(None)
    window._stream_session = window._current_session_id
    window._stream_text = []
    window._stream_rendered = False
    window._chat_busy = True
    provider = P()
    window._run_chat(provider, "会议纪要", None, None, None)
    qtbot.wait(300)

    assert provider.seen is not None
    joined = " ".join(str(m.get("content", "")) for m in provider.seen)
    assert "会议.txt" in joined, "工作线程应自行检索知识库"
    assert window.send_btn.isEnabled()


def test_run_chat_skips_knowledge_when_skill_disabled(window, config, services,
                                                      qtbot, tmp_path):
    from yeccsh.services.models import ChatResult

    doc = tmp_path / "机密.txt"
    doc.write_text("不该出现的内容", encoding="utf-8")
    services["knowledge"].add_document(doc, "default")
    config.set_skill_enabled("knowledge", False)

    class P:
        def __init__(self):
            self.cfg = {"name": "假模型"}
            self.seen = []

        def chat_with_tools(self, messages, on_delta=None, tools=None):
            self.seen = messages
            return ChatResult(content="好的")

    window._new_topic(None)
    window._stream_session = window._current_session_id
    window._stream_text = []
    window._stream_rendered = False
    window._chat_busy = True
    provider = P()
    window._run_chat(provider, "机密", None, None, None)
    qtbot.wait(300)

    joined = " ".join(str(m.get("content", "")) for m in provider.seen)
    assert "不该出现的内容" not in joined
    assert not any(m.get("role") == "system" for m in provider.seen)


def test_run_chat_uses_history_from_disk(window, config, services, qtbot):
    """history=None 时，工作线程应从话题记录里读回历史轮次。"""
    from yeccsh.services.models import ChatResult

    window._new_topic(None)
    sid = window._current_session_id
    services["messages"].append(sid, {"direction": "me", "content": "上一轮问题"})
    services["messages"].append(sid, {"direction": "assistant", "content": "上一轮回答"})
    # _send_chat 会先把当前提问落盘，这里模拟同一条路径
    services["messages"].append(sid, {"direction": "me", "content": "新问题"})

    class P:
        def __init__(self):
            self.cfg = {"name": "假模型"}
            self.seen = []

        def chat_with_tools(self, messages, on_delta=None, tools=None):
            self.seen = messages
            return ChatResult(content="好的")

    window._stream_session = sid
    window._stream_text = []
    window._stream_rendered = False
    window._chat_busy = True
    provider = P()
    window._run_chat(provider, "新问题", None, None, None)
    qtbot.wait(300)

    contents = [m.get("content") for m in provider.seen]
    assert "上一轮问题" in contents and "上一轮回答" in contents
    # 当前提问由参数传入，历史里那条同内容的落盘记录必须被排除，否则会重复两次
    assert contents.count("新问题") == 1, f"当前提问重复：{contents}"


def test_last_tool_round_does_not_execute_tools(window, config, services,
                                                qtbot, monkeypatch):
    """配额用尽的那一轮不能再执行工具，否则用户会白确认一堆操作。"""
    from yeccsh.services.models import ChatResult, ToolCall
    from yeccsh.services.tools import ToolRegistry

    config.update_section("tools", enabled=True, max_rounds=1)
    registry = ToolRegistry(config, confirmer=lambda *a: True)
    executed: list[str] = []
    original = registry.call

    def tracking(name, args):
        executed.append(name)
        return original(name, args)

    monkeypatch.setattr(registry, "call", tracking)

    class AlwaysTools:
        def __init__(self):
            self.cfg = {"name": "假模型"}
            self.calls = 0

        def chat_with_tools(self, messages, on_delta=None, tools=None):
            self.calls += 1
            return ChatResult(content=f"第{self.calls}轮想调工具", provider="openai",
                              tool_calls=[ToolCall(id=f"c{self.calls}",
                                                   name="list_projects", arguments={})])

    window._new_topic(None)
    window._stream_session = window._current_session_id
    window._stream_text = []
    window._stream_rendered = False
    window._chat_busy = True
    provider = AlwaysTools()
    window._run_chat(provider, "问题", "", [], registry)
    qtbot.wait(300)

    assert provider.calls == 2, f"上限 1 时应只请求 2 次，实际 {provider.calls}"
    assert executed == ["list_projects"], f"只应真正执行一次工具，实际 {executed}"
    text = window.chat_display.toPlainText()
    assert "上限" in text, "应把「轮数已达上限」讲清楚"
    assert "第2轮想调工具" in text, "最后一轮模型的文字也要交给用户"


def test_duplicate_tool_calls_reuse_result(window, config, services, qtbot, monkeypatch):
    """同一轮里相同参数的工具调用只执行一次。"""
    from yeccsh.services.models import ChatResult, ToolCall
    from yeccsh.services.tools import ToolRegistry

    config.update_section("tools", enabled=True, max_rounds=3)
    registry = ToolRegistry(config, confirmer=lambda *a: True)
    calls: list[str] = []
    original = registry.call

    def counting(name, args):
        calls.append(name)
        return original(name, args)

    monkeypatch.setattr(registry, "call", counting)

    class SameTwice:
        def __init__(self):
            self.cfg = {"name": "假模型"}
            self.round = 0

        def chat_with_tools(self, messages, on_delta=None, tools=None):
            self.round += 1
            if self.round == 1:
                return ChatResult(provider="openai", tool_calls=[
                    ToolCall(id="a", name="list_projects", arguments={}),
                    ToolCall(id="b", name="list_projects", arguments={}),
                ])
            return ChatResult(content="查完了")

    window._new_topic(None)
    window._stream_session = window._current_session_id
    window._stream_text = []
    window._stream_rendered = False
    window._chat_busy = True
    window._run_chat(provider := SameTwice(), "问题", "", [], registry)
    qtbot.wait(300)

    assert calls == ["list_projects"], f"相同调用只该执行一次，实际 {calls}"
    assert "查完了" in window.chat_display.toPlainText()


# ---------------- 时间校准（UI 与提示） ----------------

def test_data_page_clock_settings_persist(window, config, services, scheduler, qapp):
    from yeccsh.services.clock import clock
    from yeccsh.ui.settings_dialog import SettingsDialog

    dlg = SettingsDialog(config, services["backup"], qapp, window, page="data",
                         wechat=services["wechat"], knowledge=services["knowledge"],
                         scheduler=scheduler, messages=services["messages"],
                         current_project="默认项目")
    page = dlg.stack.widget(1)
    try:
        assert page.clock_sync_cb.isChecked() is True, "默认启动时核对时间"
        assert page.clock_fix_cb.isChecked() is True, "默认允许校正系统时钟"
        assert page.clock_system_rb.isChecked() is True, "默认跟随系统时间"

        page.clock_network_rb.setChecked(True)
        assert config.section("clock").get("source") == "network"
        assert clock.mode() == "network"

        page.clock_system_rb.setChecked(True)
        assert config.section("clock").get("source") == "system"
        assert clock.mode() == "system"

        page.clock_sync_cb.setChecked(False)
        assert config.section("clock").get("sync_on_start") is False
        page.clock_fix_cb.setChecked(False)
        assert config.section("clock").get("fix_system_time") is False
        page.clock_threshold_spin.setValue(120)
        assert config.section("clock").get("notice_threshold") == 120

        clock.set_offset(300)
        page._refresh_clock_status()
        assert "快" in page.clock_status_label.text()
        assert "跟随系统时间" in page.clock_status_label.text()
    finally:
        clock.reset()
        clock.set_mode("system")


def test_clock_fixes_system_time_when_offset_large(window, config, monkeypatch):
    """默认（跟随系统）下偏差大就直接校正系统时钟，校正后软件时间就是准的。"""
    from yeccsh.services.clock import Clock

    fake = Clock()
    fake.set_offset(900)
    called = {"n": 0}

    def fake_resync(timeout=30):
        called["n"] += 1
        return True, "命令成功完成。"

    monkeypatch.setattr("yeccsh.ui.main_window.clock", fake)
    monkeypatch.setattr("yeccsh.ui.main_window.resync_system_time", fake_resync)
    config.update_section("clock", source="system", fix_system_time=True)
    window._clock_checked = False
    window.set_hint("")

    window._check_clock_status()
    assert called["n"] == 1
    assert "已校正系统时钟" in window.hint_label.text()
    assert fake.offset_seconds() == 0, "系统时钟已校正，不该再留着偏差"
    assert fake.mode() == "system"


def test_clock_falls_back_to_network_when_fix_fails(window, config, monkeypatch):
    """校正不了系统时钟时退回网络时间，保证记录里的日期不出错。"""
    from yeccsh.services.clock import Clock

    fake = Clock()
    fake.set_offset(900)
    monkeypatch.setattr("yeccsh.ui.main_window.clock", fake)
    monkeypatch.setattr(
        "yeccsh.ui.main_window.resync_system_time",
        lambda timeout=30: (False, "拒绝访问（需要以管理员身份运行本程序）"),
    )
    config.update_section("clock", source="system", fix_system_time=True)
    window._clock_checked = False

    window._check_clock_status()
    assert "失败" in window.hint_label.text()
    assert "网络时间" in window.hint_label.text()
    assert fake.mode() == "network"


def test_clock_never_touches_system_time_when_switch_off(window, config, monkeypatch):
    from yeccsh.services.clock import Clock

    fake = Clock()
    fake.set_offset(900)
    called = {"n": 0}

    def fake_resync(timeout=30):
        called["n"] += 1
        return True, "ok"

    monkeypatch.setattr("yeccsh.ui.main_window.clock", fake)
    monkeypatch.setattr("yeccsh.ui.main_window.resync_system_time", fake_resync)
    config.update_section("clock", source="system", fix_system_time=False)
    window._clock_checked = False

    window._check_clock_status()
    assert called["n"] == 0, "关掉开关就不该碰系统时钟"
    assert fake.mode() == "network"


def test_clock_notice_skipped_for_small_offset(window, monkeypatch):
    from yeccsh.services.clock import Clock

    fake = Clock()
    fake.set_offset(5)
    monkeypatch.setattr("yeccsh.ui.main_window.clock", fake)
    window._clock_checked = False
    window.set_hint("别的提示")
    window._check_clock_status()
    assert window.hint_label.text() == "别的提示", "偏差很小时不该打扰用户"


def test_clock_notice_waits_for_calibration(window, monkeypatch):
    """还在校准（未出结果）时不能急着提示，也不能把标志位用掉。"""
    from yeccsh.services.clock import Clock

    fake = Clock()  # 未校准、也没有错误
    monkeypatch.setattr("yeccsh.ui.main_window.clock", fake)
    window._clock_checked = False
    window.set_hint("别的提示")
    window._check_clock_status()
    assert getattr(window, "_clock_checked", False) is False
    assert window.hint_label.text() == "别的提示"


# ---------------- Telegram 接线（不联网） ----------------

def test_telegram_page_is_registered(window, config, services, scheduler, qapp):
    from yeccsh.ui.settings_dialog import SettingsDialog
    from yeccsh.ui.telegram_page import TelegramPage

    dlg = SettingsDialog(config, services["backup"], qapp, window, page="telegram",
                         wechat=services["wechat"], knowledge=services["knowledge"],
                         scheduler=scheduler, messages=services["messages"],
                         current_project="默认项目", telegram=services["telegram"],
                         telegram_listen=window.start_telegram_sync)
    keys = [k for k, _ in SettingsDialog.PAGES]
    assert "telegram" in keys
    assert isinstance(dlg.stack.widget(keys.index("telegram")), TelegramPage)


def test_telegram_message_lands_in_classified_topic(window, config, services):
    """Telegram 消息复用同一条管线：归类 → 建话题 → 落盘。"""
    window._on_telegram_event({
        "sender": "客户-张三", "chat": "客户-项目群", "content": "合同发你了",
        "type": "text", "direction": "in", "ts": "2026-10-17T09:30:00",
    })
    sid = next((s["id"] for s in config.get_sessions("work")
                if s.get("contact") == "客户-项目群"), None)
    assert sid, "Telegram 会话名应按项目关键词归入「工作」"
    record = services["messages"].load(sid)[0]
    assert record["content"] == "合同发你了"
    assert record["ts"] == "2026-10-17T09:30:00", "应使用 Telegram 的时间戳"
    assert record["direction"] == "in"


def test_telegram_message_without_keyword_goes_to_default(window, config, services):
    window._on_telegram_event({"sender": "老王", "chat": "闲聊群", "content": "在吗"})
    sid = next((s["id"] for s in config.get_sessions("default")
                if s.get("contact") == "闲聊群"), None)
    assert sid, "没有关键词命中的会话归入默认项目"


def test_telegram_outgoing_message_is_marked(window, config, services):
    window._on_telegram_event({"sender": "我", "chat": "项目群", "content": "收到",
                               "direction": "out"})
    sid = next(s["id"] for s in config.get_sessions() if s.get("contact") == "项目群")
    assert services["messages"].load(sid)[0]["direction"] == "out"


def test_telegram_init_result_is_surfaced(window, config):
    config.update_section("telegram", enabled=True)
    window.set_hint("")
    window._on_telegram_event({"_control": "init", "ok": False, "note": "需要登录"})
    assert "Telegram 未连接" in window.hint_label.text()
    assert "需要登录" in window.hint_label.text()


def test_telegram_prompt_answers_and_cancels(window, monkeypatch):
    from PySide6.QtWidgets import QInputDialog

    from yeccsh.services.telegram import PromptRequest

    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: (" 12345 ", True))
    request = PromptRequest("code", "验证码？")
    window._prompt_telegram(request)
    assert request.value == "12345"

    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: ("", False))
    cancelled = PromptRequest("password", "密码？")
    window._prompt_telegram(cancelled)
    assert cancelled.cancelled is True


def test_start_telegram_sync_reports_missing_config(window):
    ok, note = window.start_telegram_sync()
    assert ok is False
    assert "api_id" in note or "telethon" in note


def test_telegram_privacy_switch_applies(window, config, services):
    from yeccsh.services import activity

    config.update_section("privacy", log_message_content=False)
    window._on_telegram_event({"sender": "老王", "chat": "闲聊群",
                               "content": "绝密内容不该进日志"})
    texts = [e.get("content", "") for e in activity.read_activities()]
    assert not any("绝密内容不该进日志" in t for t in texts)
    config.update_section("privacy", log_message_content=True)


# ---------------- 双监听状态行（微信 / TG） ----------------

def test_two_status_rows_exist(window):
    assert hasattr(window, "telegram_status_label")
    assert hasattr(window, "telegram_toggle_btn")
    assert "TG监听" in window.telegram_status_label.text()
    assert "微信监听" in window.wechat_status_label.text()


def test_wechat_status_text_is_dynamic(window, services):
    """"监听中时显示「微信监听运行中」，停下则显示「微信监听未启动」。"""
    svc = services["wechat"]
    svc._module = object()
    svc._module_checked = True
    svc._listening = True
    svc._last_error = ""
    window._update_wechat_status()
    assert window.wechat_status_label.text().startswith("微信监听运行中")
    assert window.wechat_toggle_btn.text() == "停止微信监听"

    svc._listening = False
    window._update_wechat_status()
    assert window.wechat_status_label.text() == "微信监听未启动"
    assert window.wechat_toggle_btn.text() == "启动微信监听"


def test_telegram_status_shows_not_logged_in(window, config, services):
    config.update_section("telegram", api_id="123", api_hash="abc", phone="+8613")
    window._update_telegram_status()
    assert window.telegram_status_label.text() == "TG监听未登录"
    assert window.telegram_toggle_btn.text() == "启动 TG 监听"


def test_telegram_status_shows_running(window, services):
    svc = services["telegram"]
    svc._authorized = True
    svc._me = "张三"
    svc._listening = True
    svc._last_message_at = "2026-10-17T09:30:00"
    window._update_telegram_status()
    assert window.telegram_status_label.text().startswith("TG监听运行中")
    assert "最近消息 09:30:00" in window.telegram_status_label.text()
    assert window.telegram_toggle_btn.text() == "停止 TG 监听"


def test_telegram_status_shows_error(window, services):
    svc = services["telegram"]
    svc._authorized = True
    svc._last_error = "无法连接 Telegram（如需代理请在设置里填写）"
    window._update_telegram_status()
    assert window.telegram_status_label.text() == "TG监听异常"
    assert window.telegram_toggle_btn.isEnabled() is True


def test_telegram_status_when_not_installed(window, services, monkeypatch):
    monkeypatch.setattr(services["telegram"], "installed", lambda: False)
    window._update_telegram_status()
    assert "未安装 telethon" in window.telegram_status_label.text()


def test_toggle_telegram_prompts_when_unconfigured(window, config, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    config.update_section("telegram", enabled=False)
    shown = {}
    monkeypatch.setattr(
        QMessageBox, "information",
        lambda parent, title, text, *a, **k: shown.update(title=title, text=text))
    window._toggle_telegram_listening()
    assert "Telegram" in shown.get("title", "")
    assert "设置" in shown.get("text", "")


def test_toggle_telegram_stops_when_listening(window, config, services, monkeypatch):
    svc = services["telegram"]
    svc._listening = True

    def fake_stop():
        svc._listening = False    # 真实 stop() 会把状态改掉，mock 也要模拟

    monkeypatch.setattr(svc, "stop", fake_stop)
    window._toggle_telegram_listening()
    assert config.section("telegram").get("enabled") is False
    assert svc.listening() is False
    assert window.telegram_toggle_btn.text() == "启动 TG 监听"
    assert window.telegram_status_label.text().startswith("TG监听未")
