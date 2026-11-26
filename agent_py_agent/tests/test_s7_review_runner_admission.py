"""T7-10/T7-17：Gateway 进程内子代理 runner 统一准入，派工池工位按 I/O 型在途上限定容量。

所有批次、各层子代理合计受同一 runner 上限约束，超出的排队；排队中宿主关门按原拒绝结果返回；
CLI 与预览不领名额；上限与派工池工位都取 gateway_global_inflight_limit 的生效值。
"""
from __future__ import annotations

import contextvars
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.background import dispatch_pool
from agent_py_agent.agent.agent_core.orchestration.background.dispatch import (
    _background_dispatch_owner_key,
)
from agent_py_agent.agent.agent_core.runner import worker as worker_mod
from agent_py_agent.agent.common import capacity_profile
from agent_py_agent.agent.common import subprocess_admission as admission
from agent_py_agent.agent.contracts import model_call_ledger
from agent_py_agent.agent.subagents.models import FailureType, SubAgentRunnerResult

_CONFIG = SimpleNamespace(my_agent_owner_provider="web", my_agent_owner_kind="user", my_agent_owner_id="u-t710")


# 函数用途: 构造一个真启动（非预览）的 runner 参数。
def _params(run_id: str, *, dry_run: bool = False, config=_CONFIG) -> worker_mod.RunSubagentWorkerParams:
    return worker_mod.RunSubagentWorkerParams(
        config=config, root=Path("/tmp/t710-owner"), run_id=run_id, instruction="", dry_run=dry_run,
        max_cards=0, probe=False, retry_reason="")


# 函数用途: 已获准入后的 runner 替身返回的结果。
def _ok(run_id: str) -> SubAgentRunnerResult:
    return SubAgentRunnerResult(run_id=run_id, dry_run=False, ok=True, status="COMPLETED",
                                verification_status="UNVERIFIED", message="ok")


# 类用途: 在独立线程里跑 runner 入口（带当前上下文），记下返回值或异常。
class _Worker:
    # 函数用途: 记下要跑的调用，建好线程但不启动。
    def __init__(self, call):
        self.result = None
        self.error: BaseException | None = None
        self._call = call
        self._thread = threading.Thread(target=contextvars.copy_context().run, args=(self._run,), daemon=True)

    # 函数用途: 跑调用并原样记下结果或异常。
    def _run(self) -> None:
        try:
            self.result = self._call()
        except BaseException as exc:  # noqa: BLE001 - 测试要原样检查异常类型
            self.error = exc

    # 函数用途: 启动线程并返回自身。
    def start(self) -> _Worker:
        self._thread.start()
        return self

    # 函数用途: 等线程结束；超时视为卡死。
    def join(self) -> None:
        self._thread.join(timeout=30.0)
        assert not self._thread.is_alive()


# 函数用途: 等到条件成立（最多 10 秒）。
def _wait_until(predicate) -> None:
    deadline = time.monotonic() + 10.0
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert predicate()


# 函数用途: Gateway 托管作用域内、容量为 2 的 runner 准入闸门；结束时换回按配置取容量的闸门。
@pytest.fixture
def hosted_gate():
    gate = admission.reset_global_runner_admission_for_tests(capacity=2)
    try:
        with capacity_profile.gateway_hosted_scope():
            yield gate
    finally:
        admission.reset_global_runner_admission_for_tests()


# 函数用途: 把"已获准入后的 runner"换成可控替身：记录同时在跑的峰值，等 release 置位才结束。
@pytest.fixture
def held_runners(monkeypatch):
    state = SimpleNamespace(active=0, peak=0, started=[], release=threading.Event(), lock=threading.Lock())

    # 函数用途: 记一次开跑并等放行。
    def run(params):
        with state.lock:
            state.active += 1
            state.peak = max(state.peak, state.active)
            state.started.append(params.run_id)
        try:
            assert state.release.wait(timeout=20.0)
            return _ok(params.run_id)
        finally:
            with state.lock:
                state.active -= 1

    monkeypatch.setattr(worker_mod, "_run_admitted_subagent_worker", run)
    return state


# 函数用途: 多批次的 runner 合计不超过上限：两个在跑、其余排队且未开跑，放行后全部跑完并归还名额。
def test_runner_admission_bounds_runners_across_batches(hosted_gate, held_runners):
    workers = [_Worker(lambda run_id=f"run-{index}": worker_mod._run_subagent_worker(_params(run_id))).start()
               for index in range(5)]
    _wait_until(lambda: hosted_gate.snapshot()["active"] == 2 and hosted_gate.snapshot()["waiting"] == 3)
    assert len(held_runners.started) == 2
    held_runners.release.set()
    for worker in workers:
        worker.join()
    assert [worker.error for worker in workers] == [None] * 5
    assert all(worker.result.ok for worker in workers)
    assert held_runners.peak == 2
    assert sorted(held_runners.started) == [f"run-{index}" for index in range(5)]
    assert hosted_gate.snapshot()["active"] == 0


# 函数用途: 不经 Gateway（CLI）与预览都不领 runner 名额。
@pytest.mark.parametrize("hosted,dry_run", [(False, False), (True, True)])
def test_cli_and_preview_runners_take_no_slot(monkeypatch, held_runners, hosted, dry_run):
    monkeypatch.setattr(admission, "global_runner_admission",
                        lambda: pytest.fail("runner admission must not be used"))
    held_runners.release.set()
    if hosted:
        with capacity_profile.gateway_hosted_scope():
            result = worker_mod._run_subagent_worker(_params("run-free", dry_run=dry_run))
    else:
        result = worker_mod._run_subagent_worker(_params("run-free", dry_run=dry_run))
    assert result.ok and held_runners.started == ["run-free"]


# 函数用途: 排队中宿主关门：不开跑，返回不落盘的关门拒绝结果，名额不被占用。
def test_queued_runner_returns_the_closed_refusal(monkeypatch, hosted_gate, held_runners):
    first = [_Worker(lambda run_id=f"run-hold-{index}": worker_mod._run_subagent_worker(_params(run_id))).start()
             for index in range(2)]
    _wait_until(lambda: hosted_gate.snapshot()["active"] == 2)
    queued = _Worker(lambda: worker_mod._run_subagent_worker(_params("run-queued"))).start()
    _wait_until(lambda: hosted_gate.snapshot()["waiting"] == 1)
    monkeypatch.setattr(model_call_ledger, "model_call_admission_closure", lambda: object())
    queued.join()
    assert queued.error is None
    refusal = queued.result
    assert (refusal.ok, refusal.status, refusal.turn_end_reason) == (
        False, "PENDING", FailureType.MODEL_CALL_ADMISSION_CLOSED.value)
    assert "run-queued" not in held_runners.started
    assert hosted_gate.snapshot()["waiting"] == 0
    held_runners.release.set()
    for worker in first:
        worker.join()
    assert hosted_gate.snapshot()["active"] == 0


# 函数用途: runner 准入的 owner 键与后台派工池同口径；没有 owner 配置时退回 runner 根目录。
def test_runner_owner_key_matches_the_dispatch_pool_owner_key():
    assert worker_mod._runner_admission_owner_key(_params("run-key")) == _background_dispatch_owner_key(
        SimpleNamespace(config=_CONFIG)) == "web/user/u-t710"
    bare = _params("run-bare", config=SimpleNamespace())
    assert worker_mod._runner_admission_owner_key(bare) == str(Path("/tmp/t710-owner"))


# 函数用途: 按默认参数建一个派工池，读出工位数后立即停机。
def _default_pool_workers() -> int:
    pool = dispatch_pool.ManagedBackgroundDispatchPool()
    try:
        return pool.max_workers
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


# 函数用途: runner 上限与派工池工位都取 gateway_global_inflight_limit 的生效值（显式配置优先，其次派生值）；
#   没有画像（CLI、单测）时派工池仍取下限 4。
def test_runner_capacity_and_pool_workers_follow_the_global_inflight_limit(monkeypatch):
    monkeypatch.setattr(capacity_profile, "_PROFILE", None)
    assert _default_pool_workers() == dispatch_pool.BACKGROUND_DISPATCH_MIN_WORKERS_COUNT

    monkeypatch.setattr(capacity_profile, "_PROFILE", {
        "derived": {"global_inflight": {"value": 640, "bound": "formula"},
                    "subprocess_concurrency": {"value": 18, "bound": "memory"}}})
    monkeypatch.setattr(admission, "_runner_gate", None)
    assert admission.global_runner_admission().snapshot()["capacity"] == 640
    assert _default_pool_workers() == 640

    monkeypatch.setattr(capacity_profile, "_PROFILE", {
        "derived": {"global_inflight": {"value": 640, "bound": "formula"}},
        "keys": {"gateway_global_inflight_limit": {"requested": 24, "effective": 24, "reason": "explicit"}}})
    monkeypatch.setattr(admission, "_runner_gate", None)
    assert admission.global_runner_admission().snapshot()["capacity"] == 24
    assert _default_pool_workers() == 24
    admission.reset_global_runner_admission_for_tests()
