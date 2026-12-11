"""使用原资产发布和调度账本验证新运行的引用解析。"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.monitor_adapter import save_monitor_binding
from agent_py_agent.agent.assets.revision_history import get_version
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.assets.workflow_store import (
    WorkflowDefinition,
    WorkflowStepSpec,
    WorkflowStore,
)
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.conversation.host_actor import actor_from_scope
from agent_py_agent.agent.scheduler.execution_policy import execution_definition_ref
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.tests.test_monitor_direct_model_scope import (
    FEISHU_USER,
    _owner_agent,
    _run_once,
)
from agent_py_agent.tests.test_scheduler_runtime import _Backend, _RetryDelivery


@pytest.fixture(params=['tui', 'feishu'])
def owner_agent(tmp_path, request):
    agent = _owner_agent(tmp_path, request.param)
    agent.backend = _Backend()
    agent.scheduler_service.monitor_jitter_window_seconds = 0
    channel = 'feishu' if request.param == 'feishu' else 'local'
    user = FEISHU_USER if channel == 'feishu' else 'synthetic'
    source = {'channel': channel, 'channel_conversation_id': 'oc_latest_synthetic', 'channel_user_id': user}
    thread = agent.conversation_store.threads.get_or_create({
        **source, 'canonical_user_id': user, 'owner_id': agent.home_paths.owner_id,
        'owner_home': str(agent.home_paths.owner_home_dir), 'cwd': str(tmp_path), 'now': 900,
    })
    agent._current_run_params = SimpleNamespace(request_id='latest-test', task_id='',
        task_attributes={'conversation_thread_id': thread.thread_id})
    if channel == 'feishu':
        agent._current_run_params.host_channel_actor = actor_from_scope(
            agent, SimpleNamespace(**source), thread.thread_id, 'latest-test')
    try:
        yield agent
    finally:
        agent.scheduler_service.monitor_pool.shutdown()


def save_script(agent, identifier, value, *, expected_revision=None):
    return ScriptStore(agent.home_paths.owner_home_dir).save_script(
        AssetDescriptor(id=identifier, kind='script', name=identifier, metadata={'effects': 'read_only'}),
        f'print(\'{{"value": "{value}"}}\')', expected_revision=expected_revision)


def save_workflow(agent, identifier, step, *, expected_revision=None):
    return WorkflowStore(agent.home_paths.owner_home_dir).save_workflow(
        WorkflowDefinition(AssetDescriptor(id=identifier, kind='workflow', name=identifier,
            owner_id=agent.home_paths.owner_id), (step,)), expected_revision=expected_revision)


def script_step(identifier):
    return WorkflowStepSpec('one', '执行', 'deterministic_script', script_id=identifier)


def create_monitor(agent, *, kind=None, identifier=None, location='job', skill_ids=None, delivery_mode='none'):
    fields = {'prompt': '合成检查', 'schedule_kind': 'every', 'every_seconds': 600,
              'anchor_at': 1000, 'timezone': 'UTC'}
    if kind:
        target = {'kind': kind, 'asset_id': identifier}
        if location == 'rule':
            fields = {'rules': [{'id': 'direct', 'name': '执行', 'use_llm': False, 'execution_target': target,
                'schedule': {'kind': 'every', 'every_seconds': 600, 'anchor_at': 1000, 'timezone': 'UTC'}}]}
        else:
            fields['execution_target'] = target
    with patch('agent_py_agent.agent.scheduler.tool.time.time', return_value=900):
        result = ScheduleTool(agent).execute({'action': 'create', 'name': '合成监控', 'description': '合成运行',
            'delivery': {'mode': delivery_mode}, **fields, **({'skill_ids': skill_ids} if skill_ids else {})})
    assert result.ok, result.output
    return agent.scheduler_repository.list_jobs()[0][0]


def scheduler_for(agent):
    channels = _RetryDelivery()
    agent.delivery_service = channels
    runtime = BackgroundMainAgentRuntime(agent=agent, store=agent.conversation_store, channels=channels)
    return BackgroundMainAgentScheduler({'runtime': runtime, 'store': agent.conversation_store,
                                         'scheduler_service': agent.scheduler_service})


@pytest.mark.parametrize(('kind', 'location'), [('script', 'job'), ('script', 'binding'),
                                               ('workflow', 'job'), ('workflow', 'rule')])
def test_next_monitor_round_reads_current_target(owner_agent, kind, location):
    home = owner_agent.home_paths.owner_home_dir
    old_script = save_script(owner_agent, 'target_script', 'old')
    identifier = 'target_script' if kind == 'script' else 'target_flow'
    old = old_script if kind == 'script' else save_workflow(owner_agent, identifier, script_step('target_script'))
    job = create_monitor(owner_agent, kind=kind, identifier=identifier, location=location)
    frozen = (job['rules'][0] if location == 'rule' else job)['execution_target']['execution_definition_ref']
    assert frozen == execution_definition_ref(kind, identifier, old)
    assert get_version(home, kind, identifier, 1)['execution_definition_ref'] == frozen['definition_sha256']
    if location == 'binding':
        save_monitor_binding(home, job['job_id'], execution_target={'kind': kind, 'asset_id': identifier},
                             pinned_version=1, upgrade_policy='follow_compatible')
    if kind == 'script':
        current = save_script(owner_agent, identifier, 'new', expected_revision=old['revision'])
    else:
        save_script(owner_agent, 'new_script', 'new')
        current = save_workflow(owner_agent, identifier, script_step('new_script'),
                                expected_revision=old.descriptor.revision)
    row = _run_once(owner_agent, scheduler_for(owner_agent))
    assert row['status'] == 'done', row
    assert row['structured_result']['output_data' if kind == 'script' else 'final_output'] == {'value': 'new'}
    assert row['target_start']['definition'] == execution_definition_ref(kind, identifier, current)
    assert row['execution_definition_ref'] == frozen
    assert not owner_agent.backend.prompts


@pytest.mark.parametrize('kind', ['script', 'workflow'])
@pytest.mark.parametrize('change', ['disabled', 'deleted'])
def test_monitor_rejects_unavailable_target_with_published_history(owner_agent, kind, change):
    home = owner_agent.home_paths.owner_home_dir
    identifier = 'x' * 128 if change == 'deleted' else f'target_{kind}'
    script_id = identifier if kind == 'script' else 'target_script'
    save_script(owner_agent, script_id, 'old')
    if kind == 'workflow':
        store = WorkflowStore(home)
        save_workflow(owner_agent, identifier, script_step(script_id))
    else:
        store = ScriptStore(home)
    create_monitor(owner_agent, kind=kind, identifier=identifier, delivery_mode='origin')
    if change == 'disabled':
        store.set_enabled(identifier, False)
    else:
        getattr(store, 'delete_' + kind)(identifier)
    assert get_version(home, kind, identifier, 1)
    scheduler = scheduler_for(owner_agent)
    owner_agent.delivery_service.status = 'sent'
    row = _run_once(owner_agent, scheduler)
    assert row['status'] == 'failed', row
    assert not owner_agent.backend.prompts
    if change == 'deleted':
        assert row['error_code'] == 'SCHEDULER_EXECUTION_TARGET_UNAVAILABLE'
        assert all(word in row['error_message'] for word in ('已删除', '另一个', '暂停'))
        assert row['target_start']['phase'] == 'not_started'
        notices = [envelope.content for context, envelope, _receipt in owner_agent.delivery_service.attempts
                   if context.idempotency_key.startswith('monitor-attention:')]
        assert len(notices) == 1
        assert all(word in notices[0] for word in ('已删除', '另一个', '暂停'))
    else:
        assert row['error_code'] in {'ASSET_DISABLED_BY_OWNER', 'TOOL_INVALID_ARGUMENTS'}
