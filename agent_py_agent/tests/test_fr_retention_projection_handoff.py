"""Ordinary candidate generation changes and two independent storage maintenance lanes."""
from __future__ import annotations

import time
from datetime import datetime, timezone

import pytest

from agent_py_agent.agent.common.json_io import write_private_json_file_atomic
from agent_py_agent.agent.local_storage import LocalStore, records
from agent_py_agent.agent.local_storage.fts_upgrade import fts_upgrade_tick_scope
from agent_py_agent.agent.memory_store import retention_scan as scan
from agent_py_agent.agent.memory_store.candidate_models import CandidateObservation, MemoryScope
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.agent.user_space import local_store_short_body as bodies
from agent_py_agent.agent.user_space import owner_maintenance as maintenance
from agent_py_agent.agent.user_space.home_layout_v2 import owner_retention_view
from agent_py_agent.agent.user_space.owner_policy_seed_payloads import default_retention_payload


@pytest.fixture(params=["local/main", "providers/feishu/users/ordinary"])
def owner(tmp_path, request):
    view = owner_retention_view(tmp_path / "owners" / request.param)
    write_private_json_file_atomic(view.owner_retention_json, default_retention_payload())
    yield view
    root = view.owner_home_dir
    with scan._PIN_BUILDS_LOCK:
        snapshots = {cache.pop(root, None) for cache in (scan._PIN_BUILDS, scan._CURRENT_PIN_BUILDS)}
    for snapshot in snapshots - {None}:
        snapshot.close()


def _observation(label):
    return CandidateObservation(candidate_type="long_term_fact", content=label, subject_key=label,
        scope=MemoryScope("personal", "personal"), origin="model_inferred",
        source_artifact_refs=({"path": f"assets/{label}.txt"},))


def test_planner_reports_a_real_change_before_retrying_even_with_budget_left(owner):
    service = CandidateService(owner.owner_memory_candidates_jsonl)
    service.observe(_observation("first"))
    now = datetime.now(timezone.utc)
    cursor = {}

    def step(entries):
        nonlocal cursor
        budget = RetentionScanBudget(entries, 2 << 20, float("inf"))
        report = scan.build_retention_plan(home=owner, candidates=service, now=now,
                                           scan_cursor=cursor, scan_budget=budget)
        cursor = report.scan_cursor
        assert not report.errors and not report.actions
        assert budget.entries <= entries
        return cursor.get(scan._PIN_CURSOR_KEY, {}), report.scan_partial

    for _ in range(128):
        before, _partial = step(1)
        snapshot = scan._PIN_BUILDS.get(owner.owner_home_dir)
        if snapshot is not None and owner.owner_memory_candidates_jsonl in snapshot.sources:
            break
    else:
        pytest.fail("the initial candidate generation was not observed")
    service.observe(_observation("second"))
    # A real, valid new generation. Enough remaining budget to hide the entire
    # invalidation and retry in one call if the planner only reports at exhaustion.
    for _ in range(32):
        progress, partial = step(2048)
        assert partial, "candidate generation changed but no invalidation reached the planner cursor"
        if progress.get("changed") == "candidates" and progress["stale"]:
            assert progress["token"] == before["token"]
            break
    else:
        pytest.fail("the planner did not expose its invalidated candidate unit")
    for _ in range(32):
        if not step(2048)[1]:
            break
    else:
        pytest.fail("the changed candidate generation was not republished")
    errors = []
    pins, complete = scan.current_retention_pins(owner, (), errors, now=now,
        scan_budget=RetentionScanBudget(2048, 2 << 20, float("inf")))
    assert not errors and complete
    assert {owner.owner_home_dir / f"assets/{label}.txt" for label in ("first", "second")} <= set(pins.paths)


def test_real_multislice_pins_and_index_eventually_publish_one_ready_handoff(owner, monkeypatch):
    root = owner.owner_home_dir
    store = LocalStore(root / "workspace/runtime/workspaces/sample/local_store/local.db", enable_fts=False)
    item = store.upsert_record(source_type="memory", source_id="ordinary", title="record", content="kept body")
    with store._connection() as db:
        db.executemany("INSERT INTO records(id, source_type, source_id, title, content_path, content_hash, "
                       "created_at, updated_at) VALUES(?, 'note', ?, '', ?, '', 1, 1)",
                       ((f"note-{n}", f"note-{n}", f"files/note-{n}.txt") for n in range(257)))
        db.commit()
    body = store.root / item.content_path
    now = datetime.now(timezone.utc)
    observed = []
    original = scan.current_retention_pins

    def observe(*args, **kwargs):
        pins, complete = original(*args, **kwargs)
        observed.append((kwargs.get("batch"), complete))
        return pins, complete

    monkeypatch.setattr(scan, "current_retention_pins", observe)
    monkeypatch.setattr(RetentionScanBudget, "default", classmethod(
        lambda cls, config=None: cls(4, 16384, float("inf"))))
    waiting = opened = False
    for _ in range(160):
        prior = len(observed)
        with fts_upgrade_tick_scope(deadline=time.monotonic() + 2):
            result = maintenance._prune_local_store_derived_records(root, now=now)
        assert len(observed) == prior + 1
        assert not result.get("deleted_ids")
        waiting |= not observed[-1][1]
        with store._connection() as db:
            ready = records._projection_ready(db, None)
        if not observed[-1][1]:
            assert not ready and not result.get("_projection_opened")
        if result.get("_projection_opened"):
            assert ready and observed[-1][1]
            opened = True
            break
    assert waiting and opened
    stat = root.lstat()
    born = getattr(stat, "st_birthtime_ns", None) or getattr(stat, "st_birthtime", None)
    batches = [batch for batch, _ in observed]
    assert all(batch is not None for batch in batches)
    # efe388195 把单令牌当作跨平台前提；本夹具无已发布的户凭据，缺出生戳时每片都须重新核验。
    if born and 0 < born < float("inf"):
        assert all(batch is batches[0] for batch in batches)
    else:
        assert bodies._pin_owner_stamp(root) is None
        assert all(isinstance(batch, bodies._UnpublishedBatch) for batch in batches)
        assert len({id(batch) for batch in batches}) == len(batches)
    # Publication wakes the body lane; it does not give that lane a complete
    # reference check for free. Advance its own four-entry slices to readiness.
    work = bodies.WorkspacePass()
    for _ in range(160):
        state = work.check(root)
        if state == "ready":
            break
        assert state == "references_pending"
    else:
        pytest.fail("body preflight did not finish its own bounded reference check")
    with store._connection() as db:
        assert db.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 258
    reloaded = store.get_record(item.id)
    assert reloaded is not None and reloaded.content == "kept body"
