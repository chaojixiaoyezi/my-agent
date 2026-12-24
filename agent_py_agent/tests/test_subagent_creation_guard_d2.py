"""从取得 CG 排他文件锁到交还文件锁，含两次代次发布和退出镜像。"""

from __future__ import annotations

import errno
import json
import os
import sys
import threading
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.gateway_parts import control_service
from agent_py_agent.agent.memory_archive.task_workspace import subagent_task_workspace_paths
from agent_py_agent.agent.runtime_db.operations import directory_id_for_opaque
from agent_py_agent.agent.subagents import coordination
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    resolve_owner_home_location,
)
from agent_py_agent.tests.support.sqlite_cache import (
    isolated_sqlite_cache as isolated_sqlite_cache,
)
from agent_py_agent.tests.test_subagent_creation_guard_io import _agent, _with_history

pytestmark = pytest.mark.usefixtures("isolated_sqlite_cache")


@contextmanager
def _audit_guard(monkeypatch):
    thread = threading.current_thread()
    calls = Counter()
    original_lock, sync = coordination.locked_json_path, os.fsync
    active = False

    def audit(event, args):
        if not active or threading.current_thread() is not thread:
            return
        if event == "open" and not isinstance(args[0], int):
            calls["open"] += 1
        elif event == "os.rename":
            calls["replace"] += 1

    def counted_sync(fd):
        if active and threading.current_thread() is thread:
            calls["fsync"] += 1
        return sync(fd)

    @contextmanager
    def measured(*args, **kwargs):
        nonlocal active
        with original_lock(*args, **kwargs) as lock:
            if threading.current_thread() is not thread:
                yield lock
                return
            active = True
            try:
                yield lock
            finally:
                active = False

    sys.addaudithook(audit)
    with monkeypatch.context() as patch:
        patch.setattr(coordination, "locked_json_path", measured)
        patch.setattr(os, "fsync", counted_sync)
        yield calls


def _create(agent, root="fresh"):
    agent._current_run_params = RunParams(task_id=root, task_attributes={"conversation_task_id": root})
    return CreateSubagentsTool(agent).execute({"items": [{"goal": "归纳材料"}], "defer_start": True})


def _created(agent, result):
    assert result.ok, result.output
    (child_id,) = json.loads(result.output)["created_run_ids"]
    child = agent.subagents.load(child_id)
    assert agent.conversation_store.threads.load(child.agent_thread_id) is not None
    assert child.attributes["runtime_authority"]["agent_run_id"] == (
        agent.subagents.runtime_db.agent_run_for_run_id(child_id)["agent_run_id"]
    )
    assert agent.subagents.persistence.run_index.pending_record(child_id) is None
    for folder in (agent.subagents.workspace / child_id, Path(child.task_dir)):
        for name in ("task.json", "run.json"):
            locator = json.loads((folder / name).read_text())
            assert Path(locator["canonical_state_ref"]) == Path(child.task_dir) / "canonical_state.json"
    assert json.loads(Path(child.checkpoint_json).read_text())["checkpoint_ref"] == child.checkpoint_json
    assert child.daily_ledger_last_event_id in Path(child.daily_ledger_file).read_text()
    assert child_id in Path(child.task_workspace_state_json).read_text()
    return child


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_first_child_publication_budget(tmp_path, monkeypatch, capsys, channel):
    samples = []
    for size in (2, 200):
        agent = _agent(tmp_path / str(size), channel)
        _with_history(agent, size, root="other")
        with _audit_guard(monkeypatch) as calls:
            result = _create(agent)
        _created(agent, result)
        samples.append(calls)
        with capsys.disabled():
            print(f"\n{channel} {size} 创建 {dict(calls)}")
    assert samples[0] == samples[1]
    assert 0 < calls["fsync"] <= 5 and 0 < calls["replace"] <= 5 and 0 < calls["open"] <= 40, calls


@pytest.mark.parametrize("mounted", ["thread", "run", "locator"])
@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_first_child_publishes_on_each_destination_device(tmp_path, monkeypatch, mounted, channel):
    # 只模拟当前 owner 的目录挂在不同设备；文件、授权库与创建事务仍真实运行。
    folder = tmp_path / "workspace"
    home = folder / "home"
    identity = OwnerIdentity.local_main() if channel == "local" else OwnerIdentity.provider_user(channel, "ou_synthetic")
    owner_home = resolve_owner_home_location(home, identity).owner_home_dir
    agent = _agent(folder, channel, conversation_workspace=str(owner_home / "conversations-volume"),
                   subagent_workspace=str(owner_home / "subagents-volume"))
    manager = agent.subagents
    stage = manager.base_service.stage_run
    destinations = {}
    published = set()
    cross_device = []

    def record_destinations(prepared, stack):
        task = prepared.task
        storage = agent.conversation_store.storage
        paths = subagent_task_workspace_paths(manager.workspace, task)
        destinations.update(
            thread=storage.thread_path(task.agent_thread_id),
            run=paths.agent_adapter_dir,
            locator=manager.workspace / directory_id_for_opaque(task.id, kind="run_id"),
        )
        assert all(path.is_relative_to(owner_home) for path in destinations.values())
        assert len({path.parent for path in destinations.values()}) == 3
        return stage(prepared, stack)

    def device(path):
        for kind, target in destinations.items():
            if kind != "locator" and path.is_relative_to(target.parent):
                return kind if kind == mounted else "owner"
        if "locator" in destinations and path.is_relative_to(destinations["locator"].parent):
            return "locator" if mounted == "locator" else "owner"
        return "owner"

    def enforce_device(operation):
        def rename(source, target, **kwargs):
            source_path, target_path = Path(os.fsdecode(source)), Path(os.fsdecode(target))
            if source_path.is_absolute() and target_path.is_absolute():
                for kind, destination in destinations.items():
                    if target_path == destination:
                        if device(source_path) != device(target_path):
                            cross_device.append(kind)
                            raise OSError(errno.EXDEV, os.strerror(errno.EXDEV), source, None, target)
                        assert coordination.holds_any_creation_guard()
                        published.add(kind)
            return operation(source, target, **kwargs)
        return rename

    monkeypatch.setattr(manager.base_service, "stage_run", record_destinations)
    monkeypatch.setattr(os, "replace", enforce_device(os.replace))
    monkeypatch.setattr(os, "rename", enforce_device(os.rename))
    result = _create(agent)
    assert result.ok, (mounted, cross_device, result.output)
    _created(agent, result)
    assert published == {"thread", "run", "locator"} and cross_device == []


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_stop_freezes_both_children_without_writing_workspaces_in_guard(tmp_path, monkeypatch, capsys, channel):
    from agent_py_agent.agent.memory_archive import task_workspace

    agent = _agent(tmp_path / "stop", channel)
    store = agent.conversation_store
    store.threads.create(canonical_user_id=agent.home_paths.owner_id, workspace_root=str(tmp_path))
    children = [_created(agent, _create(agent)) for _ in range(2)]
    link = store.tasks.load("fresh")
    task = {"task_id": "fresh", "thread_id": link.thread_id}
    if store.goals.load(**task) is None:
        store.goals.create({**task, "objective": "原任务"})
    active = control_service._GatewayRequestRecord(None, {
        "id": "fresh", "conversation_thread_id": link.thread_id, "conversation_task_link_status": link.status,
    })
    scope = control_service.GatewayControlScope(agent.home_paths.owner_id, channel, "room")
    inside = []

    def observe(fn):
        def call(*args, **kwargs):
            if coordination.holds_any_creation_guard():
                inside.append(fn.__name__)
            return fn(*args, **kwargs)
        return call

    actions = agent.subagents.actions
    monkeypatch.setattr(actions, "_append_task_work_log", observe(actions._append_task_work_log))
    monkeypatch.setattr(task_workspace, "ensure_agent_run_workspace", observe(task_workspace.ensure_agent_run_workspace))
    with _audit_guard(monkeypatch) as calls:
        prepared = control_service._prepare_main_task_stop(agent, active, "fresh", scope)
    with capsys.disabled():
        print(f"\n{channel} 停止 {dict(calls)}")
    assert calls["open"] and prepared.task_link.status == "interrupted" and not prepared.preparation_errors
    assert not prepared.resources.unconfirmed and len(prepared.resources.children.stops) == 2
    for child in children:
        assert agent.subagents.load(child.id).status == "CANCELLED"
        assert "CANCELLED" in Path(child.work_log_file).read_text()
        assert json.loads(Path(child.agent_run_state_json).read_text())["status"] == "CANCELLED"
    assert inside == []


def _assert_unpublished(agent, record):
    manager = agent.subagents
    run_id = record["id"]
    with pytest.raises(FileNotFoundError):
        manager.load(run_id)
    report = manager.list_runs_report()
    assert not report.load_errors and run_id not in {task.id for task in report.runs}
    assert manager.runtime_db.agent_run_for_run_id(run_id) is None
    assert manager.persistence.run_index.pending_record(run_id) is None
    with manager.persistence.run_index.committed() as db:
        assert not db.execute("SELECT 1 FROM runs WHERE run_id=?", (run_id,)).fetchone()
    assert not Path(record["task_dir"]).exists()
    assert not (manager.workspace / run_id / "task.json").exists()
    assert agent.conversation_store.threads.load(record["agent_thread_id"]) is None
    for key in ("daily_ledger_file", "task_workspace_state_json", "task_workspace_timeline_jsonl"):
        path = Path(record[key])
        assert not path.exists() or run_id not in path.read_text()


def _capture_staging(monkeypatch, manager):
    stage_run = manager.base_service.stage_run
    staged = []

    def observe(prepared, stack):
        result = stage_run(prepared, stack)
        staged.append(result)
        return result

    monkeypatch.setattr(manager.base_service, "stage_run", observe)
    return staged


def _assert_staging_removed(staged):
    assert staged
    for prepared in staged:
        assert not prepared.initial.pending.exists()
        assert not prepared.initial.locator_stage.parent.exists()
        if prepared.thread is not None and prepared.thread.path is not None:
            assert not prepared.thread.path.parent.exists()


@pytest.mark.parametrize("fault", ["generation", "publish"])
@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_lost_creation_does_not_publish_prepared_files(tmp_path, monkeypatch, fault, channel):
    agent = _agent(tmp_path / "conflict", channel)
    manager = agent.subagents
    _created(agent, _create(agent, "other"))
    preparations = _capture_staging(monkeypatch, manager)
    original = manager.root_creation_guard
    staged = []

    @contextmanager
    def interleave(root):
        if not staged:
            (prepared,) = preparations
            canonical = prepared.initial.pending / "run" / "canonical_state.json"
            record = json.loads(canonical.read_text())
            staged.append((canonical, record))
            assert (canonical.parent / "reports" / "checkpoint.json").is_file()
            _assert_unpublished(agent, record)
            if fault == "generation":
                # 同一根抢先用尽唯一名额。旧批次必须退出，重备也不能越过容量检查。
                with original(root):
                    manager.create_run(goal="抢先提交", parent_id=root, root_id=root, attributes={"conversation_task_id": root})
            else:
                # 发布源在核对通过后消失，实际 rename 失败。
                canonical.parent.rename(canonical.parent.with_name("interrupted"))
        with original(root):
            yield

    with monkeypatch.context() as patch:
        patch.setattr(agent.config, "max_subagents", 1)
        patch.setattr(manager, "root_creation_guard", interleave)
        result = _create(agent)
    assert not result.ok
    ((canonical, record),) = staged
    assert not canonical.exists()
    _assert_staging_removed(preparations)
    _assert_unpublished(agent, record)
    assert _created(agent, _create(agent)).id != record["id"]


@pytest.mark.parametrize("changed", [False, True])
def test_final_generation_check_only_publishes_matching_staged_run(tmp_path, monkeypatch, changed):
    from agent_py_agent.agent.agent_core import orchestration_tools

    agent = _agent(tmp_path / "churn", "local")
    manager = agent.subagents
    prepare = orchestration_tools._prepare_create_subagents
    checked = []
    preparations = _capture_staging(monkeypatch, manager)

    def compete(agent, params):
        if not coordination.holds_any_creation_guard():
            # 每次锁外准备都遇到一次真实提交，直至原有的最后一次锁内复核。
            with manager.creation_guard():
                manager.create_run(goal="其它任务", root_id="other")
        else:
            canonical = preparations[-1].initial.pending / "run" / "canonical_state.json"
            checked.append(json.loads(canonical.read_bytes()))
            if changed:
                params = {**params, "items": [{"goal": "更新后的派工"}]}
        return prepare(agent, params)

    monkeypatch.setattr(orchestration_tools, "_prepare_create_subagents", compete)
    result = _create(agent)
    assert len(checked) == 1, result.output
    _assert_staging_removed(preparations)
    if changed:
        assert not result.ok and result.effect_outcome == "not_started"
        _assert_unpublished(agent, checked[0])
    else:
        assert _created(agent, result).id == checked[0]["id"]
