"""Catch-up schedules work, not authority. Only ordinary synthetic stores and real index transactions."""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import write_private_json_file_atomic
from agent_py_agent.agent.local_storage import LocalStore, records
from agent_py_agent.agent.local_storage.fts_upgrade import fts_upgrade_tick_scope
from agent_py_agent.agent.user_space import owner_maintenance as maintenance
from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.agent.user_space.home_layout_v2 import owner_retention_view
from agent_py_agent.agent.user_space.owner_policy_seed_payloads import default_retention_payload
from agent_py_agent.agent.user_space.storage_migration import foreground_activity
from agent_py_agent.cli import gateway_loops as gateway

MAIN = "local/main"
FEISHU = "providers/feishu/users/synthetic"
THIRD = "providers/feishu/users/another"
NOW = datetime.now(timezone.utc)
WATER = "water" * 2500
WATER_BYTES = WATER.encode()


class Clock:
    """Jump only the wait scheduler; owner/path/policy/SQLite and their 35 ms deadline stay real."""
    at = 0.0

    def monotonic(self):
        return self.at

    def time(self):
        return NOW.timestamp() + self.at


def _controller(tmp, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(activation, "time", clock)
    lane = activation.Activation(tmp)
    ctrl = gateway._GatewayOwnerMaintenanceController.__new__(gateway._GatewayOwnerMaintenanceController)
    ctrl._storage_pass = lane
    return ctrl, lane, clock


def _fixture(tmp, key, n=307):
    root = tmp / "owners" / key
    view = owner_retention_view(root)
    write_private_json_file_atomic(view.owner_retention_json, default_retention_payload())
    db = LocalStore(root / "workspace/runtime/workspaces/garden/local_store/local.db", enable_fts=False)
    entry = db.upsert_record(source_type="memory", source_id="live", title="plant", content=WATER)
    with db._connection() as conn:
        conn.executemany("INSERT INTO records(id, source_type, source_id, title, content_path, content_hash, "
                         "created_at, updated_at) VALUES(?, 'note', ?, 'plant', ?, '', 1, 1)",
                         ((f"note-{i}", str(i), f"files/note-{i}.txt") for i in range(n)))
        conn.commit()
    return root, db, db.root / entry.content_path


def _state(store):
    with store._connection() as db:
        row = db.execute("SELECT value FROM metadata WHERE key='derived_scan_cursor'").fetchone()
        return (json.loads(row[0]) if row else {}, db.execute("SELECT COUNT(*) FROM records").fetchone()[0],
                records._projection_state(db))


def _ordinary(ctrl, root, *, index_only=True):
    # Same normal derived page, transient receipt extraction and controller consumer as both retention return sites.
    with fts_upgrade_tick_scope(deadline=time.monotonic() + 1):
        result = maintenance._prune_local_store_derived_records(root, now=NOW, index_only=index_only)
    take = getattr(maintenance, "_projection_signals", None)
    signal = take(result) if take else {"projection_opened": result.pop("_projection_opened", False)}
    report = maintenance.OwnerMaintenanceResult(True, "success", target=str(root), **signal)
    assert "_projection_store" not in str(result) and "projection_store" not in report.to_dict()
    ctrl._notify_projection(report, root)
    return result


def _arm(ctrl, root, db):
    # No time/liveness gate is shortened. A real first reset creates a committed, unpublished scan.
    for _ in range(16):
        result = _ordinary(ctrl, root)
        if result.get("reset_step") or result.get("scanned"):
            return
    pytest.fail(f"ordinary index did not make progress: {_state(db)[0]}")


def _fast(lane, clock, when):
    clock.at = when
    lane.catchup_tick(lambda: True)


@pytest.mark.parametrize("key", [MAIN, FEISHU])
def test_completed_normal_reset_gets_an_index_only_visit_after_ten_seconds(tmp_path, monkeypatch, key):
    ctrl, lane, clock = _controller(tmp_path, monkeypatch)
    root, db, body = _fixture(tmp_path, key)
    _arm(ctrl, root, db)
    before, n, state = _state(db)
    assert before["phase"] == "scan" and not before["signature"]
    assert lane.catchup_at == 10
    _fast(lane, clock, 9.9)
    assert _state(db)[0] == before
    _fast(lane, clock, 10)
    after, remaining, after_state = _state(db)
    assert after["position"] > before["position"] and after_state == state
    assert remaining == n and not after["signature"] and body.read_bytes() == WATER_BYTES


@pytest.mark.parametrize("key", [MAIN, FEISHU])
def test_foreground_pauses_then_the_same_committed_cursor_resumes(tmp_path, monkeypatch, key):
    ctrl, lane, clock = _controller(tmp_path, monkeypatch)
    root, db, _ = _fixture(tmp_path, key)
    _arm(ctrl, root, db)
    before = _state(db)[0]
    with foreground_activity():
        _fast(lane, clock, 10)
        assert _state(db)[0] == before
    _fast(lane, clock, 19)
    assert _state(db)[0] == before
    _fast(lane, clock, 20)
    assert _state(db)[0]["position"] > before["position"]


def test_projection_and_independent_body_receipt_share_two_slots_and_rotate(tmp_path, monkeypatch):
    ctrl, lane, clock = _controller(tmp_path, monkeypatch)
    # Count an independently due scheduling receipt only. No K2a executor, release, generation, or pins supplied.
    chosen = []
    lane._catchup_pages = lambda owners, still_idle: chosen.extend((clock.at, owner) for owner in owners if still_idle())
    lane._note_k2a(THIRD, "more", "more", SimpleNamespace(retirement_stock=True))
    stores = []
    for key in (MAIN, FEISHU):
        root, db, _ = _fixture(tmp_path, key)
        clock.at += 0.25
        _arm(ctrl, root, db)
        stores.append(db)
    _fast(lane, clock, 10.5)
    assert chosen == [(10.5, THIRD)]
    assert [bool(_state(s)[0]["position"]) for s in stores] == [True, False]
    _fast(lane, clock, 20.4)
    assert _state(stores[1])[0]["position"] == 0
    _fast(lane, clock, 20.5)
    assert _state(stores[1])[0]["position"] > 0


@pytest.mark.parametrize("key", [MAIN, FEISHU])
def test_unpublished_boundary_never_wakes_k2a_but_normal_publication_queues_recheck(tmp_path, monkeypatch, key):
    ctrl, lane, clock = _controller(tmp_path, monkeypatch)
    root, db, body = _fixture(tmp_path, key)
    pending = "LOCAL_STORE_PROJECTION_PENDING"
    with control.ledger(tmp_path) as book, book:
        activation._record(book, key, pending, {activation.state.LOCAL_STORE_SHORT_BODY.name: pending}, {})
    def queue():
        with control.snapshot(tmp_path) as book:
            return [row[0] for row in book.execute("SELECT owner FROM queue")]
    _arm(ctrl, root, db)
    fast_advanced = False
    for _ in range(128):
        before = _state(db)[0]
        if before.get("phase") == "scan" and before["position"] == before["upper_rowid"]:
            break
        if lane.catchup_at is None:
            # Cooperative transaction budgets may expire without a row; only an ordinary positive page may re-arm.
            clock.at += 60
            _ordinary(ctrl, root)
        else:
            _fast(lane, clock, lane.catchup_at)
            fast_advanced |= _state(db)[0]["position"] > before["position"]
    job, n, _ = _state(db)
    assert fast_advanced and job["position"] == job["upper_rowid"] and not job["signature"]
    assert n == 308 and body.read_bytes() == WATER_BYTES and queue() == [] and lane.catchup_at is None
    for _ in range(64):
        _ordinary(ctrl, root, index_only=False)  # genuine complete pin view, original pruning path, original notification
        if queue():
            break
    assert queue() == [key] and _state(db)[2] is records._ProjectionState.VERIFIABLE
    # This is only a booked recheck, not a body success. The independent existing "more" gate still rejects it.
    assert not lane._queued_k2a([key])[0]
    assert lane.catchup_at is None


@pytest.mark.parametrize("key", [MAIN, FEISHU])
def test_no_step_or_closed_projection_keeps_normal_cadence(tmp_path, monkeypatch, key):
    ctrl, lane, clock = _controller(tmp_path, monkeypatch)
    root, db, _ = _fixture(tmp_path, key, n=1)
    _ordinary(ctrl, root)
    assert lane.catchup_at is None
    for _ in range(8):
        if not db.prune_derived_records(now=NOW, max_scan=16, max_delete=0, protected_refs=())["partial"]:
            break
    assert _state(db)[0]["phase"] == "complete"
    _ordinary(ctrl, root)
    assert lane.catchup_at is None
    old = _state(db)
    _fast(lane, clock, 60)
    assert _state(db) == old


@pytest.mark.parametrize("key", [MAIN, FEISHU])
def test_a_stale_positive_page_cannot_reopen_a_scan_closed_by_ordinary_maintenance(tmp_path, monkeypatch, key):
    ctrl, lane, clock = _controller(tmp_path, monkeypatch)
    root, db, body = _fixture(tmp_path, key)
    _arm(ctrl, root, db)
    for _ in range(16):
        if not db.prune_derived_records(now=NOW, max_scan=2048, max_delete=0, protected_refs=())["partial"]:
            break
    before = _state(db)
    assert before[0]["phase"] == "complete"
    _fast(lane, clock, 10)
    assert lane.catchup_at is None and _state(db) == before and body.read_bytes() == WATER_BYTES


@pytest.mark.parametrize("key", [MAIN, FEISHU])
def test_index_only_cannot_delete_or_publish_even_at_upper_bound(tmp_path, monkeypatch, key):
    ctrl, lane, clock = _controller(tmp_path, monkeypatch)
    root, db, body = _fixture(tmp_path, key)
    n = _state(db)[1]
    for i in range(48):
        _ordinary(ctrl, root) if lane.catchup_at is None else _fast(lane, clock, lane.catchup_at)
        job, count, state = _state(db)
        assert n == count and body.read_bytes() == WATER_BYTES
        assert not job.get("signature") and state is records._ProjectionState.UNBUILT
        if job.get("phase") == "scan" and job["position"] == job["upper_rowid"]:
            break
    else:
        pytest.fail("frozen boundary not reached")
    assert lane.catchup_at is None
