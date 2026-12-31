"""进程清理只处理命令本身，网关换代与命令寿命无关。"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.subagents.process_control import terminate_pid_with_escalation
from agent_py_agent.agent.tooling import process_registry as registry
from agent_py_agent.cli.gateway_start_command import _spawn_gateway_process


def test_gateway_spawn_drops_command_environment_only_in_child(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path)
    marks = ("MY_AGENT_COMMAND", "MY_AGENT_HOST_STATE_READ_ONLY", "MY_AGENT_HOSTING_GATEWAY_PID",
             "MY_AGENT_RUNNER_SUBPROCESS", "MY_AGENT_TOOL_DEADLINE_UNIX", "MY_AGENT_TOOL_DEADLINE_MARGIN_SECONDS",
             "MY_AGENT_BOUNDED_STDIO_PATH", "MY_AGENT_BOUNDED_STDIO_MAX_BYTES")
    for name in marks:
        monkeypatch.setenv(name, "1")
    code = ("import json,os,sys; print(json.dumps([sorted(set(sys.argv[1:]).intersection(os.environ)),"
            "os.environ['MY_AGENT_HOME'],os.getpid()]))")
    with _spawn_gateway_process(paths, [sys.executable, "-c", code, *marks], cwd=tmp_path) as process:
        assert process.wait(timeout=10) == 0
    assert json.loads(paths.log.read_text()) == [[], os.environ["MY_AGENT_HOME"], process.pid]
    assert all(os.environ[name] == "1" for name in marks)


@contextmanager
def _worker(group=0):
    child = subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"], process_group=group)
    try:
        yield child
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)


def _service_root():
    return Path(os.environ["MY_AGENT_HOME"]) / "owners/local/main/workspace/runtime/services/gateway"


@pytest.mark.skipif(os.name != "posix", reason="POSIX 进程组")
@pytest.mark.parametrize("sig", [signal.SIGTERM, getattr(signal, "SIGKILL", None)])
def test_cleanup_checks_both_generations_and_their_groups_before_signalling(sig, monkeypatch):
    root = _service_root()
    root.mkdir(parents=True)
    monkeypatch.delenv("MY_AGENT_DAEMON_LOG_PATH", raising=False)
    with _worker() as retiring, _worker() as starting, _worker(retiring.pid) as command:
        state = dict(pid=retiring.pid, process_identity=build_process_identity(retiring.pid))
        (root / "gateway_state.json").write_text(json.dumps(state))
        seed = dict(kind="my-agent-gateway", status="starting", **build_process_identity(starting.pid))
        (root / "gateway.pid").write_text(json.dumps(seed))
        snapshot = {p.pid: registry.capture_process_birth_token(p.pid) for p in (retiring, starting, command)}
        assert all(snapshot.values())
        with patch.object(os, "killpg", wraps=os.killpg) as send_group:
            assert registry._signal_process_snapshot(snapshot.copy(), sig)
        send_group.assert_not_called()
        assert command.wait(timeout=5) == -sig
        assert retiring.poll() is None and starting.poll() is None

        # 同一个 PID 配上旧出生时刻，不能让碰巧复用号码的命令逃过清理。
        born = seed["start_time"]  # Linux 是开机后的滴答数，macOS 是秒加微秒的文字
        seed["start_time"] = 1 if isinstance(born, int) else "1:000000" if ":" in born else "1"
        (root / "gateway.pid").write_text(json.dumps(seed))
        assert registry._signal_process_snapshot({starting.pid: snapshot[starting.pid]}, sig)
        assert starting.wait(timeout=5) == -sig


@pytest.mark.skipif(os.name != "posix", reason="POSIX 进程组")
@pytest.mark.parametrize("linked", [False, True])
def test_gateway_group_stays_protected_when_only_its_member_is_selected(tmp_path, monkeypatch, linked):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    if linked:
        (tmp_path / "old-runtime").symlink_to(runtime, target_is_directory=True)
        runtime = tmp_path / "old-runtime"
    paths = gateway_paths_from_root(runtime)
    monkeypatch.setenv("MY_AGENT_DAEMON_LOG_PATH", str(paths.log))
    with _worker() as gateway, _worker(gateway.pid) as command:
        paths.pid.write_text(json.dumps(dict(kind="my-agent-gateway", **build_process_identity(gateway.pid))))
        with patch.object(os, "killpg", wraps=os.killpg) as send_group:
            receipt = registry.terminate_process_tree(
                command.pid, command, expected_birth_token=registry.capture_process_birth_token(command.pid),
            )
        send_group.assert_not_called()
        assert receipt.confirmed and receipt.return_code == -signal.SIGTERM
        assert gateway.poll() is None


@pytest.mark.skipif(os.name != "posix", reason="POSIX 进程组")
def test_gateway_is_neither_unfinished_command_nor_successfully_killed_root(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path)
    monkeypatch.setenv("MY_AGENT_DAEMON_LOG_PATH", str(paths.log))
    with _worker() as launcher, _worker(launcher.pid) as gateway:
        identity = build_process_identity(gateway.pid)
        paths.state.write_text(json.dumps(dict(pid=gateway.pid, process_identity=identity)))
        with patch.object(os, "killpg", wraps=os.killpg) as send_group:
            receipt = registry.terminate_process_tree(
                launcher.pid, launcher, expected_birth_token=registry.capture_process_birth_token(launcher.pid),
            )
        send_group.assert_not_called()
        assert gateway.poll() is None
        assert receipt.confirmed and receipt.observed_processes == 1 and not receipt.unresolved_pids

        receipt = registry.terminate_process_tree(
            gateway.pid, None, expected_birth_token=registry.capture_process_birth_token(gateway.pid),
        )
        assert gateway.poll() is None
        assert not receipt.confirmed and receipt.method == "protected_gateway"


@pytest.mark.skipif(os.name != "posix", reason="POSIX 进程组")
def test_bad_pid_cannot_disable_live_gateway_state(tmp_path, monkeypatch, caplog):
    paths = gateway_paths_from_root(tmp_path)
    monkeypatch.setenv("MY_AGENT_DAEMON_LOG_PATH", str(paths.log))
    with _worker() as gateway, _worker() as command:
        identity = build_process_identity(gateway.pid)
        paths.pid.write_text(json.dumps({**identity, "kind": "my-agent-gateway", "pid": 1 << 40}))
        paths.state.write_text(json.dumps(dict(pid=gateway.pid, process_identity=identity)))
        snapshot = {p.pid: registry.capture_process_birth_token(p.pid) for p in (gateway, command)}
        with patch.object(os, "killpg", wraps=os.killpg) as send_group:
            assert registry._signal_process_snapshot(snapshot, signal.SIGTERM)
        send_group.assert_called_once_with(command.pid, signal.SIGTERM)
        assert command.wait(timeout=5) == -signal.SIGTERM
        assert gateway.poll() is None
        assert "SERVICE_RECORD_UNREADABLE" in caplog.text and "gateway.pid" in caplog.text


def test_self_protection_respects_birth_evidence_without_claiming_signal():
    pid = os.getpid()
    current = registry.capture_process_birth_token(pid)
    assert current
    # 同一进程依次遇到旧令牌、空令牌和正确令牌。任何一步都不能展开自身的任务树。
    with patch.object(registry, "_fresh_process_tree_snapshot", wraps=registry._fresh_process_tree_snapshot) as snapshot, \
         patch.object(registry, "_signal_process_snapshot", return_value=False) as send:
        results = [terminate_pid_with_escalation(pid, expected_birth_token=token)
                   for token in ("kernel:1:000000", "", current)]
    assert [item["status"] for item in results] == ["identity_changed", "identity_unavailable", "protected_self"]
    assert all(not item["exited"] and not item["escalated"] for item in results)
    snapshot.assert_not_called()
    send.assert_not_called()
