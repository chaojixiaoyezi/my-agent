"""候选索引迁移每个 owner 维护片只推进一次，沿原权限与续扫入口。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.global_write_commit import execute_global_write
from agent_py_agent.agent.memory_store.candidates import (
    CandidateService,
    CandidateStoreCorruptError,
)
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home


def _owner(tmp_path):
    home = ensure_my_agent_home(tmp_path / "my-agent")
    path = home.owner_memory_candidates_jsonl
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    return home


@pytest.mark.parametrize("coordinator", [False, True])
def test_owner_storage_slice_advances_index_once_and_carries_partial(tmp_path, monkeypatch, coordinator):
    home = _owner(tmp_path)
    calls, writes = [], []
    ready = iter((False, True))
    in_commit = False

    def commit(operation):
        nonlocal in_commit
        assert not in_commit
        in_commit = True
        try:
            return operation()
        finally:
            in_commit = False

    def advance(service, *, budget):
        assert budget.max_entries == 512 and budget.max_bytes == 100 * 1024**2
        assert not in_commit
        assert service.quota_enforcer.owner_root == home.owner_home_dir.resolve()
        assert service.quota_enforcer.coordinator_io is coordinator
        calls.append((service.path, service.coordinator_io))
        if coordinator:
            execute_global_write(lambda: writes.append(in_commit), require_scope=True)
        return next(ready)

    monkeypatch.setattr(CandidateService, "advance_read_index", advance, raising=False)
    retention = SimpleNamespace(applied=False, legal_hold=False, load_errors=[])
    options = dict(now=200_000, state_locked=not coordinator, coordinator=coordinator,
                   commit_transition=commit if coordinator else None,
                   config=SimpleNamespace(retention_scan_slice_entries=512, retention_scan_slice_bytes=100 * 1024**2,
                                          retention_scan_slice_ms=5000))

    first = owner_maintenance.run_owner_storage_maintenance_slice(home, {}, retention, **options)
    assert calls == [(home.owner_memory_candidates_jsonl, coordinator)]
    assert first["candidate_read_index"]["pending"] is True
    assert first["continuation_pending"] is True
    second = owner_maintenance.run_owner_storage_maintenance_slice(
        home, {"storage_maintenance": first}, retention, **options)
    assert calls == [(home.owner_memory_candidates_jsonl, coordinator)] * 2
    assert second["candidate_read_index"]["pending"] is False
    assert writes == ([True, True] if coordinator else [])


def test_corrupt_candidate_index_reports_domain_failure_without_pinning_scheduler(tmp_path, monkeypatch):
    home = _owner(tmp_path)

    def corrupt(_service, *, budget):
        raise CandidateStoreCorruptError("candidate header unreadable")

    monkeypatch.setattr(CandidateService, "advance_read_index", corrupt, raising=False)
    retention = SimpleNamespace(applied=False, legal_hold=False, load_errors=[])
    state = owner_maintenance.run_owner_storage_maintenance_slice(
        home, {}, retention, now=200_000, state_locked=True)
    report = state["candidate_read_index"]
    assert report["pending"] is False
    assert report["code"] == "CANDIDATE_INDEX_MAINTENANCE_FAILED"
    assert report["error_type"] == "CandidateStoreCorruptError"
    assert "candidate header unreadable" in report["message"]
    assert report["side_effects"] == "projection_only"
    assert report["next_action"]


def test_absent_candidate_ledger_never_starts_migration(tmp_path, monkeypatch):
    home = _owner(tmp_path)
    home.owner_memory_candidates_jsonl.unlink()

    def no_advance(_service, *, budget):
        pytest.fail("absent candidate ledger must not start index migration")

    monkeypatch.setattr(CandidateService, "advance_read_index", no_advance, raising=False)
    retention = SimpleNamespace(applied=False, legal_hold=False, load_errors=[])
    absent = owner_maintenance.run_owner_storage_maintenance_slice(
        home, {}, retention, now=200_000, state_locked=True)
    assert "candidate_read_index" not in absent
