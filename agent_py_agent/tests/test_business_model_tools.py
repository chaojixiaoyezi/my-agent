"""普通 Agent/TUI 回合通过真实注册工具操作原业务库，不替换领域服务。"""
import json
from dataclasses import replace
from uuid import uuid4

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.business_api import local_business_context
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
from agent_py_agent.agent.tooling.models import ToolInvocationContext
from agent_py_agent.tests._tool_runtime_harness import execute_registry_test_call


@pytest.fixture
def agent(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    monkeypatch.setenv('MY_AGENT_HOME', str(home))
    host = SimpleAgent(AgentConfig(model_backend='echo', my_agent_home=str(home),
        memory_path='memory.jsonl', execution_mode='local_unmanaged'), tmp_path / 'workspace')
    thread = host.conversation_store.threads.get_or_create({
        'canonical_user_id': 'local-agent', 'channel': 'tui', 'channel_conversation_id': 'business-test',
        'channel_user_id': 'local-agent', 'owner_id': host.home_paths.owner_id,
        'owner_home': str(host.home_paths.owner_home_dir)})
    host._current_run_params = RunParams(request_id='business-request',
        task_attributes={'conversation_thread_id': thread.thread_id})
    monkeypatch.setattr(host, 'run', lambda *a, **k: pytest.fail('业务管理不能调用模型'))
    return host


def business_call(agent, action, params=None, **options):
    if 'idempotency_key' in options:
        options['idempotency_key'] = 'business-test-' + options['idempotency_key']
    request = {'action': action, 'request_id': 'business-test', 'params': params or {}, **options}
    name = 'business_' + action.replace('.', '_')
    outcome = execute_registry_test_call(agent.tools, name, request, call_id='business-' + uuid4().hex)
    assert outcome.ok, outcome.output
    result = json.loads(outcome.output)
    assert result['error'] is None, result
    return result['data']


@pytest.mark.parametrize('query,expected_tool', [
    ('业务空间', 'business_space'), ('space', 'business_space'), ('spaces', 'business_space'),
    ('后台代理', 'business_execution'), ('常驻代理', 'business_execution'),
    ('background_agents', 'business_execution'), ('team', 'business_execution'),
])
def test_real_tool_search_and_route_find_business_tools(agent, query, expected_tool):
    result = execute_registry_test_call(agent.tools, 'tool_search', {'query': query, 'limit': 5})
    assert result.ok, result.output
    loaded = result.metadata['handler_details']['tool_search']['loaded_tool_names']
    assert expected_tool in loaded, result.output
    hits = agent.capability_router.search(query, kinds={'tool'}, limit=5)
    assert any(hit.card.name == expected_tool for hit in hits), hits


@pytest.mark.parametrize('query,expected_tool,expected_action', [
    ('业务空间 创建', 'business_space', 'spaces.create'),
    ('业务空间 列表', 'business_space', 'spaces.list'),
    ('后台代理 暂停', 'business_execution', 'background_agents.suspend'),
    ('后台代理 恢复', 'business_execution', 'background_agents.resume'),
    ('后台代理 发消息', 'business_execution', 'background_agents.messages.send'),
    ('background_agents send_message', 'business_execution', 'background_agents.messages.send'),
])
def test_action_words_find_executable_builtin_schema(agent, query, expected_tool, expected_action):
    found = execute_registry_test_call(agent.tools, 'tool_search', {'query': query, 'limit': 5})
    assert found.ok, found.output
    assert expected_tool in found.metadata['handler_details']['tool_search']['loaded_tool_names'], found.output
    assert expected_tool in [hit.card.name for hit in agent.capability_router.search(query, kinds={'tool'}, limit=5)]
    assert expected_action in agent.tools.tools[expected_tool].model_spec.input_schema['properties']['action']['enum']


def test_self_map_overview_and_business_entries_explain_original_tools(agent):
    tool = agent.tools.tools['self_map']
    context = ToolInvocationContext(agent.tools.runtime_snapshot())
    overview = tool.execute_scoped({}, context)
    assert overview.ok, overview.output
    assert '业务空间与后台代理' in overview.output
    details = tool.execute_scoped({'section': 'business'}, context)
    assert details.ok, details.output
    for item in ('spaces', 'background_agents', '业务空间', '后台代理'):
        assert item in details.output
    entry = tool.execute_scoped({'section': 'business', 'item': 'background_agents'}, context)
    assert entry.ok and 'tool_search' in entry.output
    restricted = ToolInvocationContext(agent.tools.runtime_snapshot(allowed_tools=['self_map', 'tool_search']))
    limited = tool.execute_scoped({'section': 'business'}, restricted)
    assert limited.ok and 'business_execution' not in limited.output


@pytest.mark.parametrize('scoped', [False, True])
def test_background_tools_use_real_identity_messages_and_lifecycle(agent, scoped):
    profile = {'model_backend': 'openai_compatible', 'model_name': 'unit-test-model',
        'api_base': 'https://example.test/v1', 'api_key': 'unit-test-only', 'model_context_window_tokens': 96000}
    profile_id = str(uuid4())
    execute_model_profile_operation(agent, 'add', {'profile_id': profile_id, 'profile': profile})
    execute_model_profile_operation(agent, 'set_default', {'profile_id': profile_id})
    sid = business_call(agent, 'spaces.create', {'name': '研发空间'}, idempotency_key='agent-space')['space_id'] if scoped else None
    created = business_call(agent, 'background_agents.create',
        {'name': '研发助手', 'space_id': sid}, idempotency_key='create-agent')['agent']
    identifier = created['agent_id']
    listed = business_call(agent, 'background_agents.list')
    assert [row['agent_id'] for row in listed['items']] == [identifier]
    assert business_call(agent, 'background_agents.get', {'agent_id': identifier})['agent']['name'] == '研发助手'
    revision = created['revision']
    for action, state in (('suspend', 'suspended'), ('resume', 'available')):
        changed = business_call(agent, 'background_agents.' + action, {'agent_id': identifier},
            expected_revision=revision, idempotency_key=action)['agent']
        assert changed['identity_state'] == state
        revision = changed['revision']
    sent = business_call(agent, 'background_agents.messages.send',
        {'agent_id': identifier, 'text': '请查收', 'input_kind': 'message'}, idempotency_key='message')
    assert sent
    assert business_call(agent, 'background_agents.messages.send',
        {'agent_id': identifier, 'text': '请查收', 'input_kind': 'message'}, idempotency_key='message') == sent
    retired = business_call(agent, 'background_agents.retire',
        {'agent_id': identifier, 'disposition': 'drain'}, expected_revision=revision, idempotency_key='retire')['agent']
    assert retired['identity_state'] in {'retired', 'retiring'}


def test_business_context_rechecks_turn_and_rejects_foreign_thread(agent):
    context, _ = local_business_context(agent, model=True)
    original = agent._current_run_params
    agent._current_run_params = replace(original, request_id='next-request')
    with pytest.raises(HostAPIError, match='CAPABILITY_DENIED'):
        context.check('spaces.list', {})
    foreign = agent.conversation_store.threads.create(owner_id='other', owner_home='/other')
    agent._current_run_params = replace(original, task_attributes={'conversation_thread_id': foreign.thread_id})
    outcome = agent.tools.tools['business_execution'].execute({
        'action': 'background_agents.list', 'request_id': 'foreign', 'params': {}})
    assert not outcome.ok
    assert outcome.error_code == outcome.reported_error_code == 'CHANNEL_ACTOR_SCOPE_MISMATCH'
    payload = json.loads(outcome.output)
    assert payload['error']['code'] == outcome.host_error['code'] == 'CHANNEL_ACTOR_SCOPE_MISMATCH'
    assert outcome.host_error['source'] == 'business_host' and outcome.host_error['http_status'] == 403
    assert payload['effect_outcome'] == outcome.effect_outcome == 'not_started'
    assert '请在原会话重新发起' in payload['error']['message']


def test_explicit_disable_rejects_existing_business_tool(agent):
    agent.config.business_spaces_enabled = False
    outcome = agent.tools.tools['business_space'].execute({'action': 'spaces.list',
        'request_id': 'disabled', 'params': {}})
    assert not outcome.ok and outcome.error_code == 'HOST_NOT_READY'


def test_local_list_authorization_has_no_per_record_source_reads(agent, monkeypatch):
    reads = []
    original = agent.conversation_store.threads.load_report

    def read(*args, **kwargs):
        reads.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(agent.conversation_store.threads, 'load_report', read)
    context, _ = local_business_context(agent, model=True)
    initial = len(reads)
    assert initial > 0
    for index in range(100):
        assert context.check('background_agents.list', {'agent_id': f'agent-{index}'})
    assert len(reads) == initial
    # 同一参数对象中的来源变化也必须失效，不能只比较 RunParams 对象身份。
    agent._current_run_params.task_attributes['conversation_thread_id'] = 'other-thread'
    with pytest.raises(HostAPIError, match='CAPABILITY_DENIED'):
        context.check('background_agents.list', {})






def test_business_static_model_cache_uses_complete_record_and_is_bounded():
    from agent_py_agent.agent.gateway_parts import business_api as api
    from agent_py_agent.agent.plugin_host.business_action_specs import business_action_spec

    api._cached_business_domain_model_spec.cache_clear()
    original = business_action_spec('spaces.list')
    initial = api._business_domain_model_spec('business_space', (original,))
    for index in range(140):
        record = original.metadata
        record['params_schema']['properties']['cache_marker'] = {'type': 'integer', 'const': index}
        changed = replace(original, _record_json=json.dumps(record, ensure_ascii=False))
        model = api._business_domain_model_spec('business_space', (changed,))
        branch = model.input_schema['oneOf'][0]
        assert branch['properties']['params']['properties']['cache_marker']['const'] == index
        assert model != initial
    info = api._cached_business_domain_model_spec.cache_info()
    assert info.maxsize == info.currsize == 128
    assert info.misses == 141
    api._cached_business_domain_model_spec.cache_clear()


def test_business_mutable_extension_model_spec_is_not_cached():
    from agent_py_agent.agent.gateway_parts import business_api as api
    from agent_py_agent.agent.gateway_parts.business_api_v13 import v13_action_spec

    original = v13_action_spec('sessions.space.get')
    params = {'type': 'object', 'properties': {'first': {'type': 'string'}}, 'additionalProperties': False}
    spec = replace(original, definition=replace(original.definition, params_schema=params))
    first = api._business_domain_model_spec('business_space', (spec,))
    params['properties']['second'] = {'type': 'integer'}
    second = api._business_domain_model_spec('business_space', (spec,))
    assert 'second' not in first.input_schema['oneOf'][0]['properties']['params']['properties']
    assert 'second' in second.input_schema['oneOf'][0]['properties']['params']['properties']


@pytest.mark.parametrize('owner', [
    pytest.param({}, id='local-main'),
    pytest.param(dict(my_agent_owner_provider='feishu', my_agent_owner_kind='user',
                      my_agent_owner_id='ou_business_schema'), id='feishu-user'),
])
def test_business_shared_help_once_and_scoped_action_details(tmp_path, owner):
    host = SimpleAgent(AgentConfig(model_backend='echo', my_agent_home=str(tmp_path / 'home'), **owner),
                       tmp_path / 'workspace')
    cases = {
        'business_execution': ('tasks.assign', 'space_id', '省略'),
        'business_space': ('sessions.space.set', 'space_id', '恢复默认，不改变已受理任务'),
        'business_activity': ('events.list', 'cursor', 'next_cursor'),
    }
    grants = ['tool_search', *cases, *(f'{name}:{action}' for name, (action, _, _) in cases.items())]
    snapshot = host.tools.runtime_snapshot(allowed_tools=grants, run_id='business-detail')
    search = snapshot.runtime('tool_search').handler
    for name, (action, field, hint) in cases.items():
        schema = snapshot.runtime(name).model_spec.input_schema
        assert schema['properties']['action']['enum'] == [action]
        assert len(schema['oneOf']) == 1
        outcome = search.execute_scoped({'schema_request': {'name': name, 'pointer': '/oneOf/0'}},
                                        ToolInvocationContext(snapshot))
        assert outcome.ok, outcome.output
        branch = json.loads(json.loads(outcome.output)['tool_schema_detail']['fragment'])
        assert branch == schema['oneOf'][0]
        props = branch['properties']
        assert props['action']['const'] == action and branch['additionalProperties'] is False
        assert hint in props['params']['properties'][field]['description']
        for key, child in props.items():
            assert schema['properties'][key]['description']
            assert 'description' not in child
