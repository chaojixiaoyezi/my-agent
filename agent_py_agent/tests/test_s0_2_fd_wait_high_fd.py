"""S0-2：进程内不再出现 select.select；FD 编号 ≥1024 时 SSE、keep-alive、PTY 与 Git 观察照常工作。

select() 使用 FD_SETSIZE=1024 的位图，编号越界直接抛 ValueError：
- SSE 被当成已断开；
- 空闲长连接永远不能复用；
- PTY 写入与工作区 Git 观察失败。
这里把 FD 挪到 1200 与 5000，验证 poll 版就绪等待的三种结果：就绪、对端关闭（由 MSG_PEEK 判定）、超时。
"""
from __future__ import annotations

import ast
import errno
import os
import select
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

if sys.platform == "win32":
    pytest.skip("POSIX FD 编号语义", allow_module_level=True)

import pty  # noqa: E402
import resource  # noqa: E402
import tty  # noqa: E402

from agent_py_agent.agent.backends import keepalive_transport  # noqa: E402
from agent_py_agent.agent.business_spaces import gap158_w7_scm as scm  # noqa: E402
from agent_py_agent.agent.common import fd_wait  # noqa: E402
from agent_py_agent.agent.gateway_parts.business_stream_pool import (  # noqa: E402
    NativeStreamStopped,
    StreamTicket,
)
from agent_py_agent.agent.plugin_host import workspace_v2_handlers as workspace  # noqa: E402
from agent_py_agent.agent.tooling import pty_sessions  # noqa: E402

PACKAGE = Path(__file__).resolve().parents[1]
HIGH_FDS = (1200, 5000)


@pytest.fixture
def high_fd_room():
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = max(HIGH_FDS) + 256
    if hard != resource.RLIM_INFINITY and hard < target:
        pytest.skip(f"硬限 {hard} 不足以放下编号 {target} 的 FD")
    if soft != resource.RLIM_INFINITY and soft < target:
        resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def _high_socketpair(number):
    left, right = socket.socketpair()
    try:
        moved = socket.socket(fileno=os.dup2(left.fileno(), number))
    finally:
        left.close()
    return moved, right


def _is_select_select(node):
    if isinstance(node, ast.ImportFrom):
        return node.module == "select" and any(alias.name == "select" for alias in node.names)
    return (isinstance(node, ast.Attribute) and node.attr == "select"
            and isinstance(node.value, ast.Name) and node.value.id == "select")


def _select_select_uses(path):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [node.lineno for node in ast.walk(tree) if _is_select_select(node)]


def test_production_code_has_no_select_select():
    findings = [f"{path.relative_to(PACKAGE)}:{line}"
                for root in ("agent", "cli") for path in sorted((PACKAGE / root).rglob("*.py"))
                for line in _select_select_uses(path)]
    assert findings == [], "select.select 在 FD ≥1024 时抛 ValueError，请改用 agent.common.fd_wait"


@pytest.mark.parametrize("number", HIGH_FDS)
def test_ready_closed_and_timeout_beyond_fd_setsize(high_fd_room, number):
    sock, peer = _high_socketpair(number)
    try:
        assert sock.fileno() == number
        with pytest.raises(ValueError):
            select.select([sock], [], [], 0)
        assert fd_wait.fd_ready(sock, timeout=0) is False
        assert fd_wait.fd_ready(sock, write=True, timeout=0) is True
        peer.sendall(b"x")
        assert fd_wait.fd_ready(sock, timeout=1) is True
        assert sock.recv(1) == b"x"
        peer.close()
        assert fd_wait.fd_ready(sock, timeout=1) is True
        assert sock.recv(1, socket.MSG_PEEK) == b""
    finally:
        sock.close()
        peer.close()


def test_invalid_descriptor_takes_the_error_path():
    stale = os.dup(0)
    os.close(stale)
    with pytest.raises(OSError) as error:
        fd_wait.fd_ready(stale, timeout=0)
    assert error.value.errno == errno.EBADF


def test_wait_ready_returns_original_objects_in_order(high_fd_room):
    first, first_peer = _high_socketpair(1200)
    second, second_peer = _high_socketpair(1300)
    try:
        second_peer.sendall(b"a")
        first_peer.sendall(b"b")
        readable, writable = fd_wait.wait_ready([first, second], [second], timeout=1)
        assert readable == [first, second] and writable == [second]
        assert fd_wait.wait_ready([], [], timeout=0) == ([], [])
    finally:
        for item in (first, first_peer, second, second_peer):
            item.close()


@pytest.mark.parametrize("number", HIGH_FDS)
def test_healthy_high_fd_sse_keeps_streaming_and_departed_client_stops(high_fd_room, number):
    sock, peer = _high_socketpair(number)
    ticket = StreamTicket(pool=None, owner_key="owner")
    ticket.attach(sock)
    try:
        for _ in range(3):
            ticket.wait(0)
        assert not ticket.stop_event.is_set()
        peer.sendall(b"pipelined")
        ticket.wait(0)
        assert not ticket.stop_event.is_set(), "客户端多发的字节不能被当成断开"
        assert sock.recv(64) == b"pipelined"
        peer.close()
        with pytest.raises(NativeStreamStopped):
            ticket.wait(0)
        assert ticket.stop_event.is_set()
    finally:
        sock.close()
        peer.close()


@pytest.mark.parametrize("number", HIGH_FDS)
def test_idle_keepalive_connection_on_high_fd_stays_reusable(high_fd_room, number):
    sock, peer = _high_socketpair(number)
    connection = SimpleNamespace(sock=sock)
    try:
        assert keepalive_transport._connection_quiet(connection) is True
        peer.close()
        assert keepalive_transport._connection_quiet(connection) is False
    finally:
        sock.close()


@pytest.mark.parametrize("number", HIGH_FDS)
def test_pty_write_on_high_master_fd(high_fd_room, number):
    master, slave = pty.openpty()
    tty.setraw(slave)
    high = os.dup2(master, number)
    os.close(master)
    try:
        os.set_blocking(high, False)
        assert pty_sessions._write_session_chunk(SimpleNamespace(master_fd=high), b"hi", 0) == 2
        assert fd_wait.fd_ready(slave, timeout=1)
        assert os.read(slave, 16) == b"hi"
    finally:
        os.close(high)
        os.close(slave)


class _HighPipes:
    """占住低编号 FD，让子进程管道落在 1024 之上；包住就绪等待，记录实际被等待的 FD 编号。"""

    def __init__(self, monkeypatch, module, name):
        self.seen = []
        self._fillers = []
        original = getattr(fd_wait, name)

        def recording(*args, **kwargs):
            for group in (args[:2] if name == "wait_ready" else [args[:1]]):
                self.seen.extend(item if isinstance(item, int) else item.fileno() for item in group)
            return original(*args, **kwargs)

        monkeypatch.setattr(module, name, recording, raising=False)

    def __enter__(self):
        while True:
            descriptor = os.open(os.devnull, os.O_RDONLY)
            self._fillers.append(descriptor)
            if descriptor >= 1100:
                return self

    def __exit__(self, *exc):
        for descriptor in self._fillers:
            os.close(descriptor)


def test_workspace_git_observation_with_high_pipe_numbers(high_fd_room, monkeypatch, tmp_path):
    descriptor = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with _HighPipes(monkeypatch, workspace, "fd_ready") as pipes:
            output, truncated = workspace._git(descriptor, ["--version"])
        assert output.startswith("git version") and truncated is False
        assert pipes.seen and min(pipes.seen) >= 1024
    finally:
        os.close(descriptor)


def test_scm_git_reads_both_pipes_with_high_numbers(high_fd_room, monkeypatch, tmp_path):
    repo, hooks = tmp_path / "repo", tmp_path / "hooks"
    repo.mkdir()
    hooks.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env={"PATH": os.defpath, "HOME": str(tmp_path)})
    (repo / "note.txt").write_text("hello\n", encoding="utf-8")
    descriptor = os.open(repo, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with _HighPipes(monkeypatch, scm, "wait_ready") as pipes:
            output, truncated, returncode = scm._git(descriptor, ["status", "--porcelain=v1"], str(hooks))
        assert returncode == 0 and truncated is False
        assert b"?? note.txt" in output
        assert pipes.seen and min(pipes.seen) >= 1024
    finally:
        os.close(descriptor)
