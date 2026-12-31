"""只给轮询器提供内存里的到期页和历史页，不写账、不投递唤醒。"""

import time
from types import SimpleNamespace

from agent_py_agent.agent.scheduler import dispatch
from agent_py_agent.agent.scheduler.repository import SchedulerRepository


def _slices(monkeypatch, dispatch_page, history_page):
    def empty(**_):
        return []

    repo = SimpleNamespace(
        recover_pending_asset_batch=lambda: None, waiting_run_id_page=lambda page, *, include: [],
        recover_interrupted_executions=empty, reserve_due_runs=empty, reserve_event_runs=empty,
        _advance_history_index_slice=history_page, _tick_store_view=lambda page: {"jobs": {}},
        _release_tick_store_source=lambda: None,
    )
    service = SimpleNamespace(repository=repo, _begin_due_check=lambda: None, cancellation_handler=None,
                              slow_transition_seconds=lambda: float("inf"))
    monkeypatch.setattr(dispatch, "_dispatch_queued_runs", dispatch_page)
    progress = dispatch.SchedulerTickProgress()

    def tick():
        ready = []
        progress.run(service, now=1001., deadline=time.monotonic() + 30, limit=1, notify=None,
                     ready_wake_ids=ready, direct_history=True)
        assert not progress._phase_waits
        return ready

    return progress, tick


def test_completed_partial_history_page_rotates_with_continuously_due_dispatch(monkeypatch):
    seen = []

    def dispatch_page(_service, *, now, page, limit):
        seen.append("dispatch")
        page.yield_after = True
        return []

    def history_page(*, deadline):
        seen.append("history")
        return {"complete": False, "rows": 1, "bytes": 12}

    progress, tick = _slices(monkeypatch, dispatch_page, history_page)
    for _ in range(8):
        assert tick() == []
    assert progress.history_pending
    assert seen == ["dispatch", "history"] * 4


def test_completed_partial_page_rotates_but_unstarted_history_resumes_before_redispatch(monkeypatch):
    order = []
    history = iter(({"complete": False, "rows": 1, "bytes": 12},))

    def dispatch_page(_service, *, now, page, limit):
        order.append("dispatch")
        return ["wake"]

    def history_page(*, deadline):
        order.append("history")
        return next(history)

    progress, tick = _slices(monkeypatch, dispatch_page, history_page)
    assert tick() == ["wake"] and progress.phase == 0 and progress.history_pending
    assert order == ["dispatch", "history"]

    # 另一拍在历史入口已经没有预算。用其原返回值，不造新的“让片”信号。
    repo = object.__new__(SchedulerRepository)
    expired = repo._advance_history_index_slice(deadline=0.)
    history = iter((expired, {"complete": True}))
    progress, tick = _slices(monkeypatch, dispatch_page, history_page)
    assert tick() == ["wake"] and progress.history_pending
    assert tick() == [] and not progress.history_pending and progress.phase == 0
    assert order == ["dispatch", "history", "dispatch", "history", "history"]
