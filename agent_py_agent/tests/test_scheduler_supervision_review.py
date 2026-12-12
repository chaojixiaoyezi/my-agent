"""核验两种 owner 的工作流证据与停轮结清归属。"""
import pytest

from agent_py_agent.tests.test_scheduler_stall_watchdog import OWNERS, _round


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
