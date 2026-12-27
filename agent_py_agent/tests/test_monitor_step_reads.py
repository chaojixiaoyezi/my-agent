"""定时任务每拍的读取次数、领取竞争与下一拍换代。"""
import time

from agent_py_agent.agent.conversation.store_wakes import WakePlanningCursor
from agent_py_agent.agent.scheduler.repository import SchedulerRunFinish
from agent_py_agent.agent.user_space.storage_lanes import STORAGE_LANE_SLICE_MS
from agent_py_agent.tests.test_m1_post_storm_quiet import BOTH
from agent_py_agent.tests.test_scheduler_closed_tick import _running
from agent_py_agent.tests.test_scheduler_round_cost import _history_case


@BOTH
def test_closed_cursor_uses_remaining_slice(tmp_path, kind, monkeypatch):
    _, repo, service, job = _history_case(tmp_path, kind, 3000)
    claim = _running(repo, service, job)
    repo.finish_run(*claim, SchedulerRunFinish(status="done", now=953))
    observed = []
    page = WakePlanningCursor.page

    def read(cursor, *, limit, deadline):
        observed.append(deadline)
        return page(cursor, limit=limit, deadline=deadline)

    monkeypatch.setattr(WakePlanningCursor, "page", read)
    start = time.monotonic()
    service._tick_progress._attention_scan_after = start + 30
    stop = start + STORAGE_LANE_SLICE_MS / 2000
    assert not service.prepare_tick_slice(now=954, deadline=stop, limit=16)
    first = time.monotonic()
    assert service.tick_slice_idle(now=955)
    assert observed[0] == stop
    assert first < observed[1] <= time.monotonic() + STORAGE_LANE_SLICE_MS / 1000
    assert not service.prepare_tick_slice(now=956, deadline=start, limit=16)
    assert observed[-1] == start
    assert not service.tick_slice_idle(now=1000)
