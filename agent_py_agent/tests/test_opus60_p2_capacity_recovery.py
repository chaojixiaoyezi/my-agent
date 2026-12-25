"""60-TUI 2.2/L40 回归：owner 级子代理名额跨项目整批原子预留，锁序 owner 预留→根创建锁；崩溃留下的预留只在租期已过、
且在其根创建锁内核实从未发表后回收，已发表的名额永不释放；容量读只读已提交索引，绝不等创建锁。

现场：子代理目录按项目工作区分开，容量只数本项目索引；owner 上限 50 时两个项目并发各建 50 个，共 100 个活跃孩子。
"""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import orchestration_tools as module
from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.concurrency.lock_order import LockLevel
from agent_py_agent.agent.subagents.coordination import creation_guard_held
from agent_py_agent.agent.subagents.manager import SubAgentManager, creation_capacity_counts
from agent_py_agent.agent.subagents.models import SubAgentTask
from agent_py_agent.agent.subagents.services.base import CreateRunParams
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
from agent_py_agent.agent.subagents.services.persistence.run_index import (
    SubagentRunIndexUnavailable,
)


def _manager(tmp_path, project: str) -> SubAgentManager:
    """同一 owner home 下按项目分开的子代理工作区（与 full-access 本地主代理的真实布局一致）。"""
    home = tmp_path / "owner-home"
    (tmp_path / project).mkdir(exist_ok=True)
    workspace = home / "workspace" / "runtime" / "workspaces" / project / "subagents"
    manager = SubAgentManager(workspace, workspace_root=tmp_path / project, owner_home_dir=str(home),
                              execution_mode="local_unmanaged")
    manager.persistence.open_subagent_stores()  # 这里测额度账本本身；第一次用到才建库另有 test_fc_subagent_stores_on_first_use
    return manager


def _agent(manager: SubAgentManager, owner_cap: int = 50):
    return SimpleNamespace(subagents=manager, config=SimpleNamespace(max_subagents=1000),
                           owner_policy=SimpleNamespace(max_subagents=owner_cap, max_active_agents=1000))


def _task(run_id: str, status: str = "RUNNING") -> SubAgentTask:
    return SubAgentTask(id=run_id, goal="work", thought="", plan=[], status=status, root_id="root", parent_id="root")


def _active(*managers: SubAgentManager) -> int:
    return sum(manager.persistence.run_index.active_counts()[0] for manager in managers)


def _reservations(manager: SubAgentManager) -> dict:
    return oc._read_ledger(oc.owner_capacity_dir(manager))["reservations"]


@contextmanager
def _holding_guard(*managers: SubAgentManager):
    """另一线程持这些项目的根创建锁（如正在收口的父回合），直到退出。"""
    held, release = threading.Event(), threading.Event()

    def holder():
        with managers[0].creation_guard():
            if len(managers) > 1:
                with managers[1].creation_guard():
                    held.set()
                    release.wait(10)
            else:
                held.set()
                release.wait(10)

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert held.wait(5)
    try:
        yield
    finally:
        release.set()
        thread.join(5)
        assert not thread.is_alive()


def _join_maintenance(*managers: SubAgentManager) -> None:
    for manager in managers:
        worker = manager.persistence._run_index_maintenance_thread
        if worker is not None:
            worker.join(10)
            assert not worker.is_alive()


def _batch(manager, goals):
    # 暂存和代次变动后的重新准备都消费完整派工项，预留必须沿用同一组运行身份。
    params = [CreateRunParams(goal=goal, thought="", plan=[]) for goal in goals]
    return module.PreparedSubagentCreation(
        params, [module.CreateSubagentItem(p.goal, {"goal": p.goal}) for p in params],
        [None] * len(params), {}, batch=True,
        prepared_runs=[manager.base_service.prepare_run(params=p) for p in params],
    )


def _wire_publication(monkeypatch, published: list[str]) -> None:
    """锁内物化把预留的运行作为活跃行发表到本项目索引（与真实提交同一写者）。"""

    def materialize(agent, prepared):
        manager = agent.subagents
        assert creation_guard_held(manager.workspace)
        for run in prepared.prepared_runs:
            manager.persistence.run_index.upsert(_task(run.run_id))
        published.extend(run.run_id for run in prepared.prepared_runs)
        return module.ToolHandlerOutcome("create_subagents", True, "ok")

    monkeypatch.setattr(module, "_prepare_create_subagents", lambda agent, params: params["batch"])
    monkeypatch.setattr(module, "prepare_subagent_model_decision", lambda *args: None)
    monkeypatch.setattr(module, "_materialize_create_subagents", materialize)


@pytest.mark.parametrize(("batches", "size"), [(2, 50), (20, 5)])
def test_two_projects_with_owner_limit_50_never_admit_more_than_50(tmp_path, monkeypatch, batches, size):
    managers = [_manager(tmp_path, "project-a"), _manager(tmp_path, "project-b")]
    published: list[str] = []
    _wire_publication(monkeypatch, published)
    work = []
    for slot in range(batches):
        manager = managers[slot % 2]
        work.append((manager, _batch(manager, [f"run-{slot:02d}-{index:02d}" for index in range(size)])))
    barrier = threading.Barrier(len(work))
    outcomes = [None] * len(work)

    def create(slot, manager, batch):
        barrier.wait(10)
        outcomes[slot] = module.execute_create_subagents_service(_agent(manager), {"batch": batch})

    threads = [threading.Thread(target=create, args=(slot, *item)) for slot, item in enumerate(work)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert all(outcome is not None for outcome in outcomes)
    admitted = [outcome for outcome in outcomes if outcome.ok]
    refused = [outcome for outcome in outcomes if not outcome.ok]
    assert batches * size == 100, "两个项目一共尝试 100 个孩子"
    assert _active(*managers) == len(published) == size * len(admitted) == 50, "owner 上限 50 只能放行 50 个"
    assert {outcome.error_code for outcome in refused} == {"SUBAGENT_CAPACITY_EXCEEDED"}
    assert {outcome.effect_outcome for outcome in refused} == {"not_started"}, "超额批整批未启动、不截断"
    remaining = _reservations(managers[0])
    if remaining:
        # 并发释放可保留预留，正常过期回收必须保全已发表的批次。
        admitted_batches = {(str(manager.workspace.resolve()), tuple(run.run_id for run in batch.prepared_runs))
                            for (manager, batch), outcome in zip(work, outcomes, strict=True) if outcome.ok}
        remaining_batches = {(row["workspace"], tuple(row["run_ids"])) for row in remaining.values()}
        assert len(remaining_batches) == len(remaining)
        assert remaining_batches <= admitted_batches
        assert all(row["count"] == size for row in remaining.values())
        assert oc.owner_active_count(managers[0]) == 50, "已发表批次不得重复占用 owner 名额"

        expired_at = max(row["expires_at"] for row in remaining.values()) + 1
        decision = oc.reserve_owner_batch(
            managers[0], count=1, run_ids=["run-expiry-probe"], caps={"owner_cap": 50}, now=expired_at,
        )
        assert decision is not None and not decision.admitted
        assert decision.owner_active == 50 and decision.reserved == decision.reclaimed == 0
        assert _active(*managers) == 50, "回收只清理原预留，不释放已发表的名额"
    assert _reservations(managers[0]) == {}, "原批次预留必须释放或在过期后结清"


def _two_real_agents(tmp_path):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    agents = []
    for name in ("project-a", "project-b"):
        (tmp_path / name).mkdir()
        config = AgentConfig(model_backend="echo", max_subagents=100, subagent_hierarchy_max_children_per_tool_call=0,
                             my_agent_home=str(tmp_path / "home"), access_mode="full-access")
        agent = SimpleAgent(config, tmp_path / name)
        agent.owner_policy = replace(agent.owner_policy, max_subagents=4)
        agents.append(agent)
    assert agents[0].subagents.workspace != agents[1].subagents.workspace, "两个项目的子代理目录分开"
    return agents


def _three_each_at_once(agents):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    barrier = threading.Barrier(2)
    results = [None, None]

    def create(slot):
        barrier.wait(10)
        items = [{"goal": f"独立模块 {slot}-{index}"} for index in range(3)]
        results[slot] = CreateSubagentsTool(agents[slot]).execute({"items": items, "defer_start": True})

    threads = [threading.Thread(target=create, args=(slot,)) for slot in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(120)
    return results


def test_two_projects_using_helpers_for_the_first_time_at_once_stay_within_the_limit(tmp_path):
    """两个项目在同一瞬间第一次建子代理：绝不超过上限；另一个项目还没登记完时可能被拒这一次，什么都没建，再来一次就行。"""
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agents = _two_real_agents(tmp_path)
    results = _three_each_at_once(agents)
    managers = [agent.subagents for agent in agents]
    refused = [result for result in results if not result.ok]
    assert refused and {result.effect_outcome for result in refused} == {"not_started"}, [result.output[:200] for result in results]
    assert {result.error_code for result in refused} <= {"SUBAGENT_CAPACITY_EXCEEDED", "SUBAGENT_CAPACITY_UNAVAILABLE"}
    assert _active(*managers) == 3 * (2 - len(refused))
    for agent, result in zip(agents, results, strict=True):
        if result.error_code == "SUBAGENT_CAPACITY_UNAVAILABLE" and _active(*managers) < 4:
            assert CreateSubagentsTool(agent).execute({"items": [{"goal": "补位模块"}], "defer_start": True}).ok
    assert _active(*managers) <= 4 and _reservations(managers[0]) == {}


def test_real_create_subagents_admits_owner_limit_across_two_projects(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agents = _two_real_agents(tmp_path)
    for agent in agents:
        agent.subagents.persistence.open_subagent_stores()  # 两个项目都用过子代理；第一次用到就撞在一起的见上一条
    results = _three_each_at_once(agents)
    managers = [agent.subagents for agent in agents]
    assert sorted(result.ok for result in results) == [False, True], [result.output[:200] for result in results]
    refused = next(result for result in results if not result.ok)
    assert refused.error_code == "SUBAGENT_CAPACITY_EXCEEDED" and refused.effect_outcome == "not_started", refused.output
    assert _active(*managers) == 3
    # 锁内原容量检查不重复计入本批自己的预留：上限内的下一批照常放行，满额后拒绝
    loser = results.index(refused)
    assert CreateSubagentsTool(agents[loser]).execute({"items": [{"goal": "补位模块"}], "defer_start": True}).ok
    over = CreateSubagentsTool(agents[1 - loser]).execute({"items": [{"goal": "超额模块"}], "defer_start": True})
    assert not over.ok and over.error_code == "SUBAGENT_CAPACITY_EXCEEDED"
    assert _active(*managers) == 4
    assert _reservations(managers[0]) == {}


def test_crashed_reservation_is_reclaimed_only_after_expiry_and_never_published_evidence(tmp_path):
    a, b = _manager(tmp_path, "project-a"), _manager(tmp_path, "project-b")
    caps = {"owner_cap": 5}
    crashed = oc.reserve_owner_batch(a, count=3, run_ids=["run-a1", "run-a2", "run-a3"], caps=caps, now=1_000.0)
    assert crashed.admitted  # 创建者在发表前崩溃：既没发表，也没释放
    lease_end = crashed.reservation.expires_at
    batch = {"count": 3, "run_ids": ["run-b1", "run-b2", "run-b3"], "caps": caps}

    early = oc.reserve_owner_batch(b, now=lease_end - 1, **batch)
    assert not early.admitted and early.reclaimed == 0 and early.owner_active == 3, "租期内一直占名额"

    with _holding_guard(a):  # 租期已过，但该项目根创建锁正被持有：拿不到“从未发表”的证据
        busy = oc.reserve_owner_batch(b, now=lease_end + 1, **batch)
    assert not busy.admitted and busy.reclaimed == 0
    assert crashed.reservation.reservation_id in _reservations(a)

    later = oc.reserve_owner_batch(b, now=lease_end + 1, **batch)
    assert later.admitted and later.reclaimed == 3 and later.owner_active == 0
    assert crashed.reservation.reservation_id not in _reservations(a)
    assert not oc.owner_reservation_held(crashed.reservation)
    assert oc.release_owner_reservation(later.reservation)


@pytest.mark.parametrize(("published", "freed"), [(3, 0), (2, 1)])
def test_published_reservation_slots_are_never_reclaimed(tmp_path, published, freed):
    a, b = _manager(tmp_path, "project-a"), _manager(tmp_path, "project-b")
    caps = {"owner_cap": 4}
    run_ids = ["run-a1", "run-a2", "run-a3"]
    reservation = oc.reserve_owner_batch(a, count=3, run_ids=run_ids, caps=caps, now=1_000.0).reservation
    with a.creation_guard():  # 创建者在锁内发表后崩溃，没来得及释放预留
        for run_id in run_ids[:published]:
            a.persistence.run_index.upsert(_task(run_id))
    expired = reservation.expires_at + 1
    decision = oc.reserve_owner_batch(b, count=2, run_ids=["run-b1", "run-b2"], caps=caps, now=expired)
    assert decision.reclaimed == freed, "只释放从未发表的余额"
    assert decision.owner_active == published, "已发表的孩子继续由项目索引计数"
    assert decision.admitted is (published + 2 <= 4)
    assert reservation.reservation_id not in _reservations(a)
    if decision.reservation is not None:
        oc.release_owner_reservation(decision.reservation)
    with a.creation_guard():  # 孩子到终态才让出名额
        for run_id in run_ids[:published]:
            a.persistence.run_index.upsert(_task(run_id, status="DONE"))
    assert oc.reserve_owner_batch(b, count=4, run_ids=[], caps=caps, now=expired).admitted


def test_locator_without_index_row_counts_as_published_evidence(tmp_path):
    a, b = _manager(tmp_path, "project-a"), _manager(tmp_path, "project-b")
    caps = {"owner_cap": 5}
    reservation = oc.reserve_owner_batch(a, count=2, run_ids=["run-a1", "run-a2"], caps=caps, now=1_000.0).reservation
    locator = a.workspace / "run-a1" / "task.json"
    locator.parent.mkdir()
    locator.write_text("{}", encoding="utf-8")
    decision = oc.reserve_owner_batch(b, count=1, run_ids=["run-b1"], caps=caps, now=reservation.expires_at + 1)
    assert decision.admitted and decision.reclaimed == 1, "定位文件已出现的 run 视为已发表，不释放"
    assert decision.owner_active == decision.reserved == 1
    assert not oc.owner_reservation_held(reservation)
    locator.unlink()
    later = oc.reserve_owner_batch(b, count=4, run_ids=[], caps=caps, now=reservation.expires_at + 2)
    assert not later.admitted and later.owner_active == 2


def test_slow_creator_whose_reservation_was_reclaimed_never_publishes(tmp_path, monkeypatch):
    a, b = _manager(tmp_path, "project-a"), _manager(tmp_path, "project-b")
    published: list[str] = []
    _wire_publication(monkeypatch, published)
    original = module._create_subagents_transaction
    reclaims = []

    @contextmanager
    def late_transaction(agent):
        # 创建者拿到预留后迟迟没进根创建锁：租期已过，别的项目的 owner 事务核实未发表后回收了它
        reclaims.append(oc.reserve_owner_batch(b, count=1, run_ids=["run-b1"], caps={"owner_cap": 50},
                                               now=time.time() + 3_600))
        with original(agent):
            yield

    monkeypatch.setattr(module, "_create_subagents_transaction", late_transaction)
    outcome = module.execute_create_subagents_service(_agent(a), {"batch": _batch(a, ["run-a1", "run-a2"])})
    assert reclaims[0].reclaimed == 2
    assert not outcome.ok and outcome.error_code == "SUBAGENT_CAPACITY_UNAVAILABLE"
    assert outcome.effect_outcome == "not_started"
    assert published == [] and _active(a) == 0, "预留被回收后本批不得发表"
    oc.release_owner_reservation(reclaims[0].reservation)


def test_capacity_reads_and_reservations_never_wait_on_held_creation_guards(tmp_path):
    a, b = _manager(tmp_path, "project-a"), _manager(tmp_path, "project-b")
    a.persistence.run_index.upsert(_task("run-a1"))
    a.persistence.run_index.mark_pending("run-a2")  # 在途提交：按占用保守计入
    b.persistence.run_index.upsert(_task("run-b1"))

    def count(manager, reservation_ids=()):
        try:
            return creation_capacity_counts(_agent(manager), "")
        except SubagentRunIndexUnavailable as error:
            cause = error.__cause__
            if not isinstance(cause, sqlite3.OperationalError) or (
                getattr(cause, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY_RECOVERY
            ):
                raise
            # 原读未完成，不能预留。仅原生 WAL 恢复争用允许立即重读一次，仍计入原锁等待上限。
            assert set(_reservations(manager)) == set(reservation_ids)
            return creation_capacity_counts(_agent(manager), "")

    with _holding_guard(a, b):
        started = time.monotonic()
        counts_a = count(a)
        counts_b = count(b)
        decision = oc.reserve_owner_batch(a, count=1, run_ids=["run-a3"], caps={"owner_cap": 10})
        elapsed = time.monotonic() - started
        assert a.persistence.run_index.readiness()["pending"], "读路径不在锁外点修 pending"
    assert elapsed < 1.0, f"容量读或 owner 预留排在了创建锁后面 {elapsed:.2f}s"
    assert counts_a[0] == counts_b[0] == 3, "owner 级占用跨项目合计，pending 按活跃计入"
    assert decision.admitted and decision.owner_active == 3
    assert count(b, (decision.reservation.reservation_id,))[0] == 4, "未发表的预留名额计入 owner 占用"
    assert oc.release_owner_reservation(decision.reservation)
    assert count(b)[0] == 3
    _join_maintenance(a, b)


def test_owner_lock_is_only_tried_while_holding_a_root_creation_guard(tmp_path):
    a = _manager(tmp_path, "project-a")
    directory = oc.owner_capacity_dir(a)
    directory.mkdir(parents=True, exist_ok=True)
    held, release = threading.Event(), threading.Event()

    def owner_transaction():
        with locked_json_path(directory / "ledger.json", category=LockLevel.OWNER_CAPACITY):
            held.set()
            release.wait(10)

    holder = threading.Thread(target=owner_transaction, daemon=True)
    holder.start()
    assert held.wait(5)
    try:
        with a.creation_guard():
            started = time.monotonic()
            with pytest.raises(oc.OwnerCapacityUnavailable, match="busy"):
                oc.reserve_owner_batch(a, count=1, run_ids=["run-a1"], caps={"owner_cap": 5})
            assert time.monotonic() - started < 1.0, "持根创建锁时不得等待 owner 锁（锁序 owner 预留→根创建锁）"
    finally:
        release.set()
        holder.join(5)
    assert oc.reserve_owner_batch(a, count=1, run_ids=["run-a1"], caps={"owner_cap": 5}).admitted


def test_empty_existing_owner_ledger_is_not_a_fresh_owner(tmp_path):
    manager = _manager(tmp_path, "broken-ledger")
    directory = oc.owner_capacity_dir(manager)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "ledger.json").write_text("{}")
    with pytest.raises(oc.OwnerCapacityUnavailable):
        oc.reserve_owner_batch(manager, count=1, run_ids=["run-never-published"], caps={"owner_cap": 50})
