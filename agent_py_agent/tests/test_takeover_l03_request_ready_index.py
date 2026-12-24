"""持久就绪目录的领取、崩溃补偿和未来请求隔离。"""

from __future__ import annotations

import collections
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from threading import Event

import pytest

from agent_py_agent.agent.gateway_parts import io, request_ready_index, request_worker
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
from agent_py_agent.agent.gateway_parts.request_ready_index import (
    pending_ready_change,
    reconcile_ready_slice,
    select_ready_requests,
)
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

KEPT_VIEW = False


@pytest.fixture(autouse=True)
def _legacy_disk_layout():
    with kept_files.writable_process_scope(False):
        yield


def _paths(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    request_worker.ensure_gateway_folders(paths)
    return paths


def _payload(name, *, due=0, **extra):
    return {"id": name, "kind": "ask", "status": "pending", "user_id": name,
            "created_at": 1.0, "not_before_at": due, **extra}


def _write(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.fixture
def deterministic_dispatch_window(monkeypatch):
    monkeypatch.setattr(request_worker, "GATEWAY_DISPATCH_LOCK_WAIT_SECONDS", 0.5)


def test_ready_witness_sampling_does_not_create_missing_processing_directory(tmp_path):
    paths = _paths(tmp_path)
    paths.processing.rmdir()
    assert request_ready_index.pending_ready_directory_stamp(paths.inbox / "request.json") is None
    assert not paths.processing.exists()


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


@pytest.mark.parametrize("indexed_successor", [False, True])
@pytest.mark.parametrize("waiting", ["future", "history"])
@pytest.mark.usefixtures("deterministic_dispatch_window")
def test_dirty_predecessor_pins_before_due_and_history_filters(tmp_path, monkeypatch, waiting, indexed_successor):
    paths = _paths(tmp_path)
    conversation = {"channel": "feishu", "canonical_user_id": "fs", "channel_conversation_id": "chat"}
    predecessor = paths.inbox / "predecessor.json"
    successor = paths.inbox / "successor.json"
    successor_payload = _payload("successor", conversation=conversation, created_at=2.0)
    blocked = ({"due": time.time() + 600} if waiting == "future"
               else {"history_preparation_episode": {"status": "waiting"}})
    payload = _payload(
        predecessor.stem, conversation=conversation, lease_epoch=7, **blocked,
        pending_admission_attempt={
            "request_id": predecessor.stem, "execution_attempt_id": "first-attempt", "lease_epoch": 7,
        },
    )
    with pytest.raises(RuntimeError, match="interrupted confirmation"):
        with pending_ready_change(predecessor, payload):
            _write(predecessor, payload)
            raise RuntimeError("interrupted confirmation")
    if indexed_successor:
        successor_payload.update(lease_epoch=8, pending_admission_attempt={
            "request_id": successor.stem, "execution_attempt_id": "later-attempt", "lease_epoch": 8,
        })
        io.write_json_file_atomic(successor, successor_payload)
    else:
        _write(successor, successor_payload)
    other = paths.inbox / "local-ready.json"
    local = {"channel": "local", "canonical_user_id": "local/main", "channel_conversation_id": "main"}
    io.write_json_file_atomic(other, _payload(other.stem, conversation=local))
    monkeypatch.setattr(
        request_ready_index, "directory_page",
        lambda *_args, **_kwargs: ((predecessor.name, successor.name, other.name), "", True),
    )
    monkeypatch.setattr(request_worker, "admission", request_worker.GatewayAdmission())
    gate = request_worker.GatewayInboxScanGate()
    gate.ready_reconcile_in_background = True
    submitted = []
    assert request_worker.dispatch_pending_requests(
        paths, request_worker.AdmissionLimits(8, 32), lambda claim, *_: submitted.append(claim.request_id), gate,
    ) == 1
    assert submitted == [other.stem]
    assert successor.is_file()
    assert request_worker.admission.conversation_pins()[request_worker.request_conversation_key(payload)] == (
        request_worker.ConversationPin(predecessor.stem, 7, "", "first-attempt")
    )


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.usefixtures("deterministic_dispatch_window")
def test_background_dispatch_waits_for_cross_page_unknown_predecessor(tmp_path, monkeypatch, published):
    paths = _paths(tmp_path)
    local = {"channel": "local", "canonical_user_id": "local/main", "channel_conversation_id": "main"}
    successor = paths.inbox / "successor.json"
    unrelated = paths.inbox / "other-feishu.json"
    predecessor = paths.inbox / "unindexed-predecessor.json"
    write = io.write_json_file_atomic if published else _write
    write(successor, _payload(successor.stem, conversation=local, created_at=2.0))
    write(unrelated, _payload(unrelated.stem, conversation={
        "channel": "feishu", "canonical_user_id": "fs", "channel_conversation_id": "chat",
    }))
    if published:
        while reconcile_ready_slice(paths.inbox):
            pass
    else:
        # 建库但不发表前驱，测试只在原件中的会话身份。
        with pending_ready_change(successor, None):
            pass
    _write(predecessor, _payload(
        predecessor.stem, due=time.time() + 600, conversation=local, lease_epoch=2,
        pending_admission_attempt={
            "request_id": predecessor.stem, "execution_attempt_id": "old-attempt", "lease_epoch": 2,
        },
    ))
    pages = {
        "": ((successor.name, unrelated.name, *(f"metadata-{i}" for i in
                                               range(request_ready_index._READY_WRITE_BATCH_ENTRIES - 2))), "next", False),
        "next": ((predecessor.name,), "", True),
    }
    monkeypatch.setattr(request_ready_index, "directory_page", lambda _inbox, cookie, **_kwargs: pages[cookie])
    monkeypatch.setattr(request_worker, "admission", request_worker.GatewayAdmission())
    gate = request_worker.GatewayInboxScanGate()
    gate.ready_reconcile_in_background = True
    submitted = []
    limits = request_worker.AdmissionLimits(8, 32)

    def submit(claim, *_):
        submitted.append(claim.request_id)

    assert request_worker.dispatch_pending_requests(paths, limits, submit, gate) == 0
    assert not submitted
    assert request_worker.dispatch_pending_requests(paths, limits, submit, gate) == 1
    assert submitted == [unrelated.stem]
    assert successor.is_file()
    assert request_worker.admission.conversation_pins()[request_worker.request_conversation_key({
        "conversation": local,
    })] == request_worker.ConversationPin(predecessor.stem, 2, "", "old-attempt")


@pytest.mark.usefixtures("deterministic_dispatch_window")
@pytest.mark.parametrize("native_cursor", [False, True])
@pytest.mark.parametrize("blocked_channel", ["local", "feishu"])
def test_background_dispatch_and_sweep_finish_during_managed_churn(tmp_path, monkeypatch, native_cursor, blocked_channel):
    local = {
        "user_id": "local/main",
        "conversation": {"channel": "local", "canonical_user_id": "local/main", "channel_conversation_id": "main"},
        REQUEST_OWNER_KEY: asdict(OwnerIdentity.local_main()),
    }
    feishu = {
        "user_id": "ou_ready_churn",
        "conversation": {"channel": "feishu", "canonical_user_id": "ou_ready_churn",
                         "channel_conversation_id": "oc_ready_churn"},
        "metadata": {"channel": "feishu"},
        REQUEST_OWNER_KEY: asdict(OwnerIdentity.provider_user("feishu", "ou_ready_churn")),
    }
    blocked, unrelated = (local, feishu) if blocked_channel == "local" else (feishu, local)
    future = time.time() + 600
    page_size = request_ready_index._READY_WRITE_BATCH_ENTRIES
    limits = request_worker.AdmissionLimits(8, 32)
    native_directory_page = request_ready_index.directory_page

    for lane in (False, True):
        paths = _paths(tmp_path / ("lane" if lane else "dispatcher"))
        monkeypatch.setattr(request_worker, "admission", request_worker.GatewayAdmission())
        gate = request_worker.GatewayInboxScanGate()
        gate.ready_reconcile_in_background = True
        submitted = []
        for index in range(page_size * 3):
            io.write_gateway_request(paths, _payload(f"future-{index}", due=future, **(local, feishu)[index % 2]))
        io.write_gateway_request(paths, _payload("successor", created_at=2.0, **blocked))
        io.write_gateway_request(paths, _payload("unrelated", **unrelated))
        predecessor = _payload("predecessor", due=future, lease_epoch=2, **blocked,
                               pending_admission_attempt={
                                   "request_id": "predecessor", "execution_attempt_id": "old-attempt", "lease_epoch": 2,
                               })
        _write(paths.inbox / "predecessor.json", predecessor)
        names = ("successor.json", "unrelated.json", *(f"future-{index}.json" for index in range(page_size * 3)),
                 "predecessor.json")
        pages = []

        def directory_page(_inbox, cookie, *, limit):
            pages.append(cookie)
            if native_cursor:
                return native_directory_page(_inbox, cookie, limit=limit)
            start = int(cookie or 0)
            stop = start + limit
            return names[start:stop], str(stop), stop >= len(names)

        monkeypatch.setattr(request_ready_index, "directory_page", directory_page)
        for tick in range(16):
            io.write_gateway_request(paths, _payload(f"churn-{tick}", due=future, **(local, feishu)[tick % 2]))
            if lane:
                reconcile_ready_slice(paths.inbox, deadline=time.monotonic() + 0.5)
                with request_ready_index.private_projection_connection(
                    request_ready_index._database(paths.inbox), read_only=True,
                ) as db:
                    if db.execute("SELECT stamp, complete FROM sweep WHERE id=1").fetchone() != (
                        request_ready_index._inbox_stamp(paths.inbox), 1,
                    ):
                        continue
            request_worker.dispatch_pending_requests(
                paths, limits, lambda claim, *_: submitted.append(claim.request_id), gate,
            )
            assert (paths.inbox / "successor.json").is_file()
            if submitted:
                break

        assert len(set(pages)) >= 3
        assert submitted == ["unrelated"], f"lane={lane}"
        assert request_worker.admission.conversation_pins()[request_worker.request_conversation_key(predecessor)] == (
            request_worker.ConversationPin("predecessor", 2, "", "old-attempt")
        )


@pytest.mark.usefixtures("deterministic_dispatch_window")
def test_background_dispatch_restarts_after_untracked_insert_behind_cookie(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    local = {"channel": "local", "canonical_user_id": "local/main", "channel_conversation_id": "main"}
    feishu = {"channel": "feishu", "canonical_user_id": "feishu:chat:scoped", "channel_conversation_id": "scoped"}
    future = time.time() + 600
    io.write_gateway_request(paths, _payload("successor", conversation=local, created_at=2.0))
    io.write_gateway_request(paths, _payload("unrelated", conversation=feishu))
    predecessor = paths.inbox / "raw-predecessor.json"
    payload = _payload(predecessor.stem, due=future, conversation=local, lease_epoch=2,
                       pending_admission_attempt={
                           "request_id": predecessor.stem, "execution_attempt_id": "old-attempt", "lease_epoch": 2,
                       })

    def directory_page(_inbox, cookie, *, limit):
        if cookie:
            return (), "", True
        names = ("successor.json", "unrelated.json")
        if predecessor.is_file():
            names += (predecessor.name,)
        return (*names, *(f"metadata-{index}" for index in range(limit - len(names)))), "next", False

    monkeypatch.setattr(request_ready_index, "directory_page", directory_page)
    monkeypatch.setattr(request_worker, "admission", request_worker.GatewayAdmission())
    gate = request_worker.GatewayInboxScanGate()
    gate.ready_reconcile_in_background = True
    submitted = []

    def tick(index):
        io.write_gateway_request(paths, _payload(f"churn-{index}", due=future, conversation=feishu))
        return request_worker.dispatch_pending_requests(
            paths, request_worker.AdmissionLimits(8, 32), lambda claim, *_: submitted.append(claim.request_id), gate,
        )

    assert tick(0) == 0
    _write(predecessor, payload)
    assert tick(1) == 0
    assert tick(2) == 0
    assert tick(3) == 1
    assert submitted == ["unrelated"]
    assert (paths.inbox / "successor.json").is_file()


def test_reverse_managed_publication_preserves_live_registration_and_joins_coverage(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    local = {"channel": "local", "canonical_user_id": "local/main", "channel_conversation_id": "main"}
    feishu = {"channel": "feishu", "canonical_user_id": "feishu:chat:scoped", "channel_conversation_id": "scoped"}
    future = time.time() + 600
    io.write_gateway_request(paths, _payload("seed", due=future, conversation=local))
    while reconcile_ready_slice(paths.inbox):
        pass
    initial = request_ready_index._inbox_stamp(paths.inbox)
    scan = request_ready_index._ready_scan_start(paths.inbox, initial, deadline=None)
    database = request_ready_index._database(paths.inbox)
    registered, resume = Event(), Event()
    original = io.write_private_json_file_atomic_no_newline_unlocked

    def pause_outer(path, payload, **options):
        if path == paths.inbox / "outer.json":
            registered.set()
            assert resume.wait(5)
        return original(path, payload, **options)

    monkeypatch.setattr(io, "write_private_json_file_atomic_no_newline_unlocked", pause_outer)
    with ThreadPoolExecutor(max_workers=1) as executor:
        outer = executor.submit(io.write_gateway_request, paths, _payload("outer", due=future, conversation=local))
        try:
            assert registered.wait(5)
            io.write_gateway_request(paths, _payload("inner", due=future, conversation=feishu))
            reconcile_ready_slice(paths.inbox, deadline=time.monotonic() + 0.5)
            latest = request_ready_index._inbox_stamp(paths.inbox)
            with request_ready_index.private_projection_connection(database, read_only=True) as db:
                assert db.execute("SELECT dirty FROM requests WHERE name='outer.json'").fetchone() == (1,)
                assert not request_ready_index._managed_scan_covered(db, paths.inbox, scan, latest)
        finally:
            resume.set()
        assert outer.result(timeout=5) == paths.inbox / "outer.json"

    latest = request_ready_index._inbox_stamp(paths.inbox)
    with request_ready_index.private_projection_connection(database, read_only=True) as db:
        assert db.execute("SELECT dirty FROM requests WHERE name='outer.json'").fetchone() == (0,)
        assert request_ready_index._managed_scan_covered(db, paths.inbox, scan, latest)


def test_relaxed_sweep_audit_revisits_raw_file_hidden_during_managed_write(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    conversation = {"channel": "local", "canonical_user_id": "local/main", "channel_conversation_id": "main"}
    future = time.time() + 600
    successor = io.write_gateway_request(paths, _payload("successor", conversation=conversation, created_at=2.0))
    predecessor = paths.inbox / "raw-predecessor.json"
    original = io.write_private_json_file_atomic_no_newline_unlocked

    def write_overlap(path, payload, **options):
        if path == paths.inbox / "managed.json":
            _write(predecessor, _payload(predecessor.stem, due=future, conversation=conversation, lease_epoch=2,
                                        pending_admission_attempt={
                                            "request_id": predecessor.stem, "execution_attempt_id": "old-attempt",
                                            "lease_epoch": 2,
                                        }))
        return original(path, payload, **options)

    def directory_page(_inbox, cookie, *, limit):
        if cookie:
            return (), "", True
        if predecessor.is_file():
            return (predecessor.name, successor.name), "", True
        return (successor.name,), "next", False

    monkeypatch.setattr(io, "write_private_json_file_atomic_no_newline_unlocked", write_overlap)
    monkeypatch.setattr(request_ready_index, "directory_page", directory_page)
    assert reconcile_ready_slice(paths.inbox, deadline=time.monotonic() + 0.5)
    io.write_gateway_request(paths, _payload("managed", due=future, conversation=conversation))
    reconcile_ready_slice(paths.inbox, deadline=time.monotonic() + 0.5)
    database = request_ready_index._database(paths.inbox)
    with request_ready_index.private_projection_connection(database) as db:
        assert db.execute("SELECT stamp, complete FROM sweep WHERE id=1").fetchone() == (
            request_ready_index._inbox_stamp(paths.inbox), 1,
        )
        assert db.execute("SELECT name FROM requests WHERE name=?", (predecessor.name,)).fetchone() is None
        db.execute("UPDATE audit SET name='', next_at=0 WHERE id=1")

    reconcile_ready_slice(paths.inbox, deadline=time.monotonic() + 0.5)
    assert select_ready_requests(paths.inbox, include_pins=True).blocked_names == {successor.name}


@pytest.mark.usefixtures("deterministic_dispatch_window")
def test_managed_enqueue_and_claim_preserve_completed_multi_page_coverage(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    for index in range(request_ready_index._READY_WRITE_BATCH_ENTRIES * 2):
        io.write_gateway_request(paths, _payload(f"future-{index}", due=time.time() + 600))
    while reconcile_ready_slice(paths.inbox):
        pass
    original_sweep = request_ready_index._inbox_stamp(paths.inbox)

    monkeypatch.setattr(request_worker, "admission", request_worker.GatewayAdmission())
    gate = request_worker.GatewayInboxScanGate()
    gate.ready_reconcile_in_background = True
    submitted = []

    def unexpected_directory_walk(*_args, **_kwargs):
        with request_ready_index.private_projection_connection(
            request_ready_index._database(paths.inbox), read_only=True,
        ) as db:
            stamp, complete = db.execute("SELECT stamp, complete FROM sweep WHERE id=1").fetchone()
            dirty = db.execute("SELECT name FROM requests WHERE dirty=1").fetchall()
        pytest.fail(f"submitted={submitted}, indexed={stamp}/{complete}, current="
                    f"{request_ready_index._inbox_stamp(paths.inbox)}, dirty={dirty}, "
                    f"hints={request_ready_index._peek_coalesced_ready_names(paths.inbox, limit=16)}")

    monkeypatch.setattr(request_ready_index, "directory_page", unexpected_directory_walk)
    for channel, user in (("local", "local/main"), ("feishu", "fs")):
        name = f"{channel}-ready"
        io.write_gateway_request(paths, _payload(name, conversation={
            "channel": channel, "canonical_user_id": user, "channel_conversation_id": "main",
        }))
        assert request_worker.dispatch_pending_requests(
            paths, request_worker.AdmissionLimits(8, 32), lambda claim, *_: submitted.append(claim.request_id), gate,
        ) == 1
    assert submitted == ["local-ready", "feishu-ready"]
    with request_ready_index.private_projection_connection(
        request_ready_index._database(paths.inbox), read_only=True,
    ) as db:
        assert db.execute("SELECT stamp FROM sweep WHERE id=1").fetchone() == (original_sweep,)
        coverage, *_ = request_ready_index._managed_directory_chains(db)
        assert coverage.head == request_ready_index._inbox_stamp(paths.inbox)
        assert coverage.expires > time.time()


def test_background_sweep_still_discovers_raw_insert_overlapping_managed_hint(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    while reconcile_ready_slice(paths.inbox):
        pass
    conversation = {"channel": "local", "canonical_user_id": "local/main", "channel_conversation_id": "main"}
    successor = paths.inbox / "successor.json"
    write = io.write_private_json_file_atomic_no_newline_unlocked

    def overlap(path, payload, **options):
        if path == successor:
            _write(paths.inbox / "raw-predecessor.json", _payload(
                "raw-predecessor", due=time.time() + 600, conversation=conversation, lease_epoch=1,
                pending_admission_attempt={
                    "request_id": "raw-predecessor", "execution_attempt_id": "raw-attempt", "lease_epoch": 1,
                },
            ))
        return write(path, payload, **options)

    monkeypatch.setattr(io, "write_private_json_file_atomic_no_newline_unlocked", overlap)
    io.write_gateway_request(paths, _payload(successor.stem, conversation=conversation, created_at=2.0))
    assert not select_ready_requests(paths.inbox, include_pins=True).pins
    while reconcile_ready_slice(paths.inbox):
        pass
    assert select_ready_requests(paths.inbox, include_pins=True).blocked_names == {successor.name}


@pytest.mark.usefixtures("deterministic_dispatch_window")
@pytest.mark.parametrize("coalesce", [False, True], ids=["direct", "coalesced"])
def test_requeue_invalidates_overlapping_managed_coverage(tmp_path, monkeypatch, coalesce):
    paths = _paths(tmp_path)
    conversation = {"channel": "local", "canonical_user_id": "local/main", "channel_conversation_id": "main"}
    predecessor = _payload(
        "predecessor", due=time.time() + 600, conversation=conversation, lease_epoch=2,
        pending_admission_attempt={
            "request_id": "predecessor", "execution_attempt_id": "first", "lease_epoch": 2,
        },
    )
    processing = paths.processing / "predecessor.json"
    io.write_json_file_atomic(processing, predecessor)
    while reconcile_ready_slice(paths.inbox):
        pass
    before = request_ready_index._inbox_stamp(paths.inbox)
    target = paths.inbox / processing.name
    before_sample = request_ready_index.pending_ready_directory_stamp(target)
    assert before_sample is not None
    write = io.write_private_json_file_atomic_no_newline_unlocked

    def overlap(path, payload, **options):
        if path == paths.inbox / "successor.json":
            with request_ready_index.coalesce_ready_notifications(paths.inbox):
                request_ready_index.move_pending_request(processing, target, predecessor, coalesce=coalesce)
        return write(path, payload, **options)

    unregister = request_ready_index.register_ready_dirty_waker(paths.inbox, lambda: None)
    try:
        monkeypatch.setattr(io, "write_private_json_file_atomic_no_newline_unlocked", overlap)
        io.write_gateway_request(paths, _payload("successor", conversation=conversation, created_at=2.0))
        after_sample = request_ready_index.pending_ready_directory_stamp(target)
        assert after_sample is not None and after_sample[1] != before_sample[1]
        with request_ready_index.private_projection_connection(
            request_ready_index._database(paths.inbox), read_only=True,
        ) as db:
            assert db.execute("SELECT stamp, complete FROM sweep WHERE id=1").fetchone() == (before, 1)
        assert request_ready_index._inbox_stamp(paths.inbox) != before
        monkeypatch.setattr(request_worker, "admission", request_worker.GatewayAdmission())
        gate = request_worker.GatewayInboxScanGate()
        gate.ready_reconcile_in_background = True
        assert request_worker.dispatch_pending_requests(
            paths, request_worker.AdmissionLimits(8, 32), lambda *_: pytest.fail("successor claimed ahead of requeue"),
            gate,
        ) == 0
        assert request_worker.admission.conversation_pins()[request_worker.request_conversation_key(predecessor)] == (
            request_worker.ConversationPin("predecessor", 2, "", "first")
        )
    finally:
        unregister()


def test_coalesced_requeue_witness_allows_two_mutators_to_overlap(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from agent_py_agent.agent.common import json_io

    paths = _paths(tmp_path)
    first_marker, finish_first = Event(), Event()
    first_worker = {}
    writer = json_io.write_private_json_file_atomic_no_newline_unlocked

    def overlap(path, payload, **options):
        writer(path, payload, **options)
        if path == paths.processing / ".request-ready.requeue" and not first_worker:
            first_worker["paused"] = True
            first_marker.set()
            assert finish_first.wait(5)

    for name in ("first", "second"):
        io.write_json_file_atomic(paths.processing / f"{name}.json", _payload(name))
    monkeypatch.setattr(json_io, "write_private_json_file_atomic_no_newline_unlocked", overlap)
    unregister = request_ready_index.register_ready_dirty_waker(paths.inbox, lambda: None)

    def requeue(name):
        source = paths.processing / f"{name}.json"
        target = paths.inbox / source.name
        request_ready_index.move_pending_request(source, target, _payload(name), coalesce=True)
        return target

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(requeue, "first")
            try:
                assert first_marker.wait(5)
                assert pool.submit(requeue, "second").result(timeout=5).is_file()
                assert not (paths.inbox / "first.json").exists()
            finally:
                finish_first.set()
            assert first.result(timeout=5).is_file()
    finally:
        unregister()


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

    def blocked(_paths, request, _lane, *, claims=None):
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
    original_read_report = request_worker.read_json_file_report if hasattr(request_worker, "read_json_file_report") else None
    from agent_py_agent.agent.gateway_parts import queue_service
    real_claim_report = queue_service.read_json_file_report

    def track_body(path, *args, **kwargs):
        if path.parent == paths.inbox and path.suffix == ".json":
            locked_body_reads[path.name] += 1
        return real_claim_report(path, *args, **kwargs)

    def real_claim(paths, path, **options):
        claim_calls.append(path.name)
        return original_claim_read(paths, path, **options)

    monkeypatch.setattr(io, "read_json_snapshot", track)
    monkeypatch.setattr(queue_service, "read_json_file_report", track_body)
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
