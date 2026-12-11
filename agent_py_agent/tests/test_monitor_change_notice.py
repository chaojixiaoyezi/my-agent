"""监控逻辑提交后，原 owner 的通知在重试与重启时只送达一次。"""
import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter import feishu
from agent_py_agent.agent.conversation.background_delivery import (
    flush_attention,
    send_attention_notices,
)
from agent_py_agent.agent.conversation.host_actor import actor_from_scope
from agent_py_agent.agent.conversation.message_stream import read_background_response_page
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.delivery import DeliveryService, build_default_channel_registry
from agent_py_agent.agent.scheduler.monitor_attention import (
    apply_attention,
    pending_attention_notices,
)
from agent_py_agent.agent.scheduler.monitor_state import MonitorAssetChange, read_description_block
from agent_py_agent.agent.scheduler.repository import SchedulerRepository
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.agent.settings import AgentConfig


@pytest.fixture(name='notice_case', params=('local', 'feishu'))
def monitor_owner_case(tmp_path, monkeypatch, request):
    channel = request.param
    config = AgentConfig(model_backend='echo', enable_plugins=False, my_agent_home=str(tmp_path / 'home'),
                         my_agent_owner_provider=channel, my_agent_owner_kind='main' if channel == 'local' else 'user',
                         my_agent_owner_id='main' if channel == 'local' else 'ou_notice')
    agent = SimpleAgent(config, tmp_path)
    scope = SimpleNamespace(channel=channel, channel_conversation_id='oc_notice', channel_user_id='ou_notice')
    thread = agent.conversation_store.threads.get_or_create({**vars(scope), 'canonical_user_id': 'ou_notice',
        'owner_id': agent.home_paths.owner_id, 'owner_home': str(agent.home_paths.owner_home_dir)})
    agent._current_run_params = SimpleNamespace(request_id='req_notice', task_id='',
        task_attributes={'conversation_thread_id': thread.thread_id})
    if channel == 'feishu':
        agent._current_run_params.host_channel_actor = actor_from_scope(agent, scope, thread.thread_id, 'req_notice')
    case = SimpleNamespace(agent=agent, tool=ScheduleTool(agent))
    created = case.tool.execute({'action': 'create', 'name': '合成巡检', 'prompt': '检查主数据', 'description': '原始描述',
                                 'schedule_kind': 'every', 'every_seconds': 600})
    assert created.ok, created.output
    case.job = agent.scheduler_repository.get_job(json.loads(created.output)['job']['job_id'])
    case.calls = []

    def api(_method, _path, body, _token):
        case.calls.append(body)
        return {'code': 0, 'data': {'message_id': 'om_notice'}}

    monkeypatch.setattr(feishu, '_feishu_msg_api_with_retry', api)

    def reopen_delivery():
        registry = build_default_channel_registry(config)
        if channel == 'feishu':
            adapter = feishu.FeishuAdapter({'feishu_session_lock_enabled': False})
            monkeypatch.setattr(adapter, '_get_tenant_access_token', lambda: 'fixture')
            registry.register_adapter(channel, adapter, capabilities=registry.capabilities_for(channel))
        case.agent.delivery_service = DeliveryService(registry)

    case.reopen_delivery = reopen_delivery
    reopen_delivery()
    yield case
    case.agent.scheduler_service.monitor_pool.shutdown()


def edit(case, action, **fields):
    job = case.agent.scheduler_repository.get_job(case.job['job_id'])
    result = case.tool.execute({'action': action, 'job_id': job['job_id'], 'expected_version': job['version'], **fields})
    assert result.ok, result.output
    return json.loads(result.output)['job']


@pytest.mark.parametrize('source', ('foreground', 'background'))
def test_logic_notice_survives_restart_at_delivery_boundary(notice_case, source):
    case = notice_case
    repo, job = case.agent.scheduler_repository, case.job
    assert not pending_attention_notices(job)
    description = '改为检查备用数据。\n第二段不进入提醒。'
    if source == 'foreground':
        edit(case, 'update', prompt='检查备用数据', description=description)
    else:
        repo.update_job(job['job_id'], patch={'prompt': '检查备用数据'}, expected_version=job['version'],
                        asset_change=MonitorAssetChange(description=description, require_description=True,
                                                        change_summary='主数据 → 备用数据'))
    stored = repo.get_job(job['job_id'])
    pending = pending_attention_notices(stored)
    assert len(pending) == 1
    notice = pending[0]
    block = read_description_block(repo.root, job['job_id'], owner=repo.owner)
    for fragment in (job['name'], job['alias'], block['history'][-1]['summary'], '改为检查备用数据。', '「改回去」'):
        assert fragment in notice['text']
    assert '第二段' not in notice['text']
    assert send_attention_notices(case.agent, stored) == {notice['notice_id']: 'sent'}
    # 发送成功后、账本确认前退出。重新打开调度账本与渠道持久回执。
    case.reopen_delivery()
    owner = repo.owner
    reopened = SchedulerRepository(repo.root, owner_provider=owner['provider'], owner_kind=owner['kind'],
                                   owner_id=owner['id'], conversation_store=case.agent.conversation_store)
    case.agent.scheduler_repository = reopened
    assert flush_attention(case.agent, job['job_id'])
    assert flush_attention(case.agent, job['job_id'])
    assert not pending_attention_notices(reopened.get_job(job['job_id']))
    if owner['provider'] == 'local':
        page, cursor, ok = read_background_response_page(case.agent.conversation_store, job['source_thread_id'])
        assert ok and [row['content'] for row in page] == [notice['text']]
        assert read_background_response_page(case.agent.conversation_store, job['source_thread_id'], after=cursor)[0] == []
    else:
        assert len(case.calls) == 1
        assert case.calls[0]['uuid'] and notice['text'] in case.calls[0]['content']


def test_non_logic_edits_are_quiet_and_failure_policy_is_logic(notice_case):
    case = notice_case
    for action, fields in [('pause', {}), ('resume', {}), ('update', {'name': '合成改名'}),
                           ('update', {'description': '仅完善说明'})]:
        edit(case, action, **fields)
        assert not pending_attention_notices(case.agent.scheduler_repository.get_job(case.job['job_id']))
    edit(case, 'update', policy={'failure_pause_after': 2}, description='连续两次失败则暂停。')
    assert len(pending_attention_notices(case.agent.scheduler_repository.get_job(case.job['job_id']))) == 1


def test_paused_owner_tick_delivers_edit_without_a_scheduled_round(notice_case):
    from agent_py_agent.agent.conversation import (
        BackgroundMainAgentRuntime,
        BackgroundMainAgentScheduler,
    )

    case = notice_case
    agent, job = case.agent, case.job
    edit(case, 'pause')
    edit(case, 'update', prompt='检查第二个来源', description='使用第二个来源')
    store = agent.conversation_store
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=agent.delivery_service)
    scheduler = BackgroundMainAgentScheduler({'runtime': runtime, 'store': store, 'scheduler_service': agent.scheduler_service})
    agent.scheduler_service.enqueue_ready_runs()
    scheduler.tick()
    worker = agent.scheduler_service.round_supervision.future
    if worker is not None:
        worker.result(timeout=10)
    scheduler.tick()
    assert not pending_attention_notices(agent.scheduler_repository.get_job(job['job_id']))
    assert agent.scheduler_repository.history(job_id=job['job_id'])[0] == []
    if job['owner']['provider'] == 'local':
        page, _, ok = read_background_response_page(store, job['source_thread_id'])
        assert ok and len(page) == 1 and '使用第二个来源' in page[0]['content']
    else:
        assert len(case.calls) == 1 and '使用第二个来源' in case.calls[0]['content']


def test_pending_revisions_and_decisions_survive_round_settlement(notice_case):
    case = notice_case
    for index in range(10):
        edit(case, 'update', prompt=f'合成变化 {index}', description=f'合成说明 {index}')
    job = case.agent.scheduler_repository.get_job(case.job['job_id'])
    decision = {'event': 'stall_escalation', 'notice_id': 'decision', 'status': 'pending', 'attempts': 0}
    job.setdefault('attention', {}).setdefault('notices', []).append(decision)
    updated = apply_attention(job, {'run_id': 'srun_fixture', 'status': 'done', 'trigger': 'due'}, now=1000)
    assert len({row['notice_id'] for row in pending_attention_notices(updated)}) == 10
    assert decision in updated['attention']['notices']


def test_host_change_without_supplied_description_uses_the_new_definition(notice_case):
    repo, job = notice_case.agent.scheduler_repository, notice_case.job
    changed = repo.update_job(job['job_id'], patch={'prompt': '从备用来源检查'}, expected_version=job['version'],
                              asset_change=MonitorAssetChange())
    block = read_description_block(repo.root, job['job_id'])
    assert '从备用来源检查' in block['text']
    notice, = pending_attention_notices(changed)
    assert block['history'][-1]['summary'] in notice['text']
