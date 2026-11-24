"""S0-4：把 3.14t 的分配追踪护栏前移到启动器。

PYTHONTRACEMALLOC / -X tracemalloc 在任何线程启动之前就打开追踪；GIL 关闭时多线程分配会死锁，
进程内护栏（background_resource_report）来不及拦截。这里钉住：
- 入口第一步停掉追踪，并在运行时清单里报告；
- 拉起 Gateway / 监护进程时剥离 PYTHONTRACEMALLOC；
- 仓内诊断脚本在 GIL 关闭时不启用追踪。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import sysconfig
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import runtime_manifest as manifest_module
from agent_py_agent.agent.gateway_parts import supervisor as gateway_supervisor
from agent_py_agent.cli import gateway_process
from agent_py_agent.cli import supervisor as cli_supervisor

TREE = Path(__file__).resolve().parents[2]
FREE_THREADED_BUILD = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
_PROBE = """
import json, os, sys, tracemalloc
from agent_py_agent.agent.common.runtime_manifest import refuse_free_threaded_tracemalloc, runtime_manifest
before = tracemalloc.is_tracing()
outcome = refuse_free_threaded_tracemalloc()
manifest = runtime_manifest()
print(json.dumps({"before": before, "outcome": outcome, "after": tracemalloc.is_tracing(),
                  "guard": manifest["python"]["tracemalloc_guard"], "warnings": manifest["warnings"],
                  "gil": manifest["python"]["gil_enabled"], "env": os.environ.get("PYTHONTRACEMALLOC")}))
"""


def _run_probe(gil: str | None):
    env = {key: value for key, value in os.environ.items() if key not in ("PYTHON_GIL", "PYTHONPATH")}
    env["PYTHONTRACEMALLOC"] = "1"
    if gil is not None:
        env["PYTHON_GIL"] = gil
    completed = subprocess.run([sys.executable, "-c", _PROBE], cwd=TREE, env=env, capture_output=True,
                               text=True, timeout=120, check=True)
    return json.loads(completed.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(not FREE_THREADED_BUILD, reason="需要 free-threaded 构建")
def test_free_threaded_entry_stops_startup_tracing_and_reports_it():
    row = _run_probe("0")
    assert row["gil"] is False and row["before"] is True
    assert row["outcome"] == "stopped_free_threaded" and row["after"] is False
    assert row["guard"] == "stopped_free_threaded"
    assert "tracemalloc_refused_free_threaded" in row["warnings"]
    # 子进程继承的环境里也没有追踪开关（Neon P2-5）。
    assert row["env"] is None


def test_gil_enabled_entry_keeps_the_callers_tracing():
    row = _run_probe("1" if FREE_THREADED_BUILD else None)
    assert row["gil"] is True and row["before"] is True
    assert row["outcome"] is None and row["after"] is True and row["guard"] is None
    assert "tracemalloc_refused_free_threaded" not in row["warnings"]
    assert row["env"] == "1"


@pytest.mark.parametrize("free_threaded, gil, stripped", [
    (True, None, True), (True, "0", True), (True, "1", False), (False, None, False)])
def test_child_environment_strip_follows_build_and_explicit_gil(monkeypatch, free_threaded, gil, stripped):
    monkeypatch.setattr(manifest_module.sysconfig, "get_config_var",
                        lambda name: 1 if name == "Py_GIL_DISABLED" and free_threaded else None)
    env = {"PYTHONTRACEMALLOC": "5", "KEEP": "1", **({"PYTHON_GIL": gil} if gil is not None else {})}
    result = manifest_module.strip_free_threaded_tracemalloc(env)
    assert ("PYTHONTRACEMALLOC" not in result) is stripped
    assert result["KEEP"] == "1" and env["PYTHONTRACEMALLOC"] == "5"


@pytest.fixture
def captured_popen(monkeypatch):
    calls = []

    def fake_popen(command, **kwargs):
        calls.append(kwargs["env"])
        return SimpleNamespace(pid=4242)

    monkeypatch.setenv("PYTHONTRACEMALLOC", "1")
    monkeypatch.delenv("PYTHON_GIL", raising=False)
    monkeypatch.setattr(manifest_module.sysconfig, "get_config_var",
                        lambda name: 1 if name == "Py_GIL_DISABLED" else None)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    return calls


def test_gateway_spawns_drop_startup_tracing(captured_popen, tmp_path):
    paths = SimpleNamespace(log=tmp_path / "gateway.log", root=tmp_path)
    gateway_process._spawn_gateway_process(paths, ["python", "-m", "agent_py_agent"], cwd=tmp_path)
    supervisor = SimpleNamespace(_paths=SimpleNamespace(root=tmp_path, log=tmp_path / "supervisor-gw.log"),
                                 config_path=str(tmp_path / "config" / "agent.yaml"),
                                 _agent=SimpleNamespace(home_paths=SimpleNamespace(root=tmp_path)))
    gateway_supervisor._spawn_gateway_process(supervisor, ["python"], 0, True)
    cli_supervisor._spawn_daemon(["python"], tmp_path / "supervisor.log")
    assert len(captured_popen) == 3
    assert all("PYTHONTRACEMALLOC" not in env for env in captured_popen)
    assert all("MY_AGENT_DAEMON_LOG_PATH" in env for env in captured_popen)


def test_probe_script_skips_tracing_when_gil_is_off(monkeypatch):
    sys.path.insert(0, str(TREE))
    try:
        from scripts import performance_review_probe as probe
    finally:
        sys.path.remove(str(TREE))
    started = []
    monkeypatch.setattr(probe.sys, "_is_gil_enabled", lambda: False, raising=False)
    monkeypatch.setattr(probe.tracemalloc, "start", lambda *a: started.append(a))
    result = probe.measure_call(lambda: None, iterations=2, warmup=0)
    assert started == [] and result["max_python_peak_bytes"] is None
    assert all(sample["python_peak_bytes"] is None for sample in result["samples"])
