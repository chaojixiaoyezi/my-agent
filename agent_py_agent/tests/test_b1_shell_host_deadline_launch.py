# LLM: Q09 回归：只替换沙箱装配、启动器与执行器为计数替身，不运行任何真实命令；显式宿主截止
#   （MY_AGENT_TOOL_DEADLINE_UNIX，余量 0）在装配或凭据复核期间到期。active / nested / unhosted 三种准入租约、注入式执行器、
#   凭据复核与 Windows 路径（只对 shell 模块看到的 os/subprocess 打替身）都必须零启动并按既有准入超时（未启动）上报；
#   截止仍有余量时各启动一次，无外部截止的 CLI 语义不变。
# 模块用途: 验证已到期的显式宿主截止在每个前台启动边界、任何租约状态下都拒绝派发。
from __future__ import annotations

import os
import subprocess
import time
from contextlib import ExitStack
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import capacity_profile
from agent_py_agent.agent.common.subprocess_admission import (
    reset_global_subprocess_admission_for_tests,
)
from agent_py_agent.agent.tooling import shell as shell_module

_DEADLINE_ENV = "MY_AGENT_TOOL_DEADLINE_UNIX"


# 函数用途: 每个用例前后重置托管作用域与全局子进程准入闸门，并把截止余量设为 0。
@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    capacity_profile.reset_gateway_hosted_for_tests()
    reset_global_subprocess_admission_for_tests()
    monkeypatch.setenv("MY_AGENT_TOOL_DEADLINE_MARGIN_SECONDS", "0")
    monkeypatch.delenv(_DEADLINE_ENV, raising=False)
    try:
        yield
    finally:
        capacity_profile.reset_gateway_hosted_for_tests()
        reset_global_subprocess_admission_for_tests()


# 函数用途: 在装配阶段把显式宿主截止推到过去（expire=True）或留出余量，模拟截止在入口之后、启动之前到期。
def _set_deadline(monkeypatch, *, expire: bool) -> None:
    monkeypatch.setenv(_DEADLINE_ENV, str(time.time() - 1 if expire else time.time() + 120))


# 函数用途: 安装 POSIX 前台路径的计数启动器；装配时按 expire 设置截止，返回启动计数。
def _install_posix_launcher(monkeypatch, *, expire: bool):
    launches = {"count": 0, "timeouts": []}

    def sandbox_exec(*_args, **_kwargs):
        _set_deadline(monkeypatch, expire=expire)
        return ["/bin/echo", "never"], False

    def start(*_args, **_kwargs):
        launches["count"] += 1
        return SimpleNamespace(pid=99999, poll=lambda: 0)

    def communicate(_proc, **kwargs):
        launches["timeouts"].append(kwargs.get("timeout"))
        return subprocess.CompletedProcess("cmd", 0, "ok\n", "")

    monkeypatch.setattr(shell_module, "_sandbox_exec", sandbox_exec)
    monkeypatch.setattr(shell_module, "_start_attempt_shell_process", start)
    monkeypatch.setattr(shell_module, "_communicate_process", communicate)
    return launches


# 函数用途: 计数的注入式执行器替身。
class _CountingExecutor:
    def __init__(self):
        self.requests = []

    def run(self, request):
        self.requests.append(request)
        return subprocess.CompletedProcess("cmd", 0, "ok\n", "")


# 函数用途: 按租约状态进入对应作用域：active=托管且本线程无名额；nested=托管且本线程已持名额；unhosted=非托管。
#   返回 nested 时外层持有的租约，其余返回 None。
def _enter_lease_state(stack: ExitStack, gate, state: str):
    if state == "unhosted":
        return None
    stack.enter_context(capacity_profile.gateway_hosted_scope())
    if state != "nested":
        return None
    outer = gate.acquire("owner/outer", kind="shell", timeout_seconds=1.0)
    assert outer.state == "active"
    stack.callback(gate.release, outer, exit_confirmed=True)
    return outer


# 函数用途: 内层（nested）启动被拒后，外层名额仍由外层持有，没有被内层的拒绝路径释放。
def _assert_outer_lease_kept(gate, outer) -> None:
    if outer is not None:
        assert outer.state == "active"
        assert gate.snapshot()["active"] == 1


# 函数用途: 断言结果层按既有准入超时、未启动上报。
def _assert_not_started(result) -> None:
    _output, ok, error_code, facts = result
    assert ok is False
    assert error_code == "TOOL_TIMEOUT"
    assert facts["status"] == "not_started" and facts["reason"] == "admission_timeout"


@pytest.mark.parametrize("state", ["active", "nested", "unhosted"])
def test_expired_host_deadline_refuses_posix_launch_for_every_lease_state(tmp_path, monkeypatch, state):
    gate = reset_global_subprocess_admission_for_tests(capacity=2)
    tool = shell_module.ShellTool(tmp_path)
    launches = _install_posix_launcher(monkeypatch, expire=True)
    with ExitStack() as stack:
        outer = _enter_lease_state(stack, gate, state)
        result = shell_module._run_shell_process_text(tool, "echo never", tmp_path, 30, None, None, None)
        _assert_outer_lease_kept(gate, outer)
    _assert_not_started(result)
    assert launches["count"] == 0
    assert gate.snapshot()["active"] == 0 and gate.snapshot()["unconfirmed"] == 0


@pytest.mark.parametrize("state", ["active", "nested", "unhosted"])
def test_host_deadline_with_time_left_launches_once_for_every_lease_state(tmp_path, monkeypatch, state):
    gate = reset_global_subprocess_admission_for_tests(capacity=2)
    tool = shell_module.ShellTool(tmp_path)
    launches = _install_posix_launcher(monkeypatch, expire=False)
    with ExitStack() as stack:
        _enter_lease_state(stack, gate, state)
        output, ok, error_code, _facts = shell_module._run_shell_process_text(
            tool, "echo ok", tmp_path, 30, None, None, None)
    assert ok is True and not error_code, output
    assert launches["count"] == 1
    assert 0 < launches["timeouts"][0] <= 30
    assert gate.snapshot()["active"] == 0


# 函数用途: 无外部截止（未设置或为 0）时照常启动，运行预算仍是命令自身超时。
@pytest.mark.parametrize("value", [None, "0"])
def test_absent_or_zero_host_deadline_keeps_cli_launch_semantics(tmp_path, monkeypatch, value):
    tool = shell_module.ShellTool(tmp_path)
    launches = _install_posix_launcher(monkeypatch, expire=False)
    monkeypatch.setattr(shell_module, "_sandbox_exec", lambda *_a, **_kw: (["/bin/echo", "ok"], False))
    if value is not None:
        monkeypatch.setenv(_DEADLINE_ENV, value)
    _output, ok, _code, _facts = shell_module._run_shell_process_text(tool, "echo ok", tmp_path, 30, None, None, None)
    assert ok is True
    assert launches["count"] == 1 and launches["timeouts"] == [30]


# LLM: 预算本身为 0 的直接调用（旧零值设置）保持原样：前台拒绝只在预算为正时生效，截止已过也照旧交给启动器。
# 函数用途: 钉住拒绝条件仍要求本次命令预算为正。
@pytest.mark.parametrize("state", ["active", "unhosted"])
def test_zero_budget_launch_keeps_legacy_semantics_under_expired_deadline(tmp_path, monkeypatch, state):
    gate = reset_global_subprocess_admission_for_tests(capacity=2)
    tool = shell_module.ShellTool(tmp_path)
    launches = _install_posix_launcher(monkeypatch, expire=True)
    with ExitStack() as stack:
        _enter_lease_state(stack, gate, state)
        shell_module._run_shell_process_text(tool, "echo zero", tmp_path, 0, None, None, None)
    assert launches["count"] == 1 and launches["timeouts"] == [0.0]
    assert gate.snapshot()["active"] == 0


@pytest.mark.parametrize("expire", [True, False])
def test_injected_executor_checks_host_deadline_before_dispatch(tmp_path, monkeypatch, expire):
    executor = _CountingExecutor()
    tool = shell_module.ShellTool(tmp_path, executor=executor)
    _install_posix_launcher(monkeypatch, expire=expire)
    result = shell_module._run_shell_process_text(tool, "echo exec", tmp_path, 30, None, None, None)
    if expire:
        _assert_not_started(result)
        assert executor.requests == []
    else:
        assert result[1] is True
        assert len(executor.requests) == 1


# LLM: 凭据复核本身耗时，截止在复核期间到期：截止检查必须在复核之后、紧贴启动，active 租约同样零启动。
@pytest.mark.parametrize("state", ["active", "nested", "unhosted"])
def test_host_deadline_is_checked_after_credential_recheck(tmp_path, monkeypatch, state):
    gate = reset_global_subprocess_admission_for_tests(capacity=2)
    tool = shell_module.ShellTool(tmp_path)
    launches = _install_posix_launcher(monkeypatch, expire=False)
    tool._credential_runtime = SimpleNamespace(cred_file=SimpleNamespace(rewind=lambda: None))
    rechecks = []

    def recheck(runtime):
        rechecks.append(runtime)
        _set_deadline(monkeypatch, expire=True)

    monkeypatch.setattr(shell_module, "_recheck_credential_before_launch", recheck)
    with ExitStack() as stack:
        outer = _enter_lease_state(stack, gate, state)
        result = shell_module._run_shell_process_text(tool, "echo cred", tmp_path, 30, None, None, None)
        _assert_outer_lease_kept(gate, outer)
    _assert_not_started(result)
    assert len(rechecks) == 1 and launches["count"] == 0
    assert gate.snapshot()["active"] == 0 and gate.snapshot()["unconfirmed"] == 0


# 函数用途: 只让 shell 模块看到 Windows 的 os.name，其余 os 属性透传。
class _WindowsOs:
    name = "nt"

    def __getattr__(self, attr):
        return getattr(os, attr)


# 函数用途: 只替换 shell 模块看到的 subprocess.Popen 为计数替身，其余属性透传。
class _CountingSubprocess:
    def __init__(self):
        self.count = 0

    def __getattr__(self, attr):
        return getattr(subprocess, attr)

    def Popen(self, *_args, **_kwargs):  # noqa: N802 - mirrors subprocess.Popen
        self.count += 1
        return SimpleNamespace(pid=99998, poll=lambda: 0)


@pytest.mark.parametrize("expire", [True, False])
@pytest.mark.parametrize("state", ["active", "nested", "unhosted", "executor"])
def test_windows_foreground_paths_check_host_deadline_before_dispatch(tmp_path, monkeypatch, state, expire):
    gate = reset_global_subprocess_admission_for_tests(capacity=2)
    executor = _CountingExecutor()
    tool = shell_module.ShellTool(tmp_path, executor=executor if state == "executor" else None)
    fake_subprocess = _CountingSubprocess()
    monkeypatch.setattr(shell_module, "os", _WindowsOs())
    monkeypatch.setattr(shell_module, "subprocess", fake_subprocess)
    monkeypatch.setattr(shell_module, "_communicate_process",
                        lambda _proc, **_kw: subprocess.CompletedProcess("cmd", 0, "ok\n", ""))
    _set_deadline(monkeypatch, expire=expire)
    with ExitStack() as stack:
        outer = _enter_lease_state(stack, gate, "unhosted" if state == "executor" else state)
        result = shell_module._run_shell_process_text(tool, "echo win", tmp_path, 30, None, None, None)
        _assert_outer_lease_kept(gate, outer)
    launched = fake_subprocess.count + len(executor.requests)
    if expire:
        _assert_not_started(result)
        assert launched == 0
    else:
        assert result[1] is True, result
        assert launched == 1
    assert gate.snapshot()["active"] == 0 and gate.snapshot()["unconfirmed"] == 0
