"""派生唤醒索引的故障由调度工位按页修复。"""
from dataclasses import replace

import pytest

from agent_py_agent.agent.conversation.models import WakeSignal
from agent_py_agent.agent.conversation.store_wake_publication import register_task_locator
from agent_py_agent.tests.test_scheduler_stall_watchdog import OWNERS, _advance, _round, _terminal
from agent_py_agent.tests.test_scheduler_wake_owner_scope import _due_wait, _setup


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


@pytest.mark.parametrize('owner', ['tui', 'feishu'])
def test_persistently_unreadable_wake_sends_one_owner_notice_and_resumes(tmp_path, monkeypatch, owner):
    agent, source, scope, notices = _setup(tmp_path, monkeypatch, owner)
    repo = agent.scheduler_repository
    run = _due_wait(agent, source, scope, '原坏件恢复对照')
    storage = agent.conversation_store.storage
    damaged = storage.wake_queue_dir / 'normal' / 'wake-review.json'
    damaged.write_text('{')
    storage.wake_task_index_path.unlink()
    start = run['watchdog']['check_at'] + 1
    _advance(agent, start, ticks=4)
    current = repo.get_active_run(run['run_id'])
    assert current and current['status'] == 'waiting' and not current.get('cancel_requested_at')
    assert current['watchdog']['state'] == 'unknown' and not current['watchdog'].get('wake_read_failures')
    message, = notices()
    assert '有一条唤醒记录未核实' in message and run['run_id'] not in message
    assert damaged.read_text() == '{'
    damaged.unlink()
    _advance(agent, start + 3000, ticks=5)
    assert _terminal(repo, run)['status'] == 'failed'
    assert notices() == [message]
