"""R5-D: a checkpointed, closed WAL database can still prove a settled dispatch tick."""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.gateway_parts import inbox_fairness as ledger
from agent_py_agent.agent.gateway_parts import recovery_pending_index as pending
from agent_py_agent.agent.gateway_parts import request_ready_index as ready
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.io import sqlite_pool, verified_read_cache
from agent_py_agent.agent.user_space import kept_files

KEPT_VIEW = False
_OWNERS = ("local/main", "ou_feishu_syn_cold")


@pytest.fixture(autouse=True)
def _isolate_proofs(monkeypatch):
    # An old file's second-level cache must not hide opens on a missing idle proof.
    monkeypatch.setattr(verified_read_cache, "cache_entry_trustworthy", lambda ns: False)
    monkeypatch.setattr(ledger, "_ledger_return_wait", lambda paths: 5.0)
    # This fixture only ever schedules future probes, never a live PID check.
    monkeypatch.setattr(ledger, "_original_process_is_gone", lambda *a: pytest.fail("unexpected process check"))
    with kept_files.writable_process_scope(False):
        yield


def _ledger_home(root, owner):
    paths = gateway_paths_from_root(root / owner / "gateway")
    paths.inbox.mkdir(mode=0o700, parents=True)
    with ledger._connect(paths, create=True, wait=5.0) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        db.execute("INSERT INTO inbox_reservations VALUES (?,?,?,?,?,?,?,?)",
                   ("synthetic", "ticket", owner, 1, "http", 0, "", time.time() + 3600))
    return paths


def _check_cold(path):
    assert path.is_file()
    assert not any(Path(f"{path}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal"))


def _wait(paths):
    wait = ledger.reconcile_gateway_inbox(paths, limit=16, slice_ms=2000)
    assert wait is not None and wait > 0
    return wait


@pytest.mark.parametrize("owner", _OWNERS)
@pytest.mark.parametrize("transition", ("restart", "idle_retirement"))
def test_settled_cold_ticks_open_no_sqlite_database(tmp_path, owner, transition, monkeypatch):
    paths = _ledger_home(tmp_path, owner)
    index = pending.RecoveryPendingIndex(paths.root)
    kinds = {"receipt": paths.root / "input_receipts", "terminal": paths.terminal}
    for kind, directory in kinds.items():
        directory.mkdir(mode=0o700)
        for _ in range(2):
            index.refresh(kind, directory)
    for _ in range(8):
        if not ready.reconcile_ready_slice(paths.inbox):
            break
    else:
        pytest.fail("ready index did not settle")

    def tick():
        assert _wait(paths) > 1800
        settled = []
        assert not ready.reconcile_ready_slice(paths.inbox, on_settled=settled.append)
        assert settled
        for kind, directory in kinds.items():
            assert index.maintenance_page(kind, directory, after="", limit=16) == ((), 0)

    files = (ledger._ledger(paths), ready._database(paths.inbox), index.path)
    # Hold the young side of the two-second window during the count; test ageing separately.
    monkeypatch.setattr(pending, "cache_entry_trustworthy", lambda ns: False)
    tick()
    if transition == "restart":
        for path in files:
            sqlite_pool.discard_budgeted_writer(path)
        # Simulate process-local state loss without starting a gateway.
        for name in ("_IDLE_PROOFS", "_WRITE_TOKENS", "_DISCOVERY_CONFIRMED"):
            monkeypatch.setattr(pending, name, type(getattr(pending, name))())
        verified_read_cache.clear_verified_read_cache()
        index = pending.RecoveryPendingIndex(paths.root)
    else:
        cutoff = time.monotonic() + sqlite_pool.SQLITE_POOL_IDLE_TIMEOUT_SECONDS + 1
        for path in files:
            assert sqlite_pool.retire_idle_connections(path=path, now=cutoff) == 1
    for path in files:
        _check_cold(path)

    opened = []
    connect = sqlite3.connect

    def count(database, *args, **kwargs):
        opened.append(str(database))
        return connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", count)
    tick()  # Build new proofs via the normal SQLite reads. These are not idle hits.
    for path in files:
        assert any(path.name in target for target in opened)
        _check_cold(path)
    opened.clear()
    for _ in range(5):
        tick()
    assert not opened, [sum(path.name in target for target in opened) for path in files]


@pytest.mark.parametrize("owner", _OWNERS)
def test_independent_commits_change_stamp_and_observed_wait(tmp_path, owner):
    paths = _ledger_home(tmp_path, owner)
    path = ledger._ledger(paths)
    sqlite_pool.discard_budgeted_writer(path)
    _check_cold(path)
    assert _wait(paths) > 1800
    initial = pending.database_files_stamp(path)
    assert initial is not None
    token = pending.projection_write_token(initial[0])
    previous = initial
    for delay in (1200, 600, 300):
        with closing(sqlite3.connect(path)) as writer:
            writer.execute("UPDATE inbox_reservations SET probe_at=? WHERE owner=?", (time.time() + delay, owner))
            writer.commit()
            if delay == 600:  # Observe one commit with the WAL still present.
                assert pending.database_files_stamp(path) not in (None, previous)
                assert delay - 60 < _wait(paths) <= delay
        _check_cold(path)
        current = pending.database_files_stamp(path)
        assert current not in (None, previous)
        assert pending.projection_write_token(initial[0]) is token
        assert delay - 60 < _wait(paths) <= delay
        previous = current


@pytest.mark.parametrize("owner", _OWNERS)
def test_cold_same_metadata_commit_rechecked_at_coarse_window_boundary(tmp_path, owner, monkeypatch):
    paths = _ledger_home(tmp_path, owner)
    path = ledger._ledger(paths)
    sqlite_pool.discard_budgeted_writer(path)
    _check_cold(path)
    observation = verified_read_cache.projection_file_stamp(path)
    assert observation is not None
    # Simulate the same coarse main-file timestamps on both sides of a same-size commit.
    monkeypatch.setattr(verified_read_cache, "projection_file_stamp", lambda db: observation)
    observed_at = max(observation[2][0][7:9]) / 1_000_000_000
    age = 0.0
    monkeypatch.setattr(cache_freshness, "time", type("Clock", (), {"time": lambda: observed_at + age}))
    assert _wait(paths) > 1800
    young = pending.database_files_stamp(path)
    assert young is not None
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("UPDATE inbox_reservations SET probe_at=? WHERE owner=?", (time.time() + 300, owner))
    _check_cold(path)
    age = cache_freshness.CACHE_TRUST_AGE_SECONDS
    assert pending.database_files_stamp(path) != young
    assert 240 < _wait(paths) <= 300


def test_cold_proof_requires_consistent_verified_family(tmp_path, monkeypatch):
    paths = _ledger_home(tmp_path, _OWNERS[0])
    path = ledger._ledger(paths)
    sqlite_pool.discard_budgeted_writer(path)
    _check_cold(path)
    assert _wait(paths) > 1800
    original = verified_read_cache.projection_file_stamp(path)
    assert original is not None
    parent, real, files = original
    assert ledger._ledger_idle_proof(paths) == (None, pytest.approx(time.time() + 3600, abs=60, rel=0))
    monkeypatch.setattr(verified_read_cache, "projection_file_stamp", lambda db: None)
    assert ledger._ledger_idle_proof(paths) is None
    for slot in (2, 3, 4):  # journal, recovery intent, orphan SHM; no filesystem modifications
        changed = (*files[:slot], files[0], *files[slot + 1:])
        monkeypatch.setattr(verified_read_cache, "projection_file_stamp", lambda db: (parent, real, changed))
        assert ledger._ledger_idle_proof(paths) is None
    for changed_parent, location in ((parent, real + b"-other"), ((*parent[:3], 0, parent[4]), real)):
        monkeypatch.setattr(verified_read_cache, "projection_file_stamp", lambda db: (changed_parent, location, files))
        proof = ledger._ledger_idle_proof(paths)
        assert proof is None or proof[0] is not None
