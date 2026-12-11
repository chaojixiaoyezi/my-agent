"""原生工作流待审经原ORCH静态记录恢复，不在读取回调中动态签新票。"""
import pytest

from agent_py_agent.agent.verification.repository import (
    VerificationContext,
    VerificationEvidenceRepository,
)
from agent_py_agent.agent.verification.requirement_provenance import (
    IndependentReviewRecord,
    SelfReviewForbiddenError,
)
from agent_py_agent.agent.workflows.business_scope import WorkflowRunContextFactory
from agent_py_agent.agent.workflows.engine import WorkflowEngine
from agent_py_agent.agent.workflows.run_store import WorkflowRunStore
from agent_py_agent.agent.workflows.script_runner import ScriptRunner
from agent_py_agent.tests.test_acceptance_workflow_native_ports import flow, wire  # noqa: F401


def pending_review(wire, tmp_path):  # noqa: F811
    agent, client = wire
    from agent_py_agent.agent.assets.descriptor import AssetDescriptor
    from agent_py_agent.agent.assets.script_store import ScriptStore

    def engine_factory(owner_home, **options):
        engine = WorkflowEngine(owner_home, workspace_root=agent.effective_workspace_root, **options)
        engine.runner = ScriptRunner(owner_home, workspace_root=agent.effective_workspace_root,
                                     extra_write_roots=(agent.effective_workspace_root,))
        return engine

    agent.workflow_engine_factory = engine_factory
    agent.business_context_provider = WorkflowRunContextFactory()
    agent.business_review_author_provider = lambda: 'workflow-review-author'
    target = agent.effective_workspace_root / 'effect.txt'
    ScriptStore(agent.home_paths.owner_home_dir).save_script(AssetDescriptor(id='reviewed', kind='script', name='审核脚本'),
        f'from pathlib import Path\nPath({str(target)!r}).write_text("once")\nprint(\'{{"value":7}}\')')
    definition = flow('native-review', [{'step_id': 'effect', 'name': 'effect', 'mode': 'deterministic_script',
        'on_error': 'fail', 'script_id': 'reviewed'}])
    definition['descriptor']['metadata'] = {'workflow_review_policy': {'steps': ['effect'], 'minimum_reviews': 1}}
    assert client.call('workflows.create', {'definition': definition})['ok']
    first = client.call('workflows.run', {'workflow_ref': 'native-review'})
    assert first['data'].get('workflow_run_id'), first
    store = WorkflowRunStore(agent.home_paths.owner_home_dir)
    run = store.load_run(first['data']['workflow_run_id'])
    assert run.status == 'failed' and run.steps[0].error_code == 'WORKFLOW_REVIEW_REQUIRED'
    assert not target.exists()
    binding = run.steps[0].escalation_result['pending_review']
    repo = VerificationEvidenceRepository(agent.home_paths.owner_home_dir)
    requirement = repo.get_requirement(run.owner_id, binding['requirement_id'])
    assert requirement is not None and requirement.input_version == binding['input_version']
    return agent, client, store, run, binding, repo, requirement, target


def test_historical_review_error_needs_exact_attempt_and_preserves_unknown_effects():
    from agent_py_agent.agent.gateway_parts.business_api_v13_readers import _observed_tool_error

    code = 'WORKFLOW_REVIEW_REQUIRED'
    step = {'step_id': 'release', 'error_code': code, 'escalation_result': {
        'attempt_id': 'original', 'pending_review': {'schema': 'workflow.pending-review.v1',
            'workflow_run_id': 'run', 'step_id': 'release', 'attempt_id': 'obsolete'}}}
    projection = _observed_tool_error('TOOL_EXECUTION_FAILED',
        result={'effect_outcome': 'unknown', 'retryable': True},
        workflow={'workflow_run_id': 'run', 'failed_step_id': 'release', 'status': 'failed', 'steps': [step]})
    assert projection['code'] == 'TOOL_EXECUTION_FAILED' and projection['retryable'] is False
    assert _observed_tool_error('TOOL_OPERATION_OUTCOME_UNKNOWN',
        result={'reported_error_code': code, 'effect_outcome': 'unknown'})['code'] == 'TOOL_OPERATION_OUTCOME_UNKNOWN'


@pytest.mark.parametrize('mismatch', ['', 'version', 'scope', 'owner'])
def test_static_native_review_is_exact_and_resume_preserves_unstarted_attempt(wire, tmp_path, mismatch):  # noqa: F811
    agent, client, store, run, binding, repo, requirement, target = pending_review(wire, tmp_path)
    owner = 'other-owner' if mismatch == 'owner' else run.owner_id
    review = IndependentReviewRecord('review-static', binding['requirement_id'], 'independent-reviewer',
        requirement.author_principal_id, 'wrong-version' if mismatch == 'version' else binding['input_version'],
        'pass', 'ordinary-review' if mismatch == 'scope' else 'workflow_effect.v1', owner_ref=owner)
    if mismatch:
        repo.record_independent_review(VerificationContext(owner, '', run.workflow_run_id), review)
    else:
        from agent_py_agent.agent.agent_core.host_turn_scope import host_turn_scope
        from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
        from agent_py_agent.agent.agent_core.tool_runtime_ledger import (
            write_boundary_with_runtime_ledger,
        )
        from agent_py_agent.agent.tooling.runtime_contracts import ToolCall
        with host_turn_scope(agent, '', RunParams(run_id='independent-review', request_id='independent-review', save=False),
                reason='native_review_test', tool_rounds=1) as turn:
            name = 'manage_requirement_provenance'
            snapshot = agent.tools.runtime_snapshot(allowed_tools=[name], run_id=turn.params.run_id)
            runtime = snapshot.runtime(name)
            call = ToolCall('native-review-call', name, {'action': 'record_independent_review',
                'requirement_id': binding['requirement_id'], 'reviewed_input_version': binding['input_version'],
                'review_scope': 'workflow_effect.v1', 'review_verdict': 'pass'}, 'text', runtime.model_spec.schema_hash,
                turn.params.run_id, turn.params.request_id, turn.params.attempt_id)
            result = agent.tools.execute_tool(call, runtime_snapshot=snapshot,
                write_boundary=write_boundary_with_runtime_ledger(agent, turn.params),
                trusted_run_context={'run_scope': {'run_id': turn.params.run_id, 'task_id': turn.params.task_id,
                    'attempt_id': turn.params.attempt_id}}).result
            assert result.ok, result.output
            turn.runtime_status = 'ok'
    response = client.send(client.prepare('workflow_runs.resume', {'workflow_run_id': run.workflow_run_id},
        expected_revision=run.revision))
    current = store.load_run(run.workflow_run_id)
    assert current.steps[0].escalation_result['attempt_id'] == binding['attempt_id']
    if mismatch:
        assert current.status == 'failed' and not target.exists(), response
    else:
        assert response['ok'] and current.status == 'succeeded', response
        assert target.read_text() == 'once'
        assert len(current.steps[0].escalation_result['review_refs']) == 1


def test_native_review_rejects_self_review_in_original_ledger(wire, tmp_path):  # noqa: F811
    agent, client, store, run, binding, repo, requirement, target = pending_review(wire, tmp_path)
    with pytest.raises(SelfReviewForbiddenError):
        repo.record_independent_review(VerificationContext(run.owner_id, '', run.workflow_run_id),
            IndependentReviewRecord('self-review', binding['requirement_id'], requirement.author_principal_id,
                requirement.author_principal_id, binding['input_version'], 'pass', 'workflow_effect.v1', owner_ref=run.owner_id))
    assert not target.exists()


def test_builtin_templates_use_original_gallery_without_forcing_analysis_review(wire):  # noqa: F811
    agent, client = wire
    result = client.call('workflows.templates.list', {})
    assert result['ok'], result
    items = {row['definition']['descriptor']['id']: row for row in result['data']['items']}
    simple = items['builtin-simple-analysis']['definition']
    development = items['builtin-development-stages']['definition']
    assert 'workflow_review_policy' not in simple['descriptor']['metadata']
    assert development['descriptor']['metadata']['workflow_review_policy']['steps'] == ['review', 'regression', 'release']
    assert [step['step_id'] for step in development['steps']] == ['architecture', 'implementation', 'review', 'regression', 'release']
    assert client.call('workflows.create', {'definition': development})['ok']


def test_new_changes_requested_does_not_reuse_earlier_pass(wire, tmp_path):  # noqa: F811
    agent, client, store, run, binding, repo, requirement, target = pending_review(wire, tmp_path)
    context = VerificationContext(run.owner_id, '', run.workflow_run_id)
    for review_id, verdict in [('earlier-pass', 'pass'), ('later-request', 'changes_requested')]:
        repo.record_independent_review(context, IndependentReviewRecord(review_id, binding['requirement_id'],
            'independent-reviewer', requirement.author_principal_id, binding['input_version'], verdict,
            'workflow_effect.v1', owner_ref=run.owner_id))
    client.send(client.prepare('workflow_runs.resume', {'workflow_run_id': run.workflow_run_id}, expected_revision=run.revision))
    current = store.load_run(run.workflow_run_id)
    assert current.steps[0].error_code == 'WORKFLOW_REVIEW_CHANGES_REQUESTED'
    assert not target.exists()


def test_author_context_dies_on_exit_and_cannot_cross_threads(wire):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context

    from agent_py_agent.agent.agent_core.host_turn_scope import host_turn_scope
    from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
    from agent_py_agent.agent.workflows.native_governance import (
        current_workflow_author,
        workflow_review_author_scope,
    )
    agent, client = wire
    with host_turn_scope(agent, '', RunParams(run_id='author-scope', request_id='author-scope', save=False),
            reason='author_scope_test', tool_rounds=0) as turn:
        with workflow_review_author_scope(agent, turn):
            assert current_workflow_author(agent) == turn.params.run_id
            copied = copy_context()
            with ThreadPoolExecutor(max_workers=1) as pool:
                assert pool.submit(copied.run, current_workflow_author, agent).result() == ''
        assert copied.run(current_workflow_author, agent) == ''
        turn.runtime_status = 'ok'


def test_pending_review_cannot_be_bypassed_by_patch_output(wire, tmp_path):  # noqa: F811
    from agent_py_agent.agent.workflows.engine import WorkflowEngine
    from agent_py_agent.agent.workflows.native_governance import NativeWorkflowGovernance
    agent, client, store, run, binding, repo, requirement, target = pending_review(wire, tmp_path)
    governance = NativeWorkflowGovernance(agent.tools.operation_store, store, owner_home=agent.home_paths.owner_home_dir,
        owner_id=run.owner_id, author_provider=lambda: '')
    engine = WorkflowEngine(agent.home_paths.owner_home_dir, run_authorizer=governance.require_effect)
    with pytest.raises(PermissionError, match='WORKFLOW_REVIEW_PATCH_FORBIDDEN'):
        engine.resume_workflow_run(run.workflow_run_id, patched_step_output={'value': 7}, resolution_origin='agent')
    current = store.load_run(run.workflow_run_id)
    assert current.revision == run.revision and current.status == 'failed'
    assert not target.exists()


def test_current_definition_cannot_remove_frozen_review_policy(wire, tmp_path):  # noqa: F811
    from dataclasses import replace

    from agent_py_agent.agent.assets.workflow_store import WorkflowStore
    agent, client, store, run, binding, repo, requirement, target = pending_review(wire, tmp_path)
    assets = WorkflowStore(agent.home_paths.owner_home_dir)
    current = assets.get_workflow('native-review')
    metadata = {key: value for key, value in current.descriptor.metadata.items() if key != 'workflow_review_policy'}
    assets.save_workflow(replace(current, descriptor=replace(current.descriptor, metadata=metadata)))
    client.send(client.prepare('workflow_runs.resume', {'workflow_run_id': run.workflow_run_id}, expected_revision=run.revision))
    saved = store.load_run(run.workflow_run_id)
    assert saved.status == 'failed' and saved.steps[0].error_code == 'WORKFLOW_REVIEW_REQUIRED'
    assert not target.exists()


def test_explicit_changed_script_invalidates_static_old_review(wire, tmp_path):  # noqa: F811
    from agent_py_agent.agent.assets.script_store import ScriptStore
    from agent_py_agent.agent.workflows.engine import WorkflowEngine
    from agent_py_agent.agent.workflows.native_governance import NativeWorkflowGovernance
    agent, client, store, run, binding, repo, requirement, target = pending_review(wire, tmp_path)
    repo.record_independent_review(VerificationContext(run.owner_id, '', run.workflow_run_id),
        IndependentReviewRecord('old-pass', binding['requirement_id'], 'reviewer', requirement.author_principal_id,
            binding['input_version'], 'pass', 'workflow_effect.v1', owner_ref=run.owner_id))
    scripts = ScriptStore(agent.home_paths.owner_home_dir)
    from agent_py_agent.agent.assets.descriptor import AssetDescriptor
    scripts.save_script(AssetDescriptor(id='reviewed', kind='script', name='审核脚本'), 'print(\'{"value":8}\')')
    governance = NativeWorkflowGovernance(agent.tools.operation_store, store, owner_home=agent.home_paths.owner_home_dir,
        owner_id=run.owner_id, author_provider=lambda: '')
    engine = WorkflowEngine(agent.home_paths.owner_home_dir, run_authorizer=governance.require_effect)
    changed = engine.resume_workflow_run(run.workflow_run_id, allow_script_drift=True)
    assert changed.status == 'failed' and changed.steps[0].error_code == 'WORKFLOW_REVIEW_STALE'
    assert not target.exists()


def test_native_author_invoker_uses_live_original_scope_and_canonical_attempt(wire, monkeypatch):  # noqa: F811
    import copy
    from concurrent.futures import ThreadPoolExecutor

    from agent_py_agent.agent.agent_core.host_turn_scope import host_turn_scope
    from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
    from agent_py_agent.agent.workflows.native_governance import (
        current_workflow_author,
        workflow_review_author_scope,
    )

    agent, _ = wire
    from types import SimpleNamespace

    record = SimpleNamespace(workflow_run_id='author-worker', owner_id=agent.home_paths.owner_id)
    params = RunParams(run_id='author-worker', request_id='author-worker', save=False)
    with host_turn_scope(agent, '', params, reason='author_worker_test', tool_rounds=0) as turn:
        with pytest.raises(ValueError, match='原宿主执行轮'):
            with workflow_review_author_scope(agent, copy.copy(turn)):
                pytest.fail('复制宿主句柄不能签出作者')
        with pytest.raises(ValueError, match='原宿主执行轮'):
            turn.require(agent, copy.copy(turn.params))
        with ThreadPoolExecutor(max_workers=1) as pool:
            with workflow_review_author_scope(agent, turn,
                    authorize=lambda record, phase: current_workflow_author(agent),
                    workflow_run_id=record.workflow_run_id) as invoke:
                assert pool.submit(invoke, record, 'preflight').result() == turn.params.run_id
                wrong = copy.copy(record)
                wrong.workflow_run_id = 'another-workflow-run'
                with pytest.raises(PermissionError, match='WORKFLOW_REVIEW_AUTHORIZER_RUN_MISMATCH'):
                    invoke(wrong, 'preflight')
                wrong.trigger_kind = 'subworkflow'
                wrong.parent_workflow_run_id = record.workflow_run_id
                with pytest.raises(PermissionError, match='WORKFLOW_REVIEW_AUTHORIZER_RUN_MISMATCH'):
                    invoke(wrong, 'preflight')
                with pytest.raises(TypeError):
                    invoke(lambda: pytest.fail('任意函数不能借审核身份'))
                with monkeypatch.context() as patch:
                    patch.setattr('agent_py_agent.agent.workflows.native_governance.os.getpid', lambda: -1)
                    with pytest.raises(ValueError, match='原宿主执行轮'):
                        invoke(record, 'preflight')
                # 原canonical门拒绝时不能凭已签闭包继续；不替该门补发attempt。
                def reject(*args, **kwargs):
                    raise PermissionError('TEST_CANONICAL_ATTEMPT_REVOKED')
                with monkeypatch.context() as patch:
                    patch.setattr(agent.tools.operation_store, 'require_authority', reject)
                    with pytest.raises(PermissionError, match='TEST_CANONICAL_ATTEMPT_REVOKED'):
                        pool.submit(invoke, record, 'preflight').result()
            with pytest.raises(ValueError, match='原宿主执行轮'):
                pool.submit(invoke, record, 'preflight').result()
        turn.runtime_status = 'ok'
    with pytest.raises(ValueError, match='原宿主执行轮'):
        invoke(record, 'preflight')


def test_native_author_worker_loses_scope_when_original_stack_exits(wire):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from agent_py_agent.agent.agent_core.host_turn_scope import host_turn_scope
    from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
    from agent_py_agent.agent.workflows.native_governance import (
        current_workflow_author,
        workflow_review_author_scope,
    )

    agent, _ = wire
    entered, released = Event(), Event()

    def observe_after_exit(record, phase):
        entered.set()
        assert released.wait(5)
        return current_workflow_author(agent)

    with host_turn_scope(agent, '', RunParams(run_id='author-source-exit', request_id='author-source-exit', save=False),
            reason='author_source_exit_test', tool_rounds=0) as turn:
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                from types import SimpleNamespace
                record = SimpleNamespace(workflow_run_id=turn.params.run_id, owner_id=agent.home_paths.owner_id)
                with workflow_review_author_scope(agent, turn, authorize=observe_after_exit,
                        workflow_run_id=record.workflow_run_id) as invoke:
                    future = pool.submit(invoke, record, 'preflight')
                    assert entered.wait(5)
            finally:
                released.set()
            assert future.result() == ''
        turn.runtime_status = 'ok'


def test_declared_review_without_host_authorizer_refuses_before_any_effect(tmp_path):
    from agent_py_agent.agent.workflows.business_scope import WorkflowPolicyRefusal
    from agent_py_agent.agent.workflows.engine import WorkflowEngine

    definition = flow('no-review-host', [{'step_id': 'effect', 'name': 'effect', 'mode': 'tool_call',
        'on_error': 'fail', 'tool_spec': {'tool_name': 'write_file', 'arguments': {'path': 'ignored'}}}])
    definition['descriptor']['metadata']['workflow_review_policy'] = {'steps': ['effect']}
    calls = []
    engine = WorkflowEngine(tmp_path, tool_step_executor=lambda *args: calls.append(args))
    with pytest.raises(WorkflowPolicyRefusal) as failure:
        engine.run_workflow(definition)
    assert failure.value.error_code == 'WORKFLOW_REVIEW_SERVICE_UNAVAILABLE'
    assert failure.value.details['effect_outcome'] == 'not_started' and calls == []
    assert engine.store.list_runs(limit=10) == []


@pytest.mark.parametrize('policy', [None, {'steps': []}])
def test_optional_or_empty_review_policy_needs_no_review_service(tmp_path, policy):
    from agent_py_agent.agent.workflows.engine import WorkflowEngine
    from agent_py_agent.agent.workflows.models import WorkflowRunRecord

    engine = WorkflowEngine(tmp_path)
    run = WorkflowRunRecord('qa-empty-policy', 'qa-global', '', 'manual', 'running', 1, 0, 0)
    engine._authorize_run(run, 'preflight', definition={'descriptor': {'metadata': {'workflow_review_policy': policy}}})
    assert run._declared_review_required is False


@pytest.mark.parametrize('policy', [{}, {'steps': 'effect'}, {'steps': [], 'minimum_reviews': 0}])
def test_invalid_declared_review_policy_is_not_silently_absent(tmp_path, policy):
    from agent_py_agent.agent.workflows.business_scope import WorkflowPolicyRefusal
    from agent_py_agent.agent.workflows.engine import WorkflowEngine
    from agent_py_agent.agent.workflows.models import WorkflowRunRecord

    engine = WorkflowEngine(tmp_path)
    run = WorkflowRunRecord('qa-invalid-policy', 'qa-global', '', 'manual', 'running', 1, 0, 0)
    with pytest.raises(WorkflowPolicyRefusal, match='WORKFLOW_REVIEW_POLICY_INVALID'):
        engine._authorize_run(run, 'preflight', definition={'descriptor': {'metadata': {'workflow_review_policy': policy}}})
