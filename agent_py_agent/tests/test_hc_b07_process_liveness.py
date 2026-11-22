from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from agent.subagents.shell_gateway_execution import capture_process_until
from agent.tooling import process_session_store as storage
from agent.tooling.process_registry import (
    ProcessRegistry,
    _process_instance_terminated,
    capture_process_birth_token,
)
from agent.tooling.process_scope import ProcessAccessScope


@pytest.mark.skipif(os.name != "posix", reason="本用例校验 POSIX 孤儿继承管道与退出身份")
@pytest.mark.parametrize("detached", [False, True])
def test_parent_exit_does_not_wait_unboundedly_for_descendants(tmp_path, detached):
    marker = tmp_path / "child"
    child_script = "import time; time.sleep(45)"
    parent_script = (
        "import pathlib, subprocess, sys; "
        "child = subprocess.Popen([sys.executable, '-c', sys.argv[2]], start_new_session=sys.argv[3]=='yes'); "
        "marker = pathlib.Path(sys.argv[1]); "
        "staging = marker.with_suffix('.tmp'); "
        "staging.write_text(str(child.pid)); staging.replace(marker); "
        "print('parent-output', flush=True)"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", parent_script, str(marker), child_script, "yes" if detached else "no"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
    )
    child_pid = None
    birth = ""
    try:
        # 先确认子进程已开始，测试断言只观察本次管控的进程实例。
        until = time.monotonic() + 15
        while not marker.exists() and time.monotonic() < until:
            time.sleep(.01)
        child_pid = int(marker.read_text())
        birth = capture_process_birth_token(child_pid)
        assert birth
        started = time.monotonic()
        result = capture_process_until(process, 8, 8, deadline=started + 1.2)
        assert time.monotonic() - started < 3
        assert result.exit_code == 0
        assert result.timed_out
        assert result.stdout == b"parent-o"
        assert result.stdout_total == len(b"parent-output\n")
        if detached:
            assert result.cleanup_required
            assert not result.termination["confirmed"]
            assert result.termination["coverage"] == "partial_pipe_eof"
            assert result.termination["root_instance"]["pid"] == process.pid
            assert not _process_instance_terminated(child_pid, birth)
        else:
            assert result.termination["confirmed"], (result.termination, result.streams_eof)
            assert result.streams_eof == ("stderr", "stdout")
            assert not result.cleanup_required
            assert _process_instance_terminated(child_pid, birth)
    finally:
        if child_pid and birth and capture_process_birth_token(child_pid) == birth and not _process_instance_terminated(child_pid, birth):
            os.kill(child_pid, signal.SIGKILL)
        if process.poll() is None:
            process.kill()
        process.wait(timeout=3)


def test_capture_independently_counts_both_streams():
    process = subprocess.Popen(
        [sys.executable, "-c", "import os; os.write(1, b'a' * 100000); os.write(2, b'b' * 80000)"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=os.name == "posix",
    )
    try:
        result = capture_process_until(process, 5, 7, deadline=time.monotonic() + 15)
        assert (result.stdout, result.stderr) == (b"a" * 5, b"b" * 7)
        assert (result.stdout_total, result.stderr_total) == (100000, 80000)
        assert result.exit_code == 0
        assert result.streams_eof == ("stderr", "stdout")
        assert not result.cleanup_required
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=3)


def test_blocked_exact_read_does_not_block_another_owner(tmp_path, monkeypatch):
    blocked = tmp_path / "blocked"
    other = tmp_path / "other"
    entered, release = threading.Event(), threading.Event()
    original = storage.ProcessSessionStore.load

    def gated(store, session_id):
        if store.root == blocked:
            entered.set()
            assert release.wait(5)
        return original(store, session_id)

    monkeypatch.setattr(storage.ProcessSessionStore, "load", gated)
    registry = ProcessRegistry()
    with ThreadPoolExecutor(max_workers=2) as workers:
        slow = workers.submit(registry.get, "bg-slow", None, blocked)
        try:
            assert entered.wait(2)
            fast = workers.submit(registry.get, "bg-fast", None, other)
            assert fast.result(timeout=.5) is None
        finally:
            release.set()
        assert slow.result(timeout=2) is None


@pytest.mark.parametrize("damaged", [False, True])
def test_cold_listing_does_not_touch_files_or_take_write_lock(tmp_path, monkeypatch, damaged):
    store = storage.ProcessSessionStore(tmp_path)
    if damaged:
        store.record_path("bg-bad").write_text("{")
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}

    def reject(*args, **kwargs):
        pytest.fail("被动列表不能进写事务")

    monkeypatch.setattr(store, "transaction", reject)
    records, errors = store.list_records(max_ms=5000)
    assert not records
    assert bool(errors) is damaged
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before


def test_coalesced_follower_returns_coverage_without_retry(tmp_path, monkeypatch):
    store = storage.ProcessSessionStore(tmp_path)
    monkeypatch.setattr(storage, "_PROCESS_SESSION_SCAN_BASE_MS", 50)
    entered, release = threading.Event(), threading.Event()
    original = storage.ProcessSessionStore._scan_records_projection
    attempts = []

    def delayed(self, **kwargs):
        attempts.append(self.root)
        entered.set()
        assert release.wait(3)
        return original(self, **kwargs)

    monkeypatch.setattr(storage.ProcessSessionStore, "_scan_records_projection", delayed)
    with ThreadPoolExecutor(max_workers=2) as workers:
        leader = workers.submit(store.list_records)
        try:
            assert entered.wait(2)
            rows, errors = workers.submit(store.list_records).result(timeout=.5)
            assert not rows
            assert errors[0]["error_code"] == "PROCESS_SESSION_LIST_INCOMPLETE"
            assert errors[0]["coverage"] == "partial"
            assert attempts == [store.root]
        finally:
            release.set()
        assert leader.result(timeout=2)[1][0]["coverage"] == "partial"


def test_wall_clock_budget_includes_last_record_read(tmp_path, monkeypatch):
    store = storage.ProcessSessionStore(tmp_path)
    store.record_path("bg-bad").write_text("{")
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = storage._read_listed_record

    def delayed(*args, **kwargs):
        entered.set()
        try:
            assert release.wait(3)
            return original(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(storage, "_read_listed_record", delayed)
    try:
        rows, errors = store.list_records(max_ms=100)
        assert entered.is_set()
        assert not finished.is_set()
        assert not rows
        assert errors[0]["reason"] == "deadline"
    finally:
        release.set()
    assert finished.wait(2)


def test_uninstalled_damaged_redo_is_reported_without_recovery(tmp_path):
    store = storage.ProcessSessionStore(tmp_path)
    marker = store.root / storage._REDO_FILE
    marker.write_bytes(b"{truncated-receipt")
    names = {path.name for path in tmp_path.iterdir()}
    rows, errors = store.list_records()
    assert not rows
    assert errors[0]["recovery_required"]
    assert errors[0]["read_side_effects"] == "none"
    assert marker.read_bytes() == b"{truncated-receipt"
    assert {path.name for path in tmp_path.iterdir()} == names


@pytest.mark.skipif(os.name != "posix", reason="校验实际 POSIX 停止与出生身份")
def test_slow_stop_does_not_block_other_owner_or_reverse_exit(tmp_path, monkeypatch):
    from agent.tooling import process_registry as lifecycle

    root = tmp_path / "slow"
    other = tmp_path / "fast"
    store = storage.ProcessSessionStore(root)
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    entered, release = threading.Event(), threading.Event()
    try:
        token = capture_process_birth_token(process.pid)
        payload = store.write({
            "schema": storage.LEGACY_PROCESS_SESSION_SCHEMA,
            "session_id": "bg-shared-name",
            "pid": process.pid,
            "pid_birth_token": token,
            "started_at": time.time(),
            "status": "running",
            "access_scope": {"owner_id": "owner-a", "conversation_id": "local"},
        })
        registry = ProcessRegistry()
        registry.attach(payload, process, root)
        original = lifecycle.terminate_process_tree

        def delayed(pid, proc, *, expected_birth_token):
            assert (pid, proc, expected_birth_token) == (process.pid, process, token)
            entered.set()
            assert release.wait(3)
            return original(pid, proc, expected_birth_token=expected_birth_token)

        monkeypatch.setattr(lifecycle, "terminate_process_tree", delayed)
        with ThreadPoolExecutor(max_workers=2) as workers:
            stop = workers.submit(registry.kill, "bg-shared-name", None, root)
            try:
                assert entered.wait(2)
                fast = workers.submit(registry.get, "bg-shared-name", None, other)
                assert fast.result(timeout=.5) is None
                # 另一进程中的写者可先发表原实例已退出的证据。
                process.terminate()
                exit_code = process.wait(timeout=2)
                store.write({**payload, "status": "exited", "exit_code": exit_code, "finished_at": time.time()})
            finally:
                release.set()
            result = stop.result(timeout=3)
            assert result["status"] == "exited"
            assert store.load("bg-shared-name").record["exit_code"] == exit_code
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=3)


def _legacy_page_record(session_id, *, owner="owner", thread="thread", started=2.0):
    return {
        "schema": storage.LEGACY_PROCESS_SESSION_SCHEMA,
        "session_id": session_id, "pid": 301, "pid_birth_token": "fixture:birth",
        "started_at": started, "status": "running",
        "access_scope": {"owner_id": owner, "conversation_id": thread, "owner_home": ""},
    }


def test_writer_publishes_legacy_pages_with_scope_and_stable_cursor(tmp_path):
    store = storage.ProcessSessionStore(tmp_path)
    scope = ProcessAccessScope("owner", "thread")
    legacy = _legacy_page_record("bg-legacy", started=5.0)
    store.record_path("bg-legacy").write_text(json.dumps(legacy))
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
    cold = store.list_page(scope, limit=1)
    assert cold.load_errors[0]["reason"] == "projection_uninitialized"
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before

    store.write(_legacy_page_record("bg-a", started=5.0))
    store.write(_legacy_page_record("bg-b", started=4.0))
    store.write(_legacy_page_record("bg-hidden", thread="another-thread", started=9.0))
    first = store.list_page(scope, limit=1)
    assert not first.load_errors
    assert [row["session_id"] for row in first.records] == ["bg-a"]
    assert first.next_cursor
    wrong_scope = store.list_page(ProcessAccessScope("owner", "another-thread"), limit=1, cursor=first.next_cursor)
    assert wrong_scope.load_errors[0]["reason"] == "cursor_scope_mismatch"
    second = store.list_page(scope, limit=1, cursor=first.next_cursor)
    assert [row["session_id"] for row in second.records] == ["bg-legacy"]
    last = store.list_page(scope, limit=1, cursor=second.next_cursor)
    assert [row["session_id"] for row in last.records] == ["bg-b"]
    assert not last.next_cursor

    exited = store.write({**legacy, "status": "exited", "exit_code": 23, "finished_at": time.time()})
    invalid = store.list_page(scope, limit=1, cursor=first.next_cursor)
    assert invalid.load_errors[0]["reason"] == "cursor_generation_changed"
    rows = store.list_page(scope, limit=4).records
    assert [row["session_id"] for row in rows] == ["bg-a", "bg-b", "bg-legacy"]
    assert rows[-1]["exit_code"] == 23
    store.prune_finished(max_age_seconds=None)
    assert [row["session_id"] for row in store.list_page(scope, limit=4).records] == ["bg-a", "bg-b"]
    assert store.load("bg-legacy").record == exited


def test_damaged_list_page_never_repairs_records_and_writer_recovers_projection(tmp_path):
    store = storage.ProcessSessionStore(tmp_path)
    scope = ProcessAccessScope("owner", "thread")
    store.write(_legacy_page_record("bg-a", started=9.0))
    store.write(_legacy_page_record("bg-b"))
    path = store.record_path("bg-a")
    path.write_bytes(b"{bad-record")
    page = store.list_page(scope, limit=3)
    assert [row["session_id"] for row in page.records] == ["bg-b"]
    assert page.load_errors[0]["read_side_effects"] == "none"
    assert page.load_errors[0]["reason"] == "page_record_JSONDecodeError"
    assert path.read_bytes() == b"{bad-record"

    from agent.tooling.process_session_commit import _process_list_path

    path.write_text(json.dumps(_legacy_page_record("bg-a", started=9.0)))
    projection = _process_list_path(store.root)
    projection.write_bytes(b"malformed projection")
    broken = store.list_page(scope, limit=3)
    assert broken.load_errors[0]["reason"] == "projection_DatabaseError"
    assert projection.read_bytes() == b"malformed projection"
    store.write(_legacy_page_record("bg-c", started=1.0))
    restored = store.list_page(scope, limit=3)
    assert not restored.load_errors
    assert [row["session_id"] for row in restored.records] == ["bg-a", "bg-b", "bg-c"]


def test_pending_managed_redo_is_published_only_after_real_recovery(tmp_path, monkeypatch):
    from agent.tooling import process_session_commit as commit

    from agent_py_agent.tests.test_process_session_active_history_split import _record

    store = storage.ProcessSessionStore(tmp_path)
    record = _record()
    scope = ProcessAccessScope(**record["access_scope"])

    def interrupt_install(root, redo):
        raise commit.ProcessSessionCommitPendingError(commit.ProcessSessionCommitReceipt(
            redo["transaction_id"], tuple(entry["record"] for entry in redo["entries"]), recovery_required=True
        ))

    with monkeypatch.context() as patch:
        patch.setattr(commit, "_install_redo", interrupt_install)
        with pytest.raises(commit.ProcessSessionCommitPendingError):
            store.write(record)

    marker = store.root / storage._REDO_FILE
    redo = marker.read_bytes()
    page = store.list_page(scope, limit=5)
    assert not page.records
    assert page.load_errors[0]["stage"] == "redo_pending"
    assert marker.read_bytes() == redo
    finished = store.load(record["session_id"]).record
    assert finished["revision"] == 1
    assert not marker.exists()
    assert store.list_page(scope, limit=5).records == [finished]


def test_due_retention_reclaims_a_bounded_freelist_and_lists_preserve_it(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing
    from types import SimpleNamespace

    from agent.tooling import process_session_retention as retention
    from agent.tooling.process_session_commit import (
        _process_list_path,
        process_list_upkeep_candidate,
        vacuum_process_list,
    )
    from agent.user_space.storage_lanes import (
        StorageLaneBudget,
        StorageLaneRequest,
        validate_lane_receipt,
    )

    owner = tmp_path / "owner"
    owner.mkdir()
    root = storage.process_session_store_root(owner, owner)
    store = storage.ProcessSessionStore(root)
    store.write(_legacy_page_record("bg-first"))
    store.write(_legacy_page_record("bg-next", started=1.0))
    projection = _process_list_path(root)
    with closing(sqlite3.connect(projection)) as db, db:
        db.execute("CREATE TABLE temporary_slots (data BLOB)")
        db.executemany("INSERT INTO temporary_slots VALUES (zeroblob(4096))", [()] * 128)
        db.execute("DROP TABLE temporary_slots")

    def free_pages():
        with closing(sqlite3.connect(f"{projection.as_uri()}?mode=ro", uri=True)) as db:
            return db.execute("PRAGMA freelist_count").fetchone()[0]

    initial = projection.read_bytes()
    before = free_pages()
    assert before > 16
    scope = ProcessAccessScope("owner", "thread")
    first = store.list_page(scope, limit=1)
    assert not first.load_errors and first.next_cursor
    assert projection.read_bytes() == initial and free_pages() == before
    assert not list(projection.parent.glob("*-journal"))
    state, identity = process_list_upkeep_candidate(root)
    assert state == "ready"
    assert vacuum_process_list(root, identity, deadline=time.monotonic()) == ("deadline", 0)
    assert projection.read_bytes() == initial

    # 留出 CI 调度余量，正例仍受原 16 页上限，截止分支另行单测。
    monkeypatch.setattr(retention, "STORAGE_LANE_SLICE_MS", 2000)
    monkeypatch.setattr(retention, "_PROCESS_LIST_UPKEEP_MAX_MS", 1000)
    now = time.time()
    request = StorageLaneRequest(
        "process_sessions", SimpleNamespace(owner_home_dir=owner), now, {},
        StorageLaneBudget(None, None, None), False, False, None, None,
    )
    receipt = validate_lane_receipt(retention.maintain_process_sessions_lane(request))
    reclaimed = before - free_pages()
    assert 1 <= reclaimed <= 16, receipt
    assert receipt["freed_bytes"] == len(initial) - projection.stat().st_size
    assert [row["session_id"] for row in store.list_page(scope, limit=1, cursor=first.next_cursor).records] == ["bg-next"]

    not_due = StorageLaneRequest(
        request.kind, request.home, now, {"next_prune_at": now + 100}, request.budget,
        False, False, None, None,
    )
    after = free_pages()
    retention.maintain_process_sessions_lane(not_due)
    assert free_pages() == after


def test_projection_upkeep_skips_absent_and_legacy_without_rebuilding(tmp_path):
    import sqlite3
    from contextlib import closing

    from agent.tooling.process_session_commit import (
        _process_list_path,
        process_list_upkeep_candidate,
    )

    projection = _process_list_path(tmp_path)
    assert process_list_upkeep_candidate(tmp_path) == ("missing", None)
    assert not projection.parent.exists()
    projection.parent.mkdir(parents=True)
    with closing(sqlite3.connect(projection)) as db, db:
        db.execute("PRAGMA auto_vacuum=NONE")
        db.execute("CREATE TABLE legacy (data BLOB)")
    initial = projection.read_bytes()
    state, _identity = process_list_upkeep_candidate(tmp_path)
    assert state == "legacy_auto_vacuum"
    assert projection.read_bytes() == initial
