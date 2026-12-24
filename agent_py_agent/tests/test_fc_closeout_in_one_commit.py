"""一轮正常结束：本轮运行和整棵任务的两笔账写成一次提交；哪一笔出错都不带走另一笔，巡检只在提交后被叫醒。"""
from __future__ import annotations

import sqlite3
import struct
from contextlib import closing, contextmanager, nullcontext
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime_mixin import _settle_main_agent_run
from agent_py_agent.agent.runtime_db import repository
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import kept_files

KEPT_VIEW = False


def _commits(database) -> int:
    raw = database.with_name(database.name + "-wal").read_bytes()
    page = struct.unpack(">I", raw[8:12])[0]
    salt, found = raw[16:24], 0
    for start in range(32, len(raw) - 23, 24 + page):
        head = raw[start:start + 24]
        if head[8:16] != salt:
            break
        found += struct.unpack(">I", head[4:8])[0] > 0
    return found


@pytest.fixture
def world(tmp_path):
    home = tmp_path / "owners" / "local" / "one"
    home.mkdir(parents=True)
    repo = RuntimeRepository(home / "runtime.db")
    made = repo.record_run_creation(owner_id="local/one", goal="g", run_id="run-1", role="main")
    guarded = []

    @contextmanager
    def guard(task_id):
        guarded.append(task_id)
        yield SimpleNamespace(finished=lambda: guarded.append("finished"))

    store = SimpleNamespace(tasks=SimpleNamespace(
        transition_guard=guard, load=lambda task_id: SimpleNamespace(task_id=task_id, status="completed")))
    agent = SimpleNamespace(subagents=SimpleNamespace(runtime_db=repo), conversation_store=store)
    yield SimpleNamespace(repo=repo, made=made, agent=agent, guarded=guarded, database=home / "runtime.db")
    kept_files.close_connections(home, scope="user")


def _finish(world, *, task_id=None, source=""):
    params = SimpleNamespace(run_id="run-1", attempt_id=world.made["attempt_id"], task_attributes={},
                             task_id=world.made["task_id"] if task_id is None else task_id)
    _settle_main_agent_run(world.agent, params, SimpleNamespace(
        runtime_status="ok", runtime_reason="", runtime_source=source, tool_rounds=1))


def _state(world):
    with closing(sqlite3.connect(world.database)) as conn:
        return (conn.execute("SELECT status FROM agent_runs").fetchone()[0],
                conn.execute("SELECT closed_at>0 FROM task_runs").fetchone()[0],
                [row[0] for row in conn.execute("SELECT event_type FROM runtime_events ORDER BY seq")])


def test_both_accounts_are_closed_with_one_commit_under_the_task_guard(world):
    with closing(sqlite3.connect(world.database)) as holder:  # 有人连着，WAL 才留得住
        holder.execute("SELECT count(*) FROM tasks").fetchall()
        world.repo.upsert_wake(root_task_id="other", next_due_at=1.0)
        before = _commits(world.database)
        _finish(world)
        assert _commits(world.database) - before == 1
    assert _state(world) == ("done", 1, ["task.created", "agent_run.created", "agent_run.completed", "task_run.closed"])
    assert world.guarded == [world.made["task_id"], "finished"]


def test_the_run_stays_closed_when_the_task_account_cannot_be_written(world, monkeypatch):
    original = world.repo._append_event_conn

    def refuse(conn, *, event_type, **fields):
        original(conn, event_type=event_type, **fields)
        if event_type == "task_run.closed":
            raise ValueError("simulated")

    monkeypatch.setattr(world.repo, "_append_event_conn", refuse)
    _finish(world)
    assert _state(world) == ("done", 0, ["task.created", "agent_run.created", "agent_run.completed"])


def test_a_task_that_is_not_the_guarded_one_is_closed_behind_its_own_guard(world):
    _finish(world, task_id="another")
    assert _state(world)[:2] == ("done", 1)
    assert world.guarded == ["another", world.made["task_id"], "finished"]


@pytest.mark.parametrize("error", [TimeoutError("busy"), sqlite3.OperationalError("disk I/O error")])
def test_without_the_guard_both_accounts_are_still_written(world, monkeypatch, error):
    attempts = []

    def guard(task_id):
        attempts.append(task_id)
        if len(attempts) == 1:
            raise error
        return nullcontext(SimpleNamespace(finished=lambda: None))

    monkeypatch.setattr(world.agent.conversation_store.tasks, "transition_guard", guard)
    _finish(world)
    assert _state(world)[:2] == ("done", 1) and len(attempts) == 2


def test_the_sweep_is_told_only_after_the_commit(world, monkeypatch):
    seen = []
    monkeypatch.setattr(repository, "note_orphan_change", lambda _home: seen.append(_state(world)[:2]))
    _finish(world)
    assert seen == [("done", 1)]
