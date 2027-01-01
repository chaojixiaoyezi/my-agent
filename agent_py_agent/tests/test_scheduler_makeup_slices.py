"""静默补跑的多个执行片共用原运行身份与正常收口。"""
import time

import pytest

from agent_py_agent.agent.conversation.background_delivery import (
    BackgroundDeliveryDependencies,
    FrozenOwnerDelivery,
    record_background_response,
)
from agent_py_agent.agent.conversation.channels import DeliveryContext
from agent_py_agent.agent.conversation.runtime import BackgroundRunRequest
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.tests.test_scheduler_runtime import _RetryDelivery
from agent_py_agent.tests.test_scheduler_stall_watchdog import (
    OWNERS,
    _advance,
    _case,
    _job_runs,
    _park_manual,
)


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('retry', [False, True])
def test_active_makeup_slice_keeps_its_text_without_publishing(tmp_path, owner, retry):
    agent, repo, anchor = _case(tmp_path, owner)
    now = time.time()
    job, _ = repo.create_job(SchedulerJobCreateRequest(name='多片补跑', prompt='检查', thread_id=anchor['source_thread_id'],
        creator=anchor['creator'], execution={'mode':'isolated'}, delivery={'mode':'origin'},
        schedule={'kind':'every','every_seconds':86400,'anchor_at':now+3*86400,'timezone':'UTC'}, now=now))
    old = _park_manual(agent, job, now)
    _advance(agent, old['watchdog']['check_at']+1, ticks=4)
    run, = [row for row in _job_runs(repo, job['job_id']) if row.get('makeup_for') == old['run_id']]
    service, store = agent.scheduler_service, agent.conversation_store
    service.enqueue_ready_runs(now=run['dispatch_after']+1)
    wake = next(w for w in store.wakes.pending() if w.root_task_id == run['run_id'])
    request = BackgroundRunRequest(thread_id=wake.thread_id, task_id=wake.root_task_id, reason=wake.reason,
                                  wake_signal={'wake_signal_id':wake.wake_signal_id})
    context = DeliveryContext(channel='feishu' if owner=='feishu-user' else 'internal',
        target='ou_st_user' if owner=='feishu-user' else job['thread_id'], thread_id=job['thread_id'])
    channels = _RetryDelivery()
    channels.status = 'sent' if owner=='feishu-user' else 'not_applicable'
    commit = record_background_response(BackgroundDeliveryDependencies(agent, store, channels, lambda _: 'active'),
        request, context, '等待子任务', deliver=True, delivery_reason='background_result', route_supports_transcript=True,
        local_transcript_only=owner=='tui-local-main',
        frozen_retry=FrozenOwnerDelivery('等待子任务', external_sent=False) if retry else None)
    assert not channels.attempts
    assert all('等待子任务' not in message.content for message in store.messages.recent(job['thread_id'], limit=0))
    assert commit.delivery_status == 'suppressed' and commit.content == '等待子任务'
