"""候选索引的进度回执与实际持久化续点一致。"""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.memory_store import candidate_ledger, candidate_page_index, candidates
from agent_py_agent.tests.test_r2_store_candidate_paging import _entry_limited_slice, _rows, _write


@pytest.mark.parametrize("legacy", [True, False], ids=["legacy", "v2"])
def test_candidate_progress_tracks_published_checkpoint(tmp_path, monkeypatch, legacy):
    path = tmp_path / "candidates.jsonl"
    service = candidates.CandidateService(path)
    rows = _rows(1024)
    lines = [json.dumps(row.to_record()) + "\n" for row in rows]
    database = candidate_page_index.legacy_projection_path(path)
    if legacy:
        path.write_text("".join(lines), encoding="utf-8")
    else:
        with monkeypatch.context() as old:
            old.setattr(candidate_page_index, "plan_page_index", lambda _rows, root, _changes: root)
            _write(service, rows)

    def checkpoint():
        if legacy:
            source = candidate_page_index.candidate_projection_stamp(path)
            with candidate_page_index._legacy_connection(database) as connection:
                offset, complete = candidate_page_index._legacy_checkpoint(
                    connection, candidate_page_index._source_key(source),
                )
            assert not complete
            return offset
        manifest = candidate_ledger.read_manifest(path)
        return candidate_page_index.page_index_progress(candidate_ledger.CandidateRows(path, manifest))

    def expected_checkpoint(entries):
        return len("".join(lines[:entries]).encode("utf-8")) if legacy else entries

    first = _entry_limited_slice()
    outcome = service.advance_read_index_progress(budget=first)
    assert outcome is candidates.CandidateIndexAdvance.ADVANCED
    assert outcome.advanced and not outcome.ready
    assert checkpoint() == expected_checkpoint(first.max_entries)

    with ThreadPoolExecutor(max_workers=1) as worker, locked_json_path(database):
        result = worker.submit(service.advance_read_index_progress, budget=_entry_limited_slice()).result(timeout=5)
        assert result is candidates.CandidateIndexAdvance.CONTENDED
        assert not result.advanced
    assert checkpoint() == expected_checkpoint(first.max_entries)

    if legacy:
        with closing(sqlite3.connect(database, timeout=0)) as connection:
            connection.execute("BEGIN EXCLUSIVE")
            result = service.advance_read_index_progress(budget=_entry_limited_slice())
            assert result is candidates.CandidateIndexAdvance.CONTENDED
            assert not result.advanced
        assert checkpoint() == expected_checkpoint(first.max_entries)

    reopened = candidates.CandidateService(path)
    second = _entry_limited_slice()
    assert reopened.advance_read_index_progress(budget=second) is candidates.CandidateIndexAdvance.ADVANCED
    assert checkpoint() == expected_checkpoint(first.max_entries + second.max_entries)

    if not legacy:
        return
    page_count = len(rows) // first.max_entries
    for _ in range(2, page_count - 1):
        assert reopened.advance_read_index(budget=_entry_limited_slice()) is False
    assert reopened.advance_read_index(budget=_entry_limited_slice()) is True
    old_generation = candidate_page_index._source_key(candidate_page_index.candidate_projection_stamp(path))
    path.write_text("".join(reversed(lines)), encoding="utf-8")
    for _ in range(page_count):
        assert reopened.advance_read_index_progress(budget=_entry_limited_slice()) is candidates.CandidateIndexAdvance.ADVANCED

    # 当前代已完整。下一片只回收旧代，回执仍须确认持久化了部分推进。
    assert reopened.readonly_page(limit=1).total == len(rows)
    assert reopened.advance_read_index_progress(budget=_entry_limited_slice()) is candidates.CandidateIndexAdvance.ADVANCED
    with candidate_page_index._legacy_connection(database) as connection:
        old_count = connection.execute("SELECT count(*) FROM rows WHERE generation=?", (old_generation,)).fetchone()[0]
    assert old_count == len(rows) - first.max_entries
