"""T7-07：假死来源宿主按会话记下的出生标识终止；PID 已被别的进程复用时不发信号。"""
from __future__ import annotations

import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.dispatch import capability_auto_sweep as sweep
from agent_py_agent.agent.common.audit_activation import (
    AUDIT_SOURCE_ID_ATTR,
    AUDIT_SOURCE_OWNER_HOME_ATTR,
    AUDIT_SOURCE_WATCH_ID_ATTR,
    AUDIT_SOURCE_WORKER_ATTR,
    AUDIT_SOURCE_WORKER_KEY_ATTR,
    audit_source_worker_key,
)
from agent_py_agent.agent.conversation.authority import CONVERSATION_REQUEST_ID_ATTR
from agent_py_agent.agent.subagents.process_control import capture_process_birth_token

_HOST_PID = 424242


# 函数用途: 建一条挂在独立来源宿主上、心跳早已过期的运行中审计来源任务（已绑定来源的结构化属性）。
def _stalled_source_run(run_id: str, birth_token: str, *, pid: int = _HOST_PID):
    audit_id, watch_id = f"audit-{run_id}", f"watch-{run_id}"
    return SimpleNamespace(
        id=run_id, status="RUNNING", heartbeat_at=1.0, updated_at=1.0,
        attributes={
            AUDIT_SOURCE_WORKER_ATTR: True,
            CONVERSATION_REQUEST_ID_ATTR: audit_id,
            AUDIT_SOURCE_ID_ATTR: f"source-{run_id}",
            AUDIT_SOURCE_WATCH_ID_ATTR: watch_id,
            AUDIT_SOURCE_WORKER_KEY_ATTR: audit_source_worker_key(audit_id, watch_id),
            AUDIT_SOURCE_OWNER_HOME_ATTR: "/tmp/owner",
            "runner_session": {"status": "running", "worker_pid": pid, "worker_birth_token": birth_token,
                               "in_process": False, "heartbeat_at": 1.0},
        },
    )


# 函数用途: 让指定宿主 PID 看起来仍存活。
@pytest.fixture
def host_alive(monkeypatch):
    monkeypatch.setattr("agent_py_agent.agent.subagents.process_control.is_pid_alive", lambda pid: pid == _HOST_PID)


# 函数用途: 全宿主假死时带出会话记下的出生标识。
def test_stalled_host_carries_the_recorded_birth_token(host_alive):
    runs = [_stalled_source_run("a", "host:birth-1"), _stalled_source_run("b", "host:birth-1")]
    assert sweep._fully_stalled_source_host_pids(runs) == {_HOST_PID: "host:birth-1"}


# 函数用途: 同一 PID 上的会话出生标识不一致（PID 曾属于别的宿主）时无法确认身份，不列入终止。
def test_host_with_conflicting_birth_tokens_is_not_selected(host_alive):
    runs = [_stalled_source_run("a", "host:birth-1"), _stalled_source_run("b", "host:birth-2")]
    assert sweep._fully_stalled_source_host_pids(runs) == {}


# 函数用途: 监督回收把带出生标识的宿主表原样交给终止步骤。
def test_reclaim_sweep_hands_the_birth_tokens_to_termination(host_alive, monkeypatch):
    captured = []
    monkeypatch.setattr(sweep, "_terminate_fully_stalled_source_hosts", lambda hosts: captured.append(dict(hosts)) or {})
    monkeypatch.setattr(sweep, "conversation_lifecycle_decisions", lambda _agent, _tasks: {})
    run = _stalled_source_run("a", "host:birth-1")
    sweep._reclaim_dead_running_runs(SimpleNamespace(subagents=SimpleNamespace(list_runs=lambda: [run])))
    assert captured == [{_HOST_PID: "host:birth-1"}]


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
    result = sweep._terminate_fully_stalled_source_hosts({child.pid: "proc:1"})
    assert result[child.pid]["status"] == "identity_changed"
    assert child.poll() is None


# 函数用途: 出生标识为空（当初没采到）时无法核对身份，同样不发信号。
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process birth tokens")
def test_unknown_birth_token_is_not_signalled(child):
    result = sweep._terminate_fully_stalled_source_hosts({child.pid: ""})
    assert result[child.pid]["status"] == "identity_unavailable"
    assert child.poll() is None


# 函数用途: 出生标识相符时照常终止宿主。
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process birth tokens")
def test_matching_birth_token_terminates_the_host(child):
    token = capture_process_birth_token(child.pid)
    result = sweep._terminate_fully_stalled_source_hosts({child.pid: token})
    assert result[child.pid]["status"] in {"terminated", "killed"}
    assert child.wait(timeout=10) is not None
