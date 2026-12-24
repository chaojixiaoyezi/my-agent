"""普通只读显示：同一批合成记录迁库前后的数量、年龄与覆盖状态相同。"""
import sqlite3
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts.io import gateway_queue_stats
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import local_status_snapshot


@pytest.fixture
def paths(tmp_path):
    root = tmp_path / "gateway"
    root.mkdir(mode=0o700)
    try:
        yield gateway_paths_from_root(root)
    finally:
        kept_files.close_connections(root, scope="gateway")


def _loose(folder: Path, name: str):
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / name
    path.write_bytes(b"{}")
    return path


def _switch(paths, *names):
    for name in names:
        kept_files.switch_family(paths.root, kept_files.FAMILIES[name])


def _status(paths):
    coverage = {}
    active, archive = local_status_snapshot.read_gateway_status_counts(paths, coverage)
    return active, archive, coverage


def test_cli_counts_file_and_kept_queues_without_counting_chunk_streams(paths):
    files = [_loose(folder, "example.json") for folder in (
        paths.inbox, paths.processing, paths.done, paths.failed, paths.responses,
    )]
    _loose(paths.done, "example.chunks.jsonl")
    before = _status(paths)
    assert before == ({"pending": 1, "processing": 1}, {
        "pending": 1, "processing": 1, "done": 1, "failed": 1, "responses": 1,
    }, {})
    _switch(paths, "gateway_request_pending", "gateway_request_done", "gateway_chunk_done", "gateway_response")
    assert [path.exists() for path in files] == [False, True, False, True, False]
    assert _status(paths) == before
    assert files[1].is_file() and files[3].is_file()


@pytest.mark.parametrize("rows", [2, 3])
def test_cli_queue_budget_is_identical_for_database_only_rows(paths, monkeypatch, rows):
    monkeypatch.setattr(local_status_snapshot, "_STATUS_SCAN_ENTRIES", 2)
    legacy = gateway_paths_from_root(paths.root.parent / "legacy")
    for index in range(rows):
        _loose(legacy.responses, f"item-{index}.json")
    _switch(paths, "gateway_response")
    for index in range(rows):
        kept_files.write(paths.responses / f"item-{index}.json", b"{}")
    assert not paths.responses.exists()
    expected = _status(legacy)
    _, archive, coverage = expected
    if rows == 2:
        assert archive["responses"] == 2 and not coverage
    else:
        assert archive["responses"] is None
        assert coverage["gateway_queues"]["queues"]["responses"]["lower_bound"] == 2
    assert _status(paths) == expected
    assert not paths.responses.exists()


def test_gateway_stats_keep_loose_processing_after_only_pending_switches(paths):
    pending = _loose(paths.inbox, "one.json")
    processing = _loose(paths.processing, "two.json")
    with kept_files.writable_process_scope(False):
        before = gateway_queue_stats(paths)
        assert before.counts() == {"pending": 1, "processing": 1}
        _switch(paths, "gateway_request_pending")
        assert not pending.exists() and processing.is_file()
        after = gateway_queue_stats(paths)
        assert after.counts() == before.counts()
        assert after.oldest_pending_mtime == before.oldest_pending_mtime
        assert after.oldest_processing_mtime == before.oldest_processing_mtime
        assert processing.is_file()


def test_old_gateway_marker_still_selects_database_rows(paths):
    # 只有旧版整库启用标记，没有逐类标记；不接触任何原库。
    path = kept_files.db_path_for_root(paths.root, "gateway")
    with sqlite3.connect(path, autocommit=True) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE kept_files_meta(key TEXT PRIMARY KEY, value TEXT)")
        db.execute("INSERT INTO kept_files_meta VALUES ('enabled', '1')")
        db.execute("CREATE TABLE kept_files(family TEXT, key TEXT, body BLOB, mtime_ns INTEGER, "
                   "revision INTEGER, pending INTEGER, PRIMARY KEY(family,key))")
        db.execute("INSERT INTO kept_files VALUES ('gateway_request_pending','old.json',?,1000000000,1,1)", (b"{}",))
    db.close()
    assert not paths.inbox.exists()
    before = gateway_queue_stats(paths)
    assert before.counts() == {"pending": 1, "processing": 0}
    assert before.oldest_pending_mtime == 1
    active, _, coverage = _status(paths)
    assert active == before.counts() and not coverage
