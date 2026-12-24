"""旧版封存的回执：位置表并进网关库以后，一句话不再去开那个旧库；原文件不动，坏了、变了都照旧能查。"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts import owner_retention as archive
from agent_py_agent.agent.gateway_parts import runtime_file_retention
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli.kept_export import export_gateway
from agent_py_agent.tests.test_gateway_receipt_archive import _settled


def _seal(paths, *names):
    """旧版留下的封存归档：散文件封进段，另有清单和位置库。"""
    with kept_files.writable_process_scope(False):
        payloads = {name: _settled(paths, name, sealed_chunk_replay=True)[0] for name in names}
        report = archive.seal_gateway_receipts_slice(paths, before=100, max_entries=64, max_ms=5000)
    assert report["sealed_requests"] == len(names) and not report["errors"]
    for folder in (paths.terminal, paths.done, paths.failed, paths.responses):
        for left in folder.glob("*"):
            left.unlink()
    # 新版是另一个进程；它起来以后写下的第一条记录
    kept_files.close_connections()
    kept_files.write(paths.done / "first.json", b"{}")
    return payloads


def _sealed_files(paths):
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (paths.root / "archive").glob("receipts-*") if path.suffix in (".jsonl", ".json", ".sqlite3")}


@pytest.fixture
def paths(tmp_path):
    root = tmp_path / "owners/local/main/workspace/runtime/services/gateway"
    root.mkdir(parents=True, mode=0o700)
    return gateway_paths_from_root(root)


@pytest.fixture
def looks(monkeypatch):
    """记下谁又去看、去开旧归档那几个文件。"""
    seen = []
    for name in ("lstat", "stat", "open"):
        original = getattr(os, name)

        def watched(path, *args, original=original, **kwargs):
            if not isinstance(path, int) and "receipts-" in str(path):
                seen.append(str(path))
            return original(path, *args, **kwargs)

        monkeypatch.setattr(os, name, watched)
    return seen


def test_lookups_ask_the_gateway_database_and_leave_the_old_index_alone(paths, looks):
    payloads = _seal(paths, "old-a", "old-b")
    before = _sealed_files(paths)
    assert archive.sealed_receipt_exists(paths, "requests/terminal/old-a.json")
    looks.clear()
    for name, payload in payloads.items():
        assert json.loads(archive.lookup_sealed_receipt(paths, f"requests/terminal/{name}.json")) == payload
    assert {Path(path).name for path in looks} == {"receipts-seg-000000000001.jsonl"}
    looks.clear()
    for number in range(20):
        assert not archive.gateway_terminal_exists(paths, f"new-{number}.json")
    assert looks == []
    assert _sealed_files(paths) == before


def test_an_archive_that_grew_under_the_old_version_is_taken_over_again(paths):
    _seal(paths, "old-a")
    assert archive.sealed_receipt_exists(paths, "requests/terminal/old-a.json")
    export_gateway(paths.root)
    with closing(sqlite3.connect(kept_files.db_path_for_root(paths.root, "gateway"))) as conn:
        assert conn.execute("SELECT COUNT(*) FROM gw_seg_receipts").fetchone() == (0,)
    _seal(paths, "old-c")
    assert archive.sealed_receipt_exists(paths, "requests/terminal/old-a.json")
    assert archive.sealed_receipt_exists(paths, "requests/terminal/old-c.json")
    with kept_files.read_connection(paths.root) as conn:
        assert conn.execute("SELECT COUNT(DISTINCT segment) FROM gw_seg_receipts").fetchone()[0] == 2


def test_a_damaged_old_index_keeps_its_own_diagnosis_and_nothing_else_stops(paths, caplog):
    _seal(paths, "old-a")
    index = paths.root / "archive" / "receipts-index.sqlite3"
    index.write_bytes(b"not a database" * 200)
    with pytest.raises(Exception, match="GATEWAY_ARCHIVE_INDEX_CORRUPT"):
        archive.lookup_sealed_receipt(paths, "requests/terminal/old-a.json")
    assert "GATEWAY_RECEIPT_PLACES_NOT_TAKEN_OVER" in caplog.text
    assert runtime_file_retention.lookup_gateway_terminal_segment(paths, "requests/terminal", "new.json") is None
    # 维护按段文件重建位置库以后，再查就并进来
    with kept_files.writable_process_scope(False):
        archive.seal_gateway_receipts_slice(paths, before=100, max_entries=64, max_ms=5000, rebuild_only=True)
    assert archive.sealed_receipt_exists(paths, "requests/terminal/old-a.json")
    assert runtime_file_retention.receipt_places_in_database(paths)


def test_a_process_that_only_reads_does_not_write_the_places(paths):
    _seal(paths, "old-a")
    kept_files.close_connections(paths.root)
    with kept_files.writable_process_scope(False):
        assert archive.sealed_receipt_exists(paths, "requests/terminal/old-a.json")
        assert not runtime_file_retention.receipt_places_in_database(paths)


@pytest.mark.parametrize("damage", [b"[]", b'{"schema_version": 1, "last_segment": 3}'])
def test_a_damaged_old_manifest_does_not_stop_the_archive_of_the_day(paths, caplog, damage):
    _seal(paths, "old-a")
    (paths.root / "archive" / "receipts-manifest.json").write_bytes(damage)
    assert runtime_file_retention.lookup_gateway_terminal_segment(paths, "requests/terminal", "new.json") is None
    assert "GATEWAY_RECEIPT_PLACES_NOT_TAKEN_OVER" in caplog.text
    assert not runtime_file_retention.receipt_places_in_database(paths)


def test_places_are_copied_again_after_the_old_index_was_rebuilt(paths):
    _seal(paths, "old-a", "old-b")
    index = paths.root / "archive" / "receipts-index.sqlite3"
    with closing(sqlite3.connect(index)) as conn, conn:
        conn.execute("DELETE FROM receipts WHERE path = 'requests/terminal/old-a.json'")  # 中间缺一条，最后一条还在
    assert not archive.sealed_receipt_exists(paths, "requests/terminal/old-a.json")
    assert runtime_file_retention.receipt_places_in_database(paths)
    index.unlink()
    with kept_files.writable_process_scope(False):
        archive.seal_gateway_receipts_slice(paths, before=100, max_entries=64, max_ms=5000, rebuild_only=True)
    assert archive.sealed_receipt_exists(paths, "requests/terminal/old-a.json")
    assert archive.sealed_receipt_exists(paths, "requests/terminal/old-b.json")
