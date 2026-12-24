"""A pending page is not a settlement; only a complete unchanged rotation can sleep."""
from __future__ import annotations

import os
import time
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import inbox_fairness
from agent_py_agent.agent.gateway_parts import input_delivery_service as inputs
from agent_py_agent.agent.gateway_parts import recovery_pending_index as pending
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.cli.gateway_loop_backoff import (
    IdleBackoff,
    LaneContinue,
    LaneIdle,
    LoopErrorBackoff,
)


def _queued(paths, owner, position):
    key = f"pending-{position:02d}"
    identity = asdict(owner)
    prepared = {
        "id": key, "kind": "ask", "goal": "核对原输入 🍃",
        "owner_id": owner.owner_id, REQUEST_OWNER_KEY: identity,
        "metadata": {"client_input_digest": f"digest-{key}", REQUEST_OWNER_KEY: identity},
    }
    receipt = inputs.GatewayInputReceipt(
        request_id=key, client_input_digest=f"digest-{key}", client_message_id=key, state="queued",
        prepared_request=prepared, prepared_payload_digest=inputs._prepared_payload_digest(prepared),
        guidance_dedupe_key=key,
    )
    receipt_path = inputs.gateway_input_receipt_path(paths, key)
    request_path = paths.processing / f"{key}.json"
    for path, payload in ((receipt_path, receipt.to_dict()), (request_path, prepared)):
        write_json_file_atomic(path, payload)
        old = time.time() - 3600
        os.utime(path, (old, old))
    return receipt_path, receipt


def _dispatcher(tmp_path, monkeypatch, count, owner):
    monkeypatch.setattr(kept_files, "_WRITABLE_PROCESS", False)
    dispatcher = object.__new__(loops._RequestDispatcher)
    paths = dispatcher.paths = gateway_paths_from_root(tmp_path / "合成网关" / owner.provider / "gateway")
    paths.inbox.mkdir(parents=True)
    paths.processing.mkdir()
    rows = [_queued(paths, owner, n) for n in range(count)]
    dispatcher._commit_background_segment = lambda operation, watermark: operation()
    dispatcher._reconcile_backoff = LoopErrorBackoff()
    dispatcher.bootstrap_agent = SimpleNamespace(config=SimpleNamespace(
        retention_scan_slice_entries=3, retention_scan_slice_ms=5000,
    ))
    now = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: now)
    monkeypatch.setattr(inbox_fairness, "reconcile_gateway_inbox", lambda *a, **kw: None)
    summaries = []
    reconcile = dispatcher._reconcile_inputs_once

    def spy(**kwargs):
        summaries.append(reconcile(**kwargs))
        return summaries[-1]

    monkeypatch.setattr(dispatcher, "_reconcile_inputs_once", spy)
    return dispatcher, rows, summaries


@pytest.mark.parametrize("owner", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "fixture")])
@pytest.mark.parametrize("count", [1, 3, 5])
def test_unchanged_queued_sleeps_only_after_full_rotation_then_wakes(tmp_path, monkeypatch, count, owner):
    dispatcher, rows, summaries = _dispatcher(tmp_path, monkeypatch, count, owner)
    step = dispatcher._reconcile_lane_step
    index = pending.RecoveryPendingIndex(dispatcher.paths.root)
    idle = IdleBackoff()
    waits = []
    for _ in range(22):
        result = step()
        if isinstance(result, LaneIdle):
            waits.append(idle.next_wait(result))
        elif not isinstance(result, LaneContinue):
            idle.reset()
    assert len(index.page("receipt")) == count
    assert all(s["checked"] == s["queued"] == min(count, 3) and not s.get("receipt_domain_settled")
               and not s["errors"] and not s["yielded"] for s in summaries)
    assert waits and min(waits[-2:]) >= 24, waits
    if count > 3:
        assert len(waits) <= 13, "partials must not extend the delay before completing a rotation"
    # A same-key producer change is visible even if the next selected page does not contain it.
    path, receipt = rows[-1]
    index.begin("receipt", receipt.request_id)
    assert type(step()) is float
    for _ in range(8):
        step()
    write_json_file_atomic(path, replace(receipt, state="consumed").to_dict())
    assert type(step()) is float
    for _ in range(2):
        step()
    assert len(index.page("receipt")) == count - 1
    assert any(s["consumed"] for s in summaries[-3:])


def test_hot_change_contention_and_next_inbox_due_interrupt_queued_sleep(tmp_path, monkeypatch):
    dispatcher, rows, summaries = _dispatcher(tmp_path, monkeypatch, 1, OwnerIdentity.local_main())
    step = dispatcher._reconcile_lane_step
    for _ in range(7):
        step()
    monkeypatch.setattr(inbox_fairness, "reconcile_gateway_inbox", lambda *a, **kw: 1.25)
    result = step()
    assert isinstance(result, LaneIdle) and result.due_seconds == 1.25
    receipt = rows[0][1]
    write_json_file_atomic(dispatcher.paths.processing / f"{receipt.request_id}.json", receipt.prepared_request)
    assert type(step()) is float
    assert summaries[-1]["queued"] == 1
    for flag in ("yielded", "pending_ack", "deferred_busy", "discovery_advanced", "errors"):
        sample = dict(summaries[-2], **{flag: 1})
        monkeypatch.setattr(dispatcher, "_reconcile_inputs_once", lambda **kw: sample)
        assert type(step()) is float


@pytest.mark.parametrize("kind", ["terminal", "receipt"])
def test_forced_discovery_invalidates_idle_not_pending_progress(tmp_path, kind):
    directory = tmp_path / kind
    directory.mkdir()
    index = pending.RecoveryPendingIndex(tmp_path)
    path = directory / "pending.json"
    path.write_text("{}")
    for _ in range(2):
        index.refresh(kind, directory)
    (key, version), = index.page(kind)
    token_key = (*pending._regular_identity(index.path), kind)
    before = pending.projection_write_token(token_key)
    idle_key = (f"{kind}_idle", *token_key[:2])
    proof = pending.projection_write_token(idle_key)
    index.refresh(kind, directory, force=True)
    assert index.discovery_advanced
    assert pending.projection_write_token(idle_key) is not proof
    assert pending.projection_write_token(token_key) is before
    assert index.acknowledge(kind, key, version, pending.projection_file_stamp(path))
    settled = pending.projection_write_token(token_key)
    assert settled is not before
    index.begin("terminal" if kind == "receipt" else "receipt", key)
    assert pending.projection_write_token(token_key) is settled
    index.wake(kind, key, version)
    assert pending.projection_write_token(token_key) is not settled
    current = index.pending_signature(kind)
    with pytest.raises(RuntimeError), index.connect() as db:
        index._begin(db, kind, key)
        raise RuntimeError("rollback")
    assert index.pending_signature(kind) == current
    assert index.page(kind) == ((key, version),)


def test_dispatch_signature_observation_does_no_io(tmp_path, monkeypatch):
    dispatcher = object.__new__(loops._RequestDispatcher)
    dispatcher.paths = gateway_paths_from_root(tmp_path)
    index = pending.RecoveryPendingIndex(tmp_path)
    index.begin("terminal", "one")
    observed = dispatcher._projection_progress_signature()
    assert observed is not None
    with monkeypatch.context() as m:
        m.setattr(Path, "stat", lambda *a, **kw: pytest.fail("extra signature stat"))
        m.setattr(Path, "lstat", lambda *a, **kw: pytest.fail("extra signature lstat"))
        assert dispatcher._projection_progress_signature() == observed
