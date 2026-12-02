"""T7-07：假死来源宿主按会话记下的出生标识终止；PID 已被别的进程复用时不发信号。"""
from __future__ import annotations

import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.dispatch.capability_auto_sweep import (
    _dead_running_reclaim_facts,
)
from agent_py_agent.agent.subagents import process_control
from agent_py_agent.agent.subagents.process_control import (
    capture_process_birth_token,
    terminate_pid_with_escalation,
)


@pytest.mark.parametrize(("pid", "alive", "expected"), [
    (424242, True, None),
    (0, False, None),
    (424242, False, {"run_id": "runner", "reason": "runner_process_died", "worker_pid": 424242}),
])
def test_stale_runner_reclaim_needs_a_proven_process_exit(monkeypatch, pid, alive, expected):
    monkeypatch.setattr(process_control, "is_pid_alive", lambda _pid: alive)
    task = SimpleNamespace(
        id="runner",
        status="RUNNING",
        heartbeat_at=1.0,
        updated_at=1.0,
        attributes={"runner_session": {
            "status": "running",
            "worker_pid": pid,
            "in_process": False,
            "heartbeat_at": 1.0,
        }},
    )
    decision = SimpleNamespace(allowed=True)
    assert _dead_running_reclaim_facts(task, decision) == expected


# 函数用途: 起一个独立会话的真实子进程（终止整棵树时碰不到测试进程自己的进程组）。
@pytest.fixture
def child():
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        yield process
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=10)


# 函数用途: 记下的出生标识与现进程不符（PID 已换主）时不发信号，返回 identity_changed，进程照常活着。
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process birth tokens")
def test_reused_pid_is_not_signalled(child):
    assert capture_process_birth_token(child.pid)
    result = terminate_pid_with_escalation(child.pid, expected_birth_token="proc:1")
    assert result["status"] == "identity_changed"
    assert child.poll() is None


# 函数用途: 出生标识为空（当初没采到）时无法核对身份，同样不发信号。
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process birth tokens")
def test_unknown_birth_token_is_not_signalled(child):
    result = terminate_pid_with_escalation(child.pid, expected_birth_token="")
    assert result["status"] == "identity_unavailable"
    assert child.poll() is None


# 函数用途: 出生标识相符时照常终止宿主。
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process birth tokens")
def test_matching_birth_token_terminates_the_host(child):
    token = capture_process_birth_token(child.pid)
    result = terminate_pid_with_escalation(child.pid, expected_birth_token=token)
    assert result["status"] in {"terminated", "killed"}
    assert child.wait(timeout=10) is not None
