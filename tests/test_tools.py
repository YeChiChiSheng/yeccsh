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
    activity.log_activity("default", "wechat", "客户发了文件")
    activity.log_activity("work", "wechat", "其他项目内容")
    ok, output = registry.call("recent_activity", {"days": 1})
    assert ok and "客户发了文件" in output and "其他项目内容" not in output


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
    leak = "sk-" + "should-not-leak"  # 假密钥运行时拼接，避免被 secret scanning 误报
    (workdir / ".env").write_text("API_KEY=" + leak, encoding="utf-8")
    ok, output = registry.call("read_file", {"path": ".env"})
    assert ok is False and "凭据" in output
    assert leak not in output


@pytest.mark.parametrize("name", [
    "id_rsa", "id_ed25519", "server.pem", "cert.key", "creds.p12",
    "store.jks", "secrets.json", "secret.yaml", "credentials.json",
    ".netrc", "_netrc", ".npmrc", "login.data", "key4.db",
    # 常见但没有被旧黑名单覆盖的凭据文件
    ".pgpass", ".my.cnf", ".vault-token", ".envrc", ".htpasswd",
    "passwords.txt", "credentials.txt", "Login Data",
    "application_default_credentials.json", "client_secret_123.json",
    "service_account_prod.json", "cookies.sqlite", "logins.json",
    "wallet.dat", "vpn.ovpn",
])
def test_sensitive_names_are_refused(registry, workdir, name):
    (workdir / name).write_text("secret-material-xyz", encoding="utf-8")
    ok, output = registry.call("read_file", {"path": name})
    assert ok is False, f"{name} 不应被读取"
    assert "secret-material-xyz" not in output


@pytest.mark.parametrize("body", [
    "oauth_token: gho_abcdefghijklmnopqrstuvwxyz0123456789",
    "client_secret=GOCSPX-abcdefghijklmnopqrstuvwxyz",
    "vault_token: hvs.CAESIJabcdefghijklmnopqrstuvwxyz012345",
    "password=hunter2-not-for-cloud",
    "postgres://alice:s3cret@db.internal/app",
    # 私钥块头/尾同样拼接，避免 secret scanning 把测试数据当成真密钥
    "-----BEGIN " + "OPENSSH PRIVATE KEY-----" + "\nAAAA\n" + "-----END " + "OPENSSH PRIVATE KEY-----",
])
def test_secret_content_is_refused(registry, workdir, body):
    """文件名可以改，内容里的密钥形态不能放行。"""
    (workdir / "notes.txt").write_text(body, encoding="utf-8")
    ok, output = registry.call("read_file", {"path": "notes.txt"})
    assert ok is False, f"疑似密钥内容不应返回给模型：{body[:20]}"
    assert "hunter2" not in output


def test_default_workdir_is_dedicated_workspace_not_home(config):
    """默认工作目录不能再是整个用户主目录。"""
    config.update_section("tools", workdir="")
    reg = ToolRegistry(config)
    work = reg.workdir()
    assert work.name == "agent_workdir"
    assert work != Path.home()
    assert work.exists()


def test_unc_path_is_rejected_before_resolve(registry, monkeypatch):
    """UNC 路径必须在 resolve() 之前拒绝，否则已经发起 SMB 连接。"""
    from yeccsh.services.tools import ToolError

    real_resolve = Path.resolve

    def guarded_resolve(self, *args, **kwargs):
        if str(self).startswith("\\\\"):
            raise AssertionError("UNC 路径已经进入 resolve()，会触发 SMB 连接")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", guarded_resolve)
    with pytest.raises(ToolError) as exc:
        registry.resolve(r"\\attacker\share\passwords.txt")
    assert "UNC" in str(exc.value)


def test_run_command_output_is_redacted(config, workdir):
    """命令输出里的密钥不能原样交给模型，也不能原样写进活动日志。"""
    config.update_section("tools", run_command=True)
    reg = ToolRegistry(config, confirmer=lambda *a: True)
    ok, output = reg.call("run_command",
                          {"command": "echo password=hunter2-not-for-cloud"})
    assert ok is True
    assert "hunter2-not-for-cloud" not in output
    assert "***" in output
    logged = "\n".join(e.get("content") or "" for e in activity.read_activities())
    assert "hunter2-not-for-cloud" not in logged


def test_app_config_with_api_key_is_refused(registry, config, workdir, data_home):
    # 应用配置在工作目录内时才轮得到「敏感文件」这道检查
    config.update_section("tools", workdir=str(paths.app_data_dir()))
    key = "sk-" + "secret-key"  # 假密钥运行时拼接，避免被 secret scanning 误报
    cfg_path = paths.app_data_dir() / "config.json"
    cfg_path.write_text('{"providers":[{"api_key":"%s"}]}' % key, encoding="utf-8")
    ok, output = registry.call("read_file", {"path": str(cfg_path)})
    assert ok is False
    assert "应用自身的数据目录" in output or "API Key" in output
    assert key not in output


def test_config_backup_file_is_refused(registry, config, data_home):
    config.update_section("tools", workdir=str(paths.app_data_dir()))
    key = "sk-" + "old-key"  # 假密钥运行时拼接，避免被 secret scanning 误报
    bad = paths.app_data_dir() / "config.bad-20260101_000000.json"
    bad.write_text('{"providers":[{"api_key":"%s"}]}' % key, encoding="utf-8")
    ok, output = registry.call("read_file", {"path": str(bad)})
    assert ok is False and key not in output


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


@pytest.mark.parametrize("body", [
    "这是一段没有BOM标记的中文内容，用于验证编码识别是否正确。",
    # 全中文、几乎没有 ASCII：NUL 比例很低，旧阈值会漏判
    "明天下午三点开会讨论项目进度和下周计划请准备好相关资料",
])
def test_extract_detects_utf16_without_bom(tmp_path, body):
    """回归：无 BOM 的 UTF-16 中文不能被当成 GBK 解出乱码。"""
    from yeccsh.services import extract

    p = tmp_path / "u16-nobom.txt"
    p.write_bytes(body.encode("utf-16-le"))
    text = extract.extract_text(p)
    assert text is not None, "应识别为 UTF-16 而不是放弃索引"
    assert body in text


# ---------------- 凭据过滤的三处缺口（本轮补充） ----------------

def test_list_dir_rejects_sensitive_dir(registry, workdir):
    """回归：列目录以前完全不筛凭据目录，`.ssh` 里的 id_rsa 名字会漏给模型。"""
    ssh = workdir / ".ssh"
    ssh.mkdir()
    (ssh / "id_rsa").write_text("secret-key", encoding="utf-8")
    ok, output = registry.call("list_dir", {"path": ".ssh"})
    assert ok is False and "id_rsa" not in output


def test_list_dir_rejects_app_data_dir(registry, config, data_home):
    """回归：工作目录设成应用数据目录时，也不允许把 data/、config.json 列出来。"""
    config.update_section("tools", workdir=str(paths.app_data_dir()))
    (paths.app_data_dir() / "config.json").write_text("{}", encoding="utf-8")
    ok, output = registry.call("list_dir", {"path": "."})
    assert ok is False and "应用自身的数据目录" in output
    assert "config.json" not in output


def test_list_dir_still_lists_normal_subdir(registry, workdir):
    sub = workdir / "sub"
    sub.mkdir()
    (sub / "a.txt").write_text("hello", encoding="utf-8")
    ok, output = registry.call("list_dir", {"path": "sub"})
    assert ok is True and "a.txt" in output


def test_read_file_rejects_ntfs_stream(registry, workdir):
    """回归：`.env:hidden` 以前靠 `.env` 的后缀绕过文件名检查。"""
    leak = "sk-" + "stream-leak"  # 假密钥运行时拼接，避免被 secret scanning 误报
    (workdir / ".env").write_text("API_KEY=" + leak, encoding="utf-8")
    ok, output = registry.call("read_file", {"path": ".env:hidden"})
    assert ok is False and "数据流" in output
    assert leak not in output


def test_read_file_rejects_stream_on_ordinary_name(registry, workdir):
    (workdir / "hosts").write_text("127.0.0.1 localhost", encoding="utf-8")
    ok, output = registry.call("read_file", {"path": "hosts:ads"})
    assert ok is False and "数据流" in output
    assert "127.0.0.1" not in output


def test_write_file_rejects_ntfs_stream(config, workdir):
    config.update_section("tools", write_file=True)
    reg = ToolRegistry(config, confirmer=lambda *a: True)
    ok, output = reg.call("write_file", {"path": ".env:conf", "content": "注入"})
    assert ok is False and "数据流" in output
    assert not (workdir / ".env").exists()


def test_large_file_with_private_key_is_refused(registry, workdir):
    """回归：内容扫描以前只覆盖 256KB 且只看前 8KB，300KB 的密钥文件能整份返回。"""
    big = workdir / "notes.txt"
    header = "-----BEGIN " + "RSA PRIVATE KEY-----"  # 拼接后与真私钥块头逐字一致
    big.write_text(header + "\n" + "x" * (300 * 1024), encoding="utf-8")
    ok, output = registry.call("read_file", {"path": "notes.txt"})
    assert ok is False and "密钥" in output
    assert header not in output


def test_secret_far_into_file_is_refused(registry, workdir):
    """能返回的内容必须全都扫描过：密钥出现在 8KB 之后同样要拒绝。"""
    key = "AKIA" + "ABCDEFGHIJKLMNOP"  # AWS 风格的假 Access Key
    body = "普通内容" * 2000 + "\n" + key + "\n"
    (workdir / "log.txt").write_text(body, encoding="utf-8")
    ok, output = registry.call("read_file", {"path": "log.txt", "max_chars": 8000})
    assert ok is False and "AKIA" not in output


# ---------------- 调用判重键（参数归一化） ----------------
def test_call_key_normalizes_relative_paths(registry, workdir):
    """`a.txt` 与 `./a.txt` 是同一个文件，判重键必须一致。"""
    (workdir / "a.txt").write_text("内容", encoding="utf-8")
    assert (registry.call_key("read_file", {"path": "a.txt"})
            == registry.call_key("read_file", {"path": "./a.txt"}))
    assert (registry.call_key("read_file", {"path": "a.txt"})
            == registry.call_key("read_file", {"path": ".\\a.txt"}))


def test_call_key_strips_trailing_spaces_in_path(registry, workdir):
    (workdir / "a.txt").write_text("内容", encoding="utf-8")
    assert (registry.call_key("read_file", {"path": "a.txt "})
            == registry.call_key("read_file", {"path": "a.txt"}))


def test_call_key_coerces_numeric_strings(registry, workdir):
    """8000 与 "8000" 不能分裂成两个键，否则同一调用会被执行两次。"""
    (workdir / "a.txt").write_text("内容", encoding="utf-8")
    assert (registry.call_key("read_file", {"path": "a.txt", "max_chars": 8000})
            == registry.call_key("read_file", {"path": "a.txt", "max_chars": "8000"}))
    assert (registry.call_key("read_file", {"path": "a.txt", "max_chars": " 8000 "})
            == registry.call_key("read_file", {"path": "a.txt", "max_chars": 8000}))


def test_call_key_ignores_argument_order(registry, workdir):
    (workdir / "a.txt").write_text("内容", encoding="utf-8")
    assert (registry.call_key("read_file", {"path": "a.txt", "max_chars": 8000})
            == registry.call_key("read_file", {"max_chars": 8000, "path": "a.txt"}))


def test_call_key_keeps_different_calls_apart(registry, workdir):
    (workdir / "a.txt").write_text("内容", encoding="utf-8")
    (workdir / "b.txt").write_text("内容", encoding="utf-8")
    assert (registry.call_key("read_file", {"path": "a.txt"})
            != registry.call_key("read_file", {"path": "b.txt"}))
    assert (registry.call_key("read_file", {"path": "a.txt"})
            != registry.call_key("list_dir", {"path": "a.txt"}))


def test_call_key_falls_back_when_path_is_outside_workdir(registry, workdir, tmp_path):
    """resolve() 拒绝的路径不能抛出去，退回 normcase(abspath()) 即可。"""
    outside = str(tmp_path / "outside.txt")
    first = registry.call_key("read_file", {"path": outside})
    second = registry.call_key("read_file", {"path": outside + " "})
    assert first == second
    assert "read_file" in first


def test_normalize_call_args_keeps_list_order():
    from yeccsh.services.tools import normalize_call_args

    assert normalize_call_args({"items": ["a", "b"]}) == {"items": ["a", "b"]}
    assert normalize_call_args({"items": ["b", "a"]}) != {"items": ["a", "b"]}
    assert normalize_call_args({"nested": {"k": " 1 "}}) == {"nested": {"k": 1}}
    assert normalize_call_args(None) == {}
