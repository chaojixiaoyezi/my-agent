"""四路盲审 QA-2：进程内派工持有 launch 到结束（Q-01）、排队等 runner 名额时可被精确停止（Q-02）、
超时遗留的执行线程未退出时保留名额（Q-05）。"""
from __future__ import annotations

import contextlib
import contextvars
import threading
import time
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.background import dispatch as bg_dispatch
from agent_py_agent.agent.agent_core.orchestration.background.dispatch_pool import (
    ManagedBackgroundDispatchPool,
)
from agent_py_agent.agent.agent_core.runner import worker as worker_mod
from agent_py_agent.agent.common import capacity_profile
from agent_py_agent.agent.common import subprocess_admission as admission
from agent_py_agent.agent.common.queued_launch_registry import (
    hold_queued_launch,
    queued_launch_held,
    release_queued_launch,
)
from agent_py_agent.agent.concurrency.interrupt import is_interrupted, register_interruptible
from agent_py_agent.agent.subagents import cancellation
from agent_py_agent.agent.subagents.cancellation import (
    CancelSubagentTaskRequest,
    prepare_subagent_stops,
)
from agent_py_agent.agent.subagents.cancellation_hosts import signal_runner_attempt
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.models import SubAgentRunnerResult
from agent_py_agent.agent.subagents.process_control import background_start_record_stale
from agent_py_agent.agent.subagents.runner_control import runner_attempt_cancelled
from agent_py_agent.agent.subagents.runner_start import reserve_runner_start

_CONFIG = SimpleNamespace(my_agent_owner_provider="web", my_agent_owner_kind="user", my_agent_owner_id="u-qa2")
WAIT_SECONDS = 5.0
# 排队时间片放大到远超测试期限：等待者及时离开只能靠显式唤醒，不靠时间片到期重查。
LONG_WAIT_SLICE_SECONDS = 30.0


# 函数用途: 构造一个真启动（非预览）的 runner 参数。
def _params(run_id: str, **overrides) -> worker_mod.RunSubagentWorkerParams:
    values = dict(config=_CONFIG, root=Path("/tmp/qa2-owner"), run_id=run_id, instruction="", dry_run=False,
                  max_cards=0, probe=False, retry_reason="")
    return worker_mod.RunSubagentWorkerParams(**{**values, **overrides})


# 函数用途: 在测试期限内轮询条件成立。
def _eventually(predicate, seconds: float = WAIT_SECONDS) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


# 类用途: 在独立线程（空白上下文）里跑 runner 入口，记下返回值或异常。
class _Runner:
    # 函数用途: 记下要跑的调用并启动线程。
    def __init__(self, call):
        self.result = None
        self.error: BaseException | None = None
        self._call = call
        self._thread = threading.Thread(target=self._run, daemon=True)
        contextvars.Context().run(self._thread.start)

    # 函数用途: 跑调用并原样记下结果或异常。
    def _run(self) -> None:
        try:
            self.result = self._call()
        except BaseException as exc:  # noqa: BLE001 - 测试要原样检查异常类型
            self.error = exc

    # 函数用途: 在期限内等线程结束，返回是否已结束。
    def finished(self, seconds: float = WAIT_SECONDS) -> bool:
        self._thread.join(seconds)
        return not self._thread.is_alive()


# 函数用途: Gateway 托管作用域内、容量为 1 的 runner 准入闸门；结束时换回按配置取容量的闸门。
@pytest.fixture
def gate():
    current = admission.reset_global_runner_admission_for_tests(capacity=1)
    try:
        with capacity_profile.gateway_hosted_scope():
            yield current
    finally:
        admission.reset_global_runner_admission_for_tests()


# 函数用途: 把"已获准入后的 runner"换成可控替身：记录开跑的 run，等对应放行信号才结束。
@pytest.fixture
def held(monkeypatch):
    state = SimpleNamespace(started=[], release=threading.Event())

    # 函数用途: 记一次开跑并等放行。
    def run(params):
        state.started.append(params.run_id)
        assert state.release.wait(20.0)
        return SubAgentRunnerResult(run_id=params.run_id, dry_run=False, ok=True, status="COMPLETED",
                                    verification_status="UNVERIFIED", message="ok")

    monkeypatch.setattr(worker_mod, "_run_admitted_subagent_worker", run)
    try:
        yield state
    finally:
        state.release.set()


# 函数用途: Q-01：同一 launch 可被多方同时持有，最后一方放手才撤销登记。
def test_launch_hold_is_reference_counted():
    hold_queued_launch("qa2-ref")
    hold_queued_launch("qa2-ref")
    release_queued_launch("qa2-ref")
    assert queued_launch_held("qa2-ref")
    release_queued_launch("qa2-ref")
    assert not queued_launch_held("qa2-ref")
    release_queued_launch("qa2-ref")
    assert not queued_launch_held("qa2-ref")


# 函数用途: Q-01：立即开工的作业从接纳持到作业结束，期间记录再旧也不判残留；结束后回到心跳/时效判定。
def test_immediate_start_job_is_held_until_it_ends():
    pool = ManagedBackgroundDispatchPool(max_workers=1, max_queued=4, resident_core=False,
                                         memory_headroom_low=lambda: False)
    started, release = threading.Event(), threading.Event()
    task = SimpleNamespace(attributes={})
    record = {"launch_id": "qa2-now", "updated_at": time.time() - 3600}

    # 函数用途: 作业体：标记开跑，等放行。
    def job() -> None:
        started.set()
        release.wait(10)

    try:
        assert pool.submit(owner_key="owner/a", launch_id="qa2-now", fn=job).status == "started"
        assert started.wait(WAIT_SECONDS)
        assert queued_launch_held("qa2-now") and background_start_record_stale(task, record) is False
        release.set()
        assert pool.wait_idle(WAIT_SECONDS)
        assert not queued_launch_held("qa2-now") and background_start_record_stale(task, record) is True
    finally:
        release.set()
        pool.shutdown()


# 函数用途: Q-01：不经受管池的线程接缝同样在整个派工期间持有 launch，结束后撤销。
def test_dispatch_worker_holds_its_launch_for_the_whole_batch(monkeypatch):
    seen: list[bool] = []
    monkeypatch.setattr(bg_dispatch, "provider_agent_owner_scope", lambda _agent: contextlib.nullcontext())
    monkeypatch.setattr(bg_dispatch, "_background_dispatch_worker_inner",
                        lambda request: seen.append(queued_launch_held(request.launch_id)))
    bg_dispatch._background_dispatch_worker(SimpleNamespace(launch_id="qa2-thread", agent=None))
    assert seen == [True]
    assert not queued_launch_held("qa2-thread")


# 函数用途: Q-02：排队等 runner 名额的执行轮可被精确停止：信号送达（attempt_signaled），等待者立即离开、不开跑，
#   名额仍被占着也不必等。
def test_queued_runner_leaves_promptly_on_its_attempt_signal(gate, held, monkeypatch):
    monkeypatch.setattr(admission, "SUBPROCESS_ADMISSION_WAIT_SLICE_SECONDS", LONG_WAIT_SLICE_SECONDS)
    holder = _Runner(lambda: worker_mod._run_subagent_worker(_params("qa2-hold")))
    assert _eventually(lambda: gate.snapshot()["active"] == 1)
    queued = _Runner(lambda: worker_mod._run_subagent_worker(_params("qa2-queued", expected_attempt_id="att-q")))
    assert _eventually(lambda: gate.snapshot()["waiting"] == 1)
    assert signal_runner_attempt("qa2-queued", "att-q") == "attempt_signaled"
    assert queued.finished()
    assert queued.error is None and (queued.result.ok, queued.result.status) == (False, "CANCELLED")
    assert held.started == ["qa2-hold"] and gate.snapshot()["waiting"] == 0
    held.release.set()
    assert holder.finished() and holder.result.ok
    assert gate.snapshot()["active"] == 0


# 函数用途: Q-02：撤回事实落在锁外检查与入睡之间（唤醒早于入睡）也不丢：等待者不睡满时间片，立即重做撤回检查离开。
def test_wake_landing_before_the_wait_is_not_lost(gate, monkeypatch):
    monkeypatch.setattr(admission, "SUBPROCESS_ADMISSION_WAIT_SLICE_SECONDS", LONG_WAIT_SLICE_SECONDS)
    holder = gate.acquire("owner/a", kind="runner")
    withdrawn = threading.Event()

    # 函数用途: 模拟停止恰在排队登记后的锁外空档落地：先立撤回事实，再唤醒等待者。
    def on_queued() -> None:
        withdrawn.set()
        gate.wake_waiters()

    # 函数用途: 撤回事实成立即撤回排队。
    def check() -> None:
        if withdrawn.is_set():
            raise InterruptedError("withdrawn")

    try:
        waiter = _Runner(lambda: gate.acquire("owner/b", kind="runner", check_cancelled=check, on_queued=on_queued))
        assert waiter.finished()
        assert isinstance(waiter.error, InterruptedError) and gate.snapshot()["waiting"] == 0
    finally:
        gate.release(holder)


# 函数用途: Q-02：停止早于等待登记（信号落空）时，排队登记后的持久停止核对让等待者立即离开。
def test_queued_runner_with_a_recorded_stop_leaves_the_queue(gate, held):
    holder = _Runner(lambda: worker_mod._run_subagent_worker(_params("qa2-hold")))
    assert _eventually(lambda: gate.snapshot()["active"] == 1)
    context = worker_mod.RunnerAdmissionContext(stop_check=lambda: True)
    queued = _Runner(lambda: worker_mod._run_subagent_worker(
        _params("qa2-stopped", expected_attempt_id="att-s", admission=context)))
    assert queued.finished()
    assert (queued.result.ok, queued.result.status) == (False, "CANCELLED")
    assert held.started == ["qa2-hold"] and gate.snapshot()["waiting"] == 0
    held.release.set()
    assert holder.finished()


# 函数用途: Q-02：排队期间被持久停止、随后拿到名额的 runner 不开跑，名额立即归还。
def test_runner_admitted_after_a_durable_stop_does_not_start(gate, held):
    holder = _Runner(lambda: worker_mod._run_subagent_worker(_params("qa2-hold")))
    assert _eventually(lambda: gate.snapshot()["active"] == 1)
    stopped = {"value": False}
    context = worker_mod.RunnerAdmissionContext(stop_check=lambda: stopped["value"])
    queued = _Runner(lambda: worker_mod._run_subagent_worker(
        _params("qa2-late", expected_attempt_id="att-l", admission=context)))
    assert _eventually(lambda: gate.snapshot()["waiting"] == 1)
    stopped["value"] = True
    held.release.set()
    assert holder.finished() and queued.finished()
    assert (queued.result.ok, queued.result.status) == (False, "CANCELLED")
    assert held.started == ["qa2-hold"]
    snapshot = gate.snapshot()
    assert (snapshot["active"], snapshot["waiting"], snapshot["unconfirmed"]) == (0, 0, 0)


# 函数用途: Q-02：执行权关闭后按回执里的执行轮补发中断：与活动执行轮相同时不重发；本进程没有线程按它登记时不发
#   （不拿中断当探针）；排队中已登记的待启动执行轮收到中断，送达即报 attempt_signaled。
def test_stop_signal_reaches_the_queued_attempt_after_authority_closes(monkeypatch):
    registered, release = threading.Event(), threading.Event()
    seen: dict[str, bool] = {}
    sent: list[str] = []
    real_signal = cancellation.signal_runner_attempt

    # 函数用途: 记下实际发出的精确中断，再照常发送。
    def recording_signal(run_id: str, attempt_id: str) -> str:
        sent.append(attempt_id)
        return real_signal(run_id, attempt_id)

    # 函数用途: 以待启动执行轮的名字登记中断，等测试放行后记下是否被中断。
    def waiter() -> None:
        with register_interruptible("subagent-runner-attempt:qa2-run:att-pending"):
            registered.set()
            release.wait(WAIT_SECONDS)
            seen["interrupted"] = is_interrupted()

    monkeypatch.setattr(cancellation, "signal_runner_attempt", recording_signal)
    thread = threading.Thread(target=waiter, daemon=True)
    contextvars.Context().run(thread.start)
    assert registered.wait(WAIT_SECONDS)
    signal = cancellation._signal_queued_attempt
    assert signal("qa2-run", "att-pending", {"attempt_id": "att-pending"}, "not_found") == "not_found"
    assert signal("qa2-run", "", {"attempt_id": "att-gone"}, "not_found") == "not_found"
    assert signal("qa2-run", "", {"attempt_id": "att-pending"}, "not_found") == "attempt_signaled"
    assert sent == ["att-pending"]
    release.set()
    thread.join(WAIT_SECONDS)
    assert seen == {"interrupted": True}


# 函数用途: Q-02 端到端：真实停止入口（prepare_subagent_stops）让一个预留了执行轮、正在准入闸门排队的 runner 立即离开。
def test_stop_entry_reaches_a_runner_queued_for_admission(tmp_path, gate, held, monkeypatch):
    monkeypatch.setattr(admission, "SUBPROCESS_ADMISSION_WAIT_SLICE_SECONDS", LONG_WAIT_SLICE_SECONDS)
    manager = SubAgentManager(tmp_path / "runs", owner_home_dir=str(tmp_path / "owner"))
    task = manager.create_run(goal="排队等 runner 名额", thought="开发验证", plan=["等待控制"])
    attempt = reserve_runner_start(manager, task.id, launch_id="qa2-bg")
    holder = _Runner(lambda: worker_mod._run_subagent_worker(_params("qa2-hold")))
    assert _eventually(lambda: gate.snapshot()["active"] == 1)
    context = worker_mod.RunnerAdmissionContext(stop_check=partial(runner_attempt_cancelled, manager, task.id, attempt))
    queued = _Runner(lambda: worker_mod._run_subagent_worker(
        _params(task.id, expected_attempt_id=attempt, admission=context)))
    assert _eventually(lambda: gate.snapshot()["waiting"] == 1)
    batch = prepare_subagent_stops(SimpleNamespace(subagents=manager),
                                   [CancelSubagentTaskRequest(manager.load(task.id), "test", kill_process=False)])
    assert [stop.report["thread_interrupt"] for stop in batch.stops] == ["attempt_signaled"]
    assert queued.finished()
    assert (queued.result.ok, queued.result.status) == (False, "CANCELLED")
    assert held.started == ["qa2-hold"]
    held.release.set()
    assert holder.finished()


# 函数用途: Q-05：超时收口返回时执行线程还活着，名额转为未确认保留；线程真正退出后由晚退出确证归还。
def test_timed_out_runner_keeps_its_slot_until_the_thread_exits(gate, monkeypatch):
    monkeypatch.setattr(admission, "SUBPROCESS_LATE_EXIT_POLL_SECONDS", 0.02)
    monkeypatch.setattr(worker_mod, "_record_original_timeout", lambda _worker, params, _attempt: SubAgentRunnerResult(
        run_id=params.run_id, dry_run=False, ok=False, status="TIMEOUT", verification_status="UNVERIFIED",
        message="timeout"))
    release = threading.Event()
    inner = threading.Thread(target=release.wait, args=(20.0,), daemon=True)

    # 函数用途: 模拟带时间预算的执行：内层线程不响应中断，到期走原超时收口。
    def timed_out(params):
        contextvars.Context().run(inner.start)
        return worker_mod._close_timed_out_worker(None, params, "att-t", inner, threading.Event(),
                                                  "subagent-runner-attempt:qa2-timeout:att-t")

    monkeypatch.setattr(worker_mod, "_run_admitted_subagent_worker", timed_out)
    try:
        result = worker_mod._run_subagent_worker(_params("qa2-timeout", expected_attempt_id="att-t"))
        assert result.status == "TIMEOUT" and inner.is_alive()
        snapshot = gate.snapshot()
        assert (snapshot["active"], snapshot["unconfirmed"]) == (0, 1)
        with pytest.raises(admission.SubprocessAdmissionTimeout):
            gate.acquire("owner/other", kind="runner", timeout_seconds=0.05)
    finally:
        release.set()
    inner.join(WAIT_SECONDS)
    assert _eventually(lambda: gate.snapshot()["unconfirmed"] == 0)
