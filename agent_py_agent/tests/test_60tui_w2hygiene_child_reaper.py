"""60-TUI 2026-11-27 item 8：网关持有但无人查询的后台 host 句柄由后台线程回收，不再永久 <defunct>。"""
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.tooling import process_registry as registry_module
from agent_py_agent.agent.tooling.process_registry import ProcessRegistry

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX zombie semantics")


@pytest.fixture(autouse=True)
def _fast_reaper(monkeypatch):
    monkeypatch.setattr(registry_module, "SUBPROCESS_LATE_EXIT_POLL_SECONDS", 0.01)


def _until(predicate, seconds=10.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _assert_reaped(proc):
    assert proc.returncode == 0
    with pytest.raises(ChildProcessError):
        os.waitpid(proc.pid, os.WNOHANG)


def test_attached_host_that_nobody_queries_is_reaped():
    registry = ProcessRegistry()
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    registry._processes[("root", "bg-1")] = SimpleNamespace(process=proc)
    registry._ensure_child_reaper()
    assert _until(lambda: proc.returncode is not None)
    _assert_reaped(proc)
    assert _until(lambda: registry._reaper_pid == 0)


def test_retained_child_is_reaped_without_further_registry_activity():
    registry = ProcessRegistry()
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.2)"])
    registry.retain_child_reap(proc)
    assert registry._pending_reap == [proc]
    assert _until(lambda: proc.returncode is not None and not registry._pending_reap)
    _assert_reaped(proc)
    assert _until(lambda: registry._reaper_pid == 0)


def test_reaper_only_polls_live_children_and_never_signals_them():
    registry = ProcessRegistry()
    proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    polls = []
    real_poll = proc.poll

    def counting_poll():
        polls.append(1)
        return real_poll()

    proc.poll = counting_poll
    registry._processes[("root", "bg-live")] = SimpleNamespace(process=proc)
    try:
        registry._ensure_child_reaper()
        assert _until(lambda: len(polls) >= 3)
        assert proc.returncode is None and real_poll() is None
    finally:
        proc.stdin.close()
        assert _until(lambda: proc.returncode is not None)
    assert proc.returncode == 0
    assert _until(lambda: registry._reaper_pid == 0)


def test_reaper_restarts_after_idle_exit():
    registry = ProcessRegistry()
    first = subprocess.Popen([sys.executable, "-c", "pass"])
    registry._processes[("root", "a")] = SimpleNamespace(process=first)
    registry._ensure_child_reaper()
    assert _until(lambda: first.returncode is not None and registry._reaper_pid == 0)
    second = subprocess.Popen([sys.executable, "-c", "pass"])
    registry._processes[("root", "b")] = SimpleNamespace(process=second)
    registry._ensure_child_reaper()
    assert _until(lambda: second.returncode is not None)
    _assert_reaped(second)
