"""覆盖 PTY 身份查询中断后的关闭重试和 owner／全局容量释放。"""

import errno
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.tooling import pty_process_lifecycle as lifecycle
from agent_py_agent.agent.tooling import pty_sessions as pty


@pytest.mark.skipif(os.name != "posix", reason="stdlib PTY requires POSIX")
@pytest.mark.parametrize("owner_id", ["local/main", "providers/feishu/users/ou_wave_p"])
def test_close_retries_transient_identity_observation_and_releases_capacity(tmp_path, monkeypatch, owner_id):
    owner_home = tmp_path / owner_id
    owner_home.mkdir(parents=True)
    run_scope = {"owner_id": owner_id, "session_id": "thread", "run_id": "run", "attempt_id": "attempt"}
    registry = pty.PtySessionRegistry(max_sessions=1, max_sessions_per_owner=1)
    command = f"exec {shlex.quote(sys.executable)} -c 'import sys; sys.stdin.read()'"
    monkeypatch.setattr(pty, "_sandbox_exec", lambda command, *_args, **_kwargs: (command, True))
    session = registry.start(command, owner_home, owner_home=owner_home, run_scope=run_scope)
    process = session.process
    birth_token = process.birth_token
    close_thread = threading.get_ident()
    original_terminate = pty.terminate_process_tree
    terminations = []
    injected = False

    def record_termination(pid, handle, **kwargs):
        if pid == process.pid:
            terminations.append((handle, kwargs["expected_birth_token"]))
        return original_terminate(pid, handle, **kwargs)

    def fail_once(probe):
        def observe(pid, *args):
            nonlocal injected
            if not injected and pid == process.pid and threading.get_ident() == close_thread:
                injected = True
                raise OSError(errno.EIO, "injected PTY exit observation failure")
            return probe(pid, *args)

        return observe

    try:
        assert birth_token
        monkeypatch.setattr(pty, "terminate_process_tree", record_termination)
        with monkeypatch.context() as failure:
            if sys.platform == "darwin" and not hasattr(os, "waitid"):
                probe = lifecycle.darwin_zombie_wait_status
                failure.setattr(lifecycle, "darwin_zombie_wait_status", fail_once(probe))
            else:
                probe = os.waitid

                def waitid(kind, pid, flags):
                    return observe(pid, kind, flags)

                observe = fail_once(lambda pid, kind, flags: probe(kind, pid, flags))
                failure.setattr(os, "waitid", waitid)
            # 先从读状态入口观测到故障，再让第一次关闭也遇到这个短暂故障。
            assert process.poll() is None and injected
            injected = False
            assert registry.close(session.session_id, session.access_scope) is session
            assert not session.termination.confirmed and not session.closed
            assert not terminations
            with pytest.raises(pty.PtySessionLimitError) as capacity:
                registry.start(command, owner_home, owner_home=owner_home, run_scope=run_scope)
            assert capacity.value.scope == "owner"

        assert registry.close(session.session_id, session.access_scope) is session
        assert session.termination.confirmed and session.closed
        assert terminations == [(process, birth_token)]
        assert process.raw.returncode is not None
        successor = registry.start(command, owner_home, owner_home=owner_home, run_scope=run_scope)
        try:
            assert successor.session_id != session.session_id
        finally:
            registry.close(successor.session_id, successor.access_scope)
            assert successor.closed
    finally:
        registry.close(session.session_id)
        # 对基线失败仍回收本用例唯一的直接子进程与描述符。
        if not session.closed:
            if process.raw.poll() is None:
                process.raw.kill()
                process.raw.wait(timeout=5)
            pty._finish_session_output(session)


def _patch_exit_probe(monkeypatch, platform, probe):
    native = SimpleNamespace(kill=Mock())
    if platform == "darwin":
        monkeypatch.setattr(lifecycle, "darwin_zombie_wait_status", probe)
    else:
        native.waitid = probe
        native.P_PID, native.WEXITED, native.WNOHANG, native.WNOWAIT = 1, 2, 4, 8
    monkeypatch.setattr(lifecycle, "os", native)
    monkeypatch.setattr(lifecycle, "sys", SimpleNamespace(platform=platform))
    return native


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_transient_observation_blocks_signal_until_reverified(monkeypatch, platform):
    raw = SimpleNamespace(pid=101, returncode=None, poll=Mock(return_value=None))
    probe = Mock(side_effect=[OSError(errno.EIO, "temporary failure"), None])
    native = _patch_exit_probe(monkeypatch, platform, probe)
    monkeypatch.setattr(lifecycle, "capture_process_birth_token", lambda pid: "recorded-birth")
    verify = Mock(return_value=True)
    monkeypatch.setattr(lifecycle, "_verify_birth_token_for_signal", verify)
    process = lifecycle.PtyOwnedProcess(raw)

    with pytest.raises(ProcessLookupError):
        process.kill()
    verify.assert_not_called()
    native.kill.assert_not_called()
    assert process.birth_token == "recorded-birth"

    process.kill()
    verify.assert_called_once_with(raw.pid, "recorded-birth")
    native.kill.assert_called_once_with(raw.pid, signal.SIGKILL)
    raw.poll.assert_not_called()


@pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="requires native exit observation")
@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_transient_observation_keeps_naturally_exited_leader_for_tree_retirement(monkeypatch, platform):
    code = "import sys; sys.stdin.read(); sys.exit(7)"
    with subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, start_new_session=True) as raw:
        process = lifecycle.PtyOwnedProcess(raw)
        assert process.birth_token
        raw.stdin.close()
        deadline = time.monotonic() + 5
        while (observed := process._read_exit_code()) is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert observed == 7 and raw.returncode is None

        probe = Mock(side_effect=OSError(errno.EIO, "temporary failure after leader exit"))
        terminate = Mock(wraps=pty.terminate_process_tree)
        with monkeypatch.context() as failure:
            native = _patch_exit_probe(failure, platform, probe)
            receipt = process.retire(terminate)
            assert receipt.method == "identity_unavailable" and not receipt.confirmed
            native.kill.assert_not_called()
        probe.assert_called_once()
        terminate.assert_not_called()
        assert process._read_exit_code() == 7 and raw.returncode is None

        receipt = process.retire(terminate)
        assert receipt.confirmed and receipt.return_code == raw.returncode == 7
        terminate.assert_called_once_with(raw.pid, process, expected_birth_token=process.birth_token)


@pytest.mark.parametrize("observation", ["externally_reaped", "no_child", "birth_changed"])
def test_retirement_never_treats_lost_original_identity_as_a_transient_error(monkeypatch, observation):
    raw = SimpleNamespace(pid=101, returncode=None, poll=Mock(return_value=None))
    monkeypatch.setattr(lifecycle, "capture_process_birth_token", lambda pid: "recorded-birth")
    process = lifecycle.PtyOwnedProcess(raw)
    changed = lifecycle.ProcessTerminationReceipt("identity_changed", False, None, 1)
    terminate = Mock(return_value=changed)
    probe = Mock(return_value=None)
    if observation == "no_child":
        probe.side_effect = ChildProcessError(errno.ECHILD, "already reaped")
    elif observation == "externally_reaped":
        raw.returncode = 7
    _patch_exit_probe(monkeypatch, "linux", probe)

    receipt = process.retire(terminate)
    probe.side_effect = None
    retry = process.retire(terminate)
    assert not receipt.confirmed and not retry.confirmed
    raw.poll.assert_not_called()
    if observation == "birth_changed":
        assert receipt is retry is changed
        terminate.assert_called_once_with(raw.pid, process, expected_birth_token="recorded-birth")
    else:
        assert receipt.method == retry.method == "already_reaped"
        terminate.assert_not_called()
