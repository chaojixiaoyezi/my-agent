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

    # 退避到期：只读选页仅枚举可用半开候选（不提前预留，防首 owner 准入满额时饿死后续 owner），
    # 真正唯一半开探针互斥由 claim_request -> try_claim_dispatch_probe 原子持有。
    clock.now = open_until + 0.01
    selection = request_ready_index.select_ready_requests(paths.inbox, now=clock.now)
    ids = _selected_ids(selection)
    assert set(ids) == {f"req-{idx}" for idx in range(4)}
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


def test_ready_index_rollback_safety_keeps_user_version_3_and_ignores_stale_backoff_revision(tmp_path, monkeypatch):
    """OPUS-C01：增量退避列不抬升 user_version，且回滚到旧版 v3 写入的行不会被陈旧 backoff_key 永久隐藏。"""
    from agent_py_agent.agent.gateway_parts.recovery_pending_index import projection_file_stamp

    clock = _FakeClock(70_000.0)
    gate = pb.ProviderBackoff(clock=clock, jitter=lambda: 0.5)
    monkeypatch.setattr(pb, "SHARED_PROVIDER_BACKOFF", gate)

    # 1) 新建库保持 PRAGMA user_version == 3 且已挂载增量退避扩展。
    paths = _make_paths(tmp_path / "fresh")
    route_down = pb.provider_backoff_digest(("https://rollback-down.example", "profile-a", ""))
    _open_circuit(gate, route_down, clock=clock)
    _write_pending(paths, "backed-off", user_id="u-1", not_before_at=clock.now - 10.0, backoff_key=route_down)

    db_path = request_ready_index._database(paths.inbox)
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone() == (3,)
        assert request_ready_index._has_backoff_extension(conn)
    finally:
        conn.close()

    # 阻断中的行被 SQL 层过滤。
    sel_blocked = request_ready_index.select_ready_requests(paths.inbox, now=clock.now)
    assert _selected_ids(sel_blocked) == []

    # 2) 模拟回滚后的旧版 v3 SQL：只写原 v3 列，不触碰 backoff_* 列，新行在无关线路阻断时依然可见。
    base_file = paths.inbox / "base-v3-new.json"
    base_payload = {
        "id": "base-v3-new",
        "kind": "ask",
        "status": "pending",
        "user_id": "u-v3",
        "created_at": 100.0,
        "not_before_at": 0.0,
    }
    base_file.write_text(json.dumps(base_payload), encoding="utf-8")
    base_stamp = projection_file_stamp(base_file)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO requests(name, revision) VALUES(?, ?)", ("base-v3-new.json", "rev-v3-1"))
        conn.execute(
            """UPDATE requests SET stamp=?, due=0.0, rank=1, queued=100.0, conversation='', pin=0,
               pin_thread='', pin_attempt='', pin_epoch='0', owner='["user","u-v3"]', history_wait=0, dirty=0
               WHERE name=? AND revision=?""",
            (base_stamp, "base-v3-new.json", "rev-v3-1"),
        )
        conn.commit()
    finally:
        conn.close()

    sel_base = request_ready_index.select_ready_requests(paths.inbox, now=clock.now)
    assert _selected_ids(sel_base) == ["base-v3-new"]

    # 3) 陈旧 backoff_key 遇到 revision 变化（回滚期间旧版重登记并改写为普通请求）时，不得误过滤该行。
    reused_file = paths.inbox / "backed-off.json"
    reused_payload = {
        "id": "backed-off",
        "kind": "ask",
        "status": "pending",
        "user_id": "u-1",
        "created_at": 101.0,
        "not_before_at": 0.0,
    }
    reused_file.write_text(json.dumps(reused_payload), encoding="utf-8")
    reused_stamp = projection_file_stamp(reused_file)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """INSERT INTO requests(name, revision) VALUES(?, ?)
               ON CONFLICT(name) DO UPDATE SET dirty=1, revision=excluded.revision""",
            ("backed-off.json", "rev-v3-rewritten"),
        )
        conn.execute(
            """UPDATE requests SET stamp=?, due=0.0, rank=1, queued=101.0, conversation='', pin=0,
               pin_thread='', pin_attempt='', pin_epoch='0', owner='["user","u-1"]', history_wait=0, dirty=0
               WHERE name=? AND revision=?""",
            (reused_stamp, "backed-off.json", "rev-v3-rewritten"),
        )
        conn.commit()
        stale_key, stale_rev, cur_rev = conn.execute(
            "SELECT backoff_key, backoff_revision, revision FROM requests WHERE name='backed-off.json'"
        ).fetchone()
        assert stale_key == route_down and stale_rev != cur_rev
    finally:
        conn.close()

    sel_reused = request_ready_index.select_ready_requests(paths.inbox, now=clock.now)
    assert set(_selected_ids(sel_reused)) == {"base-v3-new", "backed-off"}

    # 但若磁盘正文依然携带已开路退避标记，读后正文核验仍准确推迟，不会误放行。
    still_backed_file = paths.inbox / "still-backed.json"
    still_backed_payload = {
        "id": "still-backed",
        "kind": "ask",
        "status": "pending",
        "user_id": "u-2",
        "created_at": 102.0,
        "not_before_at": 0.0,
        "active_turn_recovery": {
            "schema_version": "gateway_active_turn_recovery.v1",
            "request_id": "still-backed",
            "provider_backoff_key": route_down,
        },
    }
    still_backed_file.write_text(json.dumps(still_backed_payload), encoding="utf-8")
    still_stamp = projection_file_stamp(still_backed_file)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO requests(name, revision) VALUES(?, ?)", ("still-backed.json", "rev-v3-still"))
        conn.execute(
            """UPDATE requests SET stamp=?, due=0.0, rank=1, queued=102.0, conversation='', pin=0,
               pin_thread='', pin_attempt='', pin_epoch='0', owner='["user","u-2"]', history_wait=0, dirty=0
               WHERE name=? AND revision=?""",
            (still_stamp, "still-backed.json", "rev-v3-still"),
        )
        conn.commit()
    finally:
        conn.close()
    sel_still = request_ready_index.select_ready_requests(paths.inbox, now=clock.now)
    assert "still-backed" not in _selected_ids(sel_still)

    # 4) 从旧版 v1 / v2 / v3 迁移均成功且最终 PRAGMA user_version 仍保持为 3。
    for legacy_version in (1, 2, 3):
        legacy_paths = _make_paths(tmp_path / f"legacy-v{legacy_version}")
        legacy_db = request_ready_index._database(legacy_paths.inbox)
        conn = sqlite3.connect(legacy_db)
        try:
            extra_cols = ""
            if legacy_version >= 2:
                extra_cols += ", pin_thread TEXT NOT NULL DEFAULT '', pin_attempt TEXT NOT NULL DEFAULT '', pin_epoch TEXT NOT NULL DEFAULT '0'"
            if legacy_version >= 3:
                extra_cols += ", history_wait INTEGER"
            conn.execute(
                f"""CREATE TABLE requests(
                    name TEXT PRIMARY KEY, stamp TEXT, due REAL NOT NULL DEFAULT 0,
                    rank INTEGER NOT NULL DEFAULT 1, queued REAL NOT NULL DEFAULT 0,
                    conversation TEXT NOT NULL DEFAULT '', pin INTEGER NOT NULL DEFAULT 0{extra_cols},
                    owner TEXT NOT NULL DEFAULT '', revision TEXT NOT NULL, dirty INTEGER NOT NULL DEFAULT 1)"""
            )
            conn.execute("""CREATE TABLE owner_heads(
                owner TEXT NOT NULL, rank INTEGER NOT NULL, name TEXT NOT NULL,
                due REAL NOT NULL, queued REAL NOT NULL, PRIMARY KEY(owner, rank))""")
            conn.execute("CREATE TABLE sweep(id INTEGER PRIMARY KEY CHECK(id=1), stamp TEXT NOT NULL, cookie TEXT NOT NULL, complete INTEGER NOT NULL)")
            conn.execute("INSERT INTO sweep VALUES(1, '', '', 0)")
            conn.execute("CREATE TABLE audit(id INTEGER PRIMARY KEY CHECK(id=1), name TEXT NOT NULL, next_at REAL NOT NULL, dirty_after TEXT NOT NULL)")
            conn.execute("INSERT INTO audit VALUES(1, '', ?, '')", (clock.now + 30.0,))
            conn.execute(f"PRAGMA user_version={legacy_version}")
            conn.commit()
        finally:
            conn.close()

        request_ready_index.reconcile_ready_slice(legacy_paths.inbox)
        conn = sqlite3.connect(legacy_db)
        try:
            assert conn.execute("PRAGMA user_version").fetchone() == (3,)
            assert request_ready_index._has_backoff_extension(conn)
            cols = {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
            assert {"backoff_key", "backoff_generation", "backoff_deferred", "retry_deadline", "backoff_revision"} <= cols
        finally:
            conn.close()


def test_select_ready_requests_stays_bounded_under_large_outage_backlog(tmp_path, monkeypatch):
    """ASTRA-A02：20,000 条成熟退避积压下选页与唤醒探针保持 O(log N + page) 有界，健康/取消/到期项立即可见。"""
    from contextlib import contextmanager

    clock = _FakeClock(80_000.0)
    gate = pb.ProviderBackoff(clock=clock, jitter=lambda: 0.5)
    monkeypatch.setattr(pb, "SHARED_PROVIDER_BACKOFF", gate)

    route_down = pb.provider_backoff_digest(("https://backlog-down.example", "profile-a", ""))
    route_ok = pb.provider_backoff_digest(("https://backlog-healthy.example", "profile-b", ""))
    open_until, gen = _open_circuit(gate, route_down, clock=clock)

    real_connect = request_ready_index.private_projection_connection

    def measure_outage_page(n_blocked: int, *, include_eligible: bool) -> tuple[int, request_ready_index.ReadySelection, object]:
        paths = _make_paths(tmp_path / f"scale-{n_blocked}-{'mix' if include_eligible else 'pure'}")
        # 初始化真实 schema（PRAGMA user_version=3 + backoff_v2 扩展）。
        request_ready_index.reconcile_ready_slice(paths.inbox)
        db_path = request_ready_index._database(paths.inbox)
        conn = sqlite3.connect(db_path)
        try:
            blocked_rows = [
                (
                    f"blocked-{i:06d}.json",
                    "1:1:1:1",
                    clock.now - 20.0,
                    2,
                    float(i),
                    "",
                    0,
                    "",
                    "",
                    "0",
                    f'["user","owner-{i % 60}"]',
                    f"rev-{i}",
                    0,
                    0,
                    route_down,
                    gen,
                    1,
                    clock.now + 600.0,
                    f"rev-{i}",
                )
                for i in range(n_blocked)
            ]
            conn.executemany(
                """INSERT INTO requests(
                    name, stamp, due, rank, queued, conversation, pin, pin_thread, pin_attempt, pin_epoch,
                    owner, revision, dirty, history_wait, backoff_key, backoff_generation,
                    backoff_deferred, retry_deadline, backoff_revision
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                blocked_rows,
            )
            head_rows = [
                (f'["user","owner-{o}"]', 2, f"blocked-{o:06d}.json", clock.now - 20.0, float(o))
                for o in range(min(60, n_blocked))
            ]
            conn.executemany("INSERT OR REPLACE INTO owner_heads VALUES(?,?,?,?,?)", head_rows)
            conn.commit()
        finally:
            conn.close()

        if include_eligible:
            _write_pending(paths, "healthy-item", user_id="u-ok", not_before_at=clock.now - 1.0, backoff_key=route_ok)
            _write_pending(paths, "plain-item", user_id="u-plain", not_before_at=0.0)
            _write_pending(
                paths,
                "cancelled-item",
                user_id="u-cancel",
                not_before_at=clock.now + 120.0,
                backoff_key=route_down,
                cancel_requested=True,
            )
            _write_pending(
                paths,
                "expired-item",
                user_id="u-exp",
                not_before_at=clock.now + 120.0,
                backoff_key=route_down,
                retry_deadline_at=clock.now - 1.0,
            )

        vm_ops = [0]

        @contextmanager
        def instrumented_connect(*args, **kwargs):
            with real_connect(*args, **kwargs) as db:
                db.set_progress_handler(lambda: (vm_ops.__setitem__(0, vm_ops[0] + 1), 0)[1], 1)
                try:
                    yield db
                finally:
                    db.set_progress_handler(None, 0)

        monkeypatch.setattr(request_ready_index, "private_projection_connection", instrumented_connect)
        try:
            selection = request_ready_index.select_ready_requests(paths.inbox, now=clock.now)
        finally:
            monkeypatch.setattr(request_ready_index, "private_projection_connection", real_connect)
        return vm_ops[0], selection, paths

    # 1) 纯断供积压：500 vs 20,000 条成熟阻断行，SQLite VM 指令数保持有界常量级（绝不随 40x 积压线性膨胀）。
    ops_500, sel_500, _ = measure_outage_page(500, include_eligible=False)
    ops_20k, sel_20k, _ = measure_outage_page(20_000, include_eligible=False)
    assert _selected_ids(sel_500) == [] and sel_500.more is False
    assert _selected_ids(sel_20k) == [] and sel_20k.more is False
    assert sel_20k.next_due is not None and abs(sel_20k.next_due - open_until) <= 0.05
    assert ops_20k < 50_000, f"20k blocked rows scanned too many SQLite VM ops: {ops_20k}"
    assert ops_20k <= ops_500 * 2.0 + 1000, f"expected O(log N) bounded scan, got ops_500={ops_500}, ops_20k={ops_20k}"

    # 2) 20,000 条阻断积压叠加健康线路、普通请求、取消项与到期项：四类全部在单次有界选页中立即可见。
    ops_mix, sel_mix, mix_paths = measure_outage_page(20_000, include_eligible=True)
    assert set(_selected_ids(sel_mix)) == {"healthy-item", "plain-item", "cancelled-item", "expired-item"}
    assert ops_mix < 80_000, f"mixed 20k outage page scanned too many SQLite VM ops: {ops_mix}"

    # 3) 写入真实阻断文件并推进时钟完成半开探针恢复：线路代次递增后，被阻断项立即重新可见。
    _write_pending(
        mix_paths,
        "recover-me",
        user_id="u-rec",
        not_before_at=clock.now - 30.0,
        backoff_key=route_down,
        backoff_generation=gen,
    )
    assert "recover-me" not in _selected_ids(request_ready_index.select_ready_requests(mix_paths.inbox, now=clock.now))
    clock.now = open_until + 0.01
    permit, wait = gate.acquire(route_down)
    assert permit is not None and permit.probe and wait == 0.0
    gate.finish(permit, outcome="success")
    assert gate.route_generation(route_down) > gen
    sel_after = request_ready_index.select_ready_requests(mix_paths.inbox, now=clock.now)
    assert "recover-me" in _selected_ids(sel_after)


def test_gated_route_skip_scan_and_expired_deadlines_paginate_without_starving_tail(tmp_path, monkeypatch):
    """ASTRA-A05：同 owner 下 >=128 条被阻断线路与跨页硬截止必须沿 ReadyCursor 续扫并命中尾部健康线路。"""
    from contextlib import contextmanager

    clock = _FakeClock(90_000.0)
    gate = pb.ProviderBackoff(clock=clock, jitter=lambda: 0.5)
    monkeypatch.setattr(pb, "SHARED_PROVIDER_BACKOFF", gate)

    paths = _make_paths(tmp_path / "tail-pagination")
    request_ready_index.reconcile_ready_slice(paths.inbox)
    db_path = request_ready_index._database(paths.inbox)

    blocked_route_count = 135
    blocked_routes = [f"00-blocked-route-{i:04d}" for i in range(blocked_route_count)]
    healthy_tail_route = "zz-healthy-tail-route"
    earliest_open = None
    for route in blocked_routes:
        open_until, _gen = _open_circuit(gate, route, clock=clock)
        earliest_open = open_until if earliest_open is None else min(earliest_open, open_until)

    # 单个 owner 在同 rank=2 下挂 135 条断供线路（并额外填充 5,000 条非到期阻断行验证有界跳扫），
    # owner_head 指向第一条断供项；尾部另挂 1 条健康线路。
    conn = sqlite3.connect(db_path)
    try:
        rows = [
            (
                f"blk-{i:04d}.json",
                "1:1:1:1",
                clock.now - 50.0,
                2,
                float(i),
                "",
                0,
                "",
                "",
                "0",
                '["user","single-owner"]',
                f"rev-blk-{i}",
                0,
                0,
                blocked_routes[i],
                1,
                1,
                clock.now + 600.0,
                f"rev-blk-{i}",
            )
            for i in range(blocked_route_count)
        ]
        # 给第 0 条断供线路塞入 5,000 条非到期阻断积压，验证跳扫与分页绝不线性扫描积压行。
        rows.extend(
            (
                f"bulk-{j:05d}.json",
                "1:1:1:1",
                clock.now - 40.0,
                2,
                float(1000 + j),
                "",
                0,
                "",
                "",
                "0",
                '["user","single-owner"]',
                f"rev-bulk-{j}",
                0,
                0,
                blocked_routes[0],
                1,
                1,
                clock.now + 600.0,
                f"rev-bulk-{j}",
            )
            for j in range(5_000)
        )
        conn.executemany(
            """INSERT INTO requests(
                name, stamp, due, rank, queued, conversation, pin, pin_thread, pin_attempt, pin_epoch,
                owner, revision, dirty, history_wait, backoff_key, backoff_generation,
                backoff_deferred, retry_deadline, backoff_revision
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            rows,
        )
        conn.execute(
            "INSERT OR REPLACE INTO owner_heads VALUES(?,?,?,?,?)",
            ('["user","single-owner"]', 2, "blk-0000.json", clock.now - 50.0, 0.0),
        )
        conn.commit()
    finally:
        conn.close()

    _write_pending(
        paths,
        "healthy-tail",
        user_id="single-owner",
        not_before_at=clock.now - 10.0,
        backoff_key=healthy_tail_route,
    )
    # 强制把 owner_heads 与全部 135 条断供项放在 healthy-tail 的同一个真实 owner + rank=2 下，
    # 且 owner_head 指向第一条断供项，精准复现 ASTRA-A05 单 owner head 被阻断场景。
    conn = sqlite3.connect(db_path)
    try:
        (canonical_owner,) = conn.execute(
            "SELECT owner FROM requests WHERE name='healthy-tail.json'"
        ).fetchone()
        conn.execute("UPDATE requests SET owner=? WHERE owner='[\"user\",\"single-owner\"]'", (canonical_owner,))
        conn.execute("UPDATE requests SET rank=2 WHERE name='healthy-tail.json'")
        conn.execute("DELETE FROM owner_heads")
        conn.execute(
            "INSERT OR REPLACE INTO owner_heads VALUES(?,?,?,?,?)",
            (canonical_owner, 2, "blk-0000.json", clock.now - 50.0, 0.0),
        )
        conn.commit()
    finally:
        conn.close()

    # 第 1 页：扫描前 128 条被阻断线路后截断，必须返回非空 ReadyCursor.route_after（严禁 more=True, cursor=None）。
    real_connect = request_ready_index.private_projection_connection
    page_ops: list[int] = []

    def select_measured(after):
        ops = [0]

        @contextmanager
        def instrumented(*args, **kwargs):
            with real_connect(*args, **kwargs) as db:
                db.set_progress_handler(lambda: (ops.__setitem__(0, ops[0] + 1), 0)[1], 1)
                try:
                    yield db
                finally:
                    db.set_progress_handler(None, 0)

        monkeypatch.setattr(request_ready_index, "private_projection_connection", instrumented)
        try:
            res = request_ready_index.select_ready_requests(paths.inbox, now=clock.now, after=after)
        finally:
            monkeypatch.setattr(request_ready_index, "private_projection_connection", real_connect)
        page_ops.append(ops[0])
        return res

    page1 = select_measured(None)
    assert _selected_ids(page1) == []
    assert page1.more is True and page1.cursor is not None
    assert page1.cursor.route_after is not None
    assert page1.next_due is not None and abs(page1.next_due - earliest_open) <= 0.05

    # 第 2 页：从 route_after 续扫，跳过剩余 7 条被阻断线路后立即命中尾部健康线路并干净结束本轮。
    page2 = select_measured(page1.cursor)
    assert _selected_ids(page2) == ["healthy-tail"]
    assert page2.cursor is None and page2.more is False
    assert page2.next_due is not None and abs(page2.next_due - earliest_open) <= 0.05
    assert max(page_ops) < 60_000, f"gated route pagination scanned too many SQLite VM ops: {page_ops}"

    # 跨页硬截止期（135 条已到期 retry_deadline > _PAGE=128）：连同尾部健康线路在有界分页内 100% 全部发现。
    expected_expired = set()
    for idx in range(135):
        req_id = f"exp-dl-{idx:03d}"
        expected_expired.add(req_id)
        _write_pending(
            paths,
            req_id,
            user_id="single-owner",
            not_before_at=clock.now + 120.0,
            backoff_key=blocked_routes[idx % blocked_route_count],
            retry_deadline_at=clock.now - 10.0 + idx * 0.001,
        )

    seen_ids: set[str] = set()
    cursor = None
    pages = 0
    while True:
        pages += 1
        assert pages <= 6, f"pagination did not terminate cleanly in bounded pages (seen={len(seen_ids)})"
        page = request_ready_index.select_ready_requests(paths.inbox, now=clock.now, after=cursor)
        seen_ids.update(_selected_ids(page))
        if page.more:
            assert page.cursor is not None or page.stale_names
        if page.cursor is None:
            break
        cursor = page.cursor
    assert expected_expired <= seen_ids
    assert "healthy-tail" in seen_ids
