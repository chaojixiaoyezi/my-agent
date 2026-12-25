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
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration import lifecycle
from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.common import settled_files
from agent_py_agent.agent.concurrency import interrupt
from agent_py_agent.agent.concurrency.lock_order import LockLevel, held_locks
from agent_py_agent.agent.conversation import input_resource_retry
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import control_service
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.scheduler.repository import SchedulerStoreBusyError
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents import manager as managers
from agent_py_agent.agent.subagents.models import SubAgentTask


def _agent(folder, channel, **paths):
    folder.mkdir()
    local = channel == "local"
    config = AgentConfig(
        model_backend="echo", enable_plugins=False, max_subagents=256,
        my_agent_home=str(folder / "home"), my_agent_owner_provider=channel,
        my_agent_owner_kind="main" if local else "user", my_agent_owner_id="main" if local else "ou_synthetic",
        access_mode="full-access" if local else "workspace-write", **paths,
    )
    return SimpleAgent(config, folder)


def _inside_creation():
    return any(lock.level == LockLevel.CG for lock in held_locks())


@contextmanager
def _count_opens(monkeypatch, *, observed_paths=None):
    calls = Counter()

    def counted(fn, name):
        def call(*args, **kwargs):
            if _inside_creation() and not isinstance(args[0], int):
                calls[name] += 1
                if observed_paths is not None:
                    observed_paths.append((name, args[0]))
            return fn(*args, **kwargs)
        return call

    # 进程级空闲缓存只有 96 个名额。同批前面的文件留下多少连接，决定锁内多少次借用要重新打开；
    # 每次都从空缓存起量，两种规模才可比。
    sqlite_pool.retire_idle_connections(now=float("inf"))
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
    # 权限文件两秒内刚写过就重读、放稳了就不再读：准备 200 条历史更慢，正好跨过两秒。两种规模都按“刚写过”量。
    monkeypatch.setattr(settled_files, "_was_settled", lambda *_: False)
    counts, categories = [], {}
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
        discovered = []
        with _count_opens(monkeypatch, observed_paths=discovered) as calls:
            result = CreateSubagentsTool(agent).execute({"items": [item]})
        # 只记录锁内原已有的打开，锁外出分类，失败时不打印路径。
        categories[size] = Counter((api, Path(os.fsdecode(path)).suffix or "(无扩展名)") for api, path in discovered)
        assert result.ok, result.output
        (child_id,) = json.loads(result.output)["created_run_ids"]
        assert agent.subagents.load(parent.id).child_ids == [*parent.child_ids, child_id]
        assert calls["file"] and calls["sqlite"]
        counts.append((calls["file"], calls["sqlite"]))
        if contract:
            repeated = CreateSubagentsTool(agent).execute({"items": [item]})
            assert repeated.ok, repeated.output
            assert json.loads(repeated.output)["reused_run_ids"] == [child_id]
    assert counts[0] == counts[1], {"totals": counts, "open_categories": categories}


def _fake_wait(monkeypatch):
    clock = SimpleNamespace(now=10.0)
    clock.monotonic = lambda: clock.now
    clock.time = lambda: 1_800_000_000.0 + clock.now
    waits = []

    def advance(seconds):
        waits.append((seconds, _inside_creation()))
        clock.now += seconds

    monkeypatch.setattr(input_resource_retry, "time", clock)
    monkeypatch.setattr(managers, "time", clock)
    monkeypatch.setattr(interrupt, "wait_interruptibly", advance)
    return waits


@pytest.mark.parametrize("channel", ["local", "feishu"])
@pytest.mark.parametrize("recursive", [False, True])
def test_create_subagents_waits_for_two_busy_scheduler_reads(
    tmp_path, monkeypatch, channel, recursive, bind_test_subagent_run,
):
    agent = _agent(tmp_path / "workspace", channel)
    root = "srun_original"
    attrs = {"conversation_task_id": root}
    agent._current_run_params = RunParams(task_id=root, task_attributes=attrs)
    params = {"items": [{"goal": "派一个孩子"}]}
    if recursive:
        monkeypatch.setattr(agent.scheduler_repository, "get_active_run", lambda run_id, **_: {"run_id": run_id})
        parent = agent.subagents.create_run(goal="协调", allowed_tools=["create_subagents"], root_id=root, attributes=attrs)
        agent._current_run_params = RunParams(run_id=parent.id, task_id=root, task_attributes=attrs)
        bind_test_subagent_run(agent, parent.id)
        monkeypatch.setattr(lifecycle, "auto_start_tasks", lambda *_: {"status": "deferred"})
    else:
        params["defer_start"] = True
    reads = []
    waits = _fake_wait(monkeypatch)

    def active_run(run_id, *, include_clock):
        reads.append((run_id, include_clock, _inside_creation()))
        if len(reads) <= 2:
            raise SchedulerStoreBusyError("调度账本换代", error_code="SCHEDULER_STORE_BUSY",
                                          details={"effect_outcome": "not_started"})
        return {"run_id": run_id, "run_deadline_at": 4102444800.0}

    # 合成的活跃账本有可核对的稳定代次。另测换代和撤销。
    monkeypatch.setattr(agent.scheduler_repository, "_claim_store_generation", lambda: "stable")
    monkeypatch.setattr(agent.scheduler_repository, "get_active_run", active_run)
    result = CreateSubagentsTool(agent).execute(params)
    assert result.ok, result.output
    (child_id,) = json.loads(result.output)["created_run_ids"]
    child = agent.subagents.load(child_id)
    expected_ids = {child_id, parent.id} if recursive else {child_id}
    assert {run.id for run in agent.subagents.list_runs()} == expected_ids
    if recursive:
        assert agent.subagents.load(parent.id).child_ids == [child_id]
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


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_new_root_cost_and_projection_boundary(tmp_path, monkeypatch, channel):
    from pathlib import Path

    from agent_py_agent.agent.conversation.thread_read_index import ThreadReadIndex
    from agent_py_agent.agent.subagents import manager_work_orders

    documents = manager_work_orders._write_if_missing
    publish = ThreadReadIndex.publish
    observations = []

    def record(fn, name):
        def call(*args, **kwargs):
            observations.append((name, _inside_creation()))
            return fn(*args, **kwargs)
        return call

    monkeypatch.setattr(manager_work_orders, "_write_if_missing", record(documents, "work_order"))
    monkeypatch.setattr(ThreadReadIndex, "publish", record(publish, "thread"))
    counts = []
    for size in (2, 200):
        agent = _agent(tmp_path / str(size), channel)
        _with_history(agent, size, root="existing")
        agent._current_run_params = RunParams(task_id="fresh", task_attributes={"conversation_task_id": "fresh"})
        observations.clear()
        with _count_opens(monkeypatch) as calls:
            result = CreateSubagentsTool(agent).execute({"items": [{"goal": "另一会话"}], "defer_start": True})
        assert result.ok, result.output
        assert set(observations) == {("work_order", False), ("thread", False)}
        child = agent.subagents.load(json.loads(result.output)["created_run_ids"][0])
        assert json.loads(Path(child.checkpoint_json).read_text())["run_id"] == child.id
        assert Path(child.work_log_file).is_file()
        counts.append((calls["file"], calls["sqlite"]))
    assert counts[0] == counts[1], counts


def test_changed_scheduler_generation_revokes_prefetched_run(tmp_path, monkeypatch):
    agent = _agent(tmp_path / "workspace", "feishu")
    root = "srun_original-continue-abcdef12"
    agent._current_run_params = RunParams(task_id=root, task_attributes={"conversation_task_id": root})
    reads = []

    def active_run(run_id, *, include_clock):
        reads.append((run_id, include_clock, _inside_creation()))
        return {"run_id": run_id, "cancel_requested_at": 1.0 if _inside_creation() else None}

    repository = agent.scheduler_repository
    monkeypatch.setattr(repository, "_claim_store_generation", lambda: "new" if _inside_creation() else "old")
    monkeypatch.setattr(repository, "get_active_run", active_run)
    result = CreateSubagentsTool(agent).execute({"items": [{"goal": "撤销后不得发表"}], "defer_start": True})
    assert not result.ok
    assert reads == [("srun_original", False, False), ("srun_original", False, True)]
    assert agent.subagents.list_runs() == []


def test_scheduler_wait_is_interruptible_before_publication(tmp_path, monkeypatch):
    from agent_py_agent.agent.common.cancellation import CancellationToken, bind_cancellation_token

    agent = _agent(tmp_path / "workspace", "local")
    root = "srun_cancel"
    agent._current_run_params = RunParams(task_id=root, task_attributes={"conversation_task_id": root})
    token = CancellationToken()
    reads = []

    def busy(run_id, *, include_clock):
        reads.append((run_id, include_clock, _inside_creation()))
        raise SchedulerStoreBusyError("事务占用", error_code="SCHEDULER_STORE_BUSY",
                                      details={"effect_outcome": "not_started"})

    monkeypatch.setattr(agent.scheduler_repository, "get_active_run", busy)
    monkeypatch.setattr(interrupt, "wait_interruptibly", lambda _: token.cancel())
    with bind_cancellation_token(token):
        result = CreateSubagentsTool(agent).execute({"items": [{"goal": "等待被取消"}], "defer_start": True})
    assert not result.ok
    assert reads == [(root, False, False)]
    assert json.loads(result.output)["status"] == "cancelled"
    assert agent.subagents.list_runs() == []


def test_recursive_advice_reads_original_children_outside_creation(
    tmp_path, monkeypatch, bind_test_subagent_run,
):
    from agent_py_agent.agent.subagents.services.hierarchy import qa_scheduler

    agent = _agent(tmp_path / "workspace", "feishu")
    parent = _with_history(agent, 200, root="root")
    parent.attributes["required_qa_roles"] = ["tester"]
    agent.subagents.save(parent)
    bind_test_subagent_run(agent, parent.id)
    monkeypatch.setattr(lifecycle, "auto_start_tasks", lambda *_: {"status": "deferred"})
    load = qa_scheduler._load_child_for_qa_scan
    seen = []

    def observe(manager, run_id):
        seen.append((run_id, _inside_creation()))
        return load(manager, run_id)

    monkeypatch.setattr(qa_scheduler, "_load_child_for_qa_scan", observe)
    result = CreateSubagentsTool(agent).execute({"items": [{"goal": "执行新工作"}]})
    assert result.ok, result.output
    assert seen and all(run_id in parent.child_ids and not locked for run_id, locked in seen)
    assert "tester" in json.loads(result.output)["quality_advice"]["suggested_roles"]


@pytest.mark.parametrize(("effective", "declared", "can_spawn"), [
    ("worker", "worker", False),
    ("worker", "coordinator", True),
    ("coordinator", "worker", True),
])
def test_recursive_tool_policy_uses_one_template_store(monkeypatch, effective, declared, can_spawn):
    from agent_py_agent.agent.subagents import role_templates
    from agent_py_agent.agent.subagents.services.hierarchy.scheduler_models import (
        HierarchyChildSpec,
    )
    from agent_py_agent.agent.subagents.services.hierarchy.tool_policy import (
        ToolPolicyRequest,
        scheduled_child_tools,
    )

    fingerprint = role_templates._template_sources_fingerprint
    reads = []

    def observe(directories, excluded):
        reads.append(tuple(directories))
        return fingerprint(directories, excluded)

    monkeypatch.setattr(role_templates, "_template_sources_fingerprint", observe)
    spec = HierarchyChildSpec(goal="核对工具权限", role=declared)
    request = ToolPolicyRequest(["read_file", "create_subagents"], spec, [], role=effective)
    tools = scheduled_child_tools(request)
    assert "read_file" in tools
    assert ("create_subagents" in tools) is can_spawn
    assert len(reads) == 1
    reads.clear()
    assert role_templates.template_for_role_identity(effective).id == effective
    assert len(reads) == 1
