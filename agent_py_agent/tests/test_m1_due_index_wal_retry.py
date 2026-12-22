"""190：到期索引读完后，写者恰好只留下 -wal（-shm 未建或已删）时，真实只读核实的失败不能让领取失败、线程退避 30 秒。"""

import os
import sqlite3
import time

import pytest
from test_scheduler_service import _create

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.io import readonly_sqlite
from agent_py_agent.agent.scheduler import due_index
from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex
from agent_py_agent.agent.scheduler.repository import SchedulerRepository
from agent_py_agent.tests.test_scheduled_round_after_sudden_death import (
    ANSWER,
    _open,
    _rounds,
    _run,
    _sent,
)
from agent_py_agent.tests.test_scheduler_runtime import _create_job

_OWNERS = [("feishu", "user", "ou_synthetic_wal_window"), ("local", "main", "main")]


def _queued_with_wake(tmp_path, owner):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({
        "canonical_user_id": owner[2], "channel": owner[0], "channel_conversation_id": "chat-wal",
        "channel_user_id": "open-wal", "now": 900.0,
    })
    repository = SchedulerRepository(tmp_path / "scheduler", owner_provider=owner[0], owner_kind=owner[1],
                                     owner_id=owner[2])
    due = repository.due_index = SchedulerDueIndex(tmp_path / "global_index" / "scheduler_due.sqlite3")
    _create(repository, thread.thread_id, name="wal window")
    run, = repository.reserve_due_runs(now=1000)
    repository.attach_wake_signal(run["run_id"], "wake-wal-window")
    return repository, due, run


@pytest.fixture
def wal_window_after_select(monkeypatch):
    """覆盖核对的 SELECT 跑完后，模拟写者开库到建 -shm 之间的空窗：只出现 -wal。只注入一次。"""
    original = readonly_sqlite._ProjectionSQLiteConnection.execute
    window = {"path": None, "opened": 0}

    def execute(self, sql, *args):
        cursor = original(self, sql, *args)
        if (window["path"] and not window["opened"]
                and "SELECT next_due_at, updated_at FROM scheduler_due_owners" in sql):
            window["opened"] += 1
            os.close(os.open(window["path"] + "-wal", os.O_WRONLY | os.O_CREAT, 0o600))
        return cursor

    monkeypatch.setattr(readonly_sqlite._ProjectionSQLiteConnection, "execute", execute)
    return window


@pytest.mark.parametrize("owner", _OWNERS)
def test_real_wal_window_after_the_coverage_read_still_claims(tmp_path, wal_window_after_select, owner):
    repository, due, run = _queued_with_wake(tmp_path, owner)
    wal_window_after_select["path"] = str(due.path)
    # 读前库是冷的（无 -wal/-shm），只读核实走不持锁的快照连接，写者可在读中途出现。
    assert not os.path.exists(f"{due.path}-wal") and not os.path.exists(f"{due.path}-shm")

    claimed = repository.claim_run(run["run_id"], lease_seconds=30, now=1001, wake_signal_id="wake-wal-window")

    assert wal_window_after_select["opened"] == 1
    assert claimed is not None and claimed["status"] == "claimed" and claimed["claim_epoch"] == 1
    assert repository.get_active_run(run["run_id"])["claim_id"] == claimed["claim_id"]
    published = SchedulerDueIndex.owner_due_projection(due, repository.due_owner, deadline=time.monotonic() + 1)
    assert published is not None and published[0] == claimed["claim_expires_at"] == 1031


@pytest.mark.parametrize("moment", ("before_it_starts", "while_the_model_answers"))
def test_a_round_is_never_lost_because_the_wake_up_copy_is_locked(tmp_path, monkeypatch, moment):
    """12-22 长跑实测：别处正写着到期索引，35 个监控轮次直接记成失败。主账没有问题，索引只是唤醒用的副本。"""
    case = _open(tmp_path, ANSWER, "下一轮照常。")
    thread = case.store.threads.get_or_create({
        "canonical_user_id": "user-1", "channel": "feishu", "channel_conversation_id": "chat-1",
        "channel_user_id": "open-1", "now": 900.0})
    _create_job(case.agent, thread.thread_id, "库存检查")
    index, reset = case.repo.due_index, due_index._reset_timeout
    monkeypatch.setattr(due_index, "_reset_timeout", lambda db, _seconds, deadline: reset(db, 0.05, deadline))
    holder = sqlite3.connect(index.path, isolation_level=None, check_same_thread=False)
    place, name = (case.repo, "mark_run_running") if moment == "before_it_starts" else (case.model, "generate")
    real = getattr(place, name)

    def while_locked(*args, **kwargs):
        if not holder.in_transaction:
            holder.execute("BEGIN IMMEDIATE")
        return real(*args, **kwargs)

    monkeypatch.setattr(place, name, while_locked)
    _run(case, 1_000)
    assert _sent(case) == [ANSWER] and _rounds(case)[1_000]["status"] == "done"
    holder.rollback()
    holder.close()
    monkeypatch.setattr(place, name, real)
    hint, _written = index.owner_due_projection(case.repo.due_owner, deadline=time.monotonic() + 1)
    assert 0 < hint <= 1_600, "留下的提示不能晚于下一轮，否则没有人来叫醒它"
    _run(case, 1_600)
    assert _sent(case) == [ANSWER, "下一轮照常。"] and _rounds(case)[1_600]["status"] == "done"
    assert index.owner_due_projection(case.repo.due_owner, deadline=time.monotonic() + 1)[0] == 2_200
