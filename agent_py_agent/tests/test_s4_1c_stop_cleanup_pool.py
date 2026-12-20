"""S4-1c：停止清理由有界池执行，清理队列排空后不保留空闲工位。

S3 macOS 门（60 会话、3.14t）里每次停止新建一个 cancel-<请求> 线程，约占全部线程创建的 8%。

锁定：
- 分批提交时每批只启一个工位；清理确认可读后，实际线程退出，下一批不借用已结束的工位。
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
            started.append(self)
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


# (c1) 20 个独立批次：每批一个真实工位，确认后等它退出再发下一批。
def test_separate_stop_cleanup_batches_retire_their_workers(monkeypatch):
    seen = []
    _install_cleanup(monkeypatch, seen)
    started = _count_cleanup_starts(monkeypatch)
    for index in range(20):
        request_id = f"s41c-seq-{index}"
        control_service._cancel_request_execution(request_id, resources=f"batch-{index}")
        assert _wait(lambda request_id=request_id: cleanup_confirmed(request_id)), request_id
        assert len(started) == index + 1
        worker = started[index]
        worker.join(timeout=5.0)
        assert not worker.is_alive(), request_id
    assert [resources for resources, _probe, _name in seen] == [f"batch-{index}" for index in range(20)]


# 一个工位执行首项时同步提交其余项，保证它们已经排队，不靠 sleep 凑同批。
def test_sequential_stop_cleanups_reuse_pool_workers(monkeypatch):
    seen = []
    started = _count_cleanup_starts(monkeypatch)
    request_ids = [f"s41c-batch-{index}" for index in range(20)]

    def cleanup(index, *, redo_window_seconds=0.0):
        seen.append(index)
        if index == 0:
            for next_index in range(1, len(request_ids)):
                control_service._cancel_request_execution(request_ids[next_index], resources=next_index)
        return _confirmed_report()

    with control_service.DurableDaemonThreadPoolExecutor(
        max_workers=1, thread_name_prefix="stop-cleanup", idle_timeout_seconds=0,
    ) as pool:
        monkeypatch.setattr(control_service, "_STOP_CLEANUPS", pool)
        monkeypatch.setattr(task_resources, "cleanup_task_resources", cleanup)
        control_service._cancel_request_execution(request_ids[0], resources=0)
        assert _wait(lambda: cleanup_confirmed(request_ids[-1]))

    assert seen == list(range(20))
    assert all(cleanup_confirmed(request_id) for request_id in request_ids)
    assert len(started) == 1 and not started[0].is_alive()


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
