"""宿主关门后，整理任务在事务边界停下，原待办仍可续办。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.background_shutdown import BackgroundShutdown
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
