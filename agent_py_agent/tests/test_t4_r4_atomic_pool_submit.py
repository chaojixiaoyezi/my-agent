"""第 4 批三方盲审 R4（T4-05）：持久守护池的提交是原子的，调用方的失败回滚因此成立。

标准库 submit 先把作业放进队列、再扩容线程；扩容抛错（起线程失败）时作业已在队列里，调用方却按“没交出去”回滚：
- 进程记录读者：归还读额度后，留在队列里的读取之后执行、再归还一次（BoundedSemaphore 超额）；
- 历史修复：一轮里第二个作业提交失败，列表推导中断，后面的作业永远占着运行位、不再入队；
- 停止清理：Future 被丢掉，清理里漏出的异常静默消失；提交失败时登记一直停在“在途”。

锁定：
- 扩容失败、作业还没被工位领走：submit 原样上抛，作业永不执行；已被领走：按已提交返回它正在跑的 Future；
- 历史修复一轮提交失败：已交出去的照常做完，没交出去的归还运行位、退回队列，再上抛；
- 进程记录读者起不来时读额度只归还一次、读取不会之后再跑；其它提交异常同样归还后上抛，不留下永不完成的批次；
- 停止清理提交失败时登记记为结束且未确认（退出证明仍缺 physical_exit）；清理里漏出的异常记告警。
"""
from __future__ import annotations

import logging
import threading
import time

import pytest

from agent_py_agent.agent.concurrency import daemon_executor
from agent_py_agent.agent.concurrency.daemon_executor import DurableDaemonThreadPoolExecutor
from agent_py_agent.agent.conversation import task_resources
from agent_py_agent.agent.gateway_parts import control_service, request_context, stop_convergence
from agent_py_agent.agent.tooling import process_session_store as store_module


class _ThreadsFail:
    """daemon_executor 看到的 threading：起工位线程失败，其余照旧。"""

    def __getattr__(self, name):
        return getattr(threading, name)

    class Thread(threading.Thread):
        def start(self):
            raise RuntimeError("can't start new thread")


def _until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


# 扩容失败、作业还没被领走：submit 上抛，作业永不执行；之后的提交照常执行，队列里不留东西。
def test_a_submit_whose_worker_cannot_start_raises_and_never_runs(monkeypatch):
    pool = DurableDaemonThreadPoolExecutor(max_workers=2, thread_name_prefix="t4-r4-atomic")
    ran = []
    try:
        with monkeypatch.context() as patch:
            patch.setattr(daemon_executor, "threading", _ThreadsFail())
            with pytest.raises(RuntimeError, match="can't start new thread"):
                pool.submit(ran.append, "lost")
        assert pool.submit(ran.append, "later").result(5) is None
        assert ran == ["later"], "提交失败的作业永不执行"
        assert _until(lambda: pool._work_queue.qsize() == 0)
    finally:
        pool.shutdown(wait=True)


# 扩容失败前已有工位领走了这件作业（它已在跑）：按已提交返回它的 Future，并记一条告警。
def test_a_submit_whose_work_was_already_taken_returns_the_running_future(monkeypatch, caplog):
    pool = DurableDaemonThreadPoolExecutor(max_workers=2, thread_name_prefix="t4-r4-taken")
    taken = []

    class _TakeThenFail(_ThreadsFail):
        class Thread(threading.Thread):
            def start(self):
                item = pool._work_queue.get_nowait()
                assert item.future.set_running_or_notify_cancel()
                taken.append(item)
                raise RuntimeError("can't start new thread")

    try:
        with monkeypatch.context() as patch, caplog.at_level(logging.WARNING, logger="concurrent.futures"):
            patch.setattr(daemon_executor, "threading", _TakeThenFail())
            future = pool.submit(lambda: "unused")
        assert taken and future is taken[0].future and future.running()
        assert any("worker took the work" in record.getMessage() for record in caplog.records)
    finally:
        for item in taken:
            item.future.set_result(None)
        pool.shutdown(wait=True)


@pytest.fixture
def repair_state():
    with request_context._HISTORY_REPAIR_LOCK:
        request_context._HISTORY_REPAIR_QUEUE.clear()
        request_context._HISTORY_REPAIR_RUNNING.clear()
    yield
    with request_context._HISTORY_REPAIR_LOCK:
        request_context._HISTORY_REPAIR_QUEUE.clear()
        request_context._HISTORY_REPAIR_RUNNING.clear()


# 一轮三个修复作业，第二个提交失败：第一个照常做完；第二、三个归还运行位、退回队列；下一轮把它们做完。
def test_a_history_repair_round_requeues_the_jobs_it_could_not_submit(monkeypatch, repair_state):
    seen = []

    def repair(job):
        try:
            seen.append(job[0][1])
        finally:
            with request_context._HISTORY_REPAIR_LOCK:
                request_context._HISTORY_REPAIR_RUNNING.discard(job[0])

    monkeypatch.setattr(request_context, "_maintain_history_repair", repair)
    real = request_context._HISTORY_REPAIR_WORKERS

    class _SecondFails:
        calls = 0

        def submit(self, *args):
            self.calls += 1
            if self.calls == 2:
                raise RuntimeError("can't start new thread")
            return real.submit(*args)

    monkeypatch.setattr(request_context, "_HISTORY_REPAIR_WORKERS", _SecondFails())
    with request_context._HISTORY_REPAIR_LOCK:
        for index in range(3):
            request_context._HISTORY_REPAIR_QUEUE[("root", f"partial-{index}")] = (object(), 0, 0.0, "")
    with pytest.raises(RuntimeError, match="can't start new thread"):
        request_context.maintain_gateway_history_repairs(limit=3)
    assert seen == ["partial-0"], "已交出去的作业照常做完才上抛"
    with request_context._HISTORY_REPAIR_LOCK:
        assert not request_context._HISTORY_REPAIR_RUNNING, "没交出去的作业不再占着运行位"
        assert sorted(key[1] for key in request_context._HISTORY_REPAIR_QUEUE) == ["partial-1", "partial-2"]
    monkeypatch.setattr(request_context, "_HISTORY_REPAIR_WORKERS", real)
    assert request_context.maintain_gateway_history_repairs(limit=3) == 2
    assert sorted(seen) == ["partial-0", "partial-1", "partial-2"]


@pytest.fixture
def list_batches():
    keys = []
    yield keys
    with store_module._PROCESS_RECORDS_PROJECTION_LOCK:
        for key in keys:
            store_module._PROCESS_RECORDS_SCAN_BATCHES.pop(key, None)


def _list_read(key, operation, unavailable=lambda reason: ("unavailable", reason)):
    return store_module.ProcessSessionStore._bounded_list_read(None, key, operation, time.monotonic() + 5, unavailable)


# 进程记录读者起不来：按读不到返回，读额度只归还一次；之后有工位了，这次读取也不会再跑、再归还一次。
def test_a_process_list_read_whose_reader_cannot_start_never_runs_later(monkeypatch, list_batches):
    readers = DurableDaemonThreadPoolExecutor(max_workers=2, thread_name_prefix="t4-r4-list")
    slots = threading.BoundedSemaphore(2)
    monkeypatch.setattr(store_module, "_PROCESS_RECORDS_SCAN_READERS", readers)
    monkeypatch.setattr(store_module, "_PROCESS_RECORDS_SCAN_SLOTS", slots)
    key = ("/t4-r4-list-root", False)
    list_batches.append(key)
    ran = []
    try:
        with monkeypatch.context() as patch:
            patch.setattr(daemon_executor, "threading", _ThreadsFail())
            assert _list_read(key, lambda: ran.append(1) or ([], [])) == ("unavailable", "RuntimeError")
        assert key not in store_module._PROCESS_RECORDS_SCAN_BATCHES and slots._value == 2
        assert readers.submit(lambda: None).result(5) is None
        assert ran == [] and slots._value == 2, "提交失败的读取不会之后再跑、再归还一次额度"
    finally:
        readers.shutdown(wait=True)


# 提交抛出 RuntimeError 以外的异常：额度与合并批次同样归还后原样上抛（原先留下永不完成的批次与被占的额度）。
def test_other_reader_submit_errors_release_capacity_and_raise(monkeypatch, list_batches):
    class _Broken:
        def submit(self, *_args):
            raise LookupError("t4-r4 reader pool broke")

    slots = threading.BoundedSemaphore(2)
    monkeypatch.setattr(store_module, "_PROCESS_RECORDS_SCAN_READERS", _Broken())
    monkeypatch.setattr(store_module, "_PROCESS_RECORDS_SCAN_SLOTS", slots)
    key = ("/t4-r4-broken-root", False)
    list_batches.append(key)
    with pytest.raises(LookupError):
        _list_read(key, lambda: ([], []))
    assert key not in store_module._PROCESS_RECORDS_SCAN_BATCHES and slots._value == 2


@pytest.fixture
def cleanup_ids():
    ids = []
    yield ids
    with stop_convergence._LOCK:
        for target_id in ids:
            stop_convergence._CLEANUPS.pop(target_id, None)


# 停止清理没能交给清理池：登记改记结束且未确认（不再占着在途名额），退出证明照旧缺 physical_exit，再上抛。
def test_a_stop_cleanup_that_cannot_be_submitted_is_not_left_in_flight(monkeypatch, cleanup_ids):
    class _Refusing:
        def submit(self, *_args):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(control_service, "_STOP_CLEANUPS", _Refusing())
    request_id = "t4-r4-stop-refused"
    cleanup_ids.append(request_id)
    with pytest.raises(RuntimeError, match="can't start new thread"):
        control_service._cancel_request_execution(request_id, resources=object())
    with stop_convergence._LOCK:
        assert stop_convergence._CLEANUPS[request_id] is False
    assert not stop_convergence.cleanup_confirmed(request_id)
    assert stop_convergence._cleanup_blocker(request_id) is not None, "没执行的清理不能被当成已确认"


# 清理里漏出的异常记一条告警（原先留在没人读的 Future 里静默消失）；登记照旧记为未确认。
def test_a_stop_cleanup_exception_is_reported(monkeypatch, caplog, cleanup_ids):
    def broken(_resources, *, redo_window_seconds=0.0):
        raise ValueError("t4-r4 cleanup broke")

    monkeypatch.setattr(task_resources, "cleanup_task_resources", broken)
    pool = DurableDaemonThreadPoolExecutor(max_workers=1, thread_name_prefix="t4-r4-stop")
    monkeypatch.setattr(control_service, "_STOP_CLEANUPS", pool)
    request_id = "t4-r4-stop-broken"
    cleanup_ids.append(request_id)
    try:
        with caplog.at_level(logging.WARNING, logger=stop_convergence.__name__):
            control_service._cancel_request_execution(request_id, resources=object())
            assert _until(lambda: any("STOP_CLEANUP_FAILED ValueError" in record.getMessage()
                                      for record in caplog.records))
    finally:
        pool.shutdown(wait=True)
    with stop_convergence._LOCK:
        assert stop_convergence._CLEANUPS[request_id] is False
