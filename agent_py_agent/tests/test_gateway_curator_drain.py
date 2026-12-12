"""宿主关门后，整理任务在事务边界停下，原待办仍可续办。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.background_shutdown import BackgroundShutdown
from agent_py_agent.agent.gateway_parts import restart_service
from agent_py_agent.tests.test_clfix_curator_daily_finalize_progress import _daily_case


@pytest.mark.parametrize("owner", ["local/main", "feishu/user/ou-drain"])
def test_paused_curator_releases_lease_without_waiting_for_its_own_future(tmp_path, monkeypatch, owner):
    service, _, _, thread, messages = _daily_case(tmp_path / owner, 1)
    service.request("session_close")
    control = BackgroundShutdown()
    ready, proceed = Event(), Event()
    commit = service._commit_batch

    def at_commit(*args, **kwargs):
        ready.set()
        assert proceed.wait(5)
        return commit(*args, **kwargs)

    def run():
        with control.observe_curator(owner, service.state_store):
            return service.run(reason="session_close", scheduled=True)

    monkeypatch.setattr(service, "_commit_batch", at_commit)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run)
        control.bind(SimpleNamespace(_curator_inflight={owner: future}))
        try:
            assert ready.wait(5)
            before = service.state_store.load()
            assert before.active_lease and not future.cancel()
            assert control.pause_for_restart(deadline=monotonic()) == [
                {"reason": "background_curator_future_unsettled", "ref": owner}]
            proceed.set()
            assert future.result(timeout=1).status == "not_due"
            assert control.blockers() == []
        finally:
            proceed.set()
            control.resume_after_restart_cancel()
    after = service.state_store.load()
    assert not after.active_lease and after.pending_reason_generations == before.pending_reason_generations
    assert after.per_thread_cursors == before.per_thread_cursors
    assert service.run(reason="session_close", scheduled=True).status == "succeeded"
    assert service.state_store.load().per_thread_cursors == {thread.thread_id: messages[-1].message_id}
    assert len(service.run_log.list()) == 1


@pytest.mark.parametrize("stop", ["signal", "restart"])
def test_drain_during_archive_plan_discards_only_unpublished_work(tmp_path, monkeypatch, stop):
    from agent_py_agent.agent.memory_store.candidate_ledger import CandidateRows
    from agent_py_agent.cli.gateway_loops import _BackgroundMainSupervisor
    from agent_py_agent.tests.test_memory_candidates import terminal_case

    service, backend, *_ = _daily_case(tmp_path, 0)
    candidates, aged, _ = terminal_case(tmp_path)
    original = candidates.path.read_bytes()
    control = BackgroundShutdown()
    supervisor = object.__new__(_BackgroundMainSupervisor)
    supervisor._shutdown_control = control
    agent = SimpleNamespace(memory_curator=service)
    service.request("session_close")
    monkeypatch.setattr(supervisor, "_curator_has_pending_reason", lambda _: True)
    read = CandidateRows.__getitem__
    positions = []

    def drain_after_read(rows, position):
        result = read(rows, position)
        positions.append(position)
        if len(positions) > 1:
            # 回归时让错误进入结算的旧实现也能退出，保留额外读取证据。
            control.stop()
        else:
            if stop == "signal":
                control.stop()
            else:
                restart_service.run_restart_drain({"request_id": "pause"}, active_turns=lambda: 0,
                                                  turn_wait_seconds=0, drain_timeout_seconds=1)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(CandidateRows, "__getitem__", drain_after_read)
        try:
            supervisor._safe_run_curator(agent, "feishu/user/ou-drain")
        finally:
            restart_service.reset_restart_drain_state()
    assert positions == [0]
    assert candidates.path.read_bytes() == original and not (candidates.path.parent / "candidates_archive").exists()
    assert not backend.seen and "session_close" in service.state_store.load().pending_reasons
    assert getattr(service, "_terminal_compaction_at", None) is None
    assert candidates.compact_terminal_candidates() == 1
    assert candidates.get(aged.candidate_id).status_history == aged.status_history
    assert candidates.compact_terminal_candidates() == 0
