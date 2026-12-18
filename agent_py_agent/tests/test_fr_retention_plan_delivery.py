"""A real revision is observable to a cursor without consuming an action caller's whole visit."""
from __future__ import annotations

import os
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import write_private_json_file_atomic
from agent_py_agent.agent.memory_store import retention_scan as scan
from agent_py_agent.agent.memory_store.candidate_models import CandidateObservation, MemoryScope
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.memory_store.retention import MemoryRetentionService
from agent_py_agent.agent.memory_store.retention_scan_budget import (
    RetentionScanBudget,
    save_scan_cursor,
)
from agent_py_agent.agent.user_space.home_layout_v2 import owner_retention_view
from agent_py_agent.agent.user_space.owner_policy_seed_payloads import default_retention_payload


@pytest.fixture(params=["local/main", "providers/feishu/users/ordinary"])
def changed_owner(tmp_path, request):
    root = tmp_path / "owners" / request.param
    home = owner_retention_view(root)
    write_private_json_file_atomic(home.owner_retention_json, default_retention_payload())
    old_cache = home.owner_cache_dir / "ordinary"
    old_cache.parent.mkdir(parents=True)
    old_cache.write_text("synthetic cache")
    os.utime(old_cache, (1, 1))
    config = SimpleNamespace(retention_scan_slice_entries=2048, retention_scan_slice_bytes=2 << 20,
                             retention_scan_slice_ms=5000)
    candidates = CandidateService(home.owner_memory_candidates_jsonl)
    service = MemoryRetentionService(home_paths=home, candidates=candidates, config=config)
    now = datetime.now(timezone.utc)

    def observe(label):
        candidates.observe(CandidateObservation(candidate_type="long_term_fact", content=label, subject_key=label,
            scope=MemoryScope("personal", "personal"), origin="model_inferred",
            source_artifact_refs=({"path": f"assets/{label}.txt"},)))

    try:
        # Seed the normal cursor directory before discovery; creating it mid-scan rightly restarts the root.
        save_scan_cursor(home, {})
        observe("first")
        cursor = {}
        for _ in range(128):
            budget = RetentionScanBudget(1, 2 << 20, float("inf"))
            first = scan.build_retention_plan(home=home, candidates=candidates, now=now, config=config,
                                              scan_budget=budget, scan_cursor=cursor)
            assert budget.entries <= 1 and not first.errors and not first.actions
            cursor = first.scan_cursor
            snapshot = scan._PIN_BUILDS.get(root)
            if snapshot is not None and home.owner_memory_candidates_jsonl in snapshot.sources:
                break
        else:
            pytest.fail("initial source did not enter the in-progress view")
        observe("second")
        yield home, service, now, old_cache, cursor
    finally:
        with scan._PIN_BUILDS_LOCK:
            snapshots = {cache.pop(root, None) for cache in
                         (scan._PIN_BUILDS, scan._PARKED_PIN_BUILDS, scan._CURRENT_PIN_BUILDS)}
            scan._EXECUTION_PLANS.pop(root, None)
        for snapshot in snapshots - {None}:
            snapshot.close()


@pytest.mark.parametrize("mode", ["plan", "apply", "raw_plan", "cursor"])
def test_changed_unit_delivers_the_requested_kind_of_result(changed_owner, mode):
    home, service, now, cache, cursor = changed_owner
    source = dict(home=home, candidates=service.candidates, config=service.config, now=now)
    if mode == "cursor":
        budget = RetentionScanBudget(2048, 2 << 20, float("inf"))
        paused = scan.build_retention_plan(**source, scan_budget=budget, scan_cursor=cursor)
        progress = paused.scan_cursor[scan._PIN_CURSOR_KEY]
        assert paused.scan_partial and not paused.actions and not paused.errors
        assert (progress["token"], progress["changed"], progress["stale"]) == (
            cursor[scan._PIN_CURSOR_KEY]["token"], "candidates", 1)
        # Switching to an action caller resumes the same private cursor, even after an explicit checkpoint.
        assert budget.entries <= budget.max_entries and budget.size <= budget.max_bytes
        result = service.plan(now=now, scan_cursor=paused.scan_cursor,
                              scan_budget=RetentionScanBudget(2048, 2 << 20, float("inf")))
    elif mode == "apply":
        # Persist only the real budgeted scan's own cursor, as the maintenance service does.
        save_scan_cursor(home, cursor)
        result = service.apply(now=now)
    elif mode == "raw_plan":
        result = scan.build_retention_plan(**source)
    else:
        result = service.plan(now=now)

    assert not result.errors and not result.scan_partial
    assert [a.path for a in result.actions if a.category == "cache"] == [cache]
    assert cache.exists() is (mode != "apply")
    errors = []
    pins, complete = scan.current_retention_pins(home, (), errors, now=now,
        scan_budget=RetentionScanBudget(2048, 2 << 20, float("inf")), batch=object())
    assert complete and not errors
    assert {home.owner_home_dir / f"assets/{name}.txt" for name in ("first", "second")} <= set(pins.paths)
