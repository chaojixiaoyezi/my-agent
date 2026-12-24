"""普通插话的输入去重、请求摘要与受理。"""

import json

import pytest

from agent_py_agent.agent.gateway_parts import http_handlers
from agent_py_agent.agent.user_space import kept_files


@pytest.fixture(autouse=True)
def _legacy_file_mode():
    with kept_files.writable_process_scope(False):
        yield


@pytest.mark.parametrize("metadata", [{"message_id": "ordinary-message"}, {"gateway_input_request_id": "ordinary-id"}, {}])
def test_explicit_message_keeps_original_append_and_no_new_input_io(tmp_path, monkeypatch, metadata):
    from agent_py_agent.agent.conversation.control_commands import ConversationControlCommand
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts import control_service as control
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths
    from agent_py_agent.agent.settings.config import AgentConfig
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
    agent = SimpleAgent(AgentConfig(my_agent_home=str(tmp_path/'count0-home'), model_backend='echo'), tmp_path/'work')
    store = agent.conversation_store
    thread = store.threads.get_or_create({'canonical_user_id': 'local-agent', 'channel': 'chat',
        'channel_conversation_id': 'count0', 'channel_user_id': 'local-agent'})
    store.tasks.bind({'thread_id': thread.thread_id, 'task_id': 'count0-task', 'status': 'active'})
    scope = control.GatewayControlScope('local-agent', 'chat', 'count0', resolved_owner=OwnerIdentity.local_main(),
        metadata=metadata)
    active = control._active_conversation_task(agent, scope, task_id='count0-task')
    assert active is not None
    method = "append_once" if metadata.get("message_id") else "append"
    original = getattr(store.guidance, method)
    seen = []
    def append(payload, **options):
        assert 'blocking' not in options and 'deadline' not in options
        entry = original(payload, **options)
        seen.append(entry)
        return entry
    def forbidden(*_args, **_options):
        raise AssertionError('Count0 must not enter new input identity/read gate')
    monkeypatch.setattr(store.guidance, method, append)
    monkeypatch.setattr(http_handlers, 'http_input_identity', forbidden)
    read = control.read_json_file_report
    def no_input(path, **options):
        assert path.parent.name != 'input_receipts'
        return read(path, **options)
    monkeypatch.setattr(control, 'read_json_file_report', no_input)
    result = control._steer_active_request(agent, gateway_paths(agent), active, ConversationControlCommand('steer', '保留原路径'), scope)
    assert result.ok and len(seen) == 1
    queue = store.storage.guidance_path('task', 'count0-task')
    assert [json.loads(line) for line in queue.read_text().splitlines()] == [seen[0].to_dict()]


def test_http_identity_and_digest_equal_original_observed_values():
    # 期望值来自完整06原纯入口的独立调用，不在测试中复制hash公式。
    cases = [{'arguments': [{'conversation_id': ' simple ', 'metadata': {'message_id': ' m-identity '}},
                    '普通正文',
                    ' local-agent ',
                    ' chat '],
      'expected': ['gwreq-msg-765312a4571e324c1fbf4b191cf56d53',
                   'ae29155142c197e598e4f63a00b2b9205b3a8194521d132cd4d10b303359bf43']},
     {'arguments': [{'metadata': {'message_id': '编号二', 'conversation_id': '中文会话'}, 'inject': ['原选项']},
                    '带选项的普通正文',
                    'local-user-2',
                    'local'],
      'expected': ['gwreq-msg-3f4fb672b12069cf97f2e8d0470ed7ac',
                   '9d6feda05efc427377887fbcf1a0fc79c3e3cbd17f066810047ba4a7a4914a3d']},
     {'arguments': [{'conversation_id': 'empty', 'metadata': {}}, '无消息编号', 'local-agent', 'chat'],
      'expected': ['', '']}]
    for case in cases:
        body, goal, user, channel = case['arguments']
        actual = http_handlers._http_idempotent_request_identity(body, goal=goal, user_id=user, channel=channel)
        assert actual == tuple(case['expected'])
        if actual[0]:
            request_id, identity = http_handlers.http_input_identity(user_id=user, channel=channel,
                conversation_id=http_handlers._http_conversation_id(body), message_id=body['metadata']['message_id'])
            assert request_id == actual[0] and identity['user_id'] == user.strip()


@pytest.mark.parametrize('operation', ['claim', 'expire', 'materialize'])
def test_replaced_queue_request_with_retired_route_is_preserved(tmp_path, operation):
    from agent_py_agent.agent.gateway_parts import input_delivery_service as inputs
    from agent_py_agent.agent.gateway_parts.io import (
        gateway_turn_transition,
        write_json_file_atomic,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.queue_service import claim_request
    from agent_py_agent.agent.gateway_parts.queued_steer_expiry import expire_queued_steer_locked
    from agent_py_agent.agent.gateway_parts.standalone_sources import ReverseMigrationUnsupported

    paths = gateway_paths_from_root(tmp_path / 'gateway')
    rid = 'preserved'
    prepared = {'id': rid, 'kind': 'ask', 'goal': '原消息', 'metadata': {'client_input_digest': 'digest'}}
    receipt_path = inputs.gateway_input_receipt_path(paths, rid)
    inbox_path = paths.inbox / (rid + '.json')
    with gateway_turn_transition(paths, rid):
        receipt, _ = inputs.load_or_prepare_gateway_input_locked(paths, request_id=rid, client_input_digest='digest',
            client_message_id='message', guidance_dedupe_key='message', prepared_request=prepared)
        inputs.queue_gateway_input_locked(paths, receipt)
        foreign = {**prepared, 'route': {'c_run_id': 'retired'}}
        write_json_file_atomic(inbox_path, foreign)
    before = inbox_path.read_bytes(), receipt_path.read_bytes()
    with pytest.raises(ReverseMigrationUnsupported) as caught:
        if operation == 'claim':
            claim_request(paths, inbox_path)
        else:
            with gateway_turn_transition(paths, rid):
                if operation == 'expire':
                    expire_queued_steer_locked(paths, inbox_path, foreign)
                else:
                    inputs.queue_gateway_input_locked(paths, receipt)
    assert caught.value.error_code == 'GATEWAY_REVERSE_MIGRATION_UNSUPPORTED'
    assert (inbox_path.read_bytes(), receipt_path.read_bytes()) == before
    assert not (paths.terminal / inbox_path.name).exists() and not (paths.processing / inbox_path.name).exists()


@pytest.mark.parametrize('phase', ['processing', 'terminal'])
def test_pending_partial_processing_and_terminal_are_not_reenqueued(tmp_path, monkeypatch, phase):
    from agent_py_agent.agent.gateway_parts import input_delivery_service as inputs
    from agent_py_agent.agent.gateway_parts.io import gateway_turn_transition
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.queue_service import (
        claim_request,
        ensure_gateway_folders,
    )
    from agent_py_agent.agent.gateway_parts.request_worker import (
        terminalize_unhandled_claimed_gateway_request,
    )

    paths = gateway_paths_from_root(tmp_path / 'gateway')
    ensure_gateway_folders(paths)
    rid = 'partial'
    payload = {'id': rid, 'request_id': rid, 'kind': 'ask', 'goal': '原消息', 'metadata': {'client_input_digest': 'digest'}}
    receipt_path = inputs.gateway_input_receipt_path(paths, rid)
    inbox = paths.inbox / (rid + '.json')
    writer = inputs.write_json_file_atomic

    def fail_receipt(path, record, **options):
        if path == receipt_path and record.get('state') == 'queued':
            raise OSError('queue receipt unavailable')
        return writer(path, record, **options)

    with gateway_turn_transition(paths, rid), monkeypatch.context() as m:
        receipt, _ = inputs.load_or_prepare_gateway_input_locked(paths, request_id=rid, client_input_digest='digest',
            client_message_id='message', guidance_dedupe_key='message', prepared_request=payload)
        m.setattr(inputs, 'write_json_file_atomic', fail_receipt)
        with pytest.raises(OSError, match='queue receipt unavailable'):
            inputs.queue_gateway_input_locked(paths, receipt)
    assert inputs.read_gateway_input_receipt(paths, rid).state == 'pending'
    claim = claim_request(paths, inbox)
    assert claim is not None
    canonical = claim.path
    if phase == 'terminal':
        terminalize_unhandled_claimed_gateway_request(paths, claim.path, RuntimeError('model not started'),
            expected_execution_attempt_id=claim.execution_attempt_id, expected_lease_epoch=claim.lease_epoch)
        canonical = paths.terminal / inbox.name
    before = canonical.read_bytes()
    with gateway_turn_transition(paths, rid):
        queued, created = inputs.queue_gateway_input_locked(paths, inputs.read_gateway_input_receipt(paths, rid))
    assert queued.state == 'queued' and created is False
    assert canonical.read_bytes() == before and not inbox.exists()
