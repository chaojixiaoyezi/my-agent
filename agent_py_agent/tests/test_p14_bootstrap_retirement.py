"""真实启动入口与规范上一代证据的隔离组合回归。"""
from __future__ import annotations

import os
import subprocess
import sys
from argparse import Namespace
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts import io
from agent_py_agent.agent.gateway_parts.daemon_metadata import (
    build_process_identity,
    process_identity_is_live,
)
from agent_py_agent.agent.gateway_parts.recovery import terminalize_gateway_request_file
from agent_py_agent.agent.gateway_parts.standalone_stop import STANDALONE_STOP_SCHEMA
from agent_py_agent.agent.tooling.process_session_store import ProcessSessionStore
from agent_py_agent.cli import gateway_process
from agent_py_agent.cli.common import cold_gateway_paths, frozen_gateway_arguments


def _predecessor_stop(paths, identity, *, drained=True):
    # 观察的进程身份是真实的。旧进程的软件停止字段由夹具填入精确的原合同，
    # 让四种启动场景不依赖为每一项测试都重新导入整个 Gateway。
    fact = {
        "schema_version": STANDALONE_STOP_SCHEMA, "root": str(paths.root),
        "started_at": 1.0, "status": "stopped", "termination_kind": "planned_stop",
        "process_identity": identity, "blockers": [],
        "cleanup": {"drain_complete": drained, "alive_threads": [], "surviving_background_sessions": 0},
        "sources": {"digest": "0" * 64, "open_model_calls": 0},
    }
    io.write_json_file_atomic(paths.state, {
        "standalone_stop": fact, "started_at": fact["started_at"], "status": "stopped",
        "termination_kind": "planned_stop", "process_identity": identity, "pid": identity["pid"],
        "worker_count": 0, "exit_code": 0,
    })


@pytest.mark.skipif(os.name == "nt", reason="实际 inode 替换验证使用 POSIX 文件锁")
@pytest.mark.parametrize("predecessor", ["fresh", "dead", "live", "lost-state", "unproved-cleanup"])
def test_standalone_bootstrap_retirement_uses_original_stop_evidence(tmp_path, monkeypatch, predecessor):
    home = tmp_path / "agent-home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = tmp_path / "config.yaml"
    config.write_text(
        f'my_agent_home: "{home}"\ngateway_workspace: private-gateway\n'
        "gateway_port: 0\nmodel_backend: echo\ngateway_stop_timeout: 100\n",
        encoding="utf-8",
    )
    # 这里核对停机证据写得对不对，不核对停机快慢：慢机器上停机的几秒预算会先用完，证据只能记成"没核清"。
    monkeypatch.setattr(gateway_process, "STOP_BUDGET_SECONDS", 100.0)
    monkeypatch.setattr(gateway_process, "SHUTDOWN_WAIT_SECONDS", 100.0)
    count = ProcessSessionStore.bounded_active_count
    monkeypatch.setattr(ProcessSessionStore, "bounded_active_count",
                        lambda self, *, max_entries, max_ms: count(self, max_entries=max_entries, max_ms=100_000.0))
    monkeypatch.setenv("MY_AGENT_HOME", str(home))
    monkeypatch.delenv("MY_AGENT_DAEMON_LOG_PATH", raising=False)
    monkeypatch.setattr(sys, "path", list(sys.path))
    from agent_py_agent.cli.gateway_host_guard import HOSTING_GATEWAY_PID_ENV

    monkeypatch.setenv(HOSTING_GATEWAY_PID_ENV, str(os.getpid()))
    args = Namespace(config=config, workspace_root=str(workspace))
    paths = cold_gateway_paths(frozen_gateway_arguments(args))
    child = None
    observed = {}

    def observe_service(context, **_):
        assert context.paths == paths
        assert io.read_json_file(paths.state)["status"] == "running"
        observed["drained"] = io.gateway_lock_writers_drained(paths)
        if predecessor == "dead":
            lock = paths.root / "coordinator.lock"
            original = lock.with_name("fixture-original-coordinator.lock")
            lock.replace(original)
            try:
                lock.touch(mode=0o600)
                assert not io.gateway_lock_writers_drained(paths)
            finally:
                lock.unlink()
                original.replace(lock)
            assert io.gateway_lock_writers_drained(paths)

        request_id = "bootstrap-proof-turn"
        source = paths.processing / (request_id + ".json")
        transition = io._turn_transition_path(paths, request_id)
        if predecessor != "fresh":
            transition.parent.mkdir(parents=True, exist_ok=True)
            transition.with_name(transition.name + ".lock").touch(mode=0o600)
        io.write_json_file_atomic(source, {"id": request_id, "kind": "ask", "status": "processing", "turn_phase": "open"})
        terminalize_gateway_request_file(
            paths, source, paths.done, request_id,
            terminal_response={"id": request_id, "status": "done", "ok": True},
        )
        observed["sidecar"] = transition.with_name(transition.name + ".lock").exists()
        assert io.gateway_record_exists(paths.terminal / source.name)
        stop = gateway_process._write_gateway_stop_request(
            paths, reason="isolated Phase 1.4 bootstrap proof", target_pid=os.getpid(),
        )
        assert stop is not None
        return {"summary": "isolated bootstrap proof", "stop_request": stop}

    monkeypatch.setattr(gateway_process, "_run_gateway_service_loop", observe_service)
    try:
        if predecessor != "fresh":
            child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
            identity = build_process_identity(child.pid)
            assert process_identity_is_live(identity) is True
            _predecessor_stop(paths, identity, drained=predecessor != "unproved-cleanup")
            if predecessor != "live":
                child.communicate(timeout=10)
                assert child.returncode == 0
                assert process_identity_is_live(identity) is False
            if predecessor == "lost-state":
                paths.state.unlink()
        assert gateway_process.cmd_gateway_run(args) == 0
        assert observed == {"drained": predecessor == "dead", "sidecar": predecessor not in {"fresh", "dead"}}
        assert not io.gateway_lock_writers_drained(paths)
        stop = io.read_json_file(paths.state)["standalone_stop"]
        assert stop["process_identity"]["pid"] == os.getpid()
        assert stop["cleanup"]["drain_complete"] is True
        assert stop["blockers"] == []
    finally:
        if child is not None and child.poll() is None:
            try:
                child.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)


def test_committed_turn_waits_for_brief_segment_index_writer_and_fails_closed_on_timeout(tmp_path, monkeypatch):
    import threading
    import time

    from agent_py_agent.agent.gateway_parts import runtime_file_retention
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    paths = gateway_paths_from_root(tmp_path / "gw")
    paths.root.mkdir(parents=True, exist_ok=True)
    with runtime_file_retention._segment_index(paths, write=True):
        pass

    locked, release = threading.Event(), threading.Event()

    def hold_write_lock():
        import sqlite3

        from agent_py_agent.agent.user_space import kept_files

        kept_files.close_connections(paths.root, scope="gateway")
        conn = sqlite3.connect(kept_files.db_path_for_root(paths.root, "gateway"), isolation_level=None)
        try:
            conn.execute("PRAGMA locking_mode=EXCLUSIVE")
            conn.execute("BEGIN EXCLUSIVE")
            locked.set()
            try:
                release.wait(5)
            finally:
                conn.execute("ROLLBACK")
        finally:
            conn.close()

    # 短暂写锁：_committed_turn 应有界等待并在锁释放后正常返回 None，不误抛覆盖不可用。
    holder = threading.Thread(target=hold_write_lock, daemon=True)
    holder.start()
    try:
        assert locked.wait(5)
        timer = threading.Timer(0.15, release.set)
        timer.start()
        try:
            assert io._committed_turn(paths, "brief-lock-turn") is None
        finally:
            timer.cancel()
    finally:
        release.set()
        holder.join(timeout=5)

    # 超出有界等待时仍须 fail-closed 抛出 gateway_turn_terminal_coverage_unavailable。
    locked.clear()
    release.clear()
    holder = threading.Thread(target=hold_write_lock, daemon=True)
    holder.start()
    try:
        assert locked.wait(5)
        monkeypatch.setattr(io, "_committed_turn_archive_wait_deadline", lambda: time.monotonic() + 0.05)
        with pytest.raises(BlockingIOError, match="gateway_turn_terminal_coverage_unavailable"):
            io._committed_turn(paths, "stuck-lock-turn")
    finally:
        release.set()
        holder.join(timeout=5)
