"""普通合成网关记录：文件与入库路径的调度和保全语义。"""
from __future__ import annotations

import sqlite3
from contextlib import ExitStack, contextmanager

import pytest

from agent_py_agent.agent.concurrency import lock_order
from agent_py_agent.agent.gateway_parts import queue_service
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import kept_exists, kept_json, put_kept


@pytest.fixture
def paths(tmp_path):
    root = tmp_path / "gateway"
    root.mkdir()
    kept_files.enable_root(root, scope="gateway")
    try:
        yield gateway_paths_from_root(root)
    finally:
        kept_files.close_connections(root, scope="gateway")


def test_claim_opens_durable_outer_transaction(paths, monkeypatch):
    pending = paths.inbox / "normal.json"
    put_kept(pending, {"id": "normal", "kind": "ask", "goal": "合成问题", "status": "pending"})
    original = kept_files.transaction
    modes = []

    @contextmanager
    def observe(root, *args, **kwargs):
        modes.append(kwargs.get("durable", True))
        with original(root, *args, **kwargs) as value:
            yield value

    monkeypatch.setattr(kept_files, "transaction", observe)
    assert queue_service.claim_request(paths, pending) is not None
    assert modes and modes[0] is True
    assert not kept_exists(pending)
    assert kept_json(paths.processing / pending.name)["id"] == "normal"


def test_ready_wakes_after_outer_commit(paths, monkeypatch):
    from agent_py_agent.agent.gateway_parts import request_event_hub, request_ready_index

    pending = paths.inbox / "visible.json"
    payload = {"id": "visible", "status": "pending"}
    observed = []
    monkeypatch.setattr(request_event_hub, "notify_dispatch_ready",
                        lambda root: observed.append((root, kept_json(pending))))
    with kept_files.transaction(paths.root):
        with ExitStack() as callbacks:
            with request_ready_index.pending_ready_change(pending, payload, after_ready=callbacks.callback):
                put_kept(pending, payload)
        assert observed == []
    assert observed == [(paths.root, payload)]


def test_ready_due_and_wake_match_request_not_before(paths):
    from agent_py_agent.agent.gateway_parts.request_ready_index import select_ready_requests

    for name, extra in (("later", {}), ("stopping", {"cancel_requested": True}), ("final", {})):
        put_kept(paths.inbox / f"{name}.json", {"id": name, "not_before_at": 150, **extra})
    put_kept(paths.terminal / "final.json", {"id": "final"})
    put_kept(paths.inbox / "provider.json", {"id": "provider", "not_before_at": 150,
             "active_turn_recovery": {"schema_version": "gateway_active_turn_recovery.v1", "request_id": "provider",
                                      "provider_retry_deadline_at": 120}})
    early = select_ready_requests(paths.inbox, now=100)
    assert {p.stem for p, _ in early.candidates} == {"final", "stopping"}
    assert early.next_due == 120
    middle = select_ready_requests(paths.inbox, now=120)
    assert "provider" in {p.stem for p, _ in middle.candidates} and middle.next_due == 150
    assert "later" in {p.stem for p, _ in select_ready_requests(paths.inbox, now=150).candidates}


def test_first_confirmation_is_still_pending_after_reopen(paths, monkeypatch):
    from agent_py_agent.agent.gateway_parts import recovery
    from agent_py_agent.agent.gateway_parts.durable_commit import TERMINAL_COMMIT_TOKEN
    from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex

    key, name = "ordinary", "ordinary.json"
    canonical = paths.terminal / name
    marker = paths.root / "projection_state" / "terminal_complete" / name
    first = {"request_id": key, TERMINAL_COMMIT_TOKEN: "generation-A"}
    put_kept(canonical, first)
    put_kept(marker, first)
    kept_files.close_connections(paths.root, scope="gateway")
    projection = RecoveryPendingIndex(paths.root)
    assert [key for key, _ in projection.page("terminal")] == ["ordinary"]
    shown, response = paths.done / name, paths.responses / name
    put_kept(shown, {"id": key})
    put_kept(response, {"request_id": key, "content": "A"}, mtime_ns=20_000_000_000)
    artifact_paths = (("canonical_stamp", canonical), ("projection_stamp", shown), ("response_stamp", response))
    proof = {**first, "schema_version": "gateway_terminal_projection_complete.v1",
             "display_derivation_version": 1, "projection_folder": "done",
             "settlement_pending": False, "capability_closeout_pending": False,
             "kept_revisions": {field: kept_files.stat_file(path).revision for field, path in artifact_paths},
             **{field: recovery._terminal_projection_file_stamp(path) for field, path in artifact_paths}}
    put_kept(marker, {**proof, TERMINAL_COMMIT_TOKEN: "different-generation"})
    assert projection.page("terminal")
    put_kept(marker, proof)
    assert projection.page("terminal") == ()
    put_kept(response, {"request_id": key, "content": "B"}, mtime_ns=20_000_000_000)
    assert recovery._refresh_terminal_discovery(paths, RecoveryPendingIndex(paths.root), force=True)
    assert projection.page("terminal")
    monkeypatch.setattr(recovery.time, "time", lambda: 10_000.0)
    put_kept(marker, {**proof, "kept_revisions": {field: kept_files.stat_file(path).revision for field, path in artifact_paths},
                      "capability_closeout_pending": True, "capability_closeout_retry_at": 10_005.0})
    _, version = projection.page("terminal")[0]
    assert projection.acknowledge("terminal", key, version, "")
    kept_files.close_connections(paths.root, scope="gateway")
    fresh_index = RecoveryPendingIndex(paths.root)
    assert fresh_index.versions("terminal", (key,))[0][2] == recovery.KEPT_CLOSEOUT_PARKED
    monkeypatch.setattr(recovery, "_TERMINAL_PARKED_UNTIL", {})
    monkeypatch.setattr(recovery.time, "time", lambda: 10_006.0)
    assert recovery._refresh_terminal_discovery(paths, fresh_index, force=True)
    assert fresh_index.page("terminal") == ((key, version),)


@pytest.mark.parametrize("stable", [False, True])
def test_no_record_lock_is_waited_for_inside_the_writer(paths, monkeypatch, stable):
    from agent_py_agent.agent.gateway_parts import io

    payload = {"id": "ordinary", "kind": "ask", "goal": "合成问题", "status": "pending",
               "metadata": {"client_input_digest": "2" * 64, "message_id": "m1"}}
    observations = []
    original = lock_order.ordered_lock

    def record(where):
        with kept_files.read_connection(paths.root) as conn:
            observations.append((where, conn.in_transaction))

    @contextmanager
    def observe(level, lock, **kwargs):
        if str(paths.root) in str(kwargs.get("observed_path") or ""):
            record("record_lock")
        with original(level, lock, **kwargs) as acquired:
            yield acquired

    def source_commit(commit):
        record("source_commit")
        return commit()

    monkeypatch.setattr(lock_order, "ordered_lock", observe)
    if stable:
        target, created = io.write_gateway_request_once(paths, payload, commit_transition=source_commit)
        assert created and ("source_commit", False) in observations
    else:
        target = io.write_gateway_request(paths, payload)
    assert kept_exists(target)
    assert all(not active for _, active in observations)
    with pytest.raises(sqlite3.OperationalError), kept_files.transaction(paths.root, scope="gateway"):
        io.write_gateway_request(paths, {**payload, "id": "rolled-back"})
        raise sqlite3.OperationalError("synthetic")
    assert kept_exists(target) and not kept_exists(target.with_name("rolled-back.json"))


def test_closeout_storage_disposition_uses_sqlite_type_not_message():

    from agent_py_agent.agent.gateway_parts import terminal_closeout_intent

    for code, deferred in ((sqlite3.SQLITE_BUSY, True), (sqlite3.SQLITE_LOCKED, True),
                           (sqlite3.SQLITE_FULL, True), (sqlite3.SQLITE_SCHEMA, False)):
        error = sqlite3.OperationalError("synthetic storage disposition")
        error.sqlite_errorcode = code
        assert terminal_closeout_intent.closeout_storage_deferred(error) is deferred
    assert not terminal_closeout_intent.closeout_storage_deferred(
        terminal_closeout_intent.TerminalCloseoutContentConflict("content differs"))


def test_activity_limit_has_overflow_witness_and_unknown_is_not_empty(paths):
    from agent_py_agent.agent.gateway_parts.request_active_index import read_active_shards

    for name in ("a", "b"):
        put_kept(paths.inbox / f"{name}.json", {"id": name, "user_id": "test-user"})
    view = read_active_shards(paths.inbox, ("user:test-user",), limit=1)
    assert view.names == ("a.json", "b.json")
    put_kept(paths.processing / "ordinary-unreadable.json", b"")
    view = read_active_shards(paths.inbox, ("user:test-user",), limit=3)
    assert view.gap == "STATUS_ACTIVE_INDEX_UNREADABLE"


def test_latest_on_both_media_missing_receipt_and_original_size_bound(paths):
    import os

    from agent_py_agent.agent.gateway_parts import io, request_audit_records
    from agent_py_agent.agent.gateway_parts.gateway_state_bounds import GATEWAY_RECORD_MAX_BYTES
    from agent_py_agent.cli.gateway_timeline import _latest_request_id

    plain = paths.failed / "old-file.json"
    plain.parent.mkdir(parents=True, exist_ok=True)
    plain.write_text("{}")
    os.utime(plain, ns=(10_000_000_000, 10_000_000_000))
    put_kept(paths.done / "kept-latest.json", {"id": "kept-latest"}, mtime_ns=20_000_000_000)
    assert _latest_request_id(paths.root) == "kept-latest"
    os.utime(plain, ns=(30_000_000_000, 30_000_000_000))
    assert _latest_request_id(paths.root) == "old-file"
    assert request_audit_records._input_receipt_bytes(paths, "no-input") is None
    path = paths.inbox / "oversize.json"
    put_kept(path, b"x" * (GATEWAY_RECORD_MAX_BYTES + 1))
    with pytest.raises(ValueError, match="gateway JSON header exceeds bounded read limit"):
        io._read_json_dict_unlocked_report(path)


def test_ready_owner_queue_recovery_and_structured_conversation(paths, monkeypatch):
    from agent_py_agent.agent.gateway_parts import request_ready_index as ready

    monkeypatch.setattr(ready, "_PAGE", 8)
    conversation = {"channel": "local", "channel_conversation_id": "thread-one", "canonical_user_id": "test-user"}
    for i in range(18):
        name = f"q{i:02d}"
        payload = {"id": name, "created_at": i + 1, "user_id": "test-user" if i < 12 else f"owner-{i}"}
        if i < 2:
            payload["conversation"] = conversation
        if i == 0:
            payload["conversation_claim"] = {"schema_version": "gateway_conversation_claim.v1",
                                             "request_id": name, "task_id": "gateway:" + name, "thread_id": "thread-one"}
        if i == 17:
            payload["priority"] = "recovery"
        put_kept(paths.inbox / (name + ".json"), payload)
    page = ready.select_ready_requests(paths.inbox, now=100, include_pins=True)
    assert "q17.json" in {p.name for p, _ in page.candidates}
    assert "q01.json" in page.blocked_names
    assert page.cursor is not None and page.cursor.queue is not None and page.cursor.owners is not None
    names = {p.name for p, _ in page.candidates}
    while page.cursor is not None:
        page = ready.select_ready_requests(paths.inbox, now=100, after=page.cursor)
        names.update(p.name for p, _ in page.candidates)
    assert names == {f"q{i:02d}.json" for i in range(18)}


def test_dispatch_fetches_same_sql_rows_for_20_and_2000(paths, monkeypatch):
    from agent_py_agent.agent.gateway_parts import request_ready_index as ready

    monkeypatch.setattr(ready, "_PAGE", 8)
    real_read = kept_files.read_connection

    def observe_page():
        counts = {"rows": 0, "bodies": 0}

        class Cursor:
            def __init__(self, cursor):
                self.cursor = cursor

            def note(self, row):
                if row is not None:
                    counts["rows"] += 1
                    counts["bodies"] += sum(isinstance(value, bytes) for value in row)
                return row

            def __iter__(self):
                return (self.note(row) for row in self.cursor)

            def fetchall(self):
                return list(self)

            def fetchone(self):
                return self.note(self.cursor.fetchone())

        class Connection:
            def __init__(self, conn):
                self.conn = conn

            def __getattr__(self, key):
                return getattr(self.conn, key)

            def execute(self, *args):
                return Cursor(self.conn.execute(*args))

        @contextmanager
        def measured(*args, **kwargs):
            with real_read(*args, **kwargs) as conn:
                yield Connection(conn)

        with monkeypatch.context() as patch:
            patch.setattr(kept_files, "read_connection", measured)
            page = ready.select_ready_requests(paths.inbox, now=10_000)
        assert len(page.candidates) == 8
        assert counts["bodies"] == 8
        return counts

    def add(start, end):
        with kept_files.transaction(paths.root):
            for i in range(start, end):
                name = f"ordinary-{i:04d}"
                put_kept(paths.inbox / (name + ".json"), {"id": name, "user_id": "same", "created_at": i + 1})

    add(0, 20)
    small = observe_page()
    add(20, 2000)
    assert observe_page() == small


def test_processing_page_resumes_at_last_key(paths, monkeypatch):
    from agent_py_agent.agent.gateway_parts.recovery import ProcessingRecoveryScan

    for name in ("a", "b", "c"):
        put_kept(paths.processing / (name + ".json"), {"id": name})
    pages = []
    original = kept_files.listing_page

    def observed(directory, pattern="*", *, after="", limit):
        pages.append((after, limit))
        return original(directory, pattern, after=after, limit=limit)

    monkeypatch.setattr(kept_files, "listing_page", observed)
    scan = ProcessingRecoveryScan()
    assert [p.stem for p in scan.page(paths.processing, limit=2, deadline=float("inf"), startup=True)] == ["a", "b"]
    assert [p.stem for p in scan.page(paths.processing, limit=2, deadline=float("inf"), startup=True)] == ["c"]
    assert pages == [("", 2), ("b.json", 2)]


def test_legacy_readonly_and_first_write_keep_same_history_cursor(paths):
    import json

    from agent_py_agent.agent.gateway_parts.request_ready_index import (
        select_ready_requests,
        waiting_history_page,
    )

    # 旧提交的保管表已有两条同人等待记录，但没有本次新增的调度投影。
    with kept_files.transaction(paths.root) as db:
        for name in ("old-a", "old-b"):
            raw = json.dumps({"id": name, "user_id": "same", "history_preparation_episode": {"status": "waiting"}}).encode()
            db.execute("""INSERT INTO kept_files(family,key,body,mtime_ns,revision,pending)
                          VALUES('gateway_request_pending',?,?,1000000000,1,1)""", (name + ".json", raw))
    first, after = waiting_history_page(paths.inbox, limit=1)
    assert [p.stem for p, _ in first] == ["old-a"] and after == "old-a.json"
    assert select_ready_requests(paths.inbox, now=10).candidates == ()
    put_kept(paths.inbox / "new.json", {"id": "new", "user_id": "same"})
    rest, after = waiting_history_page(paths.inbox, after=after, limit=1)
    assert [p.stem for p, _ in rest] == ["old-b"] and after == ""
    assert [p.stem for p, _ in select_ready_requests(paths.inbox, now=10).candidates] == ["new"]
