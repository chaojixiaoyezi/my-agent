"""Q-20：前台 shell、脚本、attempt 沙箱与受控命令对同一受管 owner 用同一个子进程准入份额键。"""
from __future__ import annotations

import contextlib
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.attempt import process_run
from agent_py_agent.agent.common import capacity_profile
from agent_py_agent.agent.common.subprocess_admission import (
    reset_global_subprocess_admission_for_tests,
)
from agent_py_agent.agent.subagents import shell_gateway_execution as gateway_exec
from agent_py_agent.agent.subagents.shell_gateway import ShellGatewayRequest
from agent_py_agent.agent.tooling import shell as shell_module
from agent_py_agent.agent.user_space import managed_owner_generation
from agent_py_agent.agent.workflows import script_runner

_USER_ID = "user-q20"


# 函数用途: 签发一个受管 owner 代次（当前权威按固定值冷读，复核总能通过）。
@pytest.fixture
def managed_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(managed_owner_generation, "_current_authority", lambda root, user_id: (1, "q20", 1))
    return managed_owner_generation.issue_managed_owner_generation(tmp_path / "users", _USER_ID, config_digest="q20")


# 函数用途: Gateway 托管、有空余名额的闸门；记下每次领名额用的 owner 键，其余照原闸门领名额。
@pytest.fixture
def recorded_owner_keys(monkeypatch):
    gate = reset_global_subprocess_admission_for_tests(capacity=4)
    owners: list[str] = []
    real_slot = gate.slot

    # 函数用途: 记下 owner 键后照常领名额。
    @contextlib.contextmanager
    def slot(*args, **options):
        owners.append(options.get("owner_key", args[0] if args else None))
        with real_slot(*args, **options) as lease:
            yield lease

    monkeypatch.setattr(gate, "slot", slot)
    try:
        with capacity_profile.gateway_hosted_scope():
            yield owners
    finally:
        reset_global_subprocess_admission_for_tests()


# 函数用途: 共用键函数：绑定受管代次时取 user_id，否则取调用方给的本地根，都没有时为 local/main。
def test_q20_helper_prefers_the_bound_managed_owner(managed_owner):
    from agent_py_agent.agent.user_space.managed_owner_generation import (
        foreground_admission_owner_key,
    )

    root = Path("/owner/root")
    assert foreground_admission_owner_key(None) == "local/main"
    assert foreground_admission_owner_key(root) == str(root)
    with managed_owner_generation.bind_managed_owner_generation(managed_owner):
        assert foreground_admission_owner_key(root) == _USER_ID


# 函数用途: 同一受管 owner 依次走 shell、脚本、attempt 沙箱与受控命令四个前台入口，领名额用的都是它的 user_id。
def test_q20_every_foreground_entry_uses_the_managed_owner_key(tmp_path, monkeypatch, managed_owner,
                                                               recorded_owner_keys):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    ScriptStore(tmp_path / "scripts").save_script(AssetDescriptor("sample", "script", "准入"), 'print("{}")')
    runner = script_runner.ScriptRunner(tmp_path / "scripts", use_sandbox=False)
    tool = shell_module.ShellTool(workspace)
    monkeypatch.setattr(shell_module, "_sandbox_exec", lambda *_a, **_kw: ([sys.executable, "-c", "pass"], False))
    monkeypatch.setattr(shell_module, "_start_attempt_shell_process",
                        lambda *_a, **_kw: SimpleNamespace(pid=99999, poll=lambda: 0))
    monkeypatch.setattr(shell_module, "_communicate_process",
                        lambda _proc, **_kw: subprocess.CompletedProcess("q20", 0, "", ""))
    request = ShellGatewayRequest(command=[sys.executable, "-c", "print('ok')"], workspace_root=workspace,
                                  command_allowlist=[sys.executable], output_budget={"timeout_seconds": 30})
    with managed_owner_generation.bind_managed_owner_generation(managed_owner):
        shelled = shell_module._run_attempt_sandboxed_shell_command(tool, "echo q20", workspace, 5, None, None, None)
        script = runner.run_script("sample", timeout_seconds=30, record_summary=False)
        sandboxed = process_run.run_sandbox_process(
            [sys.executable, "-c", "pass"], process_run.SandboxProcessOptions(5.0, 0.5, True, workspace))
        controlled = gateway_exec.execute_shell_command(request)
    assert (shelled.returncode, script.ok, sandboxed.returncode, controlled.executed) == (0, True, 0, True)
    assert recorded_owner_keys == [_USER_ID] * 4
