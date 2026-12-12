"""响应投影写失败保留原诊断，已提交终态和未结审批各由原回执证明。"""
import threading

import pytest

from agent_py_agent.tests.test_approval_retirement_lifecycle import (
    _foreground,
    approval,
    install_original_approval_loop,
)


@pytest.mark.parametrize('lock_kind', ['permission', 'json'])
def test_finish_projection_failure_retains_same_native_cleanup_debt(tmp_path, monkeypatch, lock_kind):
    import json
    import time
    import urllib.request

    from agent_py_agent.agent.gateway_parts.client_credentials import GatewayClientCredentials
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.io import read_json_file
    from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
    from agent_py_agent.cli.gateway_loops import _RequestDispatcher
    from agent_py_agent.cli.models import GatewayRunContext

    world = _foreground(tmp_path, kind='user')
    agent, repo = world.agent, world.agent.subagents.runtime_db
    old = repo.get_attempt(world.params.attempt_id)
    repo.settle_agent_run(agent_run_id=old['agent_run_id'], attempt_id=world.params.attempt_id,
                          expected_attempt_status='running', status='cancelled')
    world.store.claims.finish({'thread_id': world.thread.thread_id, 'claim_id': world.claim['claim_id'], 'status': 'finished'})
    del agent._current_run_params
    ensure_gateway_folders(world.paths)
    seen = {'retain_lock': True, 'followup_started': threading.Event(), 'followup_release': threading.Event()}
    provider_messages = []
    generate = agent.backend.generate

    def observe_provider(*args, **kwargs):
        provider_messages.append(kwargs.get('messages'))
        return generate(*args, **kwargs)

    monkeypatch.setattr(agent.backend, 'generate', observe_provider)
    tool = install_original_approval_loop(world, monkeypatch, lock_kind, seen)
    from agent_py_agent.agent.gateway_parts import logging as gateway_logging
    from agent_py_agent.agent.gateway_parts import request_worker
    outer_error = OSError('synthetic response projection write unavailable')
    original_response_writer = request_worker.write_json_file_atomic
    diagnostics = []
    original_report = gateway_logging._report_gateway_side_effect_error

    def report(stage, request_id, error):
        diagnostics.append((stage, request_id, error))
        return original_report(stage, request_id, error)

    monkeypatch.setattr(gateway_logging, '_report_gateway_side_effect_error', report)
    def fail_original_response_projection(path, payload, **kwargs):
        if path.parent == world.paths.responses:
            raise outer_error
        return original_response_writer(path, payload, **kwargs)
    monkeypatch.setattr(request_worker, 'write_json_file_atomic', fail_original_response_projection)
    server = GatewayHTTPServer(0, world.paths, params=GatewayHTTPServerParams(agent=agent))
    dispatcher = _RequestDispatcher(GatewayRunContext(agent, world.paths, tmp_path / 'synthetic.yaml'), world.paths)
    server.start()

    def ask(message):
        headers = {'Content-Type': 'application/json', **GatewayClientCredentials(agent.home_paths.root).headers(),
                   'X-User-Id': 'ou_synthetic', 'X-Channel': 'feishu',
                   'X-Conversation-Id': 'oc_private_synthetic'}
        body = {'goal': '合成普通需求', 'user_id': 'ou_synthetic', 'channel': 'feishu',
                'conversation_id': 'oc_private_synthetic', 'metadata': {'message_id': message}}
        request = urllib.request.Request('http://127.0.0.1:%s/ask' % server.server.server_address[1],
            data=json.dumps(body).encode(), headers=headers)
        with urllib.request.urlopen(request, timeout=5) as response:
            assert response.status == 202
            return json.loads(response.read())

    def done_future():
        deadline = time.monotonic() + 5
        while True:
            with dispatcher._future_gate:
                pending = list(dispatcher._request_futures)
            if pending and pending[-1].done():
                return pending[-1]
            assert time.monotonic() < deadline
            time.sleep(.01)

    try:
        submitted = ask('first-retirement')
        seen['first_request'] = submitted['request_id']
        deadline = time.monotonic() + 5
        claimed = dispatcher.tick()
        while claimed == 0 and time.monotonic() < deadline:
            time.sleep(.01)
            claimed = dispatcher.tick()
        assert claimed == 1
        future = done_future()
        assert 'error' in seen, {key: seen.get(key) for key in ('publish_error', 'resolver_return')}
        observed_error = future.exception()
        native = seen['error']
        canonical = read_json_file(world.paths.terminal / (submitted['request_id'] + '.json'))
        held_before = future in dispatcher._request_futures
        dispatcher._collect_request_futures()
        fact = {
            'outer_same_object': observed_error is outer_error,
            'projection_error_reported': ('archive_gateway_chunk_stream', submitted['request_id'], outer_error) in diagnostics,
            'native_in_exception_chain': approval.find_approval_retirement_error(observed_error) is native,
            'pending_slot_same_native': native._retirement_origin.observation.pending_error is native,
            'native_terminal_accepted': native._retirement_origin.observation.terminal_acceptance is not None,
            'future_retained_before_collect': held_before,
            'future_retained_after_collect': future in dispatcher._request_futures,
            'permission_still_exists': seen['handle'].path.exists(),
            'callback_closed': native._retirement_origin.callback_closed,
            'handler_calls': tool.calls,
            'canonical_schema': canonical.get('schema_version'),
            'canonical_status': canonical.get('status'),
            'claim_status': world.store.claims.load_report(seen['thread_id'])[0].get('status'),
        }
        from pathlib import Path
        Path(__import__('os').environ.get('REVIEW39_FACTS', str(tmp_path))).joinpath('finish_' + lock_kind + '.json').write_text(json.dumps(fact, indent=2))
        assert fact['projection_error_reported'] and observed_error is native, fact
        assert approval.find_approval_retirement_error(observed_error) is native and tool.calls == 0
        assert fact['native_terminal_accepted'] and canonical['status'] == 'cancelled'
        assert fact['pending_slot_same_native'] and fact['callback_closed']
        assert future in dispatcher._request_futures and seen['handle'].path.exists()
        assert not (world.paths.responses / (submitted['request_id'] + '.json')).exists()
        seen.pop('held_lock').__exit__(None, None, None)
        dispatcher._collect_request_futures()
        assert future not in dispatcher._request_futures and not provider_messages
    finally:
        seen['followup_release'].set()
        if 'held_lock' in seen:
            seen.pop('held_lock').__exit__(None, None, None)
        dispatcher._scan_gate.claims.drain()
        dispatcher._ready_executor.shutdown(wait=True)
        dispatcher._executor.shutdown(wait=True)
        server.stop()
