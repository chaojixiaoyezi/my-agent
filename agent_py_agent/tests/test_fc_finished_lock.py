"""一件事彻底办完时，手里那把锁的文件由松手的人当场删掉；等着这把锁的人拿到后会发现它已经不是那条路径上的锁，重新打开。"""
from __future__ import annotations

import multiprocessing
import os
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.gateway_parts import io
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import gateway_loops
from agent_py_agent.tests import test_turn_transition_lock_retire as turns

pytestmark = pytest.mark.skipif(os.name != "posix", reason="a held lock file can be removed on POSIX only")


def _lock_of(record):
    return record.with_name(record.name + ".lock")


def test_finished_lock_leaves_no_file_and_unfinished_one_stays(tmp_path):
    record = tmp_path / ".task.transition"
    with io.locked_file_transition(record) as transition:
        assert _lock_of(record).is_file()
        transition.finished()
        assert _lock_of(record).is_file()  # 还在手里
    assert not _lock_of(record).exists()
    with io.locked_file_transition(record):
        pass
    assert _lock_of(record).is_file()


@pytest.mark.parametrize("change", ["symlink", "replaced"])
def test_a_lock_file_that_is_no_longer_ours_is_left_alone(tmp_path, change):
    record = tmp_path / ".task.transition"
    lock, other = _lock_of(record), tmp_path / "other"
    with io.locked_file_transition(record) as transition:
        lock.unlink()
        other.write_text("owned by somebody else")
        lock.symlink_to(other) if change == "symlink" else os.replace(other, lock)
        transition.finished()
    assert lock.read_text() == "owned by somebody else"


def _count(record, counter, rounds, start):
    start.wait(30)
    for number in range(rounds):
        with io.locked_file_transition(record) as transition:
            counter.write_text(str(int(counter.read_text()) + 1))
            if number % 2:
                transition.finished()


def test_nobody_enters_twice_while_locks_come_and_go(tmp_path):
    record, counter = tmp_path / ".task.transition", tmp_path / "counter"
    counter.write_text("0")
    ctx = multiprocessing.get_context("spawn")
    start = ctx.Event()
    people = [ctx.Process(target=_count, args=(record, counter, 150, start)) for _ in range(4)]
    for person in people:
        person.start()
    start.set()
    for person in people:
        person.join(timeout=90)
    assert [person.exitcode for person in people] == [0] * 4
    assert counter.read_text() == "600"


@pytest.mark.parametrize("channel", ["tui", "feishu"])
def test_an_ordinary_question_leaves_no_transition_lock(tmp_path, monkeypatch, channel):
    retired = []
    cleanup = io._cleanup_orphan_lock_at
    monkeypatch.setattr(io, "_cleanup_orphan_lock_at", lambda *args, **options: retired.append(args) or cleanup(*args, **options))
    agent = turns._agent(tmp_path, channel)
    for number in range(2):
        paths, path, row = turns._prepare(agent, channel, number)
        turns._finish(agent, paths, path, row)
        locks = turns._locks(agent.conversation_store, row["id"], row["runtime_authority"]["task_id"])
        assert not any(os.path.lexists(lock) for lock in locks)
    assert not retired
    with closing(sqlite3.connect(agent.home_paths.owner_home_dir / "runtime.db")) as db:
        assert db.execute("SELECT count(*) FROM task_runs WHERE closed_at=0").fetchone()[0] == 0


@pytest.mark.parametrize("home", ["owners/local/main", "owners/providers/feishu/users/ou_synthetic"])
def test_a_living_thread_is_never_taken_for_a_deleted_one(tmp_path, home):
    """线程记录在这个人的库里，磁盘上没有那份文件：后台不能因此把他的唤醒和定时策略当成孤儿退掉。"""
    store = ConversationStore(tmp_path / home / "workspace/runtime/workspaces/synthetic/conversations")
    thread = store.threads.get_or_create({"channel": "internal", "channel_conversation_id": "monitor"})
    signal = store.wakes.raise_signal({"thread_id": thread.thread_id, "reason": "test"})
    policy = store.progress.create({"thread_id": thread.thread_id, "task_id": "synthetic", "interval_seconds": 60})
    scheduler = SimpleNamespace(store=store)
    assert not store.storage.thread_path(thread.thread_id).exists()
    assert not gateway_loops._background_thread_deleted(scheduler, thread.thread_id)
    assert not gateway_loops._retire_deleted_thread_sources(scheduler)
    assert store.wakes.pending_one(signal.wake_signal_id) is not None
    assert store.progress.load(policy.policy_id).enabled

    kept_files.remove(store.storage.thread_path(thread.thread_id))
    assert gateway_loops._background_thread_deleted(scheduler, thread.thread_id)
    assert gateway_loops._retire_deleted_thread_sources(scheduler)
    assert store.wakes.pending_one(signal.wake_signal_id) is None
    assert not store.progress.load(policy.policy_id).enabled
