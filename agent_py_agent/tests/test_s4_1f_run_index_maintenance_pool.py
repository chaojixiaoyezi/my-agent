"""S4-1f：子代理运行索引的后台维护改由常驻池执行。

S3 macOS 门（60 会话）的线程归因里，`_start_run_index_maintenance` 每次维护新建一个线程，约 52 次/min。
改为常驻池（工位空闲超时才退役）后：

- 依次触发的多次维护复用同一个池线程，不再每次新建；
- 同一工作区仍然单飞，句柄的 join/is_alive 与原 Thread 用法一致；
- 维护在空 Context 里运行，不继承调用方的上下文变量（取消、SQLite 容量类别、连接作用域等）。
"""
from __future__ import annotations

import threading
from contextvars import ContextVar
from threading import Event

from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.services.persistence import service as persistence_service


# 函数用途: 建一个有待维护行的子代理持久化服务，并把维护体换成记录调用的替身。
def _service(tmp_path, monkeypatch, body):
    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    service = manager.persistence
    old = service._run_index_maintenance_thread
    if old is not None:
        old.join(10)
    monkeypatch.setattr(service, "_maintain_run_index", body)
    return service


# 函数用途: 触发一次后台维护并等它结束。
def _maintain_once(service):
    service.run_index.mark_pending("abandoned")
    service.prepare_run_index_for_read()
    run = service._run_index_maintenance_thread
    assert run is not None
    run.join(10)
    assert not run.is_alive()


# 调用方在维护收尾的最后一步就被唤醒，紧接着的下一次提交可能看不到空闲工位而多建一个，
#   所以上界是池的工位数而不是 1（原先 40 次维护新建 40 个线程）。
def test_sequential_maintenance_reuses_pool_threads(tmp_path, monkeypatch):
    seen = []
    service = _service(tmp_path, monkeypatch, lambda: seen.append(threading.current_thread().name))
    started = []
    real_start = threading.Thread.start

    def counting_start(thread):
        if thread.name.startswith("subagent-run-index"):
            started.append(thread.name)
        return real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", counting_start)
    for _ in range(40):
        _maintain_once(service)
    assert len(seen) == 40
    assert len(started) <= persistence_service._RUN_INDEX_MAINTENANCE_WORKERS_COUNT, started
    assert all(name.startswith("subagent-run-index") for name in seen)


def test_same_workspace_stays_single_flight_and_handle_tracks_completion(tmp_path, monkeypatch):
    entered, release = Event(), Event()
    calls = []

    def blocked():
        calls.append("run")
        entered.set()
        assert release.wait(10)

    service = _service(tmp_path, monkeypatch, blocked)
    service.run_index.mark_pending("abandoned")
    service.prepare_run_index_for_read()
    run = service._run_index_maintenance_thread
    try:
        assert entered.wait(10)
        service.prepare_run_index_for_read()
        assert service._run_index_maintenance_thread is run
        run.join(0.05)
        assert run.is_alive()
    finally:
        release.set()
    run.join(10)
    assert not run.is_alive()
    assert calls == ["run"]


_CALLER_MARK: ContextVar[str | None] = ContextVar("s4_1f_caller_mark", default=None)


# 维护看不到调用方设的变量；维护里设的变量也不留给同一工位上的下一次维护。
def test_maintenance_runs_in_an_empty_context(tmp_path, monkeypatch):
    observed = []

    def body():
        observed.append(_CALLER_MARK.get())
        _CALLER_MARK.set("set-inside-maintenance")

    service = _service(tmp_path, monkeypatch, body)
    token = _CALLER_MARK.set("caller")
    try:
        for _ in range(3):
            _maintain_once(service)
    finally:
        _CALLER_MARK.reset(token)
    assert observed == [None, None, None]
    assert persistence_service._RUN_INDEX_MAINTENANCE_ACTIVE.get(service.workspace.absolute()) is None
