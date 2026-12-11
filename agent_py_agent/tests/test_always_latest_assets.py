"""使用原资产发布和调度账本验证新运行的引用解析。"""

import hashlib
from dataclasses import replace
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
from agent_py_agent.agent.capability.package_snapshot import CapabilityPackageSnapshot
from agent_py_agent.agent.capability.skill_snapshot import SkillSnapshot
from agent_py_agent.agent.capability_package_manifest import CapabilityFile
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.conversation.host_actor import actor_from_scope
from agent_py_agent.agent.scheduler.execution_policy import execution_definition_ref
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.agent.tooling.workflows_tool import WorkflowsTool
from agent_py_agent.agent.workflows.engine import WorkflowEngine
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
    from agent_py_agent.agent.scheduler.tool import _run_projection
    # history 给模型看的是这一轮实际用的定义，不是建监控时的旧引用。
    assert _run_projection(row)['execution_definition_ref'] == execution_definition_ref(kind, identifier, current)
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


def write_skill(agent, text):
    path = agent.home_paths.owner_home_dir / 'skills' / 'latest-synthetic' / 'SKILL.md'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'---\nname: latest-synthetic\ndescription: 合成方法\n---\n{text}\n', encoding='utf-8')
    return path


@pytest.mark.parametrize('reload_catalog', [False, True])
def test_next_monitor_wake_uses_current_skill(owner_agent, reload_catalog):
    write_skill(owner_agent, 'old')
    job = create_monitor(owner_agent, skill_ids=['latest-synthetic'])
    frozen = job['skill_refs'][0]['content_sha256']
    path = write_skill(owner_agent, 'new')
    current = hashlib.sha256(path.read_bytes()).hexdigest()
    assert current != frozen
    if reload_catalog:
        owner_agent.skills_service.clear_cache()
    wake_ids = owner_agent.scheduler_service.enqueue_ready_runs(now=1000)
    history, _ = owner_agent.scheduler_repository.history(job_id=job['job_id'])
    assert wake_ids, [row['error_code'] for row in history]
    signal = owner_agent.conversation_store.wakes.pending()[0]
    assert signal.metadata['scheduler_skill_refs'][0]['content_sha256'] == current
    snapshot = snapshot_for_refs(owner_agent, signal.metadata['scheduler_skill_refs'])
    assert 'new' in snapshot.read_body(signal.metadata['scheduler_skill_refs'][0]['stable_id'])
    assert owner_agent.scheduler_repository.get_job(job['job_id'])['skill_refs'][0]['content_sha256'] == frozen


def snapshot_for_refs(agent, refs):
    base = agent._current_run_params
    agent._current_run_params = SimpleNamespace(task_attributes={'skill_snapshot_refs': refs})
    try:
        return agent.skill_snapshot_for_run_scope(agent.effective_workspace_root)
    finally:
        agent._current_run_params = base


@pytest.mark.parametrize('reload_catalog', [False, True])
def test_pending_monitor_uses_skill_edited_before_start(owner_agent, reload_catalog):
    from agent_py_agent.agent.tooling.runtime_contracts import ProviderToolCapability

    owner_agent.backend.probe_tool_capability = lambda: ProviderToolCapability(
        provider='synthetic', endpoint='local://test', model='test', stream=False,
        native_supported=True, evidence='synthetic')
    write_skill(owner_agent, 'old')
    job = create_monitor(owner_agent, skill_ids=['latest-synthetic'])
    owner_agent.scheduler_service.enqueue_ready_runs(now=1000)
    signal, = owner_agent.conversation_store.wakes.pending()
    assert signal.metadata['scheduler_skill_refs'] == job['skill_refs']

    path = write_skill(owner_agent, 'new')
    current = hashlib.sha256(path.read_bytes()).hexdigest()
    if reload_catalog:
        owner_agent.skills_service.clear_cache()
    scheduler_for(owner_agent).tick(now=1001)

    rows, errors = owner_agent.scheduler_repository.history(job_id=job['job_id'])
    assert errors == [] and len(rows) == 1, rows
    assert rows[0]['status'] == 'done', rows[0]['error_code']
    assert rows[0]['skill_refs'][0]['content_sha256'] == current
    assert len(owner_agent.backend.prompts) == 1
    assert owner_agent.scheduler_repository.get_job(job['job_id'])['skill_refs'] == job['skill_refs']


@pytest.mark.parametrize('change', ['disabled', 'deleted'])
@pytest.mark.parametrize('already_woken', [False, True])
def test_monitor_refuses_missing_or_disabled_skill(owner_agent, change, already_woken):
    path = write_skill(owner_agent, 'old')
    job = create_monitor(owner_agent, skill_ids=['latest-synthetic'])
    if already_woken:
        assert owner_agent.scheduler_service.enqueue_ready_runs(now=1000)
    if change == 'disabled':
        path.write_text(path.read_text(encoding='utf-8').replace('description:', 'enabled: false\ndescription:'),
                        encoding='utf-8')
    else:
        path.unlink()
    assert owner_agent.scheduler_service.enqueue_ready_runs(now=1000) == []
    history, errors = owner_agent.scheduler_repository.history(job_id=job['job_id'])
    assert not errors and history[0]['error_code'] == 'SCHEDULER_SKILL_NOT_AVAILABLE'

@pytest.mark.parametrize('changed_activation', [False, True])
def test_monitor_package_content_and_activation_are_checked_separately(owner_agent, monkeypatch, changed_activation):
    package = CapabilityPackageSnapshot(
        'synthetic-package', '1.0.0', '', '', (), 'README.md', 'a' * 64, 'b' * 64,
        (CapabilityFile('README.md', 'c' * 64),), lambda _path: b'synthetic',
    )
    snapshot = SkillSnapshot((), (), '', owner_agent.home_paths.owner_id, '', (package,))
    monkeypatch.setattr(owner_agent, 'current_skill_snapshot', lambda: snapshot)
    job = create_monitor(owner_agent, skill_ids=[package.stable_id])
    current = replace(package, package_sha256='d' * 64,
                      activation_id='e' * 64 if changed_activation else package.activation_id)
    snapshot = replace(snapshot, packages=(current,))
    wake_ids = owner_agent.scheduler_service.enqueue_ready_runs(now=1000)
    if changed_activation:
        assert wake_ids == []
        rows, errors = owner_agent.scheduler_repository.history(job_id=job['job_id'])
        assert not errors and rows[0]['error_code'] == 'SCHEDULER_SKILL_SNAPSHOT_STALE'
    else:
        assert len(wake_ids) == 1
        assert owner_agent.conversation_store.wakes.pending()[0].metadata['scheduler_skill_refs'] == [current.to_ref()]


def test_next_scheduled_and_foreground_workflow_use_current_script(owner_agent):
    home = owner_agent.home_paths.owner_home_dir
    old = save_script(owner_agent, 'step_script', 'old')
    save_workflow(owner_agent, 'script_parent', script_step('step_script'))
    job = create_monitor(owner_agent, kind='workflow', identifier='script_parent')
    publication = get_version(home, 'workflow', 'script_parent', 1)
    assert publication['pins']['scripts']['step_script']['version'] == 1
    assert job['execution_target']['execution_definition_ref']['definition_sha256'] == publication['execution_definition_ref']
    save_script(owner_agent, 'step_script', 'new', expected_revision=old['revision'])
    result = WorkflowsTool(home, owner_id=owner_agent.home_paths.owner_id).execute(
        {'action': 'run', 'workflow_id': 'script_parent'})
    assert result.ok, result.output
    assert '"new"' in result.output
    row = _run_once(owner_agent, scheduler_for(owner_agent))
    assert row['status'] == 'done', row
    assert row['structured_result']['final_output'] == {'value': 'new'}
    assert row['target_start']['definition'] == job['execution_target']['execution_definition_ref']
    explicit = WorkflowsTool(home, owner_id=owner_agent.home_paths.owner_id).execute(
        {'action': 'run', 'workflow_id': 'script_parent', 'version': 1})
    assert explicit.ok and explicit.result_envelope['final_output'] == {'value': 'old'}
    assert 'version' not in WorkflowsTool.model_spec.input_schema['properties']


@pytest.mark.parametrize('selector', ['definition_version', 'pinned_definition_ref'])
def test_next_parent_run_uses_current_child(owner_agent, selector):
    home = owner_agent.home_paths.owner_home_dir
    save_script(owner_agent, 'old_child_script', 'old')
    save_script(owner_agent, 'new_child_script', 'new')
    old = save_workflow(owner_agent, 'child_workflow', script_step('old_child_script'))
    ref = execution_definition_ref('workflow', 'child_workflow', old)['definition_sha256']
    save_workflow(owner_agent, 'parent_workflow', WorkflowStepSpec('nested', '调用', 'subworkflow',
        subworkflow_ref='child_workflow', config={selector: 1 if selector == 'definition_version' else ref}))
    current = save_workflow(owner_agent, 'child_workflow', script_step('new_child_script'),
                            expected_revision=old.descriptor.revision)
    result = WorkflowEngine(home, owner_id=owner_agent.home_paths.owner_id).run_workflow('parent_workflow')
    assert result.status == 'succeeded', result.steps[0].error_code
    assert result.final_output == {'value': 'new'}
    assert result.steps[0].escalation_result['subworkflow_receipt']['pinned_definition_ref'] == (
        execution_definition_ref('workflow', 'child_workflow', current)['definition_sha256'])


@pytest.mark.parametrize('location', ['job', 'rule'])
def test_model_schema_accepts_legacy_target_pin_and_readback_shows_identity(owner_agent, location):
    import json

    from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
    from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
    from agent_py_agent.agent.gateway_parts.schedule_control import execute_schedule_control
    from agent_py_agent.agent.plugin_host.asset_graph_v2_handlers import _monitor_fields
    from agent_py_agent.agent.scheduler.tool import build_schedule_tool_model_spec
    from agent_py_agent.agent.tooling.input_schema import validate_tool_input
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    current = save_script(owner_agent, 'current_probe', 'current')
    target = {'kind': 'script', 'asset_id': 'current_probe', 'pinned_version': {'invalid_legacy_pin': True}}
    schedule = {'kind': 'every', 'every_seconds': 600, 'anchor_at': 1000, 'timezone': 'UTC'}
    fields = {'execution_target': target, 'schedule_kind': 'every', 'every_seconds': 600} if location == 'job' else {
        'rules': [{'id': 'direct', 'name': '检查', 'use_llm': False, 'schedule': schedule, 'execution_target': target}]}
    args = {'action': 'create', 'name': '合成监控', 'description': '合成运行', 'delivery': {'mode': 'none'}, **fields}
    model_schema = build_schedule_tool_model_spec().input_schema
    assert 'pinned_version' not in json.dumps(model_schema)
    assert validate_tool_input(args, model_schema).ok
    tool = ScheduleTool(owner_agent)
    receipt = tool.execute(args)
    assert receipt.ok, receipt.output
    assert receipt.output.count('已忽略 pinned_version') == 1
    job = owner_agent.scheduler_repository.list_jobs()[0][0]
    stored = (job if location == 'job' else job['rules'][0])['execution_target']
    assert 'pinned_version' not in stored
    assert stored['execution_definition_ref'] == execution_definition_ref('script', 'current_probe', current)
    # cand8 形状的旧行依然可读，三个公开入口给出一样的目标引用。
    legacy = {**stored, 'pinned_version': 1}
    patch = {'execution_target': legacy}
    if location == 'rule':
        patch = {'rules': [{**fields['rules'][0], 'execution_target': legacy}]}
    job = owner_agent.scheduler_repository.update_job(job['job_id'], patch=patch, expected_version=job['version'])
    readback = json.loads(tool.execute({'action': 'get', 'job_id': job['job_id']}).output)['job']
    assert (readback if location == 'job' else readback['rules'][0])['execution_target'] == 'script:current_probe'
    assert _monitor_fields(SimpleNamespace(jobs={job['job_id']: job}), job['job_id'])['rules'][0][
        'execution_target'] == 'script:current_probe'
    if owner_agent.home_paths.owner_provider == 'feishu':
        scope = GatewayControlScope(FEISHU_USER, 'feishu', 'oc_latest_synthetic',
                                    resolved_owner=OwnerIdentity.provider_user('feishu', FEISHU_USER))
    else:
        scope = GatewayControlScope('synthetic', 'local', 'oc_latest_synthetic', resolved_owner=OwnerIdentity.local_main())
    slash = execute_schedule_control(owner_agent, parse_conversation_control(f"/schedule {job['alias']}"), scope)
    assert slash.ok and 'script:current_probe' in slash.message and '固定 v' not in slash.message
    assert '逻辑版本' not in slash.message


@pytest.mark.parametrize('kind', ['workflow', 'script'])
def test_asset_save_receipt_reports_dependent_monitors(owner_agent, kind):
    from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool

    home = owner_agent.home_paths.owner_home_dir
    old_script = save_script(owner_agent, 'target_script', 'old')
    if kind == 'workflow':
        new_script = save_script(owner_agent, 'new_script', 'new')
        old = save_workflow(owner_agent, 'target_flow', script_step('target_script'))
        create_monitor(owner_agent, kind='workflow', identifier='target_flow')
        tool = WorkflowsTool(home, owner_id=owner_agent.home_paths.owner_id)
        definition = replace(old, steps=(script_step(new_script['id']),))
        receipt = tool.execute({'action': 'save', 'workflow_id': 'target_flow', 'definition': definition.to_dict(),
                                'description': '合成更新', 'expected_revision': old.descriptor.revision})
    else:
        create_monitor(owner_agent, kind='script', identifier='target_script')
        receipt = ScriptsTool(home).execute({'action': 'update', 'script_id': 'target_script',
            'effects': 'read_only', 'description': '合成更新', 'code': 'print("{}")',
            'expected_revision': old_script['revision']})
    assert receipt.ok, receipt.output
    assert receipt.result_envelope['monitor_usage_note'] == '用它的监控：合成监控，下一轮起使用新内容'
