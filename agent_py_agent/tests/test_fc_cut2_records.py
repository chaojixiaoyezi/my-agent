"""普通合成记录：结构调用预算和独立写者的可见性，不按耗时判定。"""

import hashlib
import json
import os
from contextlib import contextmanager
from unittest.mock import Mock, patch

import pytest

from agent_py_agent.agent.common.json_io import (
    append_private_jsonl_records,
    append_private_jsonl_records_unlocked,
)
from agent_py_agent.agent.gateway_parts.gateway_history_index import GatewayHistoryIndex, _Append
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.local_storage.store import LocalStore
from agent_py_agent.agent.memory_archive.storage import _read_tail_jsonl_text, _verify_records_exist
from agent_py_agent.agent.observability import task_call_retention as pack
from agent_py_agent.agent.observability.task_call_inspector import TaskCallInspector
from agent_py_agent.agent.observability.telemetry_ledger import _lock
from agent_py_agent.agent.runtime_db.recovery_guard import sqlite_wakeup


@pytest.mark.skipif(os.name == "nt", reason="POSIX JSONL append uses a native positional read")
def test_clean_jsonl_append_checks_tail_in_one_file_call(tmp_path):
    path = tmp_path / "records.jsonl"
    seed = b'{"id": 0}\n'
    path.write_bytes(seed)
    path.chmod(0o600)
    with (
        patch.object(os, "lseek", wraps=os.lseek) as seek,
        patch.object(os, "read", wraps=os.read) as read,
        patch.object(os, "pread", wraps=os.pread) as pread,
    ):
        append_private_jsonl_records_unlocked(path, [{"id": 1}, {"id": 2}])
    assert seek.call_count + read.call_count + pread.call_count == 1
    assert pread.call_args.args[1:] == (1, len(seed) - 1)
    assert path.read_bytes() == seed + b'{"id": 1}\n{"id": 2}\n'


def test_jsonl_next_append_sees_external_complete_json_without_final_lf(tmp_path):
    path = tmp_path / "records.jsonl"
    with sqlite_wakeup():
        append_private_jsonl_records(path, [{"id": 1}])
    with path.open("ab") as other:
        other.write('{"title":"另一个写者","id":2}'.encode())
    with sqlite_wakeup():
        append_private_jsonl_records(path, [{"id": 3}])
    assert [json.loads(line) for line in path.read_bytes().splitlines()] == [
        {"id": 1}, {"id": 2, "title": "另一个写者"}, {"id": 3},
    ]


@pytest.mark.parametrize("rows", [1, 10])
def test_small_archive_reads_identical_bytes_with_one_size_or_position_call(tmp_path, rows):
    path = tmp_path / "archive.jsonl"
    text = '{"event_id":"a","text":"正常归档"}\n' * rows
    path.write_text(text, encoding="utf-8")
    fdopen = os.fdopen
    streams = []

    @contextmanager
    def observe(fd, mode, *, closefd):
        with fdopen(fd, mode, closefd=closefd) as file:
            streams.append(Mock(wraps=file))
            yield streams[-1]

    with (
        patch.object(os, "fdopen", observe),
        patch.object(os, "fstat", wraps=os.fstat) as stat_file,
    ):
        actual = _read_tail_jsonl_text(path, min_bytes=256 * 1024)
    [observed] = streams
    assert actual == text
    assert observed.seek.call_count + observed.tell.call_count + stat_file.call_count == 1
    assert observed.read.call_count == 1


def test_archive_verification_reads_next_writers_full_record(tmp_path):
    path = tmp_path / "archive.jsonl"
    first = {"event_id": "a", "text": "先写"}
    later = {"event_id": "b", "text": "后写", "part": [17, 23]}
    with sqlite_wakeup():
        append_private_jsonl_records(path, [first])
        _verify_records_exist(path, [first], key="event_id")
    with sqlite_wakeup():
        append_private_jsonl_records(path, [later])
    with sqlite_wakeup():
        _verify_records_exist(path, [later], key="event_id")
        _verify_records_exist(path, [first], key="event_id")


def test_gateway_compat_offset_queries_file_size_once(tmp_path):
    paths = gateway_paths_from_root(tmp_path)
    paths.history.write_bytes(b'{"id":"previous"}\n')
    index = GatewayHistoryIndex(paths)
    expected_size = paths.history.stat().st_size
    with index.connection() as conn:
        index._set_meta(conn, "compat", 1)
        with patch.object(os, "stat", wraps=os.stat) as stat_path:
            outcome = index._export_location(conn, None, 25, {})
    assert outcome == ("@history", expected_size, "append")
    assert sum(str(call.args[0]) == str(paths.history) for call in stat_path.call_args_list) == 1


def test_gateway_export_keeps_another_writers_committed_line(tmp_path):
    paths = gateway_paths_from_root(tmp_path)
    prefix = b'{"id":"first"}\n'
    other = {"id": "another-writer"}
    paths.history.write_bytes(prefix)
    index = GatewayHistoryIndex(paths)
    payload = {"id": "our-turn"}
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    encoded = body.encode()
    entry = _Append("our-turn", payload, body, len(encoded) + 1, hashlib.sha256(encoded).hexdigest())
    with sqlite_wakeup(), index.connection() as conn:
        index._set_meta(conn, "compat", 1)
        name, offset, mode = index._export_location(conn, None, entry.size, {})
        index._stage_export(conn, entry, None, name, offset, mode)
    with sqlite_wakeup():
        append_private_jsonl_records(paths.history, [other])
    with sqlite_wakeup(), index.connection() as conn:
        row = index._history_row(conn, "our-turn")
        index._flush_export(conn, row)
        saved = conn.execute("SELECT export_path,export_pending FROM history WHERE request_id='our-turn'").fetchone()
        assert saved["export_pending"] == 0
        assert (paths.root / saved["export_path"]).read_text() == body + "\n"
    assert paths.history.read_bytes() == prefix + (json.dumps(other) + "\n").encode()


def test_packed_append_prepares_version_and_anchor_with_one_index_read(tmp_path):
    task = TaskCallInspector(tmp_path, owner_id="local/main")
    task.upsert_task_call({"task_id": "two-rounds"})
    task.append_round("two-rounds", {"round_id": "one"}, include_rounds=False)
    timeline = Mock()
    with _lock(tmp_path):
        row = pack.read_task_metadata(tmp_path, "two-rounds")
        assert row["_rounds"]["count"] == 1
        with (
            patch.object(pack, "_indexed_head", wraps=pack._indexed_head) as head,
            patch.object(pack, "_add_round", wraps=pack._add_round) as add,
        ):
            timeline.attach_mock(head, "head")
            timeline.attach_mock(add, "add")
            pack.save_packed_task(
                tmp_path, row, period="day", max_bytes=pack.SEGMENT_BYTES, append={"round_id": "two"},
            )
    operations = [name for name, args, keywords in timeline.mock_calls]
    assert operations[:operations.index("add")] == ["head"]
    assert [r["round_id"] for r in task.get_task_call("two-rounds")["rounds"]] == ["one", "two"]


def test_packed_next_writer_adds_to_the_current_round_head(tmp_path):
    first = TaskCallInspector(tmp_path, owner_id="local/main")
    other = TaskCallInspector(tmp_path, owner_id="local/main")
    with sqlite_wakeup():
        first.upsert_task_call({"task_id": "shared"})
        first.append_round("shared", {"round_id": "one"}, include_rounds=False)
    with sqlite_wakeup():
        other.append_round("shared", {"round_id": "two"}, include_rounds=False)
    with sqlite_wakeup():
        first.append_round("shared", {"round_id": "three"}, include_rounds=False)
    assert [r["round_id"] for r in other.get_task_call("shared")["rounds"]] == ["one", "two", "three"]


def test_event_batch_uses_one_sql_call_and_one_complete_jsonl_append(tmp_path):
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    entries = tuple(("record_note", str(i), {"text": f"记录{i}"}) for i in range(4))
    with store._connection() as conn:
        observed = Mock(wraps=conn)
        with patch(
            "agent_py_agent.agent.local_storage.events.append_private_jsonl_records_unlocked",
            wraps=append_private_jsonl_records_unlocked,
        ) as append:
            saved = store._record_events(observed, entries)
        assert observed.execute.call_count + observed.executemany.call_count == 1
        assert append.call_count == 1
        conn.commit()
        sql_rows = list(conn.execute(
            "SELECT event_id,event_type,record_id,payload_json,created_at FROM events ORDER BY seq"
        ))
    exported = [json.loads(line) for line in store.events_path.read_bytes().splitlines()]
    assert exported == [
        {"event_id": e.event_id, "event_type": e.event_type, "record_id": e.record_id,
         "payload": e.payload, "created_at": e.created_at} for e in saved
    ]
    assert [tuple(r) for r in sql_rows] == [
        (e.event_id, e.event_type, e.record_id, json.dumps(e.payload, ensure_ascii=False, sort_keys=True),
         e.created_at) for e in saved
    ]
    assert [e.record_id for e in saved] == [str(i) for i in range(4)]


def test_local_event_transactions_preserve_independent_writer_order(tmp_path):
    first = LocalStore(tmp_path / "local.db", enable_fts=False)
    second = LocalStore(tmp_path / "local.db", enable_fts=False)
    for store, name in ((first, "first"), (second, "second"), (first, "third")):
        with sqlite_wakeup(), store._connection() as conn:
            store._record_event(conn, "record_note", name, {"source": name})
            conn.commit()
    with first._connection() as conn:
        ids = [row[0] for row in conn.execute("SELECT event_id FROM events ORDER BY seq")]
    rows = [json.loads(line) for line in first.events_path.read_bytes().splitlines()]
    assert [row["event_id"] for row in rows] == ids
    assert [row["record_id"] for row in rows] == ["first", "second", "third"]
