"""S4-1c：停止整树清理改由常驻守护池执行，不再每次停止新建线程。

S3 macOS 门（60 会话、3.14t）里每次停止新建一个 cancel-<请求> 线程，约占全部线程创建的 8%。

锁定：
- 依次完成的停止清理复用池里的工位，不再每次新建线程；清理结束照常登记为已确认。
- 清理在新的空 Context 里运行：调用方（控制面）的上下文变量看不到，前一次清理设置的也不会留给下一次。
- 清理期间工位线程名是 cancel-<请求>，栈转储里仍认得出；清理结束后恢复池名。
"""
from __future__ import annotations

import threading
import time
from contextvars import ContextVar

from agent_py_agent.agent.conversation import task_resources
from agent_py_agent.agent.gateway_parts import control_service
from agent_py_agent.agent.gateway_parts.stop_convergence import cleanup_confirmed

_PROBE: ContextVar[str | None] = ContextVar("s4_1c_probe", default=None)


def _confirmed_report():
    return {"main": {"status": "not_selected"}, "children": {"ok": True}}


def _install_cleanup(monkeypatch, seen):
    def cleanup(resources, *, redo_window_seconds=0.0):
        seen.append((resources, _PROBE.get(), threading.current_thread().name))
        _PROBE.set("set-inside-cleanup")
        return _confirmed_report()

    monkeypatch.setattr(task_resources, "cleanup_task_resources", cleanup)


def _count_cleanup_starts(monkeypatch):
    started = []
    original = threading.Thread.start

    def counting(self):
        if self.name.startswith(("stop-cleanup", "cancel-")):
            started.append(self.name)
        return original(self)

    monkeypatch.setattr(threading.Thread, "start", counting)
    return started


def _wait(predicate, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


# (c1) 20 次依次完成的停止清理，新建的清理线程不超过 1 个；每次都登记为已确认。
def test_sequential_stop_cleanups_reuse_pool_workers(monkeypatch):
    seen = []
    _install_cleanup(monkeypatch, seen)
    started = _count_cleanup_starts(monkeypatch)
    for index in range(20):
        request_id = f"s41c-seq-{index}"
        control_service._cancel_request_execution(request_id, resources=f"batch-{index}")
        assert _wait(lambda request_id=request_id: cleanup_confirmed(request_id)), request_id
        # 等工位回到池里空等（池自己的空闲计数）再发下一次，确认是复用而不是新建。
        assert _wait(lambda: control_service._STOP_CLEANUPS._waiting_workers >= 1)
    assert [resources for resources, _probe, _name in seen] == [f"batch-{index}" for index in range(20)]
    assert len(started) <= 1, started


# (c2) 清理看不到调用方的上下文变量，前一次清理设置的也不留给下一次；清理期间线程名是 cancel-<请求>。
def test_cleanup_runs_in_a_fresh_empty_context_under_its_request_name(monkeypatch):
    seen = []
    _install_cleanup(monkeypatch, seen)
    token = _PROBE.set("control-plane")
    try:
        control_service._cancel_request_execution("s41c-ctx-1", resources="first")
        assert _wait(lambda: cleanup_confirmed("s41c-ctx-1"))
        control_service._cancel_request_execution("s41c-ctx-2", resources="second")
        assert _wait(lambda: cleanup_confirmed("s41c-ctx-2"))
    finally:
        _PROBE.reset(token)
    assert [(probe, name) for _resources, probe, name in seen] == [(None, "cancel-s41c-ctx-1"),
                                                                   (None, "cancel-s41c-ctx-2")]
    assert _wait(lambda: all(not thread.name.startswith("cancel-s41c-ctx") for thread in threading.enumerate()))
