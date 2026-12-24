"""Progress checkpoints: one date can consume two budgets, never another date's turn."""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import write_private_text_file_atomic
from agent_py_agent.agent.gateway_parts.io import try_existing_file_transition_at
from agent_py_agent.agent.memory_archive.models import RawMemoryEvent
from agent_py_agent.agent.memory_archive.storage import append_raw_event
from agent_py_agent.agent.user_space import daily_archive_locks as archive
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.directory_paging import directory_page


@pytest.mark.skipif(os.name != "posix", reason="pinned archive paging is POSIX-only")
@pytest.mark.parametrize("parts", [("local", "main"), ("providers", "feishu", "users", "sample")])
@pytest.mark.parametrize("source", ["bundle", "audit", "both"])
def test_two_budget_misses_defer_until_fresh_round(tmp_path, monkeypatch, parts, source):
    owner = tmp_path.joinpath("owners", *parts)
    home = SimpleNamespace(root=tmp_path, owner_home_dir=owner, owner_id="/".join(parts))
    bodies = []
    if source != "audit":
        bundle = owner / "memory_archive" / "snapshots" / "context_bundles" / "2001-01-01" / "latest_context_bundle.json"
        bundle.parent.mkdir(parents=True)
        with kept_files.writable_process_scope(False):
            write_private_text_file_atomic(bundle, "{}")
        bodies.append(bundle)
    if source != "bundle":
        bodies.append(append_raw_event(owner, RawMemoryEvent("one", "sample", created_at="2001-01-01T12:00:00Z")))
    slow = bodies[0]
    later = append_raw_event(owner, RawMemoryEvent("two", "sample", created_at="2001-01-02T12:00:00Z"))
    now = max(p.stat().st_mtime for p in (*bodies, later)) + 7200
    os.utime(later, (now, now))  # independent but still recent: a stable verification circuit
    locks = [path.with_name(path.name + ".lock") for path in bodies]
    later_lock = later.with_name(later.name + ".lock")
    original = [p.read_bytes() for p in (*bodies, later)]
    def stored(path):
        info = path.stat()
        return path.read_bytes(), info.st_dev, info.st_ino, info.st_mtime_ns, info.st_mode
    kept_before = {p: stored(p) for p in [*bodies, later, *locks, later_lock]}
    budget_clock = 100.0
    trials, observed = [], set()
    monkeypatch.setattr(archive, "time", SimpleNamespace(monotonic=lambda: budget_clock))

    @contextmanager
    def borrow(fd, path):
        nonlocal budget_clock
        with try_existing_file_transition_at(fd, path) as held:
            if path == slow and held:
                trials.append(tick)
                if len(trials) <= 2:
                    budget_clock += .020
            yield held

    def page(root, parts, cursor, limit, *, deadline, visit):
        # A logical clock charges only the selected operation. Use the genuine native
        # directory entries, their identity/stability checks and persisted page cookies.
        assert budget_clock < deadline
        def observe(fd, name):
            if parts[-1] == "audit" and name == later_lock.name:
                observed.add(name)
            return visit(fd, name)
        return directory_page(root, parts, cursor, limit, visit=observe)

    def no_catalog(*args, **kwargs):
        pytest.fail("no telemetry catalog exists in this fixture")

    ports = archive.ArchiveLockMaintenance(page, borrow, no_catalog, 3600)
    tick = 0
    def round_at(wall):
        nonlocal tick
        cursor, receipts = {}, []
        for _ in range(32):
            tick += 1
            result = archive.settle_daily_archive_locks(home, cursor, now=wall, ports=ports)
            # A worker restart cannot preserve a held lock or an in-memory deletion proof.
            cursor = json.loads(json.dumps(result["cursor"]))
            receipts.append(result)
            if not result["partial"]:
                assert cursor == {}
                return receipts
        pytest.fail("independent work still starved after 32 bounded slices")

    receipts = round_at(now)
    assert len(trials) == 2 and trials[1] == trials[0] + 1
    assert sum(r["kept"].get("proof_budget_deferred", 0) for r in receipts) == 1
    assert observed == {later_lock.name}
    assert sum(r["retired"] for r in receipts) == 0
    assert {p: stored(p) for p in kept_before} == kept_before
    # A later ordinary write changes the decision. Finishing a previously timed-out
    # proof is not permission to use the old answer, even though the cursor survived.
    os.utime(slow, (now, now))
    assert sum(r["retired"] for r in round_at(now)) == 0
    assert all(p.is_file() for p in [*locks, later_lock])
    assert sum(r["retired"] for r in round_at(now + 7200)) == len(locks) + 1
    assert len(trials) > 2 and not any(p.exists() for p in [*locks, later_lock])
    assert [p.read_bytes() for p in (*bodies, later)] == original


@pytest.mark.skipif(os.name != "posix", reason="pinned archive paging is POSIX-only")
@pytest.mark.parametrize("fail_at,reason", [("unlink", "unlink_not_confirmed"),
                                            ("fsync", "unlinked_sync_unconfirmed")])
def test_audit_reports_the_actual_unlink_phase(tmp_path, monkeypatch, fail_at, reason):
    from agent_py_agent.agent.local_storage import cold_segment_engine

    owner = tmp_path / "owners" / "local" / "main"
    home = SimpleNamespace(root=tmp_path, owner_home_dir=owner, owner_id="local/main")
    raw = append_raw_event(owner, RawMemoryEvent("one", "sample", created_at="2001-01-01T12:00:00Z"))
    original = raw.read_bytes()
    lock = raw.with_name(raw.name + ".lock")
    now = lock.stat().st_mtime + 7200
    # Only the generic removal helper's local OS port is altered. These are ordinary
    # private fixture files on the real filesystem, not a simulated crash or recovery.
    class LocalRemoval:
        def __getattr__(self, name):
            return getattr(os, name)

        def unlink(self, name, *, dir_fd):
            if fail_at == "unlink":
                raise OSError("test: unlink did not complete")
            return os.unlink(name, dir_fd=dir_fd)

        def fsync(self, fd):
            raise OSError("test: directory sync did not complete")

    monkeypatch.setattr(cold_segment_engine, "os", LocalRemoval())
    monkeypatch.setattr(archive, "time", SimpleNamespace(monotonic=lambda: 100.0))
    changes = []
    def page(root, parts, cursor, limit, *, deadline, visit):
        def observe(fd, name):
            changed = visit(fd, name)
            if parts[-1] == "audit" and name == lock.name:
                changes.append(changed)
            return changed
        return directory_page(root, parts, cursor, limit, visit=observe)

    ports = archive.ArchiveLockMaintenance(page, try_existing_file_transition_at, None, 3600)
    result = archive.settle_daily_archive_locks(home, {}, now=now, ports=ports)
    assert result["kept"].get(reason) == 1 and result["retired"] == 0
    assert changes == [fail_at == "fsync"] and lock.exists() == (fail_at == "unlink")
    assert raw.read_bytes() == original


@pytest.mark.skipif(os.name != "posix", reason="pinned archive paging is POSIX-only")
@pytest.mark.parametrize("busy_attempts", [1, 2])
def test_ordinary_busy_lock_retries_once_then_releases_the_lane(tmp_path, monkeypatch, busy_attempts):
    owner = tmp_path / "owners" / "local" / "main"
    home = SimpleNamespace(root=tmp_path, owner_home_dir=owner, owner_id="local/main")
    raw = append_raw_event(owner, RawMemoryEvent("one", "sample", created_at="2001-01-01T12:00:00Z"))
    original = raw.read_bytes()
    lock = raw.with_name(raw.name + ".lock")
    now = lock.stat().st_mtime + 7200
    monkeypatch.setattr(archive, "time", SimpleNamespace(monotonic=lambda: 100.0))
    attempts = []
    @contextmanager
    def borrow(fd, path):
        with try_existing_file_transition_at(fd, path) as held:
            attempts.append(path)
            yield held and len(attempts) > busy_attempts

    def page(root, parts, cursor, limit, *, deadline, visit):
        return directory_page(root, parts, cursor, limit, visit=visit)

    ports = archive.ArchiveLockMaintenance(page, borrow, None, 3600)
    cursor = {}
    for tick in range(1, 10):
        result = archive.settle_daily_archive_locks(home, cursor, now=now, ports=ports)
        cursor = result["cursor"]
        if tick == 1:
            assert attempts == [raw] and cursor and lock.exists()
        if not result["partial"]:
            break
    else:
        pytest.fail("a normal busy writer never released the lane")
    assert attempts == [raw, raw] and lock.exists() == (busy_attempts == 2)
    assert raw.read_bytes() == original


@pytest.mark.skipif(os.name != "posix", reason="pinned archive paging is POSIX-only")
def test_dirty_audit_rewind_revisits_deferred_date_only_in_a_new_full_round(tmp_path, monkeypatch):
    owner = tmp_path / "owners" / "local" / "main"
    home = SimpleNamespace(root=tmp_path, owner_home_dir=owner, owner_id="local/main")
    slow, fast = [append_raw_event(owner, RawMemoryEvent(str(i), "sample", created_at=f"2001-01-0{i}T12:00:00Z"))
                  for i in (1, 2)]
    original = [slow.read_bytes(), fast.read_bytes()]
    now = max(p.stat().st_mtime for p in (slow, fast)) + 7200
    clock, round_number, attempts = 100.0, 0, []
    monkeypatch.setattr(archive, "time", SimpleNamespace(monotonic=lambda: clock))

    def page(root, parts, cursor, limit, *, deadline, visit):
        nonlocal round_number
        if parts[-1] == "context_bundles" and not cursor:
            round_number += 1
        return directory_page(root, parts, cursor, limit, visit=visit)

    @contextmanager
    def borrow(fd, path):
        nonlocal clock
        with try_existing_file_transition_at(fd, path) as held:
            if held and path == slow:
                attempts.append(round_number)
                if len(attempts) <= 2:
                    clock += .020
            yield held

    cursor, retired = {}, 0
    ports = archive.ArchiveLockMaintenance(page, borrow, None, 3600)
    for _ in range(32):
        result = archive.settle_daily_archive_locks(home, cursor, now=now, ports=ports)
        cursor = json.loads(json.dumps(result["cursor"]))
        retired += result["retired"]
        if not result["partial"]:
            if retired == 2:
                break
            # Some native enumeration orders encounter the slow date only on
            # the already-clean confirmation lap. Its next ordinary full round
            # then starts from the (empty) completed cursor.
            assert retired == 1 and len(attempts) == 2 and cursor == {}
    else:
        pytest.fail("dirty audit circuit was never confirmed")
    # Removing the independent raw lock dirtied its native directory. A further
    # certification sweep is needed, but it must not grant this day a third try in round 1.
    assert attempts[:2] == [1, 1] and len(attempts) == 3 and attempts[-1] > 1
    assert retired == 2 and [slow.read_bytes(), fast.read_bytes()] == original


@pytest.mark.skipif(os.name != "posix", reason="pinned archive paging is POSIX-only")
@pytest.mark.parametrize("source", ["bundle", "audit"])
def test_unsynced_namespace_change_uses_this_slices_one_group(tmp_path, monkeypatch, source):
    from agent_py_agent.agent.local_storage import cold_segment_engine

    owner = tmp_path / "owners" / "local" / "main"
    home = SimpleNamespace(root=tmp_path, owner_home_dir=owner, owner_id="local/main")
    bodies = []
    for i in (1, 2):
        day = f"2001-01-0{i}"
        if source == "audit":
            body = append_raw_event(owner, RawMemoryEvent(str(i), "sample", created_at=f"{day}T12:00:00Z"))
        else:
            body = owner / "memory_archive" / "snapshots" / "context_bundles" / day / "latest_context_bundle.json"
            body.parent.mkdir(parents=True)
            with kept_files.writable_process_scope(False):
                write_private_text_file_atomic(body, "{}")
        bodies.append(body)
    original = [p.read_bytes() for p in bodies]
    locks = [p.with_name(p.name + ".lock") for p in bodies]
    now = max(p.stat().st_mtime for p in bodies) + 7200
    syncs = []

    class FirstSyncFails:
        def __getattr__(self, name):
            return getattr(os, name)

        def fsync(self, fd):
            syncs.append(fd)
            if len(syncs) == 1:
                raise OSError("test: first directory sync did not complete")
            os.fsync(fd)

    monkeypatch.setattr(cold_segment_engine, "os", FirstSyncFails())
    monkeypatch.setattr(archive, "time", SimpleNamespace(monotonic=lambda: 100.0))
    def page(root, parts, cursor, limit, *, deadline, visit):
        return directory_page(root, parts, cursor, limit, visit=visit)

    ports = archive.ArchiveLockMaintenance(page, try_existing_file_transition_at, None, 3600)
    first = archive.settle_daily_archive_locks(home, {}, now=now, ports=ports)
    assert first["partial"] and first["retired"] == 0 and first["kept"]["unlinked_sync_unconfirmed"] == 1
    assert len(syncs) == 1 and sum(p.exists() for p in locks) == 1
    cursor, retired = first["cursor"], 0
    for _ in range(12):
        result = archive.settle_daily_archive_locks(home, cursor, now=now, ports=ports)
        cursor = result["cursor"]
        retired += result["retired"]
        if not result["partial"]:
            break
    else:
        pytest.fail("the other date did not finish on a later slice")
    assert retired == 1 and len(syncs) == 2 and not any(p.exists() for p in locks)
    assert [p.read_bytes() for p in bodies] == original
