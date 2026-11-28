"""验证热点保留原生子进程语义，并继续尊重 Popen 测试替身。"""

from __future__ import annotations

import os
import select
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import process_spawn
from agent_py_agent.agent.subagents.shell_gateway_execution import _run_subprocess_with_budget
from agent_py_agent.agent.tooling import pty_sessions
from agent_py_agent.agent.tooling._filesystem_find import FindFilesTool
from agent_py_agent.agent.tooling._filesystem_search import SearchTextTool


@pytest.mark.parametrize("site", ["search", "find", "controlled", "pty"])
@pytest.mark.parametrize("launcher", ["darwin", "popen-double"])
def test_hot_spawn_preserves_results(site, launcher, tmp_path, monkeypatch):
    if launcher == "darwin" and sys.platform != "darwin":
        pytest.skip("Darwin 原生 posix_spawn")
    if site == "pty" and os.name != "posix":
        pytest.skip("真实 POSIX PTY")
    executable = shutil.which("rg") if site in ("search", "find") else sys.executable
    if not executable:
        pytest.skip("需要 ripgrep")

    # 进程身份核验可能另启 ps。仅封住正在验证的真实命令的 fork。
    launches = []
    if launcher == "darwin":
        import _posixsubprocess

        real_fork_exec = _posixsubprocess.fork_exec

        def forbid_target_fork(argv, *args):
            if os.fsdecode(argv[0]) == executable:
                pytest.fail(f"{site} 通过 fork 启动了目标命令")
            return real_fork_exec(argv, *args)

        real_posix_spawn = process_spawn._posix_spawn

        def record_posix_spawn(candidate, argv, envp, **options):
            if os.fsdecode(argv[0]) == executable:
                launches.append(argv)
            return real_posix_spawn(candidate, argv, envp, **options)

        monkeypatch.setattr(process_spawn, "_posix_spawn", record_posix_spawn)
        monkeypatch.setattr(_posixsubprocess, "fork_exec", forbid_target_fork)
        monkeypatch.setattr(subprocess, "_fork_exec", forbid_target_fork)
    else:
        real_popen = subprocess.Popen

        def record_popen(argv, **kwargs):
            if not isinstance(argv, str) and os.fsdecode(argv[0]) == executable:
                launches.append(argv)
            return real_popen(argv, **kwargs)

        monkeypatch.setattr(subprocess, "Popen", record_popen)

    if site in ("search", "find"):
        (tmp_path / "included.txt").write_text("w14 spawn check\n", encoding="utf-8")
        (tmp_path / "excluded.log").write_text("other\n", encoding="utf-8")
        if site == "search":
            result = SearchTextTool(tmp_path, max_matches=10).execute({"query": "w14 spawn check"})
        else:
            result = FindFilesTool(tmp_path, max_matches=10).execute({"pattern": "*.txt"})
        assert result.ok, result.output
        assert "included.txt" in result.output
        assert "excluded.log" not in result.output
    elif site == "controlled":
        argv = [executable, "-c", "import os, sys; print(os.getcwd()); print('err', file=sys.stderr)"]
        decision = SimpleNamespace(argv=argv, cwd=str(tmp_path))
        capture = _run_subprocess_with_budget(decision, 1000, 1000, 10)
        assert capture.exit_code == 0
        assert capture.stdout.decode().strip() == str(tmp_path.resolve())
        assert capture.stderr == b"err\n"
    else:
        _assert_foreground_sigint(executable, tmp_path, monkeypatch)

    assert launches


def _assert_foreground_sigint(executable, tmp_path, monkeypatch):
    # 让被测子进程自己取得控制终端并声明前台进程组，再由真实 PTY 行规程投递 Ctrl+C。
    script = """
import fcntl, os, signal, termios

with open(os.ttyname(0), "rb", buffering=0) as tty:
    fcntl.ioctl(tty.fileno(), termios.TIOCSCTTY, 0)
    os.tcsetpgrp(tty.fileno(), os.getpgrp())
    def on_interrupt(signum, frame):
        print("foreground received SIGINT", flush=True)
        raise SystemExit(0)
    signal.signal(signal.SIGINT, on_interrupt)
    print("foreground ready", flush=True)
    signal.alarm(20)
    signal.pause()
"""
    argv = [executable, "-c", script]
    monkeypatch.setattr(pty_sessions, "_sandbox_exec", lambda *args, **kwargs: (argv, False))
    # 让测试直接读取这一条会话的 master，避免和生产读线程同时消费同一字节流。
    registry = pty_sessions.PtySessionRegistry()
    monkeypatch.setattr(registry, "_drain", lambda session: None)
    session = registry.start("local foreground probe", tmp_path)
    observed = bytearray()

    def read_until(marker):
        deadline = time.monotonic() + 10
        while marker not in observed:
            ready, _, _ = select.select([session.master_fd], [], [], max(0, deadline - time.monotonic()))
            assert ready, bytes(observed)
            chunk = os.read(session.master_fd, 4096)
            assert chunk, bytes(observed)
            observed.extend(chunk)

    try:
        read_until(b"foreground ready")
        assert os.write(session.master_fd, b"\x03") == 1
        read_until(b"foreground received SIGINT")
        assert session.process.wait(timeout=10) == 0
    finally:
        registry.close(session.session_id)
