"""持久就绪目录的领取、崩溃补偿和未来请求隔离。"""

from __future__ import annotations

import collections
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts import io, request_worker
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_ready_index import (
    pending_ready_change,
    reconcile_ready_slice,
    select_ready_requests,
)


def _paths(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    request_worker.ensure_gateway_folders(paths)
    return paths


def _payload(name, *, due=0, **extra):
    return {"id": name, "kind": "ask", "status": "pending", "user_id": name,
            "created_at": 1.0, "not_before_at": due, **extra}


def _write(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_discovery_keeps_opaque_cursor_and_repairs_interrupted_publication(tmp_path):
    paths = _paths(tmp_path)
    future = time.time() + 600
    for i in range(400):
        name = f"legacy-{i:04d}"
        _write(paths.inbox / f"{name}.json", _payload(name, due=future))
    assert reconcile_ready_slice(paths.inbox)
    ready_path = paths.inbox / "ready.json"
    with pytest.raises(RuntimeError, match="after rename"):
        with pending_ready_change(ready_path, _payload("ready")):
            _write(ready_path, _payload("ready"))
            raise RuntimeError("after rename")
    assert not select_ready_requests(paths.inbox).candidates
    assert reconcile_ready_slice(paths.inbox)
    assert [path for path, _ in select_ready_requests(paths.inbox).candidates] == [ready_path]
    while reconcile_ready_slice(paths.inbox):
        pass
    assert len(select_ready_requests(paths.inbox, now=future).candidates) == 128


def test_old_future_predecessor_keeps_same_conversation_order_without_payload_read(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    future = time.time() + 600
    conversation = {"canonical_user_id": "u", "channel": "local", "channel_conversation_id": "chat"}
    predecessor = _payload("older", due=future, conversation=conversation, lease_epoch=1,
                           pending_admission_attempt={"request_id": "older", "execution_attempt_id": "first", "lease_epoch": 1})
    _write(paths.inbox / "older.json", predecessor)
    _write(paths.inbox / "newer.json", _payload("newer", conversation=conversation))
    while reconcile_ready_slice(paths.inbox):
        pass
    opened = []
    read_snapshot = io.read_json_snapshot

    def track(path, **options):
        opened.append(path.name)
        return read_snapshot(path, **options)

    monkeypatch.setattr(io, "read_json_snapshot", track)
    page = select_ready_requests(paths.inbox, include_pins=True)
    assert page.blocked_names == {"newer.json"}
    assert opened == ["newer.json"]

    monkeypatch.setattr(request_worker, "admission", request_worker.GatewayAdmission())
    key = request_worker.request_conversation_key(predecessor)
    request_worker.admission.pin_conversation(key, request_worker.ConversationPin("vanished"))
    assert request_worker.dispatch_pending_requests(
        paths, request_worker.AdmissionLimits(1, 2), lambda *_claim: pytest.fail("same conversation claimed early"),
    ) == 0
    assert request_worker.admission.conversation_pins()[key].request_id == "older"
    assert json.loads((paths.inbox / "newer.json").read_text())["admission_wait_reason"] == "conversation_pinned"
    assert set(opened) == {"newer.json"}


def test_background_dispatch_rechecks_dirty_request_ids_through_existing_claim(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    now = time.time()
    local = {"channel": "local", "canonical_user_id": "local/main", "channel_conversation_id": "main"}
    feishu = {"channel": "feishu", "canonical_user_id": "fs", "channel_conversation_id": "chat"}
    predecessor = paths.inbox / "predecessor.json"
    io.write_json_file_atomic(predecessor, _payload(
        predecessor.stem, due=now + 60, conversation=feishu, lease_epoch=1,
        pending_admission_attempt={
            "request_id": predecessor.stem, "execution_attempt_id": "older-attempt", "lease_epoch": 1,
        },
    ))
    for name, conversation in (("following-feishu", feishu), ("local-ready", local),
                               ("other-feishu", {**feishu, "channel_conversation_id": "other-chat"})):
        path = paths.inbox / f"{name}.json"
        payload = _payload(name, conversation=conversation, created_at=now)
        with pytest.raises(RuntimeError, match="interrupted confirmation"):
            with pending_ready_change(path, payload):
                _write(path, payload)
                raise RuntimeError("interrupted confirmation")

    assert not select_ready_requests(paths.inbox).candidates
    monkeypatch.setattr(request_worker, "admission", request_worker.GatewayAdmission())
    gate = request_worker.GatewayInboxScanGate()
    gate.ready_reconcile_in_background = True
    submitted = []
    assert request_worker.dispatch_pending_requests(
        paths, request_worker.AdmissionLimits(8, 32), lambda claim, *_: submitted.append(claim.request_id), gate,
    ) == 2
    assert set(submitted) == {"local-ready", "other-feishu"}
    assert (paths.inbox / "following-feishu.json").is_file()
    assert request_worker.admission.conversation_pins()[request_worker.request_conversation_key({
        "conversation": feishu,
    })].request_id == predecessor.stem


def test_only_one_aged_request_per_tick_uses_extended_claim_wait(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    now = time.time()
    for name, age in (("oldest", 15), ("aged", 10), ("new", 1)):
        io.write_json_file_atomic(paths.inbox / f"{name}.json", _payload(name, created_at=now - age))
    gate = request_worker.GatewayInboxScanGate(aged_after_seconds=5.0, aged_lock_timeout_ms=150)
    gate.ready_reconcile_in_background = True
    tries = []
    waits = []

    @contextmanager
    def scope(wait):
        waits.append(wait)
        try:
            yield
        finally:
            waits.pop()

    def blocked(_paths, request, _lane):
        tries.append((request.path.stem, waits[-1]))
        return "busy"

    monkeypatch.setattr(request_worker, "gateway_request_deadline_scope", scope)
    monkeypatch.setattr(request_worker, "_dispatch_pending_request", blocked)
    for credited in ("oldest", "aged"):
        tries.clear()
        assert request_worker.dispatch_pending_requests(paths, request_worker.AdmissionLimits(8, 32), None, gate) == 0
        assert dict(tries) == {name: 0.15 if name == credited else 0.01 for name in ("oldest", "aged", "new")}


@pytest.mark.parametrize("count", [1_024, pytest.param(100_000, marks=pytest.mark.skipif(
    os.environ.get("AGENT_L03_SCALE") != "1", reason="opt-in disk scale test"))])
def test_one_ready_dispatch_reads_one_payload_at_future_scale(tmp_path, monkeypatch, count):
    paths = _paths(tmp_path)
    future = time.time() + 3_600
    created = time.perf_counter()
    for i in range(count):
        name = f"future-{i:06d}"
        _write(paths.inbox / f"{name}.json", _payload(name, due=future))
    _write(paths.inbox / "selected.json", _payload("selected"))
    census_start = time.perf_counter()
    pages = 1
    while reconcile_ready_slice(paths.inbox):
        pages += 1
        assert pages < count // 32
    census = time.perf_counter() - census_start
    opened = collections.Counter()
    real_read = io.read_json_snapshot
    original_claim_read = request_worker.claim_request

    def track(path, **options):
        if path.parent == paths.inbox:
            opened[path.name] += 1
        return real_read(path, **options)

    claim_calls = []
    locked_body_reads = collections.Counter()
    original_read_bytes = Path.read_bytes

    def track_body(path):
        if path.parent == paths.inbox and path.suffix == ".json":
            locked_body_reads[path.name] += 1
        return original_read_bytes(path)

    def real_claim(paths, path, **options):
        claim_calls.append(path.name)
        return original_claim_read(paths, path, **options)

    monkeypatch.setattr(io, "read_json_snapshot", track)
    monkeypatch.setattr(Path, "read_bytes", track_body)
    monkeypatch.setattr(request_worker, "claim_request", real_claim)
    monkeypatch.setattr(request_worker, "admission", request_worker.GatewayAdmission())
    submitted = []
    started = time.perf_counter()
    assert request_worker.dispatch_pending_requests(
        paths, request_worker.AdmissionLimits(8, 32), lambda claim, _owner, _key: submitted.append(claim.request_id),
        scan_gate=request_worker.GatewayInboxScanGate(),
    ) == 1
    elapsed = time.perf_counter() - started
    assert submitted == ["selected"]
    assert opened == {"selected.json": 1}
    assert claim_calls == ["selected.json"]
    assert locked_body_reads == {"selected.json": 1}
    assert (paths.processing / "selected.json").is_file()
    assert not (paths.inbox / "selected.json").exists()
    print(f"L03 future={count} discovery_pages={pages} staging_s={census_start-created:.6f} discovery_s={census:.6f} "
          f"dispatch_ms={elapsed*1000:.3f} selected_payload_reads={sum(opened.values())} "
          f"future_payload_reads=0 canonical_claim_reads={sum(locked_body_reads.values())} canonical_claims={len(claim_calls)}")


def test_sparse_owner_joins_ready_page_behind_hot_owner_prefix(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    for i in range(260):
        name = f"hot-{i:04d}"
        _write(paths.inbox / f"{name}.json", dict(_payload(name), user_id="hot"))
    sparse = paths.inbox / "sparse.json"
    _write(sparse, dict(_payload("sparse"), created_at=99.0))
    while reconcile_ready_slice(paths.inbox):
        pass
    captured = []
    monkeypatch.setattr(request_worker, "admission", request_worker.GatewayAdmission())
    assert request_worker.dispatch_pending_requests(
        paths, request_worker.AdmissionLimits(1, 2), lambda claim, _owner, _lane: captured.append(claim.request_id),
        scan_gate=request_worker.GatewayInboxScanGate(),
    ) == 2
    assert captured == ["hot-0000", "sparse"]
    assert (paths.processing / sparse.name).is_file()
    assert (paths.inbox / "hot-0259.json").is_file()


def test_published_due_requeues_keep_structured_wait_on_same_canonical_payload(tmp_path):
    paths = _paths(tmp_path)
    path = paths.processing / "retry.json"
    payload = _payload("retry", due=time.time() + 600)
    request_worker.mark_pending_retry_wait(payload, path)
    assert payload["admission_wait_reason"] == "retry_backoff"
    assert payload["admission_wait_count"] == 1
    assert payload["admission_wait_at"] > 0
    request_worker.mark_pending_retry_wait(payload, path)
    assert payload["admission_wait_count"] == 1


def test_discovery_wait_writer_cannot_restore_claimed_count0_request(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from agent_py_agent.agent.gateway_parts import queue_service

    paths = _paths(tmp_path)
    pending = paths.inbox / "legacy-retry.json"
    due = time.time() + 1
    _write(pending, _payload(pending.stem, due=due))
    discovered, before_move, writer_ready, moved, run_writer, run_move, resume_write = (Event() for _ in range(7))
    move = queue_service.move_pending_request
    update = io._updated_json_dict
    turn = request_worker.gateway_turn_transition
    submitted = []

    def after_discovery(path, payload):
        discovered.set()
        assert run_writer.wait(5)
        request_worker.record_discovered_ready_retry(paths, path, payload)

    def wait_before_move(source, target, *args):
        if source == pending:
            before_move.set()
            assert run_move.wait(5)
        result = move(source, target, *args)
        if source == pending:
            moved.set()
        return result

    def trace_update(updater, payload):
        updated = update(updater, payload)
        if updated.get("admission_wait_reason") == "retry_backoff":
            writer_ready.set()
            assert resume_write.wait(5)
        return updated

    def trace_turn(*args, **kwargs):
        writer_ready.set()
        return turn(*args, **kwargs)

    monkeypatch.setattr(queue_service, "move_pending_request", wait_before_move)
    monkeypatch.setattr(io, "_updated_json_dict", trace_update)
    monkeypatch.setattr(request_worker, "gateway_turn_transition", trace_turn)
    monkeypatch.setattr(request_worker, "admission", request_worker.GatewayAdmission())
    monkeypatch.setattr(request_worker, "GATEWAY_DISPATCH_LOCK_WAIT_SECONDS", 5)
    scan_gate = request_worker.GatewayInboxScanGate()
    scan_gate.ready_reconcile_in_background = True
    with ThreadPoolExecutor(max_workers=2) as pool:
        maintenance = pool.submit(reconcile_ready_slice, paths.inbox, discovered_future=after_discovery)
        try:
            assert discovered.wait(5)
            Event().wait(max(0, due - time.time()) + 0.01)
            dispatch = pool.submit(
                request_worker.dispatch_pending_requests, paths, request_worker.AdmissionLimits(1, 2),
                lambda claim, *_: submitted.append(claim), scan_gate,
            )
            assert before_move.wait(5)
            run_writer.set()
            assert writer_ready.wait(5)
            run_move.set()
            assert moved.wait(5)
        finally:
            for event in (run_writer, run_move, resume_write):
                event.set()
        maintenance.result(timeout=5)
        assert dispatch.result(timeout=5) == 1
    assert len(submitted) == 1
    assert submitted[0].lease_epoch == 1
    assert submitted[0].path.is_file()
    assert not pending.exists()
