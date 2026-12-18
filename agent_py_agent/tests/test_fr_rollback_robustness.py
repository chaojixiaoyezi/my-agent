"""Capacity components on private fixtures. No installation, stop fence, or K0 ticket is simulated."""
from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.io.readonly_sqlite import (
    ProjectionReadUnavailableError,
    wal_coverage_unavailable,
)
from agent_py_agent.agent.io.sqlite_scope import ensure_private_sqlite_birth
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import fr_export
from agent_py_agent.agent.user_space import storage_handoff as batch
from agent_py_agent.cli.storage_export import _capacity_message, _failure_code
from agent_py_agent.tests.test_fr_k7_export_contract import _guards
from agent_py_agent.tests.test_fr_k7_export_contract import sample as sample


@pytest.fixture(params=('local/main', 'providers/feishu/users/rollback-example'))
def owner(tmp_path, request):
    home = tmp_path.resolve() / 'test-home'
    root = home / 'owners' / request.param
    root.mkdir(mode=0o700, parents=True)
    return home, root


def _runtime(root):
    path = root / 'runtime.db'
    ensure_private_sqlite_birth(path)
    RuntimeRepository(path)
    return path


def _busy(db):
    # One ordinary transaction on an isolated DB. No threads, crash, path substitution or injected error.
    conn = sqlite3.connect(db, timeout=0)
    assert conn.execute('PRAGMA journal_mode=delete').fetchone() == ('delete',)
    conn.execute('BEGIN EXCLUSIVE')
    return conn


def test_pre_stop_busy_is_incomplete_and_only_a_new_strict_count_can_clear_it(owner):
    home, root = owner
    path = _runtime(root)
    with closing(_busy(path)):
        estimate = batch.export_capacity_plan((home,), pending=False)
        why, summary = _capacity_message(estimate)
        assert not why and estimate.deferred_owners == 1 and '停服后' in summary
        with pytest.raises((sqlite3.Error, ProjectionReadUnavailableError)) as err:
            batch.stopped_capacity_plan((home,), estimate, pending=False)
        assert batch._transient_capacity_read(err.value)
    complete = batch.stopped_capacity_plan((home,), estimate, pending=False)
    assert complete is not estimate and complete.deferred_owners == 0 and not complete.deferred
    assert not complete.disks and not (root / 'owner_state.sqlite3').exists()


def test_unactivated_runtime_with_unobservable_wal_never_means_no_domains(owner, tmp_path):
    home, root = owner
    seed = tmp_path / 'offline-source'
    seed.mkdir(mode=0o700)
    original = _runtime(seed)
    with closing(sqlite3.connect(original)) as writer:
        assert writer.execute('PRAGMA journal_mode=wal').fetchone() == ('wal',)
        writer.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        writer.execute('PRAGMA wal_autocheckpoint=0')
        writer.execute('CREATE TABLE example_note(value TEXT)')
        writer.commit()
    # Offline copy of two closed, ordinary private files, both born here. SHM is a derived index.
    # Never unlink a live SHM; never copy an installed identity, generation witness or frozen batch.
    for suffix in ('', '-wal'):
        source, dest = seed / ('runtime.db' + suffix), root / ('runtime.db' + suffix)
        with source.open('rb') as stream, dest.open('xb') as out:
            os.fchmod(out.fileno(), 0o600)
            shutil.copyfileobj(stream, out)
    contents = {p: hashlib.sha256(p.read_bytes()).digest() for p in root.iterdir()}
    estimate = batch.export_capacity_plan((home,), pending=False)
    assert estimate.deferred_owners == 1 and not _capacity_message(estimate)[0]
    with pytest.raises((OSError, sqlite3.Error)) as err:
        batch.stopped_capacity_plan((home,), estimate, pending=False)
    assert wal_coverage_unavailable(err.value) and _failure_code(err.value) == "storage_wal_incomplete"
    assert {p: hashlib.sha256(p.read_bytes()).digest() for p in root.iterdir()} == contents
    assert not (root / 'owner_state.sqlite3').exists() and not (root / 'runtime.db-shm').exists()


def test_pre_stop_zero_output_observer_has_no_signoff_and_strict_count_checks_the_files(sample):
    source = sample.source()  # Detached row census, bound to real generated guards; no runtime admission.
    before = _guards(sample.workspace)
    db = sample.workspace.parent / 'local_store' / 'local.db'
    pending, checked = batch.ExportCapacity(), batch.ExportCapacity()
    with closing(_busy(db)):
        fr_export._count_source_capacity(sample.db, source, set(), pending, pre_stop=True)
        assert not pending.fr_plans and not pending.disks
        with pytest.raises(fr_export.Refusal) as err:
            fr_export._count_source_capacity(sample.db, source, set(), checked, pre_stop=False)
        assert err.value.code == 'EXPORT_DOMAIN_K7_MIRROR_MISMATCH' and not checked.fr_plans
        assert _failure_code(err.value) == 'capacity_source_busy'
    fr_export._count_source_capacity(sample.db, source, set(), checked, pre_stop=False)
    assert checked.fr_plans == {(sample.root, fr_export.grant(source.watermark)):
                                fr_export.inventory(source, set(), db=sample.db)[0].plan}
    assert not checked.disks and before == _guards(sample.workspace)


@pytest.mark.parametrize(('code', 'cleanup', 'allowed'), (
    (sqlite3.SQLITE_BUSY_SNAPSHOT, False, True), (sqlite3.SQLITE_LOCKED, False, True),
    (sqlite3.SQLITE_BUSY, True, False), (sqlite3.SQLITE_CORRUPT, False, False),
    (sqlite3.SQLITE_NOTADB, False, False), (sqlite3.SQLITE_IOERR, False, False),
    (sqlite3.SQLITE_ERROR, False, False), (None, False, False),
))
def test_only_native_read_contention_not_text_or_integrity_failures_can_defer(code, cleanup, allowed):
    err = sqlite3.OperationalError('busy')
    if code is not None:
        err.sqlite_errorcode = code
    if cleanup:
        err.sqlite_cleanup_error = OSError()
    assert batch._transient_capacity_read(err) is allowed


def test_generation_or_an_unknown_snapshot_is_not_an_observed_busy_result():
    for reason in ('projection_generation_changed', 'sqlite_read_busy', 'projection_path_unverified'):
        err = ProjectionReadUnavailableError('unconfirmed', reason=reason, retryable=True)
        assert not batch._transient_capacity_read(err)


def test_incomplete_owner_does_not_hide_a_known_shortage_or_double_count(tmp_path):
    root = tmp_path.resolve()
    result = batch.ExportCapacity()
    with result.owner_estimate() as good:
        disk = good.disk_for(root)
        disk.add_file(disk.available_bytes + disk.block)
    before = (result.disks[disk.device].output_files, result.disks[disk.device].output_bytes)
    with pytest.raises(sqlite3.OperationalError), result.owner_estimate() as incomplete:
        incomplete.disk_for(root).add_file(1200)
        raise sqlite3.OperationalError('test incomplete subtotal')
    assert (result.disks[disk.device].output_files, result.disks[disk.device].output_bytes) == before
    result.deferred_owners = 1
    why, summary = _capacity_message(result)
    assert '需要约' in why and '未停服' in why and '已核实部分不足' in summary
    assert '停服后' in summary and not result.fr_plans


def test_an_unactivated_owner_does_not_provide_an_owner_state_recovery_witness(owner):
    from agent_py_agent.agent.user_space import owner_state as state

    _, root = owner
    path = _runtime(root)
    with state._owner(root) as physical:
        with pytest.raises(state.OwnerStateError) as err:
            batch._published_wal_epoch(physical, path)
    assert err.value.code == "OWNER_STATE_EXPORT_INVENTORY_UNCONFIRMED"
    assert not (root / 'owner_state.sqlite3').exists()


def test_missing_stopped_evidence_cannot_even_enter_component_recovery(owner):
    from agent_py_agent.agent.user_space import owner_state as state

    home, root = owner
    path = _runtime(root)
    before = path.stat()
    with pytest.raises(state.OwnerStateError):
        batch.recover_stopped_wal((home,), None, lambda: pytest.fail('missing fence must refuse first'))
    after = path.stat()
    assert (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
    assert not (root / 'owner_state.sqlite3').exists()
