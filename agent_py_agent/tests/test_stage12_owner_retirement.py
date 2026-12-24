import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest
from test_hotfix_20261203_w2_retire import _tick, _world

from agent_py_agent.agent import owner_wake_discovery
from agent_py_agent.agent.contracts.storage_lane_budget import STORAGE_LANE_SLICE_ENTRIES
from agent_py_agent.agent.conversation.task_locator import resolve_task_location
from agent_py_agent.agent.gateway_parts import owner_retention


def test_regular_kept_owner_rechecks_after_shared_cooldown(tmp_path, monkeypatch):
    supervisor, pool, managed, _, _, clock = _world(tmp_path, monkeypatch, ordinary=1, managed=1)
    checked = []
    monkeypatch.setattr(owner_wake_discovery, "owner_retirement_readiness",
                        lambda home, **_kwargs: checked.append(home.name) or owner_wake_discovery.OwnerRetirementState.PRESENT)
    try:
        clock.now = 200
        _tick(supervisor)
        maintenance = supervisor._owner_retire_maintenance
        maintenance.future.result(timeout=5)
        _tick(supervisor)
        maintenance.future.result(timeout=5)
        _tick(supervisor)

        clock.now += owner_retention._OWNER_RETIRE_PERIOD_SECONDS
        _tick(supervisor)
        assert maintenance.future is None
        assert checked == ["ordinary-0", "managed-0"]

        clock.now = 200 + owner_retention.OWNER_MEMORY_PRESSURE_RECHECK_SECONDS
        _tick(supervisor)
        maintenance.future.result(timeout=5)
        assert checked == ["ordinary-0", "managed-0", "ordinary-0", "managed-0"]
        assert pool.active_count() == managed.gauges()["cached"] == 1
    finally:
        owner_retention.shutdown_owner_retirement(supervisor)


def test_readiness_reads_native_active_runtime_without_tree_walk(tmp_path, monkeypatch):
    home = tmp_path
    database = home / "runtime.db"
    repo = owner_wake_discovery.RuntimeRepository(database)
    run = repo.create_task_run(task_id="task-stage12")
    # 1117 含 current-run 活跃索引，未安装后续 active-tree 副索引。
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("DROP INDEX IF EXISTS idx_agent_runs_active_tree")
    (home / "tasks").mkdir()
    (home / "runs").mkdir()
    original_scandir = owner_wake_discovery.os.scandir

    def guard_scandir(path):
        assert path not in {home / "runs", home / "tasks"}
        return original_scandir(path)

    def forbid_reconcile(*args, **kwargs):
        raise AssertionError("retirement must not reconcile a task")

    monkeypatch.setattr(owner_wake_discovery.os, "scandir", guard_scandir)
    monkeypatch.setattr(owner_wake_discovery, "unfinished_task_ids", forbid_reconcile)
    assert owner_wake_discovery.owner_retirement_readiness(home, deadline=time.monotonic() + 2) is owner_wake_discovery.OwnerRetirementState.UNKNOWN
    assert repo.get_task_run(run["task_run_id"])["closed_at"] == 0
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("UPDATE task_runs SET closed_at=1 WHERE task_run_id=?", (run["task_run_id"],))
    assert owner_wake_discovery.owner_retirement_readiness(home, deadline=time.monotonic() + 2) is owner_wake_discovery.OwnerRetirementState.SETTLED


def test_legacy_records_must_receive_complete_valid_readiness_proof(tmp_path, monkeypatch):
    roots = tmp_path / "data" / "conversations"
    links = roots / "tasks"
    links.mkdir(parents=True)
    link = links / "legacy.json"
    readiness = owner_wake_discovery.owner_retirement_readiness
    states = owner_wake_discovery.OwnerRetirementState
    assert readiness(tmp_path, deadline=time.monotonic() + 2) is states.SETTLED
    link.write_text('{"task_id":"legacy","status":"active"}', encoding="utf-8")
    assert readiness(tmp_path, deadline=time.monotonic() + 2) is states.UNKNOWN
    state = tmp_path / "tasks" / "2026-08-08" / "legacy" / "work" / "state.json"
    state.parent.mkdir(parents=True)
    state.write_text('{"task_id":"legacy","status":"RUNNING"}', encoding="utf-8")
    link.write_text('{"task_id":"legacy","status":"active","task_path":"tasks/2026-08-08/legacy"}', encoding="utf-8")
    assert readiness(tmp_path, deadline=time.monotonic() + 2) is states.PRESENT
    state.write_text('{"task_id":"legacy","status":"DONE"}', encoding="utf-8")
    assert readiness(tmp_path, deadline=time.monotonic() + 2) is states.SETTLED
    link.write_text('{"task_id":"legacy","status":"done"}', encoding="utf-8")
    assert readiness(tmp_path, deadline=time.monotonic() + 2) is states.SETTLED
    link.write_text('{"task_id":"mismatch","status":"done"}', encoding="utf-8")
    assert readiness(tmp_path, deadline=time.monotonic() + 2) is states.UNKNOWN
    link.unlink()

    read = owner_wake_discovery._RetirementRead
    monkeypatch.setattr(
        owner_wake_discovery,
        "_RetirementRead",
        lambda deadline, home=None, current_store=None: read(deadline, entries=0, home=home, current_store=current_store),
    )
    link.write_text('{"task_id":"legacy","status":"done"}', encoding="utf-8")
    assert readiness(tmp_path, deadline=time.monotonic() + 2) is states.UNKNOWN


def test_concurrent_wake_publication_invalidates_settled_read(tmp_path, monkeypatch):
    wake_queue = tmp_path / "conversations" / "wake_queue" / "urgent"
    wake_queue.mkdir(parents=True)

    def publish_during_probe(*_args):
        (wake_queue / "source.json").write_text('{"wake_signal_id":"new"}', encoding="utf-8")
        return False

    monkeypatch.setattr(owner_wake_discovery, "_retirement_scheduler_present", publish_during_probe)
    assert (owner_wake_discovery.owner_retirement_readiness(tmp_path)
            is owner_wake_discovery.OwnerRetirementState.UNKNOWN)


def test_expired_retirement_deadline_preserves_owner(tmp_path):
    assert (owner_wake_discovery.owner_retirement_readiness(tmp_path, deadline=0)
            is owner_wake_discovery.OwnerRetirementState.UNKNOWN)


def test_readiness_page_resumes_unexamined_candidates_after_budget(tmp_path, monkeypatch):
    supervisor, _, _, _, _, clock = _world(tmp_path, monkeypatch, ordinary=3)
    checked = []

    def observe(home, *, deadline, **_kwargs):
        checked.append(home.name)
        clock.now = deadline
        return owner_wake_discovery.OwnerRetirementState.UNKNOWN

    monkeypatch.setattr(owner_wake_discovery, "owner_retirement_readiness", observe)
    try:
        clock.now = 200
        for name in ("ordinary-0", "ordinary-1", "ordinary-2"):
            _tick(supervisor)
            maintenance = supervisor._owner_retire_maintenance
            maintenance.future.result(timeout=5)
            assert checked[-1] == name
            _tick(supervisor)
            clock.now = maintenance.future.result(timeout=5) + owner_retention._OWNER_RETIRE_PERIOD_SECONDS
        assert checked == ["ordinary-0", "ordinary-1", "ordinary-2"]
    finally:
        owner_retention.shutdown_owner_retirement(supervisor)



@pytest.mark.parametrize("parts", [("local", "regular"), ("providers", "feishu", "users", "scoped")])
def test_cold_wake_discovery_advances_bounded_legacy_pages(tmp_path, monkeypatch, parts):
    home = tmp_path.joinpath("owners", *parts)
    link = home / "workspace" / "runtime" / "workspaces" / "original" / "conversations" / "tasks" / "legacy.json"
    link.parent.mkdir(parents=True)
    link.write_text('{"task_id":"legacy","status":"active"}', encoding="utf-8")

    for index in range(8):
        state = home / "tasks" / "2026-08-08" / f"task-{index}" / "work" / "state.json"
        state.parent.mkdir(parents=True)
        state.write_text('{"task_id":"irrelevant","status":"done"}', encoding="utf-8")
    state.write_text('{"task_id":"legacy","status":"RUNNING"}', encoding="utf-8")
    read = owner_wake_discovery._RetirementRead
    monkeypatch.setattr(
        owner_wake_discovery,
        "_RetirementRead",
        lambda deadline, home=None, current_store=None: read(deadline, entries=2, home=home, current_store=current_store),
    )

    def forbid_legacy_reconcile(*args, **kwargs):
        raise AssertionError("cold discovery must not invoke the unbounded runtime consumer")

    monkeypatch.setattr(owner_wake_discovery, "unfinished_task_ids", forbid_legacy_reconcile)
    owner_state = owner_wake_discovery._owner_fact_kind
    assert owner_state(home) == "unknown"
    assert any(owner_state(home) == "hard" for _ in range(20))
    assert owner_state(home) == "hard"
    state.write_text('{"task_id":"legacy","status":"done"}', encoding="utf-8")
    assert owner_state(home) != "hard"



def test_cold_wake_discovery_reuses_positive_task_locator(tmp_path, monkeypatch):
    home = tmp_path
    link = home / "workspace" / "runtime" / "workspaces" / "main" / "conversations" / "tasks" / "legacy.json"
    link.parent.mkdir(parents=True)
    link.write_text('{"task_id":"legacy","status":"active"}', encoding="utf-8")
    root = home / "tasks" / "2026-08-08" / "legacy"
    state = root / "work" / "state.json"
    state.parent.mkdir(parents=True)
    state.write_text('{"task_id":"legacy","status":"RUNNING","owner_id":"local/main"}', encoding="utf-8")
    located = resolve_task_location(home, "legacy")
    assert located["status"] == "found" and located["path"] == str(root)
    original = owner_wake_discovery._task_discovery_paths

    def indexed_only(root, *, links):
        assert links, "canonical locator hit should avoid the legacy directory scan"
        return original(root, links=links)

    monkeypatch.setattr(owner_wake_discovery, "_task_discovery_paths", indexed_only)
    assert any(owner_wake_discovery._has_unfinished_task_ledger(
        home, read=owner_wake_discovery._RetirementRead(time.monotonic() + 2),
    ) for _ in range(4))



def test_missing_bound_conversation_retains_owner(tmp_path):
    assert (owner_wake_discovery.owner_retirement_readiness(tmp_path, current_store=tmp_path / "known-store")
            is owner_wake_discovery.OwnerRetirementState.UNKNOWN)


def test_cold_discovery_advances_past_yielded_legacy_link_batch(tmp_path):
    owners = tmp_path / "owners"
    home = owners / "providers" / "feishu" / "users" / "stage12-owner"
    parts = ("workspace", "runtime", "workspaces", "original", "conversations", "tasks")
    links = home.joinpath(*parts)
    links.mkdir(parents=True)
    limit = owner_wake_discovery.STORAGE_LANE_SLICE_ENTRIES
    for number in range(limit + 1):
        task_id = f"legacy-{number}"
        (links / f"{task_id}.json").write_text(f'{{"task_id":"{task_id}","status":"active"}}')
    last = list(owner_wake_discovery._task_discovery_names(home, parts))[-1]
    task_id = last.removesuffix(".json")
    state = home / "tasks" / "2026-08-08" / "running" / "work" / "state.json"
    state.parent.mkdir(parents=True)
    state.write_text(f'{{"task_id":"{task_id}","status":"RUNNING"}}')

    for _ in range(20):
        page = owner_wake_discovery.discover_wake_pending_owner_page(owners)
        if page.hard_owners:
            break
    assert [owner.owner_id for owner in page.hard_owners] == ["stage12-owner"]


@pytest.mark.parametrize("links", [1, STORAGE_LANE_SLICE_ENTRIES + 1], ids=["one-listing", "paged"])
def test_failed_discovery_iterator_cannot_publish_empty_proof(tmp_path, monkeypatch, links):
    state = tmp_path / "tasks" / "2026-08-08" / "legacy" / "work" / "state.json"
    state.parent.mkdir(parents=True)
    state.write_text('{"task_id":"legacy","status":"RUNNING"}')
    link = tmp_path / "workspace" / "runtime" / "workspaces" / "original" / "conversations" / "tasks" / "legacy.json"
    link.parent.mkdir(parents=True)
    link.write_text('{"task_id":"legacy","status":"active"}')
    for number in range(1, links):
        (link.parent / f"closed-{number}.json").write_text(f'{{"task_id":"closed-{number}","status":"closed"}}')
    original, scandir = owner_wake_discovery.directory_page, os.scandir
    failing = True

    def fail_once(asked):
        nonlocal failing
        if failing and asked:
            failing = False
            raise PermissionError("injected unreadable directory page")

    def directory_page(home, parts, *args, **kwargs):
        fail_once(links > 1 and parts == link.parent.relative_to(tmp_path).parts)
        return original(home, parts, *args, **kwargs)

    def listed(target=".", *args, **kwargs):
        fail_once(links == 1 and isinstance(target, (str, os.PathLike)) and Path(target) == link.parent)
        return scandir(target, *args, **kwargs)

    monkeypatch.setattr(owner_wake_discovery, "directory_page", directory_page)
    monkeypatch.setattr(os, "scandir", listed)
    assert owner_wake_discovery._has_unfinished_task_ledger(tmp_path) is None
    # 一百多条关联一片读不完：没读完之前一直是“还不知道”，不会先说没有
    answers = [owner_wake_discovery._has_unfinished_task_ledger(tmp_path) for _ in range(20)]
    assert True in answers and False not in answers



def test_only_current_execution_lease_confirms_raw_run_activity(tmp_path):
    database = tmp_path / "runtime.db"
    repo = owner_wake_discovery.RuntimeRepository(database)
    created = repo.record_run_creation(owner_id="local/main", run_id="lease-test")
    readiness = owner_wake_discovery.owner_retirement_readiness
    states = owner_wake_discovery.OwnerRetirementState
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("DELETE FROM resource_locks")
    assert readiness(tmp_path) is states.UNKNOWN
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("""INSERT INTO resource_locks(lock_id, canonical_scope, holder_instance, attempt_id,
                     attempt_generation, workspace_epoch, lease_expires_at, created_at, updated_at)
                     SELECT 'lock-for-current-run', ?, 'test', current_attempt_id, current_attempt_generation,
                            workspace_epoch, unixepoch()+60, unixepoch(), unixepoch()
                     FROM agent_runs WHERE agent_run_id=?""",
                     (owner_wake_discovery.exec_lock_scope(created["agent_run_id"]), created["agent_run_id"]))
    assert readiness(tmp_path) is states.PRESENT
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("UPDATE resource_locks SET attempt_generation=attempt_generation-1")
    assert readiness(tmp_path) is states.UNKNOWN


def test_retirement_pages_unstarted_old_roots_and_resets_on_runtime_change(tmp_path, monkeypatch):
    database = tmp_path / "runtime.db"
    repo = owner_wake_discovery.RuntimeRepository(database)
    for number in range(3):
        task = repo.create_task_run(task_id=f"legacy-id-{number}")
        repo.create_agent_run(task_run_id=task["task_run_id"], role="main", run_id=f"legacy-run-{number}")
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("UPDATE task_runs SET created_at=1")
        conn.execute("UPDATE agent_runs SET created_at=1, status='created'")
    read = owner_wake_discovery._RetirementRead
    monkeypatch.setattr(
        owner_wake_discovery,
        "_RetirementRead",
        lambda deadline, home=None, current_store=None: read(deadline, entries=2, home=home, current_store=current_store),
    )

    readiness = owner_wake_discovery.owner_retirement_readiness
    states = owner_wake_discovery.OwnerRetirementState
    assert readiness(tmp_path, deadline=time.monotonic() + 2) is states.UNKNOWN
    assert readiness(tmp_path, deadline=time.monotonic() + 2) is states.UNKNOWN
    assert readiness(tmp_path, deadline=time.monotonic() + 2) is states.SETTLED
    with closing(sqlite3.connect(database)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM task_runs WHERE closed_at=0").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM agent_runs WHERE status='created'").fetchone()[0] == 3
    fresh = repo.create_task_run(task_id="fresh-id")
    repo.create_agent_run(task_run_id=fresh["task_run_id"], role="main", run_id="fresh-run")
    assert readiness(tmp_path, deadline=time.monotonic() + 2) is states.UNKNOWN
    assert readiness(tmp_path, deadline=time.monotonic() + 2) is states.UNKNOWN


def test_epoch_zero_open_task_remains_unknown(tmp_path):
    database = tmp_path / "runtime.db"
    repo = owner_wake_discovery.RuntimeRepository(database)
    task = repo.create_task_run(task_id="legacy-zero")
    repo.create_agent_run(task_run_id=task["task_run_id"], role="main", run_id="zero")
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("UPDATE task_runs SET created_at=0")
        conn.execute("UPDATE agent_runs SET created_at=1, status='created'")
    assert (owner_wake_discovery.owner_retirement_readiness(tmp_path, deadline=time.monotonic() + 2)
            is owner_wake_discovery.OwnerRetirementState.UNKNOWN)


def test_retirement_pages_terminal_trees_without_settling_runtime_rows(tmp_path, monkeypatch):
    database = tmp_path / "runtime.db"
    repo = owner_wake_discovery.RuntimeRepository(database)
    created = repo.record_run_creation(owner_id="local/main", role="main", run_id="terminal-tree")
    repo.create_agent_run(task_run_id=created["task_run_id"], role="worker", run_id="terminal-child",
                          parent_agent_run_id=created["agent_run_id"])
    other = repo.create_task_run(task_id="terminal-other")
    repo.create_agent_run(task_run_id=other["task_run_id"], role="general", run_id="terminal-other")
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("UPDATE agent_attempts SET status='done', ended_at=1")
        conn.execute("UPDATE agent_runs SET status='done'")
        conn.execute("DELETE FROM resource_locks")
    read = owner_wake_discovery._RetirementRead
    monkeypatch.setattr(
        owner_wake_discovery,
        "_RetirementRead",
        lambda deadline, home=None, current_store=None: read(deadline, entries=2, home=home, current_store=current_store),
    )

    def observe():
        return owner_wake_discovery.owner_retirement_readiness(tmp_path, deadline=time.monotonic() + 2)

    states = owner_wake_discovery.OwnerRetirementState
    assert observe() is states.UNKNOWN
    assert observe() is states.SETTLED
    with closing(sqlite3.connect(database)) as conn, conn:
        assert conn.execute("SELECT COUNT(*) FROM task_runs WHERE closed_at=0").fetchone()[0] == 2
        conn.execute("""INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,
                     tool_operation_generation,operation_type,canonical_scope,status,handler_started_at,
                     created_at,updated_at) VALUES ('unsettled',?,?,1,1,'tool','test','UNKNOWN',1,1,1)""",
                     (created["agent_run_id"], created["attempt_id"]))
    assert observe() is states.UNKNOWN
    assert observe() is states.UNKNOWN



def test_retirement_prefix_pages_duplicate_run_keys_and_invalidates_on_writer_change(tmp_path, monkeypatch):
    database = tmp_path / "runtime.db"
    repo = owner_wake_discovery.RuntimeRepository(database)
    anchored = repo.create_task_run(task_id="anchor")
    for _ in range(5):
        repo.create_agent_run(task_run_id=anchored["task_run_id"], role="main", run_id="duplicate")

    # 用隔离原库的 SQLite 行号验证同键续点，页不能反复经过同一前缀。
    read = owner_wake_discovery._RetirementRead
    monkeypatch.setattr(
        owner_wake_discovery,
        "_RetirementRead",
        lambda deadline, home=None, current_store=None: read(deadline, entries=2, home=home, current_store=current_store),
    )
    def observe():
        return owner_wake_discovery.owner_retirement_readiness(tmp_path, deadline=time.monotonic() + 2)

    def progress():
        key = (owner_wake_discovery.threading.get_ident(), str(tmp_path))
        return owner_wake_discovery._RETIREMENT_RUNTIME_PAGES[key]

    assert observe() is owner_wake_discovery.OwnerRetirementState.UNKNOWN
    assert progress().run_cursor[2] == 2 and not progress().runs_complete
    assert observe() is owner_wake_discovery.OwnerRetirementState.UNKNOWN
    assert progress().run_cursor[2] == 4 and not progress().runs_complete
    assert observe() is owner_wake_discovery.OwnerRetirementState.UNKNOWN
    assert progress().run_cursor[2] == 5 and progress().runs_complete

    # 已完成证明之后，较早键上的新无锚点运行使旧代次立即失效。
    new = repo.create_task_run(task_id="closed")
    repo.create_agent_run(task_run_id=new["task_run_id"], role="main", run_id="before-duplicate")
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("UPDATE task_runs SET closed_at=1 WHERE task_run_id=?", (new["task_run_id"],))
    assert observe() is owner_wake_discovery.OwnerRetirementState.UNKNOWN
    assert progress().run_cursor is None and not progress().runs_complete


def test_retirement_run_cursor_seeks_past_duplicate_group_without_prefix_replay(tmp_path):
    database = tmp_path / "runtime.db"
    owner_wake_discovery.RuntimeRepository(database)
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("""WITH RECURSIVE seq(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM seq WHERE i<4096)
                        INSERT INTO agent_runs(agent_run_id,run_id,task_run_id,created_at,updated_at)
                        SELECT printf('root-%d',i),'same','first',1,1 FROM seq""")
        conn.execute("""INSERT INTO agent_runs(agent_run_id,run_id,task_run_id,created_at,updated_at)
                        VALUES ('next-task','same','second',1,1),('next-run','then','first',1,1)""")
        vm_steps = 0

        def meter():
            nonlocal vm_steps
            vm_steps += 100
            return int(vm_steps >= 1000)

        conn.set_progress_handler(meter, 100)
        read = owner_wake_discovery._RetirementRead(time.monotonic() + 2, entries=2)
        page = owner_wake_discovery._runtime_run_retirement_page(conn, read, ("same", "first", 4095))
        conn.set_progress_handler(None, 0)
    assert [tuple(row[:3]) for row in page] == [
        ("same", "first", 4096), ("same", "second", 4097), ("then", "first", 4098),
    ]


@pytest.mark.parametrize("parts", [("local", "main"), ("providers", "feishu", "users", "owner")])
def test_retirement_resumes_181_node_terminal_tree_with_same_generation(tmp_path, parts):
    home = tmp_path.joinpath("owners", *parts)
    home.mkdir(parents=True)
    database = home / "runtime.db"
    repo = owner_wake_discovery.RuntimeRepository(database)
    task = repo.create_task_run(task_id="legacy-task")
    root = repo.create_agent_run(task_run_id=task["task_run_id"], role="main", run_id="legacy-root")
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("UPDATE agent_runs SET status='done' WHERE agent_run_id=?", (root["agent_run_id"],))
        conn.execute("""WITH RECURSIVE nodes(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM nodes WHERE i<180)
                        INSERT INTO agent_runs(agent_run_id,task_run_id,parent_agent_run_id,role,status,created_at,updated_at)
                        SELECT printf('legacy-child-%d',i),?,?,'worker','done',1,1 FROM nodes""",
                     (task["task_run_id"], root["agent_run_id"]))

    def observe():
        return owner_wake_discovery.owner_retirement_readiness(home, deadline=time.monotonic() + 2)

    key = (owner_wake_discovery.threading.get_ident(), str(home))
    states = owner_wake_discovery.OwnerRetirementState
    assert observe() is states.UNKNOWN
    before = owner_wake_discovery._RETIREMENT_RUNTIME_PAGES[key]
    assert before.tree.node_cursor == owner_wake_discovery.STORAGE_LANE_SLICE_ENTRIES

    # 已核验的早期节点被新代次激活，旧游标不得跳过它。
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("UPDATE agent_runs SET status='created' WHERE agent_run_id='legacy-child-1'")
    assert observe() is states.UNKNOWN
    assert owner_wake_discovery._RETIREMENT_RUNTIME_PAGES[key] is not before
    assert observe() is states.UNKNOWN

    # 一个后到的活跃节点同样阻止全树结案。待明确转终态后才签完整证明。
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("UPDATE agent_runs SET status='done' WHERE agent_run_id='legacy-child-1'")
    assert observe() is states.UNKNOWN
    child = repo.create_agent_run(task_run_id=task["task_run_id"], role="worker", run_id="late-child",
                                  parent_agent_run_id=root["agent_run_id"])
    assert observe() is states.UNKNOWN
    assert observe() is states.UNKNOWN
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("UPDATE agent_runs SET status='done' WHERE agent_run_id=?", (child["agent_run_id"],))
    assert observe() is states.UNKNOWN
    assert observe() is states.SETTLED
    with closing(sqlite3.connect(database)) as conn:
        assert conn.execute("SELECT closed_at FROM task_runs").fetchone() == (0,)


def test_retirement_terminal_tree_rejects_detached_cycle(tmp_path):
    database = tmp_path / "runtime.db"
    repo = owner_wake_discovery.RuntimeRepository(database)
    task = repo.create_task_run(task_id="legacy-cycle")
    root = repo.create_agent_run(task_run_id=task["task_run_id"], role="main", run_id="root")
    left = repo.create_agent_run(task_run_id=task["task_run_id"], role="worker", run_id="left",
                                 parent_agent_run_id=root["agent_run_id"])
    right = repo.create_agent_run(task_run_id=task["task_run_id"], role="worker", run_id="right",
                                  parent_agent_run_id=left["agent_run_id"])
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("UPDATE agent_runs SET status='done'")
        conn.execute("UPDATE agent_runs SET parent_agent_run_id=? WHERE agent_run_id=?",
                     (right["agent_run_id"], left["agent_run_id"]))
    assert (owner_wake_discovery.owner_retirement_readiness(tmp_path, deadline=time.monotonic() + 2)
            is owner_wake_discovery.OwnerRetirementState.UNKNOWN)


@pytest.mark.parametrize("parts", [("local", "main"), ("providers", "feishu", "users", "owner")])
@pytest.mark.parametrize("external_store", [False, True])
def test_retirement_resumes_terminal_link_directory(tmp_path, parts, external_store):
    home = tmp_path.joinpath("owners", *parts)
    home.mkdir(parents=True)
    store = tmp_path / "configured-store" if external_store else home / "conversations"
    links = store / "tasks"
    links.mkdir(parents=True)
    for index in range(owner_wake_discovery.STORAGE_LANE_SLICE_ENTRIES + 1):
        task_id = f"historical-{index}"
        (links / f"{task_id}.json").write_text(
            json.dumps({"task_id": task_id, "status": "done"}), encoding="utf-8",
        )

    def observe():
        return owner_wake_discovery.owner_retirement_readiness(
            home, current_store=store, deadline=time.monotonic() + 2,
        )

    states = owner_wake_discovery.OwnerRetirementState
    assert observe() is states.UNKNOWN
    assert observe() is states.SETTLED


@pytest.mark.parametrize("parts", [("local", "main"), ("providers", "feishu", "users", "owner")])
def test_retirement_invalidates_saved_nested_task_state(tmp_path, parts):
    home = tmp_path.joinpath("owners", *parts)
    links = home / "conversations" / "tasks"
    links.mkdir(parents=True)
    for index in range(owner_wake_discovery.STORAGE_LANE_SLICE_ENTRIES + 1):
        task_id = f"historical-{index}"
        (links / f"{task_id}.json").write_text(
            json.dumps({"task_id": task_id, "status": "done"}), encoding="utf-8",
        )

    names, _, _ = owner_wake_discovery.directory_page(home, ("conversations", "tasks"), {}, 1)
    link = links / names[0]
    run_root = home / "tasks" / "2026-12-04" / link.stem
    state = run_root / "work" / "state.json"
    state.parent.mkdir(parents=True)
    link.write_text(json.dumps({"task_id": link.stem, "status": "active", "task_path": str(run_root)}), encoding="utf-8")
    state.write_text(json.dumps({"task_id": link.stem, "status": "DONE"}), encoding="utf-8")

    def observe():
        return owner_wake_discovery.owner_retirement_readiness(home, deadline=time.monotonic() + 2)

    states = owner_wake_discovery.OwnerRetirementState
    assert observe() is states.UNKNOWN
    state.write_text(json.dumps({"task_id": link.stem, "status": "RUNNING"}), encoding="utf-8")
    assert observe() is states.UNKNOWN
    assert observe() is states.PRESENT
