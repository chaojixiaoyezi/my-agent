"""按真实创建锁覆盖范围量文件和 SQLite 打开次数，等待使用可控时钟。"""

from __future__ import annotations

import builtins
import io
import json
import os
import sqlite3
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration import lifecycle
from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.concurrency import interrupt
from agent_py_agent.agent.concurrency.lock_order import LockLevel, held_locks
from agent_py_agent.agent.conversation import input_resource_retry
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import control_service
from agent_py_agent.agent.scheduler.repository import SchedulerStoreBusyError
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents import manager as managers
from agent_py_agent.agent.subagents.models import SubAgentTask


def _agent(folder, channel):
    folder.mkdir()
    local = channel == "local"
    config = AgentConfig(
        model_backend="echo", enable_plugins=False, max_subagents=256,
        my_agent_home=str(folder / "home"), my_agent_owner_provider=channel,
        my_agent_owner_kind="main" if local else "user", my_agent_owner_id="main" if local else "ou_synthetic",
        access_mode="full-access" if local else "workspace-write",
    )
    return SimpleAgent(config, folder)


def _inside_creation():
    return any(lock.level == LockLevel.CG for lock in held_locks())


@contextmanager
def _count_opens(monkeypatch):
    calls = Counter()

    def counted(fn, name):
        def call(*args, **kwargs):
            if _inside_creation() and not isinstance(args[0], int):
                calls[name] += 1
            return fn(*args, **kwargs)
        return call

    with monkeypatch.context() as patch:
        for module in (builtins, io, os):
            patch.setattr(module, "open", counted(module.open, "file"))
        patch.setattr(sqlite3, "connect", counted(sqlite3.connect, "sqlite"))
        yield calls


def _with_history(agent, size, *, root):
    manager = agent.subagents
    attrs = {"conversation_task_id": root} if root else {}
    parent = manager.create_run(goal="协调", allowed_tools=["create_subagents"], root_id=root, attributes=attrs)
    # 使用旧版平铺记录和正式运行索引。连同父代理共 size 条，所有旧孩子均已结束。
    index = manager.persistence.run_index
    with index.connect(write=True) as db:
        for ordinal in range(1, size):
            child = SubAgentTask(
                id=f"previous-{ordinal}", parent_id=parent.id, root_id=parent.root_id, owner=parent.owner,
                status="DONE", goal="旧任务", thought="", plan=[], depth=parent.depth + 1,
            )
            path = manager.workspace / child.id / "task.json"
            path.parent.mkdir()
            path.write_text(json.dumps(asdict(child)), encoding="utf-8")
            index.upsert(child, connection=db)
            parent.child_ids.append(child.id)
    manager.save(parent)
    agent._current_run_params = RunParams(run_id=parent.id, task_id=parent.root_id, task_attributes=attrs)
    return parent


@pytest.mark.parametrize(("channel", "root"), [("local", ""), ("feishu", "root")])
@pytest.mark.parametrize("contract", [False, True])
def test_create_subagents_opens_independent_of_siblings(
    tmp_path, monkeypatch, bind_test_subagent_run, channel, root, contract,
):
    monkeypatch.setattr(lifecycle, "auto_start_tasks", lambda *_: {"status": "deferred"})
    counts = []
    for size in (2, 200):
        agent = _agent(tmp_path / str(size), channel)
        parent = _with_history(agent, size, root=root)
        bind_test_subagent_run(agent, parent.id)
        item = {"goal": "新任务"}
        if contract:
            item["context_packs"] = [{"kind": "idempotency_contract", "contract": {
                "schema": "subagent_idempotency_contract.v1", "kind": "test",
                "idempotency_key": "dispatch", "scope_refs": ["result.md"],
            }}]
        with _count_opens(monkeypatch) as calls:
            result = CreateSubagentsTool(agent).execute({"items": [item]})
        assert result.ok, result.output
        (child_id,) = json.loads(result.output)["created_run_ids"]
        assert agent.subagents.load(parent.id).child_ids == [*parent.child_ids, child_id]
        assert calls["file"] and calls["sqlite"]
        counts.append((calls["file"], calls["sqlite"]))
        if contract:
            repeated = CreateSubagentsTool(agent).execute({"items": [item]})
            assert repeated.ok, repeated.output
            assert json.loads(repeated.output)["reused_run_ids"] == [child_id]
    assert counts[0] == counts[1], counts


def _fake_wait(monkeypatch):
    clock = SimpleNamespace(now=10.0)
    clock.monotonic = lambda: clock.now
    waits = []

    def advance(seconds):
        waits.append((seconds, _inside_creation()))
        clock.now += seconds

    monkeypatch.setattr(input_resource_retry, "time", clock)
    monkeypatch.setattr(managers, "time", clock)
    monkeypatch.setattr(interrupt, "wait_interruptibly", advance)
    return waits


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_create_subagents_waits_for_two_busy_scheduler_reads(tmp_path, monkeypatch, channel):
    agent = _agent(tmp_path / "workspace", channel)
    root = "srun_original"
    agent._current_run_params = RunParams(task_id=root, task_attributes={"conversation_task_id": root})
    reads = []
    waits = _fake_wait(monkeypatch)

    def active_run(run_id, *, include_clock):
        reads.append((run_id, include_clock, _inside_creation()))
        if len(reads) <= 2:
            raise SchedulerStoreBusyError("调度账本换代", error_code="SCHEDULER_STORE_BUSY",
                                          details={"effect_outcome": "not_started"})
        return {"run_id": run_id, "run_deadline_at": 4102444800.0}

    monkeypatch.setattr(agent.scheduler_repository, "get_active_run", active_run)
    result = CreateSubagentsTool(agent).execute({"items": [{"goal": "派一个孩子"}], "defer_start": True})
    assert result.ok, result.output
    (child,) = agent.subagents.list_runs()
    assert child.id == json.loads(result.output)["created_run_ids"][0]
    assert child.attributes["scheduled_run_deadline_at"] == 4102444800.0
    assert reads == [(root, False, False)] * 3
    assert waits == [(input_resource_retry.INPUT_RESOURCE_RETRY_INTERVAL_SECONDS, False)] * 2


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_prepare_main_task_stop_releases_goal_before_child_freeze(tmp_path, monkeypatch, channel):
    agent = _agent(tmp_path / "workspace", channel)
    store = agent.conversation_store
    thread = store.threads.create(canonical_user_id=agent.home_paths.owner_id)
    task = {"thread_id": thread.thread_id, "task_id": "root"}
    store.tasks.bind({**task, "status": "active"})
    store.goals.create({**task, "objective": "原任务"})
    original_guard = store.goals.transition_guard
    freeze = agent.prepare_request_subagent_stop
    held = []
    observed = []

    @contextmanager
    def goal_guard(thread_id):
        with original_guard(thread_id):
            held.append(thread_id)
            try:
                yield
            finally:
                held.pop()

    def observe(*args, **kwargs):
        observed.append((bool(held), _inside_creation(), store.goals.load(**task).status))
        return freeze(*args, **kwargs)

    monkeypatch.setattr(store.goals, "transition_guard", goal_guard)
    monkeypatch.setattr(agent, "prepare_request_subagent_stop", observe)
    active = control_service._GatewayRequestRecord(None, {"id": "root", "conversation_thread_id": thread.thread_id})
    scope = control_service.GatewayControlScope(agent.home_paths.owner_id, channel, "room")
    prepared = control_service._prepare_main_task_stop(agent, active, "root", scope)
    assert prepared.task_link.status == "interrupted"
    assert not prepared.preparation_errors
    assert observed == [(False, True, "paused")]
