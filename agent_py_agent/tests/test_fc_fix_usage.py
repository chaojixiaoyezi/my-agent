"""普通合成历史：迁移、个人会话汇总及回退导出。"""
from __future__ import annotations

import sqlite3

import pytest

from agent_py_agent.agent.conversation.store_usage import ModelUsageStore
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import kept_bytes


@pytest.fixture
def usage(tmp_path):
    owner = tmp_path / "home" / "owners" / "local" / "sample"
    directory = owner / "conversations" / "model_usage"
    directory.mkdir(parents=True)
    with kept_files.writable_process_scope(True):
        try:
            yield ModelUsageStore(directory, require_thread=lambda tid: tid, update_thread_atomic=None), owner
        finally:
            kept_files.close_connections(owner, scope="user")


def request(thread, ordinal):
    return {
        "thread_id": thread, "event_id": f"e{ordinal}", "request_id": "r",
        "source": "main", "now": float(ordinal + 1), "model_calls": {"schema": "model_call_summary.v1", "physical_model_attempt_count": 1},
    }


def test_thread_summaries_are_independent(usage):
    store, _ = usage
    store.append_once(request("first", 1))
    store.append_once(request("second", 1))
    store.append_once(request("second", 2))
    assert [store.summary(tid)["event_count"] for tid in ("first", "second")] == [1, 2]


def test_source_plan_notices_changes_before_and_after_iteration(usage):
    store, _ = usage
    store.append_once(request("first", 1))
    plan = store.window_source_plan()
    store.append_once(request("second", 2))
    with pytest.raises(ValueError, match="usage source index changed"):
        list(plan.rows())
    rows = store.window_source_plan().rows()
    assert next(rows)[0] == "first"
    store.append_once(request("third", 3))
    with pytest.raises(ValueError, match="usage source index changed"):
        list(rows)


def test_export_compares_both_artifacts_before_writing_and_reuses_equal_files(usage, tmp_path):
    from agent_py_agent.agent.memory_archive.tokens import (
        TurnTokenUsage,
        append_session_token_usage,
    )
    from agent_py_agent.agent.user_space.fr_export_fc_e import (
        TokenLedgerExportConflict,
        count_token_ledger_state,
        export_token_ledgers_to_1208,
    )

    _, owner = usage
    append_session_token_usage(owner, usage=TurnTokenUsage("sample", "r1", 2, 3, 0, "2026-01-01"))
    target = tmp_path / "rollback"
    folder = target / "memory_archive" / "tokens"
    folder.mkdir(parents=True)
    json_file = folder / "sample.json"
    json_file.write_bytes(b'{"previous":"retained"}')
    with pytest.raises(TokenLedgerExportConflict, match="different_target") as conflict:
        export_token_ledgers_to_1208(owner, target_root=target)
    assert conflict.value.count == 1
    assert json_file.read_bytes() == b'{"previous":"retained"}'
    assert not (folder / "sample.sqlite3").exists()
    assert count_token_ledger_state(owner) == (1, 1)
    other = tmp_path / "empty"
    written = export_token_ledgers_to_1208(owner, target_root=other)
    before = {p: (p.stat().st_ino, p.stat().st_mtime_ns) for p in written}
    reused = export_token_ledgers_to_1208(owner, target_root=other)
    assert {p: (p.stat().st_ino, p.stat().st_mtime_ns) for p in reused} == before


def test_a_long_usage_line_is_stored_small_and_leaves_as_it_was_written(usage, tmp_path):
    from agent_py_agent.agent.conversation.usage_index import serialize_usage_event_line
    from agent_py_agent.agent.user_space.fr_export_state import export_model_usage

    store, owner = usage
    detailed = request("first", 1)
    detailed["model_calls"]["calls"] = [
        {"purpose": "main", "model": "sample-model", "input_tokens": 1000 + n, "output_tokens": n} for n in range(40)
    ]
    event = store.append_once(detailed)
    store.append_once(request("first", 2))
    line = serialize_usage_event_line(event)
    with kept_files.read_connection(owner, scope="user") as conn:
        stored = bytes(conn.execute(
            "SELECT raw_line FROM model_usage_events WHERE event_id='e1'").fetchone()[0])
        second = conn.execute("SELECT byte_offset FROM model_usage_events WHERE event_id='e2'").fetchone()[0]
    assert len(line) > 1000 and len(stored) < len(line) / 2
    assert second == len(line)
    assert store.events_report("first")[0][0] == event
    written = export_model_usage(owner, target_root=tmp_path / "back")
    assert written[0].read_bytes().startswith(line)


def test_legacy_usage_retires_only_after_outer_commit(usage):
    from agent_py_agent.agent.conversation.store_usage import _thread_model_usage_event
    from agent_py_agent.agent.conversation.usage_index import serialize_usage_event_line

    store, owner = usage
    source = store._path("first")
    body = serialize_usage_event_line(_thread_model_usage_event(request("first", 1)))
    source.write_bytes(body)
    with pytest.raises(RuntimeError, match="cancel"), kept_files.transaction(owner, scope="user"):
        assert store.summary("first")["event_count"] == 1
        assert kept_bytes(source) == body
        raise RuntimeError("cancel")
    assert kept_bytes(source) == body
    assert store.summary("first")["event_count"] == 1
    assert not source.exists()


def test_reappeared_hot_tail_keeps_bad_and_blank_bytes_once(usage):
    from agent_py_agent.agent.conversation.store_usage import _thread_model_usage_event
    from agent_py_agent.agent.conversation.usage_index import serialize_usage_event_line

    store, owner = usage
    original = store.append_once(request("first", 1))
    restored = serialize_usage_event_line(original) + b'{unfinished\n\t \n'
    source = store._path("first")
    for _ in range(2):
        source.write_bytes(restored)
        kept_files.close_connections(owner, scope="user")
        events, errors = store.events_report("first")
        assert events == [original]
        assert len(errors) == 2
        assert not source.exists()
    with kept_files.read_connection(owner, scope="user") as conn:
        assert [tuple(row) for row in conn.execute(
            "SELECT row_kind,raw_line FROM model_usage_events WHERE row_kind>0 ORDER BY byte_offset"
        )] == [(1, b'{unfinished\n'), (1, b'\t \n')]


def test_bad_archive_does_not_hide_healthy_thread_or_retire_originals(usage):
    from agent_py_agent.agent.conversation.store_usage import _thread_model_usage_event
    from agent_py_agent.agent.conversation.usage_index import serialize_usage_event_line

    store, owner = usage
    for thread in ("good", "damaged"):
        store._path(thread).write_bytes(serialize_usage_event_line(_thread_model_usage_event(request(thread, 1))))
    archive = store._directory / "archive" / "damaged"
    archive.mkdir(parents=True)
    manifest = archive / "manifest.json"
    manifest.write_bytes(b'{"incomplete":')
    assert store.summary("good")["event_count"] == 1
    status = store.prepare_window_sources()
    assert status["coverage"] == "partial"
    assert {"source": "damaged", "code": "unreadable_manifest", "count": 1} in status["errors"]
    assert manifest.read_bytes() == b'{"incomplete":'
    assert store._path("damaged").exists()
    assert not store._path("good").exists()
    manifest.write_bytes(b'{"schema":"thread_ledger_segments.v1","coverage":"complete","segments":[]}')
    kept_files.close_connections(owner, scope="user")  # 等于重启：接不成的那一段下次启动再看
    assert store.summary("damaged")["event_count"] == 1
    assert store.prepare_window_sources()["coverage"] == "complete"


def test_snapshot_and_summary_receive_constant_sql_rows_after_twenty_or_two_thousand(usage):
    store, owner = usage
    start = 0
    reads = []
    for size in (20, 2000):
        with kept_files.transaction(owner, scope="user") as conn:
            for event_no in range(start, size):
                event = request("first", event_no)
                event["model_calls"]["usage_breakdown"] = {"provider": {"input_tokens": 2, "call_count": 1}}
                store.append_once(event)
            original, make_row = conn.row_factory, sqlite3.connect(":memory:").cursor()
            delivered = []

            def counted(cursor, row):
                delivered.append(1)
                make_row.execute("SELECT " + ",".join(f'? AS "{column[0]}"' for column in cursor.description), row)
                return make_row.fetchone()

            make_row.row_factory = sqlite3.Row
            snapshot = request("first", size)
            snapshot["model_calls"]["physical_model_attempt_count"] = size + 1
            snapshot["model_calls"]["usage_breakdown"] = {"provider": {"input_tokens": 2 * (size + 1), "call_count": size + 1}}
            conn.row_factory = counted
            try:
                added = store.append_snapshot_once(snapshot)
                for_append = len(delivered)
                delivered.clear()
                total = store.summary("first")
                for_summary = len(delivered)
            finally:
                conn.row_factory = original
            reads.append((for_append, for_summary))
            assert total["event_count"] == size + 1
            assert total["provider"]["input_tokens"] == 2 * (size + 1)
            assert total["provider"]["call_count"] == size + 1
            assert added.model_calls["physical_model_attempt_count"] == 1
        start = size + 1
    # 头一轮多几行是第一次打开时的核对；条数多一百倍，取回的行不能多
    assert all(later <= first for first, later in zip(*reads)) and min(reads[1]) > 0


def test_window_only_returns_threads_with_an_event_inside_the_dates(usage):
    store, _ = usage
    store.append_once(request("spans-but-misses", 0))
    store.append_once(request("spans-but-misses", 8))
    store.append_once(request("in-window", 4))
    assert [tid for tid, _ in store.window_source_plan(since=4, until=6).rows()] == ["in-window"]


def test_plan_from_an_empty_space_notices_its_first_append(usage):
    store, _ = usage
    plan = store.window_source_plan()
    assert list(plan.rows()) == []
    store.append_once(request("first", 1))
    with pytest.raises(ValueError, match="usage source index changed"):
        list(plan.rows())


def test_one_at_a_time_preparation_reports_the_unread_conversation(usage):
    from agent_py_agent.agent.conversation.store_usage import _thread_model_usage_event
    from agent_py_agent.agent.conversation.usage_index import serialize_usage_event_line

    store, _ = usage
    for tid in ("first", "second"):
        store._path(tid).write_bytes(serialize_usage_event_line(_thread_model_usage_event(request(tid, 1))))
    first = store.prepare_window_sources(limit=1)
    assert first["coverage"] == "partial"
    assert first["sources_examined"] == 1
    assert first["errors"] == [{"source": "second", "code": "pending_adoption", "count": 1}]
    second = store.prepare_window_sources(limit=1)
    assert second["coverage"] == "complete"
    assert second["sources_examined"] == 1
    assert [store.summary(tid)["event_count"] for tid in ("first", "second")] == [1, 1]
