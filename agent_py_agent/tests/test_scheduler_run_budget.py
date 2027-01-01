"""定时轮次的主动截止：伪时钟、脚本模型、真实调度账本与子执行轮，外发只进内存。"""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runner.timeout_policy import get_task_timeout
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.conversation.background_delivery import flush_attention
from agent_py_agent.agent.conversation.channels import DeliveryContext, ReplyEnvelope
from agent_py_agent.agent.conversation.host_actor import actor_from_scope
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.runtime_db.operations import RuntimeConflictError
from agent_py_agent.agent.scheduler import watchdog
from agent_py_agent.agent.scheduler.effect_scope import (
    SchedulerEffectRejected,
    scheduler_effect_scope,
)
from agent_py_agent.agent.scheduler.policy import queue_expired
from agent_py_agent.agent.scheduler.repository import SchedulerRunFinish
from agent_py_agent.agent.scheduler.schedule import compute_next_run
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents.runner_start import reserve_runner_start
from agent_py_agent.tests._scheduler_delivery import RecordingDelivery

OWNERS = ('local/main', 'feishu/user')


def _case(tmp_path, owner):
    local = owner == OWNERS[0]
    provider, kind = owner.split('/')
    actor = 'local' if local else 'ou_synthetic'
    channel, conversation = ('tui', 'local') if local else ('feishu', 'oc_synthetic')
    agent = SimpleAgent(AgentConfig(model_backend='echo', my_agent_home=str(tmp_path / 'home'),
                                   my_agent_owner_provider=provider, my_agent_owner_kind=kind,
                                   my_agent_owner_id='main' if local else actor, enable_plugins=False), tmp_path)
    agent.scheduler_service.monitor_jitter_window_seconds = 0
    source = agent.conversation_store.threads.get_or_create({
        'channel': channel, 'channel_conversation_id': conversation, 'channel_user_id': actor,
        'canonical_user_id': actor, 'owner_id': agent.home_paths.owner_id,
        'owner_home': str(agent.home_paths.owner_home_dir)})
    attrs = {'conversation_thread_id': source.thread_id}
    agent._current_run_params = RunParams(request_id='setup', task_attributes=attrs)
    if not local:
        scope = SimpleNamespace(channel=channel, channel_conversation_id=conversation, channel_user_id=actor)
        attrs['host_channel_actor'] = {'channel': channel, 'conversation_id': conversation, 'actor_id': actor}
        agent._current_run_params.host_channel_actor = actor_from_scope(agent, scope, source.thread_id, 'setup')
    result = ScheduleTool(agent).execute({'action': 'create', 'name': '巡检', 'description': '合成监控说明',
                                          'prompt': '合成检查', 'schedule_kind': 'every', 'every_seconds': 600})
    assert result.ok, result
    repo = agent.scheduler_repository
    job, = repo.list_jobs()[0]
    agent.delivery_service = RecordingDelivery('not_applicable' if local else 'sent')
    return agent, repo, job


@pytest.mark.parametrize('channel, status', [('tui', 'not_applicable'), ('feishu', 'sent')])
def test_notice_recorder_separates_channel_capabilities_from_receipt(channel, status):
    delivery = RecordingDelivery(status)
    assert delivery.supports_proactive('feishu') is True
    assert delivery.supports_proactive('tui') is False
    assert delivery.supports_proactive('unregistered') is False
    assert delivery.supports_transcript(channel) is (channel == 'tui')
    assert not delivery.sent
    receipt = delivery.deliver(DeliveryContext(channel, 'synthetic'), ReplyEnvelope(content='合成提醒'))
    assert receipt.delivery_status == status
    assert delivery.sent == ['合成提醒']


def _job_runs(repo, job_id):
    rows, errors = repo._valid_runs(repo._store_snapshot())
    assert not errors
    return [r for r in rows if r['job_id'] == job_id]


def _child(agent, run, goal='已派发'):
    attrs = {'conversation_task_id': run['run_id'], 'conversation_thread_id': run['thread_id']}
    agent._current_run_params = RunParams(task_id=run['run_id'], request_id=run['run_id'], task_attributes=attrs)
    return agent.subagents.create_run(goal=goal, thought='合成', plan=['核对'], parent_id=run['run_id'],
                                      root_id=run['run_id'], attributes=attrs)


def _notices(agent, job):
    if agent.home_paths.owner_kind == 'user':
        return [t for t in agent.delivery_service.sent if t.startswith('监控「')]
    rows = agent.conversation_store.messages.recent(job['source_thread_id'], limit=50)
    return [r.content for r in rows if (r.metadata or {}).get('monitor_attention_notice')]


class _Script:
    name = 'synthetic-scheduler-budget'

    def __init__(self):
        self.prompts = []

    def generate(self, prompt, **kwargs):
        self.prompts.append(prompt)
        return ModelResponse(text='第一组完成，另有一组待核。', backend=self.name)


@pytest.fixture
def clock(monkeypatch):
    wall = [float(int(time.time()))]
    monkeypatch.setattr(time, 'time', lambda: wall[0])
    return wall


def _start(tmp_path, owner, clock, *, policy=None, missed=0):
    agent, repo, job = _case(tmp_path, owner)
    agent.backend = _Script()
    if policy:
        repo.update_job(job['job_id'], expected_version=job['version'], patch={'policy': policy})
        job = repo.get_job(job['job_id'])
    clock[0] = job['next_run_at'] + 1 + missed * job['schedule']['every_seconds']
    service = agent.scheduler_service
    service.enqueue_ready_runs(now=clock[0])
    run, = _job_runs(repo, job['job_id'])
    clock[0] = max(clock[0], run['dispatch_after'])
    service.enqueue_ready_runs(now=clock[0])
    signal = next(w for w in agent.conversation_store.wakes.pending() if w.root_task_id == run['run_id'])
    if not policy:
        # 输入是已预留的轮次，单独验证消费端，不能只因旧版本不识别新的策略字段而变红。
        with repo._mutation_scope() as (store, admission):
            store['runs'][run['run_id']]['run_timeout_seconds'] = 600
            repo._write_store_unlocked(store, admission)
    claim = service.claim_wake(signal, now=clock[0]).claim
    assert claim is not None
    repo.mark_run_running(claim.run_id, claim.claim_id, now=clock[0])
    return agent, repo, job, claim, signal


def _park(agent, claim, signal, clock):
    partial = agent.backend.generate(signal.metadata['scheduler_prompt']).text
    run = agent.scheduler_service.park_waiting(claim, response=partial, now=clock[0])
    agent.conversation_store.wakes.mark_handled(signal.wake_signal_id, now=clock[0])
    return run


@pytest.mark.parametrize('owner', OWNERS)
def test_overrun_has_one_partial_history_notice_and_next_dispatch(tmp_path, owner, clock):
    agent, repo, job, claim, signal = _start(tmp_path, owner, clock)
    worker = _child(agent, claim.run, '第二组')
    attempt = reserve_runner_start(agent.subagents, worker.id)
    running = agent.subagents.lifecycle.prepare_runner_attempt(worker.id, expected_attempt_id=attempt)
    assert running.status == 'RUNNING'
    run = _park(agent, claim, signal, clock)
    supervisor = agent.scheduler_service.round_supervision
    deadline = run['started_at'] + 600
    supervisor.provider_ready_at = lambda _: deadline + 1800
    clock[0] = deadline - 1
    supervisor._check(run, clock[0])
    assert not repo.get_active_run(claim.run_id).get('cancel_requested_at')
    clock[0] = deadline
    supervisor._scan_page(repo._claim_store_generation(), 4, clock[0])
    assert repo.get_active_run(claim.run_id) is None
    terminal, = repo.history(job_id=job['job_id'])[0]
    assert terminal['cancel_reason'] == 'SCHEDULER_RUN_BUDGET_EXHAUSTED'
    assert terminal['status'] in ('unknown', 'failed') and terminal['reexecutable'] is False
    assert deadline <= terminal['ended_at'] <= deadline + 5
    assert run['response'] in terminal['response'] and len(agent.backend.prompts) == 1
    assert agent.subagents.load(worker.id).status == 'CANCELLED'
    assert agent.conversation_store.tasks.load(claim.run_id).status == 'cancelled'
    flush_attention(agent, job['job_id'], now=clock[0])
    flush_attention(agent, job['job_id'], now=clock[0])
    notice, = _notices(agent, job)
    assert '时限' in notice and '未完成' in notice and '/' not in notice
    assert notice.count('。') == 1
    agent.scheduler_service.enqueue_ready_runs(now=clock[0])
    next_run, = _job_runs(repo, job['job_id'])
    assert next_run['trigger'] == 'due' and next_run['run_id'] != run['run_id']
    assert any(w.root_task_id == next_run['run_id'] for w in agent.conversation_store.wakes.pending())


def test_deadline_fences_creation_pending_activation_and_model_even_before_tick(tmp_path, clock):
    agent, repo, _, claim, _ = _start(tmp_path, OWNERS[0], clock)
    queued = _child(agent, claim.run, '已排队')
    pending = reserve_runner_start(agent.subagents, queued.id)
    clock[0] += 600
    with pytest.raises(RuntimeConflictError):
        agent.subagents.lifecycle.prepare_runner_attempt(queued.id, expected_attempt_id=pending)
    with pytest.raises(RuntimeConflictError):
        reserve_runner_start(agent.subagents, queued.id)
    with pytest.raises(RuntimeConflictError):
        _child(agent, claim.run, '迟到')
    with pytest.raises(SchedulerEffectRejected) as refused:
        with scheduler_effect_scope(agent, claim.run_id, 'late', kind='model'):
            pytest.fail('截止后仍进入模型')
    assert refused.value.error_code == 'SCHEDULER_RUN_BUDGET_EXHAUSTED'
    assert repo.get_active_run(claim.run_id)['status'] == 'running'


def test_child_timeout_clamps_to_remaining_budget_without_extending_shorter_role(tmp_path, clock):
    agent, repo, _, claim, _ = _start(tmp_path, OWNERS[1], clock)
    clock[0] += 595
    child = _child(agent, claim.run)
    assert get_task_timeout(child, 0, agent.config) == 5
    agent.config.runner_timeout_by_role = {'default': '2'}
    assert get_task_timeout(child, 0, agent.config) == 2
    agent.config.runner_timeout_by_role = {'default': 'off'}
    clock[0] += 4
    assert get_task_timeout(agent.subagents.load(child.id), 0, agent.config) == 1
    run = repo.get_active_run(claim.run_id)
    assert watchdog.check_at(run, repo.get_job(run['job_id']), compute_next_run) == clock[0] + 1


@pytest.mark.parametrize('owner', OWNERS)
def test_pending_missed_window_survives_queue_expiry_then_clears_only_on_done(tmp_path, owner, clock):
    policy = {'misfire': 'coalesce', 'queue_timeout_seconds': 15, 'run_timeout_seconds': 60}
    agent, repo, job, claim, signal = _start(tmp_path, owner, clock, policy=policy, missed=3)
    run = _park(agent, claim, signal, clock)
    clock[0] += 16
    assert not queue_expired(run, clock[0])
    assert run['run_deadline_at'] == run['started_at'] + 60
    clock[0] = run['run_deadline_at']
    service = agent.scheduler_service
    service.round_supervision._check(run, clock[0])
    saved = repo.get_job(job['job_id'])
    pending = saved['pending_rounds']['']
    assert pending['from_at'] == run['scheduled_for']
    assert pending['through_at'] >= run['started_at']
    assert pending['run_id'] == run['run_id']
    clock[0] = saved['next_run_at']
    service.enqueue_ready_runs(now=clock[0])
    later, = _job_runs(repo, job['job_id'])
    assert later['pending_rounds'] == pending
    clock[0] += 16
    service.enqueue_ready_runs(now=clock[0])
    assert repo.get_job(job['job_id'])['pending_rounds'][''] == pending
    clock[0] = repo.get_job(job['job_id'])['next_run_at']
    service.enqueue_ready_runs(now=clock[0])
    later, = _job_runs(repo, job['job_id'])
    again = next(w for w in agent.conversation_store.wakes.pending() if w.root_task_id == later['run_id'])
    assert pending['run_id'] in again.metadata['scheduler_prompt']
    approved = service.claim_wake(again, now=clock[0]).claim
    repo.mark_run_running(approved.run_id, approved.claim_id, now=clock[0])
    repo.finish_run(approved.run_id, approved.claim_id, SchedulerRunFinish(status='done', now=clock[0]))
    assert not repo.get_job(job['job_id']).get('pending_rounds')


def test_late_owner_of_active_claim_cannot_turn_timeout_into_success(tmp_path, clock):
    agent, repo, job, claim, _ = _start(tmp_path, OWNERS[0], clock)
    clock[0] += 601
    agent.scheduler_service.finish(claim, status='done', response='超时才到', now=clock[0])
    row, = repo.history(job_id=job['job_id'])[0]
    assert row.get('cancel_reason') == 'SCHEDULER_RUN_BUDGET_EXHAUSTED'
    assert row['status'] != 'done' and '超时才到' in row['response']
