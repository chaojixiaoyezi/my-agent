"""派生唤醒索引的故障由调度工位按页修复。"""
from dataclasses import replace

import pytest

from agent_py_agent.agent.conversation.models import WakeSignal
from agent_py_agent.agent.conversation.store_wake_publication import register_task_locator
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import kept_bytes, put_kept
from agent_py_agent.tests.test_scheduler_stall_watchdog import OWNERS, _advance, _round, _terminal
from agent_py_agent.tests.test_scheduler_wake_owner_scope import _due_wait, _setup


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('damage', ['missing', 'orphan', 'unknown'])
def test_watchdog_repairs_wake_coverage_and_finishes_its_original_round(tmp_path, owner, damage):
    import sqlite3
    from contextlib import closing
    agent, repo, _, run = _round(tmp_path, owner, readonly=True)
    storage = agent.conversation_store.storage
    db_file = runtime_db_path(agent.home_paths.owner_home_dir)
    if damage == 'missing':
        with closing(sqlite3.connect(db_file)) as db, db:
            db.execute("DELETE FROM wake_meta WHERE key IN ('coverage', 'root_coverage')")
            db.execute("DELETE FROM wake_locators")
            db.execute("DELETE FROM wake_root_locators")
    elif damage == 'unknown':
        with closing(sqlite3.connect(db_file)) as db, db:
            db.execute("UPDATE wake_meta SET value='unknown' WHERE key IN ('coverage', 'root_coverage')")
    else:
        signal = WakeSignal.from_dict({'wake_signal_id':'wake-orphan','thread_id':run['thread_id'],
            'root_task_id':run['run_id'], 'reason':'scheduler_triggered'})
        register_task_locator(storage, replace(signal, urgency='normal'))
    _advance(agent, run['watchdog']['check_at'] + 1, ticks=5)
    assert _terminal(repo, run)['status'] == 'failed'
    assert not agent.delivery_service.sent


@pytest.mark.parametrize('owner', ['tui', 'feishu'])
def test_persistently_unreadable_wake_sends_one_owner_notice_and_resumes(tmp_path, monkeypatch, owner):
    import sqlite3
    from contextlib import closing
    agent, source, scope, notices = _setup(tmp_path, monkeypatch, owner)
    repo = agent.scheduler_repository
    run = _due_wait(agent, source, scope, '原坏件恢复对照')
    storage = agent.conversation_store.storage
    damaged = storage.wake_queue_dir / 'normal' / 'wake-review.json'
    put_kept(damaged, b'{')
    db_file = runtime_db_path(agent.home_paths.owner_home_dir)
    with closing(sqlite3.connect(db_file)) as db, db:
        db.execute("DELETE FROM wake_meta WHERE key IN ('coverage', 'root_coverage')")
    start = run['watchdog']['check_at'] + 1
    _advance(agent, start, ticks=4)
    current = repo.get_active_run(run['run_id'])
    assert current and current['status'] == 'waiting' and not current.get('cancel_requested_at')
    assert current['watchdog']['state'] == 'unknown' and not current['watchdog'].get('wake_read_failures')
    message, = notices()
    assert '有一条唤醒记录未核实' in message and run['run_id'] not in message
    assert kept_bytes(damaged) == b'{'
    kept_files.remove(damaged, missing_ok=True)
    _advance(agent, start + 3000, ticks=5)
    assert _terminal(repo, run)['status'] == 'failed'
    assert notices() == [message]
