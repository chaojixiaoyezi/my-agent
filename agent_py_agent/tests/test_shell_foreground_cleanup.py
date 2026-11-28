"""前台父进程结束且输出管道关闭后，仍须回收原独立进程组。"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.tooling import process_registry as registry
from agent_py_agent.agent.tooling import shell


# LLM: 只清理由本测试刚启动并记录出生标识的进程，不能按测试目录或命令扫描宿主。
# 函数用途: 即使修复前断言失败也收回测试子进程，避免失败验证污染真实 Gateway。
def _cleanup_test_child(pid: int, birth: str) -> None:
    if birth and registry.capture_process_birth_token(pid) == birth:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


@pytest.mark.skipif(os.name == "nt", reason="POSIX 独立进程组与未回收组长合同")
@pytest.mark.parametrize("exit_code", [0, 7])
@pytest.mark.parametrize("ignore_term", [False, True])
def test_natural_exit_cleans_child_after_outer_pipes_close(tmp_path, exit_code, ignore_term):
    pidfile = tmp_path / "child.pid"
    ready = tmp_path / "child.ready"
    child_program = (
        "import os, pathlib, signal, time; "
        + ("signal.signal(signal.SIGTERM, signal.SIG_IGN); " if ignore_term else "")
        + f"pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid())); "
        + f"pathlib.Path({str(ready)!r}).touch(); time.sleep(30)"
    )
    parent = tmp_path / "parent.py"
    parent.write_text(
        "import pathlib, subprocess, sys, time\n"
        f"child = subprocess.Popen([sys.executable, '-c', {child_program!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"while not pathlib.Path({str(ready)!r}).exists(): time.sleep(0.01)\n"
        "print('parent-result', flush=True)\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    unrelated = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True,
    )
    proc = subprocess.Popen(
        [sys.executable, str(parent)], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
    )
    child_pid, child_birth = 0, ""
    try:
        deadline = time.monotonic() + 5
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists()
        child_pid = int(pidfile.read_text())
        child_birth = registry.capture_process_birth_token(child_pid)
        assert child_birth

        result = shell._communicate_process(proc, command="parent-with-private-child-pipes", timeout=10)

        assert registry._process_instance_terminated(child_pid, child_birth), "父退出和管道 EOF 不证明原组已清理"
        assert result.returncode == exit_code
        assert result.termination.confirmed is True
        assert result.termination.observed_processes >= 2
        assert "parent-result" in result.stdout
        assert unrelated.poll() is None
    finally:
        _cleanup_test_child(child_pid, child_birth)
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=3)
        unrelated.terminate()
        unrelated.wait(timeout=3)


# 命令已退出、退出码已知，只是后代进程清理没确认：如实返回执行结果，清理未确认作为结构化告警附上，
# 不报成副作用未知（effect_outcome 不是 unknown，工具循环就不会叫停整轮）。
@pytest.mark.parametrize(("exit_code", "expected"), [(0, (True, "", "")), (7, (False, "COMMAND_FAILED", "failed"))])
def test_cleanup_unconfirmed_returns_the_real_result_with_a_warning(tmp_path, monkeypatch, exit_code, expected):
    completed = subprocess.CompletedProcess("generic-command", exit_code, "original-output", "original-error")
    completed.termination = registry.ProcessTerminationReceipt("SIGTERM->SIGKILL", False, exit_code, 2, (123,))
    tool = shell.ShellTool(tmp_path)
    monkeypatch.setattr(tool, "_run_command", lambda *args: completed)

    result = tool.execute({"command": "echo generic-command"})

    assert (result.ok, result.error_code, result.effect_outcome) == expected
    facts = result.result_envelope["process"]
    assert (facts["return_code"], facts["command_succeeded"]) == (exit_code, exit_code == 0)
    assert facts["cleanup_confirmed"] is False
    assert facts["termination"]["confirmed"] is False and tuple(facts["termination"]["unresolved_pids"]) == (123,)
    assert "original-output" in result.output and "original-error" in result.output
    assert "[进程清理未确认]" in result.output and f"退出码 {exit_code}" in result.output


# 9a 复审：身份核对不了时终止入口一个信号都没发，不能说成“清理过、没确认”；要写明没有尝试，并列出有上限的进程号。
@pytest.mark.parametrize("method", ["identity_unavailable", "identity_changed"])
def test_cleanup_not_attempted_says_so_and_lists_bounded_pids(tmp_path, monkeypatch, method):
    completed = subprocess.CompletedProcess("generic-command", 0, "original-output", "")
    pids = tuple(range(4001, 4001 + shell._CLEANUP_WARNING_PID_LIMIT_COUNT + 3))
    completed.termination = registry.ProcessTerminationReceipt(method, False, None, 0, pids)
    tool = shell.ShellTool(tmp_path)
    monkeypatch.setattr(tool, "_run_command", lambda *args: completed)

    result = tool.execute({"command": "echo generic-command"})

    assert (result.ok, result.effect_outcome) == (True, "")
    assert "[进程清理未尝试]" in result.output and "没有尝试结束" in result.output
    assert "[进程清理未确认]" not in result.output
    shown = pids[:shell._CLEANUP_WARNING_PID_LIMIT_COUNT]
    assert "、".join(str(pid) for pid in shown) + "等" in result.output
    assert str(pids[shell._CLEANUP_WARNING_PID_LIMIT_COUNT]) not in result.output
    assert result.result_envelope["process"]["cleanup_confirmed"] is False


def test_cleanup_not_attempted_without_pids_lists_nothing(tmp_path, monkeypatch):
    completed = subprocess.CompletedProcess("generic-command", 0, "original-output", "")
    completed.termination = registry.ProcessTerminationReceipt("identity_unavailable", False, None, 0, ())
    tool = shell.ShellTool(tmp_path)
    monkeypatch.setattr(tool, "_run_command", lambda *args: completed)

    result = tool.execute({"command": "echo generic-command"})

    assert "[进程清理未尝试]" in result.output and "相关进程号" not in result.output


def test_confirmed_cleanup_adds_no_warning(tmp_path, monkeypatch):
    completed = subprocess.CompletedProcess("generic-command", 0, "original-output", "")
    completed.termination = registry.ProcessTerminationReceipt("already_gone", True, 0, 1)
    tool = shell.ShellTool(tmp_path)
    monkeypatch.setattr(tool, "_run_command", lambda *args: completed)

    result = tool.execute({"command": "echo generic-command"})

    assert result.ok is True and "cleanup_confirmed" not in result.result_envelope["process"]
    assert "[进程清理未确认]" not in result.output


# 函数用途: 把进程树清理的核对结果固定成"未确认"，模拟高负载下清理确认超时；不发任何信号。
def _unconfirmed_cleanup(monkeypatch):
    receipt = registry.ProcessTerminationReceipt("SIGTERM->SIGKILL", False, None, 2, (424242,))
    monkeypatch.setattr(registry, "terminate_process_tree", lambda *args, **kwargs: receipt)


# 真实子进程跑完、退出码已知，只有清理确认这一步被固定成未确认（2026-09-29 高负载下的前台 pytest 就是这样被报成未知的）。
@pytest.mark.skipif(os.name == "nt", reason="POSIX 前台进程树清理")
@pytest.mark.parametrize(("command", "expected"), [("echo real-output", (True, "")), ("echo real-output; exit 7", (False, "COMMAND_FAILED"))])
def test_real_foreground_command_with_unconfirmed_cleanup_is_not_unknown(tmp_path, monkeypatch, command, expected):
    _unconfirmed_cleanup(monkeypatch)
    result = shell.ShellTool(tmp_path).execute({"command": command, "working_dir": str(tmp_path)})
    assert (result.ok, result.error_code) == expected
    assert result.effect_outcome != "unknown"
    assert "real-output" in result.output
    assert result.result_envelope["process"]["cleanup_confirmed"] is False


# 经工具操作账本走一遍：记录按真实结果结算，不进 unknown，也没有 unknown_reason。
@pytest.mark.skipif(os.name == "nt", reason="POSIX 前台进程树清理")
@pytest.mark.parametrize(("command", "status"), [("echo ledger-output", "succeeded"), ("exit 7", "failed")])
def test_ledger_settles_the_real_result_when_only_cleanup_is_unconfirmed(tmp_path, monkeypatch, command, status):
    from agent_py_agent.agent.local_storage import LocalStore
    from agent_py_agent.tests.test_tool_operation_idempotency import (
        _CallSpec,
        _CountingTool,
        _execute,
        _registry,
    )

    _unconfirmed_cleanup(monkeypatch)
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    tools = _registry(tmp_path, store, _CountingTool())  # 注册表自带的 run_command 就是生产 ShellTool
    call = _CallSpec(tool_name="run_command", arguments={"command": command}, run_id="run-1", call_id="call-1")
    result = _execute(tools, call)
    record = store.get_tool_operation(owner_id="owner-a", run_id="run-1", operation_id=call.operation_id)
    assert result.effect_outcome != "unknown" and result.error_code != "TOOL_OPERATION_OUTCOME_UNKNOWN"
    assert (record.status, record.unknown_reason) == (status, "")


def test_foreground_exit_freezes_cleanup_before_reaping(monkeypatch):
    proc = Mock(pid=12345, returncode=None)
    proc.poll.return_value = 7
    monkeypatch.setattr(registry, "_IS_WINDOWS", False)
    monkeypatch.setattr(registry, "_process_instance_terminated", lambda *args: True)

    def terminate(pid, handle, *, expected_birth_token):
        proc.poll.assert_not_called()
        assert (pid, handle, expected_birth_token) == (12345, proc, "launch-birth")
        return registry.ProcessTerminationReceipt("SIGTERM", True, 7, 2)

    monkeypatch.setattr(registry, "terminate_process_tree", terminate)
    code, receipt = registry.finish_foreground_process(proc, expected_birth_token="launch-birth")
    assert code == 7 and receipt.confirmed is True


@pytest.mark.parametrize("launch_birth,current_birth", [("", "live-birth"), ("launch-birth", "reused-pid")])
def test_foreground_unknown_identity_never_signals(monkeypatch, launch_birth, current_birth):
    proc = Mock(pid=12345, returncode=None)
    proc.poll.return_value = 0
    monkeypatch.setattr(registry, "_IS_WINDOWS", False)
    monkeypatch.setattr(registry, "_process_instance_terminated", lambda *args: True)
    monkeypatch.setattr(registry, "_process_tree_snapshot", lambda pid: ({pid: current_birth}, True))
    signal_tree = Mock()
    monkeypatch.setattr(registry, "_signal_process_snapshot", signal_tree)

    code, receipt = registry.finish_foreground_process(proc, expected_birth_token=launch_birth)

    assert code == 0 and receipt.confirmed is False
    signal_tree.assert_not_called()


@pytest.mark.parametrize("exit_code", [None, 0, 7])
def test_missing_launch_birth_preserves_parent_status_but_never_confirms_cleanup(monkeypatch, exit_code):
    proc = Mock(pid=12345, returncode=None)
    proc.poll.return_value = exit_code
    monkeypatch.setattr(registry, "_IS_WINDOWS", False)
    monkeypatch.setattr(registry, "_process_instance_terminated", lambda *args: False)
    snapshot = Mock()
    signal_tree = Mock()
    monkeypatch.setattr(registry, "_fresh_process_tree_snapshot", snapshot)
    monkeypatch.setattr(registry, "_signal_process_snapshot", signal_tree)

    code, receipt = registry.finish_foreground_process(proc, expected_birth_token="")

    assert code == exit_code
    assert receipt.method == "identity_unavailable" and receipt.confirmed is False
    assert receipt.unresolved_pids == (proc.pid,)
    snapshot.assert_not_called()
    signal_tree.assert_not_called()


def test_closed_output_is_not_a_process_exit(monkeypatch):
    proc = Mock(pid=12345, returncode=None)
    monkeypatch.setattr(registry, "_IS_WINDOWS", False)
    monkeypatch.setattr(registry, "_process_instance_terminated", lambda *args: False)
    terminate = Mock()
    monkeypatch.setattr(registry, "terminate_process_tree", terminate)

    assert registry.finish_foreground_process(proc, expected_birth_token="launch-birth") == (None, None)
    terminate.assert_not_called()
    proc.poll.assert_not_called()


def test_linux_zombie_observation_keeps_parent_for_cleanup(monkeypatch):
    proc = Mock(pid=12345, returncode=None)
    proc.poll.return_value = 0
    monkeypatch.setattr(registry, "_IS_WINDOWS", False)
    monkeypatch.setattr(registry.Path, "is_dir", lambda self: True)
    monkeypatch.setattr(registry.Path, "read_text", lambda *args, **kwargs: "12345 (worker process) Z 1 12345")
    monkeypatch.setattr(registry.os, "kill", lambda *args: None)
    receipt = registry.ProcessTerminationReceipt("SIGTERM", True, 0, 2)
    terminate = Mock(return_value=receipt)
    monkeypatch.setattr(registry, "terminate_process_tree", terminate)

    assert registry.finish_foreground_process(proc, expected_birth_token="proc:111") == (0, receipt)
    terminate.assert_called_once_with(12345, proc, expected_birth_token="proc:111")


# LLM: 真实关闭管道的父进程继续存活，按Q1的新退避合同检查频率上界和各次最短间隔，不将EOF等同于退出。
# 函数用途: 确认2ms起步、50ms封顶仍有界且最终保留父进程结果及回收证明。
@pytest.mark.skipif(os.name == "nt", reason="POSIX 关闭输出后继续运行的前台进程")
def test_closed_pipes_live_parent_has_bounded_exit_probes(monkeypatch):
    original = shell.finish_foreground_process
    probes = []

    # LLM: 只观察真实退出探测，不替换回收逻辑或发送额外信号。
    # 函数用途: 留下本次退出探测的单调时间点。
    def observe(proc, *, expected_birth_token):
        probes.append(time.monotonic())
        return original(proc, expected_birth_token=expected_birth_token)

    monkeypatch.setattr(shell, "finish_foreground_process", observe)
    proc = subprocess.Popen(
        [sys.executable, "-c", "import os,time; os.close(1); os.close(2); time.sleep(0.4)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        result = shell._communicate_process(proc, command="live-parent-after-output-close", timeout=5)
        assert result.returncode == 0
        assert result.termination.confirmed is True
        assert len(probes) <= 16
        assert all(later - earlier >= min(.002 * 2 ** index, .05)
                   for index, (earlier, later) in enumerate(zip(probes, probes[1:])))
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=3)


@pytest.mark.parametrize("confirmed", [True, False])
def test_cancelled_shell_retains_physical_receipt_without_claiming_business_result(tmp_path, monkeypatch, confirmed):
    receipt = registry.ProcessTerminationReceipt("SIGTERM", confirmed, -15, 2, () if confirmed else (4101,))
    tool = shell.ShellTool(tmp_path)

    def cancelled(*args):
        raise shell.CommandInterruptedError("generic", termination=receipt, pid=4100, birth_token="original-birth")

    monkeypatch.setattr(tool, "_run_command", cancelled)
    result = tool.execute({"command": "generic"})
    process = result.result_envelope["process"]
    assert not result.ok and result.error_code == "CANCELLED"
    assert process["cleanup_confirmed"] is confirmed
    assert process["termination"] == shell.asdict(receipt)
    assert (process["pid"], process["birth_token"]) == (4100, "original-birth")
    assert result.effect_outcome != "committed"
    if not confirmed:
        assert "退出尚未确认" in result.output and "禁止原样重跑" in result.output


@pytest.mark.skipif(os.name == "nt", reason="POSIX 原生父子进程组取消；Windows不推导confirmed")
def test_native_cancel_carries_original_parent_and_descendant_exit_receipt(tmp_path):
    import threading

    from agent_py_agent.agent.concurrency.interrupt import interrupt_by_name, register_interruptible

    ready = tmp_path / "native-ready"
    child_pidfile = tmp_path / "native-child"
    parent = tmp_path / "native-parent.py"
    parent.write_text("import subprocess,sys,pathlib,time\n"
                      "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'])\n"
                      f"pathlib.Path({str(child_pidfile)!r}).write_text(str(p.pid))\n"
                      f"pathlib.Path({str(ready)!r}).touch()\n"
                      "time.sleep(30)\n")
    proc = subprocess.Popen([sys.executable, str(parent)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, start_new_session=True)
    original_birth = registry.capture_process_birth_token(proc.pid)
    caught, started = [], threading.Event()

    def wait():
        with register_interruptible("native-cancel-receipt"):
            started.set()
            try:
                shell._communicate_process(proc, command="native-parent", timeout=20)
            except shell.CommandInterruptedError as error:
                caught.append(error)

    worker = threading.Thread(target=wait)
    child_pid, child_birth = 0, ""
    try:
        worker.start()
        assert started.wait(3)
        deadline = time.monotonic() + 5
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert ready.exists()
        child_pid = int(child_pidfile.read_text())
        child_birth = registry.capture_process_birth_token(child_pid)
        assert interrupt_by_name("native-cancel-receipt")
        worker.join(10)
        assert not worker.is_alive() and len(caught) == 1
        error = caught[0]
        assert (error.pid, error.birth_token) == (proc.pid, original_birth)
        assert error.termination.confirmed is True
        assert error.termination.observed_processes >= 2
        assert not error.termination.unresolved_pids
        assert registry._process_instance_terminated(child_pid, child_birth)
    finally:
        if proc.poll() is None:
            shell._kill_process_group(proc, original_birth)
        proc.wait(timeout=3)
        worker.join(3)
        _cleanup_test_child(child_pid, child_birth)


def test_cancel_without_original_cleanup_receipt_is_explicitly_unconfirmed(tmp_path, monkeypatch):
    tool = shell.ShellTool(tmp_path)

    def cancelled(*args):
        raise shell.CommandInterruptedError("custom-executor")

    monkeypatch.setattr(tool, "_run_command", cancelled)
    result = tool.execute({"command": "generic"})
    assert result.result_envelope["process"] == {"status": "cancelled", "cleanup_confirmed": False}
    assert "退出尚未确认" in result.output
    assert "termination" not in result.result_envelope["process"]


@pytest.mark.parametrize('confirmed', [False, True])
def test_callback_and_waiter_keep_first_tree_receipt_without_second_cleanup(monkeypatch, confirmed):
    from contextlib import contextmanager

    receipt = registry.ProcessTerminationReceipt('SIGTERM', confirmed, -15, 3, () if confirmed else (4201,))
    proc = Mock(pid=4200)
    capture = Mock()
    kill = Mock(return_value=receipt)
    monkeypatch.setattr(shell, 'capture_process_birth_token', lambda _: 'original-birth')
    start_capture = Mock(return_value=capture)
    monkeypatch.setattr(shell, '_start_foreground_capture', start_capture)
    monkeypatch.setattr(shell, '_kill_process_group', kill)
    monkeypatch.setattr(shell, 'is_interrupted', lambda: True)

    @contextmanager
    def cancellation(callback):
        callback()  # 精确制造回调先清理、等待者后观察取消的交错。
        yield

    monkeypatch.setattr(shell, 'register_cancellation_callback', cancellation)
    with pytest.raises(shell.CommandInterruptedError) as error:
        shell._communicate_process(proc, command='native-command', timeout=10)
    start_capture.assert_called_once_with(proc, 'original-birth', host_output_redaction=None)
    kill.assert_called_once_with(proc, 'original-birth')
    assert error.value.termination is receipt
    assert error.value.termination.confirmed is confirmed
    assert error.value.termination.observed_processes == 3
