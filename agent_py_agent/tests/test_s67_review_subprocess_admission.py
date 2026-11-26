"""S6/S7 三路评审裁决：前台子进程准入的名额归还与公平排队（T6-01/T6-11/T6-12/T6-16/T7-02/T7-08）。"""
from __future__ import annotations

import contextvars
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import capacity_profile, subprocess_admission
from agent_py_agent.agent.common.subprocess_admission import (
    SubprocessAdmissionGate,
    SubprocessAdmissionTimeout,
    record_lease_process_exit,
)


# 函数用途: 把确证线程的轮询间隔调短，测试不必等满一秒。
@pytest.fixture(autouse=True)
def _fast_late_exit_poll(monkeypatch):
    monkeypatch.setattr(subprocess_admission, "SUBPROCESS_LATE_EXIT_POLL_SECONDS", 0.02)


# 函数用途: 在测试期限内轮询条件成立。
def _eventually(predicate, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


# 函数用途: 在空白 contextvars 上下文里启动线程（3.14t 下 Thread.start 会复制调用方上下文）。
def _start(target, *args):
    thread = threading.Thread(target=target, args=args, daemon=True)
    contextvars.Context().run(thread.start)
    return thread


# LLM: 同一线程第二次申请走嵌套租约、不占新名额，所以占名额的一方各用自己的线程。
# 类用途: 在独立线程里持有一个准入名额，直到测试让它归还。
class _Holder:
    # 函数用途: 起线程领一个名额并等它领到。
    def __init__(self, gate, owner):
        self.gate, self.owner = gate, owner
        self.lease = None
        self.acquired, self.release_now = threading.Event(), threading.Event()
        self.thread = _start(self._run)
        assert self.acquired.wait(5)

    # 函数用途: 线程体：领名额、等归还信号、归还。
    def _run(self):
        self.lease = self.gate.acquire(self.owner, kind="shell", timeout_seconds=5.0)
        self.acquired.set()
        self.release_now.wait(10)
        self.gate.release(self.lease)

    # 函数用途: 让线程归还名额并等它结束。
    def release(self):
        self.release_now.set()
        self.thread.join(5)
        assert not self.thread.is_alive()


# 函数用途: T7-02 生产形态：真实子进程在 slot 退出时还活着，名额先保留，子进程退出后由后台确证归还。
def test_retained_slot_returns_after_real_child_exits():
    gate = SubprocessAdmissionGate(capacity=1)
    with capacity_profile.gateway_hosted_scope():
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.4)"])
        try:
            with gate.slot("owner/a", kind="shell", timeout_seconds=1.0) as lease:
                record_lease_process_exit(lease, proc)
            assert lease.state == "unconfirmed_retained"
            assert gate.snapshot()["unconfirmed"] == 1
            with pytest.raises(SubprocessAdmissionTimeout):
                gate.acquire("owner/b", kind="shell", timeout_seconds=0.05)
            assert _eventually(lambda: gate.snapshot()["unconfirmed"] == 0)
            assert proc.returncode == 0 and lease.state == "released" and lease.exit_probe is None
            again = gate.acquire("owner/b", kind="shell", timeout_seconds=0)
            gate.release(again)
        finally:
            proc.kill()
            proc.wait(timeout=5)


# 函数用途: T6-01：确证先于 release 到达时记为事实，随后的未确认 release 直接归还名额而不是永久保留。
def test_confirm_before_release_is_not_lost():
    gate = SubprocessAdmissionGate(capacity=1)
    with capacity_profile.gateway_hosted_scope():
        lease = gate.acquire("owner/a", kind="shell", timeout_seconds=1.0)
        gate.confirm_late_exit(lease)
        gate.release(lease, exit_confirmed=False)
        snap = gate.snapshot()
        assert (snap["active"], snap["unconfirmed"]) == (0, 0)
        again = gate.acquire("owner/b", kind="shell", timeout_seconds=0)
        gate.release(again)


# 函数用途: T6-11：owner 唯一的等待者超时或取消离开后，不能留下幽灵饥饿记录挡住别人的空闲名额。
@pytest.mark.parametrize("leave", ["timeout", "cancel"])
def test_abandoned_waiter_leaves_no_phantom_starvation(leave):
    gate = SubprocessAdmissionGate(capacity=2)
    with capacity_profile.gateway_hosted_scope():
        held = [_Holder(gate, "owner/b") for _ in range(2)]
        if leave == "timeout":
            with pytest.raises(SubprocessAdmissionTimeout):
                gate.acquire("owner/a", kind="shell", timeout_seconds=0.15)
        else:
            calls = []

            def cancel_on_second_call():
                calls.append(1)
                if len(calls) >= 2:
                    raise RuntimeError("cancelled while queued")

            with pytest.raises(RuntimeError):
                gate.acquire("owner/a", kind="shell", timeout_seconds=5.0, check_cancelled=cancel_on_second_call)
        held.pop().release()
        started = time.monotonic()
        lease = gate.acquire("owner/b", kind="shell", timeout_seconds=1.0)
        assert time.monotonic() - started < 0.5
        gate.release(lease)
        held.pop().release()
        assert gate.snapshot()["waiting"] == 0


# 函数用途: T6-16：等待者在锁外的取消检查里越过期限，期间空出的名额不能再发给这个已过期的请求。
def test_expired_waiter_does_not_take_freed_slot():
    gate = SubprocessAdmissionGate(capacity=1)
    with capacity_profile.gateway_hosted_scope():
        holder = _Holder(gate, "owner/holder")
        calls = []

        def slow_check():
            calls.append(1)
            if len(calls) == 2:
                time.sleep(0.25)
                holder.release()

        with pytest.raises(SubprocessAdmissionTimeout):
            gate.acquire("owner/late", kind="shell", timeout_seconds=0.1, check_cancelled=slow_check)
        snap = gate.snapshot()
        assert (snap["active"], snap["waiting"]) == (0, 0)


# 函数用途: T6-12：嵌套租约的子进程未确认退出时单独保留名额，外层归还不能把仍活着的内层子进程一并放掉。
def test_nested_unconfirmed_exit_keeps_a_slot_until_confirmed():
    gate = SubprocessAdmissionGate(capacity=1)
    alive = {"value": True}
    child = SimpleNamespace(poll=lambda: None if alive["value"] else 0)
    with capacity_profile.gateway_hosted_scope():
        with gate.slot("owner/a", kind="shell", timeout_seconds=1.0) as outer:
            with gate.slot("owner/a", kind="sandbox", timeout_seconds=1.0) as inner:
                assert inner.state == "nested"
                record_lease_process_exit(inner, child)
            record_lease_process_exit(outer, None)
        snap = gate.snapshot()
        assert (snap["active"], snap["unconfirmed"]) == (0, 1)
        with pytest.raises(SubprocessAdmissionTimeout):
            gate.acquire("owner/b", kind="shell", timeout_seconds=0.05)
        alive["value"] = False
        assert _eventually(lambda: gate.snapshot()["unconfirmed"] == 0)
        lease = gate.acquire("owner/b", kind="shell", timeout_seconds=0)
        gate.release(lease)


# 函数用途: 确证线程只在有保留租约时存在；探针抛异常按未确认保留，清单清空后线程退出。
def test_reaper_keeps_slot_on_probe_error_and_exits_when_idle():
    gate = SubprocessAdmissionGate(capacity=2)
    state = {"raise": True}

    def probe():
        if state["raise"]:
            raise OSError("probe failed")
        return True

    with capacity_profile.gateway_hosted_scope():
        lease = gate.acquire("owner/a", kind="shell", timeout_seconds=1.0)
        gate.release(lease, exit_confirmed=False, exit_probe=probe)
        time.sleep(0.1)
        assert gate.snapshot()["unconfirmed"] == 1 and lease.state == "unconfirmed_retained"
        state["raise"] = False
        assert _eventually(lambda: gate.snapshot()["unconfirmed"] == 0)
        assert _eventually(lambda: not gate._reaper_running)


# 函数用途: T7-08：fork 子进程丢弃继承的全局闸门；初始化锁即使被父进程别的线程持有也换成新锁。
def test_fork_reset_drops_inherited_gate_and_lock(monkeypatch):
    held_lock = threading.Lock()
    monkeypatch.setattr(subprocess_admission, "_global_gate", SubprocessAdmissionGate(capacity=1))
    monkeypatch.setattr(subprocess_admission, "_global_gate_lock", held_lock)
    assert held_lock.acquire(timeout=1)
    try:
        subprocess_admission._reset_global_gate_after_fork()
        assert subprocess_admission._global_gate is None
        assert subprocess_admission._global_gate_lock is not held_lock
        assert subprocess_admission._global_gate_lock.acquire(blocking=False)
        subprocess_admission._global_gate_lock.release()
    finally:
        held_lock.release()
