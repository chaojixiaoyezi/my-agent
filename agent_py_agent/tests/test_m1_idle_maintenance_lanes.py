"""维护提示只免除已证明空闲的工作；提交、到龄、未决和身份更换仍走原入口。"""
from types import SimpleNamespace as NS

import pytest

from agent_py_agent.agent.conversation import session_tasks
from agent_py_agent.agent.gateway_parts import control_operation_service as controls
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as capacity
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    resolve_owner_home_location,
)
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.test_s4_5g_idle_floor import DAY, _full_pass, _receipt, _settle_directory

CONFIG = NS(orphan_supervision_interval_seconds=60, owner_agent_pool_max_agents=256,
            owner_maintenance_scan_interval_seconds=60)


@pytest.fixture(params=[OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "idle-example")])
def owner(request):
    return request.param


def test_learning_empty_directory_sleeps_but_new_task_and_in_place_writers_do_not(tmp_path, monkeypatch, owner):
    from agent_py_agent.tests.kept_helpers import put_kept

    owner_home = resolve_owner_home_location(tmp_path, owner).owner_home_dir
    root = owner_home / "conversations" / "session_tasks"
    root.mkdir(parents=True)
    reads = []
    clock = [1.0]
    monkeypatch.setattr(session_tasks, "time", NS(monotonic=lambda: clock[0]))

    def page(**kwargs):
        reads.append(clock[0])
        return dict(items=[], next_cursor=None, coverage="complete", load_errors=[])

    tasks = NS(list_page=lambda: None, pending_learning_page=page)
    store = NS(storage=NS(session_tasks_dir=root), session_tasks=tasks)
    host = NS(conversation_store=store, subagents=NS(runtime_db=object()))
    session_tasks.repair_pending_completed_task_learning_wakes(host, deadline=clock[0] + 100.0)
    for clock[0] in (6.0, 60.0, 1800.0):
        assert not session_tasks.completed_learning_repair_due(host)
    assert reads == [1.0]
    clock[0] = 1801.0
    assert session_tasks.completed_learning_repair_due(host)
    session_tasks.repair_pending_completed_task_learning_wakes(host, deadline=clock[0] + 100.0)
    assert not session_tasks.completed_learning_repair_due(host)
    put_kept(root / "published.json", {"id": "published"})
    assert session_tasks.completed_learning_repair_due(host)
    session_tasks.repair_pending_completed_task_learning_wakes(host, deadline=clock[0] + 100.0)
    assert not session_tasks.completed_learning_repair_due(host)
    put_kept(root / "published.json", {"id": "published", "rev": 2})
    assert session_tasks.completed_learning_repair_due(host)


def test_receipt_deadline_and_new_write_bypass_quiet_proof(tmp_path, owner):
    paths = gateway_paths_from_root(tmp_path)
    now = DAY * 100
    first = _receipt(paths, "young", updated_at=now - DAY * 7 + 90, owner=owner)
    _settle_directory(paths)
    _full_pass(paths, now=now)
    assert controls.control_retention_idle_seconds(paths, now=now, retention_days=7) >= 60
    assert controls.control_retention_idle_seconds(paths, now=now + 89, retention_days=7) == 1
    assert _full_pass(paths, now=now + 89)["examined"] == 0
    expired = _receipt(paths, "other", updated_at=now - DAY * 8, owner=owner)
    assert controls.control_retention_idle_seconds(paths, now=now + 89, retention_days=7) is None
    _settle_directory(paths)
    _full_pass(paths, now=now + 89)
    assert not expired.exists() and first.exists()
    _full_pass(paths, now=now + 91)
    assert not first.exists()


def test_idle_orphan_change_skips_only_the_settled_cooldown(tmp_path, owner):
    home = NS(owners_dir=tmp_path / "owners")
    loop = loops._GatewayOrphanReconciler(NS(agent=NS(home_paths=home, config=CONFIG)))
    key = loop._owner_key(owner)
    loop._next_discovery_at = 999
    loop._bootstrap = False
    calls = []
    loop._base_executor = loop._owner_executor = NS(submit=lambda *args: calls.append(args) or NS())
    loop._base_pending = False
    if owner == OwnerIdentity.local_main():
        loop._base_next_at = 60.0
    else:
        loop._idle_until[key] = 60.0
    try:
        for now in (2, 4, 10):
            loop._submit_base_sweep(now)
            loop._submit_owner_sweeps(now)
        assert not calls
        loop._note_owner_ref(loop._owner_ref(key), changed=True)
        for now in (12, 13):
            loop._submit_base_sweep(now)
            loop._submit_owner_sweeps(now)
        assert len(calls) == 1
    finally:
        loop._journal.close()


def test_maintenance_due_only_does_not_rescan_other_owners(tmp_path, monkeypatch, owner):
    home = NS(owners_dir=tmp_path / "owners", root=tmp_path)
    loop = loops._GatewayOwnerMaintenanceController(NS(agent=NS(home_paths=home, config=CONFIG)))
    loop._startup_started_at = -1000
    loop._discovery_seeded = True
    calls, due, alarms = [], [], []
    hints = NS(index=NS(due_owners=lambda *a, **k: tuple(due)), _hint_failures=0, base_untouched=lambda now: False,
               timer=NS(schedule=lambda key, at: alarms.append((key, at))))
    loop._wake_hints = hints
    monkeypatch.setattr(loops, "_cleanup_loaded_runtime_safety", lambda agent: None)
    monkeypatch.setattr(loop, "_advance_global_index_compaction", lambda *a: calls.append("global"))
    monkeypatch.setattr(loop, "_maintain_base_owner_isolated", lambda *a: calls.append("base"))
    monkeypatch.setattr(loop, "_discover_maintenance_owners", lambda *a: calls.append("audit") or 0)

    def run(identity, *args):
        loop._priority.clear()
        calls.append(identity)

    monkeypatch.setattr(loop, "_run_scoped_owner", run)
    loop.tick(now=1000)
    assert calls == ["global", "base", "audit"]
    calls.clear()
    loop._publish_scheduler_history_continuation(hints)
    loop.tick(now=1002)
    assert not calls
    due.append((owner.provider, owner.owner_kind, owner.owner_id))
    loop.tick(now=1003)
    assert calls == ["base" if owner == OwnerIdentity.local_main() else owner]
    assert hints._hint_failures == 0
    calls.clear()
    due.clear()
    loop.tick(now=1059)
    loop._publish_scheduler_history_continuation(hints)
    assert alarms == [(("maintenance-audit", "maintenance"), 1060)]
    loop.tick(now=1060)
    assert calls == ["global", "base", "audit"]


def test_capacity_quiet_proof_requires_stable_empty_projection(tmp_path, monkeypatch, owner):
    home = resolve_owner_home_location(tmp_path, owner).owner_home_dir
    directory = capacity.owner_capacity_dir(NS(owner_home_dir=home))
    directory.mkdir(mode=0o700, parents=True)
    projection = capacity._capacity_index(directory)
    with projection.connect(write=True) as db:
        db.execute("UPDATE coverage SET complete=1")
    runs = []
    old = capacity._maintain_capacity_slice

    def counted(*args, **kwargs):
        runs.append(1)
        return old(*args, **kwargs)

    clock = [10.0]
    monkeypatch.setattr(capacity, "time", NS(**(dict(vars(capacity.time)) | {"monotonic": lambda: clock[0]})))
    monkeypatch.setattr(capacity, "_maintain_capacity_slice", counted)
    assert not capacity._run_owner_capacity_maintenance(directory)
    assert not capacity._run_owner_capacity_maintenance(directory)
    assert len(runs) == 1
    (directory / "ledger.json").write_text('{"schema":1,"workspaces":[],"reservations":{}}')
    assert not capacity._run_owner_capacity_maintenance(directory)
    assert len(runs) == 2
    clock[0] += 59
    assert not capacity._run_owner_capacity_maintenance(directory)
    assert len(runs) == 2
    clock[0] += 1
    assert not capacity._run_owner_capacity_maintenance(directory)
    assert len(runs) == 3
    (directory / "ledger.json").write_text(
        '{"schema":1,"workspaces":[],"reservations":{"one":{"workspace":"synthetic",'
        '"count":1,"expires_at":4102444800,"run_ids":[]}}}',
    )
    assert not capacity._run_owner_capacity_maintenance(directory)
    assert not capacity._run_owner_capacity_maintenance(directory)
    assert len(runs) == 5
    with projection.connect(write=True) as db:
        db.execute("UPDATE coverage SET complete=0")
    capacity._run_owner_capacity_maintenance(directory)
    assert len(runs) == 6


def test_control_proof_avoids_receipt_work_not_pool_retirement(tmp_path, monkeypatch, owner):
    from agent_py_agent.agent.io import sqlite_pool

    dispatcher = object.__new__(loops._RequestDispatcher)
    dispatcher.paths = paths = gateway_paths_from_root(tmp_path)
    dispatcher.bootstrap_agent = NS(config=CONFIG)
    dispatcher._log_connection_budget = lambda **kwargs: None
    now = 100 * DAY
    monkeypatch.setattr(loops, "time", NS(time=lambda: now))
    _receipt(paths, "stable", updated_at=now, owner=owner)
    _settle_directory(paths)
    _full_pass(paths, now=now)
    calls = []
    prune = controls.prune_terminal_control_operations

    def counted(*args, **kwargs):
        calls.append("receipt")
        return prune(*args, **kwargs)

    monkeypatch.setattr(controls, "prune_terminal_control_operations", counted)
    monkeypatch.setattr(sqlite_pool, "schedule_idle_retirement", lambda **kwargs: calls.append("pool"))
    assert dispatcher._retain_control_operations_once()["receipt_idle_seconds"] >= 60
    assert calls == ["pool"]
    changed = _receipt(paths, "arrived", updated_at=now - 8 * DAY, owner=owner)
    dispatcher._retain_control_operations_once()
    assert calls == ["pool", "receipt", "pool"] and not changed.exists()


@pytest.mark.parametrize("indexed", [True, False])
def test_seed_has_bounded_frontier_and_keeps_cursor(tmp_path, monkeypatch, indexed):
    home = NS(owners_dir=tmp_path / "owners", root=tmp_path)
    loop = loops._GatewayOwnerMaintenanceController(NS(agent=NS(home_paths=home, config=CONFIG)))
    if indexed:
        loop._wake_hints = NS(index=object(), maintenance_settled=lambda *_: False)
    next_owner, visited = iter(range(200)), []

    def page(root, *, limit, after_cursor):
        if visited:
            assert after_cursor == ("feishu", "user", visited[-1])
        targets = []
        for _ in range(limit):
            item = next(next_owner, None)
            if item is None:
                break
            targets.append(NS(identity=OwnerIdentity.provider_user("feishu", f"idle-{item:03}"), home_dir=root / f"idle-{item:03}"))
        cursor = ("feishu", "user", targets[-1].identity.owner_id) if len(targets) == limit else None
        return NS(targets=targets, scanned=len(targets), next_cursor=cursor)

    monkeypatch.setattr(loops, "discover_owner_home_page", page)
    monkeypatch.setattr(loop, "_run_scoped_owner", lambda i, *args: visited.append(i.owner_id))
    for _ in range(4 if indexed else 2):
        count = loop._discover_maintenance_owners(100, [], set(), float("inf"), 64)
        assert count <= loops._OWNER_MAINTENANCE_PRIORITY_OWNERS_COUNT * (1 if indexed else 2)
        if loop._cursor:
            assert loop._scheduler_history_wait() < 1
    assert loop._scheduler_history_wait() == 60
    assert loop._discovery_seeded and len(set(visited)) == len(visited) == 200


def test_inflight_writes_keep_cadence_then_settled_change_wakes_now(tmp_path, monkeypatch, owner):
    from agent_py_agent.agent import owner_activity_index
    from agent_py_agent.agent.agent_core.orchestration.dispatch import capability_auto_sweep
    from agent_py_agent.tests.test_gateway_orphan_idle import _fixture

    f = _fixture(tmp_path, monkeypatch)
    identity = f.base if owner == f.base else f.owners[0]
    key = f.loop._owner_key(identity)
    home = f.agents[identity].home_paths.owner_home_dir
    home.mkdir(parents=True)
    if identity != f.base:
        assert f.loop._note_owner_ref(f.loop._owner_ref(key), changed=True)

    def during(agent):
        if agent.identity == identity:
            owner_activity_index.note_orphan_change(home)
        return f.supervise(agent)

    try:
        monkeypatch.setattr(capability_auto_sweep, "supervise_stalled_orphans", during)
        f.tick(0)
        monkeypatch.setattr(capability_auto_sweep, "supervise_stalled_orphans", f.supervise)
        for at in (1, 59, 60):
            f.tick(at)
        assert [at for at, who in f.calls if who == identity] == [0, 60]
        owner_activity_index.note_orphan_change(home)
        f.tick(61)
        assert [at for at, who in f.calls if who == identity] == [0, 60, 61]
    finally:
        f.loop._journal.close()
