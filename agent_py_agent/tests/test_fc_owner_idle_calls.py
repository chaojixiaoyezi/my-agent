"""Deterministic filesystem call-count regression tests for idle/per-turn owner background steps."""
from __future__ import annotations

import json
import os
import sqlite3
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
    runtime = BackgroundMainAgentRuntime(agent=agent)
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

    # Startup pass checks durable sources once.
    scheduler.prepare_tick(now=now, include_orphan_supervision=False, deadline=time.monotonic() + 2.0)
    assert scheduler.ready_thread_ids(now=now, limit=4, deadline=time.monotonic() + 2.0) == ()
    assert service.tick_slice_idle(now=now + 1.0)

    # 10 consecutive idle planner visits must not re-scan directories or re-open SQLite DBs.
    with _count_owner_fs_calls(base) as idle_calls:
        for step in range(1, 11):
            t = now + step
            scheduler.prepare_tick(now=t, include_orphan_supervision=False, deadline=time.monotonic() + 2.0)
            assert scheduler.ready_thread_ids(now=t, limit=4, deadline=time.monotonic() + 2.0) == ()
    assert len(idle_calls) <= 70, f"expected <= 70 fs calls across 10 idle ticks, got {len(idle_calls)}: {idle_calls[:15]}"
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
    assert scheduler.ready_thread_ids(now=now + 14.0, limit=4, deadline=time.monotonic() + 2.0) == (thread_id,)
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
    assert not any("os.scandir:" in c for c in pre_due_policy_calls)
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

    # Create an active future-due job; after one slice, service must prove idle until next_run_at.
    job = repo.create_job(
        {
            "name": "future-reminder",
            "thread_id": thread_id,
            "prompt": "ping",
            "schedule": {"kind": "every", "every_seconds": 600, "anchor_at": now, "timezone": "UTC"},
        },
        now=now,
    )
    assert not service.tick_slice_idle(now=now + 1.0)
    service.prepare_tick_slice(now=now + 1.0, deadline=time.monotonic() + 2.0, limit=16, direct_history=True)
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
    service.prepare_tick_slice(now=now + 602.0, deadline=time.monotonic() + 2.0, limit=16, direct_history=True)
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
