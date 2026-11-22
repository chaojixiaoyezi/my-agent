"""持久就绪目录的领取、崩溃补偿和未来请求隔离。"""

from __future__ import annotations

import collections
import json
import os
import time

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

    def real_claim(paths, path, **options):
        claim_calls.append(path.name)
        return original_claim_read(paths, path, **options)

    monkeypatch.setattr(io, "read_json_snapshot", track)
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
    assert (paths.processing / "selected.json").is_file()
    assert not (paths.inbox / "selected.json").exists()
    print(f"L03 future={count} discovery_pages={pages} staging_s={census_start-created:.6f} discovery_s={census:.6f} "
          f"dispatch_ms={elapsed*1000:.3f} selected_payload_reads={sum(opened.values())} "
          f"future_payload_reads=0 canonical_claims={len(claim_calls)}")
