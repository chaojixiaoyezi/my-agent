"""60-TUI 2.2 回归：子代理创建的模板/工具/规格准备在创建锁外完成，锁内只做版本 CAS 后物化；角色模板库按来源指纹缓存。

现场：create_subagents 中位 423 s、最慢 1,196 s；锁内对每个孩子整库重读解析模板，父回合收口在同一把锁后排队 973 s。
A18：创建代次只在持锁事务真实提交后推进；代次表有界，活动引用的身份不被淘汰，淘汰后重建绝不复用旧值。
"""

from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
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



@pytest.mark.parametrize("root", ["", "task-publish-scope"])
def test_durable_child_projection_leaves_creation_barriers_available(tmp_path, monkeypatch, root):
    from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
    from agent_py_agent.agent.common.cancellation import CancellationToken, bind_cancellation_token
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.subagents.cancellation import (
        CancelSubagentTaskRequest,
        cleanup_subagent_tree,
        prepare_subagent_stops,
    )
    from agent_py_agent.agent.subagents.services.persistence import projections

    agent = SimpleAgent(AgentConfig(model_backend="echo", max_subagents=10,
        my_agent_home=str(tmp_path / "home"), access_mode="full-access"), tmp_path)
    manager = agent.subagents
    entered, release = threading.Event(), threading.Event()
    cancellation = CancellationToken()
    monkeypatch.setattr(manager.persistence, "_ensure_projection_replay", lambda **_kwargs: None)
    results, staged = [], []
    real_sync = projections.sync_derived_projections
    real_lock = projections._enter_publication_lock
    stop_locks = []

    def stalled(manager, task, *args, **kwargs):
        if threading.current_thread() is worker:
            staged.append(task)
            entered.set()
            assert release.wait(5)
        return real_sync(manager, task, *args, **kwargs)

    def observe_lock(*args, **kwargs):
        if threading.current_thread().name.startswith("stop-subagent"):
            stop_locks.append(coordination.holds_any_creation_guard())
        return real_lock(*args, **kwargs)

    monkeypatch.setattr(projections, "sync_derived_projections", stalled)
    monkeypatch.setattr(projections, "_enter_publication_lock", observe_lock)

    def create():
        if root:
            agent._current_run_params = RunParams(task_id=root, task_attributes={"conversation_task_id": root})
        return module.CreateSubagentsTool(agent).execute({
            "items": [{
                "goal": "子任务",
                "context_packs": [{
                    "kind": "idempotency_contract",
                    "contract": {
                        "schema": "subagent_idempotency_contract.v1", "kind": "test",
                        "idempotency_key": "projection-test", "scope_refs": ["output/result.md"],
                    },
                }],
            }],
            "defer_start": True,
        })

    def create_with_cancellation():
        with bind_cancellation_token(cancellation):
            results.append(create())

    worker = threading.Thread(target=create_with_cancellation)
    worker.start()
    try:
        assert entered.wait(5)
        (child,) = staged
        with manager.creation_guard(blocking=False):
            report = manager.list_runs_for_root_report(root or child.root_id)
            assert report.complete and not report.pending_ids
            assert [task.id for task in report.runs] == [child.id]
        duplicate = create()
        assert duplicate.ok
        payload = json.loads(duplicate.output)
        assert payload["created_run_ids"] == [] and payload["reused_run_ids"] == [child.id]
        def stop():
            # 上层调用方也可能持有排他 CG；内层退出不能提前发表。
            with manager.creation_guard():
                batch = prepare_subagent_stops(
                    agent, [CancelSubagentTaskRequest(child, "测试取消", kill_process=False)], include_descendants=False,
                )
            return cleanup_subagent_tree(batch, child.id)

        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="stop-subagent") as executor:
            stopped = executor.submit(stop)
            try:
                assert stopped.result(timeout=5)["ok"]
                assert stop_locks == []
                assert manager.load(child.id).status == "CANCELLED"
                independent_root = "task-independent-projection"
                with manager.root_creation_guard(independent_root, blocking=False):
                    independent = manager.create_run(goal="并发独立根", root_id=independent_root)
                assert manager.load(independent.id).root_id == independent_root
                cancellation.cancel("测试取消")
            finally:
                release.set()
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert len(results) == 1 and results[0].error_code == "CANCELLED"
    latest = manager.load(child.id)
    assert latest.status == "CANCELLED" and latest.state_revision > child.state_revision
    assert projections.replay_pending_projections(manager)["replayed"] == 1
    assert projections._published_revision(manager.workspace, child.id) == latest.state_revision


def test_late_creation_cannot_overwrite_cancelled_views_after_watermark_write_failure(tmp_path, monkeypatch):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.subagents.cancellation import (
        CancelSubagentTaskRequest,
        cancel_subagent_task,
    )
    from agent_py_agent.agent.subagents.services.persistence import projections
    from agent_py_agent.agent.subagents.services.persistence import service as persistence

    agent = SimpleAgent(AgentConfig(model_backend="echo", max_subagents=10,
        my_agent_home=str(tmp_path / "home"), access_mode="full-access"), tmp_path)
    manager = agent.subagents
    entered, release = threading.Event(), threading.Event()
    staged, failed = [], []
    real_publish = persistence.publish_derived_projections
    real_watermark = projections._record_published_revision

    def delay_first_publish(manager, task, *args, **kwargs):
        if threading.current_thread().name.startswith("late-creation"):
            staged.append(task)
            entered.set()
            assert release.wait(5)
        return real_publish(manager, task, *args, **kwargs)

    def fail_cancel_watermark_once(workspace, key, revision):
        if staged and key == staged[0].id and revision > staged[0].state_revision and not failed:
            failed.append(revision)
            raise OSError("injected watermark write failure")
        return real_watermark(workspace, key, revision)

    def read_views(child):
        status = json.loads(Path(child.status_report_json).read_text(encoding="utf-8"))
        owner_view = Path(manager.owner_home_dir) / "agents" / child.id / "state.json"
        owner_state = json.loads(owner_view.read_text(encoding="utf-8"))
        return status["state"], owner_state["status"]

    monkeypatch.setattr(persistence, "publish_derived_projections", delay_first_publish)
    monkeypatch.setattr(projections, "_record_published_revision", fail_cancel_watermark_once)
    # 保持失败和迟到发表之间的交错，最后由真实重放接管新版登记。
    monkeypatch.setattr(manager.persistence, "_ensure_projection_replay", lambda **_kwargs: None)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="late-creation") as executor:
        created = executor.submit(manager.create_run, goal="待取消子任务")
        try:
            assert entered.wait(5)
            (child,) = staged
            assert cancel_subagent_task(agent, CancelSubagentTaskRequest(child, "测试取消", kill_process=False))["ok"]
            cancelled_revision = manager.load(child.id).state_revision
            assert projections.replay_pending_projections(manager)["errors"] == 1
            assert failed == [cancelled_revision]
            assert projections._published_revision(manager.workspace, child.id) == 0
            assert read_views(child) == ("CANCELLED", "CANCELLED")
        finally:
            release.set()
        assert created.result(timeout=5).id == child.id
    assert read_views(child) == ("CANCELLED", "CANCELLED")
    assert not projections.projection_pending_noted(manager.workspace, child.id, child.state_revision)
    assert projections.projection_pending_noted(manager.workspace, child.id, cancelled_revision)
    projections.replay_pending_projections(manager)
    assert projections._published_revision(manager.workspace, child.id) == cancelled_revision


def test_stop_cleanup_survives_deferred_projection_failure(tmp_path, monkeypatch):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.subagents import cancellation
    from agent_py_agent.agent.subagents.services.persistence import projections

    agent = SimpleAgent(AgentConfig(model_backend="echo", max_subagents=10,
        my_agent_home=str(tmp_path / "home"), access_mode="full-access"), tmp_path)
    manager = agent.subagents
    child = manager.create_run(goal="投影故障时仍需交付原冻结清单")
    failures, cleaned = [], []
    real_sync = projections.sync_derived_projections
    real_cleanup = cancellation.process_resources.cleanup_process_stop

    def fail_first_cancel_publish(manager, task, *args, **kwargs):
        if task.id == child.id and task.status == "CANCELLED" and not failures:
            failures.append((task.state_revision, coordination.holds_any_creation_guard()))
            raise OSError("injected projection failure after canonical commit")
        return real_sync(manager, task, *args, **kwargs)

    def observe_cleanup(resources):
        cleaned.append(coordination.holds_any_creation_guard())
        return real_cleanup(resources)

    monkeypatch.setattr(projections, "sync_derived_projections", fail_first_cancel_publish)
    monkeypatch.setattr(cancellation.process_resources, "cleanup_process_stop", observe_cleanup)
    monkeypatch.setattr(manager.persistence, "_ensure_projection_replay", lambda **_kwargs: None)
    report = cancellation.cancel_subagent_task(agent, cancellation.CancelSubagentTaskRequest(child, "测试取消"))
    current = manager.load(child.id)
    assert current.status == "CANCELLED"
    assert report["ok"] and cleaned == [False]
    assert failures == []
    assert projections.projection_pending_noted(manager.workspace, child.id, current.state_revision)
    assert projections.replay_pending_projections(manager)["errors"] == 1
    assert failures == [(current.state_revision, False)]
    assert projections.replay_pending_projections(manager)["replayed"] == 1
    assert projections._published_revision(manager.workspace, child.id) == current.state_revision


def test_replay_releases_canonical_guard_before_projection_io(tmp_path, monkeypatch):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.subagents.services.persistence import projections

    agent = SimpleAgent(AgentConfig(model_backend="echo", max_subagents=10,
        my_agent_home=str(tmp_path / "home"), access_mode="full-access"), tmp_path)
    manager = agent.subagents
    monkeypatch.setattr(manager.persistence, "_ensure_projection_replay", lambda **_kwargs: None)
    child = manager.create_run(goal="重放慢发表")
    original_watermark = projections._published_revision(manager.workspace, child.id)
    original_sync = projections.sync_derived_projections
    replay_entered, release_replay, reducer_entered = threading.Event(), threading.Event(), threading.Event()

    def delay_replay(mgr, task, *args, **kwargs):
        if task.id == child.id and threading.current_thread().name.startswith("projection-replay"):
            replay_entered.set()
            assert release_replay.wait(10)
        return original_sync(mgr, task, *args, **kwargs)

    # 用待发表登记保留已提交版本，即使重放占着发表锁，停止归约也须取得规范锁。
    def fail_first_publication(*_args):
        raise OSError("injected first publication failure")

    with monkeypatch.context() as patch:
        patch.setattr(projections, "sync_derived_projections", fail_first_publication)
        with pytest.raises(OSError, match="injected first publication failure"):
            manager.mutate(child.id, lambda task: setattr(task, "status", "RUNNING"))
    monkeypatch.setattr(projections, "sync_derived_projections", delay_replay)

    def cancel():
        def reduce(task):
            reducer_entered.set()
            task.status = "CANCELLED"

        with manager.creation_guard():
            return manager.mutate(child.id, reduce)

    with (
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="projection-replay") as replay_executor,
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="projection-mutate") as mutate_executor,
    ):
        replay = replay_executor.submit(projections.replay_pending_projections, manager)
        try:
            assert replay_entered.wait(5)
            cancelled = mutate_executor.submit(cancel)
            assert reducer_entered.wait(5)
        finally:
            release_replay.set()
        assert replay.result(timeout=5)["replayed"] == 1
        latest = cancelled.result(timeout=5)

    assert latest.status == "CANCELLED" and latest.state_revision > original_watermark
    # 取消的发表撞上重放占着的发表锁时只登记待发表；产品由后台重放补上，本用例关了后台，这里补跑一次。
    projections.replay_pending_projections(manager)
    assert projections._published_revision(manager.workspace, child.id) == latest.state_revision


def test_late_projection_keeps_marker_until_new_revision_has_handoff(tmp_path, monkeypatch):
    from agent_py_agent.agent.subagents.services.persistence import projections
    from agent_py_agent.agent.subagents.services.persistence import service as persistence

    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    monkeypatch.setattr(manager.persistence, "_ensure_projection_replay", lambda **_kwargs: None)
    older = manager.create_run(goal="新版登记失败时保留老登记")
    projections.note_projection_pending(manager.workspace, older.id, older.state_revision)
    with monkeypatch.context() as patch:
        patch.setattr(persistence, "note_projection_pending", lambda *_args, **_kwargs: None)
        patch.setattr(persistence, "publish_derived_projections", lambda *_args, **_kwargs: ())
        newer = manager.mutate(older.id, lambda task: setattr(task, "status", "CANCELLED"))
    assert not projections.projection_pending_noted(manager.workspace, newer.id, newer.state_revision)

    with pytest.raises(projections.ProjectionFenceUnavailable):
        projections.publish_derived_projections(
            manager, older, Path(older.task_dir), {}, workspace=manager.workspace, key=older.id,
        )
    assert projections.projection_pending_noted(manager.workspace, older.id, older.state_revision)
    assert projections.replay_pending_projections(manager)["replayed"] == 1
    assert projections._published_revision(manager.workspace, newer.id) == newer.state_revision
    assert not projections.projection_pending_noted(manager.workspace, older.id, older.state_revision)


@pytest.mark.parametrize("redirected_leaf", ["locator", "canonical"])
def test_projection_fence_defers_when_authoritative_state_leaf_is_a_symlink(tmp_path, monkeypatch, redirected_leaf):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.subagents.services.agent_run_state import (
        canonical_state_path_for_task,
    )
    from agent_py_agent.agent.subagents.services.persistence import projections
    from agent_py_agent.agent.subagents.services.persistence import service as persistence

    agent = SimpleAgent(AgentConfig(model_backend="echo", max_subagents=10,
        my_agent_home=str(tmp_path / "home"), access_mode="full-access"), tmp_path)
    manager = agent.subagents
    child = manager.create_run(goal="发布栅栏拒绝异常定位")
    original_revision = child.state_revision
    real_publish = persistence.publish_derived_projections

    def publish_with_redirected_leaf(manager, task, *args, **kwargs):
        target = (manager.workspace / task.id / "task.json" if redirected_leaf == "locator"
                  else canonical_state_path_for_task(task))
        backup = target.with_name("saved-state.json")
        target.rename(backup)
        try:
            target.symlink_to(backup)
            try:
                return real_publish(manager, task, *args, **kwargs)
            finally:
                replay = projections.replay_pending_projections(manager)
                assert replay["errors"] == 1 and replay["cleared"] == 0
                assert projections._published_revision(manager.workspace, task.id) == original_revision
                assert projections.projection_pending_noted(manager.workspace, task.id, task.state_revision)
        finally:
            target.unlink(missing_ok=True)
            backup.rename(target)

    monkeypatch.setattr(persistence, "publish_derived_projections", publish_with_redirected_leaf)
    monkeypatch.setattr(manager.persistence, "_ensure_projection_replay", lambda **_kwargs: None)
    current = manager.mutate(child.id, lambda task: setattr(task, "status", "CANCELLED"))
    assert manager.load(child.id).status == "CANCELLED"
    assert projections._published_revision(manager.workspace, child.id) == original_revision
    assert projections.projection_pending_noted(manager.workspace, child.id, current.state_revision)
    projections.replay_pending_projections(manager)
    assert projections._published_revision(manager.workspace, child.id) == current.state_revision


def test_creation_registers_local_task_once_after_releasing_creation_guard(tmp_path, monkeypatch):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    agent = SimpleAgent(AgentConfig(model_backend="echo", max_subagents=10,
        my_agent_home=str(tmp_path / "home"), access_mode="full-access"), tmp_path)
    manager = agent.subagents
    registry = manager.local_store.task_registry
    register = registry.register_task
    calls = []

    def observe_registration(**kwargs):
        calls.append((kwargs["task_id"], coordination.holds_any_creation_guard()))
        return register(**kwargs)

    monkeypatch.setattr(registry, "register_task", observe_registration)
    child = manager.create_run(goal="登记子任务", thought="", plan=[])
    assert calls == [(child.id, False)]


def test_cancelled_batch_publishes_committed_prefix_without_a_pending_marker(tmp_path, monkeypatch):
    from agent_py_agent.agent.common.cancellation import CancellationToken, bind_cancellation_token
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.subagents.services.persistence import projections
    from agent_py_agent.agent.subagents.services.persistence import service as persistence

    agent = SimpleAgent(AgentConfig(model_backend="echo", max_subagents=10,
        my_agent_home=str(tmp_path / "home"), access_mode="full-access"), tmp_path)
    manager = agent.subagents
    cancellation = CancellationToken()
    committed = []
    real_save = manager.save

    def cancel_after_first_commit(task, **kwargs):
        real_save(task, **kwargs)
        committed.append(task)
        cancellation.cancel("停止已提交前缀后的创建")

    monkeypatch.setattr(manager, "save", cancel_after_first_commit)
    monkeypatch.setattr(persistence, "note_projection_pending", lambda *_: None)
    monkeypatch.setattr(module, "publish_created_subagents", lambda *_: pytest.fail("取消后不得进入启动阶段"))
    with bind_cancellation_token(cancellation):
        outcome = module.CreateSubagentsTool(agent).execute({
            "items": [{"goal": "前缀子任务"}, {"goal": "取消后的子任务"}],
        })

    assert not outcome.ok and outcome.error_code == "CANCELLED"
    (child,) = committed
    assert manager.load(child.id).state_revision == child.state_revision
    assert projections._published_revision(manager.workspace, child.id) == child.state_revision


def test_recursive_creation_records_delegation_scope_once_in_authority_transaction(tmp_path):
    from agent_py_agent.agent.agent_core.hierarchy_tools import _materialize_child_creation
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
    from agent_py_agent.agent.subagents.services.hierarchy.scheduler import (
        HierarchyChildSpec,
        HierarchyScheduleRequest,
    )

    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    repo = manager.runtime_db = RuntimeRepository(tmp_path / "runtime.db")
    manager.owner_id = "owner-1"
    parent = manager.create_run(goal="父任务", thought="", plan=[])
    with repo._runtime_connection() as conn:
        conn.execute("CREATE TABLE scope_write_trace(scope_json TEXT)")
        for name, event in (("insert", "INSERT"), ("update", "UPDATE OF granted_scope_json")):
            conn.execute(f"""
                CREATE TRIGGER trace_scope_{name} AFTER {event} ON delegations
                BEGIN
                    INSERT INTO scope_write_trace VALUES (NEW.granted_scope_json);
                END;
            """)
        conn.commit()
    prepared = HierarchyScheduleRequest(
        parent_run_id=parent.id,
        child_specs=[HierarchyChildSpec(
            goal="递归子任务", agent_name="worker-1", role="worker",
            attributes={"delegation_constraints": {"max_cumulative_children": 2}},
        )],
        apply=True,
    )
    agent = SimpleNamespace(subagents=manager)
    with manager.creation_guard():
        finish = _materialize_child_creation(agent, {"defer_start": True}, prepared, tool_name="create_subagents")

    assert callable(finish)
    (child_id,) = manager.load(parent.id).child_ids
    expected = manager.load(child_id).attributes["delegation_constraints"]
    with repo._runtime_connection() as conn:
        (row,) = conn.execute("SELECT scope_json FROM scope_write_trace").fetchall()
    assert json.loads(row["scope_json"]) == expected
