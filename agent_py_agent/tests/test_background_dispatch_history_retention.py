import subprocess
import sys
from contextlib import contextmanager
from types import SimpleNamespace

from agent_py_agent.agent.agent_core.orchestration.background import dispatch


@contextmanager
def _launch_child(agent, launch_id, body, *, stdin=subprocess.DEVNULL):
    request = SimpleNamespace(launch_id=launch_id, run_ids=[f"run-{launch_id}"], params=None)
    with dispatch._BackgroundProcessWaitOwner(agent, request) as owner:
        process = subprocess.Popen(
            [sys.executable, "-c", body], stdin=stdin,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )
        owner.bind(process)
        dispatch._remember_background_dispatch(agent, launch_id, request.run_ids, f"pid:{process.pid}")
    try:
        yield owner, process
    finally:
        if process.returncode is None and owner.thread.is_alive():
            try:
                process.terminate()
            except ProcessLookupError:
                pass
        owner.thread.join(10)
        if process.stdin is not None:
            process.stdin.close()
        assert not owner.thread.is_alive()
        assert owner._agent is owner._request is owner._process is owner._run_attempts is None


def test_finished_real_children_retain_bounded_history_and_keep_live_wait_owner(monkeypatch):
    monkeypatch.setattr(dispatch, "_BACKGROUND_DISPATCH_HISTORY_LIMIT", 4)
    agent = SimpleNamespace()

    with _launch_child(agent, "long", "import sys; sys.stdin.buffer.read()", stdin=subprocess.PIPE) as (long, process):
        for i in range(12):
            with _launch_child(agent, f"short-{i}", "pass") as (short, child):
                short.thread.join(10)
                assert not short.thread.is_alive() and child.returncode == 0
            assert agent._background_subagent_dispatches["long"]["status"] == "running"
            assert long.thread.is_alive() and process.returncode is None
            assert len(agent._background_subagent_dispatches) == min(i + 1, 4) + 1
            assert len(agent._completed_background_dispatches) <= 4
        assert set(agent._background_subagent_dispatches) == {"long", "short-8", "short-9", "short-10", "short-11"}

    assert process.returncode is not None and process.returncode != 0
    assert set(agent._background_subagent_dispatches) == {"long", "short-9", "short-10", "short-11"}
    assert agent._background_subagent_dispatches["long"]["returncode"] == process.returncode
    assert all("run_ids" not in row for row in agent._background_subagent_dispatches.values())


def test_thread_results_store_status_without_retaining_full_runner_payload(monkeypatch):
    monkeypatch.setattr(dispatch, "_BACKGROUND_DISPATCH_HISTORY_LIMIT", 2)
    agent = SimpleNamespace()
    for i in range(3):
        launch_id = f"thread-{i}"
        dispatch._remember_background_dispatch(agent, launch_id, ["run"], "worker")
        dispatch._remember_background_result(agent, launch_id, {"ok": bool(i), "runner_payload": object()})
    assert set(agent._background_subagent_dispatches) == {"thread-1", "thread-2"}
    assert all(row["status"] == "finished" and "result" not in row
               for row in agent._background_subagent_dispatches.values())


def test_thread_start_failure_before_birth_leaves_no_active_history_row(monkeypatch):
    import pytest

    agent = SimpleNamespace()
    request = SimpleNamespace(launch_id="failed-start", run_ids=["run"])

    def fail_start(thread):
        assert thread.ident is None
        raise RuntimeError("thread unavailable before birth")

    monkeypatch.setattr(dispatch.threading.Thread, "start", fail_start)
    with pytest.raises(RuntimeError, match="before birth"):
        dispatch._start_inprocess_dispatch(agent, request)
    assert agent._background_subagent_dispatches["failed-start"]["status"] == "failed"
    assert list(agent._completed_background_dispatches) == ["failed-start"]
