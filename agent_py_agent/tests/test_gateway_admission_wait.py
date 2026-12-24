# 验证合法排队等待、认领时的重新读取及有界终态轮询。
"""合法排队等待的结构化信号(admission_wait):慢模型下"上一条长回合占着车道、下一条排队"。

要求:排队等准入期间,worker 必须在**请求文件**上持续写结构化等待事实,让客户端只按机器可观测
活动续期,从而不把"合法排队"误判成等待超时;同时:

  · 只写等待事实(admission_wait_*),绝不写 status/lease/model 字段,不伪装成模型已推进;
  · 有节流(不会每次扫描都写)且有总预算(超过就停写,客户端在自己的空闲窗口内如实收口);
  · 取消/终态/网关失活/崩溃恢复仍然收口:文件消失或出现终态记录后客户端不再被续期。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import request_worker as rw
from agent_py_agent.agent.gateway_parts.paths import GatewayPaths
from agent_py_agent.cli.chat_parts import gateway_client
from agent_py_agent.cli.chat_parts.gateway_client import (
    GatewayChunkPollRequest,
    poll_gateway_chunks,
)


def _paths(tmp_path: Path) -> GatewayPaths:
    root = tmp_path / "gw"
    return GatewayPaths(
        root=root,
        pid=root / "gateway.pid",
        adapter_pid=root / "adapter.pid",
        state=root / "gateway_state.json",
        heartbeat=root / "gateway_heartbeat.json",
        stop_request=root / "gateway_stop.request",
        log=root / "gateway.log",
        inbox=root / "requests" / "pending",
        processing=root / "requests" / "processing",
        done=root / "requests" / "done",
        failed=root / "requests" / "failed",
        responses=root / "responses",
        history=root / "history.jsonl",
    )


@pytest.fixture()
def fresh_admission(monkeypatch):
    admission = rw.GatewayAdmission()
    monkeypatch.setattr(rw, "admission", admission)
    return admission


def _enqueue(paths: GatewayPaths, request_id: str, user: str = "u-1", *, created_at: float | None = None) -> Path:
    paths.inbox.mkdir(parents=True, exist_ok=True)
    payload = {
        "id": request_id,
        "kind": "ask",
        "goal": "g",
        "user_id": user,
        "status": "queued",
        "created_at": time.time() if created_at is None else created_at,
        "conversation": {
            "canonical_user_id": user,
            "channel": "chat",
            "channel_conversation_id": f"conv-{user}",
            "channel_user_id": user,
        },
    }
    path = paths.inbox / f"{request_id}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _payload(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _limits() -> rw.AdmissionLimits:
    # 同会话顺序键保证请求必然被限流(conversation_busy),不需要占满全局坑。
    return rw.AdmissionLimits(user_inflight=8, global_inflight=500)


def _hold_conversation(admission, payload: dict) -> None:
    """占住该请求的会话车道(模拟长回合仍在跑),后续扫描必然把它判为排队。"""
    user_key = rw.request_user_key(payload)
    conversation_key = rw.request_conversation_key(payload)
    assert admission.try_acquire(
        user_key, 8, 500, conversation_key=conversation_key
    ), "占位失败:测试前置不成立"


# --------------------------------------------------------------------------------------
# 服务端:结构化等待信号
# --------------------------------------------------------------------------------------
def test_blocked_request_records_structured_admission_wait(tmp_path, fresh_admission) -> None:
    paths = _paths(tmp_path)
    queued = _enqueue(paths, "req-queued", "u-1")
    _hold_conversation(fresh_admission, _payload(queued))

    rw.dispatch_pending_requests(paths, _limits(), lambda p, u, c: None)

    payload = _payload(queued)
    assert payload["admission_wait_reason"] == "conversation_busy"
    assert payload["admission_wait_at"] > 0
    assert payload["admission_wait_count"] == 1
    assert payload["admission_wait_since"] > 0
    # 只写等待事实:不得伪装成已认领/模型在推进
    assert payload["status"] == "queued"
    assert "lease_heartbeat_at" not in payload
    assert "lease_started_at" not in payload
    assert "lease_epoch" not in payload
    assert "execution_attempt_id" not in payload


def test_admission_wait_write_is_cadenced(tmp_path, fresh_admission) -> None:
    paths = _paths(tmp_path)
    queued = _enqueue(paths, "req-queued", "u-1")
    _hold_conversation(fresh_admission, _payload(queued))

    rw.dispatch_pending_requests(paths, _limits(), lambda p, u, c: None)
    first = _payload(queued)["admission_wait_count"]

    rw.dispatch_pending_requests(paths, _limits(), lambda p, u, c: None)
    assert _payload(queued)["admission_wait_count"] == first, "节流窗口内不得重复写"

    # 把上次信号时间推到节流窗口外 → 必须再写一次
    payload = _payload(queued)
    payload["admission_wait_at"] = time.time() - rw._ADMISSION_WAIT_REFRESH_SECONDS - 1  # noqa: SLF001
    queued.write_text(json.dumps(payload), encoding="utf-8")
    rw.dispatch_pending_requests(paths, _limits(), lambda p, u, c: None)
    assert _payload(queued)["admission_wait_count"] == first + 1


@pytest.mark.parametrize(
    "waited_seconds",
    [
        3601.0,  # 刚过 1 小时
        12 * 3600.0,  # 半天
        72 * 3600.0,  # 3 天
        30 * 24 * 3600.0,  # 30 天
    ],
)
def test_admission_wait_has_no_cumulative_lifetime(
    tmp_path, fresh_admission, waited_seconds
) -> None:
    """健康网关持续证明"仍在合法等待"时,累计等待多久都不判失败、不停止续期。

    只有"权威收口"(取消/终态/网关真的停写)才结束等待;不做"等够多久就前台报失败、后台照常执行"。
    """
    paths = _paths(tmp_path)
    created = time.time() - waited_seconds
    queued = _enqueue(paths, "req-queued", "u-1", created_at=created)
    _hold_conversation(fresh_admission, _payload(queued))
    payload = _payload(queued)
    # 预置"很久以前写过一次信号"的状态:节流窗口已过,应继续写新信号
    payload["admission_wait_since"] = created
    payload["admission_wait_at"] = created + 1
    payload["admission_wait_count"] = 1
    queued.write_text(json.dumps(payload), encoding="utf-8")

    rw.dispatch_pending_requests(paths, _limits(), lambda p, u, c: None)

    updated = _payload(queued)
    assert updated["admission_wait_count"] == 2, "累计等待再久也必须继续发新的等待信号"
    assert updated["admission_wait_at"] > created + 1
    assert "admission_wait_expired_at" not in updated, "不得发明等待过期事实"
    assert updated["status"] == "queued"


def test_admission_wait_survives_many_throttled_rounds(tmp_path, fresh_admission, monkeypatch) -> None:
    """节流只决定"多久写一次",不决定"还能写多久":连续多轮扫描后信号必须一直存在。"""
    monkeypatch.setattr(rw, "_ADMISSION_WAIT_REFRESH_SECONDS", 0.0)
    paths = _paths(tmp_path)
    queued = _enqueue(paths, "req-queued", "u-1", created_at=time.time() - 10 * 24 * 3600)
    _hold_conversation(fresh_admission, _payload(queued))

    for _ in range(5):
        rw.dispatch_pending_requests(paths, _limits(), lambda p, u, c: None)

    payload = _payload(queued)
    assert payload["admission_wait_count"] == 5
    assert "admission_wait_expired_at" not in payload


def test_deferred_retry_requests_also_get_wait_signal(tmp_path, fresh_admission) -> None:
    from agent_py_agent.agent.user_space import kept_files

    with kept_files.writable_process_scope(False):
        paths = _paths(tmp_path)
        path = _enqueue(paths, "req-deferred", "u-1")
        payload = _payload(path)
        payload["not_before_at"] = time.time() + 30
        path.write_text(json.dumps(payload), encoding="utf-8")

        rw.dispatch_pending_requests(paths, _limits(), lambda p, u, c: None)

        updated = _payload(path)
        assert updated["admission_wait_reason"] == "retry_backoff"
        assert updated["admission_wait_at"] > 0


def test_claimed_request_gets_no_admission_wait_fields(tmp_path, fresh_admission) -> None:
    """被正常认领的请求不得带等待字段(等待信号只属于真的在排队的那一个)。"""
    paths = _paths(tmp_path)
    path = _enqueue(paths, "req-solo", "u-1")
    claimed: list[str] = []

    rw.dispatch_pending_requests(
        paths, _limits(), lambda claim, u, c: claimed.append(str(claim.request_id))
    )

    assert claimed == ["req-solo"]
    assert not path.exists()


# --------------------------------------------------------------------------------------
# 客户端:只按机器可观测活动续期
# --------------------------------------------------------------------------------------
def _terminal(path: Path, request_id: str, response: str) -> None:
    terminal_response = {"id": request_id, "ok": True, "response": response, "status": "done"}
    path.write_text(
        json.dumps(
            {
                "schema_version": "gateway_terminal_request.v1",
                "id": request_id,
                "status": "done",
                "turn_phase": "closed",
                "terminal_response": terminal_response,
            }
        ),
        encoding="utf-8",
    )


def _client_wait(paths: GatewayPaths, request_id: str, *, window: float, initial: float = 0.05) -> dict:
    chunk_path = paths.processing / f"{request_id}.chunks.jsonl"
    terminal_path = paths.responses / f"{request_id}.json"
    return poll_gateway_chunks(
        GatewayChunkPollRequest(
            chunk_path,
            terminal_path,
            time.time() + initial,  # 初始 deadline 早于真实完成时间
            lambda _chunk: False,
            [0],
            activity_paths=(
                paths.inbox / f"{request_id}.json",
                paths.processing / f"{request_id}.json",
                chunk_path,
            ),
            inactivity_timeout_seconds=window,
        )
    )


def test_client_keeps_waiting_while_worker_signals_admission_wait(tmp_path) -> None:
    """排队超过初始 deadline:只要 worker 在写等待信号,客户端就必须继续等(不误判超时)。"""
    paths = _paths(tmp_path)
    request_id = "req-long-queue"
    queued = _enqueue(paths, request_id)
    terminal_path = paths.responses / f"{request_id}.json"
    paths.responses.mkdir(parents=True, exist_ok=True)
    stop = threading.Event()

    def worker() -> None:
        # 模拟被长回合占住车道期间的真实 worker:周期性写等待信号,最后给出终态
        for index in range(6):
            if stop.is_set():
                return
            payload = _payload(queued)
            payload["admission_wait_at"] = time.time()
            payload["admission_wait_reason"] = "conversation_busy"
            payload["admission_wait_count"] = index + 1
            queued.write_text(json.dumps(payload), encoding="utf-8")
            time.sleep(0.06)
        _terminal(terminal_path, request_id, "排队后完成")

    thread = threading.Thread(target=worker)
    thread.start()
    response = _client_wait(paths, request_id, window=0.15)
    stop.set()
    thread.join(timeout=3)

    assert response, "有结构化等待信号的排队不得被客户端判成超时"
    assert response["response"] == "排队后完成"


def test_client_expires_when_worker_stops_signalling(tmp_path) -> None:
    """网关失活(停写):客户端必须在空闲窗口内收口,不允许无限续期。"""
    paths = _paths(tmp_path)
    request_id = "req-dead-queue"
    _enqueue(paths, request_id)

    started = time.monotonic()
    response = _client_wait(paths, request_id, window=0.15)
    elapsed = time.monotonic() - started

    assert response == {}
    assert elapsed < 3.0, f"停写后必须在窗口内收口,实际 {elapsed:.2f}s"


def test_client_closes_out_when_queued_request_is_cancelled(tmp_path) -> None:
    """取消:队列条目被移除且没有终态时,客户端同样在窗口内收口(不靠文件存在无限续期)。"""
    paths = _paths(tmp_path)
    request_id = "req-cancelled"
    queued = _enqueue(paths, request_id)

    def cancel() -> None:
        time.sleep(0.05)
        queued.unlink(missing_ok=True)

    thread = threading.Thread(target=cancel)
    thread.start()
    started = time.monotonic()
    response = _client_wait(paths, request_id, window=0.15)
    elapsed = time.monotonic() - started
    thread.join(timeout=2)

    assert response == {}
    assert elapsed < 3.0, f"取消后必须在窗口内收口,实际 {elapsed:.2f}s"


# 函数用途: 把客户端的活动续期变成可观测事件：每次真的续期就放行一次 observed（首次调用先放行一次，
#   让 worker 在客户端开始采样前写下的第一条信号不至于卡住后续写入）。
def _extend_observed_by_worker(observed: threading.Semaphore):
    original_extend = gateway_client._extend_active_request_deadline
    calls = {"n": 0}

    def extend_and_notify(request, fingerprints, *, deadline):
        extended = original_extend(request, fingerprints, deadline=deadline)
        calls["n"] += 1
        if calls["n"] == 1 or extended > deadline:
            observed.release()
        return extended

    return extend_and_notify


def test_real_worker_signal_keeps_real_client_waiting(tmp_path, fresh_admission, monkeypatch) -> None:
    """端到端(真实 worker + 真实客户端):车道被长回合占住时,排队请求仍能被客户端持续等到终态。

    这是本组最关键的一条:worker 侧真的调用 dispatch_pending_requests 写等待信号,客户端侧真的
    调用 poll_gateway_chunks 读活动。把 worker 的写入关掉,客户端就会在空闲窗口内收口(见下一条
    负向用例),因此两条一起才证明信号是必要条件而非装饰。

    时序由客户端观测驱动,不靠墙钟:worker 每写一次等待信号都等客户端真的续期过一次再写下一次,
    第 8 次之后才写终态。客户端每次采样至少隔 0.1 秒,所以完成时间不少于 0.8 秒,远晚于 0.5 秒的
    初始 deadline——续期一失效,客户端在 0.5 秒内就收口(负向验证)。不活跃窗口 2 秒只给满载下的采样
    抖动留余量,过期语义由下一条负向用例单独锁定。
    """
    monkeypatch.setattr(rw, "_ADMISSION_WAIT_REFRESH_SECONDS", 0.0)  # 测试里不节流
    paths = _paths(tmp_path)
    request_id = "req-live-queue"
    queued = _enqueue(paths, request_id)
    _hold_conversation(fresh_admission, _payload(queued))
    terminal_path = paths.responses / f"{request_id}.json"
    paths.responses.mkdir(parents=True, exist_ok=True)
    observed = threading.Semaphore(0)
    monkeypatch.setattr(gateway_client, "_extend_active_request_deadline", _extend_observed_by_worker(observed))
    stop = threading.Event()
    rounds = {"n": 0}

    def worker() -> None:
        while not stop.is_set():
            rw.dispatch_pending_requests(paths, _limits(), lambda p, u, c: None)
            rounds["n"] += 1
            if rounds["n"] >= 8:
                _terminal(terminal_path, request_id, "排队后完成")
                return
            if not observed.acquire(timeout=5.0):  # 等客户端观测到这次信号;5 秒只是防挂起
                return

    thread = threading.Thread(target=worker)
    thread.start()
    response = _client_wait(paths, request_id, window=2.0, initial=0.5)
    stop.set()
    thread.join(timeout=5)

    assert rounds["n"] == 8, "worker 必须真的扫描过多轮并写下终态(否则用例空转)"
    assert _payload(queued)["admission_wait_count"] >= 2, "worker 必须真的写过等待信号"
    assert response, "真实 worker 的等待信号必须让真实客户端继续等待"
    assert response["response"] == "排队后完成"


def test_without_worker_signal_the_same_client_wait_times_out(
    tmp_path, fresh_admission, monkeypatch
) -> None:
    """负向对照:关掉等待信号后,同样的排队场景会在空闲窗口内被判超时(证明信号是必要条件)。"""
    monkeypatch.setattr(rw, "_ADMISSION_WAIT_REFRESH_SECONDS", 0.0)
    monkeypatch.setattr(rw, "_record_admission_wait", lambda *a, **k: None)
    paths = _paths(tmp_path)
    request_id = "req-queue-no-signal"
    queued = _enqueue(paths, request_id)
    _hold_conversation(fresh_admission, _payload(queued))
    terminal_path = paths.responses / f"{request_id}.json"
    paths.responses.mkdir(parents=True, exist_ok=True)
    stop = threading.Event()

    def worker() -> None:
        while not stop.is_set():
            rw.dispatch_pending_requests(paths, _limits(), lambda p, u, c: None)
            time.sleep(0.04)

    thread = threading.Thread(target=worker)
    thread.start()
    started = time.monotonic()
    response = _client_wait(paths, request_id, window=0.15)
    elapsed = time.monotonic() - started
    stop.set()
    thread.join(timeout=2)

    assert response == {}
    assert elapsed < 3.0
    assert "admission_wait_at" not in _payload(queued)


def test_legacy_request_without_queue_timestamp_keeps_stable_order(
    tmp_path, fresh_admission
) -> None:
    """老请求没有进队时间戳时,等待信号的写入不得让它每轮都被排到更后面(制造饥饿)。"""
    paths = _paths(tmp_path)
    path = _enqueue(paths, "req-legacy", "u-1")
    payload = _payload(path)
    for key in ("created_at", "submitted_at", "requeued_at"):
        payload.pop(key, None)
    path.write_text(json.dumps(payload), encoding="utf-8")
    original_mtime = path.stat().st_mtime
    _hold_conversation(fresh_admission, payload)

    rw.dispatch_pending_requests(paths, _limits(), lambda p, u, c: None)
    first = _payload(path)
    assert first["created_at"] == original_mtime, "首次写信号必须钉住进队顺序位"

    time.sleep(0.02)
    rw.dispatch_pending_requests(paths, _limits(), lambda p, u, c: None)
    assert _payload(path)["created_at"] == first["created_at"], "顺序位不得随后续信号漂移"


def test_pending_defer_update_and_claim_live(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    rw.ensure_gateway_folders(paths)
    path = _enqueue(paths, "live", "owner-a", created_at=10)
    original = _payload(path)
    original["not_before_at"] = 120
    path.write_text(json.dumps(original), encoding="utf-8")
    clock = [100.0]
    monkeypatch.setattr(rw, "time", SimpleNamespace(time=lambda: clock[0]))
    first = rw._PendingGatewayRequest(path, _payload(path))
    assert rw._request_deferred_until_later(first) is True
    clock[0] = 121
    assert rw._request_deferred_until_later(rw._PendingGatewayRequest(path, _payload(path))) is False
    path.write_text(json.dumps({**original, "external_field": "keep"}), encoding="utf-8")
    assert rw._write_admission_wait_field(path, {"admission_wait_at": clock[0], "admission_wait_reason": "busy"}, expected_payload=first.payload)
    assert _payload(path)["external_field"] == "keep"
    path.write_text(json.dumps({**_payload(path), "user_id": "owner-b"}), encoding="utf-8")
    claim = rw.claim_request(paths, path)
    assert claim is not None and _payload(claim.path)["user_id"] == "owner-b"


# LLM: 只替换轮询时钟/reader，保留生产等待循环；墙钟跳跃故意与单调钟分离，缺单调属性也不能AttributeError。
# 函数用途: 建立可计量、不真实sleep的terminal等待现场。
def _wait_poll_probe(monkeypatch, *, mode="missing", ready_after=None):
    elapsed, sleeps, reads = [0.0], [], []
    response = {"id": "wait", "status": "done", "ok": True}

    # LLM: 每次推进恰好请求的时长，检查等待循环自身是否睡过deadline。
    # 函数用途: 记录睡眠并推进虚拟时钟。
    def sleep(delay):
        assert delay > 0
        sleeps.append(delay)
        elapsed[0] += delay

    # LLM: reader返回时机由调用次数决定，不改变等待循环的终态读取入口。
    # 函数用途: 记录canonical路径和context并按需返回终态。
    def read(path, *, request_id, context):
        reads.append((path, request_id, context))
        return response if ready_after is not None and len(reads) >= ready_after else {}

    clock = SimpleNamespace(time=lambda: elapsed[0], sleep=sleep)
    if mode == "none":
        clock.monotonic = None
    elif mode == "monotonic":
        clock.monotonic = lambda: elapsed[0]
        clock.time = lambda: 1_000_000 * len(sleeps)
    monkeypatch.setattr(rw, "time", clock)
    monkeypatch.setattr(rw, "read_gateway_terminal_response_file", read)
    return elapsed, sleeps, reads, response


# LLM: 零预算且建deadline后时钟已推进也必须先读一次现成终态，不能用while时间判断跳过首次读取。
# 函数用途: 证明准备好的终态无初始等待且不因timeout=0漏读。
def test_wait_response_ready_never_sleeps(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    clock = iter([100.0, 101.0])
    sleeps, reads = [], []
    response = {"id": "wait", "status": "done", "ok": True}
    monkeypatch.setattr(rw, "time", SimpleNamespace(time=lambda: next(clock), sleep=sleeps.append))
    monkeypatch.setattr(rw, "read_gateway_terminal_response_file", lambda *a, **kw: reads.append(kw) or response)
    assert rw.wait_for_gateway_response(paths, "wait", 0) == response
    assert len(reads) == 1 and sleeps == []


# LLM: 完整观察步长与最终截短，mono模式故意让墙钟巨跳，不能用墙钟提前中止本次等待。
# 函数用途: 守住20/50/100/200毫秒阶梯、200毫秒封顶及兼容时钟回退。
@pytest.mark.parametrize("mode", ["missing", "none", "monotonic"])
def test_wait_response_bounded_steps_and_clock_fallback(tmp_path, monkeypatch, mode):
    paths = _paths(tmp_path)
    elapsed, sleeps, reads, _response = _wait_poll_probe(monkeypatch, mode=mode)
    assert rw.wait_for_gateway_response(paths, "wait", 0.58) == {}
    assert sleeps == pytest.approx([0.02, 0.05, 0.1, 0.2, 0.2, 0.01])
    assert elapsed[0] == pytest.approx(0.58)
    assert len(reads) == len(sleeps) + 1
    assert all(row == (paths.terminal / "wait.json", "wait", "gateway.worker.terminal.read") for row in reads)


# LLM: 短超时末拍只能睡余量，非正超时仍读一拍但绝不sleep；不依赖真实调度器计时精度。
# 函数用途: 验证剩余预算截短与零/负预算立即收口。
@pytest.mark.parametrize("timeout,expected", [(0.05, [0.02, 0.03]), (0.01, [0.01]), (0.0, []), (-1.0, [])])
def test_wait_response_clamps_short_timeout(tmp_path, monkeypatch, timeout, expected):
    elapsed, sleeps, reads, _response = _wait_poll_probe(monkeypatch)
    assert rw.wait_for_gateway_response(_paths(tmp_path), "wait", timeout) == {}
    assert sleeps == pytest.approx(expected)
    assert elapsed[0] == pytest.approx(max(0.0, timeout))
    assert len(reads) == len(expected) + 1


# LLM: 每次sleep后先读终态，出现即返回，不能为了凑满下一步或timeout继续等待。
# 函数用途: 验证退避途中终态抵达的早返回。
def test_wait_response_returns_on_intermediate_poll(tmp_path, monkeypatch):
    elapsed, sleeps, reads, response = _wait_poll_probe(monkeypatch, ready_after=3)
    assert rw.wait_for_gateway_response(_paths(tmp_path), "wait", 1.0) == response
    assert sleeps == pytest.approx([0.02, 0.05])
    assert elapsed[0] == pytest.approx(0.07) and len(reads) == 3
