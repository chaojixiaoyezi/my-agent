"""Canonical synthetic owner sources only: cold byte bounds, batch commit proof and ordinary edits."""
from __future__ import annotations

import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.cache_freshness import CACHE_TRUST_AGE_SECONDS
from agent_py_agent.agent.common.json_io import write_private_json_file_atomic
from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.memory_store import retention_scan as scan
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.agent.user_space.home_layout_v2 import owner_retention_view
from agent_py_agent.agent.user_space.owner_policy_seed_payloads import default_retention_payload

NOW = datetime(2030, 6, 1, tzinfo=timezone.utc)


@pytest.fixture(params=["local/main", "providers/feishu/users/ordinary"])
def owner(tmp_path, request):
    root = tmp_path / "owners" / request.param
    home = owner_retention_view(root)
    write_private_json_file_atomic(home.owner_retention_json, default_retention_payload())
    yield home
    with scan._PIN_BUILDS_LOCK:
        resident = scan._CURRENT_PIN_BUILDS.pop(root, None)
    if resident is not None:
        resident.close()


def _run(home, name, ref, *, text=""):
    path = home.owner_memory_curator_runs_dir / f"{name}.json"
    write_private_json_file_atomic(path, {"source_ref": ref, "text": text})
    return path


def _call(home, batch, *, size=8 << 20, entries=128, config=None):
    errors = []
    budget = RetentionScanBudget(entries, size, float("inf"))
    result = scan.current_retention_pins(home, (), errors, now=NOW, scan_budget=budget, batch=batch, config=config)
    assert not errors
    assert budget.size <= size
    return result


def _finish(home, batch, *, calls=100, **kwargs):
    for _ in range(calls):
        pins, complete = _call(home, batch, **kwargs)
        if complete:
            return pins
        assert not pins.complete
    pytest.fail(f"no complete pin proof within {calls} slices")


def _cool():
    # Exercise the real coarse-clock boundary; changing mtime alone cannot make ctime cold.
    time.sleep(CACHE_TRUST_AGE_SECONDS + 0.05)


def test_cold_corpus_needs_parse_and_confirm_passes_within_720_slices(owner):
    expected = {f"ref-{i}" for i in range(16)}
    for ref in sorted(expected):
        _run(owner, ref, ref, text="x" * 16384)
    _cool()
    # 256+ KiB of actual JSON with a 1 KiB budget. ac62ff227 (511) confirms each parsed source with an
    # independent read before it counts, as before dc43d78ab: 421-520 slices here, bound 720.
    assert expected <= _finish(owner, object(), size=1024, calls=720).ids


@pytest.mark.parametrize("planner_config", [False, True], ids=["same-config", "equivalent-planner-config"])
def test_new_caller_uses_one_commit_sweep_not_full_verification(owner, monkeypatch, planner_config):
    path = _run(owner, "old", "retained")
    _cool()
    assert "retained" in _finish(owner, object(), config=SimpleNamespace() if planner_config else None).ids
    calls = Counter()
    verify, sweep = scan._PinProjection._verify, scan._PinProjection._sweep
    opened = scan._fingerprint_source

    def verification(self):
        calls["verify"] += 1
        yield from verify(self)

    def committed(self):
        calls["sweep"] += 1
        return sweep(self)

    def source(leaf):
        calls["body"] += leaf == path
        return opened(leaf)

    monkeypatch.setattr(scan._PinProjection, "_verify", verification)
    monkeypatch.setattr(scan._PinProjection, "_sweep", committed)
    monkeypatch.setattr(scan, "_fingerprint_source", source)
    pins, complete = _call(owner, object())
    assert complete and "retained" in pins.ids
    assert (calls["verify"], calls["sweep"], calls["body"]) == (0, 1, 0)


def test_ordinary_added_run_defers_real_derived_cleanup_and_updates_pin_set(owner, monkeypatch):
    _run(owner, "first", "existing-ref")
    root = Path(owner.owner_home_dir)
    store = LocalStore(root / "local_store/local.db", enable_fts=False)
    row = store.upsert_record(source_type="gateway_request", source_id="held-work", title="ordinary",
                              content="normal test body", metadata={"status": "done", "run_id": "held-work"})
    with store._connection() as db:
        db.execute("UPDATE records SET created_at=1, updated_at=1 WHERE id=?", (row.id,))
        db.commit()
    _cool()
    assert "existing-ref" in _finish(owner, object()).ids
    _run(owner, "added", "held-work")
    # A normal newly published run changes membership. A short slice cannot prove the new view.
    with monkeypatch.context() as narrow:
        narrow.setattr(RetentionScanBudget, "default", classmethod(
            lambda cls, config=None: cls(1, 1024, float("inf"))))
        pending = owner_maintenance._prune_local_store_derived_records(root, now=NOW)
    assert pending["executed"] is False and "PIN_SCAN_PENDING" in pending["error_message"]
    with store._connection() as db:
        assert db.execute("SELECT COUNT(*) FROM records WHERE id=?", (row.id,)).fetchone()[0] == 1
    assert {"held-work", "existing-ref"} <= _finish(owner, object()).ids


def test_first_read_while_hot_still_gets_independent_byte_proof(owner, monkeypatch):
    path = _run(owner, "transition", "protected")
    _cool()
    stamp = scan.reference_pins._metadata_stamp(path.lstat())
    initial = [True]
    observed = Counter()
    settled, chunks = scan.reference_pins._is_settled, scan._PinProjection._chunks

    def conservative_age(value):
        return False if initial[0] and value == stamp else settled(value)

    def read(self, leaf, **kwargs):
        yield from chunks(self, leaf, **kwargs)
        if leaf == path:
            observed[bool(kwargs.get("verifying"))] += 1
            if not kwargs.get("verifying"):
                initial[0] = False

    monkeypatch.setattr(scan.reference_pins, "_is_settled", conservative_age)
    monkeypatch.setattr(scan._PinProjection, "_chunks", read)
    assert "protected" in _finish(owner, object()).ids
    assert observed[False] >= 1 and observed[True] >= 1


def test_different_bound_switch_cannot_take_new_batch_shortcut(owner, monkeypatch):
    _run(owner, "switch", "preserved")
    _cool()
    pins = _finish(owner, object())
    other = SimpleNamespace(memory_curator_enabled=False)
    assert scan.read_live_extraction_switch(owner, other) != pins.curator_switch
    visits = []
    previous = scan._PinProjection._verify

    def verify(self):
        visits.append(True)
        yield from previous(self)

    monkeypatch.setattr(scan._PinProjection, "_verify", verify)
    result, complete = _call(owner, object(), config=other)
    assert visits or not complete
    assert not complete or "preserved" in result.ids
