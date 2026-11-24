"""S3-9：FD 清点只按 fstat 归类，不 dup 裸 FD 读 socket 对端。

锁定：
- socket 只按 fstat 记为 socket，清点过程中不调用 os.dup；不再有 pg_socket 一类（PG 连接数由外部池回调报告）。
- fstat 时是 socket、之后被关闭并复用为普通文件的 FD：清点不留下任何新 FD（旧实现 dup 后 socket() 报
  ENOTSOCK，副本泄漏）。
"""
from __future__ import annotations

import os
import socket
import stat
import sys

import pytest

from agent_py_agent.agent.io import sqlite_pool

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX /dev/fd 清点")


def test_sockets_are_classified_without_duplicating_descriptors(monkeypatch):
    left, right = socket.socketpair()
    try:
        duplicated, real_dup = [], os.dup
        monkeypatch.setattr(os, "dup", lambda fd: duplicated.append(fd) or real_dup(fd))
        breakdown = sqlite_pool._fd_breakdown(set())
        assert duplicated == []
        assert breakdown["by_kind"].get("socket", 0) >= 2 and "pg_socket" not in breakdown["by_kind"]
    finally:
        left.close()
        right.close()


def test_a_socket_number_reused_by_a_regular_file_leaks_nothing(tmp_path, monkeypatch):
    path = tmp_path / "plain.bin"
    path.write_bytes(b"x")
    descriptor = os.open(path, os.O_RDONLY)
    try:
        real_fstat = os.fstat

        # 模拟竞态：清点 fstat 时该号还是 socket，随后被关闭并复用为普通文件。
        def fstat(target, *args, **kwargs):
            info = real_fstat(target, *args, **kwargs)
            if target != descriptor:
                return info
            return os.stat_result((stat.S_IFSOCK | 0o600, *tuple(info)[1:]))

        monkeypatch.setattr(os, "fstat", fstat)
        before = sorted(os.listdir("/dev/fd"))
        sqlite_pool._fd_breakdown(set())
        assert sorted(os.listdir("/dev/fd")) == before
    finally:
        os.close(descriptor)
