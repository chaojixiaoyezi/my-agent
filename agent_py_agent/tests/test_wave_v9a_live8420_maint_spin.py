"""W9A：两类 owner 的维护入口、预算续扫和空闲收敛回归。"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.local_storage import maintenance as local_events
from agent_py_agent.agent.memory_store import retention_apply
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionReport
from agent_py_agent.agent.memory_store.retention_scan import file_fingerprint
from agent_py_agent.agent.observability import task_call_retention as pack
from agent_py_agent.agent.observability import telemetry_ledger as telemetry
from agent_py_agent.agent.observability.task_call_inspector import (
    TaskCallRecord,
    compact_legacy_task_calls_slice,
)
from agent_py_agent.agent.settings.config import load_config
from agent_py_agent.agent.tooling.process_session_store import process_session_store_root
from agent_py_agent.agent.user_space import directory_paging, kept_files, owner_quota, storage_lanes
from agent_py_agent.agent.user_space import owner_maintenance as owner
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
    validate_lane_receipt,
)

_NOW = 2_000_000_000.0
_CONFIG = SimpleNamespace(
    retention_scan_slice_entries=128,
    retention_scan_slice_bytes=262_144,
    retention_scan_slice_ms=1000,
)


@pytest.fixture(params=["local", "feishu"])
def home(tmp_path, monkeypatch, request):
    base = ensure_my_agent_home(tmp_path)
    identity = (OwnerIdentity.local_main() if request.param == "local"
                else OwnerIdentity.provider_user("feishu", "ou_wave_v9a_owner"))
    paths = home_paths_with_owner(base, ensure_owner_home(base.root, identity))
    policy = json.loads(paths.owner_retention_json.read_text())
    policy["maintenance_interval_seconds"] = 86_400
    paths.owner_retention_json.write_text(json.dumps(policy))
    monkeypatch.setattr(owner, "_owner_pressure_for_root", lambda _root: None)
    monkeypatch.setattr(owner_quota, "owner_quota_reconcile_pending", lambda _root, *, require_ledger=False: False)
    return paths


def _request(home, kind, *, cursor=None, items=128, now=_NOW):
    return StorageLaneRequest(
        kind=kind, home=home, now=now, cursor=cursor or {},
        budget=StorageLaneBudget(items, 262_144, None), legal_hold=False,
        include_global_indexes=False, pressure=None, commit=None, config=_CONFIG,
    )


def _report(home, *, partial=False, scan_cursor=None):
    return MemoryRetentionReport(
        applied=True, actions=(), scan_partial=partial, scan_cursor=scan_cursor or {},
        policy_fingerprint=file_fingerprint(home.owner_retention_json),
    )


def _legacy_source(home):
    source = home.owner_home_dir.joinpath(*pack._LEGACY, "legacy-task.json")
    source.parent.mkdir(parents=True, exist_ok=True)
    record = TaskCallRecord("legacy-task", owner_id=home.owner_id, started_at=_NOW - 60,
                            status="succeeded", status_source="explicit_record")
    source.write_text(json.dumps(record.to_dict()))
    return source


def _storage_tick(home, previous, retention, at=_NOW, *, config=_CONFIG, held_before=None):
    # 保留服务把这几项写进同一份 maintenance.json，附属步骤靠它们认出还是同一轮。
    marker = dict(storage_maintenance=previous, maintenance_partial=True,
                  legal_hold=retention.legal_hold if held_before is None else held_before,
                  last_attempt_at=at, last_daily_cleanup_at=at,
                  retention_policy_fingerprint=file_fingerprint(home.owner_retention_json))
    with locked_json_path(home.owner_data_dir / "maintenance.json"):
        return owner.run_owner_storage_maintenance_slice(
            home, marker if previous else {}, retention,
            now=at, state_locked=True, include_global_indexes=False, config=config,
        )


# 函数用途: 按任务的保全在引用扫描完成前不放行任何删除，只留投影。
def _hold_one_task(home):
    policy = json.loads(home.owner_retention_json.read_text())
    home.owner_retention_json.write_text(json.dumps({**policy, "legal_hold_task_ids": ["held-task"]}))


def test_writing_telemetry_completes_despite_own_source_revision_change(home):
    source = _legacy_source(home)
    revision = telemetry.maintain_tool_call_projection_lane.maintenance_source_revision
    before = revision(home)
    prior = {
        "continuation_pending": True, "retention_deletion_safe": True, "pass_started_at": _NOW,
        "pending_kinds": ["task_call_telemetry"],
        "cursors": {"task_call_telemetry": {"phase": "legacy_pack"}},
    }
    state = prior
    for step in range(6):
        state = _storage_tick(home, state, _report(home), _NOW + step)
        receipt = state["lane_reports"]["task_call_telemetry"]
        assert receipt.get("deferred_reason") != "projection_source_changed"
        if receipt["complete"]:
            break
    assert before != revision(home)
    assert source.is_file()
    assert receipt["complete"] is True
    assert state["cursors"]["task_call_telemetry"]["complete"] is True
    assert "task_call_telemetry" not in state["pending_kinds"]


def test_projection_racing_source_change_still_invalidates_completion(home, monkeypatch):
    _hold_one_task(home)
    ledger = telemetry.ToolTelemetryLedger(home.owner_home_dir, owner_id=home.owner_id)
    ledger.record_tool_call(telemetry.ToolCallRecord(call_id="first", tool_name="read_file", owner_id=home.owner_id))
    resolve = storage_lanes.resolve_storage_lane
    appended = []

    def resolve_with_append(kind, *, projection_only=False):
        lane = resolve(kind, projection_only=projection_only)
        if kind != "task_call_telemetry" or not projection_only:
            return lane

        def advance(request):
            receipt = lane(request)
            if receipt["complete"] and not appended:
                ledger.record_tool_call(
                    telemetry.ToolCallRecord(call_id="racing", tool_name="read_file", owner_id=home.owner_id)
                )
                appended.append(True)
            return receipt

        advance.maintenance_source_revision = lane.maintenance_source_revision
        return advance

    monkeypatch.setattr(storage_lanes, "resolve_storage_lane", resolve_with_append)
    state = {}
    for step in range(16):
        state = _storage_tick(home, state, _report(home, partial=True), _NOW + step)
        if appended:
            break
    assert appended
    assert "task_call_telemetry" in state["pending_kinds"]
    assert "task_call_telemetry" not in state["projection_source_revisions"]
    for step in range(16, 32):
        state = _storage_tick(home, state, _report(home, partial=True), _NOW + step)
        if "task_call_telemetry" in state["projection_source_revisions"]:
            break
    assert "task_call_telemetry" in state["projection_source_revisions"]
    assert {row["call_id"] for row in ledger.query_retained_tool_calls_page()["rows"]} == {"first", "racing"}


def test_legacy_pack_completes_with_grace_and_protected_sources(home):
    source = _legacy_source(home)
    for _ in range(8):
        result = compact_legacy_task_calls_slice(home.owner_home_dir, now=_NOW, max_ms=500)
        if result["complete"]:
            break
    assert result["complete"]
    original = source.read_bytes()
    policy = json.loads(home.owner_retention_json.read_text())
    policy["legal_hold_task_ids"] = ["legacy-task"]
    home.owner_retention_json.write_text(json.dumps(policy))
    at = _NOW + pack.GRACE_SECONDS
    cursor = {"phase": "legacy_pack"}
    protected = 0
    for _ in range(6):
        result = validate_lane_receipt(pack.maintain_task_call_telemetry_lane(
            _request(home, "task_call_telemetry", cursor=cursor, now=at)
        ))
        protected += result["protected"]
        cursor = result["cursor"]
        if result["complete"]:
            break
    assert result["complete"] is result["cursor"]["complete"] is True
    assert protected > 0
    assert source.read_bytes() == original


def test_legacy_pack_does_not_commit_identical_progress(home, monkeypatch):
    _legacy_source(home)
    result = compact_legacy_task_calls_slice(home.owner_home_dir, now=_NOW, max_entries=1, max_ms=500)
    assert result["scanned"] == 1
    index = kept_files.db_path_for_root(home.owner_home_dir, "user")
    with closing(sqlite3.connect(index)) as reader:
        revision = reader.execute("PRAGMA data_version").fetchone()
        saved = json.loads(reader.execute("SELECT value FROM telemetry_progress WHERE key='legacy'").fetchone()[0])
        assert not saved["directory_done"]

        def replay(_owner, parts, cursor, _limit, **_page):
            assert parts == pack._LEGACY and cursor == saved["scan"]
            return [], dict(cursor), False

        monkeypatch.setattr(pack, "directory_page", replay)
        result = validate_lane_receipt(pack.maintain_task_call_telemetry_lane(
            _request(home, "task_call_telemetry", cursor={"phase": "legacy_pack"}, items=1)
        ))
        assert not result["complete"]
        assert reader.execute("PRAGMA data_version").fetchone() == revision
        assert json.loads(
            reader.execute("SELECT value FROM telemetry_progress WHERE key='legacy'").fetchone()[0]
        ) == saved


def _retained_call_ids(ledger):
    cursor, call_ids = "", set()
    for _ in range(16):
        page = ledger.query_retained_tool_calls_page(cursor=cursor)
        assert page["coverage"]["status"] == "complete"
        call_ids.update(row["call_id"] for row in page["rows"])
        cursor = page["next_cursor"]
        if cursor is None:
            return call_ids
    pytest.fail("遥测只读分页未完成")


def test_projection_skips_nonseals_within_budget_and_resumes_after_directory_churn(home):
    ledger = telemetry.ToolTelemetryLedger(home.owner_home_dir, owner_id=home.owner_id)
    ledger.record_tool_call(telemetry.ToolCallRecord(call_id="active", tool_name="read_file", owner_id=home.owner_id))
    directory = home.owner_home_dir.joinpath(*telemetry.PARTS)
    for index in range(11):
        (directory / f"unrelated-{index:02d}").touch()
    sealed = directory / "tool_calls.0000000000000000001.jsonl"
    sealed.write_text(json.dumps(telemetry.ToolCallRecord(
        call_id="sealed", tool_name="read_file", owner_id=home.owner_id,
    ).to_dict()) + "\n")

    request = _request(home, "task_call_telemetry", items=5)
    first = validate_lane_receipt(telemetry.maintain_tool_call_projection_lane(request))
    assert not first["complete"]
    assert first["items"] == 5 and first["deferred_reason"] == "budget_exhausted"
    cursor = first["cursor"]
    for step in range(12):
        if step < 2:
            (directory / "temporary-journal").touch()
            (directory / "temporary-journal").unlink()
            stamp = directory.stat()
            os.utime(directory, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))
        receipt = validate_lane_receipt(telemetry.maintain_tool_call_projection_lane(
            _request(home, "task_call_telemetry", cursor=cursor, items=5, now=_NOW + step + 1)
        ))
        assert receipt["items"] <= 5
        cursor = receipt["cursor"]
        if receipt["complete"]:
            break
    assert receipt["complete"] and sealed.is_file()
    assert _retained_call_ids(ledger) == {"active", "sealed"}


def test_late_seal_before_saved_directory_offset_is_indexed_before_completion(home, monkeypatch):
    ledger = telemetry.ToolTelemetryLedger(home.owner_home_dir, owner_id=home.owner_id)
    ledger.record_tool_call(telemetry.ToolCallRecord(call_id="active", tool_name="read_file", owner_id=home.owner_id))
    directory = home.owner_home_dir.joinpath(*telemetry.PARTS)
    original = directory / "tool_calls.0000000000000000001.jsonl"
    late = directory / "tool_calls.0000000000000000002.jsonl"
    (directory / "unrelated").touch()
    (directory / "tail").touch()

    def publish_seal(path, call_id):
        record = telemetry.ToolCallRecord(call_id=call_id, tool_name="read_file", owner_id=home.owner_id)
        path.write_text(json.dumps(record.to_dict()) + "\n")

    publish_seal(original, "original")
    visited = []

    def directory_page(root, parts, cursor, limit):
        assert root == home.owner_home_dir and parts == telemetry.PARTS and limit == 1
        offset = cursor.get("offset", 0)
        visited.append(offset)
        # 模拟原生目录定位点：新卷排在已有定位点之前，从原位置续扫只看到 tail。
        if offset == 0 and late.exists():
            name, next_offset = late.name, 10
        else:
            entries = {0: ("unrelated", 1), 10: ("unrelated", 1),
                       1: (original.name, 2), 2: ("tail", 3), 3: ("", 3)}
            name, next_offset = entries[offset]
        return [name] if name else [], {"offset": next_offset, "last_scanned": int(bool(name))}, not name

    with monkeypatch.context() as patch:
        patch.setattr(directory_paging, "directory_page", directory_page)
        first = validate_lane_receipt(telemetry.maintain_tool_call_projection_lane(
            _request(home, "task_call_telemetry", items=4)
        ))
        assert not first["complete"]
        assert first["cursor"]["scan"]["offset"] == 2
        assert visited == [0, 1]
        publish_seal(late, "late")
        stamp = directory.stat()
        os.utime(directory, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))

        cursor = first["cursor"]
        for _ in range(12):
            receipt = validate_lane_receipt(telemetry.maintain_tool_call_projection_lane(
                _request(home, "task_call_telemetry", cursor=cursor, items=4)
            ))
            cursor = receipt["cursor"]
            if receipt["complete"]:
                break
        assert receipt["complete"]
        assert visited[:4] == [0, 1, 2, 3]
        assert 10 in visited[4:]
    assert _retained_call_ids(ledger) == {"active", "original", "late"}


def test_discovered_seal_resumes_after_spending_last_entry(home):
    from agent_py_agent.agent.user_space.directory_paging import directory_page

    ledger = telemetry.ToolTelemetryLedger(home.owner_home_dir, owner_id=home.owner_id)
    ledger.record_tool_call(telemetry.ToolCallRecord(call_id="active", tool_name="read_file", owner_id=home.owner_id))
    directory = home.owner_home_dir.joinpath(*telemetry.PARTS)
    sealed = directory / "tool_calls.0000000000000000001.jsonl"
    sealed.write_text(json.dumps(telemetry.ToolCallRecord(
        call_id="sealed", tool_name="read_file", owner_id=home.owner_id,
    ).to_dict()) + "\n")

    cursor = {}
    for _ in range(12):
        receipt = validate_lane_receipt(telemetry.maintain_tool_call_projection_lane(
            _request(home, "task_call_telemetry", cursor=cursor, items=1)
        ))
        cursor = receipt["cursor"]
        if cursor.get("pending_seal") == sealed.name:
            break
    assert cursor.get("pending_seal") == sealed.name
    assert receipt["items"] == 1
    assert not receipt["complete"] and receipt["deferred_reason"] == "budget_exhausted"
    names, _, _ = directory_page(home.owner_home_dir, telemetry.PARTS, cursor.get("scan", {}), 1)
    assert names == [sealed.name]

    resumed = validate_lane_receipt(telemetry.maintain_tool_call_projection_lane(
        _request(home, "task_call_telemetry", cursor=cursor, items=1)
    ))
    assert "pending_seal" not in resumed["cursor"]
    assert resumed["cursor"]["scan"] == cursor["pending_seal_scan"]
    assert _retained_call_ids(ledger) == {"active", "sealed"}


def test_corrupt_legacy_worker_receipt_resumes_before_clearing_progress(home):
    broken = home.owner_home_dir.joinpath(*pack._LEGACY, 'broken.json')
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_bytes(b'{broken')
    errors = []
    for _ in range(64):
        receipt = compact_legacy_task_calls_slice(home.owner_home_dir, now=_NOW, max_entries=128,
                                                  max_ms=75, allow_unlink=False)
        if receipt['errors']:
            assert not receipt['complete']
            errors.extend(error['name'] for error in receipt['errors'])
        if receipt['complete']:
            break
    assert receipt['complete'] and not receipt['pending']
    assert errors == [broken.name]
    assert broken.read_bytes() == b'{broken'


def test_idle_workspaces_are_examined_in_one_clean_cycle(home, monkeypatch):
    stores = [
        LocalStore(home.owner_workspace_dir / "runtime" / "workspaces" / name / "local_store" / "local.db")
        for name in ("first", "second", "third")
    ]
    visited = []
    precheck = local_events._local_events_precheck

    def capture(path, age_before=None):
        visited.append(path)
        return precheck(path, age_before)

    monkeypatch.setattr(local_events, "_local_events_precheck", capture)
    lane = storage_lanes.resolve_storage_lane("local_events")
    receipt = validate_lane_receipt(lane(_request(home, "local_events")))
    assert sorted(visited) == sorted(store.db_path for store in stores)
    assert receipt["complete"] and receipt["cycle_generation"] == 1
    assert receipt["deleted_items"] == receipt["freed_bytes"] == 0
    assert receipt.get("deferred_reason") is None
    assert receipt["skipped"].get("vacuum_deferred", 0) == 0

    visited.clear()
    constrained = validate_lane_receipt(lane(_request(home, "local_events", items=2)))
    assert not constrained["complete"] and constrained["deferred_reason"] == "budget_exhausted"
    for _ in range(8):
        constrained = validate_lane_receipt(lane(
            _request(home, "local_events", cursor=constrained["cursor"], items=2)
        ))
        assert constrained["items"] <= 2
        if constrained["complete"]:
            break
    assert constrained["complete"] and constrained["cycle_generation"] == 1
    assert sorted(visited) == sorted(store.db_path for store in stores)


def test_partial_retention_does_not_walk_ephemeral_dirs(home, monkeypatch):
    roots = (home.owner_tmp_dir, home.owner_cache_dir)
    children = [root / "expired-empty" for root in roots]
    for child in children:
        child.mkdir(parents=True)
        os.utime(child, (_NOW - 7200, _NOW - 7200))
    calls = []
    prune = retention_apply._prune_empty_ephemeral_dirs

    def capture(root, *, now, commit_transition=None, allowed=None):
        calls.append(root)
        return prune(root, now=now, commit_transition=commit_transition, allowed=allowed)

    monkeypatch.setattr(retention_apply, "_prune_empty_ephemeral_dirs", capture)
    candidates = CandidateService(home.owner_memory_candidates_jsonl)
    now = datetime.fromtimestamp(_NOW, timezone.utc)
    for partial in (True, True, False):
        result = retention_apply.execute_retention_plan(home=home, candidates=candidates, now=now,
                                                        plan=_report(home, partial=partial))
        assert not result.errors
        assert calls == ([] if partial else list(roots))
        assert all(child.exists() is partial for child in children)


def test_partial_owner_ticks_run_daily_cleanup_once_and_scan_events_once(home, monkeypatch):
    calls = []
    scans = []

    def retention(home, *, now, config, scan_budget):
        return _report(home, partial=True, scan_cursor={"pins": {"steps": int(now.timestamp() - _NOW) + 1}})

    monkeypatch.setattr(owner, "apply_owner_retention", retention)
    monkeypatch.setattr(owner, "reclaim_owner_orphan_lock_files",
                        lambda home: calls.append(("lock", home.owner_id)))
    monkeypatch.setattr(owner, "_reclaim_text_vector_cache_orphans",
                        lambda home: calls.append(("vector", home.owner_id)) or (0, None))
    monkeypatch.setattr(owner, "_tighten_archive_permissions",
                        lambda home: calls.append(("archive", home.owner_id)) or {})
    monkeypatch.setattr(owner, "_backfill_hung_runs",
                        lambda home, *, now: calls.append(("backfill", home.owner_id)) or {})
    direct = owner._run_owner_event_slice
    resolve = storage_lanes.resolve_storage_lane

    def record_direct(home, *, now, config, cursor):
        scans.append(now)
        return direct(home, now=now, config=config, cursor=cursor)

    def resolve_with_event_observation(kind, *, projection_only=False):
        lane = resolve(kind, projection_only=projection_only)
        if kind != "local_events" or lane is None:
            return lane

        def record_lane(request):
            scans.append(request.now)
            return lane(request)

        return record_lane

    monkeypatch.setattr(owner, "_run_owner_event_slice", record_direct)
    monkeypatch.setattr(storage_lanes, "resolve_storage_lane", resolve_with_event_observation)
    daily_calls = [(key, home.owner_id) for key in ("archive", "backfill", "lock", "vector")]
    for at in (_NOW, _NOW + 6, _NOW + 86_399):
        assert owner.run_owner_retention_if_due(home, now=at, include_global_indexes=False, config=_CONFIG).ran
        assert scans.count(at) <= 1
        assert sorted(calls) == daily_calls
    assert scans.count(_NOW) == 1

    at = _NOW + 86_400
    assert owner.run_owner_retention_if_due(home, now=at, include_global_indexes=False, config=_CONFIG).ran
    assert scans.count(at) <= 1
    assert sorted(calls) == sorted(daily_calls * 2)
    marker = json.loads((home.owner_data_dir / "maintenance.json").read_text())
    assert marker["last_daily_cleanup_at"] == at


def test_legal_hold_skips_completed_projection_until_legacy_packing_is_eligible(home, monkeypatch):
    source = _legacy_source(home)
    ledger = telemetry.ToolTelemetryLedger(home.owner_home_dir, owner_id=home.owner_id)
    ledger.record_tool_call(telemetry.ToolCallRecord(call_id="held", tool_name="read_file", owner_id=home.owner_id))
    index = home.owner_home_dir.joinpath(*pack._PACK_INDEX)
    policy = json.loads(home.owner_retention_json.read_text())
    home.owner_retention_json.write_text(json.dumps({**policy, "legal_hold": True}))
    config_path = home.root / "wave-v9a-agent.yaml"
    config_path.write_text("retention_scan_slice_ms: 1000\nlegacy_segment_unlink_grace_days: 0\n")
    config = load_config(config_path)
    resolve = storage_lanes.resolve_storage_lane

    def resolve_with_unfinished_projection(kind, *, projection_only=False):
        if kind == "thread_index" and projection_only:
            return lambda request: dict(cursor=request.cursor, complete=False, items=0, bytes=0)
        return resolve(kind, projection_only=projection_only)

    unlink_permissions = []
    compact = pack.compact_legacy_task_calls_slice

    def observe_packing(owner_home, *, max_entries, max_ms, period, max_bytes, unlink_grace_seconds, now,
                        allow_unlink, legal_hold_task_ids):
        unlink_permissions.append(allow_unlink)
        return compact(owner_home, max_entries=max_entries, max_ms=max_ms, period=period, max_bytes=max_bytes,
                       unlink_grace_seconds=unlink_grace_seconds, now=now, allow_unlink=allow_unlink,
                       legal_hold_task_ids=legal_hold_task_ids)

    monkeypatch.setattr(storage_lanes, "resolve_storage_lane", resolve_with_unfinished_projection)
    monkeypatch.setattr(pack, "compact_legacy_task_calls_slice", observe_packing)
    held = MemoryRetentionReport(applied=False, legal_hold=True, scan_partial=True, actions=())
    lane = "task_call_telemetry"
    state = {"continuation_pending": True, "retention_deletion_safe": True, "pass_started_at": _NOW,
             "pending_kinds": [lane], "cursors": {lane: {"phase": "legacy_pack"}}}
    for step in range(12):
        at = _NOW + step
        state = _storage_tick(home, state, held, at, config=config)
        if lane in state["projection_source_revisions"]:
            break
    assert lane in state["completed"] and "thread_index" in state["pending_kinds"]
    assert state["projection_source_revisions"][lane]["supported"] is True
    assert _retained_call_ids(ledger) == {"held"}
    assert not unlink_permissions and not pack._has_pack_index(home.owner_home_dir)

    unchanged = _storage_tick(home, state, held, at + 1, config=config)
    assert lane not in unchanged["completed"] and lane not in unchanged["pending_kinds"]
    assert lane not in unchanged["preservation_lanes"]["ran"]
    assert unchanged["cursors"][lane] == state["cursors"][lane]
    assert not unlink_permissions and not pack._has_pack_index(home.owner_home_dir)
    assert unchanged["pass_started_at"] == state["pass_started_at"]

    home.owner_retention_json.write_text(json.dumps({**policy, "legal_hold": False}))
    partial = _report(home, partial=True)
    # 解除保全的当拍就补上原先不许删的通道，仍在同一轮里做完。这条通道按本库事实清理，不等引用扫描。
    resumed = _storage_tick(home, unchanged, partial, at + 2, config=config, held_before=True)
    assert "runtime_history" in resumed["preservation_lanes"]["ran"]
    for step in range(3, 60):
        if resumed["cursors"][lane].get("complete"):
            break
        resumed = _storage_tick(home, resumed, partial, at + step, config=config)
        assert resumed["deletion_enabled"] is False
        assert resumed["pass_started_at"] == state["pass_started_at"]
    assert resumed["cursors"][lane]["complete"] is True
    assert pack._has_pack_index(home.owner_home_dir) and not source.exists()
    with closing(sqlite3.connect(kept_files.db_path_for_root(home.owner_home_dir, "user"))) as reader:
        assert reader.execute("SELECT task_id FROM telemetry_task_calls").fetchall() == [("legacy-task",)]


def test_unchanged_process_projection_is_not_requeued_in_partial_pass(home, monkeypatch):
    _hold_one_task(home)
    root = process_session_store_root(home.owner_home_dir, home.owner_home_dir)
    root.mkdir(parents=True, exist_ok=True)
    resolve = storage_lanes.resolve_storage_lane

    def resolve_with_unfinished_lane(kind, *, projection_only=False):
        if kind == "thread_index":
            return lambda request: dict(cursor=request.cursor, complete=False, items=0, bytes=0)
        return resolve(kind, projection_only=projection_only)

    monkeypatch.setattr(storage_lanes, "resolve_storage_lane", resolve_with_unfinished_lane)
    retention = _report(home, partial=True)
    first = {}
    for step in range(12):
        at = _NOW + step
        first = _storage_tick(home, first, retention, at)
        if "process_sessions" in first["projection_source_revisions"]:
            break
    assert "process_sessions" in first["completed"] and "thread_index" in first["pending_kinds"]
    assert first["projection_source_revisions"]["process_sessions"]["supported"] is True
    second = _storage_tick(home, first, retention, at + 6)
    assert "process_sessions" not in second["completed"]
    assert second["projection_source_revisions"]["process_sessions"] == first["projection_source_revisions"][
        "process_sessions"
    ]
    assert "thread_index" in second["pending_kinds"]
    (root / "new-directory-member").touch()
    changed = _storage_tick(home, second, retention, at + 12)
    assert "process_sessions" in changed["preservation_lanes"]["ran"]


def test_local_events_already_ran_idle_does_not_leave_partial_while_mid_pass_keeps_cursor(home, monkeypatch):
    def noop_lane(request):
        return {"cursor": dict(request.cursor), "complete": True, "items": 0, "bytes": 0}

    monkeypatch.setattr(storage_lanes, "resolve_storage_lane", lambda kind, *, projection_only=False: noop_lane)
    retention = _report(home, partial=False)
    idle = owner.run_owner_storage_maintenance_slice(
        home, {}, retention, now=_NOW, quota_max_ms=1000, quota_max_entries=4096,
        include_global_indexes=False, local_events_already_ran=True, local_events_store_absent=True,
    )
    assert "local_events" not in idle["pending_kinds"]
    assert idle["continuation_pending"] is False

    deferred = owner.run_owner_storage_maintenance_slice(
        home, {}, retention, now=_NOW, quota_max_ms=1000, quota_max_entries=4096,
        include_global_indexes=False, local_events_already_ran=True, local_events_store_absent=False,
    )
    assert "local_events" in deferred["pending_kinds"]
    assert deferred["continuation_pending"] is True

    previous = {
        "storage_maintenance": {
            "continuation_pending": True,
            "retention_deletion_safe": True,
            "pass_started_at": _NOW,
            "pending_kinds": ["local_events"],
            "cursors": {"local_events": {"cycle_generation": 1, "after": "workspace/a/local.db", "phase": "events"}},
        }
    }
    resumed = owner.run_owner_storage_maintenance_slice(
        home, previous, retention, now=_NOW + 60, quota_max_ms=1000, quota_max_entries=4096,
        include_global_indexes=False, local_events_already_ran=True, local_events_store_absent=True,
    )
    assert "local_events" in resumed["pending_kinds"]
    assert resumed["continuation_pending"] is True
    assert resumed["cursors"]["local_events"]["after"] == "workspace/a/local.db"


def test_compact_legacy_slice_makes_first_step_progress_after_slow_pack_db_open(home, monkeypatch):
    _legacy_source(home)
    clock = [1000.0]
    real_pack_db = pack._pack_db

    @contextmanager
    def slow_pack_db(owner_home, *, write=False, timeout=0):
        with real_pack_db(owner_home, write=write, timeout=timeout) as db:
            # 模拟慢盘打开/初始化 SQLite 耗时超过 75ms 预算，首步仍应推进 1 条而非 scanned=0 活锁。
            clock[0] += 0.200
            yield db

    monkeypatch.setattr(pack.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(pack, "_pack_db", slow_pack_db)
    result = pack._compact_legacy_slice(home.owner_home_dir, max_entries=8, max_ms=75, now=_NOW)
    assert result["scanned"] == 1
