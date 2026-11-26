"""T7-03：携卡沙箱、脚本执行器与受控命令三条前台启动路径同样受前台子进程准入约束。

名额占满时排队、不启动；排队耗尽期限按未启动上报；排队中取消不启动；放行后照常执行并归还名额。
"""
from __future__ import annotations

import contextlib
import contextvars
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.attempt import sandbox as sandbox_mod
from agent_py_agent.agent.attempt.process_run import SandboxProcessOptions
from agent_py_agent.agent.common import capacity_profile
from agent_py_agent.agent.common.cancellation import (
    CancellationToken,
    ToolCancelled,
    bind_cancellation_token,
)
from agent_py_agent.agent.common.subprocess_admission import (
    reset_global_subprocess_admission_for_tests,
)
from agent_py_agent.agent.subagents import shell_gateway_execution as gateway_exec
from agent_py_agent.agent.subagents.shell_gateway import ShellGatewayRequest, plan_shell_command
from agent_py_agent.agent.workflows import script_runner

_OK = [sys.executable, "-c", "print('ok')"]


# 类用途: 在独立线程里跑被测调用（带当前上下文），记下返回值或异常；占名额的线程与它不同，不会被当成嵌套。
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


# 函数用途: 等到闸门上出现一个排队者。
def _wait_for_waiter(gate) -> None:
    deadline = time.monotonic() + 10.0
    while gate.snapshot()["waiting"] == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert gate.snapshot()["waiting"] == 1


# 函数用途: Gateway 托管、容量为 1 且名额已被别的 owner 占住的闸门；返回 (闸门, 归还占位名额)。
@pytest.fixture
def held_gate():
    gate = reset_global_subprocess_admission_for_tests(capacity=1)
    released: list[bool] = []
    try:
        with capacity_profile.gateway_hosted_scope():
            holder = gate.acquire("owner/blocker", kind="shell", timeout_seconds=1.0)

            # 函数用途: 归还占位名额（只归还一次）。
            def release() -> None:
                if not released:
                    released.append(True)
                    gate.release(holder, exit_confirmed=True)

            try:
                yield gate, release
            finally:
                release()
    finally:
        reset_global_subprocess_admission_for_tests()


# 函数用途: 记录每次领名额时用的 owner 键，其余照原闸门领名额。
def _record_owner_keys(gate, monkeypatch) -> list[str]:
    owners: list[str] = []
    real_slot = gate.slot

    # 函数用途: 记下 owner 键后照常领名额。
    @contextlib.contextmanager
    def slot(*args, **options):
        owners.append(options.get("owner_key", args[0] if args else None))
        with real_slot(*args, **options) as lease:
            yield lease

    monkeypatch.setattr(gate, "slot", slot)
    return owners


# 函数用途: 一份可读的凭据文件描述符，供携卡沙箱传给子进程。
@pytest.fixture
def cred_file(tmp_path):
    path = tmp_path / "cred.env"
    path.write_text("TOKEN=synthetic-t703\n", encoding="utf-8")
    fd = os.open(path, os.O_RDONLY)
    try:
        yield SimpleNamespace(read_fd=fd, env_path=f"/dev/fd/{fd}", rewind=lambda: os.lseek(fd, 0, os.SEEK_SET))
    finally:
        os.close(fd)


# 函数用途: 记下携卡沙箱每次真正走到启动的次数（启动前一步就是采用预建 Landlock 规则）。
@pytest.fixture
def spawned(monkeypatch) -> list[list[str]]:
    calls: list[list[str]] = []

    # 函数用途: 记下这次启动并原样交回 argv，不带额外描述符。
    def adopt(argv):
        calls.append(list(argv))
        return list(argv), ()

    monkeypatch.setattr(sandbox_mod, "adopt_prebuilt_landlock_ruleset", adopt)
    return calls


# 函数用途: 携卡沙箱在名额占满时排队不启动；名额归还后照常启动、成功并归还名额。
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pass_fds credential file")
def test_credentialed_sandbox_waits_for_a_slot_before_spawning(tmp_path, held_gate, cred_file, spawned):
    gate, release = held_gate
    options = SandboxProcessOptions(30.0, 2.0, True, tmp_path)
    worker = _Worker(lambda: sandbox_mod._run_credentialed_sandbox_process(_OK, options, cred_file)).start()
    _wait_for_waiter(gate)
    assert spawned == []
    release()
    worker.join()
    assert worker.error is None
    assert worker.result.returncode == 0
    assert spawned == [_OK]
    assert gate.snapshot()["active"] == 0


# 函数用途: 携卡沙箱排队耗尽期限时不启动，交回与原超时一致的 143 结果。
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pass_fds credential file")
def test_credentialed_sandbox_admission_timeout_returns_143_without_spawning(tmp_path, held_gate, cred_file, spawned):
    options = SandboxProcessOptions(0.3, 2.0, True, tmp_path)
    worker = _Worker(lambda: sandbox_mod._run_credentialed_sandbox_process(_OK, options, cred_file)).start()
    worker.join()
    assert worker.error is None
    assert worker.result.returncode == 143
    assert "subprocess admission" in worker.result.stderr
    assert spawned == []


# 函数用途: 脚本进程在名额占满时排队、未标记已启动；放行后照常运行并归还名额。
def test_script_waits_for_a_slot_before_starting(tmp_path, held_gate):
    gate, release = held_gate
    capture = {"admission_owner": "owner/script"}
    worker = _Worker(lambda: script_runner._execute(
        [sys.executable, "-c", "print(1)"], str(tmp_path), dict(os.environ), "{}", 30, capture)).start()
    _wait_for_waiter(gate)
    assert "started" not in capture
    release()
    worker.join()
    assert worker.error is None
    exit_code, stdout, _stderr, error, cleanup = worker.result
    assert (exit_code, stdout.strip(), error, cleanup) == (0, "1", "", {})
    assert capture["started"] is True
    assert gate.snapshot()["active"] == 0


# 函数用途: 排队时间计入脚本期限：排队 1.5 秒后只剩约 1.5 秒，跑 2.2 秒的脚本按超时收尾（不再给满 3 秒）。
def test_script_queue_time_counts_against_its_budget(tmp_path, held_gate):
    gate, release = held_gate
    capture: dict = {}
    worker = _Worker(lambda: script_runner._execute(
        [sys.executable, "-c", "import time; time.sleep(2.2)"], str(tmp_path), dict(os.environ), "{}", 3.0, capture)).start()
    _wait_for_waiter(gate)
    time.sleep(1.5)
    release()
    worker.join()
    assert worker.error is None
    assert worker.result[3] == "SCRIPT_TIMEOUT"
    assert capture["started"] is True


# 函数用途: 建一个只输出空结果的已登记脚本，返回不开内核沙箱的执行器。
def _script(tmp_path) -> script_runner.ScriptRunner:
    ScriptStore(tmp_path).save_script(AssetDescriptor("sample", "script", "准入"), 'print("{}")')
    return script_runner.ScriptRunner(tmp_path, use_sandbox=False)


# 函数用途: 脚本排队耗尽期限：进程未启动，按未启动的 SCRIPT_TIMEOUT 上报；准入按 owner 根计份额。
def test_script_admission_timeout_is_reported_not_started(tmp_path, held_gate, monkeypatch):
    gate, _release = held_gate
    runner = _script(tmp_path)
    owners = _record_owner_keys(gate, monkeypatch)
    worker = _Worker(lambda: runner.run_script("sample", timeout_seconds=0.3, record_summary=False)).start()
    worker.join()
    assert worker.error is None
    result = worker.result
    assert (result.ok, result.error_code, result.exit_code, result.effect_outcome) == (
        False, "SCRIPT_TIMEOUT", None, "not_started")
    assert owners == [str(runner.owner_scope_root or runner.owner_home)]


# 函数用途: 脚本排队中被取消：抛共用取消异常，回执记未启动。
def test_script_cancelled_while_queued_never_starts(tmp_path, held_gate):
    gate, _release = held_gate
    runner = _script(tmp_path)
    token = CancellationToken()

    # 函数用途: 绑定取消令牌后运行脚本。
    def run():
        with bind_cancellation_token(token):
            return runner.run_script("sample", timeout_seconds=30, record_summary=False)

    worker = _Worker(run).start()
    _wait_for_waiter(gate)
    token.cancel("t703")
    worker.join()
    assert isinstance(worker.error, ToolCancelled)
    result = worker.error.script_result
    assert (result.error_code, result.exit_code, result.effect_outcome) == ("CANCELLED", None, "not_started")


# 函数用途: 构造一条获批的受控命令请求。
def _controlled_request(tmp_path, *, timeout_seconds: int = 30) -> ShellGatewayRequest:
    return ShellGatewayRequest(
        command=list(_OK),
        workspace_root=tmp_path,
        command_allowlist=[sys.executable],
        output_budget={"timeout_seconds": timeout_seconds},
    )


# 函数用途: 受控命令在名额占满时排队；放行后照常执行并归还名额，准入按工作区根计份额。
def test_controlled_exec_waits_for_a_slot_before_starting(tmp_path, held_gate, monkeypatch):
    gate, release = held_gate
    owners = _record_owner_keys(gate, monkeypatch)
    request = _controlled_request(tmp_path)
    worker = _Worker(lambda: gateway_exec.execute_shell_command(request)).start()
    _wait_for_waiter(gate)
    release()
    worker.join()
    assert worker.error is None
    result = worker.result
    assert (result.executed, result.exit_code, result.error_type) == (True, 0, "")
    assert owners == [str(plan_shell_command(request).audit["workspace_root"])]
    assert gate.snapshot()["active"] == 0


# 函数用途: 受控命令排队耗尽期限：命令未执行，记为准入超时异常（调用方据此报未启动）。
def test_controlled_exec_admission_timeout_is_not_started(tmp_path, held_gate):
    worker = _Worker(lambda: gateway_exec.execute_shell_command(_controlled_request(tmp_path, timeout_seconds=1))).start()
    worker.join()
    assert worker.error is None
    result = worker.result
    assert (result.executed, result.exit_code, result.timed_out, result.error_type) == (
        False, None, False, "SubprocessAdmissionTimeout")


# 函数用途: 受控命令排队中被取消：命令未执行，交回未启动的取消结果。
def test_controlled_exec_cancelled_while_queued_never_starts(tmp_path, held_gate):
    gate, _release = held_gate
    token = CancellationToken()

    # 函数用途: 绑定取消令牌后执行受控命令。
    def run():
        with bind_cancellation_token(token):
            return gateway_exec.execute_shell_command(_controlled_request(tmp_path))

    worker = _Worker(run).start()
    _wait_for_waiter(gate)
    token.cancel("t703")
    worker.join()
    assert worker.error is None
    result = worker.result
    assert (result.executed, result.cancelled, result.exit_code) == (False, True, None)
