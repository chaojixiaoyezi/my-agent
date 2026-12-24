"""Archive maintenance progress and ordinary late writes in a new private fixture."""
from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import write_private_text_file_atomic
from agent_py_agent.agent.gateway_parts.io import try_existing_file_transition_at
from agent_py_agent.agent.memory_archive.models import RawMemoryEvent
from agent_py_agent.agent.memory_archive.storage import append_raw_event
from agent_py_agent.agent.user_space import daily_archive_locks as archive
from agent_py_agent.agent.user_space.directory_paging import directory_page


@pytest.mark.skipif(os.name != "posix", reason="daily sidecar maintenance is POSIX-only")
def test_one_slow_date_does_not_starve_other_archive_dates(tmp_path, monkeypatch):
    from agent_py_agent.agent.user_space import kept_files

    with kept_files.writable_process_scope(False):
        owner = tmp_path / "owners" / "local" / "main"
        home = SimpleNamespace(root=tmp_path, owner_home_dir=owner, owner_id="local/main")
        slow = owner / "memory_archive" / "snapshots" / "context_bundles" / "2001-01-01" / "latest_context_bundle.json"
        slow.parent.mkdir(parents=True)
        write_private_text_file_atomic(slow, "{}")
        other = append_raw_event(owner, RawMemoryEvent("recent-edit", "sample", created_at="2001-01-02T12:00:00Z"))
        now = max(slow.stat().st_mtime, other.stat().st_mtime) + 7200
        os.utime(other, (now, now))  # within grace: the audit record and its sidecar must be kept
        other_lock = other.with_name(other.name + ".lock")
        original = (slow.read_bytes(), other.read_bytes())

        # Charge the cost of one ordinary metadata/lock lookup to the slice clock. There
        # is no sleep, contention, forced error, replaced file or change to the real pager.
        lag = 0.0
        slow_proofs = 0
        later_visited = False
        monkeypatch.setattr(archive, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + lag))

        @contextmanager
        def measured_borrow(fd, path):
            nonlocal lag, slow_proofs
            with try_existing_file_transition_at(fd, path) as acquired:
                if path == slow and acquired:
                    slow_proofs += 1
                    lag += 0.020
                yield acquired

        def measured_page(root, parts, cursor, limit, *, deadline, visit):
            def observe(fd, name):
                nonlocal later_visited
                if parts[-1] == "audit" and name == other_lock.name:
                    later_visited = True
                return visit(fd, name)

            # Native enumeration uses the unmodified clock, so pass an equivalent deadline.
            return directory_page(root, parts, cursor, limit, deadline=deadline - lag, visit=observe)

        def no_catalog(*args, **kwargs):
            pytest.fail("the fixture has no telemetry catalog")

        ports = archive.ArchiveLockMaintenance(measured_page, measured_borrow, no_catalog, 3600)
        cursor = {}
        for _ in range(12):
            page = archive.settle_daily_archive_locks(home, cursor, now=now, ports=ports)
            cursor = page["cursor"]
            if later_visited:
                break
        assert (slow.read_bytes(), other.read_bytes()) == original
        assert other_lock.is_file()
        assert slow_proofs >= 1
        assert later_visited, f"12 slices: {slow_proofs} slow proofs, no visit to the independent audit date"


@pytest.mark.parametrize("parts", [("local", "main"), ("providers", "feishu", "users", "example")])
def test_normal_late_append_keeps_old_archive_bytes_when_sidecar_is_absent(tmp_path, parts):
    owner = tmp_path.joinpath("owners", *parts)
    raw = owner / "audit" / "2001-01-02.jsonl"
    raw.parent.mkdir(parents=True)
    old = RawMemoryEvent("old", "sample", created_at="2001-01-02T12:00:00Z")
    source = (json.dumps(old.to_dict(), sort_keys=True) + "\n").encode()
    raw.write_bytes(source)
    lock = raw.with_name(raw.name + ".lock")
    assert not lock.exists()
    assert append_raw_event(owner, RawMemoryEvent("late", "sample", created_at=old.created_at)) == raw
    stored = raw.read_bytes()
    assert lock.is_file() and lock.stat().st_size == 0
    assert stored.startswith(source) and [json.loads(line)["event_id"] for line in stored.splitlines()] == ["old", "late"]
