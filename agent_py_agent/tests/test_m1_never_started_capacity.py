"""只结清正好断在正式创建与接纳启动之间、原宿主已退出、原父执行终结的孩子。"""
from __future__ import annotations

import hashlib
import json
import logging
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.capacity import owner_capacity_caps
from agent_py_agent.agent.agent_core.orchestration.lifecycle import (
    CreatedSubagentLifecycleRequest,
    publish_created_subagents,
)
from agent_py_agent.agent.common.cancellation import (
    CancellationToken,
    ToolCancelled,
    bind_cancellation_token,
)
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.runtime_db.operations import RuntimeConflictError
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.runner_start import reserve_runner_start
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
from agent_py_agent.agent.user_space.owner_policy_seed_payloads import default_quota_payload
from agent_py_agent.tests.test_rf_w8_owner_capacity_unsupervised import (
    _age_index,
    _local_active,
    _observed_for,
    _occupancy,
    _projection,
    _residual,
    _status_coverage,
    _sweep,
)

_REASON = "never_started_parent_ended"
_LOCAL = "local/main"
_FEISHU = "providers/feishu/users/ou_capacity_fixture"


def _manager(base: Path, owner: str):
    home = base / "owners" / owner
    project = home / "workspace/runtime/workspaces/synthetic"
    workspace = project / "subagents"
    return SubAgentManager(workspace, workspace_root=base / "project", owner_id=owner,
                           owner_home_dir=str(home), conversation_store=ConversationStore(project / "conversations"))


def _end_parent(repo, parent):
    assert repo.settle_agent_run(agent_run_id=parent["agent_run_id"], status="cancelled",
                                 attempt_id=parent["attempt_id"])["settled"]


def _create(base, owner, cases):
    (base / "project").mkdir()
    manager = _manager(base, owner)
    repo = manager.runtime_db
    store = manager.conversation_store
    thread = store.threads.create(owner_id=owner, owner_home=manager.owner_home_dir, workspace_root=str(base / "project"))
    ids = {}
    for case in cases:
        root = f"gwreq-msg-synthetic-{case}"
        scoped = case != "unscoped"
        task_id = root if scoped else ""
        thread_id = thread.thread_id if scoped else ""
        if scoped and case != "no_link":
            store.tasks.bind({"thread_id": thread_id, "task_id": task_id, "goal": "合成父回合"})
        if case != "missing":
            parent = repo.record_run_creation(owner_id=owner, goal="合成父回合", run_id=root, role="main",
                                              conversation_task_id=task_id, thread_id=thread_id, invocation_source="gateway",
                                              task_run_metadata={"scheduled": True} if case == "scheduled" else None)
        storage_key = hashlib.sha256((task_id or root).encode()).hexdigest()[:24]
        archive = Path(manager.owner_home_dir) / "runs/2026-01-01" / storage_key
        attrs = {"run_workspace": {"task_root": str(archive)}, "conversation_thread_id": thread_id,
                 "conversation_task_id": task_id, "defer_start": case == "deferred"}
        child = manager.create_run(goal="合成派工", root_id=root, parent_id=root, depth=1, role="worker",
                                   attributes=attrs)
        assert child.status == "PLANNING" and child.state_revision == 1
        assert _occupancy(manager, child.id) == (1, None)
        ids[case] = child.id
        # 正式取消边界：记录已经提交，首次绑定和自动派发尚未发生。
        cancelled = CancellationToken()
        cancelled.cancel()
        with bind_cancellation_token(cancelled), pytest.raises(ToolCancelled):
            publish_created_subagents(CreatedSubagentLifecycleRequest(
                SimpleNamespace(subagents=manager, conversation_store=store), [child], {}))
        assert store.tasks.load(child.id) is None
        if case not in {"active", "missing"}:
            _end_parent(repo, parent)
        if scoped and case not in {"open_link", "no_link"}:
            state = {"resumable": "interrupted", "ambiguous": "done"}.get(case, "cancelled")
            assert store.tasks.update_status({"task_id": task_id, "status": state}).status == state
    return ids


def _cut_after_create(tmp_path, owner, *cases, cold=False):
    # 创建者正常退出，不在本进程伪造 pid/死亡探针，也不启动 runner。
    code = (
        "import json,sys; from pathlib import Path; "
        "from agent_py_agent.tests.test_m1_never_started_capacity import _create; "
        "print(json.dumps(_create(Path(sys.argv[1]), sys.argv[2], sys.argv[3:])))"
    )
    process = subprocess.run([sys.executable, "-X", "gil=0", "-c", code, str(tmp_path), owner, *cases],
                             capture_output=True, text=True, check=False, timeout=120)
    assert process.returncode == 0, process.stderr[-2000:]
    ids = json.loads(process.stdout.strip().splitlines()[-1])
    if cold:
        home = tmp_path / "owners" / owner
        return SimpleNamespace(owner_home_dir=str(home),
                               workspace=home / "workspace/runtime/workspaces/synthetic/subagents"), ids
    return _manager(tmp_path, owner), ids


def _observe(manager, monkeypatch):
    _age_index(manager)
    _observed_for(monkeypatch, manager)
    _sweep(manager)


@pytest.mark.parametrize("owner", [_LOCAL, _FEISHU])
def test_capacity_releases_exact_never_admitted_child_once(tmp_path, monkeypatch, owner, caplog):
    manager, ids = _cut_after_create(tmp_path, owner, "cut")
    (tmp_path / "project").rmdir()  # 原项目已移除；owner 自己的登记、规范记录与会话权威还在。
    key = ids["cut"]
    task = manager.load(key)
    ref = task.attributes["runtime_authority"]
    repo = manager.runtime_db
    assert repo.get_attempt(ref["attempt_id"])["status"] == "pending"
    assert oc.owner_active_count(manager) == 1
    policy = SimpleNamespace(**default_quota_payload())
    caps = owner_capacity_caps(SimpleNamespace(subagents=manager, owner_policy=policy, config=SimpleNamespace()))
    assert (caps["owner_cap"], caps["active_agent_cap"]) == (50, 999)
    with caplog.at_level(logging.INFO, logger=oc.__name__):
        _observe(manager, monkeypatch)
        _sweep(manager)
    saved = manager.load(key)
    assert saved.status == "CANCELLED" and saved.state_revision == task.state_revision + 1
    assert saved.attributes["cancel_subagents"]["reason"] == _REASON
    assert saved.attributes["cancel_subagents"]["abandoned_attempt_id"] == ref["attempt_id"]
    assert saved.ended_at and saved.runner_attempts == 0
    assert repo.get_agent_run(ref["agent_run_id"])["status"] == "cancelled"
    assert repo.get_attempt(ref["attempt_id"])["status"] == "cancelled"
    completed = [e for e in repo.events_for_attempt(ref["attempt_id"]) if e["event_type"] == "agent_run.completed"]
    assert len(completed) == 1 and completed[0]["payload"]["runtime_reason"] == _REASON
    assert _local_active(manager, key) == (0,)
    assert _occupancy(manager, key) == (0, None) and oc.owner_active_count(manager) == 0
    assert _residual(manager)["active_runs"] == 0 and _status_coverage(manager) == {}
    assert len([r for r in caplog.messages if key in r and _REASON in r]) == 1
    assert not (tmp_path / "project").exists()
    assert json.loads((manager.workspace / key / "run.json").read_text())["status_mirror"] == "CANCELLED"
    with pytest.raises(RuntimeConflictError):
        reserve_runner_start(manager, key, expected_attempt_id=ref["attempt_id"])
    with pytest.raises(RuntimeConflictError):
        repo.queue_pending_attempt(ref["agent_run_id"])
    with pytest.raises(RuntimeConflictError):
        repo.create_attempt(ref["agent_run_id"], reuse_pending=True)


def test_cold_project_no_manager_and_missing_original_workspace(tmp_path, monkeypatch):
    manager, ids = _cut_after_create(tmp_path, _LOCAL, "cold", cold=True)
    key = ids["cold"]
    (tmp_path / "project").rmdir()
    _observe(manager, monkeypatch)
    assert _occupancy(manager, key) == (0, None)
    mirror = Path(manager.owner_home_dir) / "agents" / key / "state.json"
    assert json.loads(mirror.read_text())["status"] == "CANCELLED"
    assert not (tmp_path / "project").exists()


def test_creator_still_alive_is_not_a_cut(tmp_path, monkeypatch):
    key = _create(tmp_path, _LOCAL, ["alive"])["alive"]
    manager = _manager(tmp_path, _LOCAL)
    _observe(manager, monkeypatch)
    assert manager.load(key).status == "PLANNING" and _occupancy(manager, key) == (1, None)
    assert _residual(manager)["active_runs"] == 1


def test_parent_finishes_later_without_touching_the_project(tmp_path, monkeypatch):
    manager, ids = _cut_after_create(tmp_path, _LOCAL, "active")
    key = ids["active"]
    _observe(manager, monkeypatch)
    assert _residual(manager)["active_runs"] == 1 and _occupancy(manager, key) == (1, None)
    repo = manager.runtime_db
    row = repo.agent_run_for_run_id(manager.load(key).parent_id)
    _end_parent(repo, {"agent_run_id": row["agent_run_id"], "attempt_id": row["current_attempt_id"]})
    _recheck(manager, monkeypatch)
    assert _occupancy(manager, key) == (0, None) and _residual(manager)["active_runs"] == 0


def _recheck(manager, monkeypatch):
    cache = _projection(manager).workspace, oc._workspace_key(manager.workspace)
    prior = oc._SUPERVISION_CHECKED[cache]
    monkeypatch.setitem(oc._SUPERVISION_CHECKED, cache, replace(prior, recheck_at=time.monotonic() - 1))
    _sweep(manager)


def test_any_unknown_or_possible_start_keeps_the_exact_occupancy(tmp_path, monkeypatch):
    manager, ids = _cut_after_create(
        tmp_path, _LOCAL, "missing", "queued", "exact", "external", "changed", "wake", "effect",
        "activated", "session", "no_origin", "domain", "generation", "history", "parent_retry", "old_version",
        "open_link", "no_link", "unscoped", "deferred", "resumable", "ambiguous", "pid_zero", "birth_missing",
        "stop", "past_event", "foreign_owner", "scheduled",
    )
    repo = manager.runtime_db
    for case, key in ids.items():
        task = manager.load(key)
        ref = task.attributes["runtime_authority"]
        attempt, run = ref["attempt_id"], ref["agent_run_id"]
        if case in {"exact", "queued"}:
            assert reserve_runner_start(manager, key, expected_attempt_id=attempt if case == "exact" else None) == attempt
        elif case == "external":
            assert repo.queue_pending_attempt(run)["attempt_id"] == attempt
        elif case == "changed":
            manager.mutate(key, lambda current: current.attributes.update(revised=True))
        elif case == "wake":
            repo.upsert_wake(root_task_id=ref["task_id"], root_run_id=task.root_id, next_due_at=time.time() + 60)
        elif case == "effect":
            with repo.transaction() as db:
                db.execute("INSERT INTO attempt_tool_generations(attempt_id,high_water) VALUES(?,1)", (attempt,))
        elif case == "activated":
            repo.create_attempt(run, reuse_pending=True)
        elif case == "session":
            assert manager.save_runner_session(key, {"session_id": "old", "status": "completed",
                                                     "heartbeat_at": 1, "ended_at": 2}, now=2)
        elif case in {"no_origin", "domain", "old_version", "pid_zero", "birth_missing", "foreign_owner"}:
            meta = json.loads(repo.get_attempt(attempt)["metadata_json"])
            if case == "no_origin":
                meta.pop("planning_origin", None)
            else:
                field, value = {"domain": ("domain", "unknown"), "old_version": ("schema", "unknown"),
                                "pid_zero": ("pid", 0), "birth_missing": ("birth", ""),
                                "foreign_owner": ("owner", _FEISHU)}[case]
                meta.setdefault("planning_origin", {})[field] = value
            with repo.transaction() as db:
                db.execute("UPDATE agent_attempts SET metadata_json=? WHERE attempt_id=?", (json.dumps(meta), attempt))
        elif case == "stop":
            with repo.transaction() as db:
                db.execute("INSERT INTO thread_stop_fences VALUES(?, ?, ?)", (attempt, "synthetic", "stop"))
        elif case == "past_event":
            repo.append_event(event_type="agent_attempt.activated", agent_run_id=run, attempt_id=attempt,
                              task_run_id=ref["task_run_id"])
        elif case == "generation":
            with repo.transaction() as db:
                db.execute("UPDATE agent_runs SET current_attempt_generation=2 WHERE agent_run_id=?", (run,))
        elif case == "history":
            manager.mutate(key, lambda current: current.attributes.update(runner_session_history=[{"status": "done"}]))
        elif case == "parent_retry":
            parent = repo.agent_run_for_run_id(task.parent_id)
            next_attempt = repo.create_attempt(parent["agent_run_id"])
            _end_parent(repo, {"agent_run_id": parent["agent_run_id"], "attempt_id": next_attempt["attempt_id"]})
    _observe(manager, monkeypatch)
    assert _residual(manager)["active_runs"] == len(ids)
    entry = _status_coverage(manager)["capacity_residual_unsupervised"]
    assert entry["active_runs"] == len(ids) and "接管" not in entry["next_action"]
    for case, key in ids.items():
        assert _occupancy(manager, key) == (1, None), case
        assert manager.load(key).status == "PLANNING", case


def test_exact_reservation_between_observation_and_close_wins(tmp_path, monkeypatch):
    manager, ids = _cut_after_create(tmp_path, _LOCAL, "race")
    key = ids["race"]
    ref = manager.load(key).attributes["runtime_authority"]
    repo = manager.runtime_db
    original = type(repo).settle_agent_run
    admitted = []

    def interleave(self, **kw):
        admitted.append(repo.queue_pending_attempt(ref["agent_run_id"])["attempt_id"])
        return original(self, **kw)

    monkeypatch.setattr(type(repo), "settle_agent_run", interleave)
    _observe(manager, monkeypatch)
    assert admitted == [ref["attempt_id"]]
    assert repo.get_attempt(ref["attempt_id"])["status"] == "pending"
    assert manager.load(key).status == "PLANNING" and _occupancy(manager, key) == (1, None)


def test_interruption_after_db_receipt_replays_only_that_receipt(tmp_path, monkeypatch):
    manager, ids = _cut_after_create(tmp_path, _LOCAL, "replay")
    key = ids["replay"]
    ref = manager.load(key).attributes["runtime_authority"]
    repo = manager.runtime_db
    original = type(repo).settle_agent_run

    def interrupt(self, **kw):
        assert original(self, **kw)["settled"]
        raise OSError("合成中断：已写权威回执，还未写规范记录")

    with monkeypatch.context() as patch:
        patch.setattr(type(repo), "settle_agent_run", interrupt)
        _observe(manager, patch)
    assert repo.get_attempt(ref["attempt_id"])["status"] == "cancelled"
    assert manager.load(key).status == "PLANNING" and _occupancy(manager, key) == (1, None)
    with pytest.raises(RuntimeConflictError):
        repo.queue_pending_attempt(ref["agent_run_id"])
    _observed_for(monkeypatch, manager)
    _recheck(manager, monkeypatch)
    assert manager.load(key).status == "CANCELLED" and _occupancy(manager, key) == (0, None)
    assert sum(e["event_type"] == "agent_run.completed" for e in repo.events_for_attempt(ref["attempt_id"])) == 1
