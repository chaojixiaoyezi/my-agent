"""普通合成历史：迁移、个人会话汇总及回退导出。"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.conversation.store_usage import ModelUsageStore
from agent_py_agent.agent.user_space import kept_files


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
    from agent_py_agent.agent.memory_archive.tokens import TurnTokenUsage, append_session_token_usage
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


def test_legacy_usage_retires_only_after_outer_commit(usage):
    from agent_py_agent.agent.conversation.store_usage import _thread_model_usage_event
    from agent_py_agent.agent.conversation.usage_index import serialize_usage_event_line

    store, owner = usage
    source = store._path("first")
    body = serialize_usage_event_line(_thread_model_usage_event(request("first", 1)))
    source.write_bytes(body)
    with pytest.raises(RuntimeError, match="cancel"), kept_files.transaction(owner, scope="user"):
        assert store.summary("first")["event_count"] == 1
        assert source.read_bytes() == body
        raise RuntimeError("cancel")
    assert source.read_bytes() == body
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

    store, _ = usage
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
