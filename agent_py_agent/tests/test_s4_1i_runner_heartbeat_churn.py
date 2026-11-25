"""S4-1i：进程内 runner 租约的心跳改由共享到期堆 + 常驻心跳池执行，不再每租约一条心跳线程。

S4 门（60 会话）里 session_pool._heartbeat_loop 约 32 次/min 新线程（每个子代理执行轮一条）。锁定：
- N 个进程内租约只产生 O(1) 次线程出生，且真实 store 上仍写 running 心跳与最终 completed；
- 周期：上一拍结束后再过一个间隔才到下一拍；
- 停止：先停心跳再写终态（终态写入慢过一个间隔时，到期或在途的一拍不会把 running 存在终态之后）；停止后不再开始新拍；
  在途一拍最多等 1 秒（原 join 预算）；
- 持久停止中转后心跳就此结束；窄写被拒跳过本拍观察；观察失败不停心跳；意外异常结束心跳；
- 一个租约的慢拍不拖住别的租约；每拍上下文与原心跳线程出生时一致。
"""
from __future__ import annotations

import contextvars
import sys
import threading
import time

import pytest

from agent_py_agent.agent.agent_core.runner import session_pool
from agent_py_agent.agent.agent_core.runner.session_pool import (
    RunnerSessionPoolLease,
    runner_session_lease,
)

_PROBE: contextvars.ContextVar[str] = contextvars.ContextVar("s4_1i_heartbeat_probe", default="unset")
# 心跳间隔下限（秒），与 session_pool 的 max(0.2, …) 一致；测试用最短间隔。
_INTERVAL_SECONDS = 0.2


# LLM: 只包 Thread.start 计数，不改线程行为；只记心跳相关线程（基线 runner-session-*，新树 runner-heartbeat_* 与共享到期堆），
#   不把 store 自身的后台维护线程算进来。
# 函数用途: 统计测试期间新出生的心跳相关线程名。
def _count_starts(monkeypatch):
    started = []
    real_start = threading.Thread.start

    def counting(thread):
        if thread.name.startswith(("runner-", "runtime-deadline")):
            started.append(thread.name)
        return real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", counting)
    return started


# LLM: 替身只记录 (run_id, status, 单调时刻)，可按 run_id 注入阻塞/拒绝/异常；钩子拿到 tick（心跳拍的 running 写，
#   不含租约开头 require_persisted 的首次发布）以免误伤首次发布；所有等待都用 Event/条件变量。
# 类用途: 代替 store 写入，观察心跳节拍和收尾顺序。
class _Beats:
    # LLM: 初始化无副作用。
    # 函数用途: 建立记录表与条件变量。
    def __init__(self):
        self.rows = []
        self.cv = threading.Condition()
        self.hooks = {}

    # LLM: 先跑注入的钩子（可阻塞或抛错），再记一行并唤醒等待者；返回钩子给的写入结果（默认 True）。
    # 函数用途: 作为 _record_runner_session 的替身。
    def record(self, lease, session, *, status, error=None, require_persisted=False):
        hook = self.hooks.get(lease.run_id)
        result = hook(status == "running" and not require_persisted) if hook is not None else True
        with self.cv:
            self.rows.append((lease.run_id, status, time.monotonic()))
            self.cv.notify_all()
        return result

    # LLM: 条件变量等待，不轮询。
    # 函数用途: 等某租约的 running 心跳达到 count 次。
    def wait_running(self, run_id, count, timeout=5.0):
        with self.cv:
            return self.cv.wait_for(lambda: self.count(run_id, "running") >= count, timeout)

    # LLM: 只读计数。
    # 函数用途: 统计某租约某状态的记录数（调用方可不持锁，列表追加是原子的）。
    def count(self, run_id, status):
        return sum(1 for row in self.rows if row[0] == run_id and row[1] == status)


@pytest.fixture
def beats(monkeypatch):
    recorder = _Beats()
    monkeypatch.setattr(session_pool, "_record_runner_session", recorder.record)
    monkeypatch.setattr(session_pool, "_relay_runner_stop", lambda lease: False)
    return recorder


# LLM: 记录每个新建的 _HeartbeatTicker，供白盒确认停止后无排期、无在途拍。
# 函数用途: 捕获心跳节拍对象。
def _capture_tickers(monkeypatch):
    tickers = []
    original = session_pool._HeartbeatTicker

    class Capturing(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            tickers.append(self)

    monkeypatch.setattr(session_pool, "_HeartbeatTicker", Capturing)
    return tickers


# LLM: 基线每个租约出生一条 runner-session 线程；共享到期堆与常驻心跳池在 N 个租约里只出生 O(1) 次。真实 store 仍得到心跳与终态。
# 函数用途: 证明 N 个进程内租约的线程出生是 O(1)，并确认真实写入未变。
def test_in_process_leases_start_o1_threads(tmp_path, monkeypatch):
    from agent_py_agent.agent.subagents.manager import SubAgentManager

    manager = SubAgentManager(tmp_path / "subagents")
    tasks = [manager.create_run(goal=f"跑 worker {index}", thought="心跳", plan=["启动"]) for index in range(30)]
    with runner_session_lease(RunnerSessionPoolLease(manager=manager, run_id=tasks[0].id, interval_seconds=_INTERVAL_SECONDS)):
        pass
    started = _count_starts(monkeypatch)
    observed = threading.Event()
    for index, task in enumerate(tasks):
        observer = observed.set if index == 0 else None
        with runner_session_lease(RunnerSessionPoolLease(manager=manager, run_id=task.id, worker_id=f"w-{index}",
                                                         interval_seconds=_INTERVAL_SECONDS, activity_observer=observer)):
            if index == 0:
                assert observed.wait(5)
    # O(1)：与租约数无关，只取决于同时在跑的拍数（共享到期堆 1 条 + 心跳池按需工位）；基线每租约 1 条（共 30 条）。
    assert len(started) <= 4, started
    first = manager.load(tasks[0].id).attributes["runner_session"]
    assert first["status"] == "completed" and first["heartbeat_at"] >= first["started_at"]
    assert all(manager.load(task.id).attributes["runner_session"]["status"] == "completed" for task in tasks)


# LLM: 周期从上一拍结束算起；退出时先停心跳再写终态，终态之后不再有 running；节拍对象已停、无排期、无在途拍。
# 函数用途: 锁定节拍周期、收尾顺序与停止后的静默。
def test_ticks_keep_period_and_stop_after_final_record(beats, monkeypatch):
    tickers = _capture_tickers(monkeypatch)
    with runner_session_lease(RunnerSessionPoolLease(manager=None, run_id="period", interval_seconds=_INTERVAL_SECONDS)):
        assert beats.wait_running("period", 4)
    statuses = [row[1] for row in beats.rows if row[0] == "period"]
    assert statuses[0] == "running" and statuses[-1] == "completed"
    times = [row[2] for row in beats.rows if row[0] == "period" and row[1] == "running"]
    gaps = [later - earlier for earlier, later in zip(times[1:], times[2:], strict=False)]
    assert gaps and min(gaps) >= _INTERVAL_SECONDS * 0.9
    ticker = tickers[-1]
    assert ticker._stopped and ticker._call is None and ticker._idle.is_set()
    settled = len(beats.rows)
    threading.Event().wait(_INTERVAL_SECONDS * 2.5)
    assert len(beats.rows) == settled


# LLM: 持久停止被中转后心跳就此结束：之后至少两个间隔内不再有拍（中转检查不再被调用、不再写 running），也不再排期。
#   “不再有拍”只能在一段时间上观察，这里的等待是被测语义的一部分。
# 函数用途: 锁定停止中转结束心跳。
def test_relayed_stop_ends_heartbeat(beats, monkeypatch):
    tickers = _capture_tickers(monkeypatch)
    relayed = threading.Event()
    relay_calls = []

    def relay(lease):
        relay_calls.append(lease.run_id)
        if beats.count(lease.run_id, "running") >= 2:
            relayed.set()
            return True
        return False

    monkeypatch.setattr(session_pool, "_relay_runner_stop", relay)
    with runner_session_lease(RunnerSessionPoolLease(manager=None, run_id="relay", interval_seconds=_INTERVAL_SECONDS)):
        assert relayed.wait(5)
        ticker = tickers[-1]
        assert ticker._idle.wait(5)
        threading.Event().wait(_INTERVAL_SECONDS * 2.5)
        assert len(relay_calls) == 2
        assert ticker._call is None and ticker._idle.is_set()
        assert beats.count("relay", "running") == 2
    assert beats.count("relay", "completed") == 1


# LLM: 窄写被拒的那一拍不调观察者，下一拍照常；观察者抛错只记日志、不停心跳。
# 函数用途: 锁定写入拒绝与观察失败的处理。
def test_rejected_record_skips_observer_and_observer_failure_keeps_beating(beats, caplog):
    observed = []
    # 记录顺序：首次发布(第1行) → 第1拍(第2行，被拒) → 第2拍(第3行) → 第3拍(第4行)；钩子在追加本行之前运行。
    beats.hooks["reject"] = lambda tick: not (tick and beats.count("reject", "running") == 1)

    def observer():
        observed.append(beats.count("reject", "running"))
        raise OSError("temporary diagnostic write error")

    with runner_session_lease(RunnerSessionPoolLease(manager=None, run_id="reject", interval_seconds=_INTERVAL_SECONDS,
                                                     activity_observer=observer)):
        assert beats.wait_running("reject", 4)
    assert observed[:2] == [3, 4]
    assert "runner activity observation failed" in caplog.text


# LLM: 退出时在途的一拍要等它结束（放行后退出立即完成）；从不放行时退出最多等原 1 秒预算。
# 函数用途: 锁定停止对在途拍的等待语义。
@pytest.mark.parametrize("release_tick", [True, False])
def test_stop_waits_for_inflight_tick_within_one_second(beats, release_tick):
    in_tick, release, exited = threading.Event(), threading.Event(), threading.Event()

    def hold(tick):
        if tick:
            in_tick.set()
            release.wait(5)
        return True

    beats.hooks["inflight"] = hold
    timing = {}

    def run():
        with runner_session_lease(RunnerSessionPoolLease(manager=None, run_id="inflight", interval_seconds=_INTERVAL_SECONDS)):
            assert in_tick.wait(5)
            timing["exit_start"] = time.monotonic()
        timing["exit_end"] = time.monotonic()
        exited.set()

    worker = threading.Thread(target=run, name="s4-1i-lease-owner")
    worker.start()
    try:
        assert in_tick.wait(5)
        if release_tick:
            assert not exited.wait(0.1)
            release.set()
            assert exited.wait(2)
            assert timing["exit_end"] - timing["exit_start"] < 1.0
            # 在途一拍先落定，终态最后写（先写终态再停心跳时，放行的这一拍会把 running 记在终态之后）。
            assert [row[1] for row in beats.rows if row[0] == "inflight"][-1] == "completed"
        else:
            assert exited.wait(3)
            assert 0.9 <= timing["exit_end"] - timing["exit_start"] < 2.0
    finally:
        release.set()
        worker.join(5)


# LLM: 真实 store 在负载下一次终态写入可慢过一个间隔。终态写入开始后不能再有心跳拍写 running：替身让终态写入停 3 个间隔，
#   先写终态再停心跳时这期间至少到期一拍；先停心跳时一拍也不会再跑。“不再有拍”只能在一段时间上观察。
# 函数用途: 锁定先停心跳再写终态。
def test_slow_final_record_is_not_followed_by_a_running_tick(beats):
    final_started = []

    def slow_final(tick):
        # 首次发布（running，require_persisted）时还没有 running 行；之后的非心跳写入就是终态写入。
        if not tick and beats.count("final", "running") >= 1:
            final_started.append(time.monotonic())
            threading.Event().wait(_INTERVAL_SECONDS * 3)
        return True

    beats.hooks["final"] = slow_final
    with runner_session_lease(RunnerSessionPoolLease(manager=None, run_id="final", interval_seconds=_INTERVAL_SECONDS)):
        pass
    assert len(final_started) == 1
    late = [row for row in beats.rows if row[0] == "final" and row[1] == "running" and row[2] > final_started[0]]
    assert late == [], late
    assert [row[1] for row in beats.rows if row[0] == "final"][-1] == "completed"


# LLM: 一个租约的拍卡在 store 上时，别的租约照常续租（拍在池里执行，不在到期堆线程上同步执行）。
# 函数用途: 锁定慢拍隔离。
def test_slow_tick_does_not_delay_other_leases(beats):
    stuck, release = threading.Event(), threading.Event()

    def hold(tick):
        if tick:
            stuck.set()
            release.wait(5)
        return True

    beats.hooks["slow"] = hold
    try:
        with runner_session_lease(RunnerSessionPoolLease(manager=None, run_id="slow", interval_seconds=_INTERVAL_SECONDS)):
            assert stuck.wait(5)
            with runner_session_lease(RunnerSessionPoolLease(manager=None, run_id="fast", interval_seconds=_INTERVAL_SECONDS)):
                assert beats.wait_running("fast", 3)
            release.set()
    finally:
        release.set()


# LLM: 原心跳线程在 3.14t 继承启动租约的线程的上下文副本，3.12 为空上下文；每拍必须看到同样的值。
# 函数用途: 锁定每拍上下文与原线程出生时一致。
def test_tick_context_matches_thread_birth_rule(beats):
    seen = []
    beats.hooks["context"] = lambda tick: (seen.append(_PROBE.get()) if tick else None) or True
    token = _PROBE.set("lease-owner")
    try:
        with runner_session_lease(RunnerSessionPoolLease(manager=None, run_id="context", interval_seconds=_INTERVAL_SECONDS)):
            assert beats.wait_running("context", 2)
    finally:
        _PROBE.reset(token)
    expected = "lease-owner" if getattr(sys.flags, "thread_inherit_context", False) else "unset"
    assert seen[0] == expected


# LLM: 拍内意外异常同原线程因异常退出：记日志、心跳结束；之后至少两个间隔内不再有拍、不再排期，租约收尾照常。
# 函数用途: 锁定意外异常结束心跳。
def test_unexpected_tick_error_ends_heartbeat(beats, monkeypatch, caplog):
    tickers = _capture_tickers(monkeypatch)
    failed = threading.Event()
    ticks = []

    def boom(tick):
        if tick:
            ticks.append(tick)
            failed.set()
            raise RuntimeError("unexpected heartbeat failure")
        return True

    beats.hooks["boom"] = boom
    with runner_session_lease(RunnerSessionPoolLease(manager=None, run_id="boom", interval_seconds=_INTERVAL_SECONDS)):
        assert failed.wait(5)
        ticker = tickers[-1]
        assert ticker._idle.wait(5)
        threading.Event().wait(_INTERVAL_SECONDS * 2.5)
        assert len(ticks) == 1
        assert ticker._call is None and ticker._idle.is_set()
    assert "runner heartbeat tick failed" in caplog.text
    assert beats.count("boom", "completed") == 1
