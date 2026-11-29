"""R5-F04 / Item #5 & Item #8 回归验证：供应退避就绪门控、重排合并、争用降级与护栏清零。"""
from __future__ import annotations

import errno
import hashlib
import hmac
import inspect
import json
import sqlite3
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends import provider_backoff as pb
from agent_py_agent.agent.backends.errors import ProviderTransientError
from agent_py_agent.agent.gateway_parts import (
    loop_health,
    queue_service,
    recovery,
    request_execution,
    request_ready_index,
    request_worker,
)
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.cli import gateway_loops


class _FakeClock:
    def __init__(self, initial: float = 10_000.0) -> None:
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now


def _make_paths(tmp_path):
    paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    request_worker.ensure_gateway_folders(paths)
    return paths


def _selected_ids(selection: request_ready_index.ReadySelection) -> list[str]:
    return [str(payload["id"]) for _, payload in selection.candidates]


def _write_pending(
    paths,
    request_id: str,
    *,
    user_id: str = "u1",
    not_before_at: float = 0.0,
    backoff_key: str = "",
    backoff_generation: int = 0,
    retry_deadline_at: float = 0.0,
    cancel_requested: bool = False,
    tool_outputs: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": request_id,
        "kind": "ask",
        "status": "pending",
        "user_id": user_id,
        "owner_id": user_id,
        "created_at": 100.0,
        "not_before_at": not_before_at,
        "cancel_requested": cancel_requested,
    }
    if backoff_key or retry_deadline_at or tool_outputs is not None:
        marker: dict[str, object] = {
            "schema_version": "gateway_active_turn_recovery.v1",
            "request_id": request_id,
            "attempt_id": f"att-{request_id}",
            "provider_admission_deferred": bool(backoff_key),
        }
        if backoff_key:
            marker["provider_backoff_key"] = backoff_key
            marker["provider_backoff_generation"] = backoff_generation
        if retry_deadline_at:
            marker["provider_retry_deadline_at"] = retry_deadline_at
        if tool_outputs is not None:
            marker["tool_outputs"] = list(tool_outputs)
        payload["active_turn_recovery"] = marker
    target = paths.inbox / f"{request_id}.json"
    with request_ready_index.pending_ready_change(target, payload):
        write_json_file_atomic(target, payload)
    return payload


def _open_circuit(gate: pb.ProviderBackoff, key: str, *, clock: _FakeClock) -> tuple[float, int]:
    permit, wait = gate.acquire(key)
    assert permit is not None and wait == 0.0
    gate.finish(permit, outcome="failed")
    open_until, probing, has_failures, generation, _recovered = gate.route_state(key, wall_now=clock.now)
    assert not probing and has_failures and open_until > clock.now
    return open_until, generation


def test_outage_backoff_suppresses_ready_index_and_claim_thrash(tmp_path, monkeypatch):
    clock = _FakeClock(20_000.0)
    gate = pb.ProviderBackoff(clock=clock, jitter=lambda: 0.5)
    monkeypatch.setattr(pb, "SHARED_PROVIDER_BACKOFF", gate)
    monkeypatch.setattr(queue_service, "time", SimpleNamespace(time=clock, monotonic=clock))
    paths = _make_paths(tmp_path)

    route_down = pb.provider_backoff_digest(("https://down.example", "profile-a", ""))
    route_ok = pb.provider_backoff_digest(("https://healthy.example", "profile-b", ""))
    open_until, gen = _open_circuit(gate, route_down, clock=clock)

    # 模拟探测失败把 open_until 顺延后，旧重排请求上留有早于新 open_until 的 not_before_at。
    for idx in range(6):
        _write_pending(
            paths,
            f"down-{idx}",
            user_id=f"user-{idx}",
            not_before_at=clock.now - 10.0,
            backoff_key=route_down,
            backoff_generation=gen,
        )
    _write_pending(
        paths,
        "healthy-1",
        user_id="user-h",
        not_before_at=clock.now - 5.0,
        backoff_key=route_ok,
        backoff_generation=0,
    )
    _write_pending(paths, "fresh-1", user_id="user-f", not_before_at=0.0)

    selection = request_ready_index.select_ready_requests(paths.inbox, now=clock.now)
    assert set(_selected_ids(selection)) == {"healthy-1", "fresh-1"}
    assert selection.next_due is not None and abs(selection.next_due - open_until) <= 0.05

    # 直接调用 claim_request 也必须受实时退避门控约束，禁止把退避中的待派发项误领到 processing。
    for idx in range(6):
        assert queue_service.claim_request(paths, paths.inbox / f"down-{idx}.json") is None
        assert (paths.inbox / f"down-{idx}.json").exists()
        assert not (paths.processing / f"down-{idx}.json").exists()

    # 健康线路与新请求不受影响，照常领取。
    claimed_healthy = queue_service.claim_request(paths, paths.inbox / "healthy-1.json")
    claimed_fresh = queue_service.claim_request(paths, paths.inbox / "fresh-1.json")
    assert claimed_healthy is not None and claimed_healthy.request_id == "healthy-1"
    assert claimed_fresh is not None and claimed_fresh.request_id == "fresh-1"


def test_half_open_single_probe_and_timely_recovery_wakeup_without_tool_replay(tmp_path, monkeypatch):
    clock = _FakeClock(30_000.0)
    gate = pb.ProviderBackoff(clock=clock, jitter=lambda: 0.5)
    monkeypatch.setattr(pb, "SHARED_PROVIDER_BACKOFF", gate)
    monkeypatch.setattr(queue_service, "time", SimpleNamespace(time=clock, monotonic=clock))
    paths = _make_paths(tmp_path)

    route = pb.provider_backoff_digest(("https://recover.example", "profile-a", ""))
    open_until, gen = _open_circuit(gate, route, clock=clock)
    saved_tools = [{"tool": "read_file", "call_id": "c-1", "status": "completed"}]

    for idx in range(4):
        _write_pending(
            paths,
            f"req-{idx}",
            user_id=f"u-{idx}",
            not_before_at=open_until,
            backoff_key=route,
            backoff_generation=gen,
            tool_outputs=saved_tools,
        )

    # 退避到期：每条线路最多只允许放行 1 个半开探针，避免惊群重排。
    clock.now = open_until + 0.01
    selection = request_ready_index.select_ready_requests(paths.inbox, now=clock.now)
    ids = _selected_ids(selection)
    assert len(ids) == 1
    probe_id = ids[0]

    claimed_probe = queue_service.claim_request(paths, paths.inbox / f"{probe_id}.json")
    assert claimed_probe is not None
    assert read_json_file(claimed_probe.path)["active_turn_recovery"]["tool_outputs"] == saved_tools

    # 即使探针仍在上下文装配阶段（尚未调用 gate.reserve），其余请求仍被 dispatch_probe 严格隔离，0 误领。
    peer_ids = [f"req-{idx}" for idx in range(4) if f"req-{idx}" != probe_id]
    second_selection = request_ready_index.select_ready_requests(paths.inbox, now=clock.now)
    assert _selected_ids(second_selection) == []
    for peer_id in peer_ids:
        assert queue_service.claim_request(paths, paths.inbox / f"{peer_id}.json") is None
        assert (paths.inbox / f"{peer_id}.json").exists()

    # 注册恢复唤醒器：探针成功后立即触发唤醒并放行所有剩余请求，不重放已完成工具。
    woken = []
    unregister = pb.register_provider_backoff_recovery_waker(lambda: woken.append(clock.now))
    try:
        permit, wait = gate.acquire(route)
        assert permit is not None and permit.probe and wait == 0.0
        gate.finish(permit, outcome="success")
        assert len(woken) == 1
    finally:
        unregister()

    after_recovery = request_ready_index.select_ready_requests(paths.inbox, now=clock.now)
    assert set(_selected_ids(after_recovery)) == set(peer_ids)
    for peer_id in peer_ids:
        claimed = queue_service.claim_request(paths, paths.inbox / f"{peer_id}.json")
        assert claimed is not None
        assert read_json_file(claimed.path)["active_turn_recovery"]["tool_outputs"] == saved_tools


def test_half_open_probe_failure_reopens_without_reclaiming_peers(tmp_path, monkeypatch):
    clock = _FakeClock(40_000.0)
    gate = pb.ProviderBackoff(clock=clock, jitter=lambda: 0.5)
    monkeypatch.setattr(pb, "SHARED_PROVIDER_BACKOFF", gate)
    monkeypatch.setattr(queue_service, "time", SimpleNamespace(time=clock, monotonic=clock))
    paths = _make_paths(tmp_path)

    route = pb.provider_backoff_digest(("https://still-down.example", "profile-a", ""))
    open_until, gen = _open_circuit(gate, route, clock=clock)
    _write_pending(paths, "p1", user_id="u1", not_before_at=open_until, backoff_key=route, backoff_generation=gen)
    _write_pending(paths, "p2", user_id="u2", not_before_at=open_until, backoff_key=route, backoff_generation=gen)

    clock.now = open_until + 0.01
    claimed = queue_service.claim_request(paths, paths.inbox / "p1.json")
    assert claimed is not None

    permit, wait = gate.acquire(route)
    assert permit is not None and permit.probe and wait == 0.0
    gate.finish(permit, outcome="failed")
    pb.release_provider_backoff_probe("p1", key=route, wake=False)

    # 探针失败把 open_until 顺延后，同线路 peer 仍保持待派发且 0 误领。
    open_until_next, _probing, _has_failures, _gen, _rec = gate.route_state(route, wall_now=clock.now)
    assert open_until_next > clock.now
    sel = request_ready_index.select_ready_requests(paths.inbox, now=clock.now)
    assert _selected_ids(sel) == []
    assert queue_service.claim_request(paths, paths.inbox / "p2.json") is None


def test_claim_honors_not_before_at_and_prioritizes_cancel_and_retry_deadline(tmp_path, monkeypatch):
    clock = _FakeClock(50_000.0)
    gate = pb.ProviderBackoff(clock=clock, jitter=lambda: 0.5)
    monkeypatch.setattr(pb, "SHARED_PROVIDER_BACKOFF", gate)
    monkeypatch.setattr(queue_service, "time", SimpleNamespace(time=clock, monotonic=clock))
    paths = _make_paths(tmp_path)

    route = pb.provider_backoff_digest(("https://priority.example", "profile-a", ""))
    _open_circuit(gate, route, clock=clock)

    # 1) 普通未到期 not_before_at 不得提前领取。
    _write_pending(paths, "future-plain", user_id="u-plain", not_before_at=clock.now + 60.0)
    assert queue_service.claim_request(paths, paths.inbox / "future-plain.json") is None

    # 2) cancel_requested=True 优先穿越 not_before_at 与开路退避。
    _write_pending(
        paths,
        "cancelled-backed-off",
        user_id="u-cancel",
        not_before_at=clock.now + 120.0,
        backoff_key=route,
        cancel_requested=True,
    )
    # 3) provider_retry_deadline_at 已到期时必须放行以诚实终止，不得拖死。
    _write_pending(
        paths,
        "deadline-expired",
        user_id="u-deadline",
        not_before_at=clock.now + 120.0,
        backoff_key=route,
        retry_deadline_at=clock.now - 1.0,
    )

    sel = request_ready_index.select_ready_requests(paths.inbox, now=clock.now)
    assert set(_selected_ids(sel)) == {"cancelled-backed-off", "deadline-expired"}

    c_cancel = queue_service.claim_request(paths, paths.inbox / "cancelled-backed-off.json")
    c_deadline = queue_service.claim_request(paths, paths.inbox / "deadline-expired.json")
    assert c_cancel is not None and c_cancel.request_id == "cancelled-backed-off"
    assert c_deadline is not None and c_deadline.request_id == "deadline-expired"


def test_provider_transient_requeue_persists_backoff_route_and_coalesces_wave(tmp_path, monkeypatch):
    clock = _FakeClock(60_000.0)
    gate = pb.ProviderBackoff(clock=clock, jitter=lambda: 0.5)
    monkeypatch.setattr(pb, "SHARED_PROVIDER_BACKOFF", gate)
    monkeypatch.setattr(pb, "time", SimpleNamespace(time=clock, monotonic=clock))
    monkeypatch.setattr(request_execution, "time", SimpleNamespace(time=clock, monotonic=clock))
    monkeypatch.setattr(recovery, "time", SimpleNamespace(time=clock, monotonic=clock))
    monkeypatch.setattr(queue_service, "time", SimpleNamespace(time=clock, monotonic=clock))
    paths = _make_paths(tmp_path)

    endpoint = "https://wave.example"
    expected_key = pb.provider_backoff_digest((endpoint, "", ""))
    permit, _ = gate.acquire(expected_key)
    assert permit is not None
    gate.finish(permit, outcome="failed")

    _write_pending(paths, "req-wave-0", user_id="u-0", not_before_at=0.0)
    claimed = queue_service.claim_request(paths, paths.inbox / "req-wave-0.json")
    assert claimed is not None
    req_path = claimed.path
    req_payload = read_json_file(req_path)

    exc = ProviderTransientError("HTTP 503 temporary upstream outage")
    with pb.provider_retry_scope(slot_release=True, budget_seconds=600.0) as scope:
        scope.note_endpoint_key(expected_key)
        scope.annotate(exc, wait=30.0)

    agent = SimpleNamespace(
        config=SimpleNamespace(
            provider_transient_turn_resume_max_count=5,
            provider_transient_retry_total_budget_seconds=600.0,
        )
    )
    transient_code = sorted(
        code for code in request_execution.PROVIDER_TRANSIENT_TURN_RESUME_CODES
        if code != "MODEL_STREAM_INCOMPLETE"
    )[0]
    marker = request_execution._provider_transient_turn_resume_marker(
        agent,
        {"request": req_payload, "request_id": "req-wave-0", "request_path": req_path},
        {"ok": False, "error_code": transient_code},
        SimpleNamespace(observed_tool_rounds=0),
        failure=exc,
    )
    assert marker is not None
    assert marker["backoff_key"] == expected_key
    assert marker["backoff_generation"] == gate.route_generation(expected_key)

    # 通过 remember_provider_backoff_route 桥接：即使调用方不显式传 backoff_key，重排仍持久化 provider_backoff_key。
    assert recovery.requeue_provider_transient_processing(
        paths,
        req_path,
        "req-wave-0",
        recovery.ProviderTransientResume(
            resume_count=1,
            error_code=transient_code,
            not_before_at=clock.now + 30.0,
            first_failed_at=clock.now,
            deadline_at=clock.now + 600.0,
            expected_execution_attempt_id=claimed.execution_attempt_id,
            expected_lease_epoch=claimed.lease_epoch,
        ),
    )
    requeued = read_json_file(paths.inbox / "req-wave-0.json")
    assert requeued["active_turn_recovery"]["provider_backoff_key"] == expected_key
    assert requeued["active_turn_recovery"]["provider_backoff_generation"] == gate.route_generation(expected_key)

    # 模拟 20 条请求的批量重排浪潮：启用合并作用域后，重排期间 0 次逐行索引写，离域仅唤醒一次。
    wave_paths = _make_paths(tmp_path / "wave")
    wakes = []
    publish_calls = []
    real_publish = request_ready_index._publish

    def spy_publish(*args, **kwargs):
        publish_calls.append(args)
        return real_publish(*args, **kwargs)

    monkeypatch.setattr(request_ready_index, "_publish", spy_publish)
    unregister = request_ready_index.register_ready_dirty_waker(wave_paths.inbox, lambda: wakes.append(True))
    try:
        with request_ready_index.coalesce_ready_notifications(wave_paths.inbox):
            for idx in range(20):
                req_id = f"wave-{idx}"
                src = wave_paths.processing / f"{req_id}.json"
                dst = wave_paths.inbox / f"{req_id}.json"
                payload = {
                    "id": req_id,
                    "kind": "ask",
                    "status": "pending",
                    "user_id": f"u-{idx}",
                    "created_at": float(idx + 1),
                    "not_before_at": 0.0,
                }
                write_json_file_atomic(src, payload)
                request_ready_index.move_pending_request(src, dst, payload, coalesce=True)
        assert publish_calls == [], "重排浪潮合并期间不应逐行写入 request-ready.sqlite3"
        assert len(wakes) == 1, "整波重排只应触发一次就绪索引唤醒"

        # PAT-HITS-01：若首次切片对账遇 SQLITE_BUSY 失败，合并队列不得丢件；下一次成功对账应完整发布 20 条。
        fail_once = [True]

        def flaky_publish(*args, **kwargs):
            if fail_once[0]:
                fail_once[0] = False
                busy = sqlite3.OperationalError("database is locked")
                busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise busy
            return real_publish(*args, **kwargs)

        monkeypatch.setattr(request_ready_index, "_publish", flaky_publish)
        with pytest.raises(BlockingIOError):
            request_ready_index.reconcile_ready_slice(wave_paths.inbox)

        request_ready_index.reconcile_ready_slice(wave_paths.inbox)
        sel = request_ready_index.select_ready_requests(wave_paths.inbox, now=clock.now)
        assert len(_selected_ids(sel)) == 20
    finally:
        unregister()


def test_ready_index_lane_step_defers_first_contention_and_escalates_consecutive(tmp_path, monkeypatch, capsys):
    paths = _make_paths(tmp_path)
    dispatcher = object.__new__(gateway_loops._RequestDispatcher)
    dispatcher.paths = paths
    dispatcher.context = SimpleNamespace()
    dispatcher._scan_gate = request_worker.GatewayInboxScanGate()
    dispatcher._commit_background_segment = lambda operation, watermark: operation()
    loop_health.loop_health.reset()

    # 1) 第 1 次共享文件线程锁忙：记入 loop_deferral_counts，不打 [gateway-loop-error]，不涨 loop_error_counts。
    def lock_busy(*_a, **_k):
        raise BlockingIOError(errno.EAGAIN, "共享文件线程锁繁忙")

    monkeypatch.setattr(request_ready_index, "reconcile_ready_slice", lock_busy)
    delay1 = dispatcher._ready_index_lane_step(("stale-a.json",))
    err1 = capsys.readouterr().err
    snap1 = loop_health.loop_health.snapshot()
    assert delay1 == gateway_loops.GATEWAY_REQUEST_POLL_INTERVAL_SECONDS
    assert snap1["loop_deferral_counts"] == {"ready-index": 1}
    assert snap1["loop_error_counts"] == {}
    assert "[gateway-loop-error]" not in err1
    assert "stale-a.json" in request_ready_index._peek_coalesced_ready_names(paths.inbox)

    # 2) 第 2 次连续 EBUSY 争用：按原退避阈值升级为 [gateway-loop-error]。
    def projection_ebusy(*_a, **_k):
        raise BlockingIOError(errno.EBUSY, "projection writer busy")

    monkeypatch.setattr(request_ready_index, "reconcile_ready_slice", projection_ebusy)
    delay2 = dispatcher._ready_index_lane_step(())
    err2 = capsys.readouterr().err
    snap2 = loop_health.loop_health.snapshot()
    assert delay2 > 0
    assert snap2["loop_error_counts"] == {"ready-index": 1}
    assert "[gateway-loop-error]" in err2

    # 3) 成功恢复清零连续争用计数后，后续偶发 SQLITE_BUSY（携带原生主码）再次按第 1 次预期降级处理。
    monkeypatch.setattr(request_ready_index, "reconcile_ready_slice", lambda *_a, **_k: False)
    dispatcher._ready_index_lane_step(())
    capsys.readouterr()

    def sqlite_busy(*_a, **_k):
        exc = sqlite3.OperationalError("database is locked")
        exc.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise exc

    monkeypatch.setattr(request_ready_index, "reconcile_ready_slice", sqlite_busy)
    dispatcher._ready_index_lane_step(())
    err3 = capsys.readouterr().err
    snap3 = loop_health.loop_health.snapshot()
    assert snap3["loop_deferral_counts"] == {"ready-index": 2}
    assert snap3["loop_error_counts"] == {"ready-index": 1}
    assert "[gateway-loop-error]" not in err3

    # 4) 恢复后遇到非争用真实存储故障（disk I/O error），第 1 次立即升级为 [gateway-loop-error]。
    monkeypatch.setattr(request_ready_index, "reconcile_ready_slice", lambda *_a, **_k: False)
    dispatcher._ready_index_lane_step(())
    capsys.readouterr()

    def real_io_error(*_a, **_k):
        exc = sqlite3.OperationalError("disk I/O error")
        exc.sqlite_errorcode = sqlite3.SQLITE_IOERR
        raise exc

    monkeypatch.setattr(request_ready_index, "reconcile_ready_slice", real_io_error)
    dispatcher._ready_index_lane_step(())
    err4 = capsys.readouterr().err
    snap4 = loop_health.loop_health.snapshot()
    assert snap4["loop_error_counts"] == {"ready-index": 2}
    assert "[gateway-loop-error]" in err4


def test_architecture_guardrails_clean_for_r5_backoff_ci_scope_and_digest_contract():
    # 1) Neon F3：_refresh_owner_heads 已转为显式 lanes 序列，不含 *args / **kwargs。
    refresh_params = inspect.signature(request_ready_index._refresh_owner_heads).parameters
    assert all(
        param.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        for param in refresh_params.values()
    )
    assert "lanes" in refresh_params

    # 2) provider_backoff_digest 改为显式序列入参且摘要与原 HMAC 字节一致。
    digest_params = inspect.signature(pb.provider_backoff_digest).parameters
    assert all(
        param.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        for param in digest_params.values()
    )
    sample = ("https://api.example", "profile-1", [("x-key", "v")])
    expected = hmac.new(
        pb._KEY_SECRET,
        json.dumps(tuple(sample), sort_keys=True, separators=(",", ":"), default=str).encode(),
        hashlib.sha256,
    ).hexdigest()
    assert pb.provider_backoff_digest(sample) == expected

    # 3) 全仓 **kwargs 清零；本分片范围 *args 清零（仅剩同批其余分片独占的 2 处）。
    from agent_py_agent.tests import test_architecture_guardrails as guardrails

    kw_offenders = guardrails._var_parameter_offenders(
        parameter_kind="kwargs",
        exemptions=guardrails.BUNDLE_KWARG_FUNCTION_EXEMPTIONS,
    )
    assert kw_offenders == []

    peer_owned_prefixes = (
        "agent_py_agent/agent/gateway_parts/control_service.py:",
        "agent_py_agent/agent/gateway_parts/read_views.py:",
    )
    va_offenders = [
        item
        for item in guardrails._var_parameter_offenders(
            parameter_kind="args",
            exemptions=guardrails.BUNDLE_VARARG_FUNCTION_EXEMPTIONS,
        )
        if not item.startswith(peer_owned_prefixes)
    ]
    assert va_offenders == []
