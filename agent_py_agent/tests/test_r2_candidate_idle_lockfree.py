"""候选索引的空读免锁、分片预算和旧目录权限修复。"""
import hashlib
import json
import os
import sqlite3
import stat
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.common.global_write_commit import global_write_commit_scope
from agent_py_agent.agent.memory_store import (
    candidate_page_index,
    candidates,
    retention_scan_budget,
)
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.tests.test_r2_store_candidate_paging import _rows, _write


@pytest.mark.parametrize("coordinator", [True, False])
@pytest.mark.parametrize("native", [False, True])
def test_ready_owner_takes_no_candidate_or_build_lock(tmp_path, monkeypatch, coordinator, native):
    home = ensure_my_agent_home(tmp_path / "owner")
    path = home.owner_memory_candidates_jsonl
    with global_write_commit_scope(lambda operation: operation()):
        service = candidates.CandidateService(path, coordinator_io=coordinator)
        if native:
            _write(candidates.CandidateService(path), _rows(3))
        else:
            assert path.stat().st_size == 0

        def unexpected(*args, **kwargs):
            pytest.fail("空闲索引触发了写锁或配额准入")

        monkeypatch.setattr(json_io, "_open_private_lock_descriptor", unexpected)
        monkeypatch.setattr(json_io, "_flock_descriptor", unexpected)
        monkeypatch.setattr(candidates, "_quota_admission", unexpected)
        assert service.advance_read_index()
        assert service.readonly_page(limit=1).total == (3 if native else 0)
        with pytest.raises(KeyError):
            service.readonly_get("absent")
        assert service.stats()["total"] == (3 if native else 0)
        assert not candidate_page_index.legacy_projection_path(path).exists()


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("dimension", ["entries", "bytes", "deadline"])
def test_slice_stops_at_configured_dimension(tmp_path, monkeypatch, native, dimension):
    rows = _rows(4)
    path = tmp_path / "candidates.jsonl"
    service = candidates.CandidateService(path)
    if native:
        with monkeypatch.context() as old:
            old.setattr(candidate_page_index, "plan_page_index", lambda _rows, root, _changes: root)
            _write(service, rows)
        indexed = service._load_unlocked()
        ref = indexed.index.get(indexed.root, "pos/0")
        body_size = indexed.index.get(indexed.root, "row/" + ref)["record"]["byte_length"]
    else:
        lines = [json.dumps(row.to_record()) + "\n" for row in rows]
        path.write_text("".join(lines))
        body_size = len(lines[0].encode())
    options = SimpleNamespace(retention_scan_slice_entries=1 if dimension == "entries" else 10,
                              retention_scan_slice_bytes=body_size + 20 if dimension == "bytes" else 2**20,
                              retention_scan_slice_ms=1000)
    now = [0.0]
    monkeypatch.setattr(retention_scan_budget, "time", SimpleNamespace(monotonic=lambda: now[0]))
    budget = RetentionScanBudget.default(options)
    if dimension == "deadline":
        charge = budget.charge

        def finish_one(**kwargs):
            charge(**kwargs)
            now[0] = budget.deadline

        monkeypatch.setattr(budget, "charge", finish_one)
    assert not service.advance_read_index(budget=budget)
    assert budget.entries == 1
    assert 0 < budget.size <= budget.max_bytes
    with pytest.raises(candidates.CandidateIndexUnavailableError) as pending:
        service.readonly_page(limit=2)
    assert pending.value.error_code == "CANDIDATE_INDEX_WARMING"
    for _ in rows:
        if service.advance_read_index(budget=RetentionScanBudget.default(options)):
            break
    else:
        pytest.fail("有界扫描在剩余条数的拍数内未前进到完整检查点")
    assert service.readonly_page(limit=2).total == len(rows)


@pytest.mark.skipif(os.name != "posix", reason="POSIX 属主和目录模式")
def test_only_writer_repairs_private_parent_and_keeps_checkpoint(tmp_path):
    directory = tmp_path / "memory"
    directory.mkdir(mode=0o700)
    path = directory / "candidates.jsonl"
    path.write_text("".join(json.dumps(row.to_record()) + "\n" for row in _rows(3)))
    path.chmod(0o600)
    original = hashlib.sha256(path.read_bytes()).digest()
    service = candidates.CandidateService(path)
    options = SimpleNamespace(retention_scan_slice_entries=1, retention_scan_slice_ms=10000)
    assert not service.advance_read_index(budget=RetentionScanBudget.default(options))

    directory.chmod(0o755)
    with pytest.raises(candidates.CandidateIndexUnavailableError) as pending:
        service.readonly_page(limit=3)
    assert pending.value.error_code == "CANDIDATE_INDEX_WARMING"
    assert stat.S_IMODE(directory.stat().st_mode) == 0o755
    assert not service.advance_read_index(budget=RetentionScanBudget.default(options))
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert not service.advance_read_index(budget=RetentionScanBudget.default(options))
    assert service.advance_read_index(budget=RetentionScanBudget.default(options))
    assert service.readonly_page(limit=2).total == 3
    assert hashlib.sha256(path.read_bytes()).digest() == original


@pytest.mark.parametrize("code,busy", [(sqlite3.SQLITE_BUSY_RECOVERY, True), (sqlite3.SQLITE_CORRUPT, False)])
def test_projection_retries_only_typed_sqlite_contention(tmp_path, monkeypatch, code, busy):
    service = candidates.CandidateService(tmp_path / "candidates.jsonl")
    service.path.write_text(json.dumps(_rows(1)[0].to_record()) + "\n")

    def unavailable(*args, **kwargs):
        error = sqlite3.OperationalError("synthetic sqlite operation failure")
        error.sqlite_errorcode = code
        raise error

    monkeypatch.setattr(candidates, "advance_legacy_index", unavailable)
    if busy:
        assert not service.advance_read_index()
    else:
        with pytest.raises(candidates.CandidateStoreCorruptError):
            service.advance_read_index()


def test_prior_generation_retires_even_when_every_build_slice_fills(tmp_path):
    path = tmp_path / "candidates.jsonl"
    rows = _rows(3)
    lines = [json.dumps(row.to_record()) + "\n" for row in rows]
    path.write_text("".join(lines))
    service = candidates.CandidateService(path)
    options = SimpleNamespace(retention_scan_slice_entries=1, retention_scan_slice_ms=10000)

    def settle(limit):
        for _ in range(limit):
            budget = RetentionScanBudget.default(options)
            ready = service.advance_read_index(budget=budget)
            assert budget.entries <= 1
            if ready:
                return
        pytest.fail("维护保留了旧代索引而没有完成")

    settle(3)
    path.write_text("".join(reversed(lines)))
    settle(6)
    assert service.readonly_page(limit=3).total == 3
    with candidate_page_index._legacy_connection(candidate_page_index.legacy_projection_path(path)) as db:
        assert db.execute("SELECT COUNT(*) FROM watermark").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM rows").fetchone()[0] == 3


def test_damaged_immutable_node_keeps_oserror_details(tmp_path):
    from agent_py_agent.agent.memory_store import candidate_ledger

    path = tmp_path / "candidates.jsonl"
    service = candidates.CandidateService(path)
    _write(service, _rows(3))
    manifest = candidate_ledger.read_manifest(path)
    leaf = candidate_ledger.candidate_record_path(candidate_ledger.candidate_records_directory(path),
                                                  manifest["root"]["ref"]["ref"])
    original = leaf.read_bytes()
    leaf.write_bytes(b"!" + original[1:])
    with pytest.raises(candidates.CandidateStoreCorruptError) as damaged:
        service.advance_read_index()
    assert type(damaged.value.__cause__) is OSError
    assert damaged.value.__cause__.reason == "immutable_index_corrupt"


def test_readonly_sqlite_is_an_io_refusal_not_a_damaged_source(tmp_path, monkeypatch):
    from contextlib import closing

    path = tmp_path / "candidates.jsonl"
    service = candidates.CandidateService(path)
    path.write_text(json.dumps(_rows(1)[0].to_record()) + "\n")

    def readonly_write(*args, **kwargs):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("CREATE TABLE denied (id INTEGER)")

    monkeypatch.setattr(candidates, "advance_legacy_index", readonly_write)
    with pytest.raises(sqlite3.OperationalError) as denied:
        service.advance_read_index()
    assert denied.value.sqlite_errorcode == sqlite3.SQLITE_READONLY


@pytest.mark.skipif(os.name != "posix" or getattr(os, "geteuid", lambda: 0)() == 0,
                    reason="需要非 root POSIX 文件权限")
def test_unreadable_source_preserves_access_error(tmp_path):
    import errno

    path = tmp_path / "candidates.jsonl"
    service = candidates.CandidateService(path)
    path.write_bytes(b"\n")
    path.chmod(0)
    try:
        with pytest.raises(PermissionError) as unreadable:
            service.advance_read_index()
        assert unreadable.value.errno == errno.EACCES
    finally:
        path.chmod(0o600)


def test_replaced_damaged_manifest_keeps_demand_pending(tmp_path, monkeypatch):
    path = tmp_path / "candidates.jsonl"
    service = candidates.CandidateService(path)
    path.write_text('{"candidate_ledger":"memory-candidates-v2","broken":{} }')
    original = candidates.read_manifest

    def replace_after_failure(source):
        try:
            return original(source)
        except candidates.CandidateStoreCorruptError:
            next_generation = tmp_path / "replacement"
            next_generation.write_bytes(b"")
            next_generation.replace(source)
            raise

    monkeypatch.setattr(candidates, "read_manifest", replace_after_failure)
    assert not service.advance_read_index()
    assert service.advance_read_index()
