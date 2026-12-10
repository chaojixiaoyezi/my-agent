"""历史暂不可读超过原失败次数时仍可恢复旧提醒。"""
import sqlite3
import time
from contextlib import ExitStack, closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import BackgroundMainAgentScheduler
from agent_py_agent.agent.conversation.wake_poison import WAKE_POISON_SAME_CAUSE_LIMIT_COUNT
from agent_py_agent.tests.test_scheduler_str3_review import _commit_settlement
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import (
    OWNERS,
    _notices,
    _publish_legacy_attention,
    _stuck_round,
)


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("fault", ("busy", "backfill"))
def test_transient_history_deferrals_do_not_consume_failure_limit(tmp_path, owner, fault, monkeypatch):
    agent, repo, job, run, _child = _stuck_round(tmp_path, owner)
    _clock, current = _commit_settlement(agent, repo, job, run, monkeypatch)
    store, index = agent.conversation_store, repo._history_index
    store.wakes.mark_handled(run["wake_signal_id"])
    legacy = _publish_legacy_attention(store, job["thread_id"], run["run_id"])
    worker = BackgroundMainAgentScheduler({"runtime": SimpleNamespace(agent=agent), "store": store})
    attempts = WAKE_POISON_SAME_CAUSE_LIMIT_COUNT + 1

    with ExitStack() as stack:
        if fault == "busy":
            blocker = stack.enter_context(closing(sqlite3.connect(index.path, isolation_level=None)))
            assert blocker.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
            blocker.execute("BEGIN EXCLUSIVE")
            monkeypatch.setattr("agent_py_agent.agent.scheduler.history_index._sqlite_timeout", lambda _deadline: 0.0)
            expected = ["SCHEDULER_HISTORY_READ_FAILED", "OperationalError"]
        else:
            new_source = tmp_path / "rotated-history.jsonl"
            new_source.write_bytes(repo.history_path.read_bytes())
            new_source.replace(repo.history_path)
            expected = ["SCHEDULER_HISTORY_INDEX_INCOMPLETE"]
        assert index.read(run_id=run["run_id"]) == ([], expected)
        for step in range(attempts):
            assert worker.tick_thread(legacy.thread_id, now=current + step * 3600) == []
        assert store.wakes.pending_one(legacy.wake_signal_id) is not None
        state, error = store.wakes.attempts.state_report(legacy.wake_signal_id)
        assert error is None and state.total_count == 0
        assert state.uncounted_count == attempts
        assert state.uncounted_reason_code == "error:SCHEDULER_HISTORY_INDEX_PENDING"
        assert state.next_attempt_at > current + (attempts - 1) * 3600
        assert store.wakes.attempts.quarantined() == ([], [])
        assert _notices(agent, job) == []

    if fault == "backfill":
        assert index.maintain(max_bytes=1024 * 1024, deadline=time.monotonic() + 10)["complete"]
    assert worker.tick_thread(legacy.thread_id, now=current + attempts * 3600) == []
    assert len(_notices(agent, job)) == 1 and store.wakes.pending_one(legacy.wake_signal_id) is None
