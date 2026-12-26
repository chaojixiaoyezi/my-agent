"""孤儿控制拍：假时钟、同步执行器、合成执行者观测。"""
import os
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import Future
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from agent_py_agent.agent import owner_activity_index as activity
from agent_py_agent.agent.agent_core.orchestration.dispatch import capability_auto_sweep as sweep
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli import gateway_loops as loops


class _Executor:
    def submit(self, callback, *args):
        finished = Future()
        finished.set_result(callback(*args))
        return finished


def _fixture(tmp_path, monkeypatch, count=1, extra=()):
    root = tmp_path / "owners"
    base = OwnerIdentity.local_main()
    owners = [OwnerIdentity.provider_user("feishu", f"user{i}") for i in range(count)]
    clock, calls, unresolved = [0.0], [], set()
    monkeypatch.setattr(loops, "time", NS(monotonic=lambda: clock[0]))
    config = NS(owner_agent_pool_max_agents=256, orphan_supervision_interval_seconds=60)

    def agent(identity):
        bucket = "groups" if identity.owner_kind == "group" else "users"
        home = root / "local/main" if identity == base else root / "providers/feishu" / bucket / identity.owner_id
        manager = NS(
            workspace=home / "subagents",
            runtime_db=NS(has_orphan_obligations=lambda: identity in unresolved, has_running_attempt=lambda **_: False),
            persistence=NS(workspace_has_no_subagents=lambda verify_disk: False, run_index=NS(recovery_page=lambda **_: NS(
                run_ids=(), pending_ids=(), after="", complete=True))),
            list_current_runs_report=lambda **_: NS(runs=[], load_errors=[], pending_ids=[], complete=True),
        )
        return NS(identity=identity, subagents=manager, config=config,
                  home_paths=NS(owners_dir=root, owner_home_dir=home))

    agents = {identity: agent(identity) for identity in [base, *owners, *extra]}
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
    journal, pages = f.loop._journal, []
    original_read = journal.read
    monkeypatch.setattr(journal, "read", lambda after: pages.append(after) or original_read(after))
    for now in range(60, 120):
        f.tick(now)
    scoped = sum(owner != f.base for _, owner in f.calls)
    # 空闲分钟：持久标记每拍只做一次计数器点查，不翻页、不按 owner 数增长。
    assert (scoped, len(f.calls) - scoped, len(snapshots), len(pages)) == (0, 0, 0, 0)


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
            CREATE TABLE agent_attempts(attempt_id PRIMARY KEY, agent_run_id, status, started_at, ended_at);
            CREATE TABLE tool_operations(status, handler_started_at);
            CREATE INDEX idx_tool_operations_status ON tool_operations(status);
            CREATE TABLE runtime_events(event_id PRIMARY KEY,event_type,attempt_id,agent_run_id,
                task_run_id,payload_json,created_at);
        """)
        _obligation_indexes(db, CURRENT_OBLIGATION_INDEX_SQL)
        repo = object.__new__(repository.RuntimeRepository)
        repo.db_path = tmp_path / "owners/local/main/runtime.db"
        repo._runtime_connection = repo._read_leaf = lambda: nullcontext(db)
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
        db.execute("INSERT INTO agent_attempts VALUES ('attempt','synthetic','pending',0,0)")
        assert repo.has_orphan_obligations()
        assert repo.remember_runner_session_exit(
            {"run_id": "run", "attempt_id": "attempt", "session_id": "session", "ended_at": 8})
        assert not db.in_transaction
        _, refs, gap = activity.orphan_changes.read(before)
        root = Path(os.path.realpath(tmp_path))
        assert not gap and refs == ((root, "local/main"),) * 2
        # 同一提交也落进跨进程持久标记：一行，seq 取最后一次。
        assert [tuple(row) for row in activity.OrphanJournalReader(root).read(0)] == [("local/main", 2)]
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
    assert sorted(owner.owner_id for _, owner in f.calls) == [first.owner_id, second.owner_id]  # 谁先谁后不约定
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
    f.tick(61)
    assert owner in f.loop._watched.values() and not f.loop._owner_inflight
    f.tick(62)  # 冷却从控制线程收割（t=2）起算。
    assert [at for at, key in f.calls if key == owner] == [62]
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



def _obligation_indexes(db, statements):
    for sql in statements:
        if "ON agent_runs(run_id" in sql or "ON agent_attempts(" in sql:
            db.execute(sql)


_SCHEMA = """
    CREATE TABLE agent_runs(agent_run_id PRIMARY KEY, task_run_id, parent_agent_run_id, delegation_id,
        run_id, role, status, current_attempt_id, current_attempt_generation, workspace_epoch, created_at, updated_at);
    CREATE TABLE agent_attempts(attempt_id PRIMARY KEY, agent_run_id, status, started_at, ended_at);
    CREATE TABLE tool_operations(status, handler_started_at);
    CREATE INDEX idx_tool_operations_status ON tool_operations(status);
    CREATE TABLE runtime_events(event_id PRIMARY KEY,event_type,attempt_id,agent_run_id,
        task_run_id,payload_json,created_at);
"""

# 另一个进程走生产提交路径开工：只有持久状态能跨过进程边界，进程内提示环不共享。
_OTHER_PROCESS = """
import sqlite3, sys
from contextlib import nullcontext
from pathlib import Path
from agent_py_agent.agent.runtime_db import repository
from agent_py_agent.agent.runtime_db.current_obligations import CURRENT_OBLIGATION_INDEX_SQL
db = sqlite3.connect(":memory:")
db.row_factory = sqlite3.Row
db.executescript(sys.argv[2])
for sql in CURRENT_OBLIGATION_INDEX_SQL:
    if "ON agent_runs(run_id" in sql or "ON agent_attempts(" in sql:
        db.execute(sql)
repo = object.__new__(repository.RuntimeRepository)
repo.db_path = Path(sys.argv[1]) / "runtime.db"
repo._runtime_connection = repo._read_leaf = lambda: nullcontext(db)
repo._reopen_task_run_for_attempt_conn = lambda *_: None
repo.create_agent_run(task_run_id="task", run_id="run")
"""


def _arm_dying_runner(f, monkeypatch, owner):
    """合成 RUNNING 子代理与执行者存活事实；alive[0]=False 即静默死亡。"""
    target = f.agents[owner]
    session = {"worker_pid": 17, "status": "running", "in_process": False, "heartbeat_at": 1}
    task = NS(id="synthetic", status="RUNNING", attributes={"runner_session": session},
              runner_active_attempt_id="")
    recovered, alive = [], [True]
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
    return alive, recovered


@pytest.mark.parametrize("local", [False, True])
def test_runner_started_by_other_process_is_recovered_within_cadence(tmp_path, monkeypatch, local):
    f = _fixture(tmp_path, monkeypatch)
    owner = f.base if local else f.owners[0]
    home = f.agents[owner].home_paths.owner_home_dir
    home.mkdir(parents=True)
    f.tick(0)
    f.calls.clear()
    alive, recovered = _arm_dying_runner(f, monkeypatch, owner)
    f.unresolved.add(owner)
    subprocess.run([sys.executable, "-X", "gil=0", "-c", _OTHER_PROCESS, str(home), _SCHEMA],
                   check=True, timeout=300, env=dict(os.environ))
    f.tick(60)
    alive[0] = False  # 另一进程的执行者静默死亡，本进程没有任何提示。
    f.tick(119)
    assert not recovered
    f.tick(120)
    assert recovered == ["PENDING"]
    assert [at for at, key in f.calls if key == owner] == [60, 120]


def test_host_command_run_is_published_after_commit(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from agent_py_agent.agent.runtime_db import repository

    f = _fixture(tmp_path, monkeypatch)
    owner = f.owners[0]
    f.tick(0)
    f.calls.clear()
    repo = object.__new__(repository.RuntimeRepository)
    repo.db_path = f.agents[owner].home_paths.owner_home_dir / "runtime.db"
    committed, published = [], []

    @contextmanager
    def transaction():
        yield NS(execute=lambda *_: None)
        committed.append(True)

    def publish(home):
        published.append(bool(committed))
        activity.note_orphan_change(home)

    repo.transaction = transaction
    monkeypatch.setattr(repository, "note_orphan_change", publish)
    monkeypatch.setattr(repository, "read_host_command", lambda *_: None)
    monkeypatch.setattr(repository, "insert_host_command", lambda *_a, **_k: f.unresolved.add(owner) or "binding")
    assert repo.register_host_command("synthetic-request") == "binding"
    assert published == [True]
    f.tick(60)
    assert [at for at, key in f.calls if key == owner] == [60]


def test_symlinked_owner_path_maps_to_the_canonical_owner(tmp_path, monkeypatch):
    f = _fixture(tmp_path, monkeypatch)
    owner = f.owners[0]
    real = f.agents[owner].home_paths.owner_home_dir
    real.mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path, target_is_directory=True)
    f.tick(0)
    f.calls.clear()
    f.unresolved.add(owner)
    activity.note_orphan_change(alias / real.relative_to(tmp_path))
    f.tick(60)
    assert [at for at, key in f.calls if key == owner] == [60]


def test_owner_created_after_overflow_is_not_skipped(tmp_path, monkeypatch):
    changes = activity.OrphanChanges()
    changes.capacity = 2
    monkeypatch.setattr(loops, "orphan_changes", changes)
    group = OwnerIdentity.provider_group("feishu", "g001")
    f = _fixture(tmp_path, monkeypatch, count=130, extra=(group,))
    for owner in f.owners:
        f.agents[owner].home_paths.owner_home_dir.mkdir(parents=True)
    for at in range(10):
        f.tick(at)
    assert not f.loop._backfill
    f.calls.clear()
    home = f.agents[group].home_paths.owner_home_dir
    (home / "agents" / "run").mkdir(parents=True)
    (home / "agents" / "run" / "state.json").write_text('{"status": "RUNNING"}', encoding="utf-8")
    f.unresolved.add(group)
    changes.note(home)
    for owner in f.owners[:4]:
        changes.note(f.agents[owner].home_paths.owner_home_dir)  # 环被覆盖，新群的提示丢了。
    for at in range(10, 70):
        f.tick(at)
    assert [at for at, key in f.calls if key == group][:1] == [10]


def _runtime_db(path, *, open_run):
    from contextlib import closing

    from agent_py_agent.agent.runtime_db.current_obligations import CURRENT_OBLIGATION_INDEX_SQL

    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(_SCHEMA)
        _obligation_indexes(db, CURRENT_OBLIGATION_INDEX_SQL)
        if open_run:
            db.execute("INSERT INTO agent_runs(agent_run_id, run_id, task_run_id, status) "
                       "VALUES('synthetic', 'run', 'task', 'created')")


def test_startup_prefilter_reads_both_runtime_databases(tmp_path):
    import time

    from agent_py_agent.agent.owner_wake_discovery import owner_needs_orphan_probe

    home = tmp_path / "owners/providers/feishu/users/user0"
    _runtime_db(home / "runtime.db", open_run=False)
    _runtime_db(home / "data" / "runtime.db", open_run=False)
    assert not owner_needs_orphan_probe(home, deadline=time.monotonic() + 5)
    (home / "data" / "runtime.db").unlink()
    _runtime_db(home / "data" / "runtime.db", open_run=True)
    # 新建的空规范库不能遮蔽存量 data 库里仍未结的运行。
    assert owner_needs_orphan_probe(home, deadline=time.monotonic() + 5)


def test_startup_prefilter_skips_terminal_history_but_keeps_actionable_projections(tmp_path):
    import time

    from agent_py_agent.agent.owner_wake_discovery import owner_needs_orphan_probe

    home = tmp_path / "owners/providers/feishu/users/user0"
    agents = home / "agents"
    (agents / "done").mkdir(parents=True)
    (agents / "done" / "state.json").write_text('{"status": "DONE"}', encoding="utf-8")
    (agents / "archived_subagents_2026_11.jsonl").write_text("{}\n", encoding="utf-8")
    assert not owner_needs_orphan_probe(home, deadline=time.monotonic() + 5)
    for status in ("RUNNING", "FAILED"):
        (agents / status).mkdir()
        (agents / status / "state.json").write_text('{"status": "%s"}' % status, encoding="utf-8")
        assert owner_needs_orphan_probe(home, deadline=time.monotonic() + 5)
        (agents / status / "state.json").unlink()
        (agents / status).rmdir()


def test_supply_failure_the_supervisor_never_redispatches_does_not_pin_owner(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core.runner import dispatch as runner_dispatch
    from agent_py_agent.agent.subagents import runner_session_liveness

    f = _fixture(tmp_path, monkeypatch)
    agent = f.agents[f.owners[0]]
    task = NS(id="synthetic", status="FAILED", failure_type="transient_error", attributes={})
    agent.subagents.list_current_runs_report = lambda **_: NS(
        runs=[task], complete=True, pending_ids=[], load_errors=[])
    decision = [NS(allowed=False, reason="parent_link_closed", task_status="")]
    monkeypatch.setattr(sweep, "_select_supervision_current_runs", lambda *_, **__: [task])
    monkeypatch.setattr(sweep, "conversation_lifecycle_decisions", lambda *_: {task.id: decision[0]})
    monkeypatch.setattr(sweep, "_provider_retry_budget_exhausted", lambda *_: False)
    monkeypatch.setattr(runner_session_liveness, "has_fresh_runner_session", lambda _: False)
    monkeypatch.setattr(runner_dispatch, "_is_dispatch_runner_candidate", lambda *_, **__: False)
    report = sweep.redispatch_provider_supply_failures(agent)
    assert sweep.orphan_supervision_idle(agent, report)
    decision[0] = NS(allowed=True)  # 仍可重派、额度未尽：继续按 60 秒节奏。
    report = sweep.redispatch_provider_supply_failures(agent)
    assert not sweep.orphan_supervision_idle(agent, report)


def test_worker_threads_never_write_controller_tables(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    f = _fixture(tmp_path, monkeypatch, count=4)
    control, writers = threading.current_thread(), []

    class Recorded(dict):
        def __setitem__(self, key, value):
            writers.append(threading.current_thread() is control)
            super().__setitem__(key, value)

    f.loop._owner_next_at = Recorded()
    for owner in f.owners:
        f.unresolved.add(owner)
        f.loop._registry.record(owner)
    with ThreadPoolExecutor(4) as pool:
        f.loop._owner_executor = pool
        f.tick(0)
    f.tick(1)
    assert len(writers) >= 8 and all(writers)


def test_deleted_owner_with_failing_lane_leaves_the_watch_list(tmp_path, monkeypatch):
    f = _fixture(tmp_path, monkeypatch, count=2)
    gone, kept = f.owners
    f.agents[kept].home_paths.owner_home_dir.mkdir(parents=True)

    from concurrent.futures import Future

    def broken(*_args, **_kwargs):
        raise RuntimeError("synthetic pool failure")

    class Capturing:
        def submit(self, callback, *args):
            future = Future()
            try:
                future.set_result(callback(*args))
            except Exception as exc:
                future.set_exception(exc)
            return future

    f.loop._owner_pool = NS(get=broken)
    f.loop._owner_executor = Capturing()
    for owner in f.owners:
        f.loop._registry.record(owner)
    f.tick(0)
    # 失败车道不能证明空闲：目录还在的继续 60 秒重试，目录已删的出名单。
    assert list(f.loop._watched.values()) == [kept]


def test_mark_first_read_while_owner_sweep_in_flight_needs_one_more_sweep(tmp_path, monkeypatch):
    f = _fixture(tmp_path, monkeypatch)
    owner = f.owners[0]
    f.loop._registry.record(owner)
    done, busy = [False], [True]
    real_last_seq = activity.OrphanJournalReader.last_seq

    def last_seq(reader):
        if busy[0]:
            raise sqlite3.OperationalError("synthetic busy journal")
        return real_last_seq(reader)

    class Deferred(_Executor):
        def submit(self, callback, *args):
            future = super().submit(callback, *args)
            future.done = lambda: done[0]
            return future

    monkeypatch.setattr(activity.OrphanJournalReader, "last_seq", last_seq)
    f.loop._owner_executor = Deferred()
    f.tick(0)  # 首读失败；该 owner 的扫描在途，观测早于下面的提交。
    assert len(f.loop._owner_inflight) == 1
    root, ref = activity.orphan_owner_ref(f.agents[owner].home_paths.owner_home_dir)
    assert activity._note_orphan_journal(root, ref)  # 另一进程提交后只留下盘上标记。
    busy[0] = False
    f.tick(60)  # 首次读到它，算启动标记；扫描仍在途。
    done[0] = True
    f.tick(61)
    # 在途扫描可能早于该标记背后的提交，不能凭它退役删行：再扫一次。
    assert owner in f.loop._watched.values()
    assert f.loop._journal.read(0) == [(ref, 1)]
    f.tick(121)  # t=0 那次只是启动探测；这次是完整巡检，之后才退役删行。
    assert [at for at, key in f.calls if key == owner] == [121]
    assert not f.loop._watched
    f.tick(122)  # 证实空闲的标记攒成一批，下一拍一起删。
    assert f.loop._journal.read(0) == []


@pytest.mark.parametrize("identity", [
    OwnerIdentity.local_main(), OwnerIdentity.local_user("alice"), OwnerIdentity.provider_user("feishu", "user0"),
    OwnerIdentity.provider_group("feishu", "g001"), OwnerIdentity.provider_group("local", "g002"),
])
def test_owner_ref_round_trips_every_owner_kind(tmp_path, identity):
    from agent_py_agent.agent.user_space.owner_resolver import (
        owner_identity_from_owner_id,
        resolve_owner_home,
    )

    root, ref = activity.orphan_owner_ref(resolve_owner_home(tmp_path, identity).home_dir)
    key = loops._GatewayOrphanReconciler._owner_key(identity)
    assert root == Path(os.path.realpath(tmp_path)) and owner_identity_from_owner_id(ref) == identity
    assert loops._GatewayOrphanReconciler._owner_ref(key) == ref
