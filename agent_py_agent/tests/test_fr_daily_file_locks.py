"""Ordinary owner writes and daily upkeep, on newly-created local and Feishu homes only."""
from __future__ import annotations

import time
from contextlib import ExitStack, contextmanager
from datetime import UTC, date, datetime, timedelta
from itertools import count
from pathlib import Path
from threading import get_ident

import pytest

from agent_py_agent.agent.memory_archive.models import RawMemoryEvent
from agent_py_agent.agent.memory_archive.storage import append_raw_event
from agent_py_agent.agent.user_space import context_bundle, owner_maintenance
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)

# Passing a later maintenance clock ages these real, freshly written fixture files
# without changing the bytes, OS lock files or writer implementation.
NOW = datetime.now(UTC) + timedelta(hours=2)
TODAY = NOW.date()


@pytest.fixture(autouse=True)
def daily_page_clock(monkeypatch):
    from agent_py_agent.agent.common import bounded_walk, json_io
    from agent_py_agent.agent.io import readonly_sqlite
    from agent_py_agent.agent.user_space import daily_archive_locks as archive

    # 仅在本次页调用内统一绝对截止时间：目录行走、目录库及其 I/O 复核也要和日锁证明使用同一时钟。
    original = archive.settle_daily_archive_locks

    class PageTime:
        def __init__(self, step_ns):
            self.caller = get_ident()
            self.ticks = count(time.monotonic_ns(), step_ns)

        def monotonic(self):
            return next(self.ticks) / 1_000_000_000 if get_ident() == self.caller else time.monotonic()

        def __getattr__(self, name):
            return getattr(time, name)

    class ProofClock:
        step_ns = 10_000

        @contextmanager
        def scope(self):
            clock = PageTime(self.step_ns)
            with monkeypatch.context() as page:
                for module in (archive, bounded_walk, readonly_sqlite, json_io):
                    page.setattr(module, "time", clock)
                yield clock

    proof = ProofClock()

    def run(*args, **kwargs):
        with proof.scope():
            return original(*args, **kwargs)

    monkeypatch.setattr(archive, "settle_daily_archive_locks", run)
    return proof


@pytest.fixture(autouse=True)
def _legacy_disk_bundle_locks():
    from agent_py_agent.agent.user_space import kept_files

    with kept_files.writable_process_scope(False):
        yield


@pytest.fixture(params=["local", "feishu"])
def home(tmp_path, request):
    base = ensure_my_agent_home(tmp_path / "store")
    identity = (OwnerIdentity.local_main() if request.param == "local"
                else OwnerIdentity.provider_user("feishu", "ou_archive_fixture"))
    return home_paths_with_owner(base, ensure_owner_home(base.root, identity))


def _write(home, day, monkeypatch):
    class FixtureDay(date):
        @classmethod
        def today(cls):
            return day

    owner = Path(home.owner_home_dir)
    with monkeypatch.context() as clock:
        clock.setattr(context_bundle, "date", FixtureDay)
        result = context_bundle.build_main_context_bundle(context_bundle.MainContextBundleRequest(
            owner, home, "synthetic note", request_id="sample", created_at=f"{day}T12:00:00Z"))
    raw = append_raw_event(owner, RawMemoryEvent(
        event_id="sample", session_id="sample", created_at=f"{day}T12:00:00Z"))
    body = Path(result.json_path)
    return (body.with_name("latest_context_bundle.json"), body.with_name("latest_context_bundle.md"), raw), body


def _sidecar(path):
    return path.with_name(path.name + ".lock")


def _snapshot(paths):
    return {p: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_mode) for p in paths}


def test_daily_pass_only_retires_settled_day_locks(home, monkeypatch):
    dates = [TODAY - timedelta(days=n) for n in (2, 1, 0)]
    samples = [_write(home, day, monkeypatch) for day in dates]
    bodies = [p for trio, source in samples for p in (*trio, source, source.with_suffix(".md"))]
    before = _snapshot(bodies)
    locks = [[_sidecar(p) for p in trio] for trio, _ in samples]
    assert all(p.is_file() for group in locks for p in group)
    untouched = _snapshot([p for (_, source) in samples for p in (_sidecar(source), _sidecar(source.with_suffix(".md")))]
                          + [*locks[1], *locks[2]])
    assert owner_maintenance.run_owner_retention_if_due(home, now=NOW.timestamp()).ran
    assert [p.name for p in locks[0] if p.exists()] == []
    assert _snapshot(before) == before
    assert _snapshot(untouched) == untouched


def _ports():
    from agent_py_agent.agent.conversation.ledger_gc import THREAD_SETTLE_GRACE_SECONDS
    from agent_py_agent.agent.gateway_parts.io import try_existing_file_transition_at
    from agent_py_agent.agent.io.readonly_sqlite import readonly_sqlite_connection
    from agent_py_agent.agent.user_space.daily_archive_locks import ArchiveLockMaintenance

    return ArchiveLockMaintenance(owner_maintenance.directory_page, try_existing_file_transition_at,
                                 readonly_sqlite_connection, THREAD_SETTLE_GRACE_SECONDS)


def _pages(home, *, now=NOW):
    from agent_py_agent.agent.user_space.daily_archive_locks import settle_daily_archive_locks

    cursor, count = {}, 0
    for _ in range(64):
        receipt = settle_daily_archive_locks(home, cursor, now=now.timestamp(), ports=_ports())
        count += receipt["retired"]
        if not receipt["partial"]:
            return count
        cursor = receipt["cursor"]
    pytest.fail("bounded owner cursor did not finish")


def test_late_raw_append_and_old_artifact_closeout_recreate_only_their_own_sidecars(home, monkeypatch):
    from agent_py_agent.agent.memory_archive.query.archive_io import _read_archive_file
    from agent_py_agent.agent.memory_archive.tool_output_externalizer import (
        ExternalizeToolOutputRequest,
        externalize_tool_output_record,
    )
    from agent_py_agent.agent.user_space.context_bundle_artifacts import (
        MainContextBundleArtifactUpdateRequest,
        update_main_context_bundle_artifacts,
    )

    day = TODAY - timedelta(days=3)
    trio, source = _write(home, day, monkeypatch)
    latest, markdown, raw = trio
    old_bytes = raw.read_bytes()
    original_view = context_bundle.latest_main_context_bundle_path(home)
    assert _pages(home) == 3 and not any(_sidecar(p).exists() for p in trio)
    assert context_bundle.latest_main_context_bundle_path(home) == original_view
    assert [row["id"] for row in _read_archive_file("raw", raw)] == ["sample"]

    assert append_raw_event(home.owner_home_dir, RawMemoryEvent(
        event_id="late", session_id="sample", created_at=f"{day}T12:27:00Z")) == raw
    assert [row["id"] for row in _read_archive_file("raw", raw)] == ["sample", "late"]
    assert raw.read_bytes().startswith(old_bytes) and _sidecar(raw).is_file()
    assert not _sidecar(latest).exists() and not _sidecar(markdown).exists()

    externalize_tool_output_record(ExternalizeToolOutputRequest(
        root=home.owner_home_dir, tool="fixture", call_id="example", output="example content\n" * 128,
        ok=True, min_chars=1, request_id="sample"))
    before_md = _snapshot([markdown])
    update = update_main_context_bundle_artifacts(MainContextBundleArtifactUpdateRequest(
        str(source), home.owner_home_dir, request_id="sample"))
    assert update["status"] == "updated"
    assert latest.read_bytes() == source.read_bytes() and _sidecar(latest).is_file()
    assert not _sidecar(markdown).exists() and _snapshot([markdown]) == before_md
    assert _pages(home, now=NOW + timedelta(hours=2)) == 2


def test_busy_writer_preserves_whole_date_until_next_pass(home, monkeypatch):
    from agent_py_agent.agent.common.json_io import locked_json_path

    trio, _ = _write(home, TODAY - timedelta(days=4), monkeypatch)
    whole = _snapshot([*trio, *map(_sidecar, trio)])
    with locked_json_path(trio[-1]):  # Normal writer serialization; do not block or unlink another member.
        assert _pages(home) == 0 and _snapshot(whole) == whole
    assert _pages(home) == 3


def test_prepare_then_leave_without_unlink_is_idempotent(home, monkeypatch, daily_page_clock):
    from agent_py_agent.agent.user_space.daily_archive_locks import _Day

    day = TODAY - timedelta(days=5)
    trio, _ = _write(home, day, monkeypatch)
    before = _snapshot([*trio, *map(_sidecar, trio)])
    ports = _ports()
    with daily_page_clock.scope() as page_time, ExitStack() as held:
        group = _Day(home.root, home.owner_home_dir.relative_to(home.root).parts, day.isoformat(),
                     int((NOW.timestamp() - ports.grace_seconds) * 1e9), held, page_time.monotonic() + 10, ports)
        group.prepare()  # Ordinary scope exit before the commit, not forced termination or fault injection.
        assert len(group.locks) == 3
    assert _snapshot(before) == before
    assert _pages(home) == 3 and _pages(home) == 0


def test_raw_only_and_empty_names_do_not_materialize_missing_components(home):
    date_dir = home.owner_home_dir / "memory_archive" / "snapshots" / "context_bundles" / "1999-01-01"
    assert _pages(home) == 0 and not date_dir.exists()
    raw = append_raw_event(home.owner_home_dir, RawMemoryEvent(
        event_id="only", session_id="sample", created_at="1999-01-01T09:00:00Z"))
    data = _snapshot([raw])
    assert _pages(home) == 1 and not _sidecar(raw).exists()
    assert _snapshot([raw]) == data and not date_dir.exists()


def test_raw_only_multi_page_stock_finishes_with_one_clean_circuit(home):
    from agent_py_agent.agent.user_space.daily_archive_locks import settle_daily_archive_locks

    raws = []
    for i in range(34):
        day = TODAY - timedelta(days=10 + i)
        raws.append(append_raw_event(home.owner_home_dir, RawMemoryEvent(
            event_id=f"raw-{i}", session_id="sample", created_at=f"{day}T12:00:00Z")))
    original = _snapshot(raws)
    cursor, retired, incomplete = {}, 0, 0
    for _ in range(80):
        page = settle_daily_archive_locks(home, cursor, now=NOW.timestamp(), ports=_ports())
        retired += page["retired"]
        assert page["scanned"] <= 24 and page["retired"] <= 2
        if not page["partial"]:
            break
        cursor = page["cursor"]
        incomplete += 1
    else:
        pytest.fail("raw-only mutation cursor did not complete")
    assert incomplete and retired == len(raws)
    assert all(not _sidecar(p).exists() for p in raws) and _snapshot(raws) == original


def test_public_continuation_honors_new_task_hold_on_the_same_owner(home):
    import json

    from agent_py_agent.agent.common.json_io import write_json_file_atomic

    raws = [append_raw_event(home.owner_home_dir, RawMemoryEvent(
        event_id=f"sample-{i}", session_id="ordinary", created_at=f"{TODAY - timedelta(days=10 + i)}T12:00:00Z"))
        for i in range(8)]
    before = _snapshot(raws)
    now = NOW.timestamp()
    marker = home.owner_data_dir / "maintenance.json"
    assert owner_maintenance.run_owner_retention_if_due(home, now=now).ran
    assert json.loads(marker.read_text())["daily_archive_locks"]["partial"]
    current = sum(_sidecar(p).exists() for p in raws)
    # Ordinary public tick reuses its light continuation rather than starting a new retention plan.
    follow = owner_maintenance.run_owner_retention_if_due(home, now=now + 1)
    assert follow.ran and follow.carried and sum(_sidecar(p).exists() for p in raws) < current
    still_present = {p for p in raws if _sidecar(p).exists()}
    assert still_present
    # An ordinary policy edit invalidates the prior cursor's authority, even though the new
    # hold is task-specific (not the global top-level legal_hold marker).
    policy_file = home.owner_retention_json
    policy = json.loads(policy_file.read_text())
    write_json_file_atomic(policy_file, {**policy, "legal_hold_task_ids": ["ordinary-hold"]})
    assert owner_maintenance.run_owner_retention_if_due(home, now=now + 2).ran
    assert {p for p in raws if _sidecar(p).exists()} == still_present and _snapshot(raws) == before
    assert json.loads(marker.read_text())["daily_archive_locks"]["kept"].get("policy_unverified") == 1


def _telemetry(home, day, monkeypatch):
    import time

    from agent_py_agent.agent.observability import task_call_retention
    from agent_py_agent.agent.observability.task_call_inspector import TaskCallInspector

    stamp = datetime.combine(day, datetime.min.time(), tzinfo=UTC).timestamp() + 43200

    class Clock:
        def time(self):
            return stamp

        def __getattr__(self, name):
            return getattr(time, name)

    with monkeypatch.context() as clock:
        clock.setattr(task_call_retention, "time", Clock())
        inspector = TaskCallInspector(home.owner_home_dir, owner_id=home.owner_id)
        inspector.upsert_task_call({"task_id": f"sample-{day}", "status": "running", "started_at": stamp})
        assert inspector.get_task_call(f"sample-{day}")["status"] == "running"
    directory = home.owner_home_dir / "data"/"telemetry"/"task_calls_segments"
    return next(directory.glob(f"day-{day}-*.jsonl"))


@pytest.mark.parametrize("source", ["raw", "latest", "telemetry", "request"])
def test_last_hour_activity_keeps_all_three_locks(home, monkeypatch, source):
    import os

    day = TODAY - timedelta(days=4)
    trio, request = _write(home, day, monkeypatch)
    selected = (_telemetry(home, day, monkeypatch) if source == "telemetry" else
                {"raw": trio[2], "latest": trio[0], "request": request.parent}.get(source))
    stamp = NOW.timestamp() - 1200
    # Model the recorded last-write time, not the retirement method or its lock implementation.
    os.utime(selected, (stamp, stamp))
    assert _pages(home) == 0 and all(_sidecar(p).is_file() for p in trio)
    assert _pages(home, now=NOW + timedelta(hours=2)) == 3


def test_large_history_uses_native_catalog_and_does_not_change_telemetry(home, monkeypatch):
    day = TODAY - timedelta(days=80)
    trio, _ = _write(home, day, monkeypatch)
    segments = [_telemetry(home, day + timedelta(days=i), monkeypatch) for i in range(70)]
    telemetry = segments[0].parent.parent
    names_before = {p.relative_to(telemetry) for p in telemetry.rglob("*")}
    bodies = _snapshot(segments + [telemetry / ".telemetry.lock", telemetry / "task_calls.sqlite3"])
    assert _pages(home) == 3 and not any(_sidecar(p).exists() for p in trio)
    assert {p.relative_to(telemetry) for p in telemetry.rglob("*")} == names_before
    assert _snapshot(bodies) == bodies


def test_simulated_page_can_still_exhaust_its_original_budget(home, daily_page_clock):
    from agent_py_agent.agent.user_space import daily_archive_locks as archive

    raw = append_raw_event(home.owner_home_dir, RawMemoryEvent(
        event_id="budget", session_id="sample", created_at="1999-01-01T09:00:00Z"))
    lock = _sidecar(raw)
    before = _snapshot([raw, lock])
    daily_page_clock.step_ns = round(archive._PAGE_SECONDS * 1_000_000_000)
    receipt = archive.settle_daily_archive_locks(home, {}, now=NOW.timestamp(), ports=_ports())
    assert receipt["partial"] and receipt["scanned"] == receipt["retired"] == 0
    assert _snapshot(before) == before
    daily_page_clock.step_ns = 10_000
    assert _pages(home) == 1 and not lock.exists() and _snapshot([raw])[raw] == before[raw]
