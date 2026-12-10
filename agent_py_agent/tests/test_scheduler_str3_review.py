"""回归原调度、会话、历史索引和资源停止流水线。"""
import sqlite3
import subprocess
import sys
import time
from contextlib import ExitStack, closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import BackgroundMainAgentScheduler
from agent_py_agent.agent.scheduler.control import cancel_scheduled_task
from agent_py_agent.tests.test_scheduler_cancelled_subagent_cleanup_convergence import (
    _child,
    _child_failures,
    _dead_pid,
    _legacy_cancelled,
)
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import (
    OWNERS,
    _case,
    _notices,
    _publish_legacy_attention,
    _stuck_round,
    _ticker,
    _waiting_due_round,
)


def _prepare(agent, clock, now):
    clock[0] += 3
    agent.scheduler_service.prepare_tick_slice(now=now, deadline=clock[0] + 30, limit=16, notify=lambda: None)


def _attention_wakes(store):
    return [row for row in store.wakes.pending() if row.metadata.get('scheduler_attention_delivery') is True]


def _commit_settlement(agent, repo, job, run, monkeypatch):
    clock = [1000.0]
    _ticker(agent, monkeypatch, clock=clock)
    current = float(job['next_run_at']) - 120
    for _ in range(12):
        _prepare(agent, clock, current)
        if repo.get_active_run(run['run_id']) is None:
            break
    archived = repo.effect_run(run['run_id'])
    assert archived and archived['status'] == 'unknown'
    assert not _attention_wakes(agent.conversation_store)
    notice, = repo.get_job(job['job_id'])['attention']['notices']
    assert (notice['status'], notice['attempts']) == ('pending', 0)
    return clock, current


@pytest.mark.parametrize('owner', OWNERS)
def test_legacy_attention_wake_defers_when_history_index_read_is_busy(tmp_path, owner, monkeypatch):
    agent, repo, job, stuck, _child_task = _stuck_round(tmp_path, owner)
    _clock, current = _commit_settlement(agent, repo, job, stuck, monkeypatch)
    store = agent.conversation_store
    store.wakes.mark_handled(stuck['wake_signal_id'])
    legacy = _publish_legacy_attention(store, stuck['thread_id'], stuck['run_id'])
    worker = BackgroundMainAgentScheduler({'runtime': SimpleNamespace(agent=agent), 'store': store})

    index = repo._history_index
    with closing(sqlite3.connect(index.path, timeout=0)) as blocker:
        # WAL 的写者不阻塞只读连接，改用 SQLite 原生回滚日志锁复现真实 SQLITE_BUSY。
        assert blocker.execute('PRAGMA journal_mode=DELETE').fetchone()[0] == 'delete'
        blocker.execute('BEGIN EXCLUSIVE')
        monkeypatch.setattr('agent_py_agent.agent.scheduler.history_index._sqlite_timeout', lambda _deadline: 0.0)
        rows, errors = index.read(run_id=stuck['run_id'])
        assert not rows and errors == ['SCHEDULER_HISTORY_READ_FAILED', 'OperationalError']
        assert worker.tick_thread(legacy.thread_id, now=current) == []
        assert store.wakes.pending_one(legacy.wake_signal_id) is not None
        assert worker._wake_retry_after[legacy.wake_signal_id] > current
        assert _notices(agent, job) == []
    assert worker.tick_thread(legacy.thread_id, now=current + 60) == []
    assert store.wakes.pending_one(legacy.wake_signal_id) is None
    assert len(_notices(agent, job)) == 1
