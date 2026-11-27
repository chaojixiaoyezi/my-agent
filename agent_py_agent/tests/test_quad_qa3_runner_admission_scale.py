"""四路盲审 QA-3：runner 准入的规模化——批协调者按序放成员（Q-03①）、定向唤醒与接力（Q-03②）、按内存派生的
runner 在途上限（Q-03③/Q-25）、内存余量低时暂停新准入（Q-03④）、runner 闸门与派工池共用 owner 键（Q-20）。"""
from __future__ import annotations

import contextlib
import contextvars
import threading
import time
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.model import call_runtime
from agent_py_agent.agent.agent_core.orchestration.background.dispatch import (
    _background_dispatch_owner_key,
)
from agent_py_agent.agent.agent_core.runner import gate as gate_mod
from agent_py_agent.agent.agent_core.runner import worker as worker_mod
from agent_py_agent.agent.common import capacity_profile, memory_headroom
from agent_py_agent.agent.common import subprocess_admission as admission
from agent_py_agent.agent.contracts import model_call_ledger
from agent_py_agent.agent.subagents import runner_control
from agent_py_agent.agent.subagents.models import FailureType, SubAgentRunnerResult

GIB = 1024 ** 3
WAIT_SECONDS = 5.0
# 排队时间片放大到远超测试期限：等待者及时获准只能靠定向唤醒、接力或显式唤醒，不靠时间片到期重查。
LONG_WAIT_SLICE_SECONDS = 30.0
# 证明"没有发生"的有界观察窗（秒）：错误实现会在毫秒级内违反断言。
QUIET_SECONDS = 0.5
_CONFIG = SimpleNamespace(my_agent_owner_provider="web", my_agent_owner_kind="user", my_agent_owner_id="u-qa3",
                          runner_timeout_seconds="off", runner_timeout_by_role={})


# 函数用途: 在测试期限内轮询条件成立。
def _eventually(predicate, seconds: float = WAIT_SECONDS) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


# 类用途: 在独立线程（空白上下文）里跑一次调用，记下返回值或异常。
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

    # 函数用途: 线程是否已结束（不等待）。
    def done(self) -> bool:
        return not self._thread.is_alive()

    # 函数用途: 在期限内等线程结束，返回是否已结束。
    def finished(self, seconds: float = WAIT_SECONDS) -> bool:
        self._thread.join(seconds)
        return self.done()


# 类用途: 公平份额替身：按给定判定决定谁有资格，其余接口空实现。
class _Fairness:
    # 函数用途: 记下资格判定。
    def __init__(self, eligible):
        self.capacity = 1
        self._eligible = eligible

    # 函数用途: 按判定给出是否放行。
    def admit(self, owner, *_args) -> bool:
        return bool(self._eligible(owner))

    # 函数用途: 不记饥饿登记。
    def note_full(self, *_args) -> None:
        return None

    # 函数用途: 不撤饥饿登记。
    def forget(self, *_args) -> None:
        return None


# 函数用途: 条件变量上正在睡的等待者数（确定 FIFO 唤醒次序用）。
def _sleepers(gate) -> int:
    return len(gate._cond._waiters)


# 函数用途: 构造一个真启动（非预览）的 runner 参数。
def _params(run_id: str, **overrides) -> worker_mod.RunSubagentWorkerParams:
    values = dict(config=_CONFIG, root=Path("/tmp/qa3-owner"), run_id=run_id, instruction="", dry_run=False,
                  max_cards=0, probe=False, retry_reason="")
    return worker_mod.RunSubagentWorkerParams(**{**values, **overrides})


# 函数用途: 一个立即成功的 runner 结果。
def _ok(run_id: str) -> SubAgentRunnerResult:
    return SubAgentRunnerResult(run_id=run_id, dry_run=False, ok=True, status="COMPLETED",
                                verification_status="UNVERIFIED", message="ok")


# 函数用途: Gateway 托管作用域内换上指定容量的 runner 准入闸门，结束时换回按配置取容量的闸门。
@contextlib.contextmanager
def _hosted_runner_gate(capacity: int):
    current = admission.reset_global_runner_admission_for_tests(capacity=capacity)
    try:
        with capacity_profile.gateway_hosted_scope():
            yield current
    finally:
        admission.reset_global_runner_admission_for_tests()


# 函数用途: 容量为 1 的托管 runner 准入闸门。
@pytest.fixture
def runner_gate():
    with _hosted_runner_gate(1) as current:
        yield current


# 函数用途: 只进入 Gateway 托管作用域（闸门由测试自建）。
@pytest.fixture
def hosted():
    with capacity_profile.gateway_hosted_scope():
        yield


# 函数用途: 构造一个 n 个成员的真启动批次参数（成员结果由被替换的 _run_admitted_subagent_worker 给出）。
def _batch(n: int, concurrency: int) -> gate_mod.ConcurrentRunnerParams:
    snaps = [SimpleNamespace(id=f"qa3-{i}", attributes={}, role="worker", goal="", plan=[], parent_id="root",
                             root_id="root") for i in range(n)]
    agent = SimpleNamespace(config=_CONFIG, root="/tmp/qa3-owner", local_store=None,
                            subagents=SimpleNamespace(load=lambda run_id: SimpleNamespace(id=run_id, status="DONE")))
    return gate_mod.ConcurrentRunnerParams(
        agent=agent, pending_jobs=[(snap.id, snap, "") for snap in snaps], runner_concurrency=concurrency,
        runner_timeout_seconds=0.0, instruction="", start_runners=True, max_cards=0, probe=False,
        expected_attempt_ids={snap.id: f"att-{snap.id}" for snap in snaps},
    )


# 函数用途: Q-03①：托管的真启动批次按序放成员：名额被占时只有一个成员线程在闸门排队，前一个获准后才交下一个。
def test_hosted_batch_queues_one_member_at_a_time(runner_gate, monkeypatch):
    monkeypatch.setattr(runner_control, "runner_attempt_cancelled", lambda *_args: False)
    monkeypatch.setattr(worker_mod, "_run_admitted_subagent_worker", lambda params: _ok(params.run_id))
    entered: list[str] = []
    real_acquire = runner_gate.acquire

    # 函数用途: 记下每个进入闸门的成员，再照常申请。
    def counting_acquire(owner_key, **kwargs):
        entered.append(owner_key)
        return real_acquire(owner_key, **kwargs)

    monkeypatch.setattr(runner_gate, "acquire", counting_acquire)
    holder = real_acquire("owner/holder", kind="runner")
    batch = _Runner(lambda: gate_mod.run_concurrent_runners(_batch(3, 3)))
    try:
        assert _eventually(lambda: runner_gate.snapshot()["waiting"] == 1)
        assert not _eventually(lambda: len(entered) > 1, QUIET_SECONDS)
    finally:
        runner_gate.release(holder)
    assert batch.finished() and batch.error is None
    assert sorted(batch.result) == ["qa3-0", "qa3-1", "qa3-2"] and len(entered) == 3


# 函数用途: Q-03①：按序放成员不把批次串行化：名额够时每个成员获准即交下一个，批内成员照常同时在跑。
def test_hosted_batch_members_still_run_concurrently(monkeypatch):
    monkeypatch.setattr(runner_control, "runner_attempt_cancelled", lambda *_args: False)
    barrier = threading.Barrier(3)

    # 函数用途: 三个成员必须同时在跑才能一起过栅栏。
    def run(params):
        barrier.wait(WAIT_SECONDS)
        return _ok(params.run_id)

    monkeypatch.setattr(worker_mod, "_run_admitted_subagent_worker", run)
    with _hosted_runner_gate(3) as current:
        completed = gate_mod.run_concurrent_runners(_batch(3, 3))
        assert current.snapshot()["active"] == 0
    assert sorted(completed) == ["qa3-0", "qa3-1", "qa3-2"]
    assert all(result.ok for result, _after in completed.values())


# 函数用途: Q-03②④：进程级 runner 闸门用长兜底时间片并接内存余量探针（单例与测试替换入口同一组参数）。
def test_runner_gate_singletons_use_the_long_slice_and_headroom_probe(monkeypatch):
    monkeypatch.setattr(admission, "_runner_gate", None)
    for gate in (admission.global_runner_admission(), admission.reset_global_runner_admission_for_tests(capacity=1)):
        assert gate._wait_slice_seconds == admission.RUNNER_ADMISSION_WAIT_SLICE_SECONDS
        assert gate._memory_headroom_low is memory_headroom.foreground_memory_headroom_low
    admission.reset_global_runner_admission_for_tests()


# 函数用途: Q-03②：runner 闸门排队者不再按 0.1 s 轮询：名额一直被占、没人唤醒时，观察窗内一次也不醒。
def test_queued_runner_does_not_poll_while_the_slot_is_held(runner_gate):
    holder = runner_gate.acquire("owner/holder", kind="runner")
    checks: list[float] = []
    waiter = _Runner(partial(runner_gate.acquire, "owner/w", kind="runner",
                             check_cancelled=lambda: checks.append(time.monotonic())))
    try:
        assert _eventually(lambda: _sleepers(runner_gate) == 1)
        baseline = len(checks)
        assert not _eventually(lambda: len(checks) > baseline, QUIET_SECONDS)
    finally:
        runner_gate.release(holder)
    assert waiter.finished() and waiter.error is None
    runner_gate.release(waiter.result)


# 函数用途: Q-03②：归还一个名额只唤醒一个等待者（获准的那个），其余等待者不被惊醒。
def test_release_wakes_a_single_waiter(hosted):
    gate = admission.SubprocessAdmissionGate(capacity=1, wait_slice_seconds=LONG_WAIT_SLICE_SECONDS)
    holder = gate.acquire("owner/holder", kind="runner")
    checks = {f"owner/{index}": 0 for index in range(3)}
    lock = threading.Lock()

    # 函数用途: 给每个等待者一个只计数的撤回检查（每次醒来调用一次）。
    def counter(owner: str):
        def check() -> None:
            with lock:
                checks[owner] += 1
        return check

    waiters = []
    for owner in checks:
        waiters.append(_Runner(partial(gate.acquire, owner, kind="runner", check_cancelled=counter(owner))))
        assert _eventually(lambda: _sleepers(gate) == len(waiters))
    baseline = sum(checks.values())
    gate.release(holder)
    assert _eventually(lambda: gate.snapshot()["active"] == 1)
    assert not _eventually(lambda: sum(checks.values()) > baseline + 1, QUIET_SECONDS)
    released: set[int] = set()
    for _ in waiters:
        assert _eventually(lambda: any(w.done() and id(w) not in released for w in waiters))
        admitted = next(w for w in waiters if w.done() and id(w) not in released)
        released.add(id(admitted))
        gate.release(admitted.result)
    assert gate.snapshot()["active"] == 0 and gate.snapshot()["waiting"] == 0


# 函数用途: Q-03②：被唤醒却不合格（公平份额挡住）的等待者把唤醒接力给下一个，合格的等待者立即获准。
def test_ineligible_waiter_passes_the_wake_on(hosted, monkeypatch):
    gate = admission.SubprocessAdmissionGate(capacity=1, wait_slice_seconds=LONG_WAIT_SLICE_SECONDS)
    holder = gate.acquire("owner/holder", kind="runner")
    monkeypatch.setattr(gate, "_fair", _Fairness(lambda owner: owner != "owner/blocked"))
    stop = threading.Event()

    # 函数用途: 收尾时让被挡住的等待者撤回。
    def check() -> None:
        if stop.is_set():
            raise InterruptedError("stop")

    blocked = _Runner(partial(gate.acquire, "owner/blocked", kind="runner", check_cancelled=check))
    assert _eventually(lambda: _sleepers(gate) == 1)
    eligible = _Runner(partial(gate.acquire, "owner/ok", kind="runner"))
    assert _eventually(lambda: _sleepers(gate) == 2)
    gate.release(holder)
    try:
        assert eligible.finished() and eligible.result.owner_key == "owner/ok"
        gate.release(eligible.result)
    finally:
        stop.set()
        gate.wake_waiters()
    assert blocked.finished() and isinstance(blocked.error, InterruptedError)


# 函数用途: Q-03②：被唤醒的等待者撤回离开时把唤醒交给下一个，空出的名额不会闲着等兜底时间片。
def test_withdrawing_waiter_hands_the_wake_on(hosted):
    gate = admission.SubprocessAdmissionGate(capacity=1, wait_slice_seconds=LONG_WAIT_SLICE_SECONDS)
    holder = gate.acquire("owner/holder", kind="runner")
    withdraw = threading.Event()

    # 函数用途: 撤回事实成立即撤回排队。
    def check() -> None:
        if withdraw.is_set():
            raise InterruptedError("withdrawn")

    leaving = _Runner(partial(gate.acquire, "owner/leaving", kind="runner", check_cancelled=check))
    assert _eventually(lambda: _sleepers(gate) == 1)
    staying = _Runner(partial(gate.acquire, "owner/staying", kind="runner"))
    assert _eventually(lambda: _sleepers(gate) == 2)
    withdraw.set()
    gate.release(holder)
    assert leaving.finished() and isinstance(leaving.error, InterruptedError)
    assert staying.finished() and staying.result.owner_key == "owner/staying"
    gate.release(staying.result)


# 函数用途: Q-03②：获准的等待者看到还有空位且还有人在等时再唤醒一个，多个名额同时可用时不只放进一个。
def test_admitted_waiter_wakes_the_next_while_slots_remain(hosted, monkeypatch):
    gate = admission.SubprocessAdmissionGate(capacity=3, wait_slice_seconds=LONG_WAIT_SLICE_SECONDS)
    opened = threading.Event()
    monkeypatch.setattr(gate, "_fair", _Fairness(lambda owner: owner == "owner/holder" or opened.is_set()))
    holder = gate.acquire("owner/holder", kind="runner")
    first = _Runner(partial(gate.acquire, "owner/a", kind="runner"))
    assert _eventually(lambda: _sleepers(gate) == 1)
    second = _Runner(partial(gate.acquire, "owner/b", kind="runner"))
    assert _eventually(lambda: _sleepers(gate) == 2)
    opened.set()
    gate.release(holder)
    assert first.finished() and second.finished()
    assert gate.snapshot()["active"] == 2
    gate.release(first.result)
    gate.release(second.result)


# 函数用途: Q-03②：宿主关门（模型调用准入关闭）后立即唤醒排队的 runner，它们看到关门事实离开，不等兜底时间片。
def test_admission_closure_wakes_queued_runners(runner_gate, monkeypatch):
    monkeypatch.setattr(runner_gate, "_wait_slice_seconds", LONG_WAIT_SLICE_SECONDS)
    state: dict[str, object] = {}
    monkeypatch.setattr(model_call_ledger, "model_call_admission_closure", lambda: state.get("closure"))
    monkeypatch.setattr(call_runtime, "close_model_call_admission", lambda closure: state.update(closure=closure) or ())
    holder = runner_gate.acquire("owner/holder", kind="runner")
    queued = _Runner(lambda: worker_mod._run_subagent_worker(_params("qa3-closing")))
    try:
        assert _eventually(lambda: runner_gate.snapshot()["waiting"] == 1)
        assert call_runtime.settle_open_model_calls_for_shutdown() == ()
        assert queued.finished() and queued.error is None
        assert queued.result.status == "PENDING"
        assert queued.result.turn_end_reason == FailureType.MODEL_CALL_ADMISSION_CLOSED.value
    finally:
        runner_gate.release(holder)


# 函数用途: Q-03④：内存余量低且已有持有者在跑时暂停新准入，余量恢复后按采样间隔复查获准；没有持有者时照常放行一个。
def test_low_memory_pauses_new_admission_until_headroom_returns(hosted):
    low = threading.Event()
    gate = admission.SubprocessAdmissionGate(capacity=4, wait_slice_seconds=LONG_WAIT_SLICE_SECONDS,
                                             memory_headroom_low=low.is_set)
    low.set()
    try:
        first = gate.acquire("owner/a", kind="runner", timeout_seconds=WAIT_SECONDS)
        waiter = _Runner(partial(gate.acquire, "owner/b", kind="runner"))
        assert _eventually(lambda: gate.snapshot()["waiting"] == 1)
        assert not _eventually(waiter.done, QUIET_SECONDS)
    finally:
        low.clear()
    assert waiter.finished() and waiter.error is None and waiter.result.state == "active"
    gate.release(first)
    gate.release(waiter.result)


# 函数用途: Q-03③：runner 在途上限按内存派生：40% 内存 / 单 runner 估计，不低于子进程并发；读不到内存时同在途上限。
def test_runner_inflight_follows_host_memory():
    small = capacity_profile.derive_capacity(8, 16 * GIB, 245760)
    assert small["runner_inflight"] == {"value": 163, "bound": "memory"}
    tiny = capacity_profile.derive_capacity(2, 1 * GIB, 245760)
    assert tiny["runner_inflight"] == {"value": 10, "bound": "memory"}
    unknown = capacity_profile.derive_capacity(8, 0, 245760)
    assert unknown["runner_inflight"] == unknown["global_inflight"]


# 函数用途: Q-03③/Q-25：runner 闸门容量在 auto 时取派生的 runner_inflight，显式配置全局在途时照用显式值，没有画像时取现值。
def test_runner_gate_capacity_prefers_explicit_inflight_over_derived(monkeypatch):
    # 函数用途: 构造只含本测试所需字段的容量画像。
    def profile(source: str, effective: int) -> dict:
        record = {"requested": "auto" if source == "auto" else effective, "effective": effective,
                  "source": source, "reason": source}
        return {"derived": {"runner_inflight": {"value": 163, "bound": "memory"}},
                "keys": {"gateway_global_inflight_limit": record}}

    monkeypatch.setattr(capacity_profile, "_PROFILE", profile("auto", 500))
    assert admission._runner_admission_capacity() == 163
    monkeypatch.setattr(capacity_profile, "_PROFILE", profile("explicit", 800))
    assert admission._runner_admission_capacity() == 800
    monkeypatch.setattr(capacity_profile, "_PROFILE", None)
    assert admission._runner_admission_capacity() == 500


# 函数用途: Q-20：runner 闸门的 owner 公平键与后台派工池同一个键函数；配置里没有 owner 身份时按 home_paths 取，不退回根目录。
def test_runner_gate_uses_the_dispatch_pool_owner_key(runner_gate, monkeypatch):
    seen: list[dict] = []

    # 函数用途: 记下获准期间闸门按哪个 owner 记账。
    def run(params):
        seen.append(runner_gate.snapshot()["by_owner_active"])
        return _ok(params.run_id)

    monkeypatch.setattr(worker_mod, "_run_admitted_subagent_worker", run)
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_provider="feishu", owner_kind="user", owner_id="u-20"),
                            config=SimpleNamespace(), root=Path("/tmp/qa3-q20"), subagents=None)
    context = gate_mod._runner_admission_context(agent, "qa3-q20", None)
    assert context.owner_key == _background_dispatch_owner_key(agent) == "feishu/user/u-20"
    result = worker_mod._run_subagent_worker(
        _params("qa3-q20", config=SimpleNamespace(), root=Path("/tmp/qa3-q20"), admission=context))
    assert result.ok and seen == [{"feishu/user/u-20": 1}]
