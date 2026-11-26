"""四路盲审 QA-1：派工池立即开工交接失败后补位（Q-10）、晚退出确证线程重启（Q-11）、托管停机途中不新建常驻池（Q-18）。"""
from __future__ import annotations

import contextvars
import threading
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.background import dispatch_pool
from agent_py_agent.agent.common import capacity_profile, subprocess_admission
from agent_py_agent.agent.common.subprocess_admission import SubprocessAdmissionGate

WAIT_SECONDS = 5.0


# 函数用途: 在测试期限内轮询条件成立。
def _eventually(predicate, seconds: float = WAIT_SECONDS) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


# 函数用途: 在空白 contextvars 上下文里启动守护线程（3.14t 下 Thread.start 会复制调用方上下文）。
def _start(target, *args) -> threading.Thread:
    thread = threading.Thread(target=target, args=args, daemon=True)
    contextvars.Context().run(thread.start)
    return thread


# 函数用途: Q-10：立即开工的作业交接执行器失败时，交接期间进了队列的作业要被补位开出去，不能 active=0、queued=1 永久停摆。
def test_immediate_handoff_failure_launches_the_job_queued_meanwhile(monkeypatch):
    pool = dispatch_pool.ManagedBackgroundDispatchPool(max_workers=1, max_queued=4, memory_headroom_low=lambda: False)
    real_submit = pool._executor.submit
    in_submit, b_queued, b_ran = threading.Event(), threading.Event(), threading.Event()
    calls: list[int] = []

    # 函数用途: 第一次交接（立即开工的 A）卡住，等 B 入队后以起线程失败告终；之后照常交接。
    def flaky_submit(fn, *args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            in_submit.set()
            assert b_queued.wait(WAIT_SECONDS)
            raise RuntimeError("can't start new thread")
        return real_submit(fn, *args, **kwargs)

    monkeypatch.setattr(pool._executor, "submit", flaky_submit)
    errors: list[BaseException] = []

    # 函数用途: 提交立即开工的 A，记下交接失败上抛的原异常。
    def submit_a() -> None:
        try:
            pool.submit(owner_key="owner/a", launch_id="qa1-a", fn=lambda: None)
        except BaseException as exc:  # noqa: BLE001 - 测试要原样检查异常
            errors.append(exc)

    try:
        thread_a = _start(submit_a)
        assert in_submit.wait(WAIT_SECONDS)
        receipt = pool.submit(owner_key="owner/b", launch_id="qa1-b", fn=b_ran.set)
        assert receipt.status == "queued"
        b_queued.set()
        thread_a.join(WAIT_SECONDS)
        assert not thread_a.is_alive()
        assert [type(error) for error in errors] == [RuntimeError]
        assert b_ran.wait(WAIT_SECONDS)
        assert pool.wait_idle(timeout=WAIT_SECONDS)
        snapshot = pool.snapshot()
        assert (snapshot["active"], snapshot["queued"]) == (0, 0)
        assert (snapshot["failed_total"], snapshot["completed_total"]) == (1, 1)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


# 函数用途: 把模块里的 threading 换成只让确证线程第一次起线程失败的替身（只影响 subprocess_admission 自己的引用）。
def _reaper_start_fails_once(monkeypatch) -> list[int]:
    failures: list[int] = []
    real_thread = threading.Thread

    # 类用途: 第一次 start 抛出起线程失败，之后照常启动。
    class _FailingOnce(real_thread):
        # 函数用途: 第一次启动模拟起线程失败。
        def start(self):
            if not failures:
                failures.append(1)
                raise RuntimeError("can't start new thread")
            return real_thread.start(self)

    proxy = SimpleNamespace(Thread=_FailingOnce, Condition=threading.Condition, Lock=threading.Lock,
                            get_ident=threading.get_ident)
    monkeypatch.setattr(subprocess_admission, "threading", proxy)
    monkeypatch.setattr(subprocess_admission, "SUBPROCESS_LATE_EXIT_POLL_SECONDS", 0.02)
    return failures


# 函数用途: 在另一个线程里领一个名额（同线程第二次申请是嵌套租约，不占名额）。
def _acquire_elsewhere(gate: SubprocessAdmissionGate, owner: str):
    box: list = []
    thread = _start(lambda: box.append(gate.acquire(owner, kind="shell", timeout_seconds=1.0)))
    thread.join(WAIT_SECONDS)
    assert box
    return box[0]


# 函数用途: Q-11：确证线程第一次起不来，子进程退出后下一次 acquire 要重新拉起它并归还保留名额，而不是一直超时。
def test_next_acquire_restarts_a_reaper_that_failed_to_start(monkeypatch):
    failures = _reaper_start_fails_once(monkeypatch)
    gate = SubprocessAdmissionGate(capacity=1)
    exited = {"value": False}
    with capacity_profile.gateway_hosted_scope():
        lease = _acquire_elsewhere(gate, "owner/a")
        gate.release(lease, exit_confirmed=False, exit_probe=lambda: exited["value"])
        assert failures == [1] and gate._reaper_running is False
        assert gate.snapshot()["unconfirmed"] == 1
        exited["value"] = True
        again = gate.acquire("owner/b", kind="shell", timeout_seconds=3.0)
        gate.release(again)
        assert _eventually(lambda: gate.snapshot()["unconfirmed"] == 0 and gate.snapshot()["active"] == 0)
        assert lease.state == "released"


# 函数用途: Q-11：确证线程第一次起不来，之后别的租约归还时也要重新拉起它，不必等下一次准入。
def test_next_release_restarts_a_reaper_that_failed_to_start(monkeypatch):
    failures = _reaper_start_fails_once(monkeypatch)
    gate = SubprocessAdmissionGate(capacity=2)
    exited = {"value": False}
    with capacity_profile.gateway_hosted_scope():
        retained = _acquire_elsewhere(gate, "owner/a")
        other = _acquire_elsewhere(gate, "owner/b")
        gate.release(retained, exit_confirmed=False, exit_probe=lambda: exited["value"])
        assert failures == [1] and gate._reaper_running is False
        exited["value"] = True
        gate.release(other)
        assert _eventually(lambda: gate.snapshot()["unconfirmed"] == 0)
        assert retained.state == "released"


# 函数用途: 每个用例前后清空托管计数、停机回调与派工池单例，避免进程内残留状态互相影响。
@pytest.fixture
def _clean_hosted_state():
    capacity_profile.reset_gateway_hosted_for_tests()
    dispatch_pool.reset_managed_background_dispatch_pool_for_tests(create=False)
    try:
        yield
    finally:
        dispatch_pool.reset_managed_background_dispatch_pool_for_tests(create=False)
        capacity_profile.reset_gateway_hosted_for_tests()


# 函数用途: Q-18：托管作用域停机回调执行途中迟到的取池调用拿到已停机的池（提交按 dispatch_pool_shutdown 拒绝），
#   不新建常驻池；回调跑完、托管深度归零后照旧懒建新池。
def test_late_pool_request_during_hosted_shutdown_gets_a_shut_down_pool(_clean_hosted_state):
    seen: dict[str, object] = {}

    # 函数用途: 排在派工池停机回调之后执行，模拟停机途中迟到的派工。
    def late_dispatch() -> None:
        seen["running"] = capacity_profile.gateway_shutdown_running()
        pool = dispatch_pool.managed_background_dispatch_pool()
        seen["shutdown"] = pool.is_shutdown
        try:
            pool.submit(owner_key="owner/late", launch_id="qa1-late", fn=lambda: None)
        except dispatch_pool.BackgroundDispatchRejectedError as exc:
            seen["reason"] = exc.reason_code

    capacity_profile.register_gateway_shutdown_hook(late_dispatch)
    assert capacity_profile.gateway_shutdown_running() is False
    with capacity_profile.gateway_hosted_scope():
        live = dispatch_pool.managed_background_dispatch_pool()
        assert not live.is_shutdown
    assert seen == {"running": True, "shutdown": True, "reason": dispatch_pool.DISPATCH_POOL_SHUTDOWN_REASON}
    assert live.is_shutdown and dispatch_pool._pool is None
    assert capacity_profile.gateway_shutdown_running() is False
    after = dispatch_pool.managed_background_dispatch_pool()
    assert after is not live and not after.is_shutdown
