"""READY 对账的真实 SQLite 争用、短提交与续点验证。"""

import errno
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends import provider_backoff
from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.gateway_parts import request_ready_index as ready
from agent_py_agent.agent.io.sqlite_pool import discard_budgeted_writer
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_takeover_l03_request_ready_index import _paths, _payload, _write


@pytest.fixture(autouse=True)
def _legacy_file_mode():
    with kept_files.writable_process_scope(False):
        yield


def _ready_clock(tick):
    # 截止时间可控，目录观察仍使用实际单调纳秒时钟。
    return SimpleNamespace(time=time.time, monotonic=lambda: tick[0], monotonic_ns=time.monotonic_ns)


def _sql(db, statement, params=()):
    with closing(sqlite3.connect(db, timeout=0)) as connection, connection:
        return connection.execute(statement, params).fetchall()


def _settle(inbox):
    for _ in range(40):
        if not ready.reconcile_ready_slice(inbox):
            return
    pytest.fail("ready index did not settle")


def _trace_writes(monkeypatch):
    real = ready.private_projection_connection
    write_batches = []

    @contextmanager
    def trace(*args, **kwargs):
        with real(*args, **kwargs) as connection:
            statements = []
            if not kwargs.get("read_only"):
                connection.set_trace_callback(statements.append)
                write_batches.append(statements)
            try:
                yield connection
            finally:
                connection.set_trace_callback(None)

    monkeypatch.setattr(ready, "private_projection_connection", trace)
    return write_batches


def _hold_sqlite_writer(db, started, release, *, exclusive=False):
    with closing(sqlite3.connect(db, timeout=0)) as connection:
        connection.execute("BEGIN EXCLUSIVE" if exclusive else "BEGIN IMMEDIATE")
        started.set()
        assert release.wait(5)
        connection.rollback()


@pytest.mark.parametrize(("exclusive", "phase"), ((False, "publish"), (True, "publish")))
def test_real_sqlite_busy_repeatedly_defers_and_retains_hint(tmp_path, exclusive, phase):
    paths = _paths(tmp_path)
    _settle(paths.inbox)
    target = paths.inbox / "legacy.json"
    payload = _payload(target.stem)
    _write(target, payload)
    db = ready._database(paths.inbox)
    checkpoint = _sql(db, "SELECT stamp,cookie,complete FROM sweep")
    started, release = Event(), Event()
    wake_rows = []
    deferrals = []

    def wake():
        with locked_json_path(db, blocking=False):
            wake_rows.extend(_sql(db, "SELECT name,dirty FROM requests"))

    with ThreadPoolExecutor(max_workers=1) as pool:
        holder = pool.submit(_hold_sqlite_writer, db, started, release, exclusive=exclusive)
        try:
            assert started.wait(5)
            for index in range(4):
                assert ready.reconcile_ready_slice(
                    paths.inbox, stale_names=(target.name,) if index == 0 else (),
                    deadline=time.monotonic() + 1, on_deferred=deferrals.append, on_ready=wake,
                )
            assert deferrals == [ready.ReadyReconcileDeferral(phase, "contention", sqlite3.SQLITE_BUSY)] * 4
            assert ready._peek_coalesced_ready_names(paths.inbox) == (target.name,)
            assert wake_rows == []
        finally:
            release.set()
        holder.result(timeout=5)

    assert _sql(db, "SELECT stamp,cookie,complete FROM sweep") == checkpoint
    assert ready.reconcile_ready_slice(
        paths.inbox, deadline=time.monotonic() + 1,
        on_deferred=deferrals.append, on_ready=wake,
    )
    assert wake_rows == [(target.name, 0)]
    assert ready.select_ready_requests(paths.inbox).candidates == ((target, payload),)


def test_expiry_during_batch_rolls_back_rows_checkpoints_and_wakes(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _settle(paths.inbox)
    for name in ("work-1", "work-2"):
        _write(paths.inbox / f"{name}.json", _payload(name))
    db = ready._database(paths.inbox)
    sweep_before = _sql(db, "SELECT stamp,cookie,complete FROM sweep")
    audit_before = _sql(db, "SELECT name,next_at,dirty_after FROM audit")
    deadline = time.monotonic() + 60
    tick = [deadline - 1]
    monkeypatch.setattr(ready, "time", _ready_clock(tick))
    publish = ready._publish

    def slow_publish(*args, **kwargs):
        due = publish(*args, **kwargs)
        tick[0] = deadline
        return due

    seen = []
    with monkeypatch.context() as patch:
        patch.setattr(ready, "_publish", slow_publish)
        assert ready.reconcile_ready_slice(
            paths.inbox, deadline=deadline, on_deferred=seen.append,
            on_ready=lambda: pytest.fail("uncommitted publication woke dispatch"),
        )
    assert len(seen) == 1 and seen[0].reason == "deadline"
    assert seen[0].phase == "publish"
    assert _sql(db, "SELECT name FROM requests") == []
    assert _sql(db, "SELECT name FROM sqlite_master WHERE name='active_members'") == []
    assert _sql(db, "SELECT stamp,cookie,complete FROM sweep") == sweep_before
    assert _sql(db, "SELECT name,next_at,dirty_after FROM audit") == audit_before

    tick[0] = deadline - 1
    _settle(paths.inbox)
    assert _sql(db, "SELECT name,dirty FROM requests ORDER BY name") == [
        ("work-1.json", 0), ("work-2.json", 0),
    ]


def test_expiry_during_cold_schema_initialization_keeps_selection_pending(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    target = paths.inbox / "legacy.json"
    payload = _payload(target.stem)
    _write(target, payload)
    db = ready._database(paths.inbox)
    deadline = time.monotonic() + 60
    tick = [deadline - 1]
    monkeypatch.setattr(ready, "time", _ready_clock(tick))
    initialize = ready._initialize

    def expire_before_audit(connection):
        def trace(statement):
            if "CREATE TABLE IF NOT EXISTS sweep" in statement:
                tick[0] = deadline

        connection.set_trace_callback(trace)
        try:
            initialize(connection)
        finally:
            connection.set_trace_callback(None)

    deferrals = []
    with monkeypatch.context() as patch:
        patch.setattr(ready, "_initialize", expire_before_audit)
        assert ready.reconcile_ready_slice(paths.inbox, deadline=deadline, on_deferred=deferrals.append)
    assert len(deferrals) == 1 and deferrals[0].reason == "deadline"
    assert deferrals[0].phase in {"migration", "snapshot"}
    assert not ready.select_ready_requests(paths.inbox).candidates

    tick[0] = deadline - 1
    _settle(paths.inbox)
    assert _sql(db, "PRAGMA user_version") == [(3,)]
    assert _sql(db, "PRAGMA auto_vacuum") == [(2,)]
    assert ready.select_ready_requests(paths.inbox).candidates == ((target, payload),)


def test_postcommit_expiry_replays_ready_and_future_callbacks(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _settle(paths.inbox)
    db = ready._database(paths.inbox)
    now = time.time()
    future = now + 120
    later = _payload(
        "later", due=future,
        active_turn_recovery={
            "schema_version": "gateway_active_turn_recovery.v1",
            "request_id": "later",
            "attempt_id": "attempt-later",
            "provider_backoff_key": "route-a",
            "provider_backoff_generation": 7,
            "provider_admission_deferred": True,
            "provider_retry_deadline_at": now + 60,
        },
    )
    _write(paths.inbox / "now.json", _payload("now"))
    _write(paths.inbox / "later.json", later)
    deadline = time.monotonic() + 60
    tick = [deadline - 1]
    monkeypatch.setattr(ready, "time", _ready_clock(tick))
    confirm = ready._confirm_ready_batch
    wakes, future_callbacks, deferrals = [], [], []
    notifications = {
        "on_ready": lambda: wakes.append(_sql(db, "SELECT name FROM requests WHERE dirty=0 ORDER BY name")),
        "discovered_future": lambda path, payload: future_callbacks.append((path.name, payload["id"])),
        "on_deferred": deferrals.append,
    }

    def expired_after_commit(inbox, budget, applied, ready_names, deferred, discovered, on_change, on_ready):
        assert _sql(db, "SELECT name,dirty FROM requests ORDER BY name") == [("later.json", 0), ("now.json", 0)]
        tick[0] = deadline
        return confirm(inbox, budget, applied, ready_names, deferred, discovered, on_change, on_ready)

    with monkeypatch.context() as patch:
        patch.setattr(ready, "_confirm_ready_batch", expired_after_commit)
        assert ready.reconcile_ready_slice(paths.inbox, deadline=deadline, **notifications)

    assert deferrals == [ready.ReadyReconcileDeferral("validate", "deadline")]
    assert wakes == future_callbacks == []
    assert set(ready._peek_coalesced_ready_names(paths.inbox)) == {"now.json", "later.json"}
    assert _sql(db, """SELECT due,backoff_key,backoff_generation,retry_deadline,revision=backoff_revision
                       FROM requests WHERE name='later.json'""") == [(now + 60, "route-a", 7, now + 60, 1)]

    tick[0] = deadline - 1
    ready.reconcile_ready_slice(paths.inbox, deadline=deadline, **notifications)
    assert wakes == [[("later.json",), ("now.json",)]]
    assert future_callbacks == [("later.json", "later")]
    assert ready._peek_coalesced_ready_names(paths.inbox) == ()


def test_unobserved_discovery_survives_loss_of_in_process_hints(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _settle(paths.inbox)
    target = paths.inbox / "legacy.json"
    due = time.time() + 600
    payload = _payload(target.stem, due=due)
    _write(target, payload)
    db = ready._database(paths.inbox)

    def observation_unavailable(_inbox, _path, _stamp, *, deadline=None):
        return None

    with monkeypatch.context() as patch:
        patch.setattr(ready, "_observe", observation_unavailable)
        assert ready.reconcile_ready_slice(paths.inbox, deadline=time.monotonic() + 1)
    assert _sql(db, "SELECT name,dirty FROM requests") == [(target.name, 1)]
    previous = ready._peek_ready_hints(paths.inbox, limit=1)
    ready._ack_coalesced_ready_names(paths.inbox, previous, set(previous))
    assert not ready._peek_coalesced_ready_names(paths.inbox)
    discovered = []
    ready.reconcile_ready_slice(paths.inbox, discovered_future=lambda path, row: discovered.append((path, row)))
    _settle(paths.inbox)
    assert discovered == [(target, payload)]
    assert not ready.select_ready_requests(paths.inbox).candidates
    assert ready.select_ready_requests(paths.inbox, now=due).candidates == ((target, payload),)


def test_reconciliation_commits_thirty_candidates_in_short_batches(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _settle(paths.inbox)
    names = [f"burst-{index:02}" for index in range(30)]
    for name in names:
        _write(paths.inbox / f"{name}.json", _payload(name))
    write_batches = _trace_writes(monkeypatch)
    _settle(paths.inbox)
    rows_per_batch = [sum("UPDATE requests SET stamp" in sql for sql in batch) for batch in write_batches]
    assert sum(rows_per_batch) == 30
    assert max(rows_per_batch) <= 16
    assert [path.stem for path, _ in ready.select_ready_requests(paths.inbox).candidates] == names


def test_vacuum_uses_separate_write_scope_after_committed_publication(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    target = paths.inbox / "first.json"
    _write(target, _payload(target.stem))
    _settle(paths.inbox)
    _write(target, _payload(target.stem, created_at=2))
    db = ready._database(paths.inbox)
    _sql(db, "UPDATE audit SET next_at=0")
    write_batches = _trace_writes(monkeypatch)
    ready.reconcile_ready_slice(paths.inbox, deadline=time.monotonic() + 1)
    vacuum_batches = [batch for batch in write_batches if any("incremental_vacuum(8)" in sql for sql in batch)]
    assert len(vacuum_batches) == 1
    assert any(any("UPDATE requests SET stamp" in sql for sql in batch) for batch in write_batches)
    assert not any("UPDATE requests" in sql or "UPDATE audit" in sql or "UPDATE sweep" in sql
                   for sql in vacuum_batches[0])
    assert _sql(db, "SELECT next_at FROM audit")[0][0] > time.time()


def test_real_io_failure_is_not_classified_as_contention(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _settle(paths.inbox)

    def io_fault(_inbox):
        raise OSError(errno.EIO, "ready source observation failed")

    monkeypatch.setattr(ready, "_inbox_stamp", io_fault)
    with pytest.raises(OSError) as raised:
        ready.reconcile_ready_slice(
            paths.inbox, deadline=time.monotonic() + 1,
            on_deferred=lambda _item: pytest.fail("I/O error mislabeled as contention"),
        )
    assert raised.value.errno == errno.EIO


@pytest.mark.parametrize("source", ["directory", "dirty", "audit"])
def test_timed_reconciliation_commits_only_the_observed_prefix(tmp_path, monkeypatch, source):
    paths = _paths(tmp_path)
    _settle(paths.inbox)
    names = [f"work-{index}.json" for index in range(4)]
    db = ready._database(paths.inbox)
    for name in names:
        target = paths.inbox / name
        payload = _payload(target.stem)
        if source == "directory":
            _write(target, payload)
        else:
            with ready.pending_ready_change(target, payload):
                _write(target, payload)
    if source != "directory":
        _settle(paths.inbox)
        if source == "dirty":
            _sql(db, "UPDATE requests SET dirty=1")
        else:
            _sql(db, "UPDATE requests SET history_wait=NULL")
            _sql(db, "UPDATE audit SET next_at=0")
    else:
        # 原生 limit 也计入 '.' / '..'；这一页读满四个测试文件后仍须守住原 cookie。
        cookie = ""
        directory_page = ready.directory_page

        def scan_four_files(inbox, cookie, *, limit):
            return directory_page(inbox, cookie, limit=limit + 2)

        monkeypatch.setattr(ready, "directory_page", scan_four_files)
        _sql(db, "UPDATE sweep SET stamp=?,cookie=?,complete=0", (ready._inbox_stamp(paths.inbox), cookie))

    tick = [time.monotonic() + 30]
    monkeypatch.setattr(ready, "time", _ready_clock(tick))
    observe = ready._observe
    reads, notifications = [], []

    def observe_slowly(inbox, path, stamp, *, deadline=None):
        result = observe(inbox, path, stamp, deadline=deadline)
        reads.append(path.name)
        tick[0] += 0.008
        return result

    def wake():
        with locked_json_path(db, blocking=False):
            notifications.append({name for name, in _sql(
                db, "SELECT name FROM requests WHERE dirty=0 AND history_wait=0",
            )})

    with monkeypatch.context() as patch:
        patch.setattr(ready, "_observe", observe_slowly)
        for page in range(3):
            ready.reconcile_ready_slice(paths.inbox, deadline=tick[0] + 0.025, on_ready=wake)
            if page == 0:
                assert len(reads) == 2
                assert notifications == [set(reads)]
                if source == "directory":
                    assert _sql(db, "SELECT cookie FROM sweep") == [(cookie,)]
                else:
                    column = "dirty_after" if source == "dirty" else "name"
                    assert _sql(db, f"SELECT {column} FROM audit") == [(reads[-1],)]
            if notifications[-1] == set(names):
                break

    assert sorted(reads) == names
    assert notifications[-1] == set(names)
    assert {path.name for path, _ in ready.select_ready_requests(paths.inbox).candidates} == set(names)


@pytest.mark.parametrize("interruption", ["slow", "busy", "changed_stamp", "changed_revision"])
def test_interrupted_observation_rechecks_saved_prefix_and_reaches_later_names(tmp_path, monkeypatch, interruption):
    paths = _paths(tmp_path)
    _settle(paths.inbox)
    targets = [paths.inbox / f"work-{index}.json" for index in range(3)]
    names = tuple(path.name for path in targets)
    for path in targets:
        _write(path, _payload(path.stem))
    db = ready._database(paths.inbox)
    tick = [time.monotonic() + 30]
    monkeypatch.setattr(ready, "time", _ready_clock(tick))
    observe = ready._observe
    reads, notifications, deferrals = [], [], []
    should_interrupt = True

    def observe_with_late_name(inbox, path, stamp, *, deadline=None):
        reads.append(path.name)
        result = observe(inbox, path, stamp, deadline=deadline)
        if path == targets[1] and should_interrupt:
            if reads.count(path.name) == 1:
                tick[0] += 0.027
            if interruption == "busy":
                raise BlockingIOError(errno.EAGAIN, "source read timed out")
        return result

    def step(**options):
        return ready.reconcile_ready_slice(paths.inbox, deadline=tick[0] + 0.025, on_deferred=deferrals.append,
                                           on_ready=lambda: notifications.append(_sql(
                                               db, "SELECT name FROM requests WHERE dirty=0 AND due=0 ORDER BY name",
                                           )), **options)

    with monkeypatch.context() as patch:
        patch.setattr(ready, "_observe", observe_with_late_name)
        assert step(stale_names=names)
        assert reads == list(names[:2])
        reason = "contention" if interruption == "busy" else "deadline"
        assert deferrals == [ready.ReadyReconcileDeferral("observe", reason)]
        assert notifications == [] and _sql(db, "SELECT name FROM requests") == []
        if interruption == "changed_stamp":
            _write(targets[0], _payload(targets[0].stem, due=time.time() + 600))
        if interruption == "changed_revision":
            _sql(db, "INSERT INTO requests(name,revision) VALUES(?, 'new-writer')", (names[0],))
        step()
        expected = [(name,) for name in names if (interruption, name) not in {
            ("busy", names[1]), ("changed_stamp", names[0]),
        }]
        assert notifications == [expected]
        assert reads.count(names[0]) == (2 if interruption.startswith("changed_") else 1)
        # 超出预算的 EAGAIN 没有生成可重用的观察；下一拍在预算内遇忙才记录脏行。
        assert reads.count(names[1]) == (2 if interruption == "busy" else 1)
        assert reads.count(names[2]) == 1
        if interruption == "changed_revision":
            assert _sql(db, "SELECT revision FROM requests WHERE name=?", (names[0],)) == [("new-writer",)]
        if interruption == "busy":
            assert _sql(db, "SELECT dirty FROM requests WHERE name=?", (names[1],)) == [(1,)]
            should_interrupt = False
            step()
            expected = [(name,) for name in names]
            assert notifications[-1] == expected
            assert reads.count(names[1]) == 3
    assert [path.name for path, _ in ready.select_ready_requests(paths.inbox).candidates] == [
        name for name, in expected
    ]


def _seed_plain_v3(db, inbox_stamp, future):
    # 旧版 v3（7b8e2ff12）原表形状与显式列写入，完全不经过当前初始化器。
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.executescript("""
            PRAGMA auto_vacuum=INCREMENTAL;
            CREATE TABLE requests(name TEXT PRIMARY KEY, stamp TEXT, due REAL NOT NULL DEFAULT 0,
                rank INTEGER NOT NULL DEFAULT 1, queued REAL NOT NULL DEFAULT 0,
                conversation TEXT NOT NULL DEFAULT '', pin INTEGER NOT NULL DEFAULT 0,
                pin_thread TEXT NOT NULL DEFAULT '', pin_attempt TEXT NOT NULL DEFAULT '',
                pin_epoch TEXT NOT NULL DEFAULT '0', owner TEXT NOT NULL DEFAULT '',
                revision TEXT NOT NULL, dirty INTEGER NOT NULL DEFAULT 1, history_wait INTEGER);
            CREATE INDEX requests_due ON requests(due, rank, queued, name) WHERE dirty=0;
            CREATE INDEX requests_conversation_pin ON requests(conversation, rank, queued, name) WHERE dirty=0 AND pin=1;
            CREATE INDEX requests_dirty ON requests(name) WHERE dirty=1;
            CREATE INDEX requests_owner_due ON requests(owner, rank, due, queued, name) WHERE dirty=0;
            CREATE INDEX requests_history_wait ON requests(name) WHERE dirty=0 AND history_wait=1;
            CREATE TABLE owner_heads(owner TEXT NOT NULL, rank INTEGER NOT NULL, name TEXT NOT NULL,
                due REAL NOT NULL, queued REAL NOT NULL, PRIMARY KEY(owner, rank));
            CREATE INDEX owner_heads_due ON owner_heads(due, rank, queued, name);
            CREATE INDEX owner_heads_priority ON owner_heads(rank, due, queued, name);
            CREATE TABLE sweep(id INTEGER PRIMARY KEY CHECK(id=1), stamp TEXT NOT NULL,
                cookie TEXT NOT NULL, complete INTEGER NOT NULL);
            CREATE TABLE audit(id INTEGER PRIMARY KEY CHECK(id=1), name TEXT NOT NULL,
                next_at REAL NOT NULL, dirty_after TEXT NOT NULL);
            PRAGMA user_version=3;
        """)
        connection.execute("INSERT INTO sweep VALUES(1,?,'',1)", (inbox_stamp,))
        connection.execute("INSERT INTO audit VALUES(1,'',?,'')", (future,))
        connection.execute("""WITH RECURSIVE seq(n) AS (VALUES(0) UNION ALL SELECT n+1 FROM seq WHERE n<99999)
            INSERT INTO requests(name,due,queued,owner,revision,dirty,history_wait)
            SELECT printf('old-%06d.json',n),?,n,printf('["local","user","owner-%04d"]',n/20),
                   printf('old-%06d',n),0,0 FROM seq""", (future,))
        connection.execute("""INSERT INTO owner_heads SELECT owner,rank,name,due,queued FROM requests
                              WHERE queued % 20 = 0""")


def test_legacy_v3_migration_resumes_under_real_25ms_deadline(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    db = ready._database(paths.inbox)
    future = time.time() + 3600
    owner = '["local","user","owner-0000"]'
    first, second = [paths.inbox / f"old-{index:06d}.json" for index in range(2)]
    for position, target in enumerate((first, second), 1):
        _write(target, _payload(target.stem, user_id="owner-0000", created_at=position))
    _seed_plain_v3(db, ready._inbox_stamp(paths.inbox), future)
    for target in (first, second):
        _sql(db, "UPDATE requests SET stamp=?,due=0 WHERE name=?", (ready.projection_file_stamp(target), target.name))
    _sql(db, "UPDATE owner_heads SET due=0 WHERE owner=?", (owner,))
    deferrals = []

    def step():
        return ready.reconcile_ready_slice(paths.inbox, deadline=time.monotonic() + 0.025, on_deferred=deferrals.append)

    assert [path for path, _ in ready.select_ready_requests(paths.inbox).candidates] == [first, second]
    for _ in range(8):
        assert step()
        if _sql(db, "SELECT name FROM sqlite_schema WHERE name='ready_backoff_migration'"):
            break
    before, = _sql(db, "SELECT after_name FROM ready_backoff_migration")
    assert before[0] > second.name
    assert 0 < _sql(db, "SELECT count(*) FROM ready_backoff_rows")[0][0] <= 256
    assert _sql(db, "SELECT name FROM ready_schema_ext") == [("backoff_v3_building",)]
    assert [path for path, _ in ready.select_ready_requests(paths.inbox).candidates] == [first, second]

    # 让真实 SQLite 中止一页，并核对游标、锁和连接。下一进程沿同一持久检查点续跑。
    advance = ready.advance_backoff_migration
    interrupted = []
    tick = [time.monotonic() + 30]

    def interrupted_migration(connection):
        def expire(statement):
            if "INSERT OR IGNORE INTO ready_backoff_rows" in statement:
                tick[0] += 0.025

        interrupted.append(connection)
        connection.set_trace_callback(expire)
        try:
            return advance(connection)
        finally:
            connection.set_trace_callback(None)

    with monkeypatch.context() as patch:
        patch.setattr(ready, "time", _ready_clock(tick))
        patch.setattr(ready, "advance_backoff_migration", interrupted_migration)
        assert ready.reconcile_ready_slice(paths.inbox, deadline=tick[0] + 0.025, on_deferred=deferrals.append)
    assert deferrals[-1] == ready.ReadyReconcileDeferral("migration", "deadline", sqlite3.SQLITE_INTERRUPT)
    assert _sql(db, "SELECT after_name FROM ready_backoff_migration") == [before]
    with locked_json_path(db, blocking=False), pytest.raises(sqlite3.ProgrammingError, match="closed"):
        interrupted[0].execute("SELECT 1")

    # 前缀已有投影，回滚到旧结构的当前写入仍改变该行，删除也覆盖回填区以外的名字。
    _sql(db, "UPDATE requests SET revision='legacy-write',queued=3 WHERE name=?", (second.name,))
    _sql(db, "DELETE FROM requests WHERE name='old-099999.json'")
    _sql(db, "INSERT INTO requests(name,revision,dirty,due) VALUES('before-prefix.json','legacy-insert',0,?)", (future,))
    assert _sql(db, "SELECT revision,queued FROM ready_backoff_rows WHERE name=?", (second.name,)) == [("legacy-write", 3.0)]

    discard_budgeted_writer(db)
    subprocess.run([sys.executable, "-B", "-c", """
import sys
import time
from pathlib import Path
from agent_py_agent.agent.gateway_parts.request_ready_index import reconcile_ready_slice
from agent_py_agent.agent.user_space import kept_files
with kept_files.writable_process_scope(False):
    for _ in range(12):
        reconcile_ready_slice(Path(sys.argv[1]), deadline=time.monotonic() + 0.025)
""", str(paths.inbox)], check=True, timeout=60)
    resumed, = _sql(db, "SELECT after_name FROM ready_backoff_migration")
    assert resumed > before

    route = "route-a"
    now = time.time()
    backoff = _payload(first.stem, user_id="owner-0000", due=now + 120, active_turn_recovery={
        "schema_version": "gateway_active_turn_recovery.v1", "request_id": first.stem,
        "provider_backoff_key": route, "provider_admission_deferred": True,
        "provider_retry_deadline_at": now + 60,
    })
    with ready.pending_ready_change(first, backoff):
        _write(first, backoff)
    assert _sql(db, "SELECT after_name FROM ready_backoff_migration") == [resumed]
    assert _sql(db, "SELECT name FROM owner_heads WHERE owner=?", (owner,)) == [(second.name,)]

    for _ in range(1000):
        if not step():
            break
    else:
        pytest.fail(f"25 ms migration failed to settle: {deferrals[-5:]}")
    assert _sql(db, "PRAGMA user_version") == [(3,)]
    assert _sql(db, "SELECT name FROM ready_schema_ext") == [("backoff_v3",)]
    assert _sql(db, "SELECT count(*) FROM requests") == [(100_000,)]
    assert _sql(db, "SELECT count(*) FROM ready_backoff_rows") == [(100_000,)]
    assert _sql(db, "SELECT count(*) FROM owner_heads") == [(5000,)]
    assert _sql(db, "SELECT name FROM owner_heads WHERE owner=?", (owner,)) == [(second.name,)]
    assert _sql(db, """SELECT count(*) FROM (
        SELECT name,stamp,due,rank,queued,dirty,backoff_key,retry_deadline,backoff_revision,revision FROM requests
        EXCEPT SELECT name,stamp,due,rank,queued,dirty,backoff_key,retry_deadline,backoff_revision,revision
        FROM ready_backoff_rows)""") == [(0,)]
    assert provider_backoff.provider_shared_backoff_open_seconds(route) == 0.0
    future_page = ready.select_ready_requests(paths.inbox, now=now)
    assert [path for path, _ in future_page.candidates] == [second]
    assert future_page.next_due == now + 60
    assert {path for path, _ in ready.select_ready_requests(paths.inbox, now=now + 60).candidates} == {first, second}
    cancelled = {**backoff, "cancel_requested": True}
    with ready.pending_ready_change(first, cancelled):
        _write(first, cancelled)
    assert _sql(db, "SELECT name FROM owner_heads WHERE owner=?", (owner,)) == [(first.name,)]
    assert [path for path, _ in ready.select_ready_requests(paths.inbox, now=now).candidates] == [first, second]
