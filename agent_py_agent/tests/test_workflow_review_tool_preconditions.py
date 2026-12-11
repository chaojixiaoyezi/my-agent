"""审核资源钉子复用真实原生Gateway/工具宿主，不替模型签业务票。"""
import copy
import hashlib
import json
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.agent_core.host_turn_scope import host_turn_scope
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.agent_core.tool_runtime_ledger import write_boundary_with_runtime_ledger
from agent_py_agent.agent.tooling.models import (
    BaseTool,
    EffectResolverPolicy,
    ToolHandlerOutcome,
    ToolModelSpec,
    ToolRuntimePolicy,
)
from agent_py_agent.agent.tooling.runtime_contracts import ToolCall
from agent_py_agent.agent.verification.repository import (
    VerificationContext,
    VerificationEvidenceRepository,
)
from agent_py_agent.agent.verification.requirement_provenance import IndependentReviewRecord
from agent_py_agent.agent.workflows.business_scope import WorkflowRunContextFactory
from agent_py_agent.agent.workflows.engine import WorkflowEngine
from agent_py_agent.agent.workflows.native_governance import workflow_review_author_scope
from agent_py_agent.agent.workflows.run_store import WorkflowRunStore
from agent_py_agent.agent.workflows.tool_steps import resolve_tool_arguments
from agent_py_agent.tests.test_acceptance_workflow_native_ports import (  # noqa: F401
    flow,
    wire,
)


class MutableTool(BaseTool):
    model_spec = ToolModelSpec('mutable_fixture', '可变资源测试工具', {'type': 'object', 'properties': {
        'resource': {'type': 'string'}, 'expected_digest': {'type': 'string'}},
        'required': ['resource'], 'additionalProperties': False})
    runtime_policy = ToolRuntimePolicy(EffectResolverPolicy(default_effect='read_only'))

    def __init__(self):
        self.content, self.reads, self.calls = 'v1', [], []

    def digest(self):
        return hashlib.sha256(self.content.encode()).hexdigest()

    def workflow_review_precondition(self, arguments):
        self.reads.append(dict(arguments))
        return {'expected_digest': self.digest()}

    def execute(self, arguments):
        self.calls.append(dict(arguments))
        return ToolHandlerOutcome('mutable_fixture', True, json.dumps(arguments))


def _wire_review_ports(agent, *, analysis_handler=None):
    class _Dispatcher:
        def __init__(self, params):
            self.params = params
            self.registry = agent.tools

        def workflow_review_precondition(self, *, run, step, definition, engine, outputs):
            spec = next(item for item in definition['steps'] if item['step_id'] == step.step_id)
            tool_name, arguments = resolve_tool_arguments(engine, step, run, spec, outputs)
            handler = agent.tools.tools.get(tool_name)
            hook = getattr(handler, 'workflow_review_precondition', None)
            if not callable(hook):
                return None
            constraints = hook(arguments)
            if constraints is None:
                return None
            material = {key: value for key, value in arguments.items() if key not in constraints}
            digest = hashlib.sha256(json.dumps(material, sort_keys=True, ensure_ascii=False,
                separators=(',', ':'), allow_nan=False).encode()).hexdigest()
            return {'tool_name': tool_name, 'arguments_sha256': digest, 'constraints': dict(constraints)}

        def execute_scoped(self, tool_name, arguments, *, owner_id, space_id, idempotency_key,
                           logical_step_key, run, step):
            pending = step.escalation_result.get('pending_review')
            pin = pending.get('tool_precondition') if isinstance(pending, dict) else None
            if isinstance(pin, dict) and isinstance(pin.get('constraints'), dict):
                arguments = {**arguments, **pin['constraints']}
            snapshot = agent.tools.runtime_snapshot(allowed_tools=[tool_name], run_id=self.params.run_id)
            runtime = snapshot.runtime(tool_name)
            call = ToolCall(logical_step_key, tool_name, arguments, 'native',
                            runtime.model_spec.schema_hash, self.params.run_id,
                            self.params.request_id, self.params.attempt_id,
                            operation_id=logical_step_key, idempotency_key=logical_step_key)
            result = agent.tools.execute_tool(call, runtime_snapshot=snapshot,
                write_boundary=write_boundary_with_runtime_ledger(agent, self.params),
                trusted_run_context={'run_scope': {'run_id': self.params.run_id,
                    'task_id': self.params.task_id, 'attempt_id': self.params.attempt_id}}).result
            return {**result.to_dict(), 'ok': result.ok,
                    'operation_id': result.operation.operation_id if result.operation is not None else '',
                    'effect_outcome': result.effect_outcome,
                    'error_message': result.output if not result.ok else ''}

    @contextmanager
    def execution_scope(engine, record):
        params = RunParams(run_id=record.workflow_run_id, request_id='review-' + record.workflow_run_id,
                           source='workflow', save=False)
        with host_turn_scope(agent, '', params, reason='workflow_execution', tool_rounds=0) as turn:
            bound = copy.copy(engine)
            bound.tool_dispatcher = _Dispatcher(turn.params)
            with workflow_review_author_scope(agent, turn, authorize=engine.run_authorizer,
                    workflow_run_id=record.workflow_run_id) as native_authorize:
                if callable(native_authorize):
                    bound.run_authorizer = native_authorize
                yield bound
                current = bound.store.load_run(record.workflow_run_id)
                turn.runtime_status = 'ok' if current.status == 'succeeded' else 'failed'

    agent.workflow_engine_factory = lambda owner_home, **options: WorkflowEngine(
        owner_home, workspace_root=agent.effective_workspace_root,
        analysis_handler=analysis_handler, execution_scope=execution_scope, **options)
    agent.business_context_provider = WorkflowRunContextFactory()


def start(connection, *, reviewed=True):
    agent, client = connection
    _wire_review_ports(agent)
    tool = MutableTool()
    agent.tools.register(tool)
    definition = flow('pinned-resource', [{'step_id': 'send', 'name': 'send', 'mode': 'tool_call',
        'on_error': 'fail', 'tool_spec': {'tool_name': 'mutable_fixture', 'arguments': {},
            'arguments_map': {'resource': '$inputs.resource'}}}])
    if reviewed:
        definition['descriptor']['metadata']['workflow_review_policy'] = {'steps': ['send']}
    assert client.call('workflows.create', {'definition': definition})['ok']
    result = client.call('workflows.run', {'workflow_ref': 'pinned-resource', 'inputs': {'resource': 'chosen'}})
    store = WorkflowRunStore(agent.home_paths.owner_home_dir)
    run = store.load_run(result['data']['workflow_run_id'])
    return agent, client, tool, store, run


def sign(agent, run):
    binding = run.steps[0].escalation_result['pending_review']
    repo = VerificationEvidenceRepository(agent.home_paths.owner_home_dir)
    requirement = repo.get_requirement(run.owner_id, binding['requirement_id'])
    repo.record_independent_review(VerificationContext(run.owner_id, '', run.workflow_run_id),
        IndependentReviewRecord('fixture-independent', binding['requirement_id'], 'fixture-reviewer',
            requirement.author_principal_id, binding['input_version'], 'pass', 'workflow_effect.v1', owner_ref=run.owner_id))
    return binding


@pytest.mark.parametrize('changed', [False, True])
def test_reviewed_mutable_resource_freezes_dynamic_arguments_and_rejects_change(wire, changed):  # noqa: F811
    agent, client, tool, store, run = start(wire)
    assert run.steps[0].error_code == 'WORKFLOW_REVIEW_REQUIRED', run.to_dict()
    binding = sign(agent, run)
    pin = binding['tool_precondition']
    assert pin['constraints'] == {'expected_digest': tool.digest()}
    assert tool.reads == [{'resource': 'chosen'}] and tool.calls == []
    if changed:
        tool.content = 'v2'
    result = client.send(client.prepare('workflow_runs.resume', {'workflow_run_id': run.workflow_run_id}, expected_revision=run.revision))
    assert result['ok'], result
    current = store.load_run(run.workflow_run_id)
    if changed:
        assert current.steps[0].error_code == 'WORKFLOW_REVIEW_PRECONDITION_CHANGED'
        assert current.steps[0].escalation_result['pending_review'] == binding
        assert tool.calls == []
    else:
        assert current.status == 'succeeded', current.to_dict()
        assert tool.calls == [{'resource': 'chosen', 'expected_digest': pin['constraints']['expected_digest']}]


def test_unreviewed_mutable_tool_keeps_original_behavior(wire):  # noqa: F811
    _, _, tool, _, run = start(wire, reviewed=False)
    assert run.status == 'succeeded', run.to_dict()
    assert tool.reads == [] and tool.calls == [{'resource': 'chosen'}]


def test_legacy_pending_without_resource_pin_is_not_backfilled(wire):  # noqa: F811
    agent, client, tool, store, run = start(wire)
    binding = sign(agent, run)
    step = run.steps[0]
    step.escalation_result['pending_review'] = {key: value for key, value in binding.items() if key != 'tool_precondition'}
    step.escalation_result.pop('review_tool_precondition', None)
    store.save_run(run)
    current = run
    result = client.send(client.prepare('workflow_runs.resume', {'workflow_run_id': run.workflow_run_id}, expected_revision=current.revision))
    assert result['ok'], result
    after = store.load_run(run.workflow_run_id)
    assert after.steps[0].error_code == 'WORKFLOW_REVIEW_PRECONDITION_MISSING'
    assert 'tool_precondition' not in after.steps[0].escalation_result['pending_review']
    assert tool.calls == []


def test_binding_queries_reuse_frozen_pin_without_live_resource_read(wire):  # noqa: F811
    from agent_py_agent.agent.workflows.native_governance import review_binding

    _, _, tool, store, run = start(wire)
    prior = run.steps[0].escalation_result['pending_review']
    before = list(tool.reads)
    tool.content = 'changed-after-pending'
    snapshot = store.load_workflow_snapshot(run.workflow_run_id)
    assert review_binding(run, run.steps[0], snapshot) == prior
    assert review_binding(run, run.steps[0], snapshot) == prior
    assert tool.reads == before and tool.calls == []


def test_dag_upstream_argument_uses_same_resolver_before_review(wire):  # noqa: F811
    from types import SimpleNamespace

    agent, client = wire
    tool = MutableTool()
    agent.tools.register(tool)
    agent.backend.generate_structured = lambda *args, **kwargs: SimpleNamespace(text='{"resource":"upstream"}')

    def analyze(spec, context, resolved):
        response = agent.backend.generate_structured(json.dumps({'step': spec}), {})
        return json.loads(response.text)

    _wire_review_ports(agent, analysis_handler=analyze)
    definition = flow('upstream-pinned', [
        {'step_id': 'seed', 'name': 'seed', 'mode': 'llm_skill_analysis', 'on_error': 'fail'},
        {'step_id': 'send', 'name': 'send', 'mode': 'tool_call', 'on_error': 'fail', 'depends_on': ['seed'],
            'tool_spec': {'tool_name': 'mutable_fixture', 'arguments_map': {
                'resource': {'step_id': 'seed', 'key': 'resource'}}}}], dag=True)
    definition['descriptor']['metadata']['workflow_review_policy'] = {'steps': ['send']}
    assert client.call('workflows.create', {'definition': definition})['ok']
    result = client.call('workflows.run', {'workflow_ref': 'upstream-pinned'})
    run = WorkflowRunStore(agent.home_paths.owner_home_dir).load_run(result['data']['workflow_run_id'])
    assert run.steps[1].error_code == 'WORKFLOW_REVIEW_REQUIRED', run.to_dict()
    assert tool.reads == [{'resource': 'upstream'}] and tool.calls == []






