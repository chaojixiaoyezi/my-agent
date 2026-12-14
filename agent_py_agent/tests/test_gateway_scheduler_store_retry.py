"""调度存储短暂拥堵不应冻结整条会话；不改持久唤醒或执行权。"""

import errno
import json
import sqlite3
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends.errors import ProviderConnectionError
from agent_py_agent.agent.io.projection_read_error import ProjectionReadUnavailableError
from agent_py_agent.agent.runtime_db.operations import RuntimeRecoveryRequiredError
from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex, SchedulerDueIndexError
from agent_py_agent.agent.scheduler.repository import (
    SchedulerClaimProjectionPending,
    SchedulerStateError,
    SchedulerStoreBusyError,
)
from agent_py_agent.agent.user_space.owner_quota import OwnerQuotaUnavailable
from agent_py_agent.cli import gateway_lane_retry as retry
from agent_py_agent.cli.gateway_loops import _BackgroundMainSupervisor


def _projection(**changes):
    facts = dict(reason="projection_read_deadline", operation="open", retryable=True, effect_outcome="not_started")
    return ProjectionReadUnavailableError("synthetic-private", **(facts | changes))


def _due(cause):
    exc = SchedulerDueIndexError("synthetic-private")
    exc.__cause__ = cause
    return exc


@pytest.fixture
def lane(monkeypatch):
    sup = object.__new__(_BackgroundMainSupervisor)
    sup._lane_retry = retry.BackgroundLaneRetry()
    c = SimpleNamespace(now=0., sup=sup, scheduler=SimpleNamespace(), owner="base", tid="held")
    monkeypatch.setattr(retry, "time", SimpleNamespace(monotonic=lambda: c.now))

    def tick(error=None):
        def run(tid):
            if error is not None:
                raise error
            return ["ok"]

        c.scheduler.tick_thread = run
        return c.sup._safe_thread_tick(c.scheduler, c.owner, c.tid)

    def fail(error):
        assert tick(error) == []
        return sup._lane_retry.snapshot(c.owner)[c.tid]

    c.tick, c.fail = tick, fail
    return c


@pytest.mark.parametrize(("owner", "tid"), [("base", "held"), ("feishu-synthetic", "thread-bg-1")])
@pytest.mark.parametrize("error", [
    SchedulerStoreBusyError("busy"),
    SchedulerClaimProjectionPending(),
    SchedulerStateError("busy", error_code="SCHEDULER_STORE_BUSY"),
    _due(_projection()),
    _due(_due(_projection(reason="sqlite_read_busy", sqlite_errorcode=sqlite3.SQLITE_BUSY_SNAPSHOT))),
    _due(_projection(reason="sqlite_read_busy", sqlite_errorcode=sqlite3.SQLITE_LOCKED)),
])
def test_store_wait_bounds_and_planner_eligibility(lane, owner, tid, error, capsys):
    lane.owner, lane.tid = owner, tid
    can_retry = lane.sup._thread_lane_can_retry
    for low, high in [(0.5, 0.625), (1, 1.25), (2, 2.5), (4, 5), (6.4, 8), (6.4, 8)]:
        row = lane.fail(error)
        wait = row.deadline - lane.now
        assert low <= wait <= high
        snapshot = lane.sup._lane_retry.snapshot(owner)
        assert lane.sup._lane_retry.veto_delay(owner, snapshot, frozenset([tid]), lane.now) == wait
        assert can_retry(lane.scheduler, owner, "sibling")
        assert can_retry(lane.scheduler, "other", tid)
        lane.now = row.deadline - 0.001
        assert not can_retry(lane.scheduler, owner, tid)
        lane.now = row.deadline
        assert can_retry(lane.scheduler, owner, tid)
    assert lane.tick() == ["ok"]
    assert not lane.sup._lane_retry.snapshot(owner)
    assert 0.5 <= lane.fail(error).deadline - lane.now <= 0.625
    captured = capsys.readouterr()
    assert "[gateway-loop-error]" not in captured.err and "synthetic-private" not in captured.out


@pytest.mark.parametrize("tid", ["held", "thread-bg-1"])
def test_two_minute_window_then_one_diagnostic_and_plain_backoff(lane, tid, capsys):
    lane.tid = tid
    lane.fail(_due(_projection()))
    lane.now = 119.99
    last = lane.fail(SchedulerStoreBusyError("busy"))
    assert 120. < last.deadline <= lane.now + 8
    lane.now = last.deadline
    for delay in (30, 60, 120, 240, 480, 900, 900):
        row = lane.fail(_due(_projection()))
        assert row.deadline == lane.now + delay and not row.waiting_for_user_input
        lane.now = row.deadline
    captured = capsys.readouterr()
    events = [json.loads(s.split(" ", 1)[1]) for s in captured.out.splitlines() if s.startswith("[gateway-lane-retry]")]
    assert [e["event"] for e in events] == ["scheduler_store_backoff_exhausted"]
    assert events[0]["thread_id"] == tid and events[0]["owner"] == lane.owner
    assert "[gateway-loop-error]" not in captured.err and "synthetic-private" not in captured.out
    assert lane.tick() == ["ok"]
    assert lane.fail(_due(_projection())).deadline - lane.now <= 0.625


@pytest.mark.parametrize("error", [
    RuntimeError("SCHEDULER_STORE_BUSY projection_read_deadline"),
    SchedulerStateError("busy", error_code="SCHEDULER_STORE_BUSY", details={"effect_outcome": "unknown"}),
    SchedulerStoreBusyError("busy", details={"effect_outcome": "started"}),
    _projection(), _due(PermissionError()), _due(_projection(reason="projection_path_access_denied")),
    _due(_projection(reason="sqlite_hot_journal")), _due(_projection(reason="fd_open_exhausted")),
    _due(_projection(reason="projection_generation_changed", operation="query", effect_outcome="started")),
    _due(_projection(retryable=1)), _due(_projection(sqlite_errorcode=-251)),
    _due(_projection(sqlite_errorcode=True)), _due(_projection(sqlite_errorcode=5.0)),
    _due(_projection(sqlite_errorcode="5")),
    _due(_projection(reason="sqlite_read_busy", sqlite_errorcode=sqlite3.SQLITE_CORRUPT)),
    _due(_projection(sqlite_errorcode=sqlite3.SQLITE_IOERR)), _due(_projection(retryable=False)),
    _due(_projection(operation="query", effect_outcome="started")), _due(_projection(operation="write")),
    _due(_projection(effect_outcome="unknown")), _due(ProjectionReadUnavailableError("busy")),
])
def test_unproven_failures_keep_plain_path_and_break_short_streak(lane, error):
    lane.fail(SchedulerClaimProjectionPending())
    for seconds in (30, 60, 120, 240, 480, 900):
        assert lane.fail(error).deadline == lane.now + seconds
        lane.now += seconds
    assert lane.fail(SchedulerClaimProjectionPending()).deadline - lane.now <= 0.625


def test_do_not_look_past_unknown_or_permanent_causes(lane):
    for outer in (PermissionError(), RuntimeError(), _projection(retryable=False)):
        outer.__cause__ = _projection()
        assert lane.fail(_due(outer)).deadline == lane.now + 30
        lane.tick()
    cycle = _due(None)
    cycle.__cause__ = cycle
    assert lane.fail(cycle).deadline == lane.now + 30


def test_other_wait_types_remain_independent(lane):
    for exc in (OwnerQuotaUnavailable(), ProviderConnectionError(), RuntimeRecoveryRequiredError("recovery")):
        lane.fail(SchedulerClaimProjectionPending())
        exc.error_code = "SCHEDULER_STORE_BUSY"
        row = lane.fail(exc)
        if isinstance(exc, OwnerQuotaUnavailable):
            assert row.waiting_for_storage and row.deadline == 1.
        elif isinstance(exc, ProviderConnectionError):
            assert row.waiting_for_environment and row.deadline == 60.
        else:
            assert row.waiting_for_user_input
        lane.tick()


def test_actual_due_projection_open_deadline_retries_the_same_lane(lane, tmp_path):
    index = SchedulerDueIndex(tmp_path / "due.sqlite3")
    with pytest.raises(SchedulerDueIndexError) as caught:
        index.owner_due_projection({"provider": "local", "owner_kind": "main", "owner_id": "main"}, deadline=0.)
    assert isinstance(caught.value.__cause__, ProjectionReadUnavailableError)
    assert 0.5 <= lane.fail(caught.value).deadline <= 0.625


@pytest.mark.parametrize("reason", ["projection_generation_changed", "projection_read_deadline", "sqlite_read_busy"])
@pytest.mark.parametrize("operation", ["open", "query"])
@pytest.mark.parametrize("code", [
    None, sqlite3.SQLITE_INTERRUPT, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
    sqlite3.SQLITE_BUSY_SNAPSHOT, sqlite3.SQLITE_LOCKED_SHAREDCACHE,
])
def test_retryable_read_shapes_before_effect(lane, reason, operation, code):
    error = _due(_projection(reason=reason, operation=operation, sqlite_errorcode=code))
    assert 0.5 <= lane.fail(error).deadline <= 0.625


def test_query_that_really_started_is_not_a_pre_effect_error(lane, tmp_path):
    from agent_py_agent.agent.io.readonly_sqlite import projection_read_failure

    interrupted = sqlite3.OperationalError("synthetic interrupt")
    interrupted.sqlite_errorcode = sqlite3.SQLITE_INTERRUPT
    read = projection_read_failure(interrupted, tmp_path / "due.sqlite3", "started", deadline_interrupted=True)
    assert (read.reason, read.operation, read.effect_outcome) == ("projection_read_deadline", "query", "started")
    assert lane.fail(_due(read)).deadline == 30.


def test_scope_implicit_context_and_untrusted_codes_do_not_authorize_short_retry(lane):
    wrong_scope = _projection()
    wrong_scope.effect_scope = "write"
    busy = RuntimeError("synthetic")
    busy.error_code = "SCHEDULER_STORE_BUSY"
    context = SchedulerDueIndexError()
    context.__context__ = _projection()
    unknown = _due(_projection())
    unknown.details = {"effect_outcome": "unknown"}
    for exc in (_due(wrong_scope), busy, context, unknown):
        assert lane.fail(exc).deadline == 30.
        lane.tick()


def test_generation_change_during_open_comes_from_the_read_only_producer(lane, tmp_path):
    from agent_py_agent.agent.io.readonly_sqlite import projection_read_failure

    changed = BlockingIOError(errno.EAGAIN, "synthetic change")
    read = projection_read_failure(changed, tmp_path / "due.sqlite3", "not_started")
    assert (read.reason, read.operation, read.effect_outcome) == ("projection_generation_changed", "open", "not_started")
    assert 0.5 <= lane.fail(_due(read)).deadline <= 0.625
