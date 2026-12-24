"""同一批普通调度历史只为派生索引编码一次；正文、定位和分页读回保持一致。"""
import hashlib
import json
from contextlib import closing, nullcontext
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.scheduler import history_index


@pytest.mark.parametrize("deferred", [False, True], ids=["inline", "deferred"])
def test_append_index_encodes_each_history_row_once(tmp_path, monkeypatch, deferred):
    records = [
        {"run_id": "one", "job_id": "daily", "status": "done", "ended_at": 1, "label": "早\n班"},
        {"job_id": "daily", "label": "第二班", "ended_at": 2, "status": "done", "run_id": "two"},
    ]
    lines = [(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n").encode() for row in records]
    path = tmp_path / "scheduler" / "history.jsonl"
    index = history_index.SchedulerHistoryIndex(path, {"id": "fixture"}, lambda raw, terminal: (raw, None))
    encodings = []

    def counted_dumps(value, *, ensure_ascii, sort_keys=False):
        if value is records[0] or value is records[1]:
            encodings.append(value["run_id"])
        return json.dumps(value, ensure_ascii=ensure_ascii, sort_keys=sort_keys)

    monkeypatch.setattr(history_index, "json", SimpleNamespace(dumps=counted_dumps, loads=json.loads))
    with history_index.deferred_history_projections() if deferred else nullcontext():
        index.append(records)

    assert path.read_bytes() == b"".join(lines)
    assert index.read(job_id="daily") == (list(reversed(records)), [])
    assert index.read(run_id="one") == ([records[0]], [])
    with closing(index._connect(read_only=True)) as conn:
        saved = [tuple(row) for row in conn.execute(
            "SELECT run_id,position,payload FROM history_effects ORDER BY position")]
    assert saved == [
        ("one", len(lines[0]), hashlib.sha256(lines[0]).hexdigest()),
        ("two", len(lines[0]) + len(lines[1]), hashlib.sha256(lines[1]).hexdigest()),
    ]
    assert encodings == ["one", "two"]


def test_backfill_uses_existing_line_bytes_and_positions(tmp_path):
    path = tmp_path / "history.jsonl"
    rows = [{"job_id": "daily", "run_id": tag, "ended_at": stamp, "label": "本地"}
            for tag, stamp in (("first", 1), ("next", 2))]
    lines = [(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode() for row in rows]
    path.write_bytes(b"".join(lines))
    index = history_index.SchedulerHistoryIndex(path, {"id": "fixture"}, lambda raw, terminal: (raw, None))
    assert index.backfill()["complete"]
    assert index.read(job_id="daily") == (list(reversed(rows)), [])
    with closing(index._connect(read_only=True)) as conn:
        saved = [tuple(row) for row in conn.execute(
            "SELECT run_id,line_offset,line_length FROM history_rows ORDER BY position")]
    assert saved == [("first", 0, len(lines[0])), ("next", len(lines[0]), len(lines[1]))]
    assert path.read_bytes() == b"".join(lines)
