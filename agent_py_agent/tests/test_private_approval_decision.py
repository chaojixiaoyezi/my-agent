"""原本机等待线程核验原私卡点击及真实前台、子代理和孙代理的审批回执。"""
import http.client
import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.auth.manager import AuthManager
from agent_py_agent.agent.auth.middleware import AuthMiddleware
from agent_py_agent.agent.contracts.tool_approval import build_tool_approval_request
from agent_py_agent.agent.conversation.agent_tool_approval import (
    publish_agent_tool_approval,
    wait_for_agent_tool_approval,
)
from agent_py_agent.agent.delivery import ChannelCapabilities
from agent_py_agent.agent.gateway_parts import control_operation_service as ops
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.tooling.runtime_contracts import ToolCall
from agent_py_agent.tests.test_credential_card_validation import post as post_card
from agent_py_agent.tests.test_tool_approval_foreground_scope import _foreground


def post(server, body, *, actor='ou_synthetic'):
    return post_card(server, {'actor_id': actor}, body)


def _get_original_status(server, receipt):
    connection = http.client.HTTPConnection('127.0.0.1', server.server.server_address[1], timeout=3)
    headers = {'X-Gateway-Token': server._local_client_credential, 'X-User-Id': receipt.user_id,
        'X-Channel': receipt.channel, 'X-Conversation-Id': receipt.conversation_id,
        'X-Channel-Chat-Type': receipt.channel_chat_type, 'X-Channel-Chat-Id': receipt.channel_chat_id}
    try:
        connection.request('GET', '/control-status/' + receipt.operation_id, headers=headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


@contextmanager
def local_approval_case(tmp_path, kind='foreground', *, owner_kind='user'):
    world = _foreground(tmp_path, kind=owner_kind)
    agent = world.agent
    agent.config.feishu_session_lock_enabled = False
    if owner_kind == 'main':
        from agent_py_agent.agent.user_space.admin_channel_identity import (
            bind_admin_channel_identity,
        )

        bind_admin_channel_identity(agent.home_paths.root, 'feishu', world.params.host_channel_actor.actor_id)
    agent.channel_registry.register_adapter('feishu', SimpleNamespace(send_control_card=lambda *_a, **_kw:
        {'message_id': 'om_local_approval', 'chat_id': 'oc_private_synthetic'}),
        capabilities=ChannelCapabilities(control_cards=True, proactive=True))
    selected, thread_id, attempt = 'durable-task', world.thread.thread_id, world.params.attempt_id
    for _ in range({'foreground': 0, 'child': 1, 'grandchild': 2}[kind]):
        task = agent.subagents.create_run(goal='审批测试', root_id='durable-task', parent_id=selected)
        task = agent.subagents.lifecycle.prepare_runner_attempt(task.id)
        selected, thread_id, attempt = task.id, task.agent_thread_id, task.runner_active_attempt_id
    request = build_tool_approval_request(ToolCall(call_id='approval-call', tool_name='controlled_exec',
        arguments={'apply': True}, source_protocol='native', schema_hash='sha256:approval',
        run_id=selected, turn_id='approval-turn', attempt_id=attempt), request_id='approval-message',
        round_number=1, call_index=1, description='测试私卡决定')
    handle = publish_agent_tool_approval(agent, run_id=selected, thread_id=thread_id, request_value=request)
    im_control = json.loads(handle.path.read_text())['im_control']
    body = {key: im_control[key] for key in ('reference', 'message_id', 'chat_id')}
    server = GatewayHTTPServer(0, world.paths, params=GatewayHTTPServerParams(agent=agent,
        auth_middleware=AuthMiddleware(AuthManager())))
    try:
        server.start()
        yield world, server, handle, body
    finally:
        server.stop()


@pytest.mark.parametrize('decision', ['approved', 'denied'])
def test_http_input_is_applied_only_by_original_waiter(tmp_path, decision):
    with local_approval_case(tmp_path) as (world, server, handle, body):
        original_claim = world.path.read_bytes()
        before = handle.path.read_bytes()
        body['decision'] = decision
        status, result = post(server, body)
        assert status == 200 and result['ok'], (status, result)
        assert handle.path.read_bytes() != before
        receipt_id = result['operation_id']
        pending = json.loads(handle.path.read_text())
        assert pending['status'] == 'pending'
        assert pending['decision_input']['operation_id'] == receipt_id
        receipt = ops.reconcile_gateway_control_operation(world.agent, world.paths, receipt_id)
        assert receipt.state == 'executing'
        assert _get_original_status(server, receipt)[1]['control_state'] == 'executing'
        assert wait_for_agent_tool_approval(handle).decision == decision
        row_after = handle.path.read_bytes()
        receipt = ops.reconcile_gateway_control_operation(world.agent, world.paths, receipt_id)
        assert receipt.state == 'completed' and receipt.result['details']['decision'] == decision
        assert post(server, body)[1]['decision'] == decision
        assert handle.path.read_bytes() == row_after
        assert world.path.read_bytes() == original_claim
        with pytest.raises(ValueError, match='original waiter'):
            handle.decision_input()


@pytest.mark.parametrize('field', ['message_id', 'chat_id'])
def test_first_click_requires_exact_original_delivered_card_before_receipt(tmp_path, field):
    with local_approval_case(tmp_path) as (world, server, handle, body):
        before = handle.path.read_bytes()
        status, _ = post(server, {**body, 'decision': 'approved', field: 'wrong-' + field})
        assert status == 403
        assert handle.path.read_bytes() == before
        assert not list((world.paths.root / 'control_operations').glob('*.json'))


@pytest.mark.parametrize('owner_kind', ['main', 'user'])
@pytest.mark.parametrize('lock_kind', ['transition', 'json'])
def test_busy_before_input_keeps_first_click_retryable(tmp_path, owner_kind, lock_kind):
    from agent_py_agent.agent.conversation.agent_tool_approval import _transition_path
    from agent_py_agent.tests.test_approval_waiter_retirement import held_original_lock

    with local_approval_case(tmp_path, owner_kind=owner_kind) as (world, server, handle, card):
        actor = world.params.host_channel_actor.actor_id
        body = {**card, 'decision': 'approved'}
        lock_path = _transition_path(handle.path) if lock_kind == 'transition' else handle.path
        before = handle.path.read_bytes()
        with held_original_lock(lock_path):
            assert post(server, body, actor=actor)[0] == 503
        assert handle.path.read_bytes() == before
        [receipt_path] = (world.paths.root / 'control_operations').glob('*.json')
        receipt = ops.read_gateway_control_operation(world.paths, receipt_path.stem, read_only=True)
        assert (receipt.owner_provider, receipt.owner_kind) == (
            'local' if owner_kind == 'main' else 'feishu', owner_kind,
        )
        assert receipt.state == 'prepared' and receipt.private_approval['decision'] == 'approved'
        assert ops.reconcile_gateway_control_operation(world.agent, world.paths, receipt.operation_id) == receipt

        assert post(server, body, actor='ou_foreign')[0] == 403
        assert post(server, {**body, 'message_id': 'om_changed'}, actor=actor)[0] == 403
        assert post(server, {**body, 'decision': 'denied'}, actor=actor)[0] == 403
        assert handle.path.read_bytes() == before
        assert ops.read_gateway_control_operation(world.paths, receipt.operation_id) == receipt

        status, queued = post(server, body, actor=actor)
        assert status == 200 and queued['operation_id'] == receipt.operation_id
        assert queued['status'] == 'queued'
        assert wait_for_agent_tool_approval(handle).decision == 'approved'
        completed = ops.reconcile_gateway_control_operation(world.agent, world.paths, receipt.operation_id)
        assert completed.state == 'completed'
        assert post(server, body, actor=actor)[1]['decision'] == 'approved'


def test_busy_input_retry_rechecks_original_card_deadline(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation.agent_tool_approval import _transition_path
    from agent_py_agent.agent.gateway_parts import private_approval_control as private
    from agent_py_agent.tests.test_approval_waiter_retirement import held_original_lock

    with local_approval_case(tmp_path) as (_world, server, handle, card):
        body = {**card, 'decision': 'approved'}
        with held_original_lock(_transition_path(handle.path)):
            assert post(server, body)[0] == 503
        before = handle.path.read_bytes()
        deadline = json.loads(before)['im_control']['expires_at']
        monkeypatch.setattr(private, 'time', SimpleNamespace(time=lambda: deadline))
        assert post(server, body)[0] == 403
        assert handle.path.read_bytes() == before


@pytest.mark.parametrize('reason', ['cancel', 'expiry', 'claim', 'personal_lock'])
def test_pending_input_retires_only_in_original_waiter_without_later_approval(tmp_path, monkeypatch, reason):
    from agent_py_agent.agent.contracts.tool_approval import ToolApprovalDecision
    from agent_py_agent.agent.conversation import agent_tool_approval as approval
    from agent_py_agent.agent.gateway_parts import private_interaction_service as private
    with local_approval_case(tmp_path) as (world, server, handle, body):
        agent = world.agent
        body['decision'] = 'approved'
        queued = post(server, body)[1]
        assert ops.read_gateway_control_operation(world.paths, queued['operation_id']).state == 'executing'
        original_claim = world.path.read_bytes()
        token = SimpleNamespace(cancelled=reason == 'cancel')
        with monkeypatch.context() as scoped:
            if reason == 'expiry':
                scoped.setattr(approval, 'time', SimpleNamespace(time=lambda: handle.request.requested_at + 100000,
                                                               sleep=time.sleep))
            elif reason == 'claim':
                claims = agent.conversation_store.claims
                prior = claims.load_report(handle.scope.thread_id)[0]
                claims.finish({'thread_id': handle.scope.thread_id, 'claim_id': prior['claim_id'], 'status': 'finished'})
                claims.acquire({'thread_id': handle.scope.thread_id, 'task_id': handle.scope.run_id, 'reason': 'thread_goal_continue'})
            elif reason == 'personal_lock':
                # 只替代当前密码状态查询，实际决定仍由原waiter/锁/行/typed source提交；不伪造执行scope。
                scoped.setattr(private, 'private_interaction_lock_error_from_config', lambda *_a, **_k: 'IM_UNLOCK_REQUIRED')
            decision = wait_for_agent_tool_approval(handle, cancellation_token=token)
        expected = 'cancelled' if reason == 'cancel' else 'denied' if reason == 'expiry' else 'unavailable'
        assert decision.decision == expected
        row = json.loads(handle.path.read_text())
        assert row['status'] == 'decided' and row['decision']['decision'] == expected
        assert row['decision_input']['operation_id'] == queued['operation_id']
        assert row['decision'] == decision.to_dict()
        assert ToolApprovalDecision.from_mapping(row['decision']) == decision
        ops.reconcile_gateway_control_operation(world.agent, world.paths, queued['operation_id'])
        receipt = ops.read_gateway_control_operation(server.paths, queued['operation_id'])
        assert receipt.state == 'completed' and receipt.result['details']['ok'] is False
        assert receipt.result['details']['decision'] == expected
        assert world.path.read_bytes() == original_claim
        assert not (server.paths.terminal / world.path.name).exists()


def test_real_cancel_after_recorded_approval_does_not_rewrite_user_decision(tmp_path, monkeypatch):
    with local_approval_case(tmp_path) as (world, server, handle, body):
        body['decision'] = 'approved'
        queued = post(server, body)[1]
        assert ops.read_gateway_control_operation(world.paths, queued['operation_id']).state == 'executing'
        assert handle.decision_input().decision == 'approved'
        saved = handle.path.read_bytes()
        assert wait_for_agent_tool_approval(handle, cancellation_token=SimpleNamespace(cancelled=True)).decision == 'cancelled'
        assert handle.path.read_bytes() == saved
        ops.reconcile_gateway_control_operation(world.agent, world.paths, queued['operation_id'])
        receipt = ops.read_gateway_control_operation(server.paths, queued['operation_id'])
        assert receipt.state == 'completed' and receipt.result['details']['decision'] == 'approved'
        assert post(server, {**body, 'decision': 'cancel'})[1]['error_code'] == 'IM_INTERACTION_ALREADY_HANDLED'


def test_original_private_cancel_wins_pending_input_and_is_not_late_approval(tmp_path, monkeypatch):
    with local_approval_case(tmp_path) as (world, server, handle, body):
        body['decision'] = 'approved'
        queued = post(server, body)[1]
        assert ops.read_gateway_control_operation(world.paths, queued['operation_id']).state == 'executing'
        assert post(server, {**body, 'decision': 'cancel'})[1]['decision'] == 'cancelled'
        assert wait_for_agent_tool_approval(handle).decision == 'cancelled'
        saved = handle.path.read_bytes()
        ops.reconcile_gateway_control_operation(world.agent, world.paths, queued['operation_id'])
        receipt = ops.read_gateway_control_operation(world.paths, queued['operation_id'])
        assert receipt.state == 'completed' and receipt.result['details']['decision'] == 'cancelled'
        assert receipt.result['details']['ok'] is False
        assert handle.path.read_bytes() == saved


def test_partial_input_failure_is_unknown_and_never_silently_queued_again(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import private_approval_control as private
    world = _foreground(tmp_path, kind='user')
    agent = world.agent
    agent.config.feishu_session_lock_enabled = False
    agent.channel_registry.register_adapter('feishu', SimpleNamespace(send_control_card=lambda *_a, **_k:
        {'message_id': 'om_local_lost', 'chat_id': 'oc_private_synthetic'}),
        capabilities=ChannelCapabilities(control_cards=True, proactive=True))
    request = build_tool_approval_request(ToolCall(call_id='local-lost-call', tool_name='controlled_exec',
        arguments={'apply': True}, source_protocol='native', schema_hash='sha256:local-lost', run_id='durable-task',
        turn_id='local-turn', attempt_id=world.params.attempt_id), request_id='local-lost-request',
        round_number=1, call_index=1, description='合成输入部分失败')
    handle = publish_agent_tool_approval(agent, run_id='durable-task', thread_id=world.thread.thread_id, request_value=request)
    transport = json.loads(handle.path.read_text())['im_control']
    body = {key: transport[key] for key in ('reference', 'message_id', 'chat_id')}
    body['decision'] = 'approved'
    server = GatewayHTTPServer(0, world.paths, params=GatewayHTTPServerParams(agent=agent,
        auth_middleware=AuthMiddleware(AuthManager())))
    submit, calls = private._submit_approval_input, []
    def lost(*args):
        calls.append(True)
        submit(*args)
        raise BlockingIOError('synthetic-input-response-lost-after-write')
    try:
        server.start()
        with monkeypatch.context() as scoped:
            scoped.setattr(private, '_submit_approval_input', lost)
            assert post(server, body)[0] == 503
        [path] = (world.paths.root / 'control_operations').glob('*.json')
        receipt = ops.read_gateway_control_operation(world.paths, path.stem)
        assert receipt.state == 'terminal_unknown'
        before = handle.path.read_bytes()
        assert wait_for_agent_tool_approval(handle).decision == 'unavailable'
        result = post(server, body)[1]
        assert result['status'] == 'unknown' and calls == [True]
        assert handle.path.read_bytes() == before
        assert json.loads(before)['status'] == 'pending'
    finally:
        server.stop()

def test_original_waiter_rejects_foreign_thread_and_waits_for_permission_lock(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from agent_py_agent.agent.conversation.agent_tool_approval import _transition_path
    from agent_py_agent.tests.test_approval_waiter_retirement import held_original_lock

    with local_approval_case(tmp_path) as (world, server, handle, body):
        status, queued = post(server, {**body, 'decision': 'denied'})
        assert status == 200 and queued['status'] == 'queued'
        before = handle.path.read_bytes()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with pytest.raises(ValueError, match='original waiter is unavailable'):
                pool.submit(handle.decision_input).result(timeout=3)
        with held_original_lock(_transition_path(handle.path)):
            started = time.monotonic()
            assert handle.decision_input() is None
            assert time.monotonic() - started < 0.5
        assert handle.path.read_bytes() == before
        assert wait_for_agent_tool_approval(handle).decision == 'denied'
        receipt = ops.reconcile_gateway_control_operation(world.agent, world.paths, queued['operation_id'])
        assert receipt.state == 'completed' and receipt.result['details']['decision'] == 'denied'
        assert receipt.result['details']['ok'] is True


def test_committed_decision_survives_lost_waiter_response_and_is_not_reapplied(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation import agent_tool_approval as approval

    with local_approval_case(tmp_path) as (world, server, handle, body):
        body['decision'] = 'approved'
        status, queued = post(server, body)
        assert status == 200
        apply = approval._resolve_agent_tool_approval_locked
        lost = OSError('审批决定提交后响应丢失')
        calls = []

        def lose_response(*args, **kwargs):
            calls.append(True)
            apply(*args, **kwargs)
            raise lost

        with monkeypatch.context() as scoped:
            scoped.setattr(approval, '_resolve_agent_tool_approval_locked', lose_response)
            with pytest.raises(OSError) as caught:
                wait_for_agent_tool_approval(handle)
            assert caught.value is lost
        saved = handle.path.read_bytes()
        assert json.loads(saved)['decision']['decision'] == 'approved'
        receipt = ops.reconcile_gateway_control_operation(world.agent, world.paths, queued['operation_id'])
        assert receipt.state == 'completed' and receipt.result['details']['decision'] == 'approved'
        assert post(server, body)[1]['decision'] == 'approved'
        assert calls == [True] and handle.path.read_bytes() == saved

@pytest.mark.parametrize('kind', ['child', 'grandchild'])
@pytest.mark.parametrize('decision', ['approved', 'denied'])
def test_http_child_decision_is_bound_to_the_original_attempt(tmp_path, kind, decision):
    with local_approval_case(tmp_path, kind) as (world, server, handle, body):
        before = world.path.read_bytes()
        body['decision'] = decision
        status, result = post(server, body)
        assert status == 200 and result['decision'] == decision
        saved = handle.path.read_bytes()
        row = json.loads(saved)
        assert row['status'] == 'decided'
        assert row['decision']['decision'] == decision
        assert post(server, body)[1] == result
        repeated = handle.path.read_bytes()
        repeated_row = json.loads(repeated)
        # 本机原直达回执可刷新决定时间，权限、原点击者、决定与执行代次必须逐项保留。
        assert repeated_row['decision'].pop('decided_at') >= row['decision'].pop('decided_at')
        assert repeated_row == row
        opposite = 'denied' if decision == 'approved' else 'approved'
        status, rejected = post(server, {**body, 'decision': opposite})
        assert status == 403 and rejected['error_code'] == 'IM_INTERACTION_INVALID'
        assert handle.path.read_bytes() == repeated
        assert wait_for_agent_tool_approval(handle).decision == decision
        assert world.path.read_bytes() == before


def test_stale_child_card_cannot_approve_the_replacement_attempt(tmp_path):
    with local_approval_case(tmp_path, 'child') as (world, server, handle, body):
        runtime = world.agent.subagents.runtime_db
        run = runtime.agent_run_for_run_id(handle.scope.run_id)
        assert runtime.settle_agent_attempt(agent_run_id=run['agent_run_id'],
            attempt_id=handle.scope.execution_attempt_id)['settled']
        world.agent.subagents.lifecycle.abandon_runner_attempt(handle.scope.run_id, handle.scope.execution_attempt_id)
        changed = world.agent.subagents.lifecycle.prepare_runner_attempt(handle.scope.run_id)
        assert changed.runner_active_attempt_id != handle.scope.execution_attempt_id
        before = world.path.read_bytes()
        status, queued = post(server, {**body, 'decision': 'approved'})
        assert status == 200 and queued['status'] == 'queued'
        assert json.loads(handle.path.read_text())['status'] == 'pending'
        decision = wait_for_agent_tool_approval(handle)
        assert decision.decision == 'unavailable' and decision.reason_code == 'APPROVAL_UNAVAILABLE'
        row = json.loads(handle.path.read_text())
        assert row['decision_input']['operation_id'] == queued['operation_id']
        assert row['decision'] == decision.to_dict()
        receipt = ops.reconcile_gateway_control_operation(world.agent, world.paths, queued['operation_id'])
        assert receipt.state == 'completed' and receipt.result['details']['ok'] is False
        assert receipt.result['details']['decision'] == 'unavailable'
        assert world.agent.subagents.load(handle.scope.run_id).runner_active_attempt_id == changed.runner_active_attempt_id
        assert world.path.read_bytes() == before


def test_default_path_does_not_retry_busy(monkeypatch):
    from agent_py_agent.agent.gateway_parts import private_approval_control as private
    from agent_py_agent.agent.gateway_parts import private_interaction_service as interactions

    error = sqlite3.OperationalError('synthetic boundary busy')
    error.sqlite_errorcode = 5  # SQLite固定协议主码BUSY；不是给真实物理异常补码。
    calls = []
    def fail(*_args, **_kwargs):
        calls.append(True)
        raise error
    monkeypatch.setattr(interactions, 'validated_private_interaction_from_config', fail)
    agent = SimpleNamespace(home_paths=SimpleNamespace(root=Path('.')), config=None)
    receipt = SimpleNamespace(channel='feishu', user_id='test-actor', private_approval={
        'schema_version': 'gateway_private_tool_approval.v1', 'reference': 'test-ref',
        'decision': 'denied', 'message_id': 'test-message', 'chat_id': 'test-chat',
    })
    with pytest.raises(sqlite3.OperationalError) as caught:
        private._submit_approval_input(agent, receipt)
    assert caught.value is error and len(calls) == 1
