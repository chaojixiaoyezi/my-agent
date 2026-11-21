"""共享管道与 PTY 等待读取真实内核资源。"""
from __future__ import annotations

import os
import shlex
import subprocess
import sys
import threading
import time

import pytest

from agent_py_agent.agent.tooling.process_output_capture import (
    ProcessOutputCapture,
    windows_pipe_wait_snapshot,
)
from agent_py_agent.agent.tooling.pty_process_lifecycle import PtyOwnedProcess
from agent_py_agent.agent.tooling.pty_sessions import PtySessionRegistry
from agent_py_agent.agent.tooling.shell import ShellTool, ShellToolOptions


def _wait_until(predicate, timeout=12):
    deadline = time.monotonic() + timeout
    while not predicate():
        remaining = deadline - time.monotonic()
        assert remaining > 0
        time.sleep(min(0.01, remaining))


@pytest.mark.skipif(os.name != "posix", reason="POSIX selector and pipe handles")
def test_many_real_pipes_share_one_selector_and_preserve_two_tails():
    source = "import os,sys; sys.stdin.buffer.read(1); os.write(1,b'out'*30000); os.write(2,b'err'*30000)"
    live = []
    try:
        for _ in range(12):
            proc = subprocess.Popen([sys.executable, "-c", source], stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            capture = ProcessOutputCapture(proc, max_bytes=30)
            live.append((proc, capture))
        assert sum(thread.name == "native-process-reads" for thread in threading.enumerate()) == 1
        assert all(not capture.done() for _, capture in live)
        for proc, _ in live:
            proc.stdin.write(b"x")
            proc.stdin.close()
        for proc, capture in live:
            assert proc.wait(timeout=12) == 0
            assert capture.finish(5)
            out, err, facts = capture.result()
            assert (out, err) == ("out" * 10, "err" * 10)
            assert facts["bytes_seen"] == {"stdout": 90000, "stderr": 90000}
            assert facts["streams_eof"] == {"stdout": True, "stderr": True}
    finally:
        for proc, capture in live:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
            if not proc.stdin.closed:
                proc.stdin.close()
            capture.finish(1)


@pytest.mark.skipif(os.name != "posix", reason="POSIX inherited file descriptor and WNOWAIT")
def test_direct_child_exit_does_not_discard_either_inherited_pipe_tail():
    read_fd, write_fd = os.pipe()
    program = """
import os, sys
fd = int(sys.argv[1])
if os.fork() == 0:
    os.read(fd, 1)
    os.write(1, b'late-result')
    os.write(2, b'late-error')
    os._exit(0)
os.write(1, b'root-result:')
os._exit(7)
"""
    proc = subprocess.Popen([sys.executable, "-c", program, str(read_fd)], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, pass_fds=(read_fd,), start_new_session=True)
    os.close(read_fd)
    root = PtyOwnedProcess(proc)
    capture = ProcessOutputCapture(proc)
    try:
        assert root.wait(timeout=10) == 7
        assert proc.returncode is None
        assert not capture.done()
        assert capture.result()[2]["streams_eof"] == {"stdout": False, "stderr": False}
        os.write(write_fd, b"x")
        assert capture.finish(10)
        assert capture.result()[:2] == ("root-result:late-result", "late-error")
    finally:
        os.close(write_fd)
        if root.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
        capture.finish(1)


@pytest.mark.skipif(os.name != "posix", reason="POSIX native PTY")
def test_real_pty_exit_shares_reader_and_keeps_final_output(tmp_path):
    registry = PtySessionRegistry()
    program = 'print("B13-last-output")'
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(program)}"
    shell = ShellTool(tmp_path, options=ShellToolOptions(workspace_roots=[tmp_path]))
    session = registry.start(command, shell._execution_target({}, command))
    try:
        _wait_until(lambda: session.closed, timeout=25)
        assert session.termination is not None and session.termination.confirmed
        assert b"B13-last-output" in session.read(0, 4096)[0]
        assert sum(thread.name == "native-process-reads" for thread in threading.enumerate()) == 1
    finally:
        registry.close(session.session_id)


@pytest.mark.skipif(os.name != "posix", reason="POSIX pipe ownership and cancellation")
def test_capture_deadline_preserves_partial_output_without_inventing_eof():
    source = "import os,sys; os.write(1,b'partial'); sys.stdin.buffer.read(1)"
    proc = subprocess.Popen([sys.executable, "-c", source], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    capture = ProcessOutputCapture(proc)
    descriptors = tuple(capture._pump.descriptors.values())
    try:
        _wait_until(lambda: capture.result()[0] == "partial")
        assert capture.finish(0.02) is False
        _wait_until(capture.done)
        assert proc.poll() is None
        assert capture.result()[2]["streams_eof"] == {"stdout": False, "stderr": False}
        for fd in descriptors:
            with pytest.raises(OSError):
                os.fstat(fd)
    finally:
        proc.stdin.close()
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
        capture.finish(1)


@pytest.mark.skipif(os.name != "nt", reason="Windows native anonymous pipes")
def test_windows_real_capture_uses_one_bounded_reader_per_child():
    before = windows_pipe_wait_snapshot()
    source = "import os,sys; sys.stdin.buffer.read(1); os.write(1,b'a'*100000); os.write(2,b'b'*100000)"
    proc = subprocess.Popen([sys.executable, "-c", source], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    capture = ProcessOutputCapture(proc, max_bytes=5)
    try:
        assert windows_pipe_wait_snapshot()["active"] == before["active"] + 1
        assert len(capture._threads) == 1
        proc.stdin.write(b"x")
        proc.stdin.close()
        assert proc.wait(timeout=12) == 0
        assert capture.finish(5)
        assert capture.result()[:2] == ("a" * 5, "b" * 5)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        if not proc.stdin.closed:
            proc.stdin.close()
        capture.finish(1)
    assert windows_pipe_wait_snapshot() == before
