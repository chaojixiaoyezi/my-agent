"""60-TUI 2.2 回归：子代理创建的模板/工具/规格准备在创建锁外完成，锁内只做版本 CAS 后物化；角色模板库按来源指纹缓存。

现场：create_subagents 中位 423 s、最慢 1,196 s；锁内对每个孩子整库重读解析模板，父回合收口在同一把锁后排队 973 s。
A18：创建代次只在持锁事务真实提交后推进；代次表有界，活动引用的身份不被淘汰，淘汰后重建绝不复用旧值。
"""

from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import orchestration_tools as module
from agent_py_agent.agent.conversation.agent_activity import parent_capability_request_boundary
from agent_py_agent.agent.subagents import coordination
from agent_py_agent.agent.subagents import role_templates as rt
from agent_py_agent.agent.subagents.coordination import (
    creation_generation,
    creation_guard_held,
    pinned_creation_generation,
    subagent_creation_guard,
)
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.models import SubAgentTask


def _prepared():
    return module.PreparedSubagentCreation([], [], [], {}, batch=True)


def _child(run_id: str, status: str = "RUNNING") -> SubAgentTask:
    return SubAgentTask(id=run_id, goal="work", thought="", plan=[], status=status, root_id="parent-1", parent_id="parent-1")


def _wire(monkeypatch, manager, calls, *, on_prepare=None):
    def prepare(_agent, _params):
        calls.append(("prepare", creation_guard_held(manager.workspace)))
        if on_prepare is not None:
            on_prepare(len([call for call in calls if call[0] == "prepare"]))
        return _prepared()

    def materialize(_agent, _prepared_creation):
        calls.append(("materialize", creation_guard_held(manager.workspace)))
        return module.ToolHandlerOutcome("create_subagents", True, "ok")

    monkeypatch.setattr(module, "_prepare_create_subagents", prepare)
    monkeypatch.setattr(module, "prepare_subagent_model_decision", lambda *args: None)
    monkeypatch.setattr(module, "_materialize_create_subagents", materialize)


def test_preparation_runs_outside_guard_and_unchanged_generation_commits_directly(tmp_path, monkeypatch):
    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    with manager.creation_guard():  # 稳态：锁文件已存在（首个事务建锁文件时代次必然变化，保守重备）
        pass
    calls = []
    _wire(monkeypatch, manager, calls)
    outcome = module.execute_create_subagents_service(SimpleNamespace(subagents=manager), {"items": []})
    assert outcome.ok
    assert calls == [("prepare", False), ("materialize", True)], "准备必须在锁外，代次未变时锁内不重备"


def test_concurrent_guarded_transaction_forces_reprepare_under_guard(tmp_path, monkeypatch):
    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    with manager.creation_guard():
        pass
    calls = []

    def other_transaction(count):
        if count == 1:  # 锁外准备期间另一个创建/停止事务真实提交（写入子代理索引）
            def commit():
                with manager.creation_guard():
                    manager.persistence.run_index.upsert(_child("run-other"))
            worker = threading.Thread(target=commit)
            worker.start()
            worker.join(5)

    _wire(monkeypatch, manager, calls, on_prepare=other_transaction)
    outcome = module.execute_create_subagents_service(SimpleNamespace(subagents=manager), {"items": []})
    assert outcome.ok
    # 541b91dfb 收窄创建锁：代次变了先退出锁、重钉代次后在锁外重新准备，再进锁核对代次后物化。
    assert calls == [("prepare", False), ("prepare", False), ("materialize", True)], "代次变了必须重新准备，且只在锁内物化"


def test_persistent_concurrent_transactions_force_reprepare_under_guard(tmp_path, monkeypatch):
    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    with manager.creation_guard():
        pass
    calls = []

    def other_transaction(count):
        if count <= 3:  # 每次锁外准备期间都有别的事务真实提交，锁外重备次数用尽
            def commit():
                with manager.creation_guard():
                    manager.persistence.run_index.upsert(_child(f"run-other-{count}"))
            worker = threading.Thread(target=commit)
            worker.start()
            worker.join(5)

    _wire(monkeypatch, manager, calls, on_prepare=other_transaction)
    outcome = module.execute_create_subagents_service(SimpleNamespace(subagents=manager), {"items": []})
    assert outcome.ok
    assert calls == [("prepare", False)] * 3 + [("prepare", True), ("materialize", True)], "锁外重备有界，最终在锁内重新准备"


def test_parent_closeout_never_queues_behind_create_preparation(tmp_path, monkeypatch):
    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    with manager.creation_guard():
        pass
    agent = SimpleNamespace(subagents=manager)
    calls, closeouts = [], []

    def parent_closeout(count):
        if count != 1:
            return
        # 锁外准备进行中：父回合收口的边界短事务取同一把创建锁，必须立即完成，不排在准备后面
        def closeout():
            started = time.monotonic()
            boundary = parent_capability_request_boundary(agent, "parent-1", "owner-1")
            closeouts.append((boundary, time.monotonic() - started))
        worker = threading.Thread(target=closeout)
        worker.start()
        worker.join(5)
        assert not worker.is_alive(), "父回合收口排在了创建准备后面"

    _wire(monkeypatch, manager, calls, on_prepare=parent_closeout)
    outcome = module.execute_create_subagents_service(agent, {"items": []})
    assert outcome.ok
    (boundary, elapsed), = closeouts
    assert boundary == {} and elapsed < 1.0
    assert calls == [("prepare", False), ("materialize", True)], "只读收口没有真实提交，不得迫使锁内重新准备"


def test_creation_generation_advances_only_on_real_commit(tmp_path):
    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    with manager.creation_guard():  # 稳态：锁文件已存在
        pass
    before = creation_generation(manager.workspace)
    with manager.creation_guard():
        with manager.creation_guard():  # 同线程重入不算新事务
            pass
        manager.persistence.run_index.active_counts()  # 只读事务
    assert creation_generation(manager.workspace) == before, "只读或空事务不推进代次"
    manager.persistence.run_index.upsert(_child("run-outside"))
    assert creation_generation(manager.workspace) == before, "锁外写者不在 CAS 覆盖范围内，不推进代次"
    with manager.creation_guard():
        manager.persistence.run_index.upsert(_child("run-inside"))
        inside = creation_generation(manager.workspace)
    after = creation_generation(manager.workspace)
    assert inside == before, "提交在退出锁时才宣告"
    assert after[0] > inside[0] and after[1] is not None and after[1] != inside[1]
    with manager.creation_guard():
        pass
    assert creation_generation(manager.workspace) == after, "提交标记随事务结束清除，下一个空事务不推进"


def test_creation_generation_table_is_bounded_and_keeps_active_identities(tmp_path, monkeypatch):
    monkeypatch.setattr(coordination, "_CREATION_GENERATIONS", OrderedDict())
    monkeypatch.setattr(coordination, "_CREATION_GENERATION_MAX_ENTRIES", 4)
    table = coordination._CREATION_GENERATIONS
    preparing, guarded, idle = tmp_path / "preparing", tmp_path / "guarded", tmp_path / "idle"
    for path in (preparing, guarded, idle):
        path.mkdir()
    stale = creation_generation(idle)  # 没有活动引用的旧读数
    with pinned_creation_generation(preparing) as pinned, subagent_creation_guard(guarded):
        held = creation_generation(guarded)
        for index in range(40):
            creation_generation(tmp_path / f"churn-{index}")
            assert len(table) <= 4, "代次表超出条数上界"
        assert creation_generation(preparing) == pinned, "锁外准备钉住的身份不被淘汰"
        assert creation_generation(guarded) == held, "持锁事务的身份不被淘汰"
        assert str(coordination._guard_path(idle)) not in table
    renewed = creation_generation(idle)
    assert renewed[0] > max(stale[0], pinned[0], held[0]), "淘汰后重建只取更大的新值，旧读数不会被当成未变"
    for index in range(8):
        creation_generation(tmp_path / f"later-{index}")
    assert len(table) <= 4
    assert str(coordination._guard_path(preparing)) not in table, "引用归还后条目回到可淘汰集合"


def _clear_template_cache():
    with rt._ROLE_TEMPLATE_STORE_CACHE_LOCK:
        rt._ROLE_TEMPLATE_STORE_CACHE.clear()


@pytest.fixture
def template_dir(tmp_path):
    _clear_template_cache()
    directory = tmp_path / "templates"
    directory.mkdir()
    yield directory
    _clear_template_cache()


def test_role_template_store_reuses_parse_until_a_source_changes(template_dir, monkeypatch):
    reads = []
    real = rt._load_template_file

    def counting(path, *args, **kwargs):
        reads.append(path.name)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(rt, "_load_template_file", counting)
    first = rt.load_role_template_store(template_dir)
    builtin_reads = len(reads)
    assert builtin_reads > 0
    second = rt.load_role_template_store(template_dir)
    assert len(reads) == builtin_reads, "来源未变不得重读解析模板文件"
    assert sorted(second.templates) == sorted(first.templates)
    second.templates.pop(next(iter(second.templates)))  # 已知调用方会改 store.templates：不得污染缓存
    assert sorted(rt.load_role_template_store(template_dir).templates) == sorted(first.templates)
    builtin = sorted(rt._builtin_template_paths())[0]
    payload = json.loads(builtin.read_text(encoding="utf-8"))
    payload["id"] = "opus60_extra_role"
    (template_dir / "extra.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    third = rt.load_role_template_store(template_dir)
    assert "opus60_extra_role" in third.templates, "新增模板文件必须立即可见"
    assert len(reads) > builtin_reads


def test_business_root_guards_overlap_but_project_barrier_excludes_them(tmp_path):
    from agent_py_agent.agent.common import json_io
    from agent_py_agent.agent.subagents.coordination import SubagentCreationGuardBusy

    if json_io.fcntl is None:
        pytest.skip("Windows falls back to the original mutually exclusive file gate")
    entered = threading.Event()
    release = threading.Event()

    def hold():
        with coordination.subagent_root_creation_guard(tmp_path, "root-a"):
            entered.set()
            assert release.wait(5)

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert entered.wait(5)
        with coordination.subagent_root_creation_guard(tmp_path, "root-b", blocking=False):
            with pytest.raises(RuntimeError, match="禁止升级"):
                with subagent_creation_guard(tmp_path, blocking=False):
                    raise AssertionError("upgrade unexpectedly succeeded")
        with pytest.raises(SubagentCreationGuardBusy):
            with coordination.subagent_root_creation_guard(tmp_path, "root-a", blocking=False):
                raise AssertionError("same-root transaction passed")
        with pytest.raises(SubagentCreationGuardBusy):
            with subagent_creation_guard(tmp_path, blocking=False):
                raise AssertionError("exclusive project barrier passed")
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive()


def test_root_commit_advances_only_its_generation_and_later_exclusive_fences_both(tmp_path):
    root_guard = coordination.subagent_root_creation_guard
    note = coordination.note_creation_commit
    with root_guard(tmp_path, "root-a"), pinned_creation_generation(tmp_path, root_id="root-b") as second:
        first = creation_generation(tmp_path, root_id="root-a")
        note(tmp_path)
    assert creation_generation(tmp_path, root_id="root-a") != first
    assert creation_generation(tmp_path, root_id="root-b") == second
    with subagent_creation_guard(tmp_path):
        note(tmp_path)
    assert creation_generation(tmp_path, root_id="root-b") != second


def test_direct_creation_publishes_under_authoritative_business_root(tmp_path):
    from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    agent = SimpleAgent(AgentConfig(model_backend="echo", max_subagents=10,
        my_agent_home=str(tmp_path / "home"), access_mode="full-access"), tmp_path)
    bound_root = "task-publish-scope"
    other = "task-independent"
    agent._current_run_params = RunParams(task_id=bound_root, task_attributes={"conversation_task_id": bound_root})
    workspace = agent.subagents.workspace
    before = creation_generation(workspace, root_id=bound_root)
    with pinned_creation_generation(workspace, root_id=other) as independent:
        result = module.CreateSubagentsTool(agent).execute({
            "items": [{"goal": "根范围内的可核验子任务"}], "defer_start": True,
        })
        assert result.ok, result.output
        assert creation_generation(workspace, root_id=bound_root) != before
        assert creation_generation(workspace, root_id=other) == independent
    child = agent.subagents.list_runs_for_root_report(bound_root).runs[0]
    assert (child.root_id, child.parent_id) == (bound_root, bound_root)
