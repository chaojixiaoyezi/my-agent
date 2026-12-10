"""同一个目标编辑和调度停轮能在原有锁上各自完成。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event

import pytest

from agent_py_agent.agent.conversation.store_wake_publication import _task_index_guard
from agent_py_agent.tests.test_scheduler_stall_watchdog import OWNERS, _round


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('operation', ['watchdog', 'cancel'])
def test_goal_editor_can_publish_while_stop_enters_goal_guard(tmp_path, monkeypatch, owner, operation):
    agent, repo, _, run = _round(tmp_path, owner, readonly=True)
    store = agent.conversation_store
    supervisor = agent.scheduler_service.round_supervision
    now = run['watchdog']['check_at']
    supervisor._check(run, now)
    run = repo.get_active_run(run['run_id'])
    if operation == 'cancel':
        run = repo.update_round_check(run, {**run['watchdog'], 'state': 'stalled', 'effects_possible': False,
            'original_claim_id': ''}, cancel_at=now)
    editor_ready, entering_goal = Event(), Event()
    goal_guard = store.goals.transition_guard

    @contextmanager
    def observe_goal_access(thread_id):
        entering_goal.set()
        with goal_guard(thread_id):
            yield

    def edit_goal():
        with goal_guard(run['thread_id']):
            editor_ready.set()
            assert entering_goal.wait(3)
            # 非阻塞探针只观察真实的发布锁，在旧锁序上也能释放目标并退出测试。
            try:
                with _task_index_guard(store.storage, exclusive=False, blocking=False):
                    return True
            except BlockingIOError:
                return False

    monkeypatch.setattr(store.goals, 'transition_guard', observe_goal_access)
    with ThreadPoolExecutor(max_workers=1) as worker:
        can_publish = worker.submit(edit_goal)
        assert editor_ready.wait(3)
        if operation == 'watchdog':
            supervisor._check(run, now + 301)
        else:
            agent.scheduler_service.cancellation_handler(run)
        assert can_publish.result(timeout=3), 'wake index held while waiting for goal transition'
