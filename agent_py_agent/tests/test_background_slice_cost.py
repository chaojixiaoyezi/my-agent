"""线程片成本看结构计数，不拿机器负载或时钟抖动做验收门。"""
from __future__ import annotations

import builtins
import io
import os
import sqlite3
import time
from collections import Counter
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
    ConversationStore,
    background_claim,
    store_claims,
    store_wake_attempts,
)
from agent_py_agent.agent.conversation.models import BackgroundMainAgentReport
from agent_py_agent.agent.io.sqlite_scope import current_connection_scope, sqlite_connection_scope
from agent_py_agent.agent.runtime_db.recovery_guard import retire_parked_runtime_connections
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents import protocol
from agent_py_agent.agent.subagents.kernel import SubagentKernelMixin, SubagentKernelQuery
from agent_py_agent.agent.subagents.models import SubAgentTask
from agent_py_agent.tests.support.sqlite_cache import (
    isolated_sqlite_cache as isolated_sqlite_cache,
)

pytestmark = pytest.mark.usefixtures("isolated_sqlite_cache")


class _History(SubagentKernelMixin):
    """只替换持久任务枚举，快照、投影、队列、领取和结算都走原实现。"""

    def __init__(self, tasks, work):
        self.tasks = tasks
        self.work = work

    def list_runs(self):
        self.work["tasks"] += len(self.tasks)
        return self.tasks


def _history(size, thread):
    return [
        SubAgentTask(
            id=f"child-{i}", goal="test", thought="", plan=[], status="DONE",
            root_id="child-0", parent_id="child-0" if i else "", depth=int(i != 0),
            attributes={"conversation_thread_id": thread},
        )
        for i in range(size)
    ]


def _seed(repo, owner):
    # 同一 owner 的历史任务、执行和子代理行。计数窗口不包括造数或首次装表。
    with repo.transaction() as db:
        db.executemany(
            "INSERT INTO tasks(task_id,owner_id,thread_id,created_at,updated_at) VALUES(?,?,?,1,1)",
            ((f"task-{i}", owner, f"history-{i % 100}") for i in range(10_000)),
        )
        db.executemany(
            "INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at) VALUES(?,?,'done',1,1)",
            ((f"round-{i}", f"task-{i}") for i in range(10_000)),
        )
        db.executemany(
            "INSERT INTO agent_runs(agent_run_id,task_run_id,run_id,status,created_at,updated_at) "
            "VALUES(?,?,?,'done',1,1)",
            ((f"agent-{i}", f"round-{i}", f"child-{i}") for i in range(10_000)),
        )


def _count_io(patch, work):
    def counted(fn):
        def call(*args, **kwargs):
            work["files"] += 1
            return fn(*args, **kwargs)
        return call

    for module, name in ((os, "open"), (os, "scandir"), (os, "stat"), (io, "open"), (builtins, "open")):
        original = getattr(module, name)
        wrapper = counted(original)
        # 保持 os.* in supports_* 分支的真实行为。
        for capability in ("supports_dir_fd", "supports_fd", "supports_follow_symlinks"):
            funcs = getattr(os, capability)
            if original in funcs:
                patch.setattr(os, capability, funcs | {wrapper})
        patch.setattr(module, name, wrapper)

    connect = sqlite3.connect

    def counted_connect(path, *args, **kwargs):
        work["opens"] += 1
        if str(path).endswith("/runtime.db"):
            work["runtime"] += 1
        return connect(path, *args, **kwargs)

    class CountedRow(sqlite3.Row):
        def __new__(cls, *args):
            work["rows"] += 1
            return super().__new__(cls, *args)

    patch.setattr(sqlite3, "connect", counted_connect)
    patch.setattr(sqlite3, "Row", CountedRow)


def _identity():
    return {"pid": 1, "host_id": "fixture", "start_time": "fixture"}


@pytest.mark.parametrize(("provider", "user", "channel"), [
    ("local", "main", "internal"), ("feishu", "ou_fixture", "feishu"),
])
def test_thread_slice_work_does_not_follow_history(tmp_path, monkeypatch, provider, user, channel):
    for module in (store_claims, store_wake_attempts):
        monkeypatch.setattr(module, "build_process_identity", _identity)
        monkeypatch.setattr(module, "process_identity_is_live", lambda identity: identity == _identity())
    monkeypatch.setattr(background_claim, "_start_heartbeat", lambda *a, **kw: SimpleNamespace(stop=lambda: None))
    home = tmp_path / provider / user
    repo = RuntimeRepository(home / "runtime.db", instance_id="fixture")
    _seed(repo, user)
    store = ConversationStore(home / "conversations")
    work = Counter()
    manager = _History([], work)
    manager.runtime_db = repo
    paths = SimpleNamespace(owner_home_dir=home, owner_provider=provider, owner_id=user)
    agent = SimpleNamespace(root=home, config=AgentConfig(model_backend="echo"), subagents=manager, home_paths=paths)
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store)
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store})

    def run_once(request):
        # 不启模型或外发；四次真实短读与一条已预热的空插话查询。
        for index in (0, 5, 20, 9999):
            assert repo.get_task(f"task-{index}")["owner_id"] == user
        assert store.guidance.pending_report("agent_run", "current") == ([], [])
        return BackgroundMainAgentReport(
            request["thread_id"], request["task_id"], request["reason"], "ok",
            request["route_channel"], request["route_target"], request["now"],
        )

    monkeypatch.setattr(runtime, "run_once", run_once)
    measured = {"idle": [], "wake": []}
    try:
        _count_io(monkeypatch, work)
        for size in (10, 500, 5000):
            thread = store.threads.get_or_create({
                "canonical_user_id": user, "channel": channel, "channel_user_id": user,
                "channel_conversation_id": f"lane-{size}", "now": 10.0,
            }).thread_id
            manager.tasks = _history(size, thread)
            agent._current_run_params = SimpleNamespace(task_attributes={"conversation_thread_id": thread})
            assert scheduler.tick_thread(thread, now=11.0) == []
            assert store.guidance.pending_report("agent_run", "current") == ([], [])
            for mode in measured:
                if mode == "wake":
                    store.wakes.raise_signal({"thread_id": thread, "reason": "agent_event", "now": 12.0})
                work.clear()
                started = time.perf_counter()
                reports = scheduler.tick_thread(thread, now=13.0)
                elapsed = (time.perf_counter() - started) * 1000
                measured[mode].append(work.copy())
                print(provider, size, mode, f"{elapsed:.2f}ms", dict(work), flush=True)
                if mode == "idle":
                    assert reports == []
                else:
                    assert [r.route_channel for r in reports] == [channel]
                    assert not store.wakes.pending()
                    claim = store.claims.load(thread)
                    assert claim["status"] == "finished"
                    assert isinstance(claim["last_runtime_facts"]["tree_status_buckets"], dict)
    finally:
        retire_parked_runtime_connections(repo.db_path)
    for samples in measured.values():
        assert [s["tasks"] for s in samples] == [0, 0, 0]
        # 允许投影首次写/重开、租期变化，不能随着子代理数增长。
        for field, extra in (("files", 64), ("opens", 2), ("rows", 16)):
            assert max(s[field] for s in samples) <= samples[0][field] + extra
    # 每次 exact claim 复用或独立事务，普通读跨拍借回，不随历史增长。
    runtime_opens = [s["runtime"] for s in measured["wake"]]
    assert runtime_opens[0] <= 2 and all(count <= 1 for count in runtime_opens[1:])


def test_on_demand_lineage_uses_selected_rows_once(monkeypatch):
    tasks = _history(128, "thread")
    tasks[2].parent_id = tasks[1].id
    tasks[3].parent_id = tasks[4].id
    tasks[4].parent_id = tasks[3].id
    tasks[5].parent_id = "absent"
    tasks[6].parent_id = "other"
    tasks.append(SubAgentTask(id="other", goal="", thought="", plan=[]))
    manager = _History(tasks, Counter())
    reads = Counter()
    original = protocol._task_text

    def measured(task, field):
        reads[field] += 1
        return original(task, field)

    monkeypatch.setattr(protocol, "_task_text", measured)
    snapshot = manager.kernel_snapshot(SubagentKernelQuery(scope="conversation_thread", conversation_thread_id="thread"))
    rows = {row.run_id: row for row in snapshot.runs}
    assert len(rows) == 128 and "other" not in rows
    assert rows["child-2"].address["lineage"] == ["child-0", "child-1", "child-2"]
    assert rows["child-3"].address["lineage"] == ["child-4", "child-3"]
    assert rows["child-4"].address["lineage"] == ["child-3", "child-4"]
    for i in (5, 6):
        assert rows[f"child-{i}"].address["lineage"] == [f"child-{i}"]
    for row in rows.values():
        assert row.address == row.task_envelope["address"]
        assert row.address is not row.task_envelope["address"]
    assert reads["id"] < 16 * len(rows)
    reads.clear()
    shallow = manager.kernel_snapshot(SubagentKernelQuery(include_refs=False))
    assert all(not row.address and not row.task_envelope for row in shallow.runs)
    assert reads["id"] == 0


def test_repeated_quiet_scope_still_sees_appends(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "conversations")
    query = store.guidance.pending_report
    assert query("agent_run", "current") == ([], [])
    assert query("agent_run", "current") == ([], [])
    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("quiet query reopened a database"))
        assert query("agent_run", "current") == ([], [])
    entry = store.guidance.append({"target_type": "agent_run", "target_id": "current", "message": "test"})
    assert query("agent_run", "current") == ([entry], [])


def test_nested_tick_keeps_callers_scope_and_unwinds_on_error(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "conversations")
    agent = SimpleNamespace(config=AgentConfig(model_backend="echo"))
    scheduler = BackgroundMainAgentScheduler({"runtime": BackgroundMainAgentRuntime(agent=agent, store=store),
                                             "store": store})
    scopes = []

    def fail(**kwargs):
        scopes.append(current_connection_scope())
        raise ValueError("fixture")

    monkeypatch.setattr(scheduler, "_consume_ready_sources", fail)
    with sqlite_connection_scope(True):
        outer = current_connection_scope()
        with pytest.raises(ValueError, match="fixture"):
            scheduler.tick_thread("thread")
        assert scopes.pop() is outer is current_connection_scope()
    with pytest.raises(ValueError, match="fixture"):
        scheduler.tick_thread("thread")
    assert scopes.pop() is not None and current_connection_scope() is None
