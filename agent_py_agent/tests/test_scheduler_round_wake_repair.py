"""派生唤醒索引的故障由调度工位按页修复。"""
from dataclasses import replace

import pytest

from agent_py_agent.agent.conversation.models import WakeSignal
from agent_py_agent.agent.conversation.store_wake_publication import register_task_locator
from agent_py_agent.tests.test_scheduler_stall_watchdog import OWNERS, _advance, _round, _terminal


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('damage', ['missing', 'orphan', 'unknown'])
def test_watchdog_repairs_wake_coverage_and_finishes_its_original_round(tmp_path, owner, damage):
    import sqlite3
    from contextlib import closing
    agent, repo, _, run = _round(tmp_path, owner, readonly=True)
    storage = agent.conversation_store.storage
    if damage == 'missing':
        storage.wake_task_index_path.unlink()
    elif damage == 'unknown':
        with closing(sqlite3.connect(storage.wake_task_index_path)) as db, db:
            db.execute("UPDATE metadata SET value='unknown' WHERE key='coverage'")
    else:
        signal = WakeSignal.from_dict({'wake_signal_id':'wake-orphan','thread_id':run['thread_id'],
            'root_task_id':run['run_id'], 'reason':'scheduler_triggered'})
        register_task_locator(storage, replace(signal, urgency='normal'))
    _advance(agent, run['watchdog']['check_at'] + 1, ticks=5)
    assert _terminal(repo, run)['status'] == 'failed'
    assert not agent.delivery_service.sent


@pytest.mark.parametrize('owner', OWNERS)
def test_persistently_unreadable_wake_requires_one_decision_and_resumes(tmp_path, owner):
    agent, repo, _, run = _round(tmp_path, owner, readonly=True)
    storage = agent.conversation_store.storage
    damaged = storage.wake_queue_dir / 'normal' / 'wake-review.json'
    damaged.write_text('{')
    storage.wake_task_index_path.unlink()
    start = run['watchdog']['check_at'] + 1
    _advance(agent, start, ticks=4)
    assert repo.get_active_run(run['run_id']) and not repo.get_active_run(run['run_id']).get('cancel_requested_at')
    assert len(agent.delivery_service.sent) == 1 and '暂停' in agent.delivery_service.sent[0]
    damaged.unlink()
    _advance(agent, start + 3000, ticks=5)
    assert _terminal(repo, run)['status'] == 'failed'
    assert len(agent.delivery_service.sent) == 1
