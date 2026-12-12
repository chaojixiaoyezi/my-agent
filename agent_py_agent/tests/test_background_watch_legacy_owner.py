# LLM: 使用临时规范owner布局检验v1只读兼容，不修改生产记录或授予执行权限。
# 模块用途: 覆盖历史空home、精确线程过滤和新启动准入的正反例。
import json
import os
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import background_process_view as bg
from agent_py_agent.agent.tooling.background_process_launch import BackgroundLaunchRequest
from agent_py_agent.agent.tooling.process_scope import ProcessAccessScope, ProcessExecutionScope


# LLM: 仅创建临时普通单链接v1文件，回传原字节与stat供零写入断言。
# 函数用途: 准备历史进程读取样本，不启动或探测真实PID。
def _record(home, *, owner="local/main", thread="history"):
    root = home / ".background_jobs/process_sessions"
    root.mkdir(parents=True, exist_ok=True)
    from agent_py_agent.tests.test_process_session_store import _running

    payload = _running(
        "bg-legacy", status="exited", finished_at=200, started_at=100,
        access_scope={"owner_id": owner, "conversation_id": thread, "owner_home": str(home)},
        execution_scope={"owner_home": str(home), "thread_id": thread, "root_task_id": "task",
                         "run_id": "run", "attempt_id": "attempt"},
    )
    path = root / "bg-legacy.json"
    path.write_text(json.dumps(payload))
    os.utime(path, (100, 100))
    return path, payload


# LLM: 纯构造准入先于任何Store/文件/进程动作，不以cwd补全缺失身份。
# 函数用途: 拒绝新启动的缺失或互斥home。
@pytest.mark.parametrize("access_home,execution_home", [("", ""), ("", "/owner"), ("/owner", ""), ("/owner", "/other")])
def test_r10_new_launch_rejects_missing_or_conflicting_home_before_side_effects(tmp_path, access_home, execution_home):
    with pytest.raises(ValueError, match="owner"):
        BackgroundLaunchRequest(argv=["never-spawn"], command="never-spawn", cwd=tmp_path,
            log_path=tmp_path / "never.log", env={}, max_log_bytes=100,
            store_root=tmp_path / "sessions",
            access_scope=ProcessAccessScope("local/main", "thread", access_home),
            execution_scope=ProcessExecutionScope(owner_home=execution_home))
    assert list(tmp_path.iterdir()) == []


# LLM: 显式上下文每次在冷热缓存前核验；拒绝不能污染下一次正确身份读取。
# 函数用途: 验证原入口与可信入口一致、冲突拒绝且详情不借旧缓存。
def test_r3_r8_context_revalidation_and_detail(tmp_path):
    home = tmp_path / "owners/local/main"
    path, payload = _record(home)
    log = home / "history.log"
    log.write_text("one\ntwo\n")
    payload["output_file"] = str(log)
    path.write_text(json.dumps(payload))
    for _ in range(2):
        old = bg.list_background_processes(home, thread_id="history")
        explicit = bg.list_background_processes(home, thread_id="history", expected_owner_id="local/main")
        assert old == explicit and explicit["projection_ok"]
        wrong = bg.list_background_processes(home, thread_id="history", expected_owner_id="local/other")
        assert not wrong["projection_ok"] and not wrong["items"]
        with pytest.raises(ValueError, match="owner"):
            bg.inspect_background_process(home, "bg-legacy", thread_id="history", expected_owner_id="local/other")
    assert bg.inspect_background_process(home, "bg-legacy", thread_id="history", tail_lines=1)["log_tail"] == ["two"]
    payload["access_scope"]["owner_id"] = "local/other"
    path.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="owner"):
        bg.inspect_background_process(home, "bg-legacy", thread_id="history")


# LLM: 使用原resolver的规范local/provider user/group布局；后代目录无资格，缺失目录不得创建。
# 函数用途: 覆盖严格路径回验而非只特判local/main。
@pytest.mark.parametrize("parts,owner", [("local/user-a", "local/user-a"),
    ("local/owners", "local/owners"),
    ("providers/feishu/users/owners", "providers/feishu/users/owners"),
    ("providers/feishu/groups/owners", "providers/feishu/groups/owners"),
    ("providers/owners/users/owners", "providers/owners/users/owners"),
    ("providers/feishu/users/user-a", "providers/feishu/users/user-a"),
    ("providers/feishu/groups/group-a", "providers/feishu/groups/group-a")])
def test_r3_owner_layout_roundtrip(tmp_path, parts, owner):
    home = tmp_path / "owners" / parts
    _record(home, owner=owner)
    assert bg.canonical_observation_owner_id(home) == owner
    assert bg.list_background_processes(home, thread_id="history", expected_owner_id=owner)["projection_ok"]
    descendant = home / "nested"
    assert bg.canonical_observation_owner_id(descendant) is None
    missing = bg.list_background_processes(descendant, thread_id="history", expected_owner_id=owner)
    assert not missing["projection_ok"] and missing["errors"][0]["error_code"] == "OWNER_MISMATCH"
    assert not descendant.exists()
    _record(descendant, owner=owner)
    rejected = bg.list_background_processes(descendant, thread_id="history", expected_owner_id=owner)
    assert not rejected["projection_ok"] and rejected["errors"][0]["error_code"] == "OWNER_MISMATCH"


# LLM: 原生v1全条校验和非access身份字段不得被缺省home旁路；错误不能靠其他线程洗白。
# 函数用途: 守住坏schema、坏PID、metadata冲突及额外空执行home反例。
@pytest.mark.parametrize("changes", [{"pid": 0}, {"schema": "invalid"},
    {"metadata": {"owner_id": "local/other"}}, {"execution_scope": {"owner_home": ""}}])
def test_r4_r7_full_native_validation_still_required(tmp_path, changes):
    home = tmp_path / "owners/local/main"
    path, payload = _record(home)
    payload.update(changes)
    path.write_text(json.dumps(payload))
    for _ in range(2):
        assert not bg.list_background_processes(home, thread_id="healthy")["projection_ok"]


# LLM: 直接调用真实Shell早期准入；后续argv、日志和spawn一旦触达立即失败，不使用假的成功进程。
# 函数用途: 验证拒绝输出not_started且零文件副作用，共享MCP的空业务字段仍可构造。
def test_r10_shell_rejects_before_log_or_spawn(tmp_path, monkeypatch):
    from agent_py_agent.agent.tooling import shell

    monkeypatch.setattr(shell, "_background_command_argv", lambda *a, **k: pytest.fail("argv before scope admission"))
    tool = SimpleNamespace(model_spec=SimpleNamespace(name="run_command"))
    outcome = shell.ShellTool._start_background_command(tool, "never", tmp_path, (None, None, None),
        ProcessAccessScope("local/main", "thread", ""), execution_scope=ProcessExecutionScope())
    assert not outcome.ok and outcome.effect_outcome == "not_started" and outcome.error_code == "COMMAND_FAILED"
    assert list(tmp_path.iterdir()) == []
    request = BackgroundLaunchRequest(argv=["never"], command="never", cwd=tmp_path, log_path=tmp_path / "out",
        env={}, max_log_bytes=100, store_root=tmp_path / "sessions",
        access_scope=ProcessAccessScope("local/main", "", str(tmp_path)),
        execution_scope=ProcessExecutionScope(owner_home=str(tmp_path)))
    assert request.execution_scope.thread_id == ""
