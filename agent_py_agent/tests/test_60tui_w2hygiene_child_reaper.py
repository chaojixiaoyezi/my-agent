"""60-TUI 2026-11-27 item 8：网关持有但无人查询的后台 host 句柄由后台线程回收，不再永久 <defunct>。"""
import os
import subprocess
import sys
import time
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.tooling import process_registry as registry_module
from agent_py_agent.agent.tooling.process_registry import (
    ProcessRegistry,
    capture_process_birth_token,
)
from agent_py_agent.agent.tooling.process_session_store import (
    ProcessSessionStore,
)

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


@contextmanager
def _attached_child(registry, store, session_id):
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        start_new_session=True,
    ) as proc:
        birth_token = capture_process_birth_token(proc.pid)
        assert birth_token
        from agent_py_agent.tests.test_process_session_store import _running

        record = store.write(_running(
            session_id, pid=proc.pid, child_pid=proc.pid, pid_birth_token=birth_token,
            child_pid_birth_token=birth_token, started_at=time.time(),
            access_scope={"owner_id": "reaper-test", "conversation_id": "local", "owner_home": str(store.root)},
            execution_scope={"owner_home": str(store.root), "thread_id": "local", "root_task_id": "task",
                             "run_id": "run", "attempt_id": "attempt"},
        ))
        registry.attach(record, proc, store.root)
        yield proc


def test_attached_host_that_nobody_queries_is_reaped(tmp_path):
    registry = ProcessRegistry()
    with _attached_child(registry, ProcessSessionStore(tmp_path), "bg-1") as proc:
        proc.stdin.close()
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


def test_reaper_only_polls_live_children_and_never_signals_them(tmp_path):
    registry = ProcessRegistry()
    with _attached_child(registry, ProcessSessionStore(tmp_path), "bg-live") as proc:
        polls = []
        real_poll = proc.poll

        def counting_poll():
            polls.append(1)
            return real_poll()

        proc.poll = counting_poll
        assert _until(lambda: len(polls) >= 3)
        assert proc.returncode is None and real_poll() is None
        proc.stdin.close()
        assert _until(lambda: proc.returncode is not None)
        _assert_reaped(proc)
    assert _until(lambda: registry._reaper_pid == 0)


def test_reaper_restarts_after_idle_exit(tmp_path):
    registry = ProcessRegistry()
    store = ProcessSessionStore(tmp_path)
    with _attached_child(registry, store, "bg-a") as first:
        first.stdin.close()
        assert _until(lambda: first.returncode is not None and registry._reaper_pid == 0)
    with _attached_child(registry, store, "bg-b") as second:
        second.stdin.close()
        assert _until(lambda: second.returncode is not None)
        _assert_reaped(second)
