"""验证 SQLite、投影文件与 Curator 事务之间的隔离边界。"""
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.memory_store import curator_commit
from agent_py_agent.agent.memory_store.curator_commit import (
    CuratorBatchCommit,
    CuratorCommitRecoveryError,
)
from agent_py_agent.agent.memory_store.curator_run_log import CuratorRunRecord
from agent_py_agent.agent.memory_store.curator_state import (
    CuratorLeaseRequest,
    CuratorSuccessCommit,
)
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import home_indexes, owner_epoch
from agent_py_agent.tests.test_memory_curator_v2 import (
    _conversation,
    _service,
    _StaticStructuredBackend,
)
from agent_py_agent.tests.test_res_w6_curator_self_heal import _committer


def test_blocked_sqlite_activation_does_not_stop_another_owner(tmp_path, monkeypatch):
    a = RuntimeRepository(tmp_path / "a.sqlite")
    b = RuntimeRepository(tmp_path / "b.sqlite")
    owner_epoch.read_owner_epoch(a)
    started = Event()
    activate = owner_epoch.activate_owner_epoch

    def activate_with_signal(repo, *, minimum=0):
        if repo is a:
            started.set()
        return activate(repo, minimum=minimum)

    monkeypatch.setattr(owner_epoch, "activate_owner_epoch", activate_with_signal)
    with ThreadPoolExecutor(max_workers=2) as pool:
        with a.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            first = pool.submit(owner_epoch.ensure_process_owner_epoch_activated, a)
            assert started.wait(5)
            assert pool.submit(owner_epoch.ensure_process_owner_epoch_activated, b).result(5) == 1
            assert not first.done()
        assert first.result(5) == 1

    assert activate(a) == 2
    captured = owner_epoch.ensure_process_owner_epoch_activated(a)
    assert captured == 1
    with pytest.raises(owner_epoch.StaleOwnerEpoch):
        owner_epoch.require_current(a, captured)


def test_blocked_index_fsync_does_not_stop_another_path(tmp_path, monkeypatch):
    a, b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    entered, release = Event(), Event()
    append = home_indexes.append_private_jsonl_records_unlocked

    def delayed(path, records, *, sort_keys):
        if path == a:
            entered.set()
            assert release.wait(10)
        return append(path, records, sort_keys=sort_keys)

    monkeypatch.setattr(home_indexes, "append_private_jsonl_records_unlocked", delayed)

    def publish(path):
        return home_indexes._append_changed_index_record(path, {"id": "same"}, key_fields=("id",))

    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(publish, a)
        try:
            assert entered.wait(5)
            assert pool.submit(publish, b).result(5)
            second = pool.submit(publish, a)
        finally:
            release.set()
        assert first.result(5)
        assert not second.result(5)
    assert len(a.read_text().splitlines()) == len(b.read_text().splitlines()) == 1


def test_failed_index_append_does_not_publish_fingerprint(tmp_path, monkeypatch):
    path = tmp_path / "index.jsonl"
    append = home_indexes.append_private_jsonl_records_unlocked

    def fail(*_args, **_kwargs):
        raise OSError("injected sync failure")

    monkeypatch.setattr(home_indexes, "append_private_jsonl_records_unlocked", fail)
    with pytest.raises(OSError, match="injected sync failure"):
        home_indexes._append_changed_index_record(path, {"id": "one"}, key_fields=("id",))
    monkeypatch.setattr(home_indexes, "append_private_jsonl_records_unlocked", append)
    assert home_indexes._append_changed_index_record(path, {"id": "one"}, key_fields=("id",))


def _stage_prepared_commit(root):
    committer = _committer(root)
    old = datetime(2020, 1, 1, tzinfo=timezone.utc)
    state, lease = committer.state.acquire(reason="admin", config_revision="test", lease_seconds=60, now=old)
    run_id, lease_id = lease["run_id"], lease["lease_id"]
    request = CuratorBatchCommit(
        run_record=CuratorRunRecord(run_id, lease_id, "succeeded", "admin", "test", "test",
                                    old.isoformat(), old.isoformat()),
        state_commit=CuratorSuccessCommit(
            lease_id=lease_id, run_id=run_id, reason="admin",
            per_thread_cursors=state.per_thread_cursors, last_processed_audit_event_id="event-a",
            processed_messages=0, processed_audit_events=1, candidate_count=0, daily_event_count=0,
            committed_at=old.isoformat(),
        ),
    )
    changes, _, _ = committer._build_changes(request)
    manifest = committer._prepare_transaction(request, changes)
    for path, text in changes.items():
        if path != committer.state.path:
            committer._write_target(path, text)
    return committer, committer.transactions_dir / run_id / "manifest.json", manifest


def test_curator_recovers_referenced_crash_without_waiting_for_other_owner(tmp_path):
    committer_a, manifest_a, prepared_a = _stage_prepared_commit(tmp_path / "a")
    committer_b, manifest_b, _ = _stage_prepared_commit(tmp_path / "b")
    blocked_target = next(Path(row["path"]) for row in prepared_a["targets"]
                          if Path(row["path"]) != committer_a.state.path)
    request = CuratorLeaseRequest("admin", "test", 60)
    with locked_json_path(blocked_target):
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert pool.submit(committer_a.recover_and_acquire, request).result(5) is None
            assert pool.submit(committer_b.recover_and_acquire, request).result(5) is not None
        assert manifest_a.exists()
        assert not manifest_b.exists()
    assert committer_a.recover_and_acquire(request) is not None
    assert not manifest_a.exists()


def test_restart_after_recovery_audit_replays_exactly_one_record(tmp_path, monkeypatch):
    committer, manifest, _ = _stage_prepared_commit(tmp_path / "a")
    request = CuratorLeaseRequest("admin", "test", 60)
    cleanup = curator_commit._cleanup_transaction

    def interrupt_cleanup(_directory):
        raise OSError("injected crash after audit publication")

    monkeypatch.setattr(curator_commit, "_cleanup_transaction", interrupt_cleanup)
    with pytest.raises(CuratorCommitRecoveryError):
        committer.recover_and_acquire(request)
    assert manifest.exists()
    logged = [record for record in committer.run_log.list() if record.status == "recovered_rollback"]
    assert len(logged) == 1

    monkeypatch.setattr(curator_commit, "_cleanup_transaction", cleanup)
    restarted = _committer(tmp_path / "a")
    assert restarted.recover_and_acquire(request) is not None
    assert not manifest.exists()
    assert [record for record in restarted.run_log.list() if record.status == "recovered_rollback"] == logged


def _legacy_transaction(committer, name="orphan"):
    directory = committer.transactions_dir / f"memory-curator-run-{name}"
    directory.mkdir()
    (directory / "manifest.json").write_text("{broken legacy manifest")
    return directory


def test_legacy_backlog_persists_page_before_actions_and_resumes(tmp_path, monkeypatch):
    committer = _committer(tmp_path / "memory")
    old = [_legacy_transaction(committer, f"legacy-{index}") for index in range(7)]
    operator_copy = committer.transactions_dir / "operator.bak"
    operator_copy.write_text("operator bytes")
    monkeypatch.setattr(curator_commit, "_RECOVERY_PAGE_ENTRIES", 2)
    monkeypatch.setattr(curator_commit, "_RECOVERY_SLICE_SECONDS", 5)
    reconcile = curator_commit._reconcile_orphan_directory
    current = datetime(2026, 11, 21, tzinfo=timezone.utc)

    def crash(_committer, _name, _now):
        raise KeyboardInterrupt("crash after publishing page")

    monkeypatch.setattr(curator_commit, "_reconcile_orphan_directory", crash)
    with pytest.raises(KeyboardInterrupt):
        committer.reconcile_transaction_backlog(now=current)
    cursor_path = committer.state.path.parent / "transaction_recovery.json"
    checkpoint = json.loads(cursor_path.read_text())
    assert len(checkpoint["pending"]) == 2 and checkpoint["page"]
    assert all(path.exists() for path in old)

    monkeypatch.setattr(curator_commit, "_reconcile_orphan_directory", reconcile)
    restarted = _committer(committer.memory_root)
    for _ in range(12):
        restarted.reconcile_transaction_backlog(now=current)
        cursor = json.loads(cursor_path.read_text())
        assert len(cursor["pending"]) <= 2
        if cursor["after"] and not cursor["pending"]:
            break
    archived = list((committer.state.path.parent / "transaction_quarantine" / "2026-11-21").glob("*/*/manifest.json"))
    assert len(archived) == len(old)
    assert all(path.read_text() == "{broken legacy manifest" for path in archived)
    assert all(not path.exists() for path in old)
    assert operator_copy.read_text() == "operator bytes"


def test_legacy_conflict_is_deferred_while_disjoint_work_progresses(tmp_path, monkeypatch):
    committer, active_manifest, _ = _stage_prepared_commit(tmp_path / "memory")
    blocked = _legacy_transaction(committer, "blocked")
    healthy = _legacy_transaction(committer, "healthy")
    entered, proceed = Event(), Event()
    reconcile = curator_commit._reconcile_orphan_directory
    monkeypatch.setattr(curator_commit, "_RECOVERY_SLICE_SECONDS", 5)
    current = datetime(2026, 11, 21, tzinfo=timezone.utc)

    def delayed(owner, name, now):
        if name == blocked.name:
            entered.set()
            assert proceed.wait(10)
            raise BlockingIOError("injected conflict")
        return reconcile(owner, name, now)

    monkeypatch.setattr(curator_commit, "_reconcile_orphan_directory", delayed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        maintenance = pool.submit(committer.reconcile_transaction_backlog, now=current)
        try:
            assert entered.wait(5)
            request = CuratorLeaseRequest("admin", "test", 60, current)
            assert committer.recover_and_acquire(request) is not None
            assert not active_manifest.exists()
        finally:
            proceed.set()
        maintenance.result(5)
    assert blocked.exists() and not healthy.exists()
    cursor_path = committer.state.path.parent / "transaction_recovery.json"
    pending = json.loads(cursor_path.read_text())["pending"]
    assert pending == [{"name": blocked.name, "attempts": 1, "after": current.timestamp() + 2}]

    monkeypatch.setattr(curator_commit, "_reconcile_orphan_directory", reconcile)
    restarted = _committer(committer.memory_root)
    restarted.reconcile_transaction_backlog(now=current + timedelta(seconds=1))
    assert blocked.exists()
    restarted.reconcile_transaction_backlog(now=current + timedelta(seconds=2))
    assert not blocked.exists()


def test_bad_current_manifest_does_not_allow_new_lease(tmp_path):
    committer, manifest, _ = _stage_prepared_commit(tmp_path / "memory")
    original = committer.state.load().active_lease
    manifest.write_text("{bad current manifest")

    with pytest.raises(CuratorCommitRecoveryError, match="CURATOR_TRANSACTION_MANIFEST_UNREADABLE"):
        committer.recover_and_acquire(CuratorLeaseRequest("admin", "test", 60))
    assert committer.state.load().active_lease == original
    assert manifest.read_text() == "{bad current manifest"


def test_service_exposes_bad_recovery_record_without_model_call(tmp_path):
    store, _, _ = _conversation(tmp_path)
    backend = _StaticStructuredBackend({})
    service = _service(tmp_path, backend, store)
    _, manifest, _ = _stage_prepared_commit(tmp_path / "memory")
    manifest.write_text("{bad current manifest")

    outcome = service.run(reason="admin")
    assert outcome.failure_code == "CURATOR_COMMIT_RECOVERY_FAILED" and not outcome.run_id
    assert backend.calls == 0
    [warning] = outcome.warnings
    assert "JSONDecodeError" in warning and "inspect_curator_state_and_transaction_then_retry" in warning


def test_startup_uses_paged_recovery_without_materializing_legacy_directory(tmp_path, monkeypatch):
    committer = _committer(tmp_path / "memory")
    orphan = _legacy_transaction(committer)
    store, _, _ = _conversation(tmp_path)
    iterdir = Path.iterdir

    def prevent_full_listing(path):
        if path == committer.transactions_dir:
            pytest.fail("startup must not materialize the transaction directory")
        return iterdir(path)

    monkeypatch.setattr(Path, "iterdir", prevent_full_listing)
    _service(tmp_path, _StaticStructuredBackend({}), store)
    assert not orphan.exists()
