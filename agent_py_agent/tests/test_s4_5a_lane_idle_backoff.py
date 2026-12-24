"""S4-5a：维护车道的空载退避（独立于错误退避）。

空载诊断（S4-1 累积树，6 个 owner 预热后无客户端 240 s）里，control-retention 与 closing-deadline 两条车道
无事可做时仍按 0.2 s 轮询各跑约 4.5 次/s；终态投影的空转倍增借用了 LoopErrorBackoff（把健康空转记成失败，
GPT 否决项）。

锁定：
- IdleBackoff 从段的平常节拍倍增到 30 s 封顶，带抖动且不越过域给的下一笔到期，reset 回到平常节拍；
- 车道收到 LaneIdle 时按空载退避等待，普通秒数、事件提前唤醒都回到平常节拍；LaneContinue（一轮分片续扫中）按节拍
  续扫且保留空载档位——空载诊断里退役目录一轮要好几片，没有它车道永远退不下来；
- closing 车道按整轮累计判空：扫描游标跨片续读，单片“0 条且到尾”不算空（scanned=0 陷阱）；只有正在停止的请求算有活，
  正常在跑的请求再久也不让它按 0.2 秒空转；
- retention 车道只在本片扫到目录尾（未耗尽预算）时空载；拿不到结果（替身返回 None）按有活处理；
- 终态投影的空转倍增不再调用 LoopErrorBackoff.record_failure。
"""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.gateway_loop_backoff import (
    GATEWAY_IDLE_BACKOFF_CAP_SECONDS,
    GATEWAY_IDLE_BACKOFF_JITTER_PERCENT,
    IdleBackoff,
    LaneContinue,
    LaneIdle,
    LoopErrorBackoff,
)
from agent_py_agent.tests.kept_helpers import put_kept

POLL = gateway_loops.GATEWAY_REQUEST_POLL_INTERVAL_SECONDS
LOW = 1.0 - GATEWAY_IDLE_BACKOFF_JITTER_PERCENT / 100.0


def test_idle_backoff_doubles_with_jitter_caps_and_respects_due():
    idle = IdleBackoff()
    waits = [idle.next_wait(LaneIdle(POLL)) for _ in range(14)]
    assert waits[0] == POLL
    for index, wait in enumerate(waits[1:], start=1):
        nominal = min(GATEWAY_IDLE_BACKOFF_CAP_SECONDS, POLL * 2 ** index)
        assert max(POLL, nominal * LOW) - 1e-9 <= wait <= nominal + 1e-9
    assert max(waits) <= GATEWAY_IDLE_BACKOFF_CAP_SECONDS
    assert idle.next_wait(LaneIdle(POLL, 1.5)) <= 1.5
    idle.reset()
    assert idle.idle_streak == 0 and idle.next_wait(LaneIdle(0.75)) == 0.75
    assert LaneIdle(0.2) == 0.2 and LaneIdle(0.2) > 0


class _FakeStop:
    """替身停止事件：记录每次等待的秒数，按步数结束车道。"""

    def __init__(self, steps):
        self.waits, self.left = [], steps

    def is_set(self):
        return self.left <= 0

    def wait(self, timeout=None):
        self.waits.append(timeout)
        return self.left <= 0

    def set(self):
        self.left = 0


def _lane_waits(results, *, site=gateway_loops._CLOSING_SITE, wake=None, woken_at=(), paths=None):
    lanes = gateway_loops._DispatcherMaintenanceLanes(SimpleNamespace(paths=paths))
    stop = _FakeStop(len(results))
    lanes._stop = stop
    main = []
    wake_attr = (
        "_stop_proof_wake" if site is gateway_loops._CLOSING_SITE
        else "_ready_wake" if (wake is not None or site is gateway_loops._READY_INDEX_SITE)
        else None
    )
    if wake_attr is not None:
        calls = []

        class _Wake:
            def clear(self):
                pass

            def set(self):
                pass

            def wait(self, timeout):
                main.append(timeout)
                calls.append(timeout)
                return len(calls) - 1 in woken_at

        setattr(lanes, wake_attr, _Wake())
    feed = iter(results)

    def step(*_args):
        stop.left -= 1
        return next(feed)

    lanes._run(site, step)
    if wake_attr is None:
        main = stop.waits[0::2]
    return main


def test_lane_backs_off_on_idle_and_returns_to_cadence_on_work(tmp_path):
    paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    waits = _lane_waits([LaneIdle(POLL)] * 6 + [0.0] + [LaneIdle(POLL)] * 2, paths=paths)
    assert waits[0] == POLL
    assert waits[5] >= min(GATEWAY_IDLE_BACKOFF_CAP_SECONDS, POLL * 32) * LOW - 1e-9
    assert all(later >= earlier for earlier, later in zip(waits[1:5], waits[2:6]))
    assert waits[6] == POLL, "有活一步回到平常节拍"
    assert waits[7] == POLL, "有活之后空载从平常节拍重新倍增"


def test_lane_continue_keeps_the_idle_streak(tmp_path):
    paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    waits = _lane_waits([LaneIdle(POLL), LaneIdle(POLL), LaneContinue(POLL), LaneContinue(POLL), LaneIdle(POLL)], paths=paths)
    assert waits[2] == POLL and waits[3] == POLL, "续扫按节拍尽快推进"
    assert waits[4] >= POLL * 4 * LOW - 1e-9, "续扫不清空空载档位：第三次空载按 4 倍节拍"


def test_lane_event_wake_resets_idle_backoff():
    results = [LaneIdle(POLL)] * 8
    waits = _lane_waits(results, site=gateway_loops._READY_INDEX_SITE, wake=True, woken_at={4})
    assert waits[4] > POLL
    assert waits[5] == POLL, "被事件提前唤醒后回到平常节拍"


def _closing_dispatcher(tmp_path, summaries=None):
    dispatcher = object.__new__(gateway_loops._RequestDispatcher)
    dispatcher.paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    dispatcher.bootstrap_agent = None
    dispatcher._commit_background_segment = lambda operation, watermark: operation()
    if summaries is not None:
        feed = iter(summaries)
        dispatcher._closing_deadline_once = lambda: next(feed)
    return dispatcher


def test_closing_lane_needs_a_whole_empty_pass(tmp_path):
    dispatcher = _closing_dispatcher(tmp_path, [
        {"checked": 3, "stopping": 3, "errors": 0, "complete": False},
        {"checked": 0, "stopping": 0, "errors": 0, "complete": True},
        {"checked": 0, "stopping": 0, "errors": 0, "complete": False},
        {"checked": 0, "stopping": 0, "errors": 0, "complete": True},
        {"checked": 5, "stopping": 0, "errors": 0, "complete": True},
        {"checked": 0, "stopping": 0, "errors": 1, "complete": True},
        None,
    ])
    first = dispatcher._closing_lane_step()
    assert not isinstance(first, (LaneIdle, LaneContinue)), "看到正在停止的请求：有活"
    assert not isinstance(dispatcher._closing_lane_step(), LaneIdle), "本轮前一片看过 3 条，不算空"
    assert isinstance(dispatcher._closing_lane_step(), LaneContinue), "本轮未到尾且尚无条目：续扫"
    assert isinstance(dispatcher._closing_lane_step(), LaneIdle)
    assert isinstance(dispatcher._closing_lane_step(), LaneIdle), "5 条都在正常跑，没有人要停：不算有活"
    assert not isinstance(dispatcher._closing_lane_step(), LaneIdle), "读错不算空"
    assert not isinstance(dispatcher._closing_lane_step(), LaneIdle), "拿不到摘要按有活处理"


def test_closing_lane_real_scanner_resumed_tail_is_not_idle(tmp_path):
    from agent_py_agent.agent.gateway_parts.closing_deadline import _DeadlineScan

    dispatcher = _closing_dispatcher(tmp_path)
    processing = dispatcher.paths.processing
    processing.mkdir(parents=True)
    for index in range(_DeadlineScan._ENTRY_LIMIT):
        (processing / f"req-{index:03d}.json").write_text(json.dumps({
            "id": f"req-{index:03d}", "status": "processing", "control_status": "stopping"}))
    try:
        first = dispatcher._closing_lane_step()
        second = dispatcher._closing_lane_step()
        assert not isinstance(first, LaneIdle)
        assert not isinstance(second, LaneIdle), "续读到尾的一片看了 0 条，但本轮看过 64 条正在停止的请求"
        for path in processing.iterdir():
            path.unlink()
        # 若前两片因墙钟预算没扫到尾，第三片会先续完旧游标（看到已删条目的读错），下一整轮才是真空。
        assert any(isinstance(dispatcher._closing_lane_step(), LaneIdle) for _ in range(3)), "目录真空的一整轮才空载"
    finally:
        _DeadlineScan.scanner.discard(processing)


def test_retention_lane_idles_only_at_directory_tail(tmp_path):
    dispatcher = _closing_dispatcher(tmp_path)
    results = iter([
        dict(examined=128, removed=0, kept_nonterminal=0, kept_referenced=0, budget_exhausted=True),
        dict(examined=5, removed=2, kept_nonterminal=0, kept_referenced=0, budget_exhausted=False),
        None,
    ])
    dispatcher._retain_control_operations_once = lambda: next(results)
    assert isinstance(dispatcher._retention_lane_step(), LaneContinue), "预算耗尽：本轮还没扫完，续扫"
    assert isinstance(dispatcher._retention_lane_step(), LaneIdle), "扫到目录尾：本轮可退的都已退"
    assert not isinstance(dispatcher._retention_lane_step(), LaneIdle), "拿不到结果按有活处理"


def test_projection_idle_delay_does_not_record_failures(tmp_path, monkeypatch):
    dispatcher = _closing_dispatcher(tmp_path)
    dispatcher.paths.terminal.mkdir(parents=True)
    dispatcher._projection_page_active = False

    def forbidden(self, kind):
        raise AssertionError(f"健康空转不能记成失败: {kind}")

    monkeypatch.setattr(LoopErrorBackoff, "record_failure", forbidden)
    delays = [dispatcher._projection_idle_delay() for _ in range(5)]
    assert delays[0] == 0.0 and delays[1] == 0.75
    assert delays[4] >= 0.75 * 8 * LOW - 1e-9
    kept_files.enable_gateway_on_startup(dispatcher.paths.root)
    dispatcher._projection_page_active = True
    assert [dispatcher._projection_idle_delay() for _ in range(3)][-1] > 0.75, "还是那一批没有进展的终态：接着退避"
    put_kept(dispatcher.paths.terminal / "fresh.json", {"id": "fresh"})
    assert dispatcher._projection_idle_delay() == 0.0, "有新的终态立即回到平常节拍"


@pytest.mark.parametrize("step", ["_closing_lane_step", "_retention_lane_step"])
def test_lane_step_failure_is_not_idle(tmp_path, step):
    dispatcher = _closing_dispatcher(tmp_path)

    def boom():
        raise OSError("boom")

    dispatcher._closing_deadline_once = boom
    dispatcher._retain_control_operations_once = boom
    result = getattr(dispatcher, step)()
    assert not isinstance(result, LaneIdle) and result > 0


def test_lane_runner_thread_exits_with_idle_steps(tmp_path):
    paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    lanes = gateway_loops._DispatcherMaintenanceLanes(SimpleNamespace(paths=paths))
    calls = threading.Event()

    def step():
        calls.set()
        return LaneIdle(POLL)

    worker = threading.Thread(target=lanes._run, args=(gateway_loops._CLOSING_SITE, step), daemon=True)
    worker.start()
    calls.wait()
    lanes._stop.set()
    worker.join()
