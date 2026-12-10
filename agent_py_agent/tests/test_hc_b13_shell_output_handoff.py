"""在原 shell Popen 上验证共享 reader、迟到字节和 B07 清退证据。"""
from __future__ import annotations

import errno
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent_py_agent.agent.common.cancellation import CancellationToken, bind_cancellation_token
from agent_py_agent.agent.subagents import shell_gateway_execution as execution
from agent_py_agent.agent.subagents.shell_gateway import ShellGatewayRequest
from agent_py_agent.agent.tooling.process_registry import (
    _process_instance_terminated,
    capture_process_birth_token,
    observe_owned_posix_root,
)

pytestmark = pytest.mark.skipif(os.name != "posix", reason="本用例使用 POSIX 进程组和共享原生观察器")


def _until(check, *, label, limit=45):
    deadline = time.monotonic() + limit
    while not check():
        assert time.monotonic() < deadline, label
        time.sleep(.01)


def _write_scripts(tmp_path):
    child = tmp_path / "holder.py"
    child.write_text(
        "import os, pathlib, sys, time\n"
        "gate = pathlib.Path(sys.argv[1])\n"
        "while not gate.exists(): time.sleep(.01)\n"
        "os.write(1, b'child-out\\n'); os.write(2, b'child-err\\n')\n"
    )
    parent = tmp_path / "shell_parent.py"
    parent.write_text(
        "import os, pathlib, subprocess, sys, time\n"
        "os.write(1, b'parent-out\\n'); os.write(2, b'parent-err\\n')\n"
        "kid = subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2]], start_new_session=sys.argv[4]=='detach')\n"
        "target = pathlib.Path(sys.argv[3]); tmp = target.with_suffix('.tmp')\n"
        "tmp.write_text(str(kid.pid)); tmp.replace(target)\n"
        "if sys.argv[4]=='cancel':\n"
        " while not pathlib.Path(sys.argv[2]).exists(): time.sleep(.01)\n"
    )
    return parent, child


def test_public_shell_hands_off_both_pipes_and_reads_tail_after_root_exits(tmp_path, monkeypatch):
    parent, child = _write_scripts(tmp_path)
    gate, marker = tmp_path / "go", tmp_path / "holder.pid"
    process_seen = threading.Event()
    pids = []
    original_capture = execution.capture_process_until

    def observe_capture(process, *args, **kwargs):
        pids.append(process)
        process_seen.set()
        return original_capture(process, *args, **kwargs)

    monkeypatch.setattr(execution, "capture_process_until", observe_capture)
    starts = _record_pumps(monkeypatch)
    request = ShellGatewayRequest(
        shlex.join([sys.executable, str(parent), str(child), str(gate), str(marker), "same-group"]),
        tmp_path, command_allowlist=[sys.executable], dry_run=False,
    )
    with ThreadPoolExecutor(max_workers=1) as executor:
        result_future = executor.submit(execution.execute_shell_command, request)
        try:
            assert process_seen.wait(45), "未进入原 shell capture"
            process = pids[0]
            _until(marker.exists, label="持管孙进程尚未发布 PID")
            _until(lambda: observe_owned_posix_root(process) is True, label="原根尚未退出")
            assert not result_future.done()
        finally:
            gate.touch()
        result = result_future.result(45)
    assert result.executed and result.exit_code == 0
    assert not result.timed_out and not result.cancelled and not result.cleanup_required
    assert result.streams_eof == ("stderr", "stdout")
    assert result.termination["method"] == "pinned_process_group"
    assert result.termination["root_instance"]["pid"] == process.pid
    assert result.termination["root_instance"]["birth_token"]
    assert Path(result.stdout_ref).read_bytes() == b"parent-out\nchild-out\n"
    assert Path(result.stderr_ref).read_bytes() == b"parent-err\nchild-err\n"
    assert (result.stdout_bytes, result.stderr_bytes) == (21, 21)
    _assert_released(process, starts)


@pytest.mark.parametrize("mode", ["detach", "cancel"])
def test_partial_or_cancelled_shell_capture_releases_pipe_ownership(tmp_path, monkeypatch, mode):
    parent, child = _write_scripts(tmp_path)
    gate, marker = tmp_path / "go", tmp_path / "holder.pid"
    starts = _record_pumps(monkeypatch)
    proc = subprocess.Popen(
        [sys.executable, str(parent), str(child), str(gate), str(marker), mode],
        start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    child_pid, birth = None, ""
    token = CancellationToken()
    try:
        _until(marker.exists, label="持管孙进程尚未发布 PID")
        child_pid = int(marker.read_text())
        birth = capture_process_birth_token(child_pid)
        assert birth
        if mode == "cancel":
            # 原根仍活着，取消必须沿原进程树终止分支回收。
            token.cancel()
        else:
            _until(lambda: observe_owned_posix_root(proc) is True, label="原根尚未退出")
        with bind_cancellation_token(token):
            result = execution.capture_process_until(proc, 8, 8, deadline=time.monotonic() + 2)
        assert (result.stdout, result.stderr) == (b"parent-o", b"parent-e")
        assert (result.stdout_total, result.stderr_total) == (11, 11)
        assert result.termination["root_instance"]["pid"] == proc.pid
        if mode == "cancel":
            assert result.cancelled and not result.timed_out
            assert result.streams_eof == ("stderr", "stdout")
            assert result.termination["confirmed"] and not result.cleanup_required
            assert _process_instance_terminated(child_pid, birth)
        else:
            assert result.timed_out and not result.cancelled
            assert result.streams_eof == ()
            assert result.termination["coverage"] == "partial_pipe_eof"
            assert result.cleanup_required and not result.termination["confirmed"]
            assert not _process_instance_terminated(child_pid, birth)
        _assert_released(proc, starts)
    finally:
        if child_pid and birth and capture_process_birth_token(child_pid) == birth and not _process_instance_terminated(child_pid, birth):
            os.kill(child_pid, signal.SIGKILL)
        if proc.returncode is None:
            proc.kill()
        proc.wait(timeout=4)


def _record_pumps(monkeypatch):
    starts = []
    actual = execution.ProcessPipePump.start

    def start(pump):
        streams = dict(pump.streams)
        actual(pump)
        identities = {fd: _fd_identity(fd) for fd in pump.descriptors.values()}
        starts.append((pump, streams, identities))

    monkeypatch.setattr(execution.ProcessPipePump, "start", start)
    return starts


def _fd_identity(fd):
    info = os.fstat(fd)
    return (info.st_dev, info.st_ino)


def _assert_released(process, starts):
    [(pump, streams, identities)] = starts
    assert streams["stdout"] is process.stdout and streams["stderr"] is process.stderr
    assert process.stdout.closed and process.stderr.closed
    assert pump.watch.done.wait(3)
    assert not pump.descriptors
    assert len(identities) == 2
    for fd, pipe_identity in identities.items():
        try:
            remaining = _fd_identity(fd)
        except OSError as error:
            assert error.errno == errno.EBADF
        else:
            # 其他线程可以合法重用这个整数，但旧管道必须已从进程句柄表移除。
            assert remaining != pipe_identity
    assert sum(thread.name == "native-process-reads" for thread in threading.enumerate()) == 1
