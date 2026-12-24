"""普通同用户插话和观察的持久化合同。"""
import hashlib
import json
import os
import time
from builtins import ExceptionGroup
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.conversation.guidance_pending_index import (
    GuidanceIndexIncomplete,
    export_guidance_to_files,
)
from agent_py_agent.agent.conversation.models import ObservationEvent
from agent_py_agent.agent.conversation.observation_index import (
    ObservationIndexIncomplete,
    export_observations_to_files,
)
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.store_guidance_records import (
    GUIDANCE_INPUT_DIGEST_VERSION,
    _guidance_input_digest,
)
from agent_py_agent.agent.conversation.store_io import LedgerArchiveConflict, archive_ledger_file
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import kept_bytes, kept_exists, put_kept


def test_archive_keeps_both_different_records_then_retires_identical_copy(tmp_path, monkeypatch):
    owner = tmp_path / "home/owners/local/alice"
    src = owner / "conversations/channel_bindings.json"
    archive = src.parent / "archive"
    archive.mkdir(parents=True)
    dest = archive / src.name
    with kept_files.writable_process_scope(True):
        try:
            put_kept(src, b"new")
            dest.write_bytes(b"earlier archive")
            with pytest.raises(LedgerArchiveConflict, match="type=FileExistsError count=1"):
                archive_ledger_file(src, archive)
            assert kept_bytes(src) == b"new" and dest.read_bytes() == b"earlier archive"
            dest.unlink()
            assert archive_ledger_file(src, archive)
            assert not kept_exists(src) and dest.read_bytes() == b"new"
            put_kept(src, b"new")
            synced = []
            original_fsync = os.fsync
            dest_stat = dest.stat()

            def observe_sync(fd):
                info = os.fstat(fd)
                if (info.st_dev, info.st_ino) == (dest_stat.st_dev, dest_stat.st_ino):
                    synced.append(fd)
                original_fsync(fd)

            with monkeypatch.context() as patch:
                patch.setattr(os, "fsync", observe_sync)
                assert archive_ledger_file(src, archive)
            assert len(synced) == 1
            assert not kept_exists(src) and dest.read_bytes() == b"new"
        finally:
            kept_files.close_connections(owner, scope="user")


def test_observation_mapping_export_owner_path_and_conflicting_copy(tmp_path):
    owner = tmp_path / "home/owners/local/alice"
    conv = owner / "conversations"
    conv.mkdir(parents=True)
    old = conv / "observation_handled.json"
    old.write_bytes(b"{incomplete")
    with kept_files.writable_process_scope():
        try:
            store = ConversationStore(conv)
            store.observations._index.ensure_obs_db_active()
            export_guidance_to_files(owner)
            assert not (conv / "guidance" / old.name).exists()
            old.write_bytes(b"newer standalone")
            with pytest.raises(ExceptionGroup, match="count=1"):
                export_observations_to_files(owner)
            assert old.read_bytes() == b"newer standalone"
            old.unlink()
            assert old in export_observations_to_files(owner)
            assert old.read_bytes() == b"{incomplete"
        finally:
            kept_files.close_connections(owner, scope="user")

def test_planning_deadline_returns_decoded_prefix_and_resumes_at_next_row(tmp_path, monkeypatch):
    owner = tmp_path / "home/owners/local/alice"
    with kept_files.writable_process_scope():
        try:
            store = ConversationStore(owner / "conversations")
            tid = store.threads.get_or_create({"canonical_user_id": "u", "now": 1}).thread_id
            events = [
                store.observations.append({"thread_id": tid, "summary": str(n),
                                           "requires_main_agent": True, "now": float(n)})
                for n in (2, 3)
            ]
            index = store.observations._index
            with pytest.raises(ObservationIndexIncomplete):
                index.planning_pending_page(2, deadline=time.monotonic())
            clock = [10.]
            original = ObservationEvent.from_dict

            def decode(data):
                event = original(data)
                clock[0] = 12.
                return event

            with monkeypatch.context() as patch:
                patch.setattr(time, "monotonic", lambda: clock[0])
                patch.setattr(ObservationEvent, "from_dict", staticmethod(decode))
                page, cursor = index.planning_pending_page(2, deadline=11.)
            assert page == events[:1]
            assert cursor == (events[0].observed_at, events[0].observation_id)
            assert index.planning_pending_page(2, after=cursor) == (events[1:], None)
        finally:
            kept_files.close_connections(owner, scope="user")

def test_recent_budget_excludes_sentinel_and_older_corruption(tmp_path, monkeypatch):
    owner = tmp_path / "home/owners/local/alice"
    conv = owner / "conversations"
    with kept_files.writable_process_scope():
        try:
            store = ConversationStore(conv)
            tid = store.threads.get_or_create({"canonical_user_id": "u", "now": 1}).thread_id
            path = store.storage.observation_path(tid)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"{old unparseable row\n")
            event = store.observations.append({"thread_id": tid, "summary": "latest", "now": 3.})
            returned = []
            borrow = kept_files._borrow_read_connection

            @contextmanager
            def inspect(root, scope, **opts):
                with borrow(root, scope, **opts) as conn:
                    factory = conn.row_factory

                    def observe(cursor, row):
                        for column, value in zip(cursor.description, row):
                            if column[0] == "event_json" and value is not None:
                                returned.append(value)
                        return row if factory is None else factory(cursor, row)

                    conn.row_factory = observe
                    try:
                        yield conn
                    finally:
                        conn.row_factory = factory

            monkeypatch.setattr(kept_files, "_borrow_read_connection", inspect)
            result, _, info = store.observations.recent_window_report(tid, limit=1, max_bytes=1)
            assert result == [] and info["sqlite_payload_bytes_returned"] == 0
            assert returned == []
            result, errors = store.observations.recent_report(tid, limit=1)
            assert result == [event] and errors == []
            assert len(returned) == 1
            returned.clear()
            result, errors = store.observations.recent_report(tid, limit=1, include_handled=False)
            assert result == [event] and len(errors) == 1 and errors[0]["line_number"] == 1
            assert len(returned) == 2
        finally:
            kept_files.close_connections(owner, scope="user")

def test_submission_and_ack_take_sorted_receipts_before_write_transaction(tmp_path, monkeypatch):
    owner = tmp_path / "home/owners/local/alice"
    with kept_files.writable_process_scope():
        try:
            guidance = ConversationStore(owner / "conversations").guidance
            from agent_py_agent.agent.gateway_parts import io as gateway_io

            leaf_lock = gateway_io._private_json_lock

            @contextmanager
            def outside_sql(path, **kwargs):
                assert kept_files.open_transaction(kept_files.db_path_for_root(owner, "user")) is None
                with leaf_lock(path, **kwargs):
                    yield

            monkeypatch.setattr(gateway_io, "_private_json_lock", outside_sql)
            entries = [guidance.append_once({"target_type": "thread", "target_id": "t", "message": key,
                        "metadata": {"expected_turn_id": "turn", "gateway_input_request_id": "input-" + key}}, dedupe_key=key) for key in ("z", "a")]
            for entry in entries:
                assert guidance.claim_for_turn(entry, expected_turn_id="turn", attempt_id="try")
            entered = []
            guard = guidance.ledger.receipt_guard

            @contextmanager
            def observed(path):
                assert kept_files.open_transaction(kept_files.db_path_for_root(owner, "user")) is None
                entered.append(path)
                with guard(path):
                    yield

            monkeypatch.setattr(guidance.ledger, "receipt_guard", observed)
            def outside_transaction(apply):
                def project(batch):
                    assert kept_files.open_transaction(kept_files.db_path_for_root(owner, "user")) is None
                    return apply(batch)
                return project

            for component, name in ((guidance.submissions, "_apply_guarded"),
                                    (guidance.acknowledgements, "_apply_locked")):
                monkeypatch.setattr(component, name, outside_transaction(getattr(component, name)))
            ids = tuple(event.guidance_id for event in entries)
            expected = sorted(guidance.storage.guidance_dedupe_path(key) for key in ("a", "z"))
            assert guidance.submissions.mark_submitted("turn", entries, attempt_id="try", provider_call_id="call") == ids
            assert entered == expected
            entered.clear()
            assert guidance.acknowledgements.consume_submitted("turn", entries, provider_call_id="call") == ids
            assert entered == expected * 2
        finally:
            kept_files.close_connections(owner, scope="user")

@pytest.mark.parametrize("already_enabled", [False, True])
def test_dirty_receipt_restores_three_projections_and_keeps_unknown_marker(tmp_path, already_enabled):
    owner = tmp_path / "home/owners/local/alice"
    store = ConversationStore(owner / "conversations", initialize=False)
    idx = store.guidance.ledger.pending_index()
    if already_enabled:
        with kept_files.writable_process_scope():
            idx.ensure_db_active()
            kept_files.close_connections(owner, scope="user")
    path = store.storage.guidance_dedupe_path("once")
    record = {"schema_version": "conversation_guidance_once.v4", "dedupe_key": "once", "input_digest_version": GUIDANCE_INPUT_DIGEST_VERSION,
              "status": "pending", "updated_at": 1, "entry": {"guidance_id": "g", "target_type": "thread",
              "target_id": "t", "message": "hello", "created_at": 1,
              "metadata": {"dedupe_key": "once", "expected_turn_id": "turn", "gateway_input_request_id": "req"}}}
    record["input_digest"] = _guidance_input_digest(record["entry"])
    path.parent.mkdir(parents=True, exist_ok=True)
    if already_enabled:
        with kept_files.writable_process_scope():
            put_kept(path, record)
    else:
        path.write_text(json.dumps(record))
    marker = idx.dirty_path(path)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"receipt": str(path)}))
    missing = marker.parent / "unreadable.json"
    missing.write_bytes(b"{}")
    with kept_files.writable_process_scope():
        try:
            with pytest.raises(GuidanceIndexIncomplete, match="dirty_receipt_incomplete count=1"):
                idx.switch_to_runtime_db()
            assert missing.read_bytes() == b"{}"
            if not already_enabled:
                assert marker.exists() and not idx.is_db_marked_readonly()
                missing.unlink()
                idx.ensure_db_active()
            assert not marker.exists()
            assert json.loads(kept_bytes(store.storage.guidance_input_index_path("req")))["dedupe_key"] == "once"
            assert json.loads(kept_bytes(store.storage.guidance_turn_index_path("turn", "once")))["dedupe_key"] == "once"
            entries, errors = store.guidance.recent_readonly_report("thread", "t", limit=1)
            assert [entry.guidance_id for entry in entries] == ["g"] and errors == []
        finally:
            kept_files.close_connections(owner, scope="user")

def test_each_domain_reads_only_its_own_legacy_sources_before_begin(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation.observation_index import _ConversationOlderFiles

    owner = tmp_path / "home/owners/local/alice"
    store = ConversationStore(owner / "conversations", initialize=False)
    gpath = store.storage.guidance_path("thread", "t")
    opath = store.storage.observation_path("t")
    for path in (gpath, opath):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
    legacy = ConversationStore(tmp_path / "standalone").guidance
    legacy.append_once({"target_type": "thread", "target_id": "t", "message": "before"}, dedupe_key="original")
    rpath = store.storage.guidance_dedupe_path("original")
    rpath.parent.mkdir(parents=True, exist_ok=True)
    rpath.write_bytes(legacy.storage.guidance_dedupe_path("original").read_bytes())
    seen = []
    read = _ConversationOlderFiles.read

    def inspect(files, path):
        assert kept_files.open_transaction(kept_files.db_path_for_root(owner, "user")) is None
        seen.append(path)
        return read(files, path)

    monkeypatch.setattr(_ConversationOlderFiles, "read", inspect)
    with kept_files.writable_process_scope():
        try:
            store.guidance.ledger.pending_index().ensure_db_active()
            assert gpath in seen and rpath in seen and opath not in seen
            assert opath.exists() and not gpath.exists() and not rpath.exists()
            seen.clear()
            store.observations._index.ensure_obs_db_active()
            assert opath in seen and gpath not in seen and not opath.exists()
        finally:
            kept_files.close_connections(owner, scope="user")

def test_old_prepared_segment_restores_before_importing_active_tail(tmp_path):
    from agent_py_agent.agent.conversation import thread_ledger_segments as segments

    owner = tmp_path / "home/owners/local/alice"
    store = ConversationStore(owner / "conversations", initialize=False)
    path = store.storage.observation_path("t")
    path.parent.mkdir(parents=True, exist_ok=True)

    def raw(key, observed, handled):
        return (json.dumps({"thread_id": "t", "observation_id": key, "summary": key,
                            "observed_at": observed, "handled_at": handled,
                            "requires_main_agent": True}) + "\n").encode()

    head, tail = raw("one", 1, 2), raw("two", 3, 0)
    path.write_bytes(head + tail)
    directory = segments.archive_dir_for(path)
    directory.mkdir(parents=True)
    entry = {"seq": 1, "file": "seg-000001.jsonl", "rows": 1, "bytes": len(head),
             "sha256": hashlib.sha256(head).hexdigest(), "carry": None,
             "source_identity": list(segments.file_stamp(path)),
             "tail_bytes": len(tail), "tail_sha256": hashlib.sha256(tail).hexdigest()}
    (directory / entry["file"]).write_bytes(head)
    segments._publish(directory, {"schema": "thread_ledger_segments.v1", "coverage": "complete",
                                 "segments": [], "pending": entry})
    with kept_files.writable_process_scope():
        try:
            store.observations._index.ensure_obs_db_active()
            assert segments.read_manifest_header(directory)["pending"] is None
            kept_files.close_connections(owner, scope="user")
            reopened = ConversationStore(owner / "conversations", initialize=False)
            events, errors = reopened.observations.recent_report("t", limit=10)
            assert [e.observation_id for e in events] == ["one", "two"] and not errors
        finally:
            kept_files.close_connections(owner, scope="user")

def test_guidance_nonblocking_and_absolute_budget_reach_outer_writes(tmp_path, monkeypatch):
    owner = tmp_path / "home/owners/local/alice"
    store = ConversationStore(owner / "conversations", initialize=False)
    db_path = kept_files.db_path_for_root(owner, "user")
    transaction = kept_files.transaction
    captured = []

    @contextmanager
    def observe(root, *, scope="gateway", durable=True, wait_ms=None):
        if root == owner and scope == "user" and kept_files.open_transaction(db_path) is None:
            captured.append(wait_ms)
        with transaction(root, scope=scope, durable=durable, wait_ms=wait_ms) as conn:
            yield conn

    monkeypatch.setattr(kept_files, "transaction", observe)
    with kept_files.writable_process_scope():
        try:
            req = {"target_type": "thread", "target_id": "t", "message": "hello"}
            entry = store.guidance.append_once(req, dedupe_key="first", blocking=False)
            assert entry.message == "hello" and captured and set(captured) == {0}
            captured.clear()
            with monkeypatch.context() as patch:
                patch.setattr(time, "monotonic", lambda: 1.)
                store.guidance.append(req, deadline=1.25)
            assert captured == [250]
        finally:
            kept_files.close_connections(owner, scope="user")

def test_reappeared_queue_with_different_content_keeps_source_and_committed_row(tmp_path):
    owner = tmp_path / "home/owners/local/alice"
    store = ConversationStore(owner / "conversations", initialize=False)
    with kept_files.writable_process_scope():
        try:
            entry = store.guidance.append({"target_type": "thread", "target_id": "t", "message": "committed"})
            kept_files.close_connections(owner, scope="user")
            path = store.storage.guidance_path("thread", "t")
            path.parent.mkdir(parents=True, exist_ok=True)
            old = json.dumps({**entry.to_dict(), "message": "different old content"}).encode() + b"\n"
            path.write_bytes(old)
            with pytest.raises(GuidanceIndexIncomplete, match="legacy_queue_content_conflict count=1"):
                store.guidance.ledger.pending_index().ensure_db_active()
            assert path.read_bytes() == old
            events, errors = store.guidance.recent_readonly_report("thread", "t")
            assert events == [entry] and errors == []
        finally:
            kept_files.close_connections(owner, scope="user")

def test_cold_guidance_budget_is_measured_after_source_preparation(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation.observation_index import _ConversationOlderFiles

    owner = tmp_path / "home/owners/local/alice"
    store = ConversationStore(owner / "conversations", initialize=False)
    path = store.storage.guidance_path("thread", "t")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    db = kept_files.db_path_for_root(owner, "user")
    read, transaction = _ConversationOlderFiles.read, kept_files.transaction
    clock, waits = [1.], []

    def timed_read(files, source):
        body = read(files, source)
        if source == path:
            clock[0] = 1.25
        return body

    @contextmanager
    def observe(root, *, scope="gateway", durable=True, wait_ms=None):
        if root == owner and scope == "user" and kept_files.open_transaction(db) is None:
            waits.append(wait_ms)
        with transaction(root, scope=scope, durable=durable, wait_ms=wait_ms) as conn:
            yield conn

    monkeypatch.setattr(_ConversationOlderFiles, "read", timed_read)
    monkeypatch.setattr(kept_files, "transaction", observe)
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    with kept_files.writable_process_scope():
        try:
            store.guidance.ledger.pending_index().ensure_db_active(deadline=1.5)
            assert waits == [500, 250]
        finally:
            kept_files.close_connections(owner, scope="user")


def test_retirement_counts_two_newer_sources_and_only_removes_the_unchanged_one(tmp_path):
    from agent_py_agent.agent.conversation.observation_index import _ConversationOlderFiles

    sources = _ConversationOlderFiles()
    first, second, unchanged = (tmp_path / name for name in ("first", "second", "unchanged"))
    for path in (first, second, unchanged):
        path.write_bytes(b"original")
        assert sources.read(path) == b"original"
    for path in (first, second):
        path.write_bytes(b"new local version")
    later = tmp_path / "new-index.sqlite3"
    sources.drop_database(later)
    later.write_bytes(b"created after preparation")
    with pytest.raises(ObservationIndexIncomplete, match="legacy_source_changed count=2"):
        sources.finish()
    assert first.read_bytes() == second.read_bytes() == b"new local version"
    assert not unchanged.exists() and later.read_bytes() == b"created after preparation"


def test_direct_receipt_lookup_keeps_both_different_versions_after_reopen(tmp_path):
    owner = tmp_path / "home/owners/local/alice"
    store = ConversationStore(owner / "conversations", initialize=False)
    path = store.storage.guidance_dedupe_path("same")
    with kept_files.writable_process_scope():
        try:
            store.guidance.append_once({"target_type": "thread", "target_id": "t", "message": "current"},
                                       dedupe_key="same")
            native = kept_bytes(path)
            kept_files.close_connections(owner, scope="user")
            record = json.loads(native)
            record["entry"]["message"] = "different old copy"
            record["input_digest"] = _guidance_input_digest(record["entry"])
            older = json.dumps(record).encode()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(older)
            with pytest.raises(GuidanceIndexIncomplete, match="legacy_json_content_conflict count=1"):
                store.guidance.receipt("same")
            assert path.read_bytes() == older
            with kept_files.writable_process_scope(False):
                assert kept_bytes(path) == native
        finally:
            kept_files.close_connections(owner, scope="user")
