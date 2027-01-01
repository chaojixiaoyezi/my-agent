"""关闭认证处理提醒时，保留真实调度收据和其它故障的提醒。"""
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.capability.config import CapabilityConfig
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.tests.test_scheduler_run_budget import OWNERS, _case
from agent_py_agent.tests.test_scheduler_runtime import _Backend


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('work', ['precheck', 'tool'])
def test_disabled_action_keeps_other_failure_and_its_receipt(tmp_path, owner, work):
    agent, repo, job = _case(tmp_path, owner)
    agent.config.enable_tools = False
    agent.backend = _Backend()
    agent._capability_config_runtime_snapshot = SimpleNamespace(
        config=CapabilityConfig(background_user_action_notice_enabled=False))
    calls = []
    ref = 'cred_' + 'a' * 32

    # 三轮使用同一错误码和相同正文；只有中间一轮没有需处理的结构化事实。
    def reject(reference, request, send):
        calls.append(request.method)
        details = {'http_status': 401}
        if len(calls) != 2:
            details['credential_authentication'] = {
                'status': 'rejected', 'http_status': 401, 'record_updated': True,
                'user_action_required': True, 'credential_ref': reference, 'generation': len(calls)}
        return ToolHandlerOutcome('web_fetch', False, '合成拒绝', error_code='PERMISSION_BLOCKED',
                                  result_envelope=details), ()

    agent.tools.tools['web_fetch'].credential_authenticator = reject
    args = {'url': 'https://example.invalid/api', 'credential_ref': ref}
    patch = {'delivery': {'mode': 'local'}}
    if work == 'precheck':
        patch['precheck'] = {'tool_name': 'web_fetch', 'arguments': args}
    else:
        patch['rules'] = [{'id': 'probe', 'name': '合成检查', 'use_llm': False,
                           'tool': {'name': 'web_fetch', 'arguments': args}, 'schedule': job['schedule']}]
    job_id = job['job_id']
    repo.update_job(job_id, patch=patch, expected_version=job['version'])
    store = agent.conversation_store
    channels = agent.delivery_service
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=channels)
    scheduler = BackgroundMainAgentScheduler({'runtime': runtime, 'store': store,
                                              'scheduler_service': agent.scheduler_service})
    attempts, transcripts, states, receipts = [], [], [], []
    for _ in range(3):
        run = repo.reserve_manual_run(job_id)
        now = max(time.time(), run['dispatch_after']) + 1
        agent.scheduler_service.enqueue_ready_runs(now=now)
        wake = next(s for s in store.wakes.pending() if s.root_task_id == run['run_id'])
        scheduler.tick(now=now)
        assert store.wakes.pending_one(wake.wake_signal_id) is None
        assert store.tasks.load(run['run_id']).status == 'abandoned'
        history, errors = repo.history(job_id=job_id)
        assert not errors
        row = next(r for r in history if r['run_id'] == run['run_id'])
        assert (row['status'], row['delivery_status']) == ('failed', 'suppressed')
        assert row['error_code'] == ('SCHEDULER_PRECHECK_FAILED' if work == 'precheck' else 'PERMISSION_BLOCKED')
        receipts.append(row['delivery_reason'])
        current = repo.get_job(job_id)
        assert current['status'] == 'active' and 'precheck_checkpoint' not in current
        states.append(current.get('attention') or {})
        attempts.append(len(channels.sent))
        rows = store.messages.recent(job['source_thread_id'], limit=50)
        transcripts.append(sum(bool((r.metadata or {}).get('monitor_attention_notice')) for r in rows))

    assert calls == ['GET'] * 3 and not agent.backend.prompts
    assert (attempts, transcripts) == ([0, 1, 1], [0, 1, 1] if owner == 'local/main' else [0, 0, 0])
    assert receipts == ['required_action_superseded',
                        'precheck_failed' if work == 'precheck' else 'tool_only_internal_result',
                        'required_action_superseded']
    assert not any(states[0].get(k) for k in ('episode', 'notices', 'last_sent'))
    assert states[1]['episode']['count'] == 1 and states[1]['last_sent']['event'] == 'first_failure'
    assert states[2]['episode'] == states[1]['episode'] and states[2]['last_sent'] == states[1]['last_sent']
    assert not states[2]['notices']
