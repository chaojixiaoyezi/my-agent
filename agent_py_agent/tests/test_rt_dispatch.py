"""以确定性交错验证派发、准入和移交，不以单测耗时推断容量。"""
from __future__ import annotations

import time
from dataclasses import asdict
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import request_worker as worker
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli import gateway_loops

_LOCAL = OwnerIdentity.local_main()
_REMOTE = OwnerIdentity.provider_user("feishu", "test-owner")


def _ask(paths, owner, key, room):
    return worker._PendingGatewayRequest(paths.inbox / f"{key}.json", {
        "id": key, "kind": "ask", "status": "pending", "created_at": time.time(),
        worker.REQUEST_OWNER_KEY: asdict(owner), "user_id": owner.owner_id,
        "conversation": {"channel": owner.provider, "channel_conversation_id": room},
    })


def _dispatcher(tmp_path, monkeypatch):
    admission = worker.GatewayAdmission()
    monkeypatch.setattr(worker, "admission", admission)
    monkeypatch.setattr(gateway_loops, "admission", admission)
    config = SimpleNamespace(gateway_user_inflight_limit=32, gateway_global_inflight_limit=32,
                             gateway_processing_timeout_seconds=120)
    paths = gateway_paths_from_root(tmp_path / "gateway")
    worker.ensure_gateway_folders(paths)
    dispatcher = gateway_loops._RequestDispatcher(SimpleNamespace(agent=SimpleNamespace(config=config)), paths)
    monkeypatch.setattr(dispatcher, "_run_maintenance_segments", lambda: None)
    return dispatcher


def _drive(dispatcher, ready):
    deadline = time.monotonic() + 3
    while not ready() and time.monotonic() < deadline:
        dispatcher.tick()
        assert not dispatcher.tick_failed
        time.sleep(0.005)
    assert ready()


@pytest.mark.parametrize("owner,other", [(_LOCAL, _REMOTE), (_REMOTE, _LOCAL)])
def test_page_and_claim_yield_before_io_returns(tmp_path, monkeypatch, owner, other):
    d = _dispatcher(tmp_path, monkeypatch)
    page, slow, release_page, release_claim = Event(), Event(), Event(), Event()
    rows = [_ask(d.paths, owner, "first", "room"), _ask(d.paths, owner, "later", "room"),
            _ask(d.paths, other, "peer", "other")]
    attempts, served, waits, executions = [], [], [], []
    pages = [rows]

    def read(*args, **kwargs):
        page.set()
        release_page.wait(2)
        return pages.pop() if pages else [], False, ()

    def claim(paths, path, **kwargs):
        attempts.append(path.stem)
        if path.stem == "first":
            slow.set()
            release_claim.wait(2)
            return None
        return SimpleNamespace(request_id=path.stem)

    def submit(claim, user, conversation):
        executions.append(claim.request_id)
        worker.admission.release(user, conversation_key=conversation)

    monkeypatch.setattr(worker, "_ready_dispatch_page", read)
    monkeypatch.setattr(worker, "claim_request", claim)
    monkeypatch.setattr(worker, "_record_admission_wait", lambda r, *, reason: waits.append((r.path.stem, reason)))
    monkeypatch.setattr(d, "_submit", submit)
    monkeypatch.setattr(d._scan_gate._fairness, "served", lambda rank, key: served.append(key))
    try:
        d.tick()
        assert page.wait(1) and not attempts
        release_page.set()
        _drive(d, lambda: slow.is_set() and served and waits)
        assert sorted(attempts) == ["first", "peer"]
        assert executions == ["peer"]
        assert served == [worker.gateway_inbox_owner(rows[-1].payload)]
        assert waits == [("later", "conversation_busy")]
        assert any(row["ref"] == "first" for row in d.foreground_drain_blockers())
    finally:
        release_page.set()
        release_claim.set()
        d.shutdown()
    assert len(served) == 1
    assert worker.admission.snapshot()["total"] == 0


def test_physical_capacity_not_probe_batch_and_bounded_drain(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway_loops, "derived_at_least", lambda key, floor: floor)
    d = _dispatcher(tmp_path, monkeypatch)
    release = Event()
    waits, attempts, errors = [], [], []
    requests = [_ask(d.paths, _REMOTE, "free", "one"), _ask(d.paths, _LOCAL, "full", "two"),
                _ask(d.paths, _REMOTE, "resume", "three")]
    requests[2].payload["priority"] = "recovery"
    pages = [[requests[0]]]

    def claim(paths, path, **kwargs):
        attempts.append(path.stem)
        release.wait(2)
        return None

    monkeypatch.setattr(worker, "claim_request", claim)
    monkeypatch.setattr(worker, "_ready_dispatch_page", lambda *a, **k: (pages.pop() if pages else [], False, ()))
    monkeypatch.setattr(worker, "_record_admission_wait", lambda r, *, reason: waits.append((r.path.stem, reason)))
    monkeypatch.setattr(worker.side_effect_logging, "_report_gateway_side_effect_error",
                        lambda site, key, exc: errors.append((site, key)))
    monkeypatch.setattr(worker, "SHUTDOWN_WAIT_SECONDS", 0, raising=False)
    try:
        d._continuations._body_running = 2 * gateway_loops.GATEWAY_READY_WORKERS_FLOOR_COUNT
        _drive(d, lambda: bool(attempts))
        assert d.foreground_drain_blockers()
        d._continuations._body_running = 32
        pages.append(requests[1:])
        d._scan_gate.mark_ready_index_changed()
        _drive(d, lambda: waits and "resume" in attempts)
        assert attempts == ["free", "resume"]
        assert waits == [("full", "executor_capacity")]
        d._scan_gate.claims.drain()
        assert {key for site, key in errors if site == "dispatch_claim_drain"} == {"free", "resume"}
        assert worker.admission.snapshot()["total"] == 2
    finally:
        d._continuations._body_running = 0
        release.set()
        monkeypatch.setattr(worker, "SHUTDOWN_WAIT_SECONDS", 2, raising=False)
        d.shutdown()
    assert worker.admission.snapshot()["total"] == 0


def test_replaced_frozen_owner_invalidates_admission(tmp_path):
    paths = gateway_paths_from_root(tmp_path)
    original = _ask(paths, _REMOTE, "one", "room")
    replaced = {**original.payload, worker.REQUEST_OWNER_KEY: asdict(_LOCAL)}
    assert not worker.gateway_admission_snapshot_matches(original.path, original.payload, replaced)


def test_moved_claim_keeps_its_slot_until_handoff(tmp_path, monkeypatch):
    from dataclasses import replace

    from agent_py_agent.agent.gateway_parts.io import write_gateway_request

    d = _dispatcher(tmp_path, monkeypatch)
    original = worker.claim_request
    release, moved = Event(), Event()
    counts, executions = [], []
    pending = write_gateway_request(d.paths, _ask(d.paths, _REMOTE, "moved", "one").payload)

    def move(*args, **kwargs):
        claim = original(*args, **kwargs)
        if claim is None:
            return None
        moved.set()
        release.wait(3)
        return replace(claim, source_payload=None)

    def execute(agent, paths, path, worker_id, *, claim):
        executions.append(claim.request_id)
        yield from ()

    monkeypatch.setattr(worker, "claim_request", move)
    monkeypatch.setattr(worker, "gateway_worker_busy", counts.append)
    monkeypatch.setattr(worker, "_process_claimed_gateway_request_path_steps", execute)
    try:
        _drive(d, moved.is_set)
        assert not pending.exists() and (d.paths.processing / pending.name).is_file()
        assert counts == [1] and worker.admission.snapshot()["total"] == 1
        assert [row["ref"] for row in d.foreground_drain_blockers()] == ["moved"]
    finally:
        release.set()
        d.shutdown()
    assert executions == ["moved"]
    assert counts == [1, -1] and worker.admission.snapshot()["total"] == 0
