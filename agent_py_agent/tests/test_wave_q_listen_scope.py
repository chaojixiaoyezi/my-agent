"""外部探测命令阻塞时，原监控仍能提交停止或自然退出终态。"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.tooling import background_process_host as host
from agent_py_agent.agent.tooling import listen_scope
from agent_py_agent.agent.tooling.process_registry import ProcessTerminationReceipt


@pytest.mark.skipif(os.name != "posix", reason="外部监听探测仅用于 POSIX")
@pytest.mark.parametrize("slow_command", ["ps", "lsof"])
@pytest.mark.parametrize("stop_requested", [True, False], ids=["stop", "exit"])
@pytest.mark.parametrize("owner", ["local/main", "feishu-test-owner"])
def test_slow_probe_does_not_delay_monitor_or_leave_process_and_fds(
    monkeypatch, tmp_path, owner, stop_requested, slow_command,
):
    started = threading.Event()
    probe_commands = []
    probe_instances = []
    monitored_pid = 42
    child = SimpleNamespace(pid=monitored_pid)
    record = {
        "status": "running", "child_pid": monitored_pid, "child_pid_birth_token": "birth",
        "stop_requested": False, "handoff_confirmed": True,
    }
    transaction = SimpleNamespace(load=lambda _sid: dict(record), write=record.update)
    store = SimpleNamespace(root=tmp_path / owner, transaction=lambda: nullcontext(transaction))
    original_popen = subprocess.Popen
    original_probe = listen_scope.ExternalListenerProbe

    def run_command(argv, **kwargs):
        name = os.path.basename(argv[0])
        blocks = name == slow_command
        code = "import signal; signal.pause()" if blocks else f"print({monitored_pid}, 1)"
        process = original_popen([sys.executable, "-c", code], **kwargs)
        probe_commands.append((name, process))
        if blocks:
            started.set()
        return process

    def new_probe(pid):
        instance = original_probe(pid)
        probe_instances.append(instance)
        return instance

    def load(_store, _session_id):
        record["stop_requested"] = stop_requested and started.is_set()
        return SimpleNamespace(load_error=None, record=dict(record))

    def terminate(pid, process, *, expected_birth_token, grace_seconds):
        assert started.is_set() and pid == monitored_pid and process is child
        assert expected_birth_token == "birth"
        return ProcessTerminationReceipt("fixture", True, 0, 1)

    monkeypatch.setattr(host, "uses_external_listener_probe", lambda: True)
    monkeypatch.setattr(host, "ExternalListenerProbe", new_probe)
    monkeypatch.setattr(host, "_HostRecordProjection", lambda: SimpleNamespace(load=load))
    monkeypatch.setattr(host, "_direct_child_exited_unreaped", lambda _: not stop_requested and started.is_set())
    monkeypatch.setattr(host, "terminate_process_tree", terminate)
    monkeypatch.setattr(listen_scope.subprocess, "Popen", run_command)
    monkeypatch.setattr(listen_scope.shutil, "which", lambda name: name)

    before = time.monotonic()
    policy = host._MonitorPolicy(deadline_monotonic=before + 3)
    assert host._monitor_child(store, "bg-probe", child, "birth", 0, policy) == 0
    assert time.monotonic() - before < 1
    assert record["status"] == ("killed" if stop_requested else "exited")
    assert record["reason"] == ("stop_requested" if stop_requested else "command_exited")
    assert "listener_violation" not in record
    worker = probe_instances[0]._worker
    assert worker is not None
    worker.join(timeout=1)
    assert not worker.is_alive()
    assert [name for name, _ in probe_commands] == (["ps"] if slow_command == "ps" else ["ps", "lsof"])
    for _, process in probe_commands:
        assert process.returncode is not None
        assert process.stdout.closed and process.stderr.closed
        with pytest.raises(ChildProcessError):
            os.waitpid(process.pid, os.WNOHANG)


@pytest.mark.parametrize("current_birth, stop_requested, applies", [
    ("old", False, True),
    ("new", False, False),
    ("old", True, False),
])
def test_listener_evidence_requires_the_current_unstopped_child(current_birth, stop_requested, applies):
    record = {
        "status": "running", "child_pid": 42, "child_pid_birth_token": current_birth,
        "stop_requested": stop_requested,
    }
    transaction = SimpleNamespace(load=lambda _sid: dict(record), write=record.update)
    store = SimpleNamespace(transaction=lambda: nullcontext(transaction))
    observation = ([{"host": "*", "port": 1234, "scope": "non_loopback", "listener_pids": [42]}], "observed")
    reason = host._listen_scope_check(
        store, "bg-probe", 42, "loopback", True, observation=observation, expected_birth="old",
    )
    assert reason == ("listen_scope_violation" if applies else "")
    assert ("listener_violation" in record) is applies


@pytest.mark.parametrize("root_listens", [True, False])
def test_failed_process_snapshot_still_checks_exact_root(monkeypatch, root_listens):
    commands = []

    def run(argv):
        commands.append(argv)
        if argv[0] == "ps":
            raise subprocess.TimeoutExpired(argv, 2)
        output = "p42\nn*:1234\n" if root_listens else ""
        return subprocess.CompletedProcess(argv, 0 if root_listens else 1, output, "")

    monkeypatch.setattr(listen_scope.shutil, "which", lambda name: name)
    rows, observation = listen_scope._observe_via_lsof(42, probe=SimpleNamespace(run=run))
    assert len(commands) == 2
    assert commands[1][commands[1].index("-p") + 1] == "42"
    assert bool(listen_scope.scope_violations("loopback", rows)) is root_listens
    assert observation == ("observed" if root_listens else "lsof_failed")
