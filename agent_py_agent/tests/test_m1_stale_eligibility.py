"""残留结清只能改变已结束的同一代，不能拿上次巡视的状态结清下一代。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.agent_core.orchestration.dispatch.capability_auto_sweep import (
    orphan_supervision_idle,
)
from agent_py_agent.agent.agent_core.runner.session_pool import (
    RunnerSessionPoolLease,
    _new_runner_session,
)
from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts import stop_convergence as stop
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.subagents.services.lifecycle_runner_attempts import (
    advance_stale_eligibility,
)
from agent_py_agent.agent.subagents.services.persistence.locator_hygiene import (
    projection_runtime_facts,
)
from agent_py_agent.agent.subagents.services.persistence.projections import (
    repair_terminal_projection,
)
from agent_py_agent.agent.tooling.process_registry import (
    capture_process_birth_token,
    observed_process_identity_gone,
)
from agent_py_agent.agent.tooling.process_session_cleanup import stop_process_session
from agent_py_agent.agent.tooling.process_session_store import (
    ProcessSessionStore,
    process_session_store_root,
)
from agent_py_agent.cli.gateway_loops import _GatewayOrphanReconciler
from agent_py_agent.tests.test_process_session_active_history_split import _record
from agent_py_agent.tests.test_r3_stop_runner_proofs import _queued_child
from agent_py_agent.tests.test_s1_stop_obligation_self_heal import _Clock
from agent_py_agent.tests.test_stop_convergence_state_machine import (
    _obligations,
    _receipt_path,
    _stop,
)
from agent_py_agent.tests.test_subagent_continue_zombie_recovery import _agent, _index_active


@pytest.fixture(params=("feishu_user", "local_main"))
def owner(tmp_path, request):
    return _agent(tmp_path, request.param)


def _probe(home):
    return discovery.owner_needs_orphan_probe(home, deadline=time.monotonic() + 10)


def _sweep(agent):
    loop = object.__new__(_GatewayOrphanReconciler)
    return loop._sweep_and_check(agent, agent.home_paths.owner_id, probe=True)


def _family(agent, *, status="BLOCKED", blocked=True, close_parent=True):
    manager = agent.subagents
    repo = manager.runtime_db
    root = repo.record_run_creation(owner_id=agent.home_paths.owner_id, goal="巡检",
                                    run_id="root", role="main")
    child = manager.create_run(goal="合成任务", parent_id="root", root_id="root", depth=1, role="worker")
    ref = child.attributes["runtime_authority"]
    assert root["task_run_id"] == ref["task_run_id"]
    repo.create_attempt(ref["agent_run_id"], reuse_pending=True)
    if blocked:
        assert repo.settle_agent_attempt(agent_run_id=ref["agent_run_id"], attempt_id=ref["attempt_id"],
                                         payload={"runtime_status": "blocked"})["settled"]
    manager.mutate(child.id, lambda current: setattr(current, "status", status))
    if close_parent:
        assert repo.settle_agent_run(agent_run_id=root["agent_run_id"], status="done",
                                     attempt_id=root["attempt_id"])["settled"]
    return manager.load(child.id), ref, root


def _projection(agent, run_id):
    return Path(agent.home_paths.owner_home_dir) / "agents" / run_id / "state.json"


def test_only_a_plain_never_initialized_secondary_is_absent(owner):
    home = Path(owner.home_paths.owner_home_dir)
    legacy = home / "data/runtime.db"
    legacy.parent.mkdir(exist_ok=True)
    legacy.touch()
    assert projection_runtime_facts(home, "run", {}) == ("", False)
    assert not _probe(home)
    read = discovery._RetirementRead(deadline=time.monotonic() + 10, home=home)
    assert discovery._runtime_retirement_present(home, read) is False
    assert discovery._read_discovery_task_authority(home, "synthetic-absent", time.monotonic() + 10) is True
    assert legacy.is_file() and not legacy.read_bytes()
    for content in (b"invalid", b"SQLite format 3\0" + bytes(100)):
        legacy.write_bytes(content)
        with pytest.raises((ValueError, sqlite3.Error)):
            projection_runtime_facts(home, "run", {})
        assert _probe(home)
    legacy.write_bytes(b"")
    Path(str(legacy) + "-journal").write_bytes(b"pending")
    assert _probe(home)


@pytest.mark.parametrize("status", ("BLOCKED", "PLANNING", "PENDING", "CANCELLED"))
def test_closed_parent_child_converges_once_and_leaves_eligibility(owner, status):
    manager = owner.subagents
    child, ref, _ = _family(owner, status=status)
    home = Path(owner.home_paths.owner_home_dir)
    assert _probe(home) and not orphan_supervision_idle(owner)
    outcome = _sweep(owner)
    assert manager.runtime_db.get_agent_run(ref["agent_run_id"])["status"] == "cancelled"
    current = manager.load(child.id)
    assert current.status == "CANCELLED" and _index_active(manager, child.id) == 0
    assert read_json_file(_projection(owner, child.id))["status"] == current.status
    assert outcome["orphan_idle"] and not _probe(home)
    _sweep(owner)
    assert manager.load(child.id).state_revision == current.state_revision


@pytest.mark.parametrize("evidence", ("attempt", "lease", "wake", "unknown", "generation", "pending", "session", "parent"))
def test_non_quiescent_or_changed_generation_cannot_be_cancelled(owner, evidence):
    manager = owner.subagents
    repo = manager.runtime_db
    child, ref, root = _family(owner, blocked=evidence not in {"lease", "attempt"}, close_parent=evidence != "parent")
    if evidence == "wake":
        repo.upsert_wake(root_task_id=root["task_id"], root_run_id="root", next_due_at=time.time() + 900)
    elif evidence == "session":
        session = _new_runner_session(RunnerSessionPoolLease(manager, child.id, attempt_id=ref["attempt_id"]))
        manager.mutate(child.id, lambda task: task.attributes.update(runner_session=session))
    elif evidence in {"lease", "unknown", "generation", "pending"}:
        with repo.transaction() as db:
            if evidence == "generation":
                db.execute("UPDATE agent_runs SET current_attempt_generation=current_attempt_generation+1 "
                           "WHERE agent_run_id=?", (ref["agent_run_id"],))
            else:
                db.execute("UPDATE agent_attempts SET status=?,ended_at=? WHERE attempt_id=?",
                           ("done" if evidence == "lease" else evidence, 1 if evidence == "lease" else 0,
                            ref["attempt_id"]))
    previous = manager.load(child.id)
    assert not _sweep(owner)["orphan_idle"]
    assert repo.get_agent_run(ref["agent_run_id"])["status"] == "created"
    assert manager.load(child.id).state_revision == previous.state_revision


@pytest.mark.parametrize("old_index", (False, True))
def test_terminal_canonical_repairs_remaining_projection_and_membership(owner, old_index):
    manager = owner.subagents
    child, ref, _ = _family(owner, status="RUNNING")
    path = _projection(owner, child.id)
    stale = path.read_bytes()
    assert manager.runtime_db.settle_agent_run(agent_run_id=ref["agent_run_id"], status="cancelled",
                                              attempt_id=ref["attempt_id"])["settled"]
    current = manager.mutate(child.id, lambda task: setattr(task, "status", "CANCELLED"))
    canonical = Path(current.attributes["canonical_state_ref"])
    original = canonical.read_bytes()
    if old_index:
        manager.persistence.run_index.upsert(child)
    path.write_bytes(stale)
    home = Path(owner.home_paths.owner_home_dir)
    assert _probe(home)
    assert _sweep(owner)["orphan_idle"]
    assert json.loads(path.read_text())["status"] == "CANCELLED"
    assert not _index_active(manager, child.id)
    assert canonical.read_bytes() == original
    assert not _probe(home)


@pytest.fixture
def stopped(owner, monkeypatch):
    monkeypatch.setattr(owner.config, "gateway_per_user_owner_scoping", False)
    monkeypatch.setattr(stop, "STOP_FIRST_CONVERGENCE_WAIT_SECONDS", 0.01)
    clock = _Clock()
    monkeypatch.setattr(stop, "time", clock)
    monkeypatch.setattr(operations, "time", clock)
    paths = gateway_paths(owner)
    ensure_gateway_folders(paths)
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=owner))
    server.start()
    try:
        yield (owner, paths, server), clock
    finally:
        server.stop()


def test_frozen_stopped_runner_exit_uses_birth_identity_after_late_window(stopped):
    gateway, clock = stopped
    agent, paths, _ = gateway
    manager = agent.subagents
    _, child = _queued_child(gateway)
    attempt = manager.lifecycle.prepare_runner_attempt(child.id).runner_active_attempt_id
    session = _new_runner_session(RunnerSessionPoolLease(manager, child.id, attempt_id=attempt, launch_id="frozen"))
    # 模拟另外一个网关进程内的 runner。管道 EOF 自行退出，不向进程发信号。
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as worker:
        token = capture_process_birth_token(worker.pid)
        assert token
        session.update(worker_pid=worker.pid, worker_birth_token=token, in_process=True, status="running")
        assert manager.save_runner_session(child.id, session, now=time.time())
        code, body = _stop(gateway, "close-frozen")
        assert code == 202
        op = body["operation_id"]
        agent.prepare_request_subagent_stop("request", reason="conversation_user_stop")
        path = _receipt_path(gateway, op)
        clock.now += stop.STOP_CONVERGENCE_DEADLINE_SECONDS + 3
        operations.drain_stop_obligations(agent, paths)
        assert read_json_file(path)["state"] == "physical_exit_unconfirmed"
        clock.now += 1800
        operations.drain_stop_obligations(agent, paths)
        assert read_json_file(path)["state"] == "physical_exit_unconfirmed"
        assert _obligations(gateway) == [op] and stop.next_stop_obligation_seconds(paths) > 0
        assert manager.load(child.id).attributes["runner_session"]["ended_at"] == 0
        snapshot = path.read_bytes()
        operations.drain_stop_obligations(agent, paths)
        assert path.read_bytes() == snapshot
        stop.settle_stop_obligation(paths, op)  # 旧版本在晚窗结束时丢弃了车道登记。
        operations.prune_terminal_control_operations(paths, now=clock.now, retention_days=7)
        assert _obligations(gateway) == [op] and path.read_bytes() == snapshot
    clock.now += 60
    operations.drain_stop_obligations(agent, paths)
    assert read_json_file(path)["state"] == "completed" and not _obligations(gateway)
    saved = manager.load(child.id)
    assert saved.status == "CANCELLED"
    assert saved.attributes["runner_session"]["ended_at"] > 0
    assert saved.attributes["runner_session"]["worker_birth_token"] == token


def test_wake_committed_after_selection_keeps_original_generation(owner, monkeypatch):
    manager = owner.subagents
    repo = manager.runtime_db
    child, ref, root = _family(owner)
    original, arrivals = repo.settle_agent_run, []

    def before_commit(**kwargs):
        if kwargs.get("quiet_child"):
            repo.upsert_wake(root_task_id=root["task_id"], root_run_id="root", next_due_at=time.time() + 60)
            arrivals.append(kwargs["agent_run_id"])
        return original(**kwargs)

    monkeypatch.setattr(repo, "settle_agent_run", before_commit)
    assert not _sweep(owner)["orphan_idle"]
    assert arrivals == [ref["agent_run_id"]]
    assert repo.get_agent_run(ref["agent_run_id"])["status"] == "created"
    assert manager.load(child.id).state_revision == child.state_revision


def test_terminal_revision_cas_and_directory_continuation(owner):
    manager = owner.subagents
    child, ref, _ = _family(owner, status="RUNNING")
    path = _projection(owner, child.id)
    stale = path.read_bytes()
    assert manager.runtime_db.settle_agent_run(agent_run_id=ref["agent_run_id"], status="cancelled",
                                              attempt_id=ref["attempt_id"])["settled"]
    old = manager.mutate(child.id, lambda task: setattr(task, "status", "CANCELLED"))
    current = manager.mutate(child.id, lambda task: setattr(task, "updated_at", task.updated_at + 1))
    assert old.state_revision != current.state_revision
    path.write_bytes(stale)
    repair_terminal_projection(manager, old, lambda _: pytest.fail("old canonical snapshot cannot commit"))
    assert path.read_bytes() == stale
    for number in range(4):
        (path.parent.parent / f"old-{number}").mkdir()
    assert advance_stale_eligibility(owner, deadline=0, limit=1)
    assert path.read_bytes() == stale
    for page in range(32):
        if not advance_stale_eligibility(owner, deadline=time.monotonic() + 10, limit=1):
            break
    else:
        pytest.fail("bounded inventory did not drain")
    assert page >= 4 and read_json_file(path)["status"] == "CANCELLED"
    assert manager.load(child.id).state_revision == current.state_revision


def test_managed_stop_observes_only_exact_exited_instances(owner):
    home = str(owner.home_paths.owner_home_dir)
    store = ProcessSessionStore(process_session_store_root(home, home))
    args = [sys.executable, "-c", "import sys; sys.stdin.read()"]
    manifest = {"thread_ids": ["thread-a"]}
    with subprocess.Popen(args, stdin=subprocess.PIPE) as host, subprocess.Popen(args, stdin=subprocess.PIPE) as child:
        record = _record(status="unknown", stop_requested=True, handoff_confirmed=True,
                         launcher_pid=os.getpid(), launcher_birth_token=capture_process_birth_token(os.getpid()),
                         pid=host.pid, pid_birth_token=capture_process_birth_token(host.pid),
                         child_pid=child.pid, child_pid_birth_token=capture_process_birth_token(child.pid),
                         termination={"cleanup": {"confirmed": False, "instances": []}})
        record["access_scope"].update(owner_home=home, owner_id=owner.home_paths.owner_id)
        record["execution_scope"].update(owner_home=home)
        key = record["session_id"]
        written = store.write(record)
        assert not observed_process_identity_gone(host.pid, "unreadable")
        assert stop._checkpoint_missing_process(owner, manifest, key) == "unknown"
        assert store.load(key).record == written
    assert not observed_process_identity_gone(host.pid, "")
    for evidence in ({"tree_observation_complete": False}, {"unresolved_pids": [host.pid]}):
        stale = {**written, "termination": {"cleanup": {"confirmed": False, "instances": [], **evidence}}}
        assert not stop_process_session(store, stale, observe_only=True).confirmed
    advanced = store.write(written)
    assert advanced["revision"] != written["revision"]
    assert not stop_process_session(store, written, observe_only=True).confirmed
    assert store.load(key).record == advanced
    assert stop._checkpoint_missing_process(owner, manifest, key) == "observed"
    assert store.load(key).record["termination"]["cleanup"]["confirmed"] is True
