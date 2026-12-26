"""早就停下、状态却没写完的旧登记永远查不出新结果：看它们的次数必须随时间放稀，有变化或有活在跑时照旧。"""

import sqlite3
import time
from concurrent.futures import Future
from contextlib import closing

import pytest

from agent_py_agent.agent.common.cleanup_calendar import DAY_SECONDS
from agent_py_agent.agent.runtime_db.current_obligations import (
    CURRENT_OBLIGATION_INDEX_SQL,
    has_running_attempt,
)
from agent_py_agent.cli import gateway_loops
from agent_py_agent.tests.test_gateway_orphan_reconciler import _context, _scoped_restart_fixture


# 类用途: 同步执行提交，时间全由测试的时钟推进。
class _Sync:
    # 函数用途: 立刻执行并返回已结束的 future。
    def submit(self, operation, *args):
        future = Future()
        future.set_result(operation(*args))
        return future


# 函数用途: 造一个只差执行结果的收敛器，每次查看都记下时刻，回报由测试决定。
@pytest.fixture(params=["base", "owner"])
def lane(request, tmp_path, monkeypatch):
    base, owner, _ = _scoped_restart_fixture(tmp_path)
    monkeypatch.setattr(gateway_loops, "_gateway_agent_from_context", lambda _: base)
    loop = gateway_loops._GatewayOrphanReconciler(_context(base, tmp_path))
    loop._next_discovery_at = float("inf")
    loop._bootstrap = False
    loop._base_executor = loop._owner_executor = _Sync()
    loop.clock, loop.looks = [1000.0], []
    loop.report = {"orphan_idle": False, "orphan_quiet": True}
    monkeypatch.setattr(gateway_loops.time, "monotonic", lambda: loop.clock[0])
    monkeypatch.setattr(loop, "_follow_journal", lambda now: None)

    # 函数用途: 代替真正的巡检，只记下来看过。
    def look(*_args, **_options):
        loop.looks.append(loop.clock[0])
        return dict(loop.report)

    loop._base_pending = request.param == "base"
    if request.param == "base":
        monkeypatch.setattr(loop, "_sweep_base", look)
        loop.ref = "local/main"
    else:
        monkeypatch.setattr(loop, "_sweep_owner", look)
        loop._watch(owner)
        loop.ref = loop._owner_ref(loop._owner_key(owner))
    return loop


# 函数用途: 按秒推进时钟，每次都走正式节拍入口。
def _run(loop, seconds):
    end = loop.clock[0] + seconds
    while loop.clock[0] < end:
        loop._async_tick(now=loop.clock[0])
        loop.clock[0] += 5.0


# 函数用途: 一天里看的次数从 1,440 次降到几十次，但任何一次都不晚于已等时间的四分之一。
def test_old_rows_are_looked_at_ever_more_rarely(lane):
    _run(lane, 86_400)
    gaps = [later - earlier for earlier, later in zip(lane.looks, lane.looks[1:])]
    assert len(lane.looks) < 60
    assert all(gap <= max(lane.interval, (at - lane.looks[0]) / 4) + 10 for gap, at in zip(gaps, lane.looks))
    assert max(gaps) > 3600


# 函数用途: 放稀以后来了变化，下一次照正常间隔看，之后重新从密到稀。
def test_a_change_brings_the_normal_pace_back(lane):
    _run(lane, 40_000)
    seen = len(lane.looks)
    lane._note_owner_ref(lane.ref, changed=True)
    _run(lane, 10)
    assert len(lane.looks) == seen + 1
    _run(lane, 240)
    assert len(lane.looks) >= seen + 4


# 函数用途: 有活在跑、没查清或办成了事时保持原来的间隔。
@pytest.mark.parametrize("report", [{"orphan_idle": False, "orphan_quiet": False}, {"orphan_idle": False}])
def test_running_work_keeps_the_normal_pace(lane, report):
    lane.report = report
    _run(lane, 3600)
    assert len(lane.looks) >= 3600 / (lane.interval + 5) - 2


# 函数用途: 查清已无登记的人出名单，不留下任何排期。
def test_a_settled_person_leaves_no_trace(lane):
    _run(lane, 10_000)
    lane.report = {"orphan_idle": True, "orphan_quiet": False}
    _run(lane, 10_000)
    seen = len(lane.looks)
    _run(lane, 50_000)
    assert len(lane.looks) == seen
    assert not (lane._watched or lane._ready or lane._quiet_since)
    lane._note_owner_ref(lane.ref, changed=True)
    _run(lane, 10)
    assert len(lane.looks) == seen + 1


# 函数用途: 分清三种登记：执行轮早已结束的、正在跑的、一天前开始却再没消息的。
def test_only_a_recent_running_attempt_keeps_the_pace():
    now = time.time()
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("CREATE TABLE agent_attempts(attempt_id PRIMARY KEY, agent_run_id, status, started_at, ended_at);"
                         + CURRENT_OBLIGATION_INDEX_SQL[0])
        db.executemany("INSERT INTO agent_attempts VALUES (?,?,?,?,?)", [
            ("a", "run-a", "done", now - 60, now), ("b", "run-b", "pending", now - 60, 0),
            ("c", "run-c", "running", now - 2 * DAY_SECONDS, 0)])
        assert not has_running_attempt(db, started_after=now - DAY_SECONDS)
        db.execute("INSERT INTO agent_attempts VALUES ('d','run-d','running',?,0)", (now - 3600,))
        assert has_running_attempt(db, started_after=now - DAY_SECONDS)
