"""Offline, sequential observation checks: no service, transport, thread or applying a retention plan."""
import time
from datetime import datetime, timezone

import pytest


def test_complete_stream_observation_does_not_mix_owners_or_turns():
    from agent_py_agent.tests.slo.report import received_complete_turn

    receipts = {("one", 1, 0): 1.0, ("other", 1, 1): 2.0, ("one", 2, 1): 3.0}
    assert not received_complete_turn(receipts, "one", 2)
    receipts.setdefault(("one", 1, 1), 4.0)
    before = receipts.copy()
    assert received_complete_turn(receipts, "one", 2)
    assert not received_complete_turn(receipts, "other", 2)
    assert receipts == before


def test_fully_published_candidate_view_observes_a_later_ordinary_revision(tmp_path):
    from agent_py_agent.agent.common.cache_freshness import CACHE_TRUST_AGE_SECONDS
    from agent_py_agent.agent.common.json_io import write_private_json_file_atomic
    from agent_py_agent.agent.memory_store import retention_scan as scan
    from agent_py_agent.agent.memory_store.candidate_models import CandidateObservation, MemoryScope
    from agent_py_agent.agent.memory_store.candidates import CandidateService
    from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
    from agent_py_agent.agent.user_space.home_layout_v2 import owner_retention_view
    from agent_py_agent.agent.user_space.owner_policy_seed_payloads import default_retention_payload

    root = tmp_path / "owners/local/main"
    home = owner_retention_view(root)
    write_private_json_file_atomic(home.owner_retention_json, default_retention_payload())
    service = CandidateService(home.owner_memory_candidates_jsonl)
    now = datetime.now(timezone.utc)

    def register(label):
        service.observe_many([CandidateObservation(candidate_type="long_term_fact",
            content="fixture " + label, subject_key=label, scope=MemoryScope("personal", "personal"),
            origin="model_inferred", source_artifact_refs=({"path": "assets/" + label},))])
        # Reach the ordinary past-the-filesystem-granularity branch, without editing stamps.
        time.sleep(CACHE_TRUST_AGE_SECONDS + 0.1)

    def published_paths():
        batch = object()
        for _ in range(256):
            budget = RetentionScanBudget(32, 16_384, float("inf"))
            errors = []
            pins, complete = scan.current_retention_pins(
                home, (), errors, now=now, batch=batch, scan_budget=budget)
            assert not errors
            if complete:
                return set(pins.paths)
        pytest.fail("ordinary completed candidate view did not settle in 256 pages")

    try:
        register("first")
        assert root / "assets/first" in published_paths()
        register("second")
        assert {root / "assets/first", root / "assets/second"} <= published_paths()
    finally:
        with scan._PIN_BUILDS_LOCK:
            owned = (scan._PIN_BUILDS.pop(root, None), scan._CURRENT_PIN_BUILDS.pop(root, None))
        for snapshot in set(owned) - {None}:
            snapshot.close()
