"""私卡重投先绑定原操作摘要，即使原执行范围已恢复为当前。"""
import hashlib
import json

import pytest

from agent_py_agent.agent.conversation.agent_tool_approval import (
    _transition_path,
    wait_for_agent_tool_approval,
)
from agent_py_agent.agent.conversation.tool_approval_scope import tool_approval_scope_is_current
from agent_py_agent.agent.gateway_parts import control_operation_service as ops
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.io import _turn_transition_path
from agent_py_agent.agent.gateway_parts.private_interaction_service import (
    resolve_private_interaction,
)
from agent_py_agent.tests.test_approval_waiter_retirement import held_original_lock
from agent_py_agent.tests.test_private_approval_decision import local_approval_case, post


@pytest.mark.parametrize('owner_kind', ['main', 'user'])
def test_current_private_card_replays_prepared_and_consumed_original(tmp_path, owner_kind):
    with local_approval_case(tmp_path, owner_kind=owner_kind) as (world, server, handle, card):
        actor = world.params.host_channel_actor.actor_id
        body = {**card, 'decision': 'approved'}
        original_row = handle.path.read_bytes()
        with held_original_lock(_transition_path(handle.path)):
            assert post(server, body, actor=actor)[0] == 503

        [receipt_path] = (world.paths.root / 'control_operations').glob('*.json')
        operation_id = receipt_path.stem
        prepared = ops.read_gateway_control_operation(world.paths, operation_id, read_only=True)
        assert prepared.state == 'prepared'
        assert (prepared.owner_provider, prepared.owner_kind, prepared.owner_id) == (
            ('local', 'main', 'main') if owner_kind == 'main' else ('feishu', 'user', actor)
        )
        assert tool_approval_scope_is_current(world.agent, handle.scope)

        def resolve(request, actor_id=actor):
            return resolve_private_interaction(world.agent, request, channel='feishu',
                                               actor_id=actor_id, approval_paths=world.paths)

        prepared_bytes = receipt_path.read_bytes()
        with pytest.raises(ValueError):
            resolve(body, 'ou_other')
        for change in ({'decision': 'denied'}, {'message_id': 'om_other'}, {'chat_id': 'oc_other'}):
            with pytest.raises(ops.GatewayControlOperationConflict):
                resolve({**body, **change})
        assert receipt_path.read_bytes() == prepared_bytes
        assert handle.path.read_bytes() == original_row

        queued = resolve(body)
        assert queued['status'] == 'queued' and queued['operation_id'] == operation_id
        row = json.loads(handle.path.read_bytes())
        assert row['status'] == 'pending'
        assert row['decision_input'] == {'operation_id': operation_id, 'input_digest': prepared.input_digest}
        assert wait_for_agent_tool_approval(handle).decision == 'approved'

        consumed_bytes = handle.path.read_bytes()
        assert tool_approval_scope_is_current(world.agent, handle.scope)
        result = resolve(body)
        assert result['ok'] and result['decision'] == 'approved'
        assert result['permission_id'] == handle.request.permission_id
        completed = ops.read_gateway_control_operation(world.paths, operation_id, read_only=True)
        assert completed.state == 'completed' and completed.result['details'] == result
        completed_bytes = receipt_path.read_bytes()

        with pytest.raises(ops.GatewayControlOperationConflict):
            resolve({**body, 'decision': 'denied'})
        assert resolve(body) == result
        assert receipt_path.read_bytes() == completed_bytes
        assert handle.path.read_bytes() == consumed_bytes
        assert list(receipt_path.parent.glob('*.json')) == [receipt_path]


@pytest.mark.parametrize('owner_kind', ['main', 'user'])
@pytest.mark.parametrize('existing_lock', [False, True], ids=['first', 'prior-transition'])
def test_first_current_private_card_keeps_synchronous_decision(tmp_path, monkeypatch, owner_kind, existing_lock):
    with local_approval_case(tmp_path, owner_kind=owner_kind) as (world, _server, handle, card):
        assert tool_approval_scope_is_current(world.agent, handle.scope)
        actor = world.params.host_channel_actor.actor_id
        reference_hash = hashlib.sha256(card['reference'].encode()).hexdigest()
        scope = GatewayControlScope(actor, 'feishu', handle.scope.thread_id,
                                    metadata={'message_id': f'private-approval:{reference_hash}'})
        operation_id, _ = ops.gateway_control_operation_identity(scope, 'private_tool_approval')
        real_transition = ops.gateway_control_operation_transition
        transition = _turn_transition_path(world.paths, f'control-operation:{operation_id}')
        if existing_lock:
            transition.parent.mkdir(parents=True, exist_ok=True)
            transition.with_name(transition.name + '.lock').touch()
        transitions = world.paths.root / 'turn_transitions'
        original_transitions = set(transitions.glob('*.transition.lock'))
        assert (transition.with_name(transition.name + '.lock') in original_transitions) is existing_lock
        acquired = []

        def observed_transition(paths, candidate):
            acquired.append(candidate)
            return real_transition(paths, candidate)

        monkeypatch.setattr(ops, 'gateway_control_operation_transition', observed_transition)
        result = resolve_private_interaction(world.agent, {**card, 'decision': 'denied'},
            channel='feishu', actor_id=actor, approval_paths=world.paths)
        assert result['ok'] and result['decision'] == 'denied'
        assert wait_for_agent_tool_approval(handle).decision == 'denied'
        assert not list((world.paths.root / 'control_operations').glob('*.json'))
        assert set(transitions.glob('*.transition.lock')) == original_transitions
        assert acquired == ([operation_id] if existing_lock else [])
