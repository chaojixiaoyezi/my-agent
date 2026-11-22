"""RF-W6：`my-agent gateway status` 走轻量模块，不加载 Gateway 服务端栈；输出与原处理器逐字节一致。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from argparse import Namespace
from pathlib import Path

import pytest

import agent_py_agent
from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.cli.common import make_agent, make_lightweight_cli_agent_context

_FORBIDDEN = ("agent_py_agent.cli.gateway_process", "agent_py_agent.cli.gateway_loops",
              "agent_py_agent.agent.auth.middleware", "agent_py_agent.agent.gateway_parts.http_service",
              "agent_py_agent.cli.gateway_restart_handover")
_MARKER = "RF_W6_LOADED_MODULES="
_PROBE = (
    "import json, sys\n"
    "from agent_py_agent.__main__ import main\n"
    "code = main(['--config', sys.argv[1], 'gateway', 'status'])\n"
    f"print({_MARKER!r} + json.dumps({{'forbidden': [name for name in {list(_FORBIDDEN)!r} if name in sys.modules],\n"
    "    'light': 'agent_py_agent.cli.gateway_status_command' in sys.modules}))\n"
    "raise SystemExit(code)\n"
)


def _args(config):
    return Namespace(config=str(config), workspace_root="")


@pytest.fixture
def status_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("MY_AGENT_HOME", str(home))
    monkeypatch.delenv("MY_AGENT_RUNTIME_CONFIG", raising=False)
    monkeypatch.delenv("MY_AGENT_RUNTIME_CONFIG_LAYERS", raising=False)
    config = tmp_path / "status.yaml"
    config.write_text("model_backend: echo\nenable_plugins: false\nenable_subagents: false\n", encoding="utf-8")
    paths = gateway_paths(make_lightweight_cli_agent_context(_args(config), factory=make_agent))
    paths.root.mkdir(parents=True, exist_ok=True)
    return config, home, paths


def _write_fixture(paths, kind):
    if kind == "stopped":
        return
    identity = build_process_identity()  # 本测试进程：子进程查询时它仍存活
    started = time.time()
    if kind == "running":
        paths.pid.write_text(json.dumps({**identity, "started_at": started}), encoding="utf-8")
    paths.state.write_text(json.dumps({
        "pid": identity["pid"], "process_identity": identity, "started_at": started,
        "status": "running", "worker_count": 2, "c_run_id": "rf-w6",
    }), encoding="utf-8")


def _legacy_status_output(args, capsys) -> str:
    """279a7b9 原 gateway_process.cmd_gateway_status 的冻结副本（对照），返回其标准输出。"""
    from agent_py_agent.cli.local_status_snapshot import (
        read_gateway_status_counts,
        read_gateway_status_snapshot,
    )

    def status_for_display(running, state):
        status = str(state.get("status") or "unknown")
        return "stale-running" if not running and status == "running" else status

    def detail_for_display(running, state):
        detail = dict(state)
        if not running and detail.get("status") == "running":
            detail["stale_state"] = True
            detail["stale_state_reason"] = "gateway_generation_not_observed"
        return detail

    capsys.readouterr()
    args._defer_mcp_connect = True
    agent = make_lightweight_cli_agent_context(args, factory=make_agent)
    paths = gateway_paths(agent)
    snapshot = read_gateway_status_snapshot(paths)
    pid = snapshot.running.pid
    stopped = pid is None and "gateway_pid" not in snapshot.coverage
    state = snapshot.raw_state if stopped else snapshot.state
    heartbeat = snapshot.raw_heartbeat if stopped else snapshot.heartbeat
    state_status = status_for_display(not stopped, state) if state else snapshot.phase
    observed_pid = pid if pid is not None else snapshot.record.get("pid", "none")
    status = "stopped" if stopped else snapshot.phase
    print(f"gateway status={status} pid={observed_pid} state={state_status}")
    print(f"  workspace={paths.root}")
    configured = getattr(agent.config, "gateway_worker_process_count", None)
    current_state = snapshot.state if pid is not None else {}
    observed = current_state.get("worker_count", 0 if current_state and "c_run_id" not in current_state else None)
    print("  拓扑=" + json.dumps({
        "configured_worker_process_count": configured if type(configured) is int and configured >= 0 else None,
        "observed_state_worker_count": observed if type(observed) is int and observed >= 0 else None,
    }, ensure_ascii=False))
    if snapshot.state_error:
        print("  state_load_error=" + json.dumps(snapshot.state_error, ensure_ascii=False, sort_keys=True))
    http_port = getattr(agent.config, "gateway_port", 0)
    if http_port > 0:
        print(f"  http_port={http_port}")
    if pid is not None:
        counts, _ = read_gateway_status_counts(paths, snapshot.coverage, active_only=True)
        print(f"  inbox={counts['pending'] if counts['pending'] is not None else 'unknown'} "
              f"processing={counts['processing'] if counts['processing'] is not None else 'unknown'}")
        print(f"  pid_file={paths.pid}")
        print(f"  state_file={paths.state}")
    if state:
        print(f"  status_detail={json.dumps(detail_for_display(not stopped, state), ensure_ascii=False)}")
    if heartbeat:
        print(f"  last_heartbeat={heartbeat.get('updated_at', 'none')}")
        print(f"  last_status={status_for_display(not stopped, heartbeat)}")
    if snapshot.heartbeat_error:
        print("  heartbeat_load_error=" + json.dumps(snapshot.heartbeat_error, ensure_ascii=False, sort_keys=True))
    if snapshot.coverage:
        print("  coverage=" + json.dumps(snapshot.coverage, ensure_ascii=False, sort_keys=True))
    return capsys.readouterr().out


def _run_cli_status(config, home, tmp_path):
    root = Path(agent_py_agent.__file__).resolve().parent.parent
    user_home = tmp_path / "user-home"
    user_home.mkdir(exist_ok=True)
    env = {key: value for key, value in os.environ.items()
           if key not in {"MY_AGENT_RUNTIME_CONFIG", "MY_AGENT_RUNTIME_CONFIG_LAYERS"}}
    env.update(MY_AGENT_HOME=str(home), HOME=str(user_home),
               PYTHONPATH=os.pathsep.join(part for part in (str(root), os.environ.get("PYTHONPATH", "")) if part))
    return subprocess.run([sys.executable, "-X", "importtime", "-c", _PROBE, str(config)], env=env,
                          capture_output=True, text=True, timeout=120, check=False)


@pytest.mark.parametrize("kind", ["stopped", "running", "stale-running"])
def test_t61_cli_status_matches_legacy_output_without_server_modules(status_home, tmp_path, capsys, kind):
    config, home, paths = status_home
    _write_fixture(paths, kind)
    expected = _legacy_status_output(_args(config), capsys)
    done = _run_cli_status(config, home, tmp_path)
    assert done.returncode == 0, done.stderr[-4000:]
    *body, marker = done.stdout.splitlines(keepends=True)
    assert "".join(body) == expected
    assert marker.startswith(_MARKER) and json.loads(marker[len(_MARKER):]) == {"forbidden": [], "light": True}
    # importlib.import_module 载入的处理器模块本身不出现在 importtime 里；处理器内的普通 import 会出现，证明计时生效。
    assert "agent_py_agent.cli.local_status_snapshot" in done.stderr
    assert "agent_py_agent.cli.gateway_loops" not in done.stderr
    first = expected.splitlines()[0]
    if kind == "stopped":
        assert first == "gateway status=stopped pid=none state=stopped"
    elif kind == "running":
        assert f"pid={os.getpid()}" in first and "status_detail=" in expected and "stale_state" not in expected
    else:
        assert first.endswith("state=stale-running") and '"stale_state": true' in expected


def test_t62_gateway_process_keeps_status_names_and_honors_its_own_bindings(status_home, monkeypatch, capsys):
    from agent_py_agent.cli import gateway_process, gateway_status_command
    from agent_py_agent.cli.gateway_process import (
        _gateway_state_detail_for_display,
        _gateway_state_status_for_display,
        cmd_gateway_status,
    )

    assert _gateway_state_status_for_display is gateway_status_command._gateway_state_status_for_display
    assert _gateway_state_detail_for_display is gateway_status_command._gateway_state_detail_for_display
    assert "cmd_gateway_status" in gateway_process.__all__
    config, _home, paths = status_home
    _write_fixture(paths, "stale-running")
    assert gateway_status_command.cmd_gateway_status(_args(config)) == 0
    light = capsys.readouterr().out
    seen = []

    def observed_paths(agent):
        seen.append(agent)
        return paths

    monkeypatch.setattr(gateway_process, "gateway_paths", observed_paths)
    assert cmd_gateway_status(_args(config)) == 0
    assert capsys.readouterr().out == light and len(seen) == 1
