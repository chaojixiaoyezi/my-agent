"""S4-1i：取消句柄清理改走共享常驻池，不再每个被取消句柄起一条清理线程。

S4 门（60 会话）里 InterruptHandle._clean 约 70 次/min 新线程，占全部线程创建的 45%。锁定：
- N 个被取消句柄只产生 O(1) 次线程出生；
- 同一句柄的回调仍按入队顺序串行执行，晚到注册在后面执行；
- 句柄关闭前 cleanup_pending 保持为真，但等待关闭期间不占用任何线程；
- 作业内的终态通知不是“回调已返回”的证明，只有执行器落定 Future 后的池级回执才是；同一句柄前后作业重叠时须等全部回执；
- 提交失败：回调永不执行、不重试、责任一直保留，等待立即返回 False；
- 回调看到的上下文与原清理线程出生时一致（3.14t 继承调用方副本，3.12 为空）；
- 一个句柄的慢回调不挡住别的句柄。
"""
from __future__ import annotations

import contextvars
import sys
import threading
import time
from unittest.mock import Mock

from agent_py_agent.agent.concurrency import interrupt
from agent_py_agent.agent.concurrency.interrupt import (
    InterruptHandle,
    register_interrupt_callback,
    register_interruptible,
)

_PROBE: contextvars.ContextVar[str] = contextvars.ContextVar("s4_1i_cleanup_probe", default="unset")


# LLM: 只包 Thread.start 计数，不改线程行为；只记清理相关线程（基线 interrupt-handle-cleanup，新树 interrupt-handle-cleanup_N）。
# 函数用途: 统计测试期间新出生的清理线程名。
def _count_starts(monkeypatch):
    started = []
    real_start = threading.Thread.start

    def counting(thread):
        if thread.name.startswith("interrupt-"):
            started.append(thread.name)
        return real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", counting)
    return started


# LLM: 模拟一次被取消的有界工作：worker 登记精确句柄与关闭回调，取消后退出登记（关闭句柄），再在期限内等清理结束。
# 函数用途: 跑完一个“取消→回调→关闭→清理结束”的完整句柄周期。
def _cancelled_cycle(name, callback):
    handle = InterruptHandle()
    with register_interruptible(name, handle=handle), register_interrupt_callback(callback):
        handle.cancel()
    assert handle.wait_cleanup_until(time.monotonic() + 5)
    assert not handle.cleanup_pending
    return handle


def _wait_for_idle_cleanup_worker(pool):
    # Future 回执早于 worker 回到队列等待。下一轮串行测量从工位真正可用时开始。
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with pool._shutdown_lock:
            if pool._waiting_workers:
                return
        time.sleep(0.001)
    raise AssertionError("cleanup worker did not return to the idle queue")


# LLM: 基线每个被取消句柄出生一条 interrupt-handle-cleanup 线程；共享常驻池的工位出生与句柄数无关，只补到同时在途的作业数。
# 函数用途: 证明 N 个被取消句柄的线程出生是 O(1)。
def test_cancelled_handles_reuse_shared_cleanup_workers(monkeypatch):
    _cancelled_cycle("s4-1i-warm", lambda: None)
    pool = interrupt._handle_cleanups()
    _wait_for_idle_cleanup_worker(pool)
    started = _count_starts(monkeypatch)
    calls = []
    for index in range(50):
        _cancelled_cycle(f"s4-1i-churn-{index}", lambda index=index: calls.append(index))
        _wait_for_idle_cleanup_worker(pool)
    assert calls == list(range(50))
    # 每个串行周期都复用已可用工位，按句柄新建线程的实现仍会超过原上限。
    assert len(started) <= 8, started


# LLM: 同一句柄的回调在共享池里仍是单作业串行、按入队顺序；取消后才注册的回调排在已入队回调之后执行。
# 函数用途: 锁定回调顺序与串行性。
def test_callbacks_of_one_handle_run_serially_in_enqueue_order():
    handle = InterruptHandle()
    order, active, overlap = [], [0], []
    first_running, release_first, late_done = threading.Event(), threading.Event(), threading.Event()
    lock = threading.Lock()

    def make(label, gate=None, done=None):
        def callback():
            with lock:
                active[0] += 1
                overlap.append(active[0])
            if gate is not None:
                first_running.set()
                assert gate.wait(5)
            order.append(label)
            with lock:
                active[0] -= 1
            if done is not None:
                done.set()
        return callback

    with register_interruptible("s4-1i-order", handle=handle):
        with register_interrupt_callback(make("a", release_first)), register_interrupt_callback(make("b")):
            handle.cancel()
            assert first_running.wait(5)
            with register_interrupt_callback(make("late", done=late_done)):
                release_first.set()
                assert late_done.wait(5)
    assert handle.wait_cleanup_until(time.monotonic() + 5)
    assert order == ["a", "b", "late"]
    assert max(overlap) == 1


# LLM: 取消后回调已跑完但 worker 未退出登记时，责任仍在（cleanup_pending 为真），而本句柄此时没有在途作业、回执已到，
#   即等关闭期间不占线程；关闭后才结清。
# 函数用途: 锁定“关闭前保留责任、但不长占线程”。
def test_pending_until_closed_without_holding_a_worker():
    handle = InterruptHandle()
    ran = threading.Event()
    with register_interruptible("s4-1i-idle", handle=handle), register_interrupt_callback(ran.set):
        handle.cancel()
        assert ran.wait(5)
        run = handle._cleanup_run_origin
        assert run is not None and run.returned.wait(5)
        assert handle.cleanup_pending
        assert not run.active
        assert not handle.wait_cleanup_until(time.monotonic() + 0.03)
    assert handle.wait_cleanup_until(time.monotonic() + 5)
    assert not handle.cleanup_pending


# LLM: 作业内已置终态通知、但执行器尚未落定 Future（作业帧仍在栈上）时不能结清；这是原“完成 Event 不是物理退出”的对应。
# 函数用途: 锁定池级返回回执才是回调已返回的证明。
def test_done_event_without_pool_receipt_is_not_proof(monkeypatch):
    handle = InterruptHandle()
    tail, release = threading.Event(), threading.Event()
    original = InterruptHandle._run_cleanup_job

    def held(self, run):
        original(self, run)
        if self is handle:
            tail.set()
            assert release.wait(5)

    monkeypatch.setattr(InterruptHandle, "_run_cleanup_job", held)
    try:
        with register_interruptible("s4-1i-tail", handle=handle), register_interrupt_callback(lambda: None):
            handle.cancel()
        assert tail.wait(5)
        assert handle._cleanup_done.wait(5)
        assert handle.cleanup_pending
        before = time.monotonic()
        assert not handle.wait_cleanup_until(before + 0.04)
        assert time.monotonic() - before < 0.25
    finally:
        release.set()
    assert handle.wait_cleanup_until(time.monotonic() + 5)
    assert not handle.cleanup_pending


# LLM: 前一作业已排空队列、收尾帧仍在栈上时，晚到回调触发后一作业；后一作业回执落定且句柄已关闭，仍要等前一作业的回执——
#   只认最近一次回执会在前一作业帧未离栈时结清（对应原“清理线程物理退出”覆盖整条线程的全部回调）。
# 函数用途: 锁定同一句柄前后作业重叠时须等全部池级回执。
def test_overlapping_jobs_need_every_pool_receipt(monkeypatch):
    handle = InterruptHandle()
    tail, release, late_ran, late_noted = (threading.Event() for _ in range(4))
    jobs = []
    original_job, original_note = InterruptHandle._run_cleanup_job, InterruptHandle._note_job_returned

    def held(self, run):
        original_job(self, run)
        if self is handle:
            jobs.append(run)
            if len(jobs) == 1:
                tail.set()
                assert release.wait(5)

    def noted(self, run):
        original_note(self, run)
        if self is handle:
            late_noted.set()

    monkeypatch.setattr(InterruptHandle, "_run_cleanup_job", held)
    monkeypatch.setattr(InterruptHandle, "_note_job_returned", noted)
    try:
        with register_interruptible("s4-1i-overlap", handle=handle):
            with register_interrupt_callback(lambda: None):
                handle.cancel()
                assert tail.wait(5)
                with register_interrupt_callback(late_ran.set):
                    assert late_ran.wait(5)
            assert late_noted.wait(5)
        assert len(jobs) == 2 and jobs[0] is jobs[1]
        assert handle._cleanup_done.wait(5)
        assert handle.cleanup_pending
        before = time.monotonic()
        assert not handle.wait_cleanup_until(before + 0.04)
        assert time.monotonic() - before < 0.25
    finally:
        release.set()
    assert handle.wait_cleanup_until(time.monotonic() + 5)
    assert not handle.cleanup_pending


# LLM: 提交失败等价于原清理线程未能出生：回调不执行、重复取消不重试、责任一直保留、等待立即返回 False。
# 函数用途: 锁定提交失败的未知保留语义。
def test_submit_failure_stays_pending_and_is_not_retried(monkeypatch):
    handle = InterruptHandle()
    callback = Mock()
    pool = Mock()
    pool.submit.side_effect = RuntimeError("controlled-cleanup-submit-failure")
    monkeypatch.setattr(interrupt, "_handle_cleanups", lambda: pool)
    with register_interruptible("s4-1i-submit-failure", handle=handle), register_interrupt_callback(callback):
        handle.cancel()
        handle.cancel()
    before = time.monotonic()
    assert not handle.wait_cleanup_until(before + 1)
    assert time.monotonic() - before < 0.25
    assert handle.cleanup_pending
    pool.submit.assert_called_once()
    callback.assert_not_called()


# LLM: 原清理线程在 3.14t 继承启动它的线程的上下文副本，3.12 为空上下文；共享池作业必须看到同样的值。
# 函数用途: 锁定回调运行上下文与原清理线程出生时一致。
def test_callback_context_matches_thread_birth_rule():
    handle = InterruptHandle()
    seen = []
    token = _PROBE.set("canceller")
    try:
        with register_interruptible("s4-1i-context", handle=handle), register_interrupt_callback(
                lambda: seen.append(_PROBE.get())):
            handle.cancel()
    finally:
        _PROBE.reset(token)
    assert handle.wait_cleanup_until(time.monotonic() + 5)
    expected = "canceller" if getattr(sys.flags, "thread_inherit_context", False) else "unset"
    assert seen == [expected]


# LLM: 一个句柄的回调卡住只占一个工位；池按需补工位，另一个句柄的清理照常完成。
# 函数用途: 锁定慢回调不饿死其它句柄。
def test_slow_cleanup_does_not_block_other_handles():
    blocked, release = threading.Event(), threading.Event()
    slow = InterruptHandle()

    def stuck():
        blocked.set()
        assert release.wait(5)

    result = {}

    def other():
        result["fast"] = _cancelled_cycle("s4-1i-fast", lambda: None)

    try:
        with register_interruptible("s4-1i-slow", handle=slow), register_interrupt_callback(stuck):
            slow.cancel()
            assert blocked.wait(5)
            driver = threading.Thread(target=other, name="s4-1i-other-worker")
            driver.start()
            driver.join(5)
            assert not result["fast"].cleanup_pending
            assert slow.cleanup_pending
    finally:
        release.set()
    assert slow.wait_cleanup_until(time.monotonic() + 5)
