"""Agent 工具执行层：路径安全、开关、确认、工具实现。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import yeccsh.paths as paths
from yeccsh.services import activity
from yeccsh.services.messages import MessageStore
from yeccsh.services.tools import ToolApproval, ToolRegistry, build_registry


@pytest.fixture
def workdir(tmp_path, config):
    work = tmp_path / "work"
    work.mkdir()
    config.update_section("tools", workdir=str(work), enabled=True)
    config.save()
    return work


@pytest.fixture
def registry(config, services, workdir):
    return ToolRegistry(config, knowledge=services["knowledge"],
                        wechat=services["wechat"], confirmer=None)


def names(specs: list[dict]) -> set[str]:
    return {s["function"]["name"] for s in specs}


# ---------------- 开关与清单 ----------------
def test_read_tools_enabled_by_default(config, registry):
    registry.config.update_section("tools", enabled=True)
    spec_names = names(registry.specs())
    assert {"list_dir", "read_file", "search_knowledge",
            "list_projects", "recent_activity"} <= spec_names
    assert not {"write_file", "run_command", "send_wechat_message"} & spec_names


def test_disabled_tools_disappear_from_specs(config, registry):
    config.update_section("tools", read_file=False)
    assert "read_file" not in names(registry.specs())


def test_master_switch_disables_everything(config, registry):
    config.update_section("tools", enabled=False)
    assert registry.specs() == []
    ok, output = registry.call("list_dir", {})
    assert ok is False and "关闭" in output


def test_enabling_write_tool_adds_it(config, registry):
    config.update_section("tools", write_file=True)
    assert "write_file" in names(registry.specs())


def test_max_rounds_clamped(config, registry):
    config.update_section("tools", max_rounds=999)
    assert registry.max_rounds() == 20
    config.update_section("tools", max_rounds=-3)
    assert registry.max_rounds() == 0
    config.update_section("tools", max_rounds="坏值")
    assert registry.max_rounds() == 5


# ---------------- 路径安全 ----------------
def test_resolve_inside_workdir(registry, workdir):
    assert registry.resolve("a.txt") == workdir / "a.txt"
    assert registry.resolve("sub/dir") == workdir / "sub" / "dir"
    assert registry.resolve(str(workdir)) == workdir


@pytest.mark.parametrize("bad", [
    "../outside.txt",
    "../../outside.txt",
    "sub/../../outside.txt",
    "C:/Windows/System32/config",       # 工作目录之外的绝对路径
    "/etc/passwd",
])
def test_resolve_rejects_outside(registry, bad):
    from yeccsh.services.tools import ToolError

    with pytest.raises(ToolError):
        registry.resolve(bad)


def test_workdir_falls_back_when_unusable(config):
    config.update_section("tools", workdir="Z:/不存在的盘符/nope")
    reg = ToolRegistry(config)
    assert reg.workdir().exists()


# ---------------- 只读工具 ----------------
def test_list_dir(registry, workdir):
    (workdir / "a.txt").write_text("hello", encoding="utf-8")
    (workdir / "sub").mkdir()
    ok, output = registry.call("list_dir", {"path": "."})
    assert ok
    assert "a.txt" in output and "[目录] sub/" in output


def test_list_dir_missing(registry):
    ok, output = registry.call("list_dir", {"path": "不存在"})
    assert ok is False and "不存在" in output


def test_read_file(registry, workdir):
    (workdir / "note.txt").write_text("会议纪要：预算与排期。", encoding="utf-8")
    ok, output = registry.call("read_file", {"path": "note.txt"})
    assert ok and "预算与排期" in output


def test_read_file_truncates(registry, workdir):
    (workdir / "long.txt").write_text("字" * 5000, encoding="utf-8")
    ok, output = registry.call("read_file", {"path": "long.txt", "max_chars": 300})
    assert ok and "已截断" in output and len(output) < 500


def test_read_file_rejects_binary(registry, workdir):
    (workdir / "blob.bin").write_bytes(b"\x00\x01\x02" * 100)
    ok, output = registry.call("read_file", {"path": "blob.bin"})
    assert ok is False and "二进制" in output


def test_read_file_rejects_huge(registry, workdir):
    big = workdir / "big.txt"
    big.write_text("x" * (1024 * 1024 + 10), encoding="utf-8")
    ok, output = registry.call("read_file", {"path": "big.txt"})
    assert ok is False and "过大" in output


def test_read_file_outside_workdir_is_blocked(registry, workdir, tmp_path):
    outside = tmp_path / "secret.txt"
    outside.write_text("机密", encoding="utf-8")
    ok, output = registry.call("read_file", {"path": str(outside)})
    assert ok is False and "超出允许范围" in output
    assert "机密" not in output


def test_read_file_no_such_file(registry):
    ok, output = registry.call("read_file", {"path": "没有这个文件.txt"})
    assert ok is False and "不存在" in output


def test_search_knowledge(registry, services, tmp_path):
    doc = tmp_path / "会议.txt"
    doc.write_text("会议纪要：讨论预算。", encoding="utf-8")
    services["knowledge"].add_document(doc, "default")
    ok, output = registry.call("search_knowledge", {"query": "会议纪要"})
    assert ok and "会议.txt" in output


def test_search_knowledge_empty_query(registry):
    ok, output = registry.call("search_knowledge", {"query": "  "})
    assert ok is False and "不能为空" in output


def test_list_projects(registry, config):
    config.add_session("work", "客户话题", contact="客户-张三")
    ok, output = registry.call("list_projects", {})
    assert ok and "工作" in output and "客户" in output


def test_recent_activity(registry):
    activity.log_activity("work", "wechat", "客户发了文件")
    ok, output = registry.call("recent_activity", {"days": 1})
    assert ok and "客户发了文件" in output


def test_recent_activity_when_empty(registry):
    ok, output = registry.call("recent_activity", {})
    assert ok and "没有活动记录" in output


def test_unknown_tool(registry):
    ok, output = registry.call("rm_rf_everything", {})
    assert ok is False and "未知工具" in output


# ---------------- 有副作用的工具 ----------------
def test_write_tool_without_confirmer_is_refused(config, workdir):
    config.update_section("tools", write_file=True)
    reg = ToolRegistry(config, confirmer=None)
    ok, output = reg.call("write_file", {"path": "a.txt", "content": "x"})
    assert ok is False and "拒绝" in output
    assert not (workdir / "a.txt").exists()


def test_write_tool_respects_confirmation(config, workdir):
    config.update_section("tools", write_file=True)
    asked = {}

    def confirmer(name, args, summary):
        asked["name"] = name
        asked["summary"] = summary
        return False

    reg = ToolRegistry(config, confirmer=confirmer)
    ok, output = reg.call("write_file", {"path": "a.txt", "content": "内容"})
    assert ok is False
    assert asked["name"] == "write_file"
    assert "内容" in asked["summary"]
    assert not (workdir / "a.txt").exists()

    reg2 = ToolRegistry(config, confirmer=lambda *a: True)
    ok, output = reg2.call("write_file", {"path": "b.txt", "content": "写进去"})
    assert ok is True
    assert (workdir / "b.txt").read_text(encoding="utf-8") == "写进去"


def test_write_file_append_and_overwrite(config, workdir):
    reg = ToolRegistry(config, confirmer=lambda *a: True)
    config.update_section("tools", write_file=True)
    reg.call("write_file", {"path": "log.txt", "content": "第一行"})
    reg.call("write_file", {"path": "log.txt", "content": "第二行"})
    assert (workdir / "log.txt").read_text(encoding="utf-8").splitlines() == ["第一行", "第二行"]
    reg.call("write_file", {"path": "log.txt", "content": "覆盖", "mode": "overwrite"})
    assert (workdir / "log.txt").read_text(encoding="utf-8") == "覆盖"


def test_write_file_outside_workdir_blocked(config, tmp_path, workdir):
    config.update_section("tools", write_file=True)
    reg = ToolRegistry(config, confirmer=lambda *a: True)
    ok, output = reg.call("write_file", {"path": str(tmp_path / "evil.txt"),
                                         "content": "x"})
    assert ok is False and "超出允许范围" in output
    assert not (tmp_path / "evil.txt").exists()


def test_run_command_needs_confirmation(config, workdir):
    config.update_section("tools", run_command=True)
    reg = ToolRegistry(config, confirmer=lambda *a: False)
    ok, output = reg.call("run_command", {"command": "echo hi"})
    assert ok is False and "拒绝" in output


def test_run_command_executes(config, workdir):
    config.update_section("tools", run_command=True)
    reg = ToolRegistry(config, confirmer=lambda *a: True)
    ok, output = reg.call("run_command", {"command": "echo hello"})
    assert ok is True and "hello" in output
    assert any("执行命令" in (e.get("content") or "")
               for e in activity.read_activities())


def test_run_command_empty(config, workdir):
    config.update_section("tools", run_command=True)
    reg = ToolRegistry(config, confirmer=lambda *a: True)
    ok, output = reg.call("run_command", {"command": "  "})
    assert ok is False


def test_send_wechat_requires_confirmation_and_module(config, registry, services):
    config.update_section("tools", send_wechat_message=True)
    services["wechat"]._module_checked = True  # 假装未安装
    reg = ToolRegistry(config, wechat=services["wechat"], confirmer=lambda *a: True)
    ok, output = reg.call("send_wechat_message", {"contact": "老王", "text": "在吗"})
    assert ok is False and "wxauto" in output


def test_send_wechat_sends_through_fake_client(config, services):
    config.update_section("tools", send_wechat_message=True)
    sent = {}

    class FakeWx:
        def SendMsg(self, text, contact):
            sent["text"] = text
            sent["contact"] = contact

    svc = services["wechat"]
    svc._module = object()
    svc._module_checked = True
    svc._wx = FakeWx()
    reg = ToolRegistry(config, wechat=svc, confirmer=lambda *a: True)
    ok, output = reg.call("send_wechat_message", {"contact": "老王", "text": "你好"})
    assert ok is True and sent == {"text": "你好", "contact": "老王"}


def test_describe_is_readable_for_dangerous_tools():
    text = ToolRegistry.describe("run_command", {"command": "del /f /q D:\\"})
    assert "执行命令" in text and "del" in text
    text = ToolRegistry.describe("write_file",
                                 {"path": "a.txt", "content": "x" * 500, "mode": "overwrite"})
    assert "覆盖" in text and len(text) < 400


# ---------------- 跨线程确认 ----------------
def test_tool_approval_waits_for_decision():
    import threading

    approval = ToolApproval("write_file", {"path": "a"}, "写入 a")
    assert approval.wait(0.05) is False, "没人决策时应超时"

    def decide():
        approval.decide(True)

    threading.Thread(target=decide).start()
    assert approval.wait(1) is True
    assert approval.approved is True


def test_approval_rejection():
    approval = ToolApproval("run_command", {"command": "x"}, "执行 x")
    approval.decide(False)
    assert approval.wait(0.05) is True
    assert approval.approved is False


def test_parse_arguments_is_lenient():
    from yeccsh.services.tools import parse_arguments

    assert parse_arguments('{"path": "a.txt"}') == {"path": "a.txt"}
    assert parse_arguments({"path": "a.txt"}) == {"path": "a.txt"}
    assert parse_arguments("") == {}
    assert parse_arguments("不是 JSON") == {"_raw": "不是 JSON"}


def test_build_registry_helper(config):
    reg = build_registry(config)
    assert isinstance(reg, ToolRegistry)
    assert reg.workdir().exists()


# ---------------- 凭据保护与命令编码（本轮补充） ----------------

def test_env_file_is_refused(registry, workdir):
    (workdir / ".env").write_text("API_KEY=sk-should-not-leak", encoding="utf-8")
    ok, output = registry.call("read_file", {"path": ".env"})
    assert ok is False and "凭据" in output
    assert "sk-should-not-leak" not in output


@pytest.mark.parametrize("name", [
    "id_rsa", "id_ed25519", "server.pem", "cert.key", "creds.p12",
    "store.jks", "secrets.json", "secret.yaml", "credentials.json",
    ".netrc", "_netrc", ".npmrc", "login.data", "key4.db",
])
def test_sensitive_names_are_refused(registry, workdir, name):
    (workdir / name).write_text("secret-material-xyz", encoding="utf-8")
    ok, output = registry.call("read_file", {"path": name})
    assert ok is False, f"{name} 不应被读取"
    assert "secret-material-xyz" not in output


def test_app_config_with_api_key_is_refused(registry, config, workdir, data_home):
    # 应用配置在工作目录内时才轮得到「敏感文件」这道检查
    config.update_section("tools", workdir=str(paths.app_data_dir()))
    cfg_path = paths.app_data_dir() / "config.json"
    cfg_path.write_text('{"providers":[{"api_key":"sk-secret-key"}]}', encoding="utf-8")
    ok, output = registry.call("read_file", {"path": str(cfg_path)})
    assert ok is False
    assert "应用自身的数据目录" in output or "API Key" in output
    assert "sk-secret-key" not in output


def test_config_backup_file_is_refused(registry, config, data_home):
    config.update_section("tools", workdir=str(paths.app_data_dir()))
    bad = paths.app_data_dir() / "config.bad-20260101_000000.json"
    bad.write_text('{"providers":[{"api_key":"sk-old-key"}]}', encoding="utf-8")
    ok, output = registry.call("read_file", {"path": str(bad)})
    assert ok is False and "sk-old-key" not in output


def test_normal_file_still_readable(registry, workdir):
    (workdir / "notes.txt").write_text("普通笔记内容", encoding="utf-8")
    ok, output = registry.call("read_file", {"path": "notes.txt"})
    assert ok is True and "普通笔记内容" in output


def test_write_to_sensitive_path_is_refused(config, workdir):
    config.update_section("tools", write_file=True)
    reg = ToolRegistry(config, confirmer=lambda *a: True)
    ok, output = reg.call("write_file", {"path": ".env", "content": "注入"})
    assert ok is False
    assert not (workdir / ".env").exists()


def test_run_command_decodes_gbk_output(config, workdir):
    """中文 Windows 的命令输出通常是 GBK，不能只按 UTF-8 解。"""
    config.update_section("tools", run_command=True)
    reg = ToolRegistry(config, confirmer=lambda *a: True)
    ok, output = reg.call("run_command", {"command": "echo 中文测试输出"})
    assert ok is True
    assert "中文测试输出" in output


def test_run_command_describe_warns_about_scope():
    text = ToolRegistry.describe("run_command", {"command": "dir"})
    assert "任意文件" in text or "不受限制" in text


def test_send_wechat_uses_public_service_method(config, services):
    """工具层不再直接摸 WeChatService 的私有属性。"""
    config.update_section("tools", send_wechat_message=True)
    sent = {}

    class FakeWx:
        def SendMsg(self, text, contact):
            sent["args"] = (text, contact)

    svc = services["wechat"]
    svc._module = object()
    svc._module_checked = True
    svc._wx = FakeWx()
    reg = ToolRegistry(config, wechat=svc, confirmer=lambda *a: True)
    ok, output = reg.call("send_wechat_message", {"contact": "老王", "text": "你好"})
    assert ok is True
    assert sent["args"] == ("你好", "老王")


def test_wechat_send_message_raises_without_module(config, services):
    import pytest as _pytest

    svc = services["wechat"]
    svc._module_checked = True
    with _pytest.raises(RuntimeError):
        svc.send_message("老王", "你好")


def test_wechat_send_message_validates_input(config, services):
    import pytest as _pytest

    svc = services["wechat"]
    with _pytest.raises(RuntimeError):
        svc.send_message("", "内容")
    with _pytest.raises(RuntimeError):
        svc.send_message("老王", "")


# ---------------- 命令输出解码（GBK / UTF-8 都可能“解成乱码”） ----------------

def test_decode_command_output_handles_gbk_that_looks_like_utf8():
    """「中文」的 GBK 字节 D6D0 CEC4 恰好是合法 UTF-8，必须靠中文占比判回来。"""
    from yeccsh.services.tools import _decode_command_output

    assert _decode_command_output("中文".encode("gbk")) == "中文"


def test_decode_command_output_handles_utf8():
    from yeccsh.services.tools import _decode_command_output

    assert _decode_command_output("中文测试".encode("utf-8")) == "中文测试"
    assert _decode_command_output("plain ascii".encode("ascii")) == "plain ascii"
    assert _decode_command_output(b"") == ""


def test_decode_command_output_survives_garbage():
    from yeccsh.services.tools import _decode_command_output

    assert isinstance(_decode_command_output(b"\xff\xfe\x00\x01named"), str)


# ---------------- 配置脏数据与文档抽取上限（第三轮补充） ----------------

def test_dirty_skill_entries_do_not_crash(config):
    """历史脏数据（skills 里混进字符串）不能让设置页/调度器崩掉。"""
    config.set("skills", ["daily_log", {"id": "knowledge", "enabled": False}])
    config.save()
    assert config.skill_enabled("knowledge", True) is False
    assert config.skill_enabled("压根不存在", True) is True

    config.set_skill_enabled("wechat", True)
    skills = config.get("skills")
    assert all(isinstance(s, dict) for s in skills), skills
    assert config.skill_enabled("wechat", False) is True


def test_oversized_file_is_skipped(tmp_path, monkeypatch):
    from yeccsh.services import extract

    p = tmp_path / "big.txt"
    p.write_text("内容" * 50, encoding="utf-8")
    monkeypatch.setattr(extract, "MAX_FILE_BYTES", 10)
    assert extract.too_large(p) is True
    assert extract.extract_text(p) is None


def test_extract_detects_utf16_with_bom(tmp_path):
    """带 BOM 的 UTF-16（Windows 记事本另存为的常见形态）要能正确解码。"""
    from yeccsh.services import extract

    p = tmp_path / "u16.txt"
    p.write_bytes("中文字符测试".encode("utf-16"))
    text = extract.extract_text(p)
    assert text is not None
    assert "中文字符测试" in text


def test_extract_skips_unrecognisable_encoding(tmp_path):
    """解不出编码时宁可不索引，也不要存一段乱码冒充成功。"""
    from yeccsh.services import extract

    p = tmp_path / "weird.txt"
    p.write_bytes(bytes([0x81, 0x20, 0x82, 0x20]) * 64)  # 既非法 UTF-8，也不构成合法 GBK
    text = extract.extract_text(p)
    assert text is None


def test_extract_handles_gbk_file(tmp_path):
    from yeccsh.services import extract

    p = tmp_path / "gbk.txt"
    p.write_bytes("中文GBK内容".encode("gbk"))
    text = extract.extract_text(p)
    assert text is not None and "中文GBK内容" in text
