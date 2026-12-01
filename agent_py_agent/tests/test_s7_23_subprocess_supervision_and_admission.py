# LLM: S7-2 + S7-3 单元测试：覆盖出生身份交接（PID + birth_token + 可选 spawn_nonce）、单调状态机、
#   Linux pidfd 先开后验再发信号、无后台长期准入占槽、前台 shell -> sandbox 同线程重入只占 1 槽、
#   准入上限/公平排队/超时形态转换/未确认退出保槽，以及 subagents/process_control 与 cli/dispatch_background 的 PID 复用防护。
# 模块用途: 锁定 W4 全部监督与准入不变量；所有测试派生子进程与线程均在 finally 精确回收。
from __future__ import annotations

import contextvars
import errno
import os
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.attempt import process_run
from agent_py_agent.agent.common import capacity_profile, subprocess_supervision
from agent_py_agent.agent.common.cancellation import (
    CancellationToken,
    ToolCancelled,
    bind_cancellation_token,
)
from agent_py_agent.agent.common.subprocess_admission import (
    SubprocessAdmissionGate,
    SubprocessAdmissionTimeout,
    reset_global_subprocess_admission_for_tests,
)
from agent_py_agent.agent.common.subprocess_supervision import (
    SubprocessBirthIdentity,
    SubprocessExitReceipt,
    can_transition_lifecycle,
    new_spawn_nonce,
    pidfd_signal_verified,
    transition_subprocess_lifecycle,
    verify_birth_handshake,
)
from agent_py_agent.agent.subagents import process_control
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.runner_start import reserve_runner_start
from agent_py_agent.agent.tooling import (
    background_process_host as host_module,
)
from agent_py_agent.agent.tooling import (
    background_process_launch as launch_module,
)
from agent_py_agent.agent.tooling import (
    process_registry as registry_module,
)
from agent_py_agent.agent.tooling import (
    shell as shell_module,
)
from agent_py_agent.agent.tooling.process_session_cleanup import stop_process_session
from agent_py_agent.agent.tooling.process_session_store import ProcessSessionStore
from agent_py_agent.cli.dispatch_background import (
    BackgroundLaunchUpdate,
    mark_background_launch,
)
from agent_py_agent.cli.models import SubagentsDispatchOptions
from agent_py_agent.tests._managed_process_harness import managed_request


# 函数用途: 使用独立 Context 启动线程，兼容 Python 3.14t 自由线程上下文隔离规则。
def _start_context_thread(target, *args, **kwargs) -> threading.Thread:
    ctx = contextvars.Context()
    thread = threading.Thread(target=ctx.run, args=(target, *args), kwargs=kwargs, daemon=True)
    thread.start()
    return thread


# 函数用途: 每个测试前后重置托管作用域与全局子进程准入闸门，避免跨用例污染状态。
@pytest.fixture(autouse=True)
def _clean_admission_and_hosted_state():
    capacity_profile.reset_gateway_hosted_for_tests()
    reset_global_subprocess_admission_for_tests()
    try:
        yield
    finally:
        capacity_profile.reset_gateway_hosted_for_tests()
        reset_global_subprocess_admission_for_tests()


# ============================================================================
# 1. S7-2 Lifecycle State Machine & Birth Handshake
# ============================================================================


def test_subprocess_lifecycle_transitions_are_strictly_monotonic():
    assert can_transition_lifecycle("spawn_intent", "birth_handshake")
    assert can_transition_lifecycle("spawn_intent", "spawn_failed")
    assert can_transition_lifecycle("birth_handshake", "running")
    assert can_transition_lifecycle("running", "exit_receipt")
    assert can_transition_lifecycle("running", "exit_unconfirmed")
    assert can_transition_lifecycle("exit_unconfirmed", "exit_receipt")

    assert transition_subprocess_lifecycle("spawn_intent", "birth_handshake") == "birth_handshake"
    assert transition_subprocess_lifecycle("birth_handshake", "running") == "running"
    assert transition_subprocess_lifecycle("running", "exit_unconfirmed") == "exit_unconfirmed"
    assert transition_subprocess_lifecycle("exit_unconfirmed", "exit_receipt") == "exit_receipt"

    for current, target in (
        ("exit_receipt", "running"),
        ("exit_receipt", "birth_handshake"),
        ("spawn_failed", "running"),
        ("running", "spawn_intent"),
        ("running", "birth_handshake"),
        ("spawn_intent", "running"),
        ("unknown_state", "running"),
    ):
        assert not can_transition_lifecycle(current, target)
        with pytest.raises(ValueError):
            transition_subprocess_lifecycle(current, target)

    receipt = SubprocessExitReceipt(confirmed=True, return_code=0, reason="exited", finished_at=1.0)
    assert receipt.confirmed is True and receipt.return_code == 0


def test_birth_handshake_verifies_pid_birth_token_and_spawn_nonce():
    nonce = new_spawn_nonce()
    assert len(nonce) == 32
    expected = SubprocessBirthIdentity(pid=4321, birth_token="proc:998877", spawn_nonce=nonce)

    assert verify_birth_handshake(
        expected,
        {"pid": 4321, "pid_birth_token": "proc:998877", "spawn_nonce": nonce},
    )
    assert verify_birth_handshake(
        expected,
        {"pid": 4321, "birth_token": "proc:998877", "spawn_nonce": nonce},
    )
    # PID 不一致、出生令牌改变（模拟 PID 复用）、交接随机数不一致、缺失必需 nonce 均拒绝。
    assert not verify_birth_handshake(
        expected,
        {"pid": 4322, "pid_birth_token": "proc:998877", "spawn_nonce": nonce},
    )
    assert not verify_birth_handshake(
        expected,
        {"pid": 4321, "pid_birth_token": "proc:111111", "spawn_nonce": nonce},
    )
    assert not verify_birth_handshake(
        expected,
        {"pid": 4321, "pid_birth_token": "proc:998877", "spawn_nonce": new_spawn_nonce()},
    )
    assert not verify_birth_handshake(
        expected,
        {"pid": 4321, "pid_birth_token": "proc:998877"},
        require_nonce=True,
    )
    assert not verify_birth_handshake(
        expected,
        {"pid": True, "pid_birth_token": "proc:998877", "spawn_nonce": nonce},
    )
    # 兼容旧记录：require_nonce=False 时允许缺席 spawn_nonce，但若双边都有且冲突仍必须拒绝。
    assert verify_birth_handshake(
        expected,
        {"pid": 4321, "pid_birth_token": "proc:998877"},
        require_nonce=False,
    )
    assert not verify_birth_handshake(
        expected,
        {"pid": 4321, "pid_birth_token": "proc:998877", "spawn_nonce": "other-nonce"},
        require_nonce=False,
    )


def test_background_host_bind_verifies_spawn_nonce_and_tolerates_legacy_absence(tmp_path):
    request = managed_request(tmp_path)
    store = ProcessSessionStore(request.store_root)
    reservation = launch_module._reservation(request, "bg-nonce-ok")
    assert isinstance(reservation["spawn_nonce"], str) and len(reservation["spawn_nonce"]) == 32
    store.write(reservation)

    # 冲突 nonce 必须在绑定阶段被拒绝且绝不绑定 PID。
    with pytest.raises(RuntimeError, match="spawn nonce conflict"):
        host_module._bind_host(store, "bg-nonce-ok", expected_spawn_nonce="wrong-nonce")
    assert store.load("bg-nonce-ok").record["pid"] == 0

    # 匹配 nonce 原子写入 pid、pid_birth_token、spawn_nonce 与 birth_handshake_at。
    bound = host_module._bind_host(
        store,
        "bg-nonce-ok",
        expected_spawn_nonce=str(reservation["spawn_nonce"]),
    )
    assert bound["pid"] == os.getpid()
    assert bound["pid_birth_token"]
    assert bound["spawn_nonce"] == reservation["spawn_nonce"]
    assert isinstance(bound["birth_handshake_at"], float) and bound["birth_handshake_at"] > 0

    # 旧预留缺少 spawn_nonce 且 spec 也缺席时容忍通过。
    legacy_reservation = launch_module._reservation(request, "bg-nonce-legacy")
    legacy_reservation.pop("spawn_nonce", None)
    store.write(legacy_reservation)
    legacy_bound = host_module._bind_host(store, "bg-nonce-legacy")
    assert legacy_bound["pid"] == os.getpid()
    assert "birth_handshake_at" in legacy_bound


def test_background_launch_handoff_rejects_spawn_nonce_conflict_without_taking_admission_slot(
    tmp_path, monkeypatch
):
    # 模拟 Gateway 托管态下仅 1 个前台准入槽且已被占满：后台启动必须不占槽且正常放行或按交接核验决策。
    gate = reset_global_subprocess_admission_for_tests(capacity=1)
    with capacity_profile.gateway_hosted_scope():
        held = gate.acquire("owner/foreground", kind="shell", timeout_seconds=1.0)
        try:
            assert gate.snapshot()["active"] == 1
            request = managed_request(tmp_path / "bg-live")
            hosted = launch_module.start_background_process(request)
            try:
                assert gate.snapshot()["active"] == 1
                assert hosted.record["handoff_confirmed"] is True
                assert hosted.record.get("spawn_nonce")
                assert hosted.record.get("birth_handshake_at")
            finally:
                store = ProcessSessionStore(hosted.store_root)
                current = store.load(str(hosted.record["session_id"])).record
                stop_process_session(store, current, host_process=hosted.process)

            # 注入交接前 spawn_nonce 篡改：start_background_process 必须拒绝交接并清理。
            orig_observe = launch_module._observe_startup
            tampered_store_root = tmp_path / "bg-tamper" / "authority"

            def tamper_nonce(store, session_id, pid, birth, timeout):
                orig_observe(store, session_id, pid, birth, timeout)
                with store.transaction() as tx:
                    rec = tx.load(session_id)
                    assert rec is not None
                    tx.write({**rec, "spawn_nonce": "tampered-nonce"})

            monkeypatch.setattr(launch_module, "_observe_startup", tamper_nonce)
            tamper_request = managed_request(tmp_path / "bg-tamper")
            assert tamper_request.store_root == tampered_store_root
            with pytest.raises(launch_module.BackgroundLaunchError) as caught:
                launch_module.start_background_process(tamper_request)
            assert isinstance(caught.value.cause, RuntimeError)
            assert "identity conflict" in str(caught.value.cause)
            assert caught.value.cleanup_confirmed is True
            assert not caught.value.record.get("handoff_confirmed")
        finally:
            gate.release(held, exit_confirmed=True)


# ============================================================================
# 2. Linux pidfd Verified Signaling & process_registry Integration
# ============================================================================


def test_pidfd_signal_verified_enforces_open_verify_signal_close_order(monkeypatch):
    events: list[tuple[object, ...]] = []
    monkeypatch.setattr(subprocess_supervision.sys, "platform", "linux")
    monkeypatch.setattr(
        subprocess_supervision.os,
        "pidfd_open",
        lambda pid, flags=0: events.append(("pidfd_open", pid, flags)) or 777,
        raising=False,
    )
    monkeypatch.setattr(
        subprocess_supervision.signal,
        "pidfd_send_signal",
        lambda fd, sig: events.append(("pidfd_send_signal", fd, sig)),
        raising=False,
    )
    monkeypatch.setattr(
        subprocess_supervision.os,
        "close",
        lambda fd: events.append(("close", fd)),
    )

    def verifier(pid: int, token: str) -> bool:
        events.append(("verify", pid, token))
        return True

    outcome = pidfd_signal_verified(
        54321,
        signal.SIGTERM,
        expected_birth_token="proc:123456",
        birth_token_verifier=verifier,
    )
    assert outcome == "signalled"
    assert events == [
        ("pidfd_open", 54321, 0),
        ("verify", 54321, "proc:123456"),
        ("pidfd_send_signal", 777, signal.SIGTERM),
        ("close", 777),
    ]


@pytest.mark.parametrize(
    ("verifier_result", "expected_outcome"),
    [
        (False, "identity_mismatch"),
        (None, "identity_unavailable"),
    ],
)
def test_pidfd_signal_verified_never_signals_on_mismatch_or_unknown(
    monkeypatch, verifier_result, expected_outcome
):
    events: list[tuple[object, ...]] = []
    monkeypatch.setattr(subprocess_supervision.sys, "platform", "linux")
    monkeypatch.setattr(
        subprocess_supervision.os,
        "pidfd_open",
        lambda pid, flags=0: events.append(("pidfd_open", pid)) or 888,
        raising=False,
    )
    monkeypatch.setattr(
        subprocess_supervision.signal,
        "pidfd_send_signal",
        lambda fd, sig: pytest.fail("身份不匹配或未知时严禁调用 pidfd_send_signal"),
        raising=False,
    )
    monkeypatch.setattr(
        subprocess_supervision.os,
        "close",
        lambda fd: events.append(("close", fd)),
    )

    outcome = pidfd_signal_verified(
        54321,
        signal.SIGTERM,
        expected_birth_token="proc:old",
        birth_token_verifier=lambda pid, tok: (events.append(("verify", pid, tok)) or verifier_result),
    )
    assert outcome == expected_outcome
    assert events == [
        ("pidfd_open", 54321),
        ("verify", 54321, "proc:old"),
        ("close", 888),
    ]


def test_pidfd_signal_verified_handles_esrch_and_unsupported(monkeypatch):
    monkeypatch.setattr(subprocess_supervision.sys, "platform", "darwin")
    assert (
        pidfd_signal_verified(
            54321,
            signal.SIGTERM,
            expected_birth_token="proc:1",
            birth_token_verifier=lambda _p, _t: True,
        )
        == "unsupported"
    )

    monkeypatch.setattr(subprocess_supervision.sys, "platform", "linux")
    monkeypatch.setattr(
        subprocess_supervision.os,
        "pidfd_open",
        lambda _pid, _flags=0: (_ for _ in ()).throw(ProcessLookupError(errno.ESRCH, "gone")),
        raising=False,
    )
    monkeypatch.setattr(
        subprocess_supervision.signal,
        "pidfd_send_signal",
        lambda _fd, _sig: None,
        raising=False,
    )
    assert (
        pidfd_signal_verified(
            54321,
            signal.SIGTERM,
            expected_birth_token="proc:1",
            birth_token_verifier=lambda _p, _t: True,
        )
        == "already_exited"
    )

    monkeypatch.setattr(
        subprocess_supervision.os,
        "pidfd_open",
        lambda _pid, _flags=0: (_ for _ in ()).throw(OSError(errno.ENOSYS, "no pidfd")),
        raising=False,
    )
    assert (
        pidfd_signal_verified(
            54321,
            signal.SIGTERM,
            expected_birth_token="proc:1",
            birth_token_verifier=lambda _p, _t: True,
        )
        == "unsupported"
    )


def test_process_registry_signal_snapshot_uses_pidfd_on_linux_and_never_falls_back_on_mismatch(
    monkeypatch,
):
    sent_pidfd: list[tuple[int, int]] = []
    sent_kill: list[tuple[int, int]] = []
    closed_fds: list[int] = []

    monkeypatch.setattr(subprocess_supervision.sys, "platform", "linux")
    monkeypatch.setattr(registry_module, "_same_process", lambda _pid, _tok: True)
    monkeypatch.setattr(registry_module, "_process_is_zombie", lambda _pid: False)
    monkeypatch.setattr(registry_module.os, "getpgrp", lambda: 100)
    monkeypatch.setattr(registry_module.os, "getpgid", lambda _pid: 100)
    monkeypatch.setattr(
        registry_module.os,
        "kill",
        lambda pid, sig: sent_kill.append((pid, sig)),
    )
    monkeypatch.setattr(
        subprocess_supervision.os,
        "pidfd_open",
        lambda pid, flags=0: 900 + (pid % 10),
        raising=False,
    )
    monkeypatch.setattr(
        subprocess_supervision.signal,
        "pidfd_send_signal",
        lambda fd, sig: sent_pidfd.append((fd, sig)),
        raising=False,
    )
    monkeypatch.setattr(
        subprocess_supervision.os,
        "close",
        lambda fd: closed_fds.append(fd),
    )

    # 匹配场景：经 pidfd 发信号，不调用 os.kill。
    monkeypatch.setattr(registry_module, "capture_process_birth_token", lambda _pid: "proc:match")
    assert registry_module._signal_process_snapshot({5001: "proc:match"}, signal.SIGTERM) is True
    assert sent_pidfd == [(901, signal.SIGTERM)]
    assert sent_kill == []
    assert closed_fds == [901]

    # 复用不匹配场景：pidfd 拒绝发信号，且绝不回退到 os.kill！
    sent_pidfd.clear()
    closed_fds.clear()
    monkeypatch.setattr(registry_module, "capture_process_birth_token", lambda _pid: "proc:reused")
    assert registry_module._signal_process_snapshot({5002: "proc:original"}, signal.SIGTERM) is False
    assert sent_pidfd == []
    assert sent_kill == []
    assert closed_fds == [902]


# ============================================================================
# 3. S7-3 Capacity-Derived Admission, Fairness, Re-entrancy & Foreground Wiring
# ============================================================================


def test_capacity_derived_subprocess_ceiling_and_owner_fairness_and_exit_retention():
    # 验证容量公式 min(C, floor(0.4 * M / PROCESS_RSS_P95_INITIAL_BYTES))。
    # 32C / 12 GiB: floor(0.4 * 12 GiB / 256 MiB) = floor(19.2) = 19 (< 32, memory bound)。
    profile_mem_bound = capacity_profile.derive_capacity(cpus=32, memory_bytes=12 * 1024**3, nofile=65536)
    expected_mem_cap = (
        12 * 1024**3 * capacity_profile.SUBPROCESS_MEMORY_SHARE_PERCENT // 100
        // capacity_profile.PROCESS_RSS_P95_INITIAL_BYTES
    )
    assert expected_mem_cap == 19
    assert profile_mem_bound["subprocess_concurrency"]["value"] == 19
    assert profile_mem_bound["subprocess_concurrency"]["bound"] == "memory"

    # 18C / 128 GiB 与 64C / 128 GiB：CPU 受限。
    profile_cpu_bound = capacity_profile.derive_capacity(cpus=64, memory_bytes=128 * 1024**3, nofile=65536)
    assert profile_cpu_bound["subprocess_concurrency"]["value"] == 64
    assert profile_cpu_bound["subprocess_concurrency"]["bound"] == "cpu"

    # 验证并发上限、owner 公平排队与未确认退出保槽（每条线程各自持 1 个独立槽，避免同线程重入）。
    gate = SubprocessAdmissionGate(capacity=2)
    with capacity_profile.gateway_hosted_scope():
        h1_ready, h1_release = threading.Event(), threading.Event()
        h2_ready, h2_release = threading.Event(), threading.Event()

        def hold_heavy(ready_evt: threading.Event, release_evt: threading.Event) -> None:
            lease = gate.acquire("owner/heavy", kind="shell", timeout_seconds=2.0)
            ready_evt.set()
            release_evt.wait(timeout=5.0)
            gate.release(lease, exit_confirmed=True)

        holder_1 = _start_context_thread(hold_heavy, h1_ready, h1_release)
        holder_2 = _start_context_thread(hold_heavy, h2_ready, h2_release)
        t_heavy = t_light = None
        try:
            assert h1_ready.wait(timeout=2.0) and h2_ready.wait(timeout=2.0)
            assert gate.snapshot()["active"] == 2

            # 两个等待者：先排 heavy 再排 light；释放一个槽时应优先公平服务饥饿的 light owner。
            acquired_order: list[str] = []
            order_lock = threading.Lock()
            heavy_waiting = threading.Event()
            light_waiting = threading.Event()

            def wait_for_owner(owner: str, ready_evt: threading.Event) -> None:
                ready_evt.set()
                lease = gate.acquire(owner, kind="shell", timeout_seconds=3.0)
                with order_lock:
                    acquired_order.append(owner)
                time.sleep(0.05)
                gate.release(lease, exit_confirmed=True)

            t_heavy = _start_context_thread(wait_for_owner, "owner/heavy", heavy_waiting)
            heavy_waiting.wait(timeout=2.0)
            t_light = _start_context_thread(wait_for_owner, "owner/light", light_waiting)
            light_waiting.wait(timeout=2.0)

            # 等待两个线程都进入队列（waiting == 2）。
            deadline = time.monotonic() + 2.0
            while gate.snapshot()["waiting"] < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            assert gate.snapshot()["waiting"] == 2

            # 释放 1 个槽：light owner（当前占用 0）必须先于 heavy owner（已占 1）获准进入！
            h1_release.set()
            deadline = time.monotonic() + 2.0
            while not acquired_order and time.monotonic() < deadline:
                time.sleep(0.01)
            assert acquired_order[0] == "owner/light"

            # 释放第二个槽让 heavy 等待者完成。
            h2_release.set()
            t_light.join(timeout=3.0)
            t_heavy.join(timeout=3.0)
            holder_1.join(timeout=3.0)
            holder_2.join(timeout=3.0)
            assert not t_light.is_alive() and not t_heavy.is_alive()
            assert gate.snapshot()["active"] == 0
        finally:
            h1_release.set()
            h2_release.set()
            for th in (holder_1, holder_2, t_heavy, t_light):
                if th is not None:
                    th.join(timeout=3.0)

        # 未确认退出保留名额：释放时 exit_confirmed=False 不归还名额，直到 confirm_late_exit。
        gate_one = SubprocessAdmissionGate(capacity=1)
        retained = gate_one.acquire("owner/a", kind="shell", timeout_seconds=1.0)
        gate_one.release(retained, exit_confirmed=False)
        snap = gate_one.snapshot()
        assert snap["active"] == 0 and snap["unconfirmed"] == 1
        with pytest.raises(SubprocessAdmissionTimeout):
            gate_one.acquire("owner/b", kind="shell", timeout_seconds=0.05)
        gate_one.confirm_late_exit(retained)
        assert gate_one.snapshot()["unconfirmed"] == 0
        next_lease = gate_one.acquire("owner/b", kind="shell", timeout_seconds=0.5)
        gate_one.release(next_lease, exit_confirmed=True)


def test_shell_to_sandbox_nesting_takes_exactly_one_slot_and_cli_unhosted_bypasses(tmp_path, monkeypatch):
    gate = reset_global_subprocess_admission_for_tests(capacity=1)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    tool = shell_module.ShellTool(workspace)

    observed_states: list[tuple[int, int]] = []

    def nested_sandbox_communicate(_proc, **_kwargs):
        # 模拟 shell 线程内再次进入 attempt/process_run._run_sandbox_process_once：
        # 即使总容量仅为 1，也必须通过同线程重入不死锁，且活跃槽始终为 1。
        observed_states.append((gate.snapshot()["active"], gate.snapshot()["waiting"]))
        inner = process_run.run_sandbox_process(
            [sys.executable, "-c", "print('nested-ok')"],
            process_run.SandboxProcessOptions(timeout=5.0, grace_seconds=0.5, capture_output=True, cwd=workspace),
        )
        assert inner.returncode == 0
        assert "nested-ok" in (inner.stdout or "")
        observed_states.append((gate.snapshot()["active"], gate.snapshot()["waiting"]))
        return subprocess.CompletedProcess("echo nested", 0, "nested-ok\n", "")

    monkeypatch.setattr(shell_module, "_sandbox_exec", lambda *_a, **_kw: ([sys.executable, "-c", "pass"], False))
    monkeypatch.setattr(
        shell_module,
        "_start_attempt_shell_process",
        lambda *_a, **_kw: SimpleNamespace(pid=99999, poll=lambda: 0),
    )
    monkeypatch.setattr(shell_module, "_communicate_process", nested_sandbox_communicate)

    with capacity_profile.gateway_hosted_scope():
        result = shell_module._run_attempt_sandboxed_shell_command(
            tool, "echo nested", workspace, 5, None, None, None
        )
        assert result.returncode == 0
        assert observed_states == [(1, 0), (1, 0)]
        assert gate.snapshot()["active"] == 0
        assert gate.snapshot()["unconfirmed"] == 0

    # 非托管（纯 CLI）不记账也不受 1 槽阻塞。
    observed_states.clear()
    result_cli = shell_module._run_attempt_sandboxed_shell_command(
        tool, "echo nested", workspace, 5, None, None, None
    )
    assert result_cli.returncode == 0
    assert observed_states == [(0, 0), (0, 0)]


def test_shell_and_process_run_convert_admission_timeout_and_retain_unconfirmed_exit(tmp_path, monkeypatch):
    gate = reset_global_subprocess_admission_for_tests(capacity=1)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    tool = shell_module.ShellTool(workspace)

    with capacity_profile.gateway_hosted_scope():
        holder_acquired = threading.Event()
        holder_release = threading.Event()

        def hold_sole_slot() -> None:
            lease = gate.acquire("owner/blocker", kind="shell", timeout_seconds=1.0)
            holder_acquired.set()
            holder_release.wait(timeout=5.0)
            gate.release(lease, exit_confirmed=True)

        blocker = _start_context_thread(hold_sole_slot)
        assert holder_acquired.wait(timeout=2.0)
        try:
            # 1) shell 前台准入超时 -> 既有 TOOL_TIMEOUT 错误码，但按未启动上报（T7-09：命令没跑，不能报"可能改了文件"）。
            monkeypatch.setattr(
                shell_module, "_sandbox_exec", lambda *_a, **_kw: ([sys.executable, "-c", "pass"], False)
            )
            output, ok, error_code, facts = shell_module._run_shell_process_text(
                tool, "echo blocked", workspace, 0, None, None, None
            )
            assert ok is False
            assert error_code == "TOOL_TIMEOUT"
            assert facts["status"] == "not_started" and facts["reason"] == "admission_timeout"
            assert "TOOL_TIMEOUT" in output and "不自动重放" not in output
            assert shell_module._shell_failure_effect_outcome("echo blocked", ok, error_code, output, facts) == "not_started"

            # 2) shell 排队期间取消 -> 抛出 CommandInterruptedError -> CANCELLED。
            token = CancellationToken()
            token.cancel("stop queued shell")
            with bind_cancellation_token(token):
                _out, ok_cancel, code_cancel, facts_cancel = shell_module._run_shell_process_text(
                    tool, "echo cancelled", workspace, 5, None, None, None
                )
            assert ok_cancel is False and code_cancel == "CANCELLED"
            assert facts_cancel["status"] == "cancelled"
            assert facts_cancel["cleanup_confirmed"] is True and facts_cancel["reason"] == "cancelled_before_launch"

            # 3) attempt/process_run 准入超时 -> 转换为既有 returncode=143 超时 CompletedProcess。
            sandbox_res = process_run._run_sandbox_process_once(
                [sys.executable, "-c", "print('never')"],
                process_run.SandboxProcessOptions(timeout=0.05, grace_seconds=0.2, capture_output=True, cwd=workspace),
            )
            assert sandbox_res.returncode == 143
            assert "timeout" in (sandbox_res.stderr or "")

            # 4) attempt/process_run 排队取消 -> 抛 ToolCancelled。
            with bind_cancellation_token(token), pytest.raises(ToolCancelled):
                process_run._run_sandbox_process_once(
                    [sys.executable, "-c", "print('never')"],
                    process_run.SandboxProcessOptions(timeout=5.0, grace_seconds=0.2, capture_output=True, cwd=workspace),
                )
        finally:
            holder_release.set()
            blocker.join(timeout=3.0)

        assert gate.snapshot()["active"] == 0

        # 5) 模拟子进程退出后 poll() 仍为 None（未确认回收）：shell 与 process_run 均须保留准入名额！
        unreaped_proc = SimpleNamespace(pid=88888, poll=lambda: None, stdout=None, stderr=None)
        monkeypatch.setattr(shell_module, "_start_attempt_shell_process", lambda *_a, **_kw: unreaped_proc)
        monkeypatch.setattr(
            shell_module,
            "_communicate_process",
            lambda *_a, **_kw: subprocess.CompletedProcess("cmd", 0, "", ""),
        )
        shell_module._run_attempt_sandboxed_shell_command(tool, "echo unreaped", workspace, 5, None, None, None)
        assert gate.snapshot()["active"] == 0
        assert gate.snapshot()["unconfirmed"] == 1

        gate_sbx = reset_global_subprocess_admission_for_tests(capacity=1)
        monkeypatch.setattr(process_run.subprocess, "Popen", lambda *_a, **_kw: unreaped_proc)
        monkeypatch.setattr(
            process_run,
            "_wait_for_process",
            lambda *_a, **_kw: subprocess.CompletedProcess(["x"], 0, "", ""),
        )
        process_run._run_sandbox_process_once(
            ["x"],
            process_run.SandboxProcessOptions(timeout=5.0, grace_seconds=0.1, capture_output=False, cwd=workspace),
        )
        assert gate_sbx.snapshot()["active"] == 0
        assert gate_sbx.snapshot()["unconfirmed"] == 1

        # 6) Windows 前台 Popen 路径同样接入准入闸门，准入超时原样抛 SubprocessAdmissionTimeout（结果层按未启动上报）。
        gate_win = reset_global_subprocess_admission_for_tests(capacity=1)
        win_held = threading.Event()
        win_release = threading.Event()

        def hold_win_slot() -> None:
            lease = gate_win.acquire("owner/win-blocker", kind="shell", timeout_seconds=1.0)
            win_held.set()
            win_release.wait(timeout=5.0)
            gate_win.release(lease, exit_confirmed=True)

        win_blocker = _start_context_thread(hold_win_slot)
        assert win_held.wait(timeout=2.0)
        try:
            monkeypatch.setattr(shell_module.os, "name", "nt")
            with pytest.raises(SubprocessAdmissionTimeout):
                shell_module._run_shell_command(tool, "echo win", workspace, 0, None, None, None)
        finally:
            win_release.set()
            win_blocker.join(timeout=3.0)
        assert gate_win.snapshot()["active"] == 0


# ============================================================================
# 4. subagents/process_control & cli/dispatch_background PID-Reuse Safety
# ============================================================================


def test_background_start_record_preserves_birth_identity_and_detects_pid_reuse_stale(monkeypatch):
    nonce = new_spawn_nonce()
    initial = process_control.build_background_start_record(
        {},
        process_control.BackgroundStartUpdate(
            launch_id="launch-a",
            status="launching",
            pid=4242,
            attempt_id="att-1",
            pid_birth_token="proc:birth-1",
            spawn_nonce=nonce,
        ),
    )
    assert initial["pid"] == 4242
    assert initial["pid_birth_token"] == "proc:birth-1"
    assert initial["spawn_nonce"] == nonce

    # 同一次启动后续状态更新未显式重传 pid/birth/nonce，必须全部保留。
    updated = process_control.build_background_start_record(
        initial,
        process_control.BackgroundStartUpdate(
            launch_id="launch-a",
            status="running",
            attempt_id="att-1",
        ),
    )
    assert updated["pid"] == 4242
    assert updated["pid_birth_token"] == "proc:birth-1"
    assert updated["spawn_nonce"] == nonce

    # 同 launch 更换新 PID 且未带新 birth 时，不能把旧 PID 的 birth_token 错挂到新 PID 上。
    rebound = process_control.build_background_start_record(
        initial,
        process_control.BackgroundStartUpdate(
            launch_id="launch-a",
            status="running",
            pid=5353,
            attempt_id="att-1",
        ),
    )
    assert rebound["pid"] == 5353
    assert "pid_birth_token" not in rebound
    assert rebound["spawn_nonce"] == nonce

    # 新启动替换旧启动时清零旧身份。
    replaced = process_control.build_background_start_record(
        initial,
        process_control.BackgroundStartUpdate(
            launch_id="launch-b",
            status="launching",
            replace_launch=True,
            attempt_id="att-2",
        ),
    )
    assert "pid" not in replaced
    assert "pid_birth_token" not in replaced
    assert "spawn_nonce" not in replaced

    # 模拟 PID 复用：OS 层 is_pid_alive 返回 True，但 _process_instance_terminated 发现 birth_token 已变 -> 判为 stale！
    dummy_task = SimpleNamespace(attributes={})
    monkeypatch.setattr(process_control, "is_pid_alive", lambda _pid: True)
    monkeypatch.setattr(registry_module, "_process_instance_terminated", lambda _pid, _tok: True)
    assert process_control.background_start_record_stale(dummy_task, updated) is True

    # 原实例仍存活（birth_token 匹配且进程活着）-> 非 stale。
    monkeypatch.setattr(registry_module, "_process_instance_terminated", lambda _pid, _tok: False)
    assert process_control.background_start_record_stale(dummy_task, updated) is False


@pytest.mark.skipif(os.name != "posix", reason="验证 POSIX 子进程真实出生令牌与 PID 复用拒杀")
def test_terminate_pid_with_escalation_refuses_to_kill_reused_pid_and_kills_matching():
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        real_birth = process_control.capture_process_birth_token(proc.pid)
        assert real_birth

        # 伪造旧出生令牌（模拟 PID 复用）：绝不能发信号，进程必须保持存活！
        fake_old_birth = "proc:0" if real_birth.startswith("proc:") else "host:Thu Jan  1 00:00:00 1970#kb=1:000001"
        refused = process_control.terminate_pid_with_escalation(
            proc.pid,
            grace_seconds=0.2,
            expected_birth_token=fake_old_birth,
        )
        assert refused["status"] == "identity_changed"
        assert refused["exited"] is False
        assert refused["escalated"] is False
        assert proc.poll() is None

        # 提供真实出生令牌：精确终止进程树。
        stopped = process_control.terminate_pid_with_escalation(
            proc.pid,
            grace_seconds=0.5,
            expected_birth_token=real_birth,
        )
        assert stopped["status"] in {"terminated", "killed"}
        assert stopped["exited"] is True
        proc.wait(timeout=3.0)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=3.0)


def test_cli_dispatch_background_records_birth_token_via_process_control(tmp_path):
    manager = SubAgentManager(tmp_path / "runs", owner_home_dir=str(tmp_path / "owner"))
    task = manager.create_run(goal="S7-2 birth token record")
    attempt_id = reserve_runner_start(manager, task.id)
    manager.lifecycle.update_background_start(
        task.id,
        process_control.BackgroundStartUpdate(
            "launch-s72",
            "launching",
            replace_launch=True,
            attempt_id=attempt_id,
        ),
    )
    options = SubagentsDispatchOptions(
        mutate_state=True,
        start_runners=True,
        planner=False,
        max_runners=1,
        limit=20,
        reviewer="test",
        note="",
        instruction="",
        max_cards=0,
        probe=True,
        take_over_by="",
        locked_files=[],
        interval=0.0,
        max_cycles=0,
        advance=False,
        force_lock=False,
        watch=False,
        run_ids=[task.id],
        expected_attempt_ids={task.id: attempt_id},
        background_launch_id="launch-s72",
    )
    report = mark_background_launch(
        SimpleNamespace(subagents=manager),
        options,
        BackgroundLaunchUpdate("running"),
    )
    assert report.ok
    record = manager.load(task.id).attributes["background_start"]
    assert record["pid"] == os.getpid()
    expected_birth = process_control.capture_process_birth_token(os.getpid())
    if expected_birth:
        assert record["pid_birth_token"] == expected_birth


# LLM: Fable HB-2：前台准入名额被占时排队的 shell 命令，其自身超时从子进程启动时起算：排队约 1.5 秒后仍拿到完整
#   2 秒运行预算，1 秒的命令正常完成（旧实现只剩约 0.5 秒而报 TOOL_TIMEOUT）。既有调用截止仍封顶运行超时。
# 函数用途: 验证准入排队不再消耗命令自身的运行超时，且运行超时仍受既有调用截止约束。
def test_admission_queue_wait_does_not_consume_the_command_run_timeout(tmp_path, monkeypatch):
    gate = reset_global_subprocess_admission_for_tests(capacity=1)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    tool = shell_module.ShellTool(workspace)
    monkeypatch.setattr(
        shell_module, "_sandbox_exec",
        lambda *_a, **_kw: ([sys.executable, "-c", "import time; time.sleep(1.0); print('done')"], False),
    )
    with capacity_profile.gateway_hosted_scope():
        held = threading.Event()

        def hold_slot_briefly() -> None:
            lease = gate.acquire("owner/blocker", kind="shell", timeout_seconds=1.0)
            held.set()
            time.sleep(1.5)
            gate.release(lease, exit_confirmed=True)

        blocker = _start_context_thread(hold_slot_briefly)
        assert held.wait(timeout=2.0)
        started = time.monotonic()
        output, ok, error_code, _facts = shell_module._run_shell_process_text(
            tool, "sleep-one-second", workspace, 2, None, None, None
        )
        blocker.join(timeout=3.0)
    assert time.monotonic() - started >= 1.4
    assert ok is True and not error_code, output
    assert "done" in output
    assert gate.snapshot()["active"] == 0

    monkeypatch.setenv("MY_AGENT_TOOL_DEADLINE_MARGIN_SECONDS", "0")
    monkeypatch.setenv("MY_AGENT_TOOL_DEADLINE_UNIX", str(time.time() + 3))
    assert 2.0 < shell_module._run_timeout_after_admission(30) <= 3.0
    monkeypatch.setenv("MY_AGENT_TOOL_DEADLINE_UNIX", str(time.time() - 1))
    assert shell_module._run_timeout_after_admission(30) == 0.0
