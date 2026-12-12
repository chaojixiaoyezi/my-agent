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


def _feishu(index):
    return OwnerIdentity.provider_user("feishu", f"ou_window_{index}")


def _serve_pages(monkeypatch, pages):
    monkeypatch.setattr(worker, "_ready_dispatch_page", lambda *a, **k: (pages.pop(0) if pages else [], False, ()))


def _next_page(dispatcher, pages, rows):
    pages.append(rows)
    dispatcher._scan_gate.mark_ready_index_changed()


@pytest.mark.parametrize("owner", [_LOCAL, _REMOTE])
def test_claim_window_starts_small_halves_on_busy_and_regrows(tmp_path, monkeypatch, owner):
    monkeypatch.setattr(gateway_loops, "derived_at_least", lambda key, floor: floor)
    d = _dispatcher(tmp_path, monkeypatch)
    claims = d._scan_gate.claims
    start = gateway_loops.GATEWAY_READY_WORKERS_FLOOR_COUNT
    pages, attempts, executions, waits = [], [], [], []
    release = Event()

    def claim(paths, path, **kwargs):
        attempts.append(path.stem)
        if path.stem.startswith("hold"):
            release.wait(3)
            return None
        if path.stem.startswith("busy"):
            raise worker.GatewayLockDeadlineExpired("record busy")
        return SimpleNamespace(request_id=path.stem, contended=path.stem.startswith("stale"))

    def submit(claim, user, conversation):
        executions.append(claim.request_id)
        worker.admission.release(user, conversation_key=conversation)

    _serve_pages(monkeypatch, pages)
    monkeypatch.setattr(worker, "claim_request", claim)
    monkeypatch.setattr(worker, "_record_admission_wait", lambda r, *, reason: waits.append((r.path.stem, reason)))
    monkeypatch.setattr(d, "_submit", submit)
    try:
        _next_page(d, pages, [_ask(d.paths, _feishu(i), f"hold{i}", f"room{i}") for i in range(2 * start)])
        _drive(d, lambda: len(attempts) >= start)
        for _ in range(5):
            d.tick()
            time.sleep(0.01)
        # 在途认领受窗口约束，从就绪池规模起步，不按执行位上限一次扇出。
        assert len(attempts) == start < 2 * start <= d._scan_gate.claims._capacity
        release.set()
        _drive(d, lambda: len(attempts) == 2 * start and not claims._pending)
        _next_page(d, pages, [_ask(d.paths, owner, "busy0", "busy-room")])
        _drive(d, lambda: "busy0" in attempts and not claims._pending)
        busy = claims._window
        _next_page(d, pages, [_ask(d.paths, owner, "ok0", "ok-room0"), _ask(d.paths, _feishu(90), "ok1", "ok-room1")])
        _drive(d, lambda: {"ok0", "ok1"} <= set(executions) and not claims._pending)
        regrown = claims._window
        _next_page(d, pages, [_ask(d.paths, owner, "stale0", "stale-room")])
        _drive(d, lambda: "stale0" in executions and not claims._pending)
        assert (busy, regrown, claims._window) == (start // 2, min(start, start // 2 + 2), min(start, start // 2 + 2) // 2)
        assert not waits  # 锁忙只延后本条，不写等待原因。
        assert "stale0.json" in claims._moved
    finally:
        release.set()
        d.shutdown()
    assert worker.admission.snapshot()["total"] == 0


@pytest.mark.parametrize("owner", [_LOCAL, _REMOTE])
def test_own_stale_moves_do_not_withhold_a_later_arrival(tmp_path, owner):
    from agent_py_agent.agent.gateway_parts import request_ready_index as ready_index
    from agent_py_agent.agent.gateway_parts.io import write_gateway_request

    paths = gateway_paths_from_root(tmp_path / "gateway")
    worker.ensure_gateway_folders(paths)
    for i in range(20):
        write_gateway_request(paths, _ask(paths, _LOCAL if i % 5 == 0 else _feishu(i), f"burst{i:02d}", f"room{i}").payload)
    for _ in range(50):
        if not ready_index.reconcile_ready_slice(paths.inbox):
            break
    moved = []
    for i in range(18):
        # 投影锁忙时的认领回退：原件已移到 processing，干净索引行留成陈旧行，目录变化未登记。
        name = f"burst{i:02d}.json"
        (paths.inbox / name).replace(paths.processing / name)
        moved.append(name)
    write_gateway_request(paths, _ask(paths, owner, "late", "late-room").payload)
    gate = worker.GatewayInboxScanGate()
    gate.ready_reconcile_in_background = True
    gate.moved_names = frozenset(moved)
    seen = set()
    for _ in range(5):
        requests, _, _ = worker._ready_dispatch_page(paths, gate, include_pins=True)
        seen.update(request.path.stem for request in requests)
        if "late" in seen:
            break
    assert "late" in seen
    assert not seen & {name[:-5] for name in moved}


@pytest.mark.parametrize("stage", ["page_read_wedged", "claim_wedged"])
def test_wedged_page_read_or_claim_is_reported(tmp_path, monkeypatch, stage):
    from agent_py_agent.agent.gateway_parts.loop_health import (
        evaluate_dispatcher_stall,
        loop_health,
    )

    d = _dispatcher(tmp_path, monkeypatch)
    entered, release = Event(), Event()
    rows = [_ask(d.paths, _REMOTE if stage == "claim_wedged" else _LOCAL, "wedged", "room")]

    def read(*args, **kwargs):
        if stage == "page_read_wedged":
            entered.set()
            release.wait(5)
        return list(rows), False, ()

    def claim(paths, path, **kwargs):
        entered.set()
        release.wait(5)
        return None

    monkeypatch.setattr(worker, "_ready_dispatch_page", read)
    monkeypatch.setattr(worker, "claim_request", claim)
    loop_health.reset()
    loop_health.mark_started()
    try:
        deadline = time.monotonic() + 3
        while not entered.is_set() and time.monotonic() < deadline:
            gateway_loops._guarded_dispatch_tick(d)
            time.sleep(0.005)
        assert entered.is_set()
        time.sleep(0.3)
        for _ in range(3):
            gateway_loops._guarded_dispatch_tick(d)
        verdict = evaluate_dispatcher_stall(loop_health.snapshot(), stall_timeout_s=0.2, pending_count=1)
        assert (verdict["dispatcher_stalled"], verdict["dispatcher_stall_reason"]) == (True, stage)
        # 新原因只在卡住时出现；/status 与心跳不多出字段。
        assert not {"dispatch_page_read_started_monotonic", "dispatch_claim_started_monotonic"} & set(verdict)
        assert not evaluate_dispatcher_stall(loop_health.snapshot(), stall_timeout_s=60, pending_count=1)["dispatcher_stalled"]
    finally:
        release.set()
        d.shutdown()
        loop_health.reset()


@pytest.mark.parametrize("owner", [_LOCAL, _REMOTE])
def test_one_claim_error_keeps_collecting_and_reports_per_item(tmp_path, monkeypatch, owner):
    d = _dispatcher(tmp_path, monkeypatch)
    claims = d._scan_gate.claims
    pages = [[_ask(d.paths, owner, "boom", "one"), _ask(d.paths, owner, "ok", "two")]]
    errors, executions = [], []

    def claim(paths, path, **kwargs):
        if path.stem == "boom":
            raise RuntimeError("one request failed")
        return SimpleNamespace(request_id=path.stem)

    def submit(claim, user, conversation):
        executions.append(claim.request_id)
        worker.admission.release(user, conversation_key=conversation)

    _serve_pages(monkeypatch, pages)
    monkeypatch.setattr(worker, "claim_request", claim)
    monkeypatch.setattr(worker.side_effect_logging, "_report_gateway_side_effect_error",
                        lambda site, key, exc: errors.append((site, key)))
    monkeypatch.setattr(d, "_submit", submit)
    try:
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not (
                len(claims._pending) == 2 and all(item.future and item.future.done() for item in claims._pending.values())):
            d.tick()
            time.sleep(0.005)
        assert list(claims._pending) == ["boom", "ok"]
        d.tick()
        assert d.tick_failed  # 本拍记失败，但其余完成项照常收取。
        assert not claims._pending and claims._reserved == 0 and not claims._conversations
        assert errors == [("dispatch_claim", "boom")] and executions == ["ok"]
    finally:
        d.shutdown()
    assert worker.admission.snapshot()["total"] == 0


@pytest.mark.parametrize("owner", [_LOCAL, _REMOTE])
def test_sequencer_retry_is_busy_without_wait_reason(tmp_path, monkeypatch, owner):
    d = _dispatcher(tmp_path, monkeypatch)
    waits, posted = [], []
    scheduler = SimpleNamespace(sequencer=SimpleNamespace(decide=lambda candidate: SimpleNamespace(action="retry")),
                                post=posted.append)
    monkeypatch.setattr(worker, "gateway_conversation_scheduler", lambda paths: scheduler)
    monkeypatch.setattr(worker, "_record_admission_wait", lambda r, *, reason: waits.append(reason))
    monkeypatch.setattr(worker, "claim_request", lambda *a, **k: pytest.fail("retry must not claim"))
    try:
        request = _ask(d.paths, owner, "contended", "room")
        assert worker._admit_and_submit(d.paths, request, (d.limits, d._submit)) == "busy"
        assert waits == [] and posted == []
    finally:
        d.shutdown()
    assert worker.admission.snapshot()["total"] == 0


def _until(predicate):
    deadline = time.monotonic() + 3
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.002)
    assert predicate()


def _occupy_pool(pool, release):
    entered = []

    def slice_body():
        entered.append(True)
        deadline = time.monotonic() + 8
        while not release and time.monotonic() < deadline:
            time.sleep(0.01)

    for _ in range(pool._max_workers):
        pool.submit(slice_body)
    _until(lambda: len(entered) == pool._max_workers)


@pytest.mark.parametrize("owner", [_LOCAL, _REMOTE])
@pytest.mark.parametrize("counted", [False, True])
def test_r2_saturated_pool_keeps_dispatching(tmp_path, monkeypatch, owner, counted):
    from agent_py_agent.agent.gateway_parts.loop_health import (
        evaluate_dispatcher_stall,
        loop_health,
    )

    d = _dispatcher(tmp_path, monkeypatch)
    claims = d._scan_gate.claims
    claims._window = 1
    requeued = _ask(d.paths, owner, "requeued", "original")
    requeued.payload["requeued_at"] = time.time()
    pages = [[requeued]]
    _serve_pages(monkeypatch, pages)
    attempts, waits, release = [], [], []

    def claim(paths, path, **kwargs):
        attempts.append(path.stem)
        return None

    monkeypatch.setattr(worker, "claim_request", claim)
    monkeypatch.setattr(worker, "_record_admission_wait", lambda r, *, reason: waits.append((r.path.stem, reason)))
    loop_health.reset()
    loop_health.mark_started()
    try:
        _occupy_pool(d._executor, release)
        if counted:
            claims._running_bodies = lambda: claims._capacity
        else:
            # 模拟取样后最后一个空闲工位被正文抢走。
            monkeypatch.setattr(d._executor, "saturated", lambda: False, raising=False)
        _drive(d, lambda: bool(attempts or claims._pending))
        if not counted:
            assert claims._pending["requeued"].started == 0
        claims._running_bodies = lambda: claims._capacity
        _next_page(d, pages, [_ask(d.paths, _LOCAL, "local", "two"), _ask(d.paths, _feishu(3), "remote", "three")])
        time.sleep(0.25)
        for _ in range(12):
            gateway_loops._guarded_dispatch_tick(d)
            time.sleep(0.005)
        verdict = evaluate_dispatcher_stall(loop_health.snapshot(), stall_timeout_s=0.2, pending_count=3)
        assert (attempts, sorted(waits), verdict["dispatcher_stall_reason"]) == (
            ["requeued"], [("local", "executor_capacity"), ("remote", "executor_capacity")], "")
        assert not claims._pending and not claims._reserved and not claims._conversations
    finally:
        release.append(True)
        d.shutdown()
        loop_health.reset()
    assert attempts == ["requeued"] and worker.admission.snapshot()["total"] == 0


@pytest.mark.parametrize("owner", [_LOCAL, _REMOTE])
def test_r2_publish_during_empty_read_rewakes_dispatcher(tmp_path, monkeypatch, owner):
    d = _dispatcher(tmp_path, monkeypatch)
    gate = d._scan_gate
    entered, release, wakes, attempts = [], [], [], []
    gate.claims.wake = lambda: wakes.append(True)

    def read(*args, **kwargs):
        entered.append(True)
        if len(entered) == 1:
            _until(lambda: release)
            return [], False, ()
        return ([_ask(d.paths, owner, "late", "room")] if len(entered) == 2 else []), False, ()

    monkeypatch.setattr(worker, "_ready_dispatch_page", read)
    monkeypatch.setattr(worker, "claim_request", lambda paths, path, **kw: attempts.append(path.stem))
    try:
        d.tick()
        _until(lambda: entered)
        gate.mark_ready_index_changed()
        d.tick()
        assert len(entered) == 1 and not wakes
        release.append(True)
        _until(lambda: wakes)
        assert gate._ready_index_changed.is_set()
        _drive(d, lambda: attempts)
        assert attempts == ["late"]
    finally:
        release.append(True)
        d.shutdown()


@pytest.mark.parametrize("owner", [_LOCAL, _REMOTE])
def test_r2_busy_ready_pool_does_not_own_the_page(tmp_path, monkeypatch, owner):
    d = _dispatcher(tmp_path, monkeypatch)
    release, attempts = [], []
    pages = [[_ask(d.paths, owner, "new", "room")]]
    _serve_pages(monkeypatch, pages)
    monkeypatch.setattr(worker, "claim_request", lambda paths, path, **kw: attempts.append(path.stem))
    try:
        _occupy_pool(d._ready_executor, release)
        if owner == _REMOTE:
            monkeypatch.setattr(d._ready_executor, "saturated", lambda: False, raising=False)
        d.tick()
        assert not d._scan_gate.claims.page_read_started
        time.sleep(0.25)
        _drive(d, lambda: attempts)
        assert attempts == ["new"]
    finally:
        release.append(True)
        d.shutdown()


@pytest.mark.parametrize("owner", [_LOCAL, _REMOTE])
def test_r2_more_stale_moves_than_body_slots(tmp_path, monkeypatch, owner):
    from agent_py_agent.agent.gateway_parts import request_ready_index as index
    from agent_py_agent.agent.gateway_parts.io import write_gateway_request

    d = _dispatcher(tmp_path, monkeypatch)
    claims = d._scan_gate.claims
    count = claims._capacity + 2 * index._READY_WRITE_BATCH_ENTRIES
    rows = [_ask(d.paths, _feishu(i), f"early{i:03}", f"room{i}") for i in range(count)]
    for row in rows:
        write_gateway_request(d.paths, row.payload)
    for _ in range(count):
        if not index.reconcile_ready_slice(d.paths.inbox):
            break
    moved = []

    def move(paths, path, **kwargs):
        path.replace(paths.processing / path.name)
        moved.append(path.name)
        return SimpleNamespace(request_id=path.stem, contended=True)

    def submit(claim, user, conversation):
        worker.admission.release(user, conversation_key=conversation)

    try:
        with monkeypatch.context() as patch:
            _serve_pages(patch, [rows])
            patch.setattr(worker, "claim_request", move)
            patch.setattr(d, "_submit", submit)
            _drive(d, lambda: len(moved) == count and not claims._pending)
        assert len(set(moved)) == count
        write_gateway_request(d.paths, _ask(d.paths, owner, "late", "other").payload)
        gate = worker.GatewayInboxScanGate()
        gate.ready_reconcile_in_background = True
        gate.moved_names = frozenset(claims._moved)
        for _ in range(8):
            requests, _, _ = worker._ready_dispatch_page(d.paths, gate, include_pins=True)
            if any(row.path.stem == "late" for row in requests):
                break
        assert [row.path.stem for row in requests] == ["late"]
    finally:
        d.shutdown()


@pytest.mark.parametrize("scanned", [True, False])
def test_r3_pending_starved_baseline_is_last_real_scan(tmp_path, monkeypatch, scanned):
    from agent_py_agent.agent.gateway_parts.loop_health import (
        evaluate_dispatcher_stall,
        loop_health,
    )

    d = _dispatcher(tmp_path, monkeypatch)
    release = []
    loop_health.reset()
    loop_health.mark_started()
    try:
        _occupy_pool(d._ready_executor, release)
        monkeypatch.setattr(d._ready_executor, "saturated", lambda: False)
        if scanned:
            loop_health.note_dispatch_scan()
            time.sleep(0.25)
        gateway_loops._guarded_dispatch_tick(d)
        snapshot = loop_health.snapshot()
        assert not snapshot["dispatch_page_read_started_monotonic"]
        verdict = evaluate_dispatcher_stall(snapshot, stall_timeout_s=0.2, pending_count=1)
        assert "dispatch_page_submitted_monotonic" not in verdict
        if scanned:
            # 新投读页不续期：基线仍是上次真实扫描，反复慢失败的读页不能掩盖饥饿。
            assert verdict["dispatcher_stall_reason"] == "pending_starved"
        else:
            # 从未扫描时以当前页的提交时刻为基线，提交本身不持续续期。
            assert not verdict["dispatcher_stalled"], verdict["dispatcher_stall_reason"]
            time.sleep(0.25)
            assert evaluate_dispatcher_stall(snapshot, stall_timeout_s=0.2, pending_count=1)[
                "dispatcher_stall_reason"] == "pending_starved"
    finally:
        release.append(True)
        d.shutdown()
        loop_health.reset()
