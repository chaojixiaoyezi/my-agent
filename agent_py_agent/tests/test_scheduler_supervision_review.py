"""核验两种 owner 的工作流证据与停轮结清归属。"""
import pytest

from agent_py_agent.agent.scheduler.monitor_attention import round_workflow_run_id
from agent_py_agent.tests.test_scheduler_stall_watchdog import OWNERS, _round


@pytest.mark.parametrize('owner', OWNERS)
def test_pin_scan_sees_publication_inside_existing_current_epoch_directory(tmp_path, owner, monkeypatch):
    from agent_py_agent.agent.conversation.task_resources import (
        EVIDENCE_LIMIT_COUNT,
        round_workflow_head,
    )
    from agent_py_agent.agent.workflows.models import WorkflowRunRecord
    from agent_py_agent.agent.workflows.run_store import WorkflowRunStore

    agent, repo, _, run = _round(tmp_path, owner)
    epoch = EVIDENCE_LIMIT_COUNT + 2
    with repo._mutation_scope() as (state, admission):
        state['runs'][run['run_id']]['claim_epoch'] = epoch
        repo._write_store_unlocked(state, admission)
    store = WorkflowRunStore(agent.home_paths.owner_home_dir)
    current = round_workflow_run_id(run['run_id'], epoch)
    old = round_workflow_run_id(run['run_id'], 1)
    def publish(key, status):
        store.save_run(WorkflowRunRecord(key, 'example', agent.home_paths.owner_id, 'scheduled', status, 1., 2., 1000.))
    publish(old, 'succeeded')
    with store._lock(current):
        parent_stamp = store.run_dir(current).parent.stat().st_mtime_ns
        supervisor = agent.scheduler_service.round_supervision
        supervisor._check(repo.get_active_run(run['run_id']), run['watchdog']['check_at'] + 1)
    saved = repo.get_active_run(run['run_id'])
    assert saved['watchdog']['workflow_pin_scan']['before'] == 2
    publish(current, 'paused_for_resume')
    assert store.run_dir(current).parent.stat().st_mtime_ns == parent_stamp
    reads = []
    reader = WorkflowRunStore._publication_reader
    def count_read(self, key, *, timeout):
        reads.append(key)
        return reader(self, key, timeout=timeout)
    monkeypatch.setattr(WorkflowRunStore, '_publication_reader', count_read)
    waiting, cursor = round_workflow_head(agent, saved)
    assert waiting and current in cursor and old not in cursor
    assert reads.count(current) == 1 and len(reads) <= EVIDENCE_LIMIT_COUNT + 1


@pytest.mark.parametrize('owner', OWNERS)
def test_admin_settlement_cannot_mutate_deferred_active_watchdog_stop(tmp_path, owner):
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract
    from agent_py_agent.agent.scheduler.dispatch import settle_stale_cancellations
    from agent_py_agent.agent.scheduler.tool import ScheduleTool
    from agent_py_agent.tests.test_scheduler_stall_watchdog import (
        _child,
        _dead_pid,
        _legacy_cancelled,
    )

    agent, repo, job, run = _round(tmp_path, owner)
    actor = agent._current_run_params
    _legacy_cancelled(agent, _child(agent, run), pid=_dead_pid(), fresh_session_id=False)
    now = run['watchdog']['check_at'] + 1
    stopped = repo.update_round_check(run, {**run['watchdog'], 'claim_id': '', 'effects_possible': True,
        'original_claim_id': run.get('claim_id') or '', 'check_at': now}, cancel_at=now)
    assert stopped and stopped['cancel_initiated_by'] == 'system'
    service = agent.scheduler_service
    service.cancellation_handler(stopped)
    assert not service.round_supervision._finish(repo.get_active_run(run['run_id']), now,
                                                 stop={'error_code': 'SCHEDULER_LEASE_ACTIVE'})
    before = repo.get_active_run(run['run_id'])
    assert before.get('cancel_cleanup_confirmed') is False
    for apply in (False, True):
        item, = settle_stale_cancellations(agent, repo, older_than_seconds=0, apply=apply, now=now+1)
        assert not item['eligible'] and not item['settled']
        assert item['reason_code'] == error_contract('SCHEDULER_WATCHDOG_STOP_IN_PROGRESS').code == 'SCHEDULER_WATCHDOG_STOP_IN_PROGRESS'
        assert repo.get_active_run(run['run_id']) == before
    agent._current_run_params = actor
    tool = ScheduleTool(agent)
    assert tool.execute({'action': 'cancel', 'job_id': job['job_id'], 'expected_version': repo.get_job(job['job_id'])['version']}).ok
    assert tool.execute({'action': 'run_now', 'job_id': job['job_id']}).ok
    assert repo.get_active_run(run['run_id']) is None
