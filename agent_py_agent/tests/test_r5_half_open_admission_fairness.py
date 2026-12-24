"""R7-R4 回归测试：无跨会话半开单探针阻塞下，Gateway 头部满额不饿死后续空闲 owner，且跨页续扫保持公平。"""
from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends import provider_backoff as pb
from agent_py_agent.agent.gateway_parts import (
    queue_service,
    request_ready_index,
    request_worker,
)
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery_pending_index import projection_file_stamp
from agent_py_agent.agent.user_space import kept_files

KEPT_VIEW = False


@pytest.fixture(autouse=True)
def _legacy_disk_layout():
    with kept_files.writable_process_scope(False):
        yield


class _FakeClock:
    def __init__(self, initial: float = 10_000.0) -> None:
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now


def _make_paths(tmp_path):
    paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    request_worker.ensure_gateway_folders(paths)
    return paths


def _open_circuit(gate: pb.ProviderBackoff, key: str, *, clock: _FakeClock) -> tuple[float, int]:
    permit, wait = gate.acquire(key)
    assert permit is not None and wait == 0.0
    gate.finish(permit, outcome="failed")
    return clock.now + 30.0, 0


def _write_pending(
    paths,
    request_id: str,
    *,
    user_id: str,
    created_at: float,
    not_before_at: float,
    backoff_key: str,
    backoff_generation: int,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": request_id,
        "kind": "ask",
        "status": "pending",
        "user_id": user_id,
        "owner_id": user_id,
        "created_at": created_at,
        "not_before_at": not_before_at,
        "cancel_requested": False,
        "active_turn_recovery": {
            "schema_version": "gateway_active_turn_recovery.v1",
            "request_id": request_id,
            "attempt_id": f"att-{request_id}",
            "provider_admission_deferred": True,
            "provider_backoff_key": backoff_key,
            "provider_backoff_generation": backoff_generation,
        },
    }
    target = paths.inbox / f"{request_id}.json"
    with request_ready_index.pending_ready_change(target, payload):
        write_json_file_atomic(target, payload)
    return payload


def _saturate_user(admission: request_worker.GatewayAdmission, user_id: str, limit: int, global_limit: int) -> None:
    for _ in range(limit):
        assert admission.try_acquire(user_id, limit, global_limit)


def _setup_runtime(monkeypatch, clock: _FakeClock, gate: pb.ProviderBackoff) -> request_worker.GatewayAdmission:
    local_admission = request_worker.GatewayAdmission()
    time_proxy = SimpleNamespace(time=clock, monotonic=clock)
    monkeypatch.setattr(pb, "SHARED_PROVIDER_BACKOFF", gate)
    monkeypatch.setattr(queue_service, "time", time_proxy)
    monkeypatch.setattr(request_worker, "time", time_proxy)
    monkeypatch.setattr(request_worker, "admission", local_admission)
    return local_admission


def test_half_open_blocked_head_owner_does_not_starve_eligible_owners(tmp_path, monkeypatch):
    clock = _FakeClock(20_000.0)
    gate = pb.ProviderBackoff(clock=clock, jitter=lambda: 0.5)
    local_admission = _setup_runtime(monkeypatch, clock, gate)
    paths = _make_paths(tmp_path)

    route = pb.provider_backoff_digest(("https://half-open-fairness.example", "profile-a", ""))
    open_until, gen = _open_circuit(gate, route, clock=clock)

    # 头部 owner-a 排在最前但已达 50/50 准入上限；owner-b 与 owner-c 均空闲且共享同一退避线路。
    _write_pending(paths, "a-0", user_id="owner-a", created_at=10.0, not_before_at=open_until, backoff_key=route, backoff_generation=gen)
    _write_pending(paths, "a-1", user_id="owner-a", created_at=11.0, not_before_at=open_until, backoff_key=route, backoff_generation=gen)
    _write_pending(paths, "b-0", user_id="owner-b", created_at=12.0, not_before_at=open_until, backoff_key=route, backoff_generation=gen)
    _write_pending(paths, "c-0", user_id="owner-c", created_at=13.0, not_before_at=open_until, backoff_key=route, backoff_generation=gen)

    _saturate_user(local_admission, "owner-a", 50, 500)
    limits = request_worker.AdmissionLimits(user_inflight=50, global_inflight=500, owner_inflight=64)

    clock.now = open_until + 0.01
    # 只读选页枚举全部成熟候选，不预留 half_open_admitted。
    selection = request_ready_index.select_ready_requests(paths.inbox, now=clock.now)
    assert [payload["id"] for _, payload in selection.candidates] == ["a-0", "a-1", "b-0", "c-0"]

    submitted: list[tuple[queue_service.GatewayClaim, str, str]] = []
    scan_gate = request_worker.GatewayInboxScanGate()
    claimed_count = request_worker.dispatch_pending_requests(
        paths, limits, lambda claim, user_key, conv_key: submitted.append((claim, user_key, conv_key)), scan_gate=scan_gate,
    )
    assert claimed_count == 2
    assert [(claim.request_id, user_key) for claim, user_key, _ in submitted] == [("b-0", "owner-b"), ("c-0", "owner-c")]
    assert (paths.processing / "b-0.json").is_file()
    assert (paths.processing / "c-0.json").is_file()
    assert (paths.inbox / "a-0.json").is_file()
    assert (paths.inbox / "a-1.json").is_file()
    assert read_json_file(paths.inbox / "a-0.json")["admission_wait_reason"] == "user_inflight"


def test_half_open_canonical_observation_path_does_not_starve_when_revision_mismatches(tmp_path, monkeypatch):
    """回滚/陈旧 backoff_revision 落入只读正文核验路径时，同样不得预留 half_open_admitted 饿死后续 owner。"""
    clock = _FakeClock(25_000.0)
    gate = pb.ProviderBackoff(clock=clock, jitter=lambda: 0.5)
    local_admission = _setup_runtime(monkeypatch, clock, gate)
    paths = _make_paths(tmp_path)

    route = pb.provider_backoff_digest(("https://stale-rev-half-open.example", "profile-a", ""))
    open_until, gen = _open_circuit(gate, route, clock=clock)
    _write_pending(paths, "a-0", user_id="owner-a", created_at=10.0, not_before_at=open_until, backoff_key=route, backoff_generation=gen)
    _write_pending(paths, "b-0", user_id="owner-b", created_at=11.0, not_before_at=open_until, backoff_key=route, backoff_generation=gen)
    _write_pending(paths, "c-0", user_id="owner-c", created_at=12.0, not_before_at=open_until, backoff_key=route, backoff_generation=gen)

    # 人工把 backoff_revision 置空，强迫 select_ready_requests 经由读后正文核验（canonical observation）路径判断退避。
    db_path = request_ready_index._database(paths.inbox)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("UPDATE requests SET backoff_revision=''")
        conn.commit()
    finally:
        conn.close()

    _saturate_user(local_admission, "owner-a", 50, 500)
    limits = request_worker.AdmissionLimits(user_inflight=50, global_inflight=500, owner_inflight=64)
    clock.now = open_until + 0.01

    selection = request_ready_index.select_ready_requests(paths.inbox, now=clock.now)
    assert [payload["id"] for _, payload in selection.candidates] == ["a-0", "b-0", "c-0"]

    submitted: list[str] = []
    assert request_worker.dispatch_pending_requests(
        paths, limits, lambda claim, _u, _c: submitted.append(claim.request_id),
    ) == 2
    assert submitted == ["b-0", "c-0"]


def test_half_open_across_page_bounded_continuation_reaches_eligible_tail_owner(tmp_path, monkeypatch):
    """超过单页 _PAGE=128 个满额 owner 排在同一半开线路前段时，dispatch_pending_requests 沿 ReadyCursor.route_after 跨页命中尾部空闲 owner。"""
    clock = _FakeClock(30_000.0)
    gate = pb.ProviderBackoff(clock=clock, jitter=lambda: 0.5)
    local_admission = _setup_runtime(monkeypatch, clock, gate)
    paths = _make_paths(tmp_path / "same-route-pages")

    route = pb.provider_backoff_digest(("https://paged-half-open.example", "profile-a", ""))
    open_until, gen = _open_circuit(gate, route, clock=clock)

    blocked_owners = 135
    for idx in range(blocked_owners):
        _write_pending(
            paths,
            f"blk-{idx:03d}",
            user_id=f"blocked-{idx:03d}",
            created_at=float(idx + 1),
            not_before_at=open_until,
            backoff_key=route,
            backoff_generation=gen,
        )
    _write_pending(
        paths,
        "tail-b",
        user_id="eligible-b",
        created_at=float(blocked_owners + 10),
        not_before_at=open_until,
        backoff_key=route,
        backoff_generation=gen,
    )
    _write_pending(
        paths,
        "tail-c",
        user_id="eligible-c",
        created_at=float(blocked_owners + 11),
        not_before_at=open_until,
        backoff_key=route,
        backoff_generation=gen,
    )

    clock.now = open_until + 0.01
    page1 = request_ready_index.select_ready_requests(paths.inbox, now=clock.now, after=None)
    assert len(page1.candidates) == 128
    assert page1.more is True and page1.cursor is not None
    assert "tail-b" not in {payload["id"] for _, payload in page1.candidates}

    page2 = request_ready_index.select_ready_requests(paths.inbox, now=clock.now, after=page1.cursor)
    page2_ids = {payload["id"] for _, payload in page2.candidates}
    assert {"tail-b", "tail-c"} <= page2_ids
    page3 = request_ready_index.select_ready_requests(paths.inbox, now=clock.now, after=page2.cursor)
    assert page3.cursor is None and page3.more is False

    for idx in range(blocked_owners):
        _saturate_user(local_admission, f"blocked-{idx:03d}", 50, 20_000)
    limits = request_worker.AdmissionLimits(user_inflight=50, global_inflight=20_000, owner_inflight=500)

    submitted: list[str] = []
    scan_gate = request_worker.GatewayInboxScanGate()
    # 第 1 拍扫描第 1 页（128 个满额 owner）：全部被准入拦住，游标保留至下一页。
    assert request_worker.dispatch_pending_requests(
        paths, limits, lambda claim, _u, _c: submitted.append(claim.request_id), scan_gate=scan_gate,
    ) == 0
    assert submitted == []
    assert scan_gate._ready_cursor is not None

    # 第 2 拍跨页续扫命中尾部所有空闲 owner（不再单探针序列化阻塞 tail-c）。
    assert request_worker.dispatch_pending_requests(
        paths, limits, lambda claim, _u, _c: submitted.append(claim.request_id), scan_gate=scan_gate,
    ) == 2
    assert submitted == ["tail-b", "tail-c"]


def test_half_open_tail_route_after_135_blocked_routes_skips_and_avoids_head_starvation(tmp_path, monkeypatch):
    """前面存在 >=128 条未到期或退避条目时，SQL due 索引跨页仍跳过 50/50 头部 owner 并命中全部空闲 owner。"""
    clock = _FakeClock(40_000.0)
    gate = pb.ProviderBackoff(clock=clock, jitter=lambda: 0.5)
    local_admission = _setup_runtime(monkeypatch, clock, gate)
    paths = _make_paths(tmp_path / "tail-route")
    request_ready_index.reconcile_ready_slice(paths.inbox)
    db_path = request_ready_index._database(paths.inbox)

    half_open_route = "zz-half-open-tail"
    open_until, gen = _open_circuit(gate, half_open_route, clock=clock)

    clock.now = open_until + 0.01
    blocked_route_count = 135
    blocked_routes = [f"00-open-route-{i:04d}" for i in range(blocked_route_count)]
    for route in blocked_routes:
        _open_circuit(gate, route, clock=clock)

    conn = sqlite3.connect(db_path)
    try:
        conn.executemany(
            """INSERT INTO requests(
                name, stamp, due, rank, queued, conversation, pin, pin_thread, pin_attempt, pin_epoch,
                owner, revision, dirty, history_wait, backoff_key, backoff_generation,
                backoff_deferred, retry_deadline, backoff_revision
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            [
                (
                    f"blk-route-{i:04d}.json",
                    "1:1:1:1",
                    clock.now + 60.0,
                    2,
                    float(i),
                    "",
                    0,
                    "",
                    "",
                    "0",
                    f'["user","open-owner-{i}"]',
                    f"rev-{i}",
                    0,
                    0,
                    blocked_routes[i],
                    1,
                    1,
                    clock.now + 600.0,
                    f"rev-{i}",
                )
                for i in range(blocked_route_count)
            ],
        )
        conn.executemany(
            "INSERT OR REPLACE INTO owner_heads VALUES(?,?,?,?,?)",
            [
                (f'["user","open-owner-{i}"]', 2, f"blk-route-{i:04d}.json", clock.now + 60.0, float(i))
                for i in range(blocked_route_count)
            ],
        )
        conn.commit()
    finally:
        conn.close()

    _write_pending(paths, "tail-a", user_id="tail-owner-a", created_at=10.0, not_before_at=open_until, backoff_key=half_open_route, backoff_generation=gen)
    _write_pending(paths, "tail-b", user_id="tail-owner-b", created_at=11.0, not_before_at=open_until, backoff_key=half_open_route, backoff_generation=gen)
    _write_pending(paths, "tail-c", user_id="tail-owner-c", created_at=12.0, not_before_at=open_until, backoff_key=half_open_route, backoff_generation=gen)

    # 校验测试内直接插入后的投影仍维持 user_version=3。
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone() == (3,)
        assert projection_file_stamp(paths.inbox / "tail-b.json") != "missing"
    finally:
        conn.close()

    _saturate_user(local_admission, "tail-owner-a", 50, 500)
    limits = request_worker.AdmissionLimits(user_inflight=50, global_inflight=500, owner_inflight=200)
    clock.now = open_until + 0.01

    submitted: list[str] = []
    scan_gate = request_worker.GatewayInboxScanGate()
    assert request_worker.dispatch_pending_requests(
        paths, limits, lambda claim, _u, _c: submitted.append(claim.request_id), scan_gate=scan_gate,
    ) == 2
    assert submitted == ["tail-b", "tail-c"]
