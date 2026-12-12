"""用同一套真实文件验证 Gateway 就绪代次与父子发表顺序。"""
from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.build_identity import get_build_identity
from agent_py_agent.agent.gateway_parts import daemon_control, daemon_metadata, status_rendering
from agent_py_agent.agent.gateway_parts.status_rendering import gateway_readiness
from agent_py_agent.agent.gateway_parts.supervisor import GatewaySupervisor
from agent_py_agent.cli import gateway_process, gateway_restart_handover
from agent_py_agent.cli.chat_parts import tui_preflight
from agent_py_agent.cli.models import GatewayThreadsRequest
from agent_py_agent.tests.test_gateway_readiness_generation import _readiness_paths, _stub_agent


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


@pytest.fixture
def birth(tmp_path, monkeypatch):
    paths = _readiness_paths(tmp_path)
    paths.root.mkdir()
    # 沙箱不提供 macOS 的 ps 出生信息，固定同源系统观测，其余验证走真实读取器。
    def observe(pid, _recorded=None):
        return 11001 if pid == os.getpid() else None

    for module in (daemon_metadata, daemon_control, status_rendering):
        monkeypatch.setattr(module, "_process_start_observation", observe)
    identity = daemon_metadata.build_process_identity()
    assert daemon_metadata.complete_process_identity(identity) == identity
    started_at = time.time() - 4
    monkeypatch.setattr(daemon_metadata, "_utc_now_iso", lambda: _iso(started_at + 3))
    return paths, identity, started_at


def _publish(paths, identity, started_at, *, status="running", request_id=None):
    payload = {"pid": identity["pid"], "status": status, "process_identity": identity,
               "started_at": started_at}
    if request_id is not None:
        payload["restart_request_id"] = request_id
    daemon_control._write_json_file(paths.state, payload)
    return payload


@pytest.mark.parametrize("canonical_started_at", [False, True])
def test_default_tui_attaches_despite_three_second_pid_publication_delay(birth, canonical_started_at):
    paths, identity, started_at = birth
    daemon_control.write_pid_record(paths.pid, process_identity=identity,
                                   started_at=started_at if canonical_started_at else None)
    _publish(paths, identity, started_at)
    assert json.loads(paths.pid.read_bytes())["updated_at"] == _iso(started_at + 3)

    observed = tui_preflight.wait_for_gateway_readiness(paths, timeout=0)
    assert observed.ready
    assert gateway_readiness(paths).ready_observation["generation"] == identity


def test_predecessor_failure_and_reused_pid_are_excluded_before_status_selection(birth):
    paths, identity, started_at = birth
    daemon_control.write_pid_record(paths.pid, process_identity=identity, started_at=started_at)
    predecessor = {**identity, "start_time": 99001}
    _publish(paths, predecessor, started_at + 3, status="failed")
    daemon_control._write_json_file(paths.heartbeat, {
        "pid": identity["pid"], "process_identity": predecessor, "started_at": started_at + 3,
        "status": "running",
    })
    assert not gateway_readiness(paths).ready
    _publish(paths, identity, started_at)
    assert gateway_readiness(paths).ready

    # 让上代 PID 记录指向同一号码，默认读端不得把编号相同当作进程存活。
    daemon_control._write_json_file(paths.pid, {**predecessor, "kind": "my-agent-gateway"})
    assert not gateway_readiness(paths).ready
    assert json.loads(paths.pid.read_bytes())["start_time"] == 99001


def test_identity_less_legacy_record_retains_timestamp_fallback(birth):
    paths, identity, started_at = birth
    daemon_control._write_json_file(paths.pid, {
        "pid": identity["pid"], "start_time": identity["start_time"], "updated_at": _iso(started_at + 3),
    })
    legacy = {"pid": identity["pid"], "status": "running"}
    daemon_control._write_json_file(paths.state, {**legacy, "started_at": started_at})
    assert not gateway_readiness(paths).ready
    daemon_control._write_json_file(paths.state, {**legacy, "started_at": started_at + 3})
    assert gateway_readiness(paths).ready
    daemon_control._write_json_file(paths.state, legacy)
    assert gateway_readiness(paths).ready


def test_real_setup_stamps_birth_before_slow_recovery_and_publishes_same_build(birth, tmp_path, monkeypatch):
    paths, identity, started_at = birth
    clock = [started_at]
    monkeypatch.setattr(daemon_metadata, "_utc_now_iso", lambda: _iso(clock[0]))
    agent = _stub_agent(tmp_path)
    agent.config.gateway_request_max_attempts = 2
    agent.config.gateway_processing_timeout_seconds = 30
    context = SimpleNamespace(paths=paths, agent=agent, process_identity=identity,
                              process_started_at=started_at,
                              config_path=tmp_path / "config.yaml", log_start_offset_bytes=0)

    def recover(paths_arg, scan, recovery_context, **kwargs):
        assert paths_arg is paths
        assert recovery_context.startup and not paths.pid.exists()
        clock[0] += 3
        return SimpleNamespace(summary={"requeued": 1, "failed": 0}, load_errors=[])

    monkeypatch.setattr(gateway_process, "recover_gateway_processing_slice", recover)
    monkeypatch.setattr(gateway_process, "_recover_gateway_stale_attempts",
                        lambda _: {"count": 0, "error": "", "unidentified": []})
    assert gateway_process._cmd_gateway_run_setup(agent, paths, context=context, restart_marker=None) == (1, os.getpid())
    assert not gateway_readiness(paths).ready
    record = json.loads(paths.pid.read_bytes())
    assert record["updated_at"] == _iso(started_at + 3)
    assert record["started_at"] == started_at
    assert daemon_metadata.complete_process_identity(record) == identity
    state = gateway_process._build_run_state(GatewayThreadsRequest(context, 1, 0, 0), os.getpid())
    assert state["build_identity"] == get_build_identity()
    assert gateway_process._commit_gateway_state(paths, state, context=context)
    assert tui_preflight.wait_for_gateway_readiness(paths, timeout=0).ready


def test_planned_handover_commits_only_expected_request_and_birth(birth, tmp_path, monkeypatch):
    paths, identity, started_at = birth
    daemon_control.write_pid_record(paths.pid, process_identity=identity, started_at=started_at)
    _publish(paths, identity, started_at, request_id="restart-1")
    notifications = []

    def append(marker, **_kwargs):
        notifications.append(marker["request_id"])
        return {"notification_results": []}

    monkeypatch.setattr(gateway_restart_handover, "append_restart_continuations", append)
    monkeypatch.setattr(gateway_restart_handover, "live_restart_capacity", lambda *_: {})
    agent = _stub_agent(tmp_path)
    for wrong_request, wrong_birth in [
        ("restart-2", identity),
        ("restart-1", {**identity, "start_time": 99001}),
    ]:
        gateway_restart_handover.announce_restart_completed(
            agent, {"request_id": wrong_request}, requeued=0, paths=paths, expected_generation=wrong_birth,
        )
        assert notifications == []
    receipt = gateway_restart_handover.announce_restart_completed(
        agent, {"request_id": "restart-1"}, requeued=0, paths=paths, expected_generation=identity,
    )
    assert receipt["ready_observation"]["generation"] == identity
    assert notifications == ["restart-1"]


def test_supervisor_health_respects_authoritative_failure_at_delayed_publication(birth, tmp_path):
    paths, identity, started_at = birth
    daemon_control.write_pid_record(paths.pid, process_identity=identity, started_at=started_at)
    state = _publish(paths, identity, started_at)
    heartbeat = {
        **state, "updated_at": time.time(), "dispatcher_alive": True, "dispatcher_state": "running",
    }
    daemon_control._write_json_file(paths.heartbeat, heartbeat)
    config_path = str(tmp_path / "config.yaml")
    supervisor = GatewaySupervisor(config_path, agent=SimpleNamespace(
        config=SimpleNamespace(config_path=config_path),
    ))
    supervisor._paths = paths
    assert supervisor._is_gateway_healthy(quiet_unconfirmed=True)
    daemon_control._write_json_file(paths.heartbeat, {
        **heartbeat, "process_identity": {**identity, "start_time": 99001},
    })
    assert not supervisor._is_gateway_healthy(quiet_unconfirmed=True)
    daemon_control._write_json_file(paths.heartbeat, heartbeat)

    _publish(paths, identity, started_at, status="failed")
    assert gateway_readiness(paths).status == "failed"
    assert not supervisor._is_gateway_healthy(quiet_unconfirmed=True)


@pytest.mark.parametrize("parent_first", [False, True])
def test_parent_seed_never_overwrites_canonical_child(birth, parent_first):
    paths, identity, started_at = birth

    def parent_seed():
        gateway_process._write_gateway_start_files(
            paths, pid=identity["pid"], command=["python", "-m", "agent_py_agent"], spawned_at=started_at,
        )

    if parent_first:
        parent_seed()
        provisional = json.loads(paths.pid.read_bytes())
        assert provisional["spawned_at"] == started_at
        assert "started_at" not in provisional
    daemon_control.write_pid_record(paths.pid, process_identity=identity, started_at=started_at)
    canonical = paths.pid.read_bytes()
    parent_seed()
    assert paths.pid.read_bytes() == canonical
    assert json.loads(canonical)["started_at"] == started_at


def test_parent_waits_at_pid_writer_gate_while_child_publishes(birth, monkeypatch):
    paths, identity, started_at = birth
    parent_entered = threading.Event()
    child_published = threading.Event()
    flock = daemon_control._flocked_sidecar

    @contextmanager
    def gate(path):
        if threading.current_thread() is not threading.main_thread() and path == paths.pid:
            parent_entered.set()
            assert child_published.wait(5)
        with flock(path):
            yield

    monkeypatch.setattr(daemon_control, "_flocked_sidecar", gate)
    with ThreadPoolExecutor(max_workers=1) as pool:
        parent = pool.submit(gateway_process._write_gateway_start_files, paths,
                             pid=identity["pid"], command=["parent"], spawned_at=started_at)
        try:
            assert parent_entered.wait(5)
            daemon_control.write_pid_record(paths.pid, process_identity=identity, started_at=started_at)
            child_bytes = paths.pid.read_bytes()
        finally:
            child_published.set()
        parent.result(timeout=5)
    assert paths.pid.read_bytes() == child_bytes


def test_snapshot_reader_rejects_malformed_pid_or_unproven_birth(birth):
    paths, identity, started_at = birth
    daemon_control.write_pid_record(paths.pid, process_identity=identity, started_at=started_at)
    pid_record = json.loads(paths.pid.read_bytes())
    observation = daemon_control.check_running_pid_record(pid_record)
    current = _publish(paths, identity, started_at)
    for bad in (
        {**current, "pid": float(identity["pid"])},
        {**current, "pid": str(identity["pid"])},
        {**current, "process_identity": {**identity, "pid": float(identity["pid"])}},
        {**current, "process_identity": {**identity, "start_time": None}},
    ):
        snapshot = status_rendering.gateway_snapshot_readiness(
            pid_record, bad, {}, pid_observation=observation,
        )
        assert snapshot.process_alive and not snapshot.ready
        assert snapshot.source == ""
    assert status_rendering.gateway_snapshot_readiness(
        pid_record, current, {}, pid_observation=observation,
    ).ready


def test_heartbeat_never_inherits_same_pid_older_birth(birth, tmp_path):
    from agent_py_agent.cli.gateway_loops import _write_gateway_heartbeat

    paths, identity, started_at = birth
    old = {**identity, "start_time": 99001}
    payload = _publish(paths, old, started_at + 3)
    daemon_control._write_json_file(paths.heartbeat, payload)
    _write_gateway_heartbeat(paths, _stub_agent(tmp_path), status="starting", pid=identity["pid"])
    heartbeat = json.loads(paths.heartbeat.read_bytes())
    assert heartbeat["process_identity"] == identity
    assert heartbeat["started_at"] == 0.0


def test_delayed_pid_cleanup_cannot_remove_successor_file(birth, monkeypatch):
    paths, identity, started_at = birth
    daemon_control.write_pid_record(paths.pid, process_identity=identity, started_at=started_at)
    cleanup_entered = threading.Event()
    successor_published = threading.Event()
    flock = daemon_control._flocked_sidecar

    @contextmanager
    def delay_cleanup(path):
        # 写入和清理共用同一入口，只暂停后台的旧代清理。
        if threading.current_thread() is not threading.main_thread():
            cleanup_entered.set()
            assert successor_published.wait(5)
        with flock(path):
            yield

    monkeypatch.setattr(daemon_control, "_flocked_sidecar", delay_cleanup)
    successor = {**identity, "start_time": 99001}
    with ThreadPoolExecutor(max_workers=1) as pool:
        cleanup = pool.submit(daemon_control.remove_pid_file_if_owned, paths.pid)
        try:
            assert cleanup_entered.wait(5)
            daemon_control.write_pid_record(paths.pid, process_identity=successor, started_at=started_at + 1)
            after = paths.pid.read_bytes()
        finally:
            successor_published.set()
        cleanup.result(timeout=5)
    assert paths.pid.read_bytes() == after
    # 迟到的旧调用首次读取已换代的同号 PID 时，同样不得删除。
    daemon_control.remove_pid_file_if_owned(paths.pid)
    assert paths.pid.read_bytes() == after


def test_delayed_terminal_heartbeat_preserves_successor_in_writer_lock(birth, monkeypatch):
    from agent_py_agent.agent.gateway_parts import io
    from agent_py_agent.cli import gateway_loops

    paths, identity, started_at = birth
    running = {"status": "running", "pid": identity["pid"], "process_identity": identity,
               "started_at": started_at}
    terminal = {**running, "status": "stopped"}
    gateway_loops._commit_gateway_heartbeat(paths, running)
    gateway_loops._commit_gateway_heartbeat(paths, terminal)
    assert json.loads(paths.heartbeat.read_bytes()) == terminal

    cleanup_entered = threading.Event()
    successor_published = threading.Event()
    locked = io._locked_json_path

    @contextmanager
    def delay_cleanup(path, **options):
        if path == paths.heartbeat and threading.current_thread() is not threading.main_thread():
            cleanup_entered.set()
            assert successor_published.wait(5)
        with locked(path, **options):
            yield

    monkeypatch.setattr(io, "_locked_json_path", delay_cleanup)
    successor = {**running, "process_identity": {**identity, "start_time": 99001},
                 "started_at": started_at + 1}
    with ThreadPoolExecutor(max_workers=1) as pool:
        cleanup = pool.submit(gateway_loops._commit_gateway_heartbeat, paths, terminal)
        try:
            assert cleanup_entered.wait(5)
            gateway_loops._commit_gateway_heartbeat(paths, successor)
            after = paths.heartbeat.read_bytes()
        finally:
            successor_published.set()
        cleanup.result(timeout=5)
    assert paths.heartbeat.read_bytes() == after
    assert json.loads(after) == successor


def test_default_constructor_still_initializes(tmp_path):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    agent = SimpleAgent(AgentConfig(my_agent_home=str(tmp_path / "home"), model_backend="echo"), tmp_path / "repo")
    assert agent.home_paths.owner_id == "local/main"
    assert (agent.home_paths.global_index_dir / "scheduler_due.sqlite3").is_file()
    assert agent.local_store.get_record("absent") is None


def test_gateway_owner_pool_keeps_owner_stores_separate(tmp_path):
    from agent_py_agent.agent.owner_scoped_pool import OwnerScopedAgentPool
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home

    home = tmp_path / "home"
    pool = OwnerScopedAgentPool(AgentConfig(my_agent_home=str(home), model_backend="echo"), tmp_path / "repo")
    first_owner = OwnerIdentity.provider_user("test", "first")
    other_owner = OwnerIdentity.provider_user("test", "other")
    assert pool.peek(first_owner) is None
    assert not resolve_owner_home(home, first_owner).home_dir.exists()
    first, other = pool.get(first_owner), pool.get(other_owner)
    assert pool.peek(first_owner) is first and pool.get(first_owner) is first
    with pool.pin(first):
        assert first in pool.hard_agents()
    row = first.local_store.upsert_record(source_type="test", source_id="one", title="private", content="only first")
    assert first.local_store.get_record(row.id).content == "only first"
    assert other.local_store.get_record(row.id) is None
    assert first.home_paths.owner_home_dir != other.home_paths.owner_home_dir
