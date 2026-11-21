"""从隔离的生产启动入口检查上代排空、进程身份和锁范围。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import pytest

from agent_py_agent.agent.gateway_parts.daemon_metadata import process_identity_is_live

_GATEWAY_CHILD = """
import faulthandler
import json
import os
import sys
from argparse import Namespace
from pathlib import Path

faulthandler.dump_traceback_later(20, repeat=True)

from agent_py_agent.agent.gateway_parts import io
from agent_py_agent.agent.gateway_parts.recovery import terminalize_gateway_request_file
from agent_py_agent.cli import gateway_process

config, workspace, output, mode = sys.argv[1:]
observed = {}

def observe_service(context, **_):
    paths = context.paths
    observed.update(root=str(paths.root), pid=os.getpid(),
                    drained=io.gateway_lock_writers_drained(paths),
                    running=io.read_json_file(paths.state)["status"])
    if mode == "replacement":
        lock = paths.root / "coordinator.lock"
        original = lock.with_name("fixture-original-coordinator.lock")
        lock.replace(original)
        try:
            lock.touch(mode=0o600)
            observed["replacement_drained"] = io.gateway_lock_writers_drained(paths)
        finally:
            lock.unlink()
            original.replace(lock)
    request_id = f"bootstrap-proof-turn-{os.getpid()}"
    source = paths.processing / (request_id + ".json")
    io.write_json_file_atomic(source, {"id": request_id, "kind": "ask", "status": "processing", "turn_phase": "open"})
    terminalize_gateway_request_file(
        paths, source, paths.done, request_id,
        terminal_response={"id": request_id, "status": "done", "ok": True},
    )
    transition = io._turn_transition_path(paths, request_id)
    observed["sidecar"] = transition.with_name(transition.name + ".lock").exists()
    observed["terminal"] = (paths.terminal / source.name).is_file()
    stop = gateway_process._write_gateway_stop_request(paths, reason="isolated Phase 1.4 bootstrap proof", target_pid=os.getpid())
    assert stop is not None
    return {"summary": "isolated bootstrap proof", "stop_request": stop}

gateway_process._run_gateway_service_loop = observe_service
args = Namespace(config=Path(config), workspace_root=workspace)
code = gateway_process.cmd_gateway_run(args)
assert code == 0, code
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
paths = gateway_paths_from_root(Path(observed["root"]))
observed["scope_after_exit"] = io.gateway_lock_writers_drained(paths)
observed["stop"] = io.read_json_file(paths.state)["standalone_stop"]
output_path = Path(output)
staged = output_path.with_suffix(".tmp")
staged.write_text(json.dumps(observed))
staged.replace(output_path)
faulthandler.cancel_dump_traceback_later()
if mode == "stay-alive":
    sys.stdin.readline()
"""


@pytest.fixture
def private_gateway(tmp_path, tmp_path_factory):
    home = tmp_path / "agent-home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = tmp_path / "config.yaml"
    config.write_text(
        f'my_agent_home: "{home}"\ngateway_workspace: private-gateway\n'
        "gateway_port: 0\ngateway_worker_process_count: 0\nmodel_backend: echo\n",
        encoding="utf-8",
    )
    env = {**os.environ, "MY_AGENT_HOME": str(home), "PYTHONSAFEPATH": "1"}
    env.pop("MY_AGENT_DAEMON_LOG_PATH", None)
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    env["PYTHONPYCACHEPREFIX"] = str(tmp_path_factory.getbasetemp() / "bootstrap-pyc")

    def start(name, mode="normal"):
        output = tmp_path / f"{name}.json"
        cmd = [sys.executable, "-c", _GATEWAY_CHILD, str(config), str(workspace), str(output), mode]
        return subprocess.Popen(cmd, env=env, text=True, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE), output

    return start


def _reap(process, input_text=None):
    try:
        stdout, stderr = process.communicate(input=input_text, timeout=75)
    except subprocess.TimeoutExpired:
        process.kill()
        stdout, stderr = process.communicate(timeout=5)
        pytest.fail(f"隔离 Gateway 未退出\n{stdout}\n{stderr}")
    assert process.returncode == 0, stderr


def _observe_active_process(process, output):
    deadline = time.monotonic() + 75
    while not output.is_file() and process.poll() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    if not output.is_file():
        _reap(process, "\n")
        pytest.fail("无法捕捉隔离 Gateway 的正常停机原证据")
    return json.loads(output.read_text())


@pytest.mark.parametrize("predecessor", ["dead", "live", "lost-state", "unproved-cleanup"])
def test_standalone_bootstrap_retirement_uses_original_stop_evidence(private_gateway, predecessor):
    from pathlib import Path

    first, original_path = private_gateway("first", "stay-alive" if predecessor == "live" else "normal")
    try:
        if predecessor == "live":
            original = _observe_active_process(first, original_path)
        else:
            _reap(first)
            original = json.loads(original_path.read_text())
        assert not original["drained"] and original["sidecar"] and original["terminal"]
        assert not original["scope_after_exit"] and original["running"] == "running"
        original_stop = original["stop"]
        identity = original_stop["process_identity"]
        assert identity["pid"] == first.pid
        assert original_stop["cleanup"]["drain_complete"] is True
        assert original_stop["blockers"] == []
        assert process_identity_is_live(identity) is (predecessor == "live")

        state_path = Path(original["root"]) / "gateway_state.json"
        if predecessor == "lost-state":
            state_path.unlink()
        if predecessor == "unproved-cleanup":
            state = json.loads(state_path.read_text())
            state["standalone_stop"]["cleanup"]["drain_complete"] = False
            state_path.write_text(json.dumps(state))
        second, successor_path = private_gateway("second", "replacement" if predecessor == "dead" else "normal")
        _reap(second)
        successor = json.loads(successor_path.read_text())
        assert successor["pid"] == second.pid and successor["pid"] != original["pid"]
        assert successor["running"] == "running" and successor["terminal"]
        assert successor["drained"] is (predecessor == "dead")
        assert successor["sidecar"] is (predecessor != "dead")
        assert not successor["scope_after_exit"]
        if predecessor == "dead":
            assert not successor["replacement_drained"]
    finally:
        if first.poll() is None:
            _reap(first, "\n")
