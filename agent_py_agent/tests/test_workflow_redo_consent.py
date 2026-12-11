"""前台消息、普通授权和另一运行的批准均不能代替该运行准确步骤的本人决定。"""
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.tool_loop.round_execution import (
    _build_runtime_approval_request,
)
from agent_py_agent.agent.contracts.tool_approval import ToolApprovalDecision
from agent_py_agent.agent.tooling.executor import ToolExecutor, ToolExecutorRequest
from agent_py_agent.agent.tooling.workflows_tool import WorkflowsTool
from agent_py_agent.agent.workflows.run_store import steps_awaiting_decision
from agent_py_agent.tests._tool_runtime_harness import (
    canonical_test_call,
    runtime_snapshot_for_tools,
)
from agent_py_agent.tests.test_pa_run_robustness import _WORKFLOW, _engine, _result
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import OWNERS, _case
from agent_py_agent.tests.test_tool_approval_foreground_scope import _foreground


def _paused(tmp_path, owner, message):
    from agent_py_agent.agent.assets.workflow_store import WorkflowStore

    agent = _case(tmp_path, owner)[0] if owner == 'tui-local-main' else _foreground(tmp_path, kind='user').agent
    home = agent.home_paths
    engine = _engine(home.owner_home_dir, [_result(ok=False, outcome='unknown', basis='undetermined'), _result(ok=True)])
    engine.owner_id = home.owner_id
    WorkflowStore(home.owner_home_dir).save_workflow(deepcopy(_WORKFLOW))
    first = engine.run_workflow(deepcopy(_WORKFLOW), {}, concurrency_policy='skip_if_running')
    current = SimpleNamespace(turn_trigger=None, source='run', root_user_prompt=message)
    tool = WorkflowsTool(home.owner_home_dir, engine=engine, owner_id=home.owner_id, run_params_provider=lambda: current)
    return agent, tool, engine, first


def _accept_request(tmp_path, agent, request):
    from agent_py_agent.agent.conversation.agent_tool_approval import (
        publish_agent_tool_approval,
        wait_for_agent_tool_approval,
    )
    from agent_py_agent.agent.delivery import ChannelCapabilities
    from agent_py_agent.agent.gateway_parts.permission_bridge import (
        write_gateway_permission_decision,
    )
    from agent_py_agent.agent.gateway_parts.private_interaction_service import (
        resolve_private_interaction,
    )
    from agent_py_agent.agent.gateway_parts.stream_writer import BufferedChunkStreamWriter

    if agent.home_paths.owner_kind == 'main':
        path = tmp_path / 'consent-chunks.jsonl'
        writer = BufferedChunkStreamWriter(path, interactive_approvals=True)
        try:
            write_gateway_permission_decision(path, request, ToolApprovalDecision(request.permission_id, 'approved'))
            decision = ToolApprovalDecision.from_mapping(writer.request_permission(request.to_dict()))
            prompts = [json.loads(line) for line in path.read_text().splitlines()]
            row, = [item for item in prompts if item['kind'] == 'permission_requested']
            assert row['permission']['description'] == request.description
        finally:
            writer.close()
    else:
        cards = []
        actor = agent.config.my_agent_owner_id

        def deliver(target, card, *, idempotency_key):
            assert target == actor and idempotency_key
            cards.append(card)
            return {'message_id': 'om_consent_test', 'chat_id': 'oc_private_test'}

        agent.config.feishu_session_lock_enabled = False
        agent.channel_registry.register_adapter('feishu', SimpleNamespace(send_control_card=deliver),
            capabilities=ChannelCapabilities(proactive=True, control_cards=True))
        params = agent._current_run_params
        handle = publish_agent_tool_approval(agent, run_id=params.task_id,
            thread_id=params.task_attributes['conversation_thread_id'], request_value=request)
        assert len(cards) == 1 and request.description.splitlines()[0] in json.dumps(cards[0], ensure_ascii=False)
        control = json.loads(handle.path.read_text())['im_control']
        body = {key: control[key] for key in ('reference', 'message_id', 'chat_id')}
        response = resolve_private_interaction(agent, {**body, 'decision': 'approved'}, channel='feishu', actor_id=actor)
        assert response['ok'] and response['permission_id'] == request.permission_id
        decision = wait_for_agent_tool_approval(handle)
    assert decision.approved
    return request.approved_binding(decision)


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('reply', ['继续', '选择第二个分支'])
@pytest.mark.parametrize('include_step_scope', [False, True], ids=['legacy-call', 'scoped-call'])
def test_foreground_message_alone_cannot_settle_unknown_effect(tmp_path, owner, reply, include_step_scope):
    _, tool, engine, run = _paused(tmp_path, owner, reply)
    params = {'action': 'settle_run', 'workflow_run_id': run.workflow_run_id, 'decision': 'redo'}
    if include_step_scope:
        params.update(step_ids=['collect'], expected_revision=run.revision, resolution_origin='user')
    result = tool.execute(params)
    assert [s.step_id for s in steps_awaiting_decision(engine.store.load_run(run.workflow_run_id))] == ['collect']
    assert result.error_code == 'WORKFLOW_SETTLE_DECISION_NOT_PERMITTED'
    assert result.effect_outcome == 'not_started'
    with pytest.raises(PermissionError, match='WORKFLOW_SETTLE_DECISION_NOT_PERMITTED'):
        engine.settle_workflow_run(run.workflow_run_id, 'redo', actor={'foreground_user': True})
    assert engine.store.load_run(run.workflow_run_id).revision == run.revision


@pytest.mark.parametrize('owner', OWNERS)
def test_engine_rechecks_selected_steps_and_revision_under_the_run_lock(tmp_path, owner):
    from dataclasses import replace

    from agent_py_agent.agent.workflows.run_store import WorkflowRedoDecision

    _, _, engine, run = _paused(tmp_path, owner, '核对原运行')
    bound = WorkflowRedoDecision.for_record(run)
    for other in (replace(bound, owner_id='other-owner'), replace(bound, workflow_run_id='other-run'),
                  replace(bound, step_ids=('different-step',)), replace(bound, revision=bound.revision + 1)):
        with pytest.raises(PermissionError, match='WORKFLOW_SETTLE_DECISION_NOT_PERMITTED'):
            engine.settle_workflow_run(run.workflow_run_id, 'redo', actor={'foreground_user': True}, redo_decision=other)
    assert engine.store.load_run(run.workflow_run_id).revision == run.revision


@pytest.mark.parametrize('owner', OWNERS)
def test_only_current_owner_approval_runs_the_selected_steps(tmp_path, owner):
    agent, tool, engine, run = _paused(tmp_path, owner, '核对这一轮的执行结果')
    snapshot = runtime_snapshot_for_tools({'workflows': tool}, run_id='durable-task')
    params = {'action': 'settle_run', 'workflow_run_id': run.workflow_run_id, 'decision': 'redo',
              'expected_revision': run.revision, 'step_ids': ['collect']}
    def execute(arguments, receipts=()):
        call = canonical_test_call(snapshot, 'workflows', arguments, call_id='consent-call',
                                   operation_id='consent-operation', idempotency_key='consent-key')
        return ToolExecutor().execute(ToolExecutorRequest(call=call, runtime_snapshot=snapshot,
            workspace_root=tmp_path, workspace_roots=(tmp_path,), write_boundary={'approved_actions': list(receipts)},
            approval_mode='auto', operation_store_required=False, operation_owner_id=agent.home_paths.owner_id))
    pending = execute(params)
    assert pending.decision.status == 'ask' and pending.decision.evidence['human_confirmation_required'] is True
    loop = SimpleNamespace(agent=agent, params=SimpleNamespace(tool_runtime_snapshot=snapshot, request_id='consent-request'),
                           tool_rounds=1, actor='model')
    request, valid = _build_runtime_approval_request(loop, 0, pending)
    assert valid
    assert [option['decision'] for option in request.options] == ['approved', 'denied']
    assert run.workflow_run_id in request.description and 'collect' in request.description and '可能已经生效' in request.description
    binding = _accept_request(tmp_path, agent, request)
    for changed in ({**params, 'workflow_run_id': 'another-run'}, {**params, 'step_ids': ['different-step']},
                    {**params, 'expected_revision': run.revision + 1}):
        assert not execute(changed, [binding]).result.ok
    assert not execute(params, [{**binding, 'owner_id': 'other-owner'}]).result.ok
    assert not execute(params, [{**binding, 'approval_expires_at': '1'}]).result.ok
    assert engine.store.load_run(run.workflow_run_id).revision == run.revision
    approved = execute(params, [binding])
    assert approved.result.ok, approved.result.output
    payload = json.loads(approved.result.output)
    assert payload['settled_step_ids'] == ['collect'] and payload['redo']['workflow_run_id'] != run.workflow_run_id
    redo = engine.store.load_run(payload['redo']['workflow_run_id'])
    assert redo.status == 'succeeded' and redo.inputs == run.inputs
    replayed = execute(params, [binding])
    assert replayed.result.ok and json.loads(replayed.result.output)['redo']['workflow_run_id'] == payload['redo']['workflow_run_id']
    assert len(engine.store.list_runs(workflow_id=run.workflow_id)) == 2
