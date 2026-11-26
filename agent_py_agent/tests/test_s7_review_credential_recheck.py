"""T7-11：携卡前台命令排队等名额期间凭据失效时，名额内启动前复核拒绝启动，并按未启动的凭据错误上报。"""
from __future__ import annotations

import contextlib
import contextvars
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import capacity_profile
from agent_py_agent.agent.common.subprocess_admission import (
    reset_global_subprocess_admission_for_tests,
)
from agent_py_agent.agent.tooling import shell as shell_module
from agent_py_agent.agent.tooling.host_output_redaction import turn_credential_redaction
from agent_py_agent.agent.user_space import task_credential_material as cred_mat_mod
from agent_py_agent.agent.user_space.task_credential_storage import CredentialInputError
from agent_py_agent.tests.test_fc2_credential_shell_boundary import (
    _active,
    _agent,
    _run_formal_tool,
    _submit_custom_card,
)


# 函数用途: 复核发现凭据已失效时抛出的同款结构化错误。
def _expired() -> CredentialInputError:
    return CredentialInputError("CREDENTIAL_INPUT_UNAVAILABLE", "凭据已过期、已撤销或已换代，拒绝继续启动子进程。",
                                stage="credential_state", effect_outcome="not_started")


# 函数用途: 建一个带携卡运行时的 Shell 工具：复核按 refuse 决定是否拒绝，复核与启动的先后记进 events；不真起沙箱进程。
def _credential_tool(tmp_path, monkeypatch, events: list[str], refuse: threading.Event):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    tool = shell_module.ShellTool(workspace)

    # 函数用途: 记下一次复核；refuse 已置位时按凭据失效拒绝。
    def reverify() -> None:
        events.append("reverify")
        if refuse.is_set():
            raise _expired()

    # 函数用途: 记下一次真实启动，返回已退出的进程假件。
    def start(*_args, **_kwargs):
        events.append("start")
        return SimpleNamespace(pid=99999, poll=lambda: 0)

    tool._credential_runtime = shell_module._ShellCredentialRuntime(
        cred_file=SimpleNamespace(rewind=lambda: None, env_path="/dev/null"), scratch_dir=tmp_path, reverify=reverify)
    monkeypatch.setattr(shell_module, "_sandbox_exec", lambda *_a, **_kw: ([sys.executable, "-c", "pass"], False))
    monkeypatch.setattr(shell_module, "_start_attempt_shell_process", start)
    monkeypatch.setattr(shell_module, "_communicate_process",
                        lambda *_a, **_kw: subprocess.CompletedProcess("echo x", 0, "ok\n", ""))
    return tool, workspace


# 函数用途: 排队等名额期间凭据失效：拿到名额后先复核，拒绝启动，名额归还。
def test_credential_expired_while_queued_is_refused_before_launch(tmp_path, monkeypatch):
    gate = reset_global_subprocess_admission_for_tests(capacity=1)
    events: list[str] = []
    refuse = threading.Event()
    tool, workspace = _credential_tool(tmp_path, monkeypatch, events, refuse)
    caught: dict[str, BaseException] = {}

    # 函数用途: 在工作线程里跑携卡命令，记下抛出的错误。
    def run() -> None:
        try:
            shell_module._run_attempt_sandboxed_shell_command(tool, "echo x", workspace, 5, None, None, None)
        except BaseException as exc:  # noqa: BLE001 - 测试要原样检查错误类型
            caught["error"] = exc

    with capacity_profile.gateway_hosted_scope():
        holder = gate.acquire("owner/blocker", kind="shell", timeout_seconds=1.0)
        worker = threading.Thread(target=contextvars.copy_context().run, args=(run,))
        worker.start()
        deadline = time.monotonic() + 5.0
        while gate.snapshot()["waiting"] == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert gate.snapshot()["waiting"] == 1 and events == []
        refuse.set()
        gate.release(holder, exit_confirmed=True)
        worker.join(timeout=10.0)
    assert not worker.is_alive()
    error = caught["error"]
    assert isinstance(error, shell_module._CredentialRecheckRefused)
    assert isinstance(error.__cause__, CredentialInputError)
    assert events == ["reverify"]
    assert gate.snapshot()["active"] == 0


# 函数用途: 凭据仍有效时照常启动；复核发生在拿到名额之后、启动之前，每次启动一次。
def test_valid_credential_is_rechecked_inside_the_slot_before_launch(tmp_path, monkeypatch):
    gate = reset_global_subprocess_admission_for_tests(capacity=1)
    events: list[str] = []
    tool, workspace = _credential_tool(tmp_path, monkeypatch, events, threading.Event())
    real_slot = gate.slot

    # 函数用途: 记下进入名额的时刻后照常领名额。
    @contextlib.contextmanager
    def slot(**options):
        events.append("slot")
        with real_slot(**options) as lease:
            yield lease

    monkeypatch.setattr(gate, "slot", slot)
    with capacity_profile.gateway_hosted_scope():
        result = shell_module._run_attempt_sandboxed_shell_command(tool, "echo x", workspace, 5, None, None, None)
    assert result.returncode == 0
    assert events == ["slot", "reverify", "start"]


# 函数用途: 携卡入口把启动前复核拒绝报成未启动的凭据错误，而不是"结果未知"。
def test_refused_recheck_is_reported_as_a_not_started_credential_error(tmp_path, monkeypatch):
    agent = _agent(tmp_path, "user", full=False)
    _active(agent)
    ref = _submit_custom_card(agent, "https://recheck.example.test/v1/action",
                              fields_spec=[{"name": "secret", "label": "Token"}],
                              submitted_values={"secret": "SYNTHETIC_T711_SECRET"},
                              authentication="bearer", collection_mode="password")

    # 函数用途: 模拟名额内复核拒绝，命令没有启动。
    def refuse(_request):
        raise shell_module._CredentialRecheckRefused("refused before launch") from _expired()

    monkeypatch.setattr(shell_module, "_execute_with_artifact_protection", refuse)
    outcome = _run_formal_tool(agent, "run_command", {"command": "echo noop", "credential_ref": ref})
    assert (outcome.ok, outcome.error_code, outcome.effect_outcome) == (
        False, "CREDENTIAL_INPUT_UNAVAILABLE", "not_started")
    turn_credential_redaction(agent, agent._current_run_params).close()


# 函数用途: 端到端：真实携卡入口、真实凭据复核；凭据在排队期间过期，命令不启动，报未启动的凭据错误。
def test_credential_expiring_in_the_queue_never_launches(tmp_path, monkeypatch):
    agent = _agent(tmp_path, "user", full=False)
    _active(agent)
    ref = _submit_custom_card(agent, "https://recheck.example.test/v1/queued",
                              fields_spec=[{"name": "secret", "label": "Token"}],
                              submitted_values={"secret": "SYNTHETIC_T711_QUEUED"},
                              authentication="bearer", collection_mode="password")
    expired = threading.Event()
    real_gate = shell_module.global_subprocess_admission()

    # 类用途: 领名额前先让凭据过期（模拟排队期间失效），其余照原闸门领名额。
    class _ExpiringGate:
        # 函数用途: 置过期后照常领名额。
        @contextlib.contextmanager
        def slot(self, **options):
            expired.set()
            with real_gate.slot(**options) as lease:
                yield lease

    monkeypatch.setattr(shell_module, "global_subprocess_admission", lambda: _ExpiringGate())
    monkeypatch.setattr(cred_mat_mod, "credential_ready_expired", lambda _row, now: expired.is_set())
    monkeypatch.setattr(shell_module, "_sandbox_exec", lambda *_a, **_kw: ([sys.executable, "-c", "pass"], False))
    monkeypatch.setattr(shell_module, "_start_attempt_shell_process",
                        lambda *_a, **_kw: pytest.fail("expired credential must not launch"))
    outcome = _run_formal_tool(agent, "run_command", {"command": "echo queued", "credential_ref": ref})
    assert expired.is_set()
    assert (outcome.ok, outcome.error_code, outcome.effect_outcome) == (
        False, "CREDENTIAL_INPUT_UNAVAILABLE", "not_started")
    turn_credential_redaction(agent, agent._current_run_params).close()
