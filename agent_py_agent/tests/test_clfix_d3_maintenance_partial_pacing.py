"""D-3: a partial owner maintenance run that repeats the previous run's progress facts waits for the pressure re-due
interval; a partial that advances, or an old marker without the new keys, still continues on the next tick."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionReport
from agent_py_agent.agent.memory_store.retention_scan import file_fingerprint
from agent_py_agent.agent.user_space import owner_maintenance as maintenance
from agent_py_agent.agent.user_space import owner_quota
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

T0 = 200_000.0
REDUE = maintenance._OWNER_MAINTENANCE_PRESSURE_REDUE_SECONDS


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = ensure_my_agent_home(tmp_path)
    policy = json.loads(home.owner_retention_json.read_text())
    policy["maintenance_interval_seconds"] = 86_400
    home.owner_retention_json.write_text(json.dumps(policy))
    monkeypatch.setattr(maintenance, "_owner_pressure_for_root", lambda _root: None)
    monkeypatch.setattr(owner_quota, "owner_quota_reconcile_pending", lambda *_a, **_k: False)
    return home


@pytest.fixture
def script(monkeypatch):
    """Each full run takes the next (retention scan cursor, storage lane cursor) pair; both stay partial."""
    steps: list[tuple[dict, dict]] = []
    current: dict = {}

    def retention(home, *, now=None, config=None, scan_budget=None):
        current["step"] = steps.pop(0)
        return MemoryRetentionReport(applied=True, actions=(), scan_partial=True, scan_cursor=current["step"][0])

    def storage(home, previous, retention, **_kwargs):
        return {"schema_generation": 1, "partial": True, "continuation_pending": True, "pending_kinds": ["thread_index"],
                "cursors": {"thread_index": {**current["step"][1], "updated_at": _kwargs["now"]}},
                "completed": [], "items": 0, "bytes": 0}

    monkeypatch.setattr(maintenance, "apply_owner_retention", retention)
    monkeypatch.setattr(maintenance, "run_owner_storage_maintenance_slice", storage)
    return steps


def _run(home, now):
    result = maintenance.run_owner_retention_if_due(home, now=now, include_global_indexes=False)
    marker = json.loads((home.owner_data_dir / "maintenance.json").read_text())
    return result, marker


def _due(home, now):
    return maintenance.owner_maintenance_due(home.owner_home_dir, now=now)


def test_repeated_progress_facts_wait_for_the_redue_interval(home, script):
    script.extend([({"pins": {"steps": 128}}, {"offset": 10})] * 2)
    first, marker = _run(home, T0)
    assert first.ran and marker["maintenance_partial"] is True and marker["maintenance_partial_stalled"] is False
    assert _due(home, T0 + 1)
    second, marker = _run(home, T0 + 1)
    assert second.ran and marker["maintenance_partial_stalled"] is True
    assert not _due(home, T0 + 2)
    assert _run(home, T0 + 2)[0].ran is False
    assert not _due(home, T0 + REDUE)
    assert _due(home, T0 + 1 + REDUE)


@pytest.mark.parametrize("advance", ["scan_cursor", "lane_cursor"])
def test_advancing_partial_keeps_continuing_every_tick(home, script, advance):
    script.append(({"pins": {"steps": 128}}, {"offset": 10}))
    script.append(({"pins": {"steps": 256}}, {"offset": 10}) if advance == "scan_cursor"
                  else ({"pins": {"steps": 128}}, {"offset": 20}))
    _run(home, T0)
    _result, marker = _run(home, T0 + 1)
    assert marker["maintenance_partial_stalled"] is False
    assert _due(home, T0 + 2)


def test_stalled_partial_resumes_ticking_once_it_advances(home, script):
    script.extend([({"pins": {"steps": 128}}, {"offset": 10})] * 2 + [({"pins": {"steps": 256}}, {"offset": 10})])
    _run(home, T0)
    _run(home, T0 + 1)
    _result, marker = _run(home, T0 + 1 + REDUE)
    assert marker["maintenance_partial_stalled"] is False
    assert _due(home, T0 + 2 + REDUE)


def test_old_partial_marker_without_progress_keys_stays_due(home, script):
    script.append(({"pins": {"steps": 128}}, {"offset": 10}))
    _run(home, T0)
    path = home.owner_data_dir / "maintenance.json"
    marker = json.loads(path.read_text())
    for key in ("maintenance_partial_progress", "maintenance_partial_stalled"):
        marker.pop(key)
    path.write_text(json.dumps(marker))
    assert _due(home, T0 + 1)


@pytest.fixture(params=["local", "feishu"])
def pin_home(tmp_path, monkeypatch, request):
    from agent_py_agent.agent.user_space.owner_resolver import (
        OwnerIdentity,
        ensure_owner_home,
        home_paths_with_owner,
    )

    base = ensure_my_agent_home(tmp_path)
    identity = (OwnerIdentity.local_main() if request.param == "local"
                else OwnerIdentity.provider_user("feishu", "scoped-owner"))
    home = home_paths_with_owner(base, ensure_owner_home(base.root, identity))
    policy = json.loads(home.owner_retention_json.read_text())
    policy["maintenance_interval_seconds"] = 86_400
    home.owner_retention_json.write_text(json.dumps(policy))
    monkeypatch.setattr(maintenance, "_owner_pressure_for_root", lambda _root: None)
    monkeypatch.setattr(owner_quota, "owner_quota_reconcile_pending", lambda *_args, **_kwargs: False)
    return home


@pytest.fixture
def pin_reports(monkeypatch):
    observations = []
    deletion_gates = []

    def retention(home, *, now=None, config=None, scan_budget=None):
        fingerprint = file_fingerprint(home.owner_retention_json)
        if json.loads(home.owner_retention_json.read_text()).get("legal_hold") is True:
            return MemoryRetentionReport(applied=False, actions=(), legal_hold=True, policy_fingerprint=fingerprint)
        return MemoryRetentionReport(applied=True, actions=(), scan_partial=True, scan_cursor=observations.pop(0),
                                     policy_fingerprint=fingerprint)

    def storage(home, previous, retention, **kwargs):
        deletion_gates.append(maintenance._retention_deletion_safe(retention))
        return {"schema_generation": 1, "partial": False, "continuation_pending": False,
                "pending_kinds": [], "completed": ["local_events"], "items": 0, "bytes": 0}

    monkeypatch.setattr(maintenance, "apply_owner_retention", retention)
    monkeypatch.setattr(maintenance, "run_owner_storage_maintenance_slice", storage)
    return observations, deletion_gates


def _pin_cursor(*, token="build-a", validated=12, attempt=0, stale_source="workspace/threads", stale=True):
    return {"pins:projection": {
        "phase": "hot", "token": token, "stale": 7, "steps": attempt * 128, "slice_bytes": attempt * 4096,
        "pacing": {"generation": token, "validated": validated, "stale_source": stale_source if stale else "",
                   "stale_code": "MEMORY_RETENTION_PIN_SOURCE_CHANGED" if stale else ""},
    }}


def test_carried_owner_debt_waits_without_cursor_progress_then_finishes(pin_home, monkeypatch):
    calls = []
    decision_calls = []
    offsets = iter((128, 256, 256, 384, None))

    def retention(home, **kwargs):
        decision_calls.append(home.owner_id)
        return MemoryRetentionReport(applied=True, actions=(),
                                     policy_fingerprint=file_fingerprint(home.owner_retention_json))

    def storage(home, previous, retention, *, now, **kwargs):
        calls.append(now)
        offset = next(offsets)
        return {"schema_generation": 1, "partial": offset is not None, "continuation_pending": offset is not None,
                "pending_kinds": ["runtime_history"] if offset is not None else [],
                "cursors": {"runtime_history": {"offset": offset}},
                "lane_reports": {"runtime_history": {"oldest_due_age_seconds": now - T0}},
                "completed": ["runtime_history"] if offset is None else [], "items": 0, "bytes": 0}

    monkeypatch.setattr(maintenance, "apply_owner_retention", retention)
    monkeypatch.setattr(maintenance, "run_owner_storage_maintenance_slice", storage)
    first, _ = _run(pin_home, T0)
    advanced, marker = _run(pin_home, T0 + 3)
    assert advanced.carried and not marker["maintenance_partial_stalled"]
    stalled, marker = _run(pin_home, T0 + 6)
    assert stalled.carried and stalled.epoch == first.epoch
    assert marker["maintenance_partial_stalled"]
    assert marker["last_attempt_at"] == T0
    assert not _run(pin_home, T0 + 9)[0].ran
    assert not _run(pin_home, T0 + 6 + REDUE - 1)[0].ran
    advanced, marker = _run(pin_home, T0 + 6 + REDUE)
    assert advanced.carried and not marker["maintenance_partial_stalled"]
    finished, marker = _run(pin_home, T0 + 9 + REDUE)
    assert finished.carried and not marker["maintenance_partial"]
    assert not _run(pin_home, T0 + 12 + REDUE)[0].ran
    assert len(calls) == 5
    assert decision_calls == [pin_home.owner_id]


def test_busy_quota_cannot_bypass_carried_backoff(pin_home, monkeypatch):
    def retention(home, **kwargs):
        return MemoryRetentionReport(applied=True, actions=(),
                                     policy_fingerprint=file_fingerprint(home.owner_retention_json))

    def storage(home, previous, retention, **kwargs):
        return {"schema_generation": 1, "partial": False, "continuation_pending": False,
                "pending_kinds": [], "errors": []}

    attempts = []

    def reconcile(*args, **kwargs):
        attempts.append(True)
        if len(attempts) <= 2:
            return {"complete": False, "deferred_reason": "quota_busy"}
        return {"complete": True, "cursor": {"complete": True}}

    monkeypatch.setattr(maintenance, "apply_owner_retention", retention)
    monkeypatch.setattr(maintenance, "run_owner_storage_maintenance_slice", storage)
    monkeypatch.setattr(maintenance, "_deferred_quota_reconciliation", reconcile)
    first, _ = _run(pin_home, T0)
    assert first.ran and not first.carried
    monkeypatch.setattr(owner_quota, "owner_quota_reconcile_pending", lambda *_a, **_k: len(attempts) < 3)

    assert _run(pin_home, T0 + 3)[0].carried
    retry, state = _run(pin_home, T0 + 6)
    assert retry.carried and state["maintenance_partial_stalled"]
    assert not _run(pin_home, T0 + 9)[0].ran
    assert len(attempts) == 2
    settled, state = _run(pin_home, T0 + 6 + REDUE)
    assert settled.carried and not state["maintenance_partial"]
    assert not _run(pin_home, T0 + 9 + REDUE)[0].ran
    assert len(attempts) == 3


def test_quota_receipt_reports_durable_enumeration_before_items_are_counted(pin_home, monkeypatch):
    offsets = iter((128, 256))

    def quota_page(*args, **kwargs):
        return {"complete": False, "scanned_entries": 0, "used_bytes": 0, "inode_count": 0,
                "cursor": {"scanned": 0, "last_relpath": "",
                           "prep": {"parts": ["workspaces"], "dir_offset": next(offsets), "names": ["hidden-list"]}}}

    monkeypatch.setattr(owner_quota, "reconcile_owner_quota_slice", quota_page)
    first, second = [
        maintenance._deferred_quota_reconciliation(pin_home, state_locked=True, max_entries=128, max_ms=20)
        for _ in range(2)
    ]
    assert first["scanned_entries"] == second["scanned_entries"] == 0
    assert first["progress"]["prep_position"] == {"parts": ["workspaces"], "dir_offset": 128}
    assert second["progress"]["prep_position"]["dir_offset"] == 256


def test_empty_legacy_pack_source_does_not_need_async_worker(pin_home):
    from agent_py_agent.agent.observability.task_call_retention import (
        _LEGACY,
        _PACK_INDEX,
        _SEGMENTS,
    )

    owner = pin_home.owner_home_dir
    legacy = owner.joinpath(*_LEGACY)
    index = owner.joinpath(*_PACK_INDEX)
    assert not maintenance._legacy_task_pack_needed(owner)
    legacy.mkdir(parents=True, exist_ok=True)
    assert not maintenance._legacy_task_pack_needed(owner)

    (legacy / "task.json").touch()
    assert maintenance._legacy_task_pack_needed(owner)
    (legacy / "task.json").unlink()
    segments = owner.joinpath(*_SEGMENTS)
    segments.mkdir()
    assert not maintenance._legacy_task_pack_needed(owner)
    segment = segments / "day-2026-12-04-0000000000000001.jsonl"
    segment.touch()
    assert maintenance._legacy_task_pack_needed(owner)
    segment.unlink()
    sidefile = index.with_name(index.name + "-wal")
    sidefile.touch()
    assert maintenance._legacy_task_pack_needed(owner)
    sidefile.unlink()
    index.touch()
    assert maintenance._legacy_task_pack_needed(owner)


def test_background_idle_retries_unavailable_then_waits_for_next_pass(pin_home, monkeypatch):
    from agent_py_agent.agent.conversation import background_idle_maintenance

    calls = []

    def idle_page(home, config, prior, *, now):
        calls.append(now)
        return {"candidate_page_done": True, "pending": False, "unavailable": int(len(calls) == 1)}

    monkeypatch.setattr(background_idle_maintenance, "maintain_background_idle_page", idle_page)
    monkeypatch.setattr(maintenance, "_deferred_quota_reconciliation",
                        lambda *args, **kwargs: {"complete": False, "deferred_reason": "quota_busy"})
    monkeypatch.setattr(maintenance, "_advance_candidate_read_index", lambda *args, **kwargs: None)
    retention = MemoryRetentionReport(applied=False, actions=(), legal_hold=True)

    def tick(previous, at):
        return maintenance.run_owner_storage_maintenance_slice(
            pin_home, previous, retention, now=at, state_locked=True, include_global_indexes=False,
        )

    unavailable = tick({}, T0)
    assert unavailable["background_agent_idle"]["unavailable"] == 1
    settled = tick({"storage_maintenance": unavailable}, T0 + 3)
    assert settled["background_agent_idle"]["unavailable"] == 0
    skipped = tick({"storage_maintenance": settled}, T0 + 6)
    assert skipped["background_agent_idle"] == settled["background_agent_idle"]
    assert calls == [T0, T0 + 3]
    tick({"storage_maintenance": skipped}, T0 + maintenance._STORAGE_LANE_PASS_MAX_SECONDS)
    assert calls[-1] == T0 + maintenance._STORAGE_LANE_PASS_MAX_SECONDS


def test_stale_pin_backs_off_after_three_repeats_without_consuming_daily_tick(pin_home, pin_reports):
    observations, _ = pin_reports
    observations.extend(_pin_cursor(token=f"build-{turn}", attempt=turn) for turn in range(5))
    times = (T0, T0 + 1, T0 + 1 + REDUE, T0 + 1 + 2 * REDUE)
    for retry, at in enumerate(times):
        result, marker = _run(pin_home, at)
        assert result.ran and marker["retention_pin_pacing"]["retries"] == retry
        assert marker["retention_scan_partial"] and marker["maintenance_partial"]
        assert marker["retention_pin_pacing"]["parked"] is (retry == 3)
    assert not _due(pin_home, times[-1] + REDUE)
    assert not _due(pin_home, times[-1] + 86_399)
    assert _due(pin_home, times[-1] + 86_400)
    _run(pin_home, times[-1] + 86_400)
    assert not observations


@pytest.mark.parametrize("progress", ["validated", "source", "no_invalidation", "another_scan"])
def test_pin_uses_accepted_progress_and_actual_invalidation(pin_home, pin_reports, progress):
    observations, _ = pin_reports
    start = _pin_cursor()
    later = {
        "validated": _pin_cursor(validated=13),
        "source": _pin_cursor(stale_source="workspace/audit"),
        "no_invalidation": _pin_cursor(stale=False),
        "another_scan": {**_pin_cursor(), "snapshot:context_bundles": {"after": "done-2"}},
    }[progress]
    observations.extend([start, _pin_cursor(attempt=1), later])
    _run(pin_home, T0)
    _, repeated = _run(pin_home, T0 + 1)
    assert repeated["retention_pin_pacing"]["retries"] == 1
    at = T0 + 1 + REDUE
    _, marker = _run(pin_home, at)
    pacing = marker.get("retention_pin_pacing")
    if progress == "another_scan":
        assert pacing["pin_only"] is False
    elif progress == "no_invalidation":
        assert pacing is None
    else:
        assert pacing["retries"] == 0
    assert _due(pin_home, at + 1)


@pytest.mark.parametrize("trigger", ["quota", "pressure"])
def test_parked_pins_do_not_reenter_on_independent_work(pin_home, pin_reports, monkeypatch, trigger):

    observations, deletion_gates = pin_reports
    observations.extend([_pin_cursor(), _pin_cursor(attempt=1), _pin_cursor(validated=13)])
    config = SimpleNamespace(owner_maintenance_pin_stall_retry_count=1)
    maintenance.run_owner_retention_if_due(pin_home, now=T0, include_global_indexes=False, config=config)
    maintenance.run_owner_retention_if_due(pin_home, now=T0 + 1, include_global_indexes=False, config=config)
    path = pin_home.owner_data_dir / "maintenance.json"
    marker = json.loads(path.read_text())
    assert marker["retention_pin_pacing"]["parked"] is True
    if trigger == "quota":
        marker["storage_maintenance"].update(continuation_pending=True, pending_kinds=["local_events"])
        path.write_text(json.dumps(marker))
        monkeypatch.setattr(owner_quota, "owner_quota_reconcile_pending", lambda *_args, **_kwargs: True)
    else:
        monkeypatch.setattr(maintenance, "_owner_pressure_for_root", lambda _root: {"level": "high"})
    at = T0 + 1 + REDUE
    result, marker = _run(pin_home, at)
    assert result.carried is True
    assert len(observations) == 1
    assert marker["last_attempt_at"] == T0 + 1
    assert marker["retention_scan_partial"] is True and marker["maintenance_partial"] is True
    assert deletion_gates == [False, False, False]
    if trigger == "pressure":
        assert not _due(pin_home, at + 1)


@pytest.mark.parametrize("node_status", ["complete", "partial", "cleanup"])
def test_candidate_checkpoint_never_reopens_pin_but_unresolved_remains_due(pin_home, pin_reports, node_status):
    observations, _ = pin_reports
    observations.extend({
        **_pin_cursor(token=f"build-{turn}", attempt=turn),
        "candidate:immutable_nodes": {"status": node_status, "migrated": 17355, "removed": 2},
    } for turn in range(2))
    config = SimpleNamespace(owner_maintenance_pin_stall_retry_count=1)
    maintenance.run_owner_retention_if_due(pin_home, now=T0, include_global_indexes=False, config=config)
    maintenance.run_owner_retention_if_due(pin_home, now=T0 + 1, include_global_indexes=False, config=config)
    marker = json.loads((pin_home.owner_data_dir / "maintenance.json").read_text())
    assert marker["retention_pin_pacing"]["pin_only"] is True
    assert marker["retention_pin_pacing"]["candidate_pending"] is (node_status != "complete")
    assert _due(pin_home, T0 + 1 + REDUE) is (node_status != "complete")


def test_policy_change_cancels_held_pin_before_carrying_quota_work(pin_home, pin_reports, monkeypatch):
    observations, deletion_gates = pin_reports
    observations.extend([_pin_cursor(), _pin_cursor(attempt=1)])
    config = SimpleNamespace(owner_maintenance_pin_stall_retry_count=1)
    maintenance.run_owner_retention_if_due(pin_home, now=T0, include_global_indexes=False, config=config)
    maintenance.run_owner_retention_if_due(pin_home, now=T0 + 1, include_global_indexes=False, config=config)
    assert not _due(pin_home, T0 + 2)

    policy = json.loads(pin_home.owner_retention_json.read_text())
    policy["legal_hold"] = True
    pin_home.owner_retention_json.write_text(json.dumps(policy))
    assert _due(pin_home, T0 + 2)
    monkeypatch.setattr(owner_quota, "owner_quota_reconcile_pending", lambda *_args, **_kwargs: True)
    result, marker = _run(pin_home, T0 + 2)
    assert not result.carried and result.apply_outcome == "legal_hold"
    assert marker["legal_hold"] is True and not marker["retention_scan_partial"]
    assert "retention_pin_pacing" not in marker
    assert deletion_gates == [False, False, False]



def test_validated_watermark_includes_discovery_progress_with_only_one_stale_source(pin_home, pin_reports):
    observations, _ = pin_reports
    for step in range(5):
        cursor = _pin_cursor(attempt=step)
        cursor["pins:projection"]["pacing"]["progress"] = 10 + step
        observations.append(cursor)
    for step in range(5):
        result, marker = _run(pin_home, T0 + step)
        assert result.ran and marker["retention_pin_pacing"]["retries"] == 0
        assert _due(pin_home, T0 + step + 1)


def test_parked_pin_lets_candidate_pages_advance_durable_cursor(pin_home, pin_reports, monkeypatch):
    from agent_py_agent.agent.memory_store import retention, retention_scan_budget

    observations, _ = pin_reports
    candidate_key = "candidate:immutable_nodes"
    cursor = {**_pin_cursor(), candidate_key: {"status": "partial", "migrated": 17_355, "removed": 0}}
    observations.extend([cursor, cursor])
    pages = []

    def advance_candidate(home, *, now, config, scan_cursor):
        page = len(pages) + 1
        pages.append(scan_cursor)
        return ({**scan_cursor, candidate_key: {
            "status": "partial" if page < 2 else "complete", "migrated": 17_355 + page, "removed": 0,
        }}, page < 2, ())

    monkeypatch.setattr(retention, "advance_candidate_node_maintenance", advance_candidate)
    retention_scan_budget.save_scan_cursor(pin_home, cursor)
    config = SimpleNamespace(owner_maintenance_pin_stall_retry_count=1)
    maintenance.run_owner_retention_if_due(pin_home, now=T0, include_global_indexes=False, config=config)
    maintenance.run_owner_retention_if_due(pin_home, now=T0 + 1, include_global_indexes=False, config=config)
    for turn in range(2):
        result, marker = _run(pin_home, T0 + 2 + turn)
        assert result.carried and marker["retention_scan_partial"]
        assert marker["retention_pin_pacing"]["parked"]
    assert not observations and len(pages) == 2
    saved = retention_scan_budget.load_scan_cursor(pin_home)
    assert saved[candidate_key] == {"status": "complete", "migrated": 17357, "removed": 0}
    assert saved["pins:projection"] == cursor["pins:projection"]
    assert not marker["retention_pin_pacing"]["candidate_pending"]


@pytest.mark.parametrize(("phase", "checkpoint", "held"), [
    ("build", {"conversation:workspace": {"after": "thread-1"}}, True),
    ("verify", {"snapshot:context_bundles": {"after": "bundle-1"}}, True),
    ("discovery", {"conversation:workspace": {"after": "thread-1"}}, False),
    ("hot", {"snapshot:context_bundles": {"after": "bundle-1"}}, False),
    ("future", {"snapshot:context_bundles": {"after": "bundle-1"}}, False),
    ("verify", {"future:independent": {"after": "entry-1"}}, False),
])
def test_pin_stall_holds_inherited_discovery_only_before_publication(pin_home, pin_reports, phase, checkpoint, held):
    observations, _ = pin_reports
    for attempt in range(2):
        cursor = _pin_cursor(attempt=attempt)
        cursor["pins:projection"]["phase"] = phase
        observations.append({**cursor, **checkpoint})
    config = SimpleNamespace(owner_maintenance_pin_stall_retry_count=1)
    for at in (T0, T0 + 1):
        assert maintenance.run_owner_retention_if_due(pin_home, now=at, include_global_indexes=False,
                                                      config=config).ran

    marker = json.loads((pin_home.owner_data_dir / "maintenance.json").read_text())
    assert marker["retention_scan_partial"] and marker["maintenance_partial"]
    assert marker["retention_pin_pacing"]["pin_only"] is held
    assert _due(pin_home, T0 + 1 + REDUE) is not held
    assert _due(pin_home, T0 + 1 + 86_400)
