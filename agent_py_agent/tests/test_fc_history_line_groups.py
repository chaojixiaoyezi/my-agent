"""网关历史：行提交即记成；给旧版和人看的 JSONL 攒成一组写，顺序、去重和崩溃补写都不变。"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.gateway_parts import gateway_history_index as history
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root


def _lines(path):
    return [json.loads(line)["id"] for line in path.read_text().splitlines()] if path.exists() else []


def _waiting(index):
    with closing(sqlite3.connect(index.path)) as reader:
        return [row[0] for row in reader.execute(
            "SELECT request_id FROM history WHERE export_pending=1 ORDER BY export_path,export_offset")]


@pytest.fixture
def index(tmp_path, monkeypatch):
    monkeypatch.setattr(history, "_EXPORT_GROUP_ROWS", 3)
    return history.GatewayHistoryIndex(gateway_paths_from_root(tmp_path))


def test_a_request_is_recorded_with_one_commit_and_the_copy_follows_as_a_group(index, monkeypatch):
    assert index.append({"id": "one"})
    statements = []
    original = history.private_projection_connection

    def observed(*args, **kwargs):
        context = original(*args, **kwargs)

        class _Watched:
            def __enter__(self):
                conn = context.__enter__()
                conn.set_trace_callback(statements.append)
                return conn

            def __exit__(self, *exc):
                return context.__exit__(*exc)

        return _Watched()

    monkeypatch.setattr(history, "private_projection_connection", observed)
    assert index.append({"id": "two", "text": "中文"})
    assert statements.count("COMMIT") == 1
    assert index.get("two") == {"id": "two", "text": "中文"}
    assert _lines(index.paths.history) == [] and _waiting(index) == ["one", "two"]

    assert index.append({"id": "three"})
    assert _lines(index.paths.history) == ["one", "two", "three"] and _waiting(index) == []


def test_a_changed_record_publishes_the_waiting_lines_first(index):
    index.append({"id": "one"})
    index.append({"id": "two"})
    assert index.append({"id": "one", "status": "corrected"}) is True
    assert index.append({"id": "one", "status": "corrected"}) is False
    assert index.get("one")["status"] == "corrected"
    index.migrate_batch()
    rows = [json.loads(line) for line in index.paths.history.read_text().splitlines()]
    assert [row["id"] for row in rows] == ["two", "one"] and rows[-1]["status"] == "corrected"
    assert _waiting(index) == []


@pytest.mark.parametrize("daily", [False, True])
@pytest.mark.parametrize("written", [0, 1, 1.5, 3])
def test_a_group_cut_off_in_the_middle_is_completed_behind_which_new_lines_already_wait(index, monkeypatch, daily, written):
    index.append({"id": "zero"})
    if daily:
        with index.connection() as conn:
            conn.execute("UPDATE meta SET value='0' WHERE key='compat'")
    index.migrate_batch()
    original = history.append_private_jsonl_records

    def cut_off(path, records, **kwargs):
        whole = int(written)
        if whole:
            original(path, records[:whole], **kwargs)
        if whole < written:
            with path.open("ab") as handle:
                handle.write(json.dumps(records[whole], sort_keys=True).encode()[:5])
        raise OSError("disk went away")

    monkeypatch.setattr(history, "append_private_jsonl_records", cut_off)
    for name in ("one", "two", "three", "four"):
        assert index.append({"id": name}) is True
    monkeypatch.setattr(history, "append_private_jsonl_records", original)
    assert _waiting(index) == ["one", "two", "three", "four"]
    assert index.append({"id": "five"}) is True

    segments = list((index.paths.root / "history_segments").glob("*.jsonl"))
    lines = [name for path in (index.paths.history, *segments) for name in _lines(path)]
    assert lines == ["zero", "one", "two", "three", "four", "five"]
    assert _waiting(index) == []


def test_routine_maintenance_publishes_what_still_waits(index):
    index.append({"id": "one"})
    report = index.maintenance_step(cutoff=None)
    assert report["bytes"] >= 0
    assert _lines(index.paths.history) == ["one"] and _waiting(index) == []
