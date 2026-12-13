"""孤儿控制拍：假时钟、同步执行器、合成执行者观测。"""
from contextlib import nullcontext
from types import SimpleNamespace as NS

import pytest

from agent_py_agent.agent import owner_activity_index as activity
from agent_py_agent.agent.agent_core.orchestration.dispatch import capability_auto_sweep as sweep
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli import gateway_loops as loops


class _Executor:
    def submit(self, callback, *args):
        result = callback(*args)
        return NS(done=lambda: True, result=lambda: result)


def _fixture(tmp_path, monkeypatch, count=1):
    root = tmp_path / "owners"
    base = OwnerIdentity.local_main()
    owners = [OwnerIdentity.provider_user("feishu", f"user{i}") for i in range(count)]
    clock, calls, unresolved = [0.0], [], set()
    monkeypatch.setattr(loops, "time", NS(monotonic=lambda: clock[0]))
    config = NS(owner_agent_pool_max_agents=256, orphan_supervision_interval_seconds=60)

    def agent(identity):
        home = root / "local/main" if identity == base else root / "providers/feishu/users" / identity.owner_id
        manager = NS(
            runtime_db=NS(has_orphan_obligations=lambda: identity in unresolved),
            persistence=NS(run_index=NS(recovery_page=lambda **_: NS(
                run_ids=(), pending_ids=(), after="", complete=True))),
            list_current_runs_report=lambda **_: NS(runs=[], load_errors=[], pending_ids=[], complete=True),
        )
        return NS(identity=identity, subagents=manager, config=config,
                  home_paths=NS(owners_dir=root, owner_home_dir=home))

    agents = {identity: agent(identity) for identity in [base, *owners]}
    monkeypatch.setattr(loops, "seed_registry_page_from_disk", lambda *_, **__: NS(next_cursor=None))
    controller = loops._GatewayOrphanReconciler(NS(agent=agents[base]))
    controller._owner_worker_limit = 8
    controller._base_executor = controller._owner_executor = _Executor()
    controller._owner_pool = NS(get=lambda owner, touch: agents[owner])
    controller._ensure_managed_owner_pool = lambda: None

    def supervise(target):
        calls.append((clock[0], target.identity))
        return {"provider_supply_redispatched": 0, "running_reclaimed": 0}

    monkeypatch.setattr(sweep, "supervise_stalled_orphans", supervise)

    def tick(at):
        clock[0] = float(at)
        controller._async_tick(now=at)
        controller._collect_finished_sweeps()

    return NS(loop=controller, tick=tick, owners=owners, base=base, agents=agents, calls=calls,
              unresolved=unresolved, root=root, supervise=supervise)


@pytest.mark.parametrize("count", [20, 200])
def test_settled_minute_does_not_revisit_registry_or_sweep(tmp_path, monkeypatch, count):
    f = _fixture(tmp_path, monkeypatch, count)
    registry = f.loop._registry
    for owner in f.owners:
        registry.record(owner)
    snapshots = []
    original = registry.hard_snapshot

    def snapshot():
        snapshots.append(1)
        return original()

    monkeypatch.setattr(registry, "hard_snapshot", snapshot)
    for now in range(60):
        f.tick(now)
    assert f.calls == [(0, f.base)]
    f.calls.clear()
    snapshots.clear()
    for now in range(60, 120):
        f.tick(now)
    scoped = sum(owner != f.base for _, owner in f.calls)
    assert (scoped, len(f.calls) - scoped, len(snapshots)) == (0, 0, 0)


@pytest.mark.parametrize("local", [False, True])
def test_start_silent_death_and_settlement(tmp_path, monkeypatch, local):
    f = _fixture(tmp_path, monkeypatch)
    owner = f.base if local else f.owners[0]
    target = f.agents[owner]
    f.tick(0)
    f.calls.clear()
    f.unresolved.add(owner)
    activity.note_orphan_change(target.home_paths.owner_home_dir)
    session = {"worker_pid": 17, "status": "running", "in_process": False, "heartbeat_at": 1}
    task = NS(id="synthetic", status="RUNNING", attributes={"runner_session": session},
              runner_active_attempt_id="")
    recovered = []
    alive = [True]
    manager = target.subagents
    manager.creation_guard = nullcontext
    manager.load = lambda _: task
    manager.save = lambda saved: recovered.append(saved.status)
    manager.actions = NS(_append_task_work_log=lambda *_: None)
    from agent_py_agent.agent.subagents import process_control
    from agent_py_agent.agent.subagents.services import executor_recovery

    monkeypatch.setattr(executor_recovery, "recover_exited_runner", lambda *_, **__: None)
    monkeypatch.setattr(process_control, "reclaim_background_start", lambda _: None)
    monkeypatch.setattr(sweep, "_runner_process_reclaim_facts", lambda _: (17, alive[0], False, not alive[0]))
    monkeypatch.setattr(sweep, "_select_supervision_current_runs", lambda *_, **__: [task])
    monkeypatch.setattr(sweep, "conversation_lifecycle_decisions", lambda *_: {task.id: NS(allowed=True)})
    monkeypatch.setattr(sweep, "_takeover_hint_enabled", lambda _: False)

    def supervise(current):
        report = f.supervise(current)
        if current is target and owner in f.unresolved:
            sweep._reclaim_dead_running_runs(current)
        return report

    monkeypatch.setattr(sweep, "supervise_stalled_orphans", supervise)
    f.tick(60)
    assert not recovered
    alive[0] = False  # 无通知；下一拍仍应核对存活证明。
    f.tick(119)
    assert not recovered
    f.tick(120)
    assert recovered == ["PENDING"]
    f.unresolved.clear()
    activity.note_orphan_change(target.home_paths.owner_home_dir)
    f.tick(180)
    f.tick(240)
    assert [at for at, key in f.calls if key == owner] == [60, 120, 180]


def test_disk_only_startup_then_retire_and_pace_cold_discovery(tmp_path, monkeypatch):
    f = _fixture(tmp_path, monkeypatch)
    owner = f.owners[0]
    home = f.agents[owner].home_paths.owner_home_dir
    (home / "agents" / "synthetic").mkdir(parents=True)
    f.unresolved.add(owner)
    probes = []

    def page(_root, *, limit, after_cursor):
        probes.append((limit, after_cursor))
        return NS(targets=(NS(identity=owner, home_dir=home),), next_cursor=None, scanned=1)

    monkeypatch.setattr(loops, "discover_owner_home_page", page)
    f.tick(0)
    f.unresolved.clear()
    f.tick(60)
    for at in range(120, 7200, 60):
        f.tick(at)
    assert [at for at, key in f.calls if key == owner] == [0, 60]
    assert len(probes) == 1
    f.tick(7200)
    assert probes[-1] == (1, None) and len(probes) == 2


def test_unknown_and_activity_during_completion_do_not_disarm(tmp_path, monkeypatch):
    f = _fixture(tmp_path, monkeypatch)
    owner = f.owners[0]
    f.loop._registry.record(owner)
    target = f.agents[owner]
    index = target.subagents.persistence.run_index
    original = index.recovery_page
    index.recovery_page = lambda **_: NS(run_ids=(), pending_ids=("pending",), after="", complete=False)
    f.tick(0)
    index.recovery_page = original

    def during(current):
        if current is target:
            activity.note_orphan_change(target.home_paths.owner_home_dir)
        return f.supervise(current)

    monkeypatch.setattr(sweep, "supervise_stalled_orphans", during)
    f.tick(60)
    monkeypatch.setattr(sweep, "supervise_stalled_orphans", f.supervise)
    f.tick(61)
    f.tick(120)
    f.tick(180)
    assert [at for at, key in f.calls if key == owner] == [0, 60, 120]


def test_unreadable_startup_evidence_is_not_a_negative(tmp_path, monkeypatch):
    from pathlib import Path

    from agent_py_agent.agent.owner_wake_discovery import owner_needs_orphan_probe

    assert not owner_needs_orphan_probe(tmp_path, deadline=1)
    original = Path.lstat

    def blocked(path):
        if path == tmp_path / "runtime.db":
            raise PermissionError("synthetic read failure")
        return original(path)

    monkeypatch.setattr(Path, "lstat", blocked)
    assert owner_needs_orphan_probe(tmp_path, deadline=1)


def test_committed_run_and_exit_publish_but_rollback_does_not(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    from agent_py_agent.agent.runtime_db import repository
    from agent_py_agent.agent.runtime_db.current_obligations import CURRENT_OBLIGATION_INDEX_SQL

    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE agent_runs(agent_run_id PRIMARY KEY, task_run_id, parent_agent_run_id, delegation_id,
                run_id, role, status, current_attempt_id, current_attempt_generation, workspace_epoch, created_at, updated_at);
            CREATE TABLE agent_attempts(attempt_id PRIMARY KEY, agent_run_id, status, ended_at);
            CREATE TABLE tool_operations(status, handler_started_at);
            CREATE INDEX idx_agent_attempts_status_ended ON agent_attempts(status, ended_at);
            CREATE INDEX idx_tool_operations_status ON tool_operations(status);
            CREATE TABLE runtime_events(event_id PRIMARY KEY,event_type,attempt_id,agent_run_id,
                task_run_id,payload_json,created_at);
        """)
        db.execute(next(sql for sql in CURRENT_OBLIGATION_INDEX_SQL if "idx_agent_runs_current_run" in sql))
        repo = object.__new__(repository.RuntimeRepository)
        repo.db_path = tmp_path / "owners/local/main/runtime.db"
        repo._runtime_connection = lambda: nullcontext(db)
        repo._reopen_task_run_for_attempt_conn = lambda *_: None
        monkeypatch.setattr(repository, "new_id", lambda _: "synthetic")
        before = activity.orphan_changes.cursor()
        assert not repo.has_orphan_obligations()
        repo.create_agent_run(task_run_id="task", run_id="run")
        assert not db.in_transaction and repo.has_orphan_obligations()
        with pytest.raises(sqlite3.IntegrityError):
            repo.create_agent_run(task_run_id="task", run_id="run")
        db.rollback()
        db.execute("UPDATE agent_runs SET status='done'")
        db.execute("INSERT INTO agent_attempts VALUES ('attempt','synthetic','pending',0)")
        assert repo.has_orphan_obligations()
        assert repo.remember_runner_session_exit(
            {"run_id": "run", "attempt_id": "attempt", "session_id": "session", "ended_at": 8})
        assert not db.in_transaction
        _, homes, gap = activity.orphan_changes.read(before)
        assert not gap and homes == (repo.db_path.parent,) * 2
        db.execute("UPDATE agent_attempts SET status='done',ended_at=8")
        assert not repo.has_orphan_obligations()
        db.execute("INSERT INTO tool_operations VALUES ('EXECUTING',1)")
        assert repo.has_orphan_obligations()


def test_ring_overflow_recovers_missed_owner_and_deduplicates(tmp_path, monkeypatch):
    changes = activity.OrphanChanges()
    changes.capacity = 2
    monkeypatch.setattr(loops, "orphan_changes", changes)
    f = _fixture(tmp_path, monkeypatch, count=2)
    first, second = f.owners
    f.unresolved.add(first)
    f.tick(0)
    f.calls.clear()
    home = f.agents[first].home_paths.owner_home_dir
    (home / "agents" / "synthetic").mkdir(parents=True)
    target = NS(identity=first, home_dir=home)
    monkeypatch.setattr(loops, "discover_owner_home_page", lambda *_, **__: NS(targets=[target], next_cursor=None))
    changes.note(home)
    for _ in range(4):
        changes.note(f.agents[second].home_paths.owner_home_dir)
    assert len(changes._ring) == 2
    f.tick(10)
    assert [owner for _, owner in f.calls] == [second, first]
    assert list(f.loop._watched.values()) == [first] and len(f.loop._ready) == 1
    f.unresolved.clear()
    f.tick(70)
    assert [at for at, owner in f.calls if owner == first] == [10, 70]
    assert not f.loop._watched and not f.loop._ready


def test_local_user_keeps_managed_lease_and_cold_continuation(tmp_path, monkeypatch):
    f = _fixture(tmp_path, monkeypatch)
    user = OwnerIdentity.local_user("ordinary")
    target = f.agents[f.owners[0]]
    target.identity = user
    target.home_paths.owner_home_dir = f.root / "local/ordinary"
    visits, leases = [], []

    def settle(*, after, **_):
        visits.append(after)
        return "next" if not after else None

    def acquire(owner, *, touch):
        leases.append((owner, touch))
        return nullcontext(target)

    target.subagents.lifecycle = NS(settle_orphaned_running_page=settle)
    managed = NS(handles=lambda owner: owner == user, acquire_pinned=acquire)
    f.loop._ensure_managed_owner_pool = lambda: managed
    monkeypatch.setattr(loops, "_owner_has_orphaned_subagent_run", lambda *_a, **_kw: True)
    f.unresolved.add(f.owners[0])
    f.tick(0)
    activity.note_orphan_change(target.home_paths.owner_home_dir)
    for at in (1, 2, 3):
        f.tick(at)
    assert visits == ["", "next"]
    assert leases == [(user, False)] * 3
    assert not f.loop._orphan_owners and not f.loop._orphan_settle_after


def test_nonempty_runtime_index_uncertainty_and_provider_wait_stay_armed(tmp_path, monkeypatch):
    f = _fixture(tmp_path, monkeypatch)
    agent = f.agents[f.base]
    report = {"provider_supply_redispatched": 0}
    assert sweep.orphan_supervision_idle(agent, report)
    assert not sweep.orphan_supervision_idle(agent, {"skipped_locked": 1})
    assert not sweep.orphan_supervision_idle(agent, dict(report, canonical_row_load_errors=1))
    manager = agent.subagents
    manager.list_current_runs_report = lambda **_: NS(
        runs=[NS(failure_type="transient_error")], complete=True, pending_ids=[], load_errors=[])
    monkeypatch.setattr(sweep, "_provider_retry_budget_exhausted", lambda *_: False)
    assert not sweep.orphan_supervision_idle(agent, report)
    manager.persistence.run_index.recovery_page = lambda **_: NS(
        run_ids=("synthetic",), pending_ids=(), after="", complete=True)
    assert not sweep.orphan_supervision_idle(agent, report)


def test_notice_seen_while_stale_idle_result_still_in_flight(tmp_path, monkeypatch):
    f = _fixture(tmp_path, monkeypatch)
    owner = f.owners[0]
    f.loop._registry.record(owner)
    done = [False]

    class Deferred(_Executor):
        def submit(self, callback, *args):
            future = super().submit(callback, *args)
            future.done = lambda: done[0]
            return future

    f.loop._owner_executor = Deferred()
    f.tick(0)
    assert len(f.loop._owner_inflight) == 1
    activity.note_orphan_change(f.agents[owner].home_paths.owner_home_dir)
    f.tick(1)
    done[0] = True
    f.tick(2)
    f.tick(59)
    assert owner in f.loop._watched.values() and not f.loop._owner_inflight
    f.tick(60)
    assert [at for at, key in f.calls if key == owner] == [60]
    assert not f.loop._watched and not f.loop._ready


def test_cold_pages_do_not_burst_on_continuation(tmp_path, monkeypatch):
    f = _fixture(tmp_path, monkeypatch)
    f.tick(0)
    admissions = []

    def page(_root, *, limit, after_cursor):
        admissions.append((limit, after_cursor))
        cursor = ("feishu", "user", "a") if after_cursor is None else None
        return NS(targets=(), next_cursor=cursor, scanned=0)

    monkeypatch.setattr(loops, "discover_owner_home_page", page)
    for at in range(7200, 7205):
        f.tick(at)
    assert admissions == [(1, None)]
    f.tick(7205)
    assert admissions[-1] == (1, ("feishu", "user", "a"))
    f.tick(7250)
    f.tick(14399)
    assert len(admissions) == 2
