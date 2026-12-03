"""Q-04：携卡固化脚本排队等前台名额期间卡片、调用权或受管 owner 代次失效时，名额内启动前复核拒绝启动，按未启动上报。"""
from __future__ import annotations

import contextlib
import contextvars
import threading
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import capacity_profile
from agent_py_agent.agent.common.subprocess_admission import (
    reset_global_subprocess_admission_for_tests,
)
from agent_py_agent.agent.user_space import task_credential_material as cred_mat_mod
from agent_py_agent.agent.user_space.managed_owner_generation import (
    ManagedOwnerGenerationError,
)
from agent_py_agent.agent.workflows import script_runner
from agent_py_agent.tests.test_conveyor_m04_base_cures import _credential_scripts

# 等待工作线程进入排队、或排队者跑完的上限（秒）；正常几十毫秒内完成。
WAIT_SECONDS = 20.0


# 函数用途: 运行携卡探针脚本（启动后以 3 退出），返回工具结果。
def _run(tool, context, ref):
    return tool.execute_scoped({"action": "run", "script_id": "launch_probe", "credential_ref": ref}, context)


# 函数用途: 把脚本用的前台闸门换成"进入名额时先触发 on_slot、再照原闸门领名额"的包装，模拟排队期间发生变化。
def _gate_with_hook(monkeypatch, on_slot):
    real_gate = script_runner.global_subprocess_admission()

    # 类用途: 进入名额时先执行钩子，其余照原闸门。
    class _HookedGate:
        # 函数用途: 执行钩子后照常领名额。
        @contextlib.contextmanager
        def slot(self, **options):
            on_slot()
            with real_gate.slot(**options) as lease:
                yield lease

    monkeypatch.setattr(script_runner, "global_subprocess_admission", lambda: _HookedGate())
    return real_gate


# 函数用途: 记下每次交给 _execute 的 capture，用来核对进程是否真的启动过。
def _observe_execute(monkeypatch):
    captures, original = [], script_runner._execute

    # 函数用途: 记下 capture 后照原实现执行。
    def observed(command, folder, environment, input_json, timeout, capture, **kwargs):
        captures.append(capture)
        return original(command, folder, environment, input_json, timeout, capture, **kwargs)

    monkeypatch.setattr(script_runner, "_execute", observed)
    return captures


# 函数用途: 排队期间卡片过期或换代：拿到名额后的复核拒绝启动，报未启动的凭据错误，名额归还。
@pytest.mark.parametrize("change", ["expired", "rotated"])
def test_card_changed_in_the_queue_never_launches_the_script(tmp_path, monkeypatch, change):
    changed = threading.Event()
    real_read = cred_mat_mod.read_credential_row

    # 函数用途: 换代后读到的卡片代次加一，其余原样。
    def read_row(path, **kwargs):
        row = real_read(path, **kwargs)
        return {**row, "generation": int(row.get("generation", 1)) + 1} if changed.is_set() and row else row

    if change == "expired":
        monkeypatch.setattr(cred_mat_mod, "credential_ready_expired", lambda _row, now: changed.is_set())
    else:
        monkeypatch.setattr(cred_mat_mod, "read_credential_row", read_row)
    real_gate = _gate_with_hook(monkeypatch, changed.set)
    captures = _observe_execute(monkeypatch)
    with _credential_scripts(tmp_path) as (tool, context, ref):
        outcome = _run(tool, context, ref)
    assert changed.is_set() and len(captures) == 1 and not captures[0].get("started")
    assert (outcome.ok, outcome.error_code, outcome.effect_outcome) == (
        False, "CREDENTIAL_INPUT_UNAVAILABLE", "not_started"), outcome.output
    assert real_gate.snapshot()["active"] == 0


# 函数用途: 排队期间受管 owner 代次变化：拿到名额后的复核拒绝启动，报未启动，名额归还。
def test_owner_generation_change_in_the_queue_never_launches_the_script(tmp_path, monkeypatch):
    changed, calls = threading.Event(), []

    # 函数用途: 记下每次复核；代次已变时按账号修订变化拒绝。
    def require(phase):
        calls.append((phase, changed.is_set()))
        if changed.is_set():
            raise ManagedOwnerGenerationError("USER_REVISION_CHANGED", 409, phase)

    monkeypatch.setattr(script_runner, "require_managed_owner_generation", require)
    real_gate = _gate_with_hook(monkeypatch, changed.set)
    captures = _observe_execute(monkeypatch)
    with _credential_scripts(tmp_path) as (tool, context, ref):
        outcome = _run(tool, context, ref)
    assert calls == [("native_script_launch", False), ("native_script_launch", True)]
    assert len(captures) == 1 and not captures[0].get("started")
    envelope = outcome.result_envelope
    assert not outcome.ok and envelope["error_code"] == "USER_REVISION_CHANGED", outcome.output
    assert envelope["effect_outcome"] == outcome.effect_outcome == "not_started"
    assert real_gate.snapshot()["active"] == 0


# 函数用途: 卡片仍有效时照常启动；复核在拿到名额之后、启动之前，按已解出材料的引用与代次核卡。
def test_valid_card_is_rechecked_inside_the_slot_with_the_material_identity(tmp_path, monkeypatch):
    events: list = []
    real_verify = cred_mat_mod.HostCredentialUse.verify_execution_current

    # 函数用途: 记下复核参数后照原实现复核。
    def verify(self, **kwargs):
        events.append(("verify", kwargs))
        return real_verify(self, **kwargs)

    monkeypatch.setattr(cred_mat_mod.HostCredentialUse, "verify_execution_current", verify)
    _gate_with_hook(monkeypatch, lambda: events.append("slot"))
    with _credential_scripts(tmp_path) as (tool, context, ref):
        outcome = _run(tool, context, ref)
    assert outcome.result_envelope["error_code"] == "SCRIPT_EXIT_NONZERO", outcome.output
    assert events == [("verify", {}), "slot", ("verify", {"credential_ref": ref, "expected_generation": 1})]


# 函数用途: 复核用材料的有效引用与代次（换卡后可能不同于请求引用）；还没有材料时只核调用权。
def test_recheck_uses_the_material_effective_ref_and_generation():
    calls: list[dict] = []
    lease = script_runner.ScriptCredentialLease(
        credential_ref="cred_" + "a" * 32,
        credential_use=SimpleNamespace(verify_execution_current=lambda **kwargs: calls.append(kwargs)))
    lease.verify_before_attempt("", SimpleNamespace(credential_ref="cred_" + "b" * 32, generation=3))
    lease.verify_before_attempt("")
    assert calls == [{"credential_ref": "cred_" + "b" * 32, "expected_generation": 3}, {}]


# 函数用途: 真实排队：名额被占时脚本在闸门排队，排队期间卡片过期；放出名额后复核拒绝启动，名额归还、无人占用。
def test_refused_recheck_after_a_real_queue_wait_returns_the_slot(tmp_path, monkeypatch):
    gate = reset_global_subprocess_admission_for_tests(capacity=1)
    expired = threading.Event()
    monkeypatch.setattr(cred_mat_mod, "credential_ready_expired", lambda _row, now: expired.is_set())
    captures = _observe_execute(monkeypatch)
    results: dict = {}
    try:
        with _credential_scripts(tmp_path) as (tool, context, ref), capacity_profile.gateway_hosted_scope():
            agent = context.credential_use._agent
            params = agent._current_run_params

            # 函数用途: 工作线程里绑定本次运行参数后跑携卡脚本。
            def run() -> None:
                agent._current_run_params = params
                try:
                    results["outcome"] = _run(tool, context, ref)
                finally:
                    del agent._current_run_params

            holder = gate.acquire("owner/blocker", kind="shell", timeout_seconds=1.0)
            worker = threading.Thread(target=contextvars.copy_context().run, args=(run,))
            worker.start()
            deadline = time.monotonic() + WAIT_SECONDS
            while gate.snapshot()["waiting"] == 0 and worker.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert gate.snapshot()["waiting"] == 1 and len(captures) == 1
            expired.set()
            gate.release(holder, exit_confirmed=True)
            worker.join(timeout=WAIT_SECONDS)
        assert not worker.is_alive()
        outcome = results["outcome"]
        assert not captures[0].get("started")
        assert (outcome.ok, outcome.error_code, outcome.effect_outcome) == (
            False, "CREDENTIAL_INPUT_UNAVAILABLE", "not_started"), outcome.output
        assert gate.snapshot()["active"] == 0
    finally:
        reset_global_subprocess_admission_for_tests()
