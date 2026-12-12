"""按每个已认证目的地投递及重试监控提醒，包括需要本人决定的合并提醒。"""
import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.background_delivery import flush_attention
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.scheduler.monitor_attention import (
    apply_attention,
    queue_wake_read_decision,
)
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.agent.user_space.identity_store import (
    ProviderIdentityRecord,
)
from agent_py_agent.tests.support.home_records import seed_provider_identity
from agent_py_agent.tests.test_scheduler_attention_routes import _pending, _second
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import OWNERS, _case


def _destinations(agent, job):
    home = agent.home_paths
    source = agent.conversation_store.threads.require(job['source_thread_id'])
    if home.owner_kind == 'user':
        actor = source.channel_bindings[0].channel_user_id
        seed_provider_identity(home, ProviderIdentityRecord(provider='feishu', provider_subject_id=actor,
                                                           owner_kind='user', owner_id=actor))
        target = agent.conversation_store.threads.get_or_create({'channel': 'tui', 'channel_conversation_id': 'desk',
            'channel_user_id': 'desk', 'canonical_user_id': 'desk', 'owner_id': home.owner_id,
            'owner_home': str(home.owner_home_dir)})
    else:
        target = agent.conversation_store.threads.resolve(channel='feishu', channel_conversation_id='oc_private',
                                                         channel_user_id='ou_admin')
    directory = json.loads(ScheduleTool(agent).execute({'action': 'delivery_targets'}).output)['delivery_targets']
    row = next(row for row in directory if row['thread_id'] == target.thread_id)
    return source, target, {'target_kind': 'channel_binding', 'binding_id': row['binding_id']}


def _enqueue(repo, job, event, now):
    def update(current):
        run = {'run_id': 'srun_event', 'status': 'failed', 'error_code': 'SYNTHETIC_FAILURE'}
        if event == 'decision':
            return queue_wake_read_decision(current, run, now)
        if event == 'uncertain':
            run.update(status='unknown', error_code='SCHEDULER_RUN_OUTCOME_UNKNOWN')
        if event == 'recovered':
            current = apply_attention(current, run, now=now-1)
            current['attention']['notices'].clear()
            run = {'run_id': 'srun_recovery', 'status': 'done'}
        return apply_attention(current, run, now=now)
    repo.update_job_attention(job['job_id'], update, now=now)


def _flush(agent, job, event, now):
    if event == 'decision':
        agent.scheduler_service.round_supervision._flush(now)
    else:
        assert flush_attention(agent, job['job_id'], now=now)


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('event', ['failure', 'recovered', 'uncertain', 'decision'])
@pytest.mark.parametrize('include_origin', [False, True])
def test_explicit_destinations_only_retry_the_unfinished_destination(tmp_path, owner, event, include_origin):
    agent, repo, job = _case(tmp_path, owner)
    source, target, spec = _destinations(agent, job)
    policy = {'mode': 'multi', 'targets': [spec, spec], 'include_origin': include_origin}
    job = repo.update_job(job['job_id'], patch={'delivery': policy}, expected_version=job['version'])
    _enqueue(repo, job, event, 100)
    calls = []
    def deliver(context, envelope):
        calls.append((context.thread_id, context.idempotency_key))
        if context.thread_id == target.thread_id and sum(t == target.thread_id for t, _ in calls) == 1:
            return SimpleNamespace(delivery_status='failed')
        return SimpleNamespace(delivery_status='sent' if context.channel == 'feishu' else 'not_applicable')
    agent.delivery_service = SimpleNamespace(deliver=deliver)
    _flush(agent, job, event, 100)
    # 飞书后台执行线程的来源路由也可以把原线程交给发送服务，实际目的地始终是本人。
    origins = {source.thread_id, job['thread_id']}
    assert [t for t, _ in calls].count(target.thread_id) == 1
    assert sum(t in origins for t, _ in calls) == int(include_origin)
    assert repo.get_job(job['job_id'])['attention']['notices']
    restarted = SimpleAgent(agent.config, agent.root)
    restarted.delivery_service = agent.delivery_service
    _flush(restarted, job, event, 161)
    _flush(restarted, job, event, 225)
    target_keys = [k for t, k in calls if t == target.thread_id]
    assert len(target_keys) == 2 and target_keys[0] == target_keys[1]
    origin_keys = [k for t, k in calls if t in origins]
    assert len(origin_keys) == int(include_origin) and not set(origin_keys).intersection(target_keys)
    assert not restarted.scheduler_repository.get_job(job['job_id'])['attention']['notices']


@pytest.mark.parametrize('owner', OWNERS)
def test_explicit_origin_alias_is_one_destination(tmp_path, owner):
    agent, repo, job = _case(tmp_path, owner)
    source, _, _ = _destinations(agent, job)
    targets = json.loads(ScheduleTool(agent).execute({'action': 'delivery_targets'}).output)['delivery_targets']
    source_row = next(row for row in targets if row['thread_id'] == source.thread_id)
    policy = {'mode': 'multi', 'targets': [{'target_kind': 'channel_binding', 'binding_id': source_row['binding_id']}],
              'include_origin': True}
    repo.update_job(job['job_id'], patch={'delivery': policy}, expected_version=job['version'])
    _enqueue(repo, job, 'decision', 100)
    agent.scheduler_service.round_supervision._flush(100)
    assert len(agent.delivery_service.sent) == 1
    assert not repo.get_job(job['job_id'])['attention']['notices']


@pytest.mark.parametrize('owner', OWNERS)
def test_attention_for_explicit_targets_survives_ordinary_result_delivery(tmp_path, owner):
    agent, repo, job = _case(tmp_path, owner)
    _, _, spec = _destinations(agent, job)
    job = repo.update_job(job['job_id'], patch={'delivery': {'mode': 'bound', 'targets': [spec]}},
                          expected_version=job['version'])
    failed = apply_attention(job, {'run_id': 'srun_failed', 'status': 'failed', 'delivery_status': 'sent'}, now=100)
    recovered = apply_attention(failed, {'run_id': 'srun_done', 'status': 'done', 'delivery_status': 'sent'}, now=101)
    assert [item['event'] for item in recovered['attention']['notices']] == ['first_failure', 'recovered']


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('event', ['failure', 'decision'])
def test_lost_explicit_target_never_redirects_to_an_unverified_origin(tmp_path, owner, event):
    agent, repo, job = _case(tmp_path, owner)
    source, target, spec = _destinations(agent, job)
    job = repo.update_job(job['job_id'], patch={'delivery': {'mode': 'bound', 'targets': [spec]}},
                          expected_version=job['version'])
    _enqueue(repo, job, event, 100)
    agent.conversation_store.storage.thread_path(target.thread_id).unlink()
    if owner == 'feishu-user':
        # 保留原会话文件，但当前绑定已经指向另一个 owner。
        binding = source.channel_bindings[0]
        agent.conversation_store.threads._create({'channel': binding.channel,
            'channel_conversation_id': binding.channel_conversation_id, 'channel_user_id': binding.channel_user_id,
            'canonical_user_id': 'other', 'owner_id': 'providers/feishu/users/other', 'owner_home': str(tmp_path / 'other')})
    _flush(agent, job, event, 100)
    assert not agent.delivery_service.sent
    notice, = repo.get_job(job['job_id'])['attention']['notices']
    assert notice['last_status'] == 'no_route'


@pytest.mark.parametrize('owner', OWNERS)
def test_shared_decision_groups_only_the_jobs_for_that_recipient(tmp_path, owner):
    agent, repo, first = _case(tmp_path, owner)
    _, target, spec = _destinations(agent, first)
    second = _second(agent, first, same_thread=True)
    for job, include_origin in ((first, False), (second, True)):
        repo.update_job(job['job_id'], expected_version=job['version'],
                        patch={'delivery': {'mode': 'bound', 'targets': [spec], 'include_origin': include_origin}})
        _pending(repo, job, 100)
    receipts = []

    def deliver(context, envelope):
        receipts.append((context.thread_id, context.idempotency_key, envelope.content))
        return SimpleNamespace(delivery_status='sent')

    agent.delivery_service.deliver = deliver
    agent.scheduler_service.round_supervision._flush(100)
    assert len(receipts) == 2
    shared, = [text for thread, _, text in receipts if thread == target.thread_id]
    origin, = [text for thread, _, text in receipts if thread != target.thread_id]
    assert first['name'] in shared and second['name'] in shared
    assert first['name'] not in origin and second['name'] in origin
    assert len({key for _, key, _ in receipts}) == 2
    assert all(not repo.get_job(job['job_id'])['attention']['notices'] for job in (first, second))


@pytest.mark.parametrize('owner', OWNERS)
def test_toggling_origin_while_another_destination_retries_keeps_its_receipt(tmp_path, owner):
    agent, repo, job = _case(tmp_path, owner)
    _, target, spec = _destinations(agent, job)
    deliveries = []

    def deliver(context, envelope):
        deliveries.append(context.thread_id)
        if context.thread_id == target.thread_id and deliveries.count(target.thread_id) <= 2:
            return SimpleNamespace(delivery_status='failed')
        return SimpleNamespace(delivery_status='sent')

    agent.delivery_service.deliver = deliver
    for attempt, include_origin in enumerate((True, False, True)):
        job = repo.get_job(job['job_id'])
        repo.update_job(job['job_id'], expected_version=job['version'],
                        patch={'delivery': {'mode': 'bound', 'targets': [spec], 'include_origin': include_origin}})
        if attempt == 0:
            _enqueue(repo, job, 'failure', 100)
        _flush(agent, job, 'failure', 100 + 61 * attempt)
    assert deliveries.count(target.thread_id) == 3
    assert len(deliveries) == 4
    assert not repo.get_job(job['job_id'])['attention']['notices']


@pytest.mark.parametrize('owner', OWNERS)
def test_same_chat_rebind_keeps_attention_destination(tmp_path, owner):
    from agent_py_agent.agent.scheduler.delivery_policy import available_delivery_targets
    from agent_py_agent.agent.user_space.admin_channel_identity import bind_admin_channel_identity

    agent, repo, job = _case(tmp_path, owner)
    source, target, spec = _destinations(agent, job)
    if owner == 'feishu-user':
        target = source
        spec['binding_id'] = next(row['binding_id'] for row in available_delivery_targets(agent)
                                  if row['thread_id'] == source.thread_id)
    job = repo.update_job(job['job_id'], patch={'delivery': {'mode': 'bound', 'targets': [spec]}},
                          expected_version=job['version'])
    _enqueue(repo, job, 'failure', 100)
    actor = target.channel_bindings[0].channel_user_id
    if owner == 'feishu-user':
        seed_provider_identity(agent.home_paths, ProviderIdentityRecord(
            provider='feishu', provider_subject_id=actor, owner_kind='user', owner_id=actor))
    else:
        bind_admin_channel_identity(agent.home_paths.root, 'feishu', actor, now=456)
    deliveries = []
    def deliver(context, envelope):
        deliveries.append((context.channel, context.target, context.thread_id))
        return SimpleNamespace(delivery_status='sent')
    agent.delivery_service.deliver = deliver
    _flush(agent, job, 'failure', 100)
    assert deliveries == [('feishu', actor, target.thread_id)]
    assert not repo.get_job(job['job_id'])['attention']['notices']


@pytest.mark.parametrize('owner', OWNERS)
def test_missing_origin_uses_only_verified_primary(tmp_path, owner):
    from agent_py_agent.agent.scheduler.dispatch import _AttentionWake
    from agent_py_agent.tests.test_scheduler_str3_review import _attention_wakes

    agent, repo, job = _case(tmp_path, owner)
    store, home = agent.conversation_store, agent.home_paths
    source, _, _ = _destinations(agent, job)
    if owner == 'tui-local-main':
        channel, actor, chat = 'chat', 'local-agent', 'default'
    else:
        channel, actor, chat = 'feishu', source.channel_bindings[0].channel_user_id, 'oc_primary'
    primary = store.threads.get_or_create({'channel': channel, 'channel_conversation_id': chat,
        'channel_user_id': actor, 'canonical_user_id': actor, 'owner_id': home.owner_id,
        'owner_home': str(home.owner_home_dir)})
    store.threads.get_or_create({'channel': 'feishu', 'channel_conversation_id': 'oc_other',
        'channel_user_id': 'ou_other', 'canonical_user_id': 'ou_other', 'owner_id': home.owner_id,
        'owner_home': str(home.owner_home_dir)})
    _enqueue(repo, job, 'failure', 100)
    store.storage.thread_path(source.thread_id).unlink()
    publisher = _AttentionWake(job['job_id'])
    publisher.publish(agent.scheduler_service)
    signal, = _attention_wakes(store)
    assert signal.thread_id == primary.thread_id
    targets = []
    def deliver(context, envelope):
        targets.append((context.thread_id, context.target))
        return SimpleNamespace(delivery_status='sent' if channel == 'feishu' else 'not_applicable')
    agent.delivery_service.deliver = deliver
    assert flush_attention(agent, job['job_id'], expected_thread_id=signal.thread_id)
    assert targets == [(primary.thread_id, actor if channel == 'feishu' else primary.thread_id)]
    assert not repo.get_job(job['job_id'])['attention']['notices']
