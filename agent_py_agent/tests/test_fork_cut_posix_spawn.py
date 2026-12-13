"""验证剩余产品子进程启动均经 SpawnPopen/posix_spawn 派生且不触发 fork_exec。"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration import git_progress_adapter
from agent_py_agent.agent.agent_core.orchestration.background import dispatch
from agent_py_agent.agent.attempt import process_run
from agent_py_agent.agent.attempt.process_run import SandboxProcessOptions
from agent_py_agent.agent.common import process_spawn
from agent_py_agent.agent.tooling import listen_scope, process_registry
from agent_py_agent.agent.workflows import script_runner


def _record_darwin_launches(monkeypatch):
    import _posixsubprocess

    fork_calls: list[str] = []
    spawn_calls: list[str] = []
    real_fork_exec = _posixsubprocess.fork_exec
    real_posix_spawn = process_spawn._posix_spawn

    def record_fork(args, *rest):
        fork_calls.append(os.fsdecode(args[0]))
        return real_fork_exec(args, *rest)

    def record_spawn(candidate, argv, envp, **options):
        spawn_calls.append(os.fsdecode(argv[0]))
        return real_posix_spawn(candidate, argv, envp, **options)

    monkeypatch.setattr(_posixsubprocess, "fork_exec", record_fork)
    monkeypatch.setattr(subprocess, "_fork_exec", record_fork)
    monkeypatch.setattr(process_spawn, "_posix_spawn", record_spawn)
    return fork_calls, spawn_calls


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin posix_spawn only")
def test_script_runner_launches_via_posix_spawn_without_fork(tmp_path, monkeypatch):
    fork_calls, spawn_calls = _record_darwin_launches(monkeypatch)
    command = [sys.executable, "-I", "-B", "-S", "-c", 'print("{\\"ok\\": 1}")']
    capture = {"admission_owner": "synthetic-owner"}
    exit_code, stdout, stderr, error, cleanup = script_runner._execute(
        command, tmp_path, {"PATH": os.defpath}, "{}", 10, capture,
    )
    assert (exit_code, stdout.strip(), stderr, error, cleanup) == (0, '{"ok": 1}', "", "", {})
    assert fork_calls == []
    assert sys.executable in spawn_calls


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin posix_spawn only")
def test_background_dispatch_launches_via_posix_spawn_without_fork(tmp_path, monkeypatch):
    fork_calls, spawn_calls = _record_darwin_launches(monkeypatch)
    agent = SimpleNamespace(
        root=tmp_path / "owner",
        config=SimpleNamespace(background_dispatch_log_max_bytes=0),
        subagents=SimpleNamespace(workspace=tmp_path),
        _background_subagent_dispatches={},
    )
    request = dispatch._BackgroundDispatchRequest(
        agent, [], "synthetic-launch", None, None, SimpleNamespace(expected_attempt_ids={}),
    )
    monkeypatch.setattr(
        dispatch,
        "_background_dispatch_command",
        lambda *_: [sys.executable, "-I", "-B", "-S", "-c", 'print("dispatch-ok")'],
    )
    with dispatch._BackgroundProcessWaitOwner(agent, request) as owner:
        proc = dispatch._spawn_background_dispatch_process(agent, request, wait_owner=owner)
        assert proc.wait(timeout=5) == 0
    log_path = Path(dispatch._background_log_path(agent, request.launch_id))
    assert b"dispatch-ok" in log_path.read_bytes()
    assert fork_calls == []
    assert spawn_calls == [sys.executable]


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin posix_spawn only")
def test_other_converted_sites_use_posix_spawn_without_fork(tmp_path, monkeypatch):
    fork_calls, spawn_calls = _record_darwin_launches(monkeypatch)

    options = SandboxProcessOptions(timeout=5.0, grace_seconds=1.0, capture_output=True, cwd=tmp_path)
    completed = process_run.run_sandbox_process(
        [sys.executable, "-I", "-B", "-S", "-c", 'print("sandbox-ok")'], options,
    )
    assert completed.returncode == 0 and completed.stdout.strip() == "sandbox-ok"

    git_out = git_progress_adapter._git(tmp_path, ["status"], time.monotonic() + 5.0)
    assert "error_code" in git_out

    probe = listen_scope.ExternalListenerProbe(os.getpid())
    probe_out = probe.run([sys.executable, "-I", "-B", "-S", "-c", 'print("probe-ok")'])
    assert probe_out.returncode == 0 and probe_out.stdout.strip() == "probe-ok"

    children, alive = listen_scope._read_posix_process_snapshot()
    assert os.getpid() in alive and isinstance(children, dict)

    parents, complete = process_registry._read_ps_relation_map("ppid")
    assert complete and os.getpid() in parents

    assert fork_calls == []
    assert len(spawn_calls) >= 5


def test_spawn_run_capture_and_input():
    script = (
        "import sys; data = sys.stdin.read(); "
        "sys.stdout.write(data.upper()); sys.stderr.write('warn\\n')"
    )
    res = process_spawn.spawn_run(
        [sys.executable, "-I", "-B", "-S", "-c", script],
        input="hello world\n",
        capture_output=True,
        text=True,
        check=True,
    )
    assert res.returncode == 0
    assert res.stdout == "HELLO WORLD\n"
    assert res.stderr == "warn\n"

    raw_script = "import sys; chunk = sys.stdin.buffer.read(); sys.stdout.buffer.write(chunk[::-1])"
    raw = process_spawn.spawn_run(
        [sys.executable, "-I", "-B", "-S", "-c", raw_script],
        input=b"\x00\x01\xff",
         stdin=None,
        capture_output=True,
    )
    assert raw.returncode == 0
    assert raw.stdout == b"\xff\x01\x00"
    assert raw.stderr == b""

    with pytest.raises(ValueError, match="stdin and input"):
        process_spawn.spawn_run([sys.executable, "-c", "pass"], input=b"x", stdin=subprocess.DEVNULL)

    with pytest.raises(ValueError, match="stdout and stderr"):
        process_spawn.spawn_run([sys.executable, "-c", "pass"], capture_output=True, stdout=subprocess.DEVNULL)


def test_spawn_run_timeout_kills_and_reaps_child(tmp_path):
    pid_file = tmp_path / "child.pid"
    script = (
        "import os, pathlib, sys, time; "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid())); "
        "sys.stdout.write('partial-out'); sys.stdout.flush(); "
        "sys.stderr.write('partial-err'); sys.stderr.flush(); "
        "time.sleep(30)"
    )
    with pytest.raises(subprocess.TimeoutExpired) as exc_info:
        process_spawn.spawn_run(
            [sys.executable, "-I", "-B", "-S", "-c", script],
            capture_output=True,
            timeout=0.25,
        )
    assert exc_info.value.timeout == 0.25
    assert exc_info.value.stdout == b"partial-out"
    assert exc_info.value.stderr == b"partial-err"
    child_pid = int(pid_file.read_text(encoding="utf-8"))
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


def test_spawn_run_check_raises_called_process_error_with_output():
    script = "import sys; sys.stdout.write('out-17\\n'); sys.stderr.write('err-17\\n'); raise SystemExit(17)"
    with pytest.raises(subprocess.CalledProcessError) as exc_info:
        process_spawn.spawn_run(
            [sys.executable, "-I", "-B", "-S", "-c", script],
            capture_output=True,
            text=True,
            check=True,
        )
    assert exc_info.value.returncode == 17
    assert exc_info.value.output == "out-17\n"
    assert exc_info.value.stdout == "out-17\n"
    assert exc_info.value.stderr == "err-17\n"


def test_spawn_helpers_preserve_monkeypatched_subprocess(monkeypatch):
    seen_run: list[tuple[tuple, dict]] = []

    def fake_run(*args, **kwargs):
        seen_run.append((args, kwargs))
        return subprocess.CompletedProcess(args[0], 0, "patched", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    out = process_spawn.spawn_run(["ps", "-axo", "pid="], capture_output=True, text=True, timeout=1, check=False)
    assert out.stdout == "patched"
    assert seen_run == [((["ps", "-axo", "pid="],), {"capture_output": True, "text": True, "timeout": 1, "check": False})]
