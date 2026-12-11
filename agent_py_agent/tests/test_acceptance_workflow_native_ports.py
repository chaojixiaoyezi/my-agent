"""原生工作流 Gateway HTTP / WorkflowEngine / DAG 失败排空与取消证明回归。"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier, Event

import pytest

from agent_py_agent.agent.agent_core.host_turn_scope import host_turn_scope
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.models import (
    BaseTool,
    EffectResolverPolicy,
    ToolHandlerOutcome,
    ToolModelSpec,
    ToolRuntimePolicy,
)
from agent_py_agent.agent.workflows.business_scope import WorkflowRunContextFactory
from agent_py_agent.agent.workflows.engine import WorkflowEngine
from agent_py_agent.agent.workflows.run_store import WorkflowRunStore


@pytest.fixture
def host(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    monkeypatch.setenv('MY_AGENT_HOME', str(home))
    agent = SimpleAgent(AgentConfig(model_backend='echo', enable_tools=True, business_spaces_enabled=True,
        memory_path='memory.jsonl', my_agent_home=str(home)), tmp_path / 'workspace')
    params = RunParams(run_id='host-run', request_id='host-request',
        attempt_id='host-attempt', allowed_tools=['read_file'], save=False)
    with host_turn_scope(agent, '', params, reason='workflow_test', tool_rounds=1) as turn:
        yield agent
        turn.runtime_status = 'ok'


def flow(name, steps, *, dag=False):
    return {'descriptor': {'id': name, 'kind': 'workflow', 'name': name, 'access_targets': [],
        'data_sources': [], 'credential_refs': [], 'io_contract': {},
        'metadata': {'execution_mode': 'dag'} if dag else {}}, 'steps': steps}


def local_run(host, definition, *, key='native-run-0000001', inputs=None):
    # 供跨文件测试导入的直接引擎执行辅助入口。
    from agent_py_agent.agent.assets.workflow_store import WorkflowStore

    owner_home = host.home_paths.owner_home_dir
    WorkflowStore(owner_home).save_workflow(definition)
    engine = WorkflowEngine(owner_home, workspace_root=host.effective_workspace_root)
    engine.tool_registry = host.tools
    record = engine.run_workflow(definition, inputs=inputs or {}, owner_id=host.home_paths.owner_id)
    return {'ok': record.status == 'succeeded', 'workflow_run_id': record.workflow_run_id}, record


class CounterTool(BaseTool):
    model_spec = ToolModelSpec('native_counter', '离线计数器', {'type': 'object', 'properties': {
        'value': {'type': 'integer'}}, 'required': ['value'], 'additionalProperties': False})
    runtime_policy = ToolRuntimePolicy(EffectResolverPolicy(default_effect='read_only'))

    def __init__(self):
        self.calls = []

    def execute(self, params):
        self.calls.append(params)
        if params['value'] == -1:
            raise RuntimeError('offline counter failure')
        return ToolHandlerOutcome('native_counter', True, json.dumps(params))


def test_production_client_native_tool_wire(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core.tool_runtime_ledger import (
        write_boundary_with_runtime_ledger,
    )
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.tooling.runtime_contracts import ToolCall
    from agent_py_agent.cli.chat_parts.gateway_client import NetworkGatewayObserver
    from agent_py_agent.cli.space_commands import BusinessClient

    home = tmp_path / 'home'
    monkeypatch.setenv('MY_AGENT_HOME', str(home))
    agent = SimpleAgent(AgentConfig(model_backend='echo', enable_tools=True, business_spaces_enabled=True,
        my_agent_home=str(home)), tmp_path / 'workspace')

    class _Dispatcher:
        def execute_scoped(self, tool_name, arguments, *, owner_id, space_id, idempotency_key,
                           logical_step_key, run, step):
            params = RunParams(run_id=run.workflow_run_id, request_id='wire-' + run.workflow_run_id,
                               attempt_id=step.escalation_result['attempt_id'], allowed_tools=[tool_name], save=False)
            with host_turn_scope(agent, '', params, reason='wire_tool_test', tool_rounds=1) as turn:
                snapshot = agent.tools.runtime_snapshot(allowed_tools=[tool_name], run_id=turn.params.run_id)
                runtime = snapshot.runtime(tool_name)
                call = ToolCall(logical_step_key, tool_name, arguments, 'native',
                                runtime.model_spec.schema_hash, turn.params.run_id,
                                turn.params.request_id, turn.params.attempt_id,
                                idempotency_key=logical_step_key)
                result = agent.tools.execute_tool(call, runtime_snapshot=snapshot,
                    write_boundary=write_boundary_with_runtime_ledger(agent, turn.params),
                    trusted_run_context={'run_scope': {'run_id': turn.params.run_id,
                        'task_id': turn.params.task_id, 'attempt_id': turn.params.attempt_id}}).result
                turn.runtime_status = 'ok' if result.ok else 'failed'
                payload = result.to_dict()
                payload['ok'] = result.ok
                payload['operation_id'] = result.operation.operation_id if result.operation is not None else ''
                return payload

    def engine_factory(owner_home, **options):
        engine = WorkflowEngine(owner_home, workspace_root=agent.effective_workspace_root, **options)
        engine.tool_dispatcher = _Dispatcher()
        return engine

    agent.workflow_engine_factory = engine_factory
    agent.business_context_provider = WorkflowRunContextFactory()
    path = agent.home_paths.owner_home_dir / 'input.txt'
    path.write_text('native wire input', encoding='utf-8')
    server = GatewayHTTPServer(0, gateway_paths_from_root(agent.home_paths.root / 'gateway'),
        params=GatewayHTTPServerParams(agent=agent))
    server.start()
    try:
        agent.gateway_network_headers = lambda: {'X-Gateway-Token': server._local_client_credential}
        observer = NetworkGatewayObserver(agent, f'http://127.0.0.1:{server.server.server_address[1]}')
        client = BusinessClient(lambda route, payload, timeout: observer.request_json(
            'POST', route, payload, total_deadline_seconds=timeout))
        definition = flow('wire-read', [{'step_id': 'read', 'name': 'read', 'mode': 'tool_call', 'on_error': 'fail',
            'tool_spec': {'tool_name': 'read_file', 'arguments': {'path': str(path)}}}])
        created = client.send(client.prepare('workflows.create', {'definition': definition}))
        assert created['ok'], created
        prepared = client.prepare('workflows.run', {'workflow_ref': 'wire-read'})
        result = client.send(prepared)
        [record] = WorkflowRunStore(agent.home_paths.owner_home_dir).list_runs(limit=10)
        assert record.status == 'succeeded', record.to_dict()
        assert result['ok'], result
        again = client.send(prepared)
        assert again['data']['workflow_run_id'] == record.workflow_run_id
        view = client.call('workflow_runs.get', {'workflow_run_id': record.workflow_run_id})
        assert view['data']['run']['status'] == 'succeeded', view
    finally:
        server.stop()


@pytest.fixture
def wire(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.cli.chat_parts.gateway_client import NetworkGatewayObserver
    from agent_py_agent.cli.space_commands import BusinessClient

    home = tmp_path / 'home'
    monkeypatch.setenv('MY_AGENT_HOME', str(home))
    agent = SimpleAgent(AgentConfig(model_backend='echo', enable_tools=True, business_spaces_enabled=True,
        my_agent_home=str(home)), tmp_path / 'workspace')
    server = GatewayHTTPServer(0, gateway_paths_from_root(agent.home_paths.root / 'gateway'),
        params=GatewayHTTPServerParams(agent=agent))
    server.start()
    agent.gateway_network_headers = lambda: {'X-Gateway-Token': server._local_client_credential}
    observer = NetworkGatewayObserver(agent, f'http://127.0.0.1:{server.server.server_address[1]}')
    client = BusinessClient(lambda route, payload, timeout: observer.request_json(
        'POST', route, payload, total_deadline_seconds=timeout))
    try:
        yield agent, client
    finally:
        server.stop()


def analysis_steps():
    return [{'step_id': sid, 'name': sid, 'mode': 'llm_skill_analysis', 'on_error': 'fail'}
        for sid in ('left', 'right')] + [{'step_id': 'join', 'name': 'join', 'mode': 'llm_skill_analysis',
            'on_error': 'fail', 'depends_on': ['left', 'right'], 'inputs_map': {
                sid: {'step_id': sid, 'key': 'value'} for sid in ('left', 'right')}}]


def test_dag_failure_drains_started_peer_without_join_or_replay(wire):
    agent, client = wire
    left, right, release = Event(), Event(), Event()
    calls = []

    def generate_structured(prompt, response_schema, *, system_prompt=None, temperature=None):
        sid = json.loads(prompt)['step']['step_id']
        calls.append(sid)
        if sid == 'left':
            assert right.wait(5)
            left.set()
            return type('Response', (), {'text': 'invalid json'})()
        assert sid == 'right'
        right.set()
        assert release.wait(5)
        return type('Response', (), {'text': '{"value":"right"}'})()

    def analyze(spec, context, resolved):
        response = agent.backend.generate_structured(json.dumps({'step': spec}), {})
        return json.loads(response.text)

    agent.backend.generate_structured = generate_structured
    agent.workflow_engine_factory = lambda owner_home, **options: WorkflowEngine(
        owner_home, workspace_root=agent.effective_workspace_root, analysis_handler=analyze, **options)
    agent.business_context_provider = WorkflowRunContextFactory()
    assert client.call('workflows.create', {'definition': flow('wire-failure', analysis_steps(), dag=True)})['ok']
    prepared = client.prepare('workflows.run', {'workflow_ref': 'wire-failure'})
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(client.send, prepared)
        try:
            assert left.wait(5) and right.is_set()
            assert not future.done()  # 已失败节点不能丢下仍在执行的peer提前释放宿主轮。
        finally:
            release.set()
        future.result(10)
    [record] = WorkflowRunStore(agent.home_paths.owner_home_dir).list_runs(limit=10)
    assert record.status == 'failed'
    assert {s.step_id: s.status for s in record.steps} == {'left': 'failed', 'right': 'succeeded', 'join': 'pending'}
    assert client.send(prepared)['data']['workflow_run_id'] == record.workflow_run_id
    assert sorted(calls) == ['left', 'right']


def test_event_cancel_drain_terminal_and_proof_monotonic(host):
    from agent_py_agent.agent.agent_core.tool_loop.round_execution import (
        _capture_parallel_thread_context,
        run_with_parallel_thread_context,
    )
    from agent_py_agent.agent.assets.workflow_store import WorkflowStore
    from agent_py_agent.agent.common.cancellation import (
        CancellationToken,
        ToolCancelled,
        bind_cancellation_token,
    )

    reached, release = Event(), Event()
    token = CancellationToken()
    entered = Barrier(2)

    def generate_structured(prompt, response_schema, *, system_prompt=None, temperature=None):
        entered.wait(5)
        reached.set()
        assert release.wait(5)
        return type('Response', (), {'text': '{"value":1}'})()

    def analyze(spec, context, resolved):
        response = host.backend.generate_structured(json.dumps({'step': spec}), {})
        return json.loads(response.text)

    host.backend.generate_structured = generate_structured
    owner_home = host.home_paths.owner_home_dir
    definition = flow('cancelled-flow', analysis_steps(), dag=True)
    WorkflowStore(owner_home).save_workflow(definition)
    context = _capture_parallel_thread_context(host)
    engine = WorkflowEngine(owner_home, run_authorizer=lambda record, phase: None, analysis_handler=analyze)
    # 只用原生产engine和真实并行上下文；Event控制底层LLM返回顺序。
    def run():
        with bind_cancellation_token(token):
            return run_with_parallel_thread_context(host, context, lambda: engine.run_workflow(definition,
                workflow_run_id='cancel-event', owner_id=host.home_paths.owner_id))
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(run)
        try:
            assert reached.wait(5)
            from agent_py_agent.agent.workflows.run_store import _decode_run
            snapshot = _decode_run(engine.store._read('cancel-event', 'run.json'))
            # 原run锁仍持有；相同run不允许第二执行体进入。
            with pytest.raises(RuntimeError, match='工作流正在执行'):
                with engine.store.execution_lock('cancel-event'):
                    raise AssertionError('同run第二执行体取得了锁')
            token.cancel('event-test')
        finally:
            release.set()
        with pytest.raises(ToolCancelled):
            future.result(10)
    paused = engine.store.load_run('cancel-event')
    assert paused.status == 'paused_for_resume'
    engine.cancel_workflow_run('cancel-event', expected_revision=paused.revision, operation_key='cancel-control-01')
    cancelled = engine.store.load_run('cancel-event')
    assert cancelled.status == 'cancelled'
    proof = engine.store._read('cancel-event', 'run.json')
    with pytest.raises((RuntimeError, ValueError)):
        engine.store.save_run(replace(snapshot, revision=cancelled.revision, status='running'))
    assert engine.store._read('cancel-event', 'run.json') == proof
    assert engine.cancel_workflow_run('cancel-event', expected_revision=paused.revision, operation_key='cancel-control-01') == []
    assert engine.store._read('cancel-event', 'run.json') == proof


