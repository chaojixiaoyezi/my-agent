"""Deterministic filesystem call-count regression tests for idle/per-turn owner background steps."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.conversation.runtime import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig

_FS_AUDIT_EVENTS = frozenset({"os.stat", "open", "os.scandir", "sqlite3.connect", "os.listdir"})
_ACTIVE_WATCH: list[tuple[str, list[str]]] = []
_HOOK_INSTALLED = False


def _audit_hook(event: str, args: tuple) -> None:
    if not _ACTIVE_WATCH or event not in _FS_AUDIT_EVENTS or not args:
        return
    first = args[0]
    if isinstance(first, int):
        return
    text = os.fsdecode(first) if isinstance(first, (str, bytes, os.PathLike)) else str(first)
    for prefix, log in tuple(_ACTIVE_WATCH):
        if text.startswith(prefix):
            log.append(f"{event}:{text}")


@contextmanager
def _count_owner_fs_calls(root: Path):
    global _HOOK_INSTALLED
    if not _HOOK_INSTALLED:
        sys.addaudithook(_audit_hook)
        _HOOK_INSTALLED = True
    calls: list[str] = []
    entry = (str(root), calls)
    _ACTIVE_WATCH.append(entry)
    try:
        yield calls
    finally:
        _ACTIVE_WATCH.remove(entry)


def _make_owner_scheduler(tmp_path: Path, kind: str):
    base = tmp_path / kind
    config = AgentConfig(
        my_agent_home=str(base / "home"),
        model_backend="echo",
        enable_plugins=False,
        my_agent_owner_provider="local" if kind == "main" else "feishu",
        my_agent_owner_kind=kind,
        my_agent_owner_id="main" if kind == "main" else "ou_idle_102",
    )
    agent = SimpleAgent(config, base / "ws")
    home = agent.home_paths
    thread = agent.conversation_store.threads.get_or_create(
        {
            "channel": "tui" if kind == "main" else "feishu",
            "channel_conversation_id": "conv-102",
            "canonical_user_id": config.my_agent_owner_id,
            "channel_user_id": config.my_agent_owner_id,
            "owner_id": home.owner_id,
            "owner_home": str(home.owner_home_dir),
        }
    )
    service = agent.scheduler_service
    service._gateway_history_repair = agent.scheduler_repository._advance_history_index_slice
    runtime = BackgroundMainAgentRuntime(agent=agent, store=agent.conversation_store)
    scheduler = BackgroundMainAgentScheduler(
        {
            "runtime": runtime,
            "store": agent.conversation_store,
            "collaboration_store": agent.collaboration_store,
            "scheduler_service": service,
        }
    )
    scheduler._gateway_submit_scheduler_lane = lambda _sched, check_now: (
        True if service.tick_slice_idle(now=check_now) else (
            service.prepare_tick_slice(
                now=check_now, deadline=time.monotonic() + 2.0, limit=16, direct_history=True
            ) is not None
        )
    )
    return base, agent, service, scheduler, thread.thread_id


@pytest.mark.parametrize("kind", ("main", "user"), ids=("local-main", "feishu"))
def test_idle_owner_planner_ticks_stay_under_call_budget_and_react_to_mutations(
    tmp_path: Path, kind: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda _ns: True)
    base, agent, service, scheduler, thread_id = _make_owner_scheduler(tmp_path, kind)
    now = 1_800_000_000.0

    # Startup pass checks durable sources once and lets one-shot async startup maintenance finish.
    for warmup in range(4):
        scheduler.prepare_tick(now=now + warmup * 0.1, include_orphan_supervision=False, deadline=time.monotonic() + 2.0)
        assert scheduler.ready_thread_ids(now=now + warmup * 0.1, limit=4, deadline=time.monotonic() + 2.0) == ()
        for fut_attr in ("_orphan_reclaim_future", "_gateway_observation_repair_future"):
            fut = getattr(scheduler, fut_attr, None)
            if fut is not None:
                fut.result(timeout=5.0)
        reconcile_job = getattr(scheduler, "_wake_reconcile_job", None)
        if reconcile_job is not None:
            reconcile_job.future.result(timeout=5.0)
    assert service.tick_slice_idle(now=now + 1.0)

    # 10 consecutive idle planner visits must not re-scan directories or re-open SQLite DBs.
    with _count_owner_fs_calls(base) as idle_calls:
        for step in range(1, 11):
            t = now + step
            scheduler.prepare_tick(now=t, include_orphan_supervision=False, deadline=time.monotonic() + 2.0)
            assert scheduler.ready_thread_ids(now=t, limit=4, deadline=time.monotonic() + 2.0) == ()
    assert len(idle_calls) <= 200, f"expected <= 200 fs calls across 10 idle ticks, got {len(idle_calls)}: {idle_calls[:15]}"
    assert not any(c.startswith(("open:", "os.scandir:", "sqlite3.connect:")) for c in idle_calls), idle_calls

    # In-process wake notification immediately wakes planner without polling delay.
    wake = agent.conversation_store.wakes.raise_signal(
        {
            "thread_id": thread_id,
            "root_task_id": "task-wake-1",
            "reason": "session_message",
            "urgency": "urgent",
            "dedupe_key": "wake-102",
        }
    )
    assert scheduler.ready_thread_ids(now=now + 12.0, limit=4, deadline=time.monotonic() + 2.0) == (thread_id,)
    agent.conversation_store.wakes.mark_handled(wake.wake_signal_id, now=now + 12.0)
    assert scheduler.ready_thread_ids(now=now + 13.0, limit=4, deadline=time.monotonic() + 2.0) == ()

    # In-process observation notification immediately wakes planner.
    obs = agent.conversation_store.observations.append(
        {
            "thread_id": thread_id,
            "event_type": "subagent_progress",
            "summary": "new finding",
            "requires_main_agent": True,
            "now": now + 14.0,
        }
    )
    discovered_obs = ()
    for step in range(3):
        discovered_obs = scheduler.ready_thread_ids(
            now=now + 14.0 + step * 0.1, limit=4, deadline=time.monotonic() + 2.0,
        )
        if discovered_obs == (thread_id,):
            break
        repair_fut = getattr(scheduler, "_gateway_observation_repair_future", None)
        if repair_fut is not None:
            repair_fut.result(timeout=5.0)
    assert discovered_obs == (thread_id,)
    agent.conversation_store.observations.mark_handled([obs.observation_id], now=now + 15.0)

    # Future-due progress policy is skipped until due time, then discovered immediately at due time.
    policy = agent.conversation_store.progress.create(
        {
            "thread_id": thread_id,
            "task_id": "",
            "interval_seconds": 120,
            "now": now + 20.0,
        }
    )
    assert scheduler.ready_thread_ids(now=now + 30.0, limit=4, deadline=time.monotonic() + 2.0) == ()
    with _count_owner_fs_calls(base) as pre_due_policy_calls:
        for step in range(5):
            assert scheduler.ready_thread_ids(now=now + 40.0 + step, limit=4, deadline=time.monotonic() + 2.0) == ()
    assert not any("os.scandir:" in c and "progress_policies" in c for c in pre_due_policy_calls)
    assert scheduler.ready_thread_ids(now=now + 141.0, limit=4, deadline=time.monotonic() + 2.0) == (thread_id,)
    agent.conversation_store.progress.disable(policy.policy_id, now=now + 142.0)


@pytest.mark.parametrize("kind", ("main", "user"), ids=("local-main", "feishu"))
def test_scheduler_and_collaboration_detect_future_due_cross_process_stat_and_db_replacement(
    tmp_path: Path, kind: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda _ns: True)
    base, agent, service, scheduler, thread_id = _make_owner_scheduler(tmp_path, kind)
    repo = agent.scheduler_repository
    now = 1_800_010_000.0

    from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest

    # Create an active future-due job; after one slice, service must prove idle until next_run_at.
    job, _created = repo.create_job(
        SchedulerJobCreateRequest(
            name="future-reminder",
            thread_id=thread_id,
            prompt="ping",
            schedule={"kind": "every", "every_seconds": 600, "anchor_at": now, "timezone": "UTC"},
            now=now,
        )
    )
    assert not service.tick_slice_idle(now=now + 1.0)
    for _ in range(4):
        service.prepare_tick_slice(now=now + 1.0, deadline=time.monotonic() + 2.0, limit=16, direct_history=True)
        sup_fut = getattr(getattr(service, "round_supervision", None), "future", None)
        if sup_fut is not None:
            sup_fut.result(timeout=5.0)
        if service.tick_slice_idle(now=now + 2.0):
            break
    assert service.tick_slice_idle(now=now + 2.0)

    with _count_owner_fs_calls(base) as sched_idle_calls:
        for step in range(10):
            assert service.tick_slice_idle(now=now + 10.0 + step)
    # Only single-stat probes on store.json and .asset-batch.json, zero file reads.
    assert len(sched_idle_calls) <= 25
    assert not any(c.startswith("open:") for c in sched_idle_calls)

    # At due time (now + 600), tick_slice_idle flips False immediately.
    assert not service.tick_slice_idle(now=now + 600.0)

    # Re-establish idle, then simulate cross-process CLI atomic edit of store.json -> 1 stat detects it.
    repo.delete_job(job["job_id"], expected_version=repo.get_job(job["job_id"])["version"], now=now + 601.0)
    service._tick_progress._attention_scan_after = 0.0
    for _ in range(4):
        service.prepare_tick_slice(now=now + 602.0, deadline=time.monotonic() + 2.0, limit=16, direct_history=True)
        sup_fut = getattr(getattr(service, "round_supervision", None), "future", None)
        if sup_fut is not None:
            sup_fut.result(timeout=5.0)
        if service.tick_slice_idle(now=now + 603.0):
            break
    assert service.tick_slice_idle(now=now + 603.0)
    raw = json.loads(repo.store_path.read_bytes())
    raw["updated_at"] = now + 999.0
    tmp_store = repo.store_path.with_name("store.json.cli.tmp")
    tmp_store.write_text(json.dumps(raw), encoding="utf-8")
    os.replace(tmp_store, repo.store_path)
    assert not service.tick_slice_idle(now=now + 604.0)

    # Collaboration SQLite DB replacement (new dev/inode) is detected on the very next turn via 1 stat.
    collab_idx = agent.collaboration_store.history_index
    scheduler.prepare_tick(now=now + 605.0, include_orphan_supervision=False, deadline=time.monotonic() + 2.0)
    assert collab_idx.coordinator_can_skip_tick(now=now + 606.0, limits=(1, 2))
    replacement = collab_idx.path.with_name(".history-index.sqlite3.restored")
    with sqlite3.connect(replacement) as conn:
        conn.execute("CREATE TABLE t (x INT)")
    os.replace(replacement, collab_idx.path)
    assert not collab_idx.coordinator_can_skip_tick(now=now + 607.0, limits=(1, 2))


def _age_path(path: Path, seconds: float = 10.0) -> None:
    old = time.time() - seconds
    for suffix in ("", "-wal", "-journal", "-shm"):
        candidate = Path(f"{path}{suffix}") if suffix else path
        if candidate.exists():
            os.utime(candidate, (old, old))


def _run_subprocess_script(code: str, env_vars: dict[str, str]) -> None:
    env = os.environ.copy()
    env.update(env_vars)
    repo_root = str(Path(__file__).resolve().parents[2])
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{repo_root}{os.pathsep}{existing_pp}" if existing_pp else repo_root
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"subprocess failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"


def test_observation_append_to_third_shard_discovered_after_idle(tmp_path: Path) -> None:
    base, agent, _service, scheduler, t1 = _make_owner_scheduler(tmp_path, "main")
    home = agent.home_paths
    extra_threads = [t1]
    for idx in (2, 3, 4):
        t = agent.conversation_store.threads.get_or_create(
            {
                "channel": "tui",
                "channel_conversation_id": f"conv-112-{idx}",
                "canonical_user_id": "main",
                "channel_user_id": "main",
                "owner_id": home.owner_id,
                "owner_home": str(home.owner_home_dir),
            }
        )
        extra_threads.append(t.thread_id)
    now = 1_800_020_000.0
    for idx, tid in enumerate(extra_threads):
        obs = agent.conversation_store.observations.append(
            {
                "thread_id": tid,
                "event_type": "subagent_progress",
                "summary": f"init-{idx}",
                "requires_main_agent": True,
                "now": now + idx,
            }
        )
        agent.conversation_store.observations.mark_handled([obs.observation_id], now=now + idx + 0.1)

    # Drain until idle.
    for step in range(4):
        assert scheduler.ready_thread_ids(now=now + 10 + step, limit=4, deadline=time.monotonic() + 2.0) == ()

    # Append to the 4th shard (beyond the 2-shard per-tick probe limit); subsequent ticks must discover it.
    target_tid = extra_threads[-1]
    agent.conversation_store.observations.append(
        {
            "thread_id": target_tid,
            "event_type": "subagent_progress",
            "summary": "third-shard-event",
            "requires_main_agent": True,
            "now": now + 20.0,
        }
    )
    discovered = ()
    for step in range(5):
        discovered = scheduler.ready_thread_ids(now=now + 21.0 + step, limit=4, deadline=time.monotonic() + 2.0)
        if target_tid in discovered:
            break
        repair_fut = getattr(scheduler, "_gateway_observation_repair_future", None)
        if repair_fut is not None:
            repair_fut.result(timeout=5.0)
    assert target_tid in discovered, f"expected {target_tid} to be discovered, got {discovered}"


def test_cross_process_wake_write_discovered_without_restart(tmp_path: Path) -> None:
    base, agent, _service, scheduler, thread_id = _make_owner_scheduler(tmp_path, "main")
    now = 1_800_030_000.0
    # Age wake queue dirs so real cache_entry_trustworthy allows caching idle state.
    for sub in ("urgent", "normal"):
        d = agent.conversation_store.storage.wake_queue_dir / sub
        d.mkdir(parents=True, exist_ok=True)
        _age_path(d)
    assert scheduler.ready_thread_ids(now=now, limit=4, deadline=time.monotonic() + 2.0) == ()
    assert scheduler.ready_thread_ids(now=now + 1.0, limit=4, deadline=time.monotonic() + 2.0) == ()

    script = (
        "import os; from pathlib import Path; "
        "from agent_py_agent.agent.core import SimpleAgent; "
        "from agent_py_agent.agent.settings import AgentConfig; "
        "cfg = AgentConfig(my_agent_home=os.environ['TEST_HOME'], model_backend='echo', enable_plugins=False, "
        "my_agent_owner_provider='local', my_agent_owner_kind='main', my_agent_owner_id='main'); "
        "a = SimpleAgent(cfg, Path(os.environ['TEST_WS'])); "
        "a.conversation_store.wakes.raise_signal({'thread_id': os.environ['TEST_TID'], "
        "'root_task_id': 'task-subproc-wake', 'reason': 'session_message', 'urgency': 'urgent', 'dedupe_key': 'subproc-w1'})"
    )
    _run_subprocess_script(
        script,
        {"TEST_HOME": str(base / "home"), "TEST_WS": str(base / "ws"), "TEST_TID": thread_id},
    )
    assert scheduler.ready_thread_ids(now=now + 2.0, limit=4, deadline=time.monotonic() + 2.0) == (thread_id,)


def test_transient_wake_read_error_not_certified_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_py_agent.agent.conversation import store_wakes
    from agent_py_agent.agent.gateway_parts.io import GatewayJsonReadReport

    _base, agent, _service, scheduler, thread_id = _make_owner_scheduler(tmp_path, "main")
    now = 1_800_040_000.0
    agent.conversation_store.wakes.raise_signal(
        {
            "thread_id": thread_id,
            "root_task_id": "task-err-wake",
            "reason": "session_message",
            "urgency": "urgent",
            "dedupe_key": "wake-err-1",
        }
    )
    for sub in ("urgent", "normal"):
        d = agent.conversation_store.storage.wake_queue_dir / sub
        if d.exists():
            _age_path(d)

    real_read = store_wakes.read_json_snapshot
    calls = {"n": 0}

    def flaky_read(path, *, context, trusted_root=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return GatewayJsonReadReport({}, {"error_type": "OSError", "message": "transient"})
        return real_read(path, context=context, trusted_root=trusted_root)

    monkeypatch.setattr(store_wakes, "read_json_snapshot", flaky_read)
    assert scheduler.ready_thread_ids(now=now, limit=4, deadline=time.monotonic() + 2.0) == ()
    # Second tick after transient error clears must NOT skip via clean revision cache.
    assert scheduler.ready_thread_ids(now=now + 1.0, limit=4, deadline=time.monotonic() + 2.0) == (thread_id,)


def test_cross_process_collaboration_commit_discovered(tmp_path: Path) -> None:
    base, agent, _service, scheduler, _thread_id = _make_owner_scheduler(tmp_path, "main")
    now = 1_800_050_000.0
    collab_idx = agent.collaboration_store.history_index
    _age_path(collab_idx.path)
    scheduler.prepare_tick(now=now, include_orphan_supervision=False, deadline=time.monotonic() + 2.0)
    assert collab_idx.coordinator_can_skip_tick(now=now + 1.0, limits=(1, 2))

    script = (
        "import os; from pathlib import Path; "
        "from agent_py_agent.agent.core import SimpleAgent; "
        "from agent_py_agent.agent.settings import AgentConfig; "
        "cfg = AgentConfig(my_agent_home=os.environ['TEST_HOME'], model_backend='echo', enable_plugins=False, "
        "my_agent_owner_provider='local', my_agent_owner_kind='main', my_agent_owner_id='main'); "
        "a = SimpleAgent(cfg, Path(os.environ['TEST_WS'])); "
        "a.collaboration_store.open_case({'title': 'subproc-case', 'owner_agent_id': 'main', 'now': 1800050002.0})"
    )
    _run_subprocess_script(
        script,
        {"TEST_HOME": str(base / "home"), "TEST_WS": str(base / "ws")},
    )
    assert not collab_idx.coordinator_can_skip_tick(now=now + 3.0, limits=(1, 2))


def test_cross_process_runtime_db_earlier_wake_alarm_discovered(tmp_path: Path) -> None:
    base, agent, _service, scheduler, thread_id = _make_owner_scheduler(tmp_path, "main")
    now = 1_800_060_000.0
    repo = agent.subagents.runtime_db
    assert repo is not None
    _age_path(repo.db_path)
    assert not scheduler._wake_queue_might_have_work(agent, now=now)
    assert scheduler.__dict__.get("_runtime_wake_idle_state") is not None

    script = (
        "import os; from pathlib import Path; "
        "from agent_py_agent.agent.core import SimpleAgent; "
        "from agent_py_agent.agent.settings import AgentConfig; "
        "cfg = AgentConfig(my_agent_home=os.environ['TEST_HOME'], model_backend='echo', enable_plugins=False, "
        "my_agent_owner_provider='local', my_agent_owner_kind='main', my_agent_owner_id='main'); "
        "a = SimpleAgent(cfg, Path(os.environ['TEST_WS'])); "
        "a.subagents.runtime_db.upsert_wake(root_task_id='task-subproc-1', root_thread_id=os.environ['TEST_TID'], "
        "next_due_at=1800060005.0)"
    )
    _run_subprocess_script(
        script,
        {"TEST_HOME": str(base / "home"), "TEST_WS": str(base / "ws"), "TEST_TID": thread_id},
    )
    assert scheduler._wake_queue_might_have_work(agent, now=now + 10.0)


def test_learning_repair_rechecks_non_empty_session_tasks_dir_after_5s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft

    _base, agent, _service, scheduler, thread_id = _make_owner_scheduler(tmp_path, "main")
    agent.conversation_store.session_tasks.create(
        SessionTaskDraft(sender_thread_id=thread_id, target_thread_id=thread_id, goal="keep-dir-nonempty"),
        now=1_800_070_000.0,
    )
    # First call initializes the pending-learning index inside session_tasks_dir (changing dir mtime);
    # second call observes an unchanged stamp and records _completion_empty_page with 5s recheck window.
    scheduler._repair_completed_task_learning_wakes(deadline=time.monotonic() + 2.0)
    scheduler._repair_completed_task_learning_wakes(deadline=time.monotonic() + 2.0)
    proof = getattr(agent, "_completion_empty_page", None)
    assert proof is not None

    submitted: list[float] = []
    scheduler._gateway_submit_learning_repair = lambda _s, dl: submitted.append(dl)

    # Before 5s expires: skipped.
    scheduler._repair_completed_task_learning_wakes(deadline=time.monotonic() + 2.0)
    assert submitted == []

    # After 5s expires (without changing session_tasks_dir mtime): must recheck!
    agent._completion_empty_page = (proof[0], time.monotonic() - 1.0)
    scheduler._repair_completed_task_learning_wakes(deadline=time.monotonic() + 2.0)
    assert len(submitted) == 1


def test_planning_revision_eviction_no_collision_and_close_cleans_global_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_py_agent.agent.conversation import runtime as conv_runtime
    from agent_py_agent.agent.conversation import store_wakes

    _base, agent, _service, scheduler, thread_id = _make_owner_scheduler(tmp_path, "main")
    # 1. Eviction from _PLANNING_DIR_REVISIONS must not collide with prior revision.
    probe_dir = tmp_path / "evict-probe"
    rev1 = store_wakes.bump_planning_dir_revision(probe_dir)
    with store_wakes._PLANNING_DIR_REVISIONS_LOCK:
        store_wakes._PLANNING_DIR_REVISIONS.pop(probe_dir, None)
    rev2 = store_wakes.bump_planning_dir_revision(probe_dir)
    assert rev2 > rev1, f"expected monotonic revision after eviction, got rev1={rev1}, rev2={rev2}"

    # 2. close_gateway_ready_planning cleans global revision tables and runtime wake idle state.
    wake_dir = agent.conversation_store.storage.wake_queue_dir
    obs_dir = agent.conversation_store.storage.observations_dir
    pol_dir = agent.conversation_store.storage.policies_dir
    store_wakes.bump_planning_dir_revision(wake_dir)
    store_wakes.bump_planning_dir_revision(obs_dir)
    store_wakes.bump_planning_dir_revision(pol_dir)
    repo = agent.subagents.runtime_db
    assert repo is not None
    conv_runtime._on_runtime_wake_db_changed(repo.db_path, 7)
    scheduler._runtime_wake_idle_state = (repo.db_path, 7, float("inf"), None)

    scheduler.close_gateway_ready_planning()
    with store_wakes._PLANNING_DIR_REVISIONS_LOCK:
        assert wake_dir not in store_wakes._PLANNING_DIR_REVISIONS
        assert obs_dir not in store_wakes._PLANNING_DIR_REVISIONS
        assert pol_dir not in store_wakes._PLANNING_DIR_REVISIONS
    with conv_runtime._RUNTIME_WAKE_DB_REVISIONS_LOCK:
        assert repo.db_path not in conv_runtime._RUNTIME_WAKE_DB_REVISIONS
    assert scheduler.__dict__.get("_runtime_wake_idle_state") is None
