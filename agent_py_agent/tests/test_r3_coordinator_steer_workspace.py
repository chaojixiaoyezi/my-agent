"""经真实 HTTP 路由核验工作区身份及前后台安全点。"""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime import guidance
from agent_py_agent.agent.conversation import background_claim as claims
from agent_py_agent.agent.conversation import background_execution as execution
from agent_py_agent.agent.gateway_parts import input_delivery_service as inputs
from agent_py_agent.agent.gateway_parts import multiprocess_input_receipt as producer
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.multiprocess_active_input import finish_pending_turn_inputs
from agent_py_agent.agent.gateway_parts.multiprocess_admission import session_scope_for_request
from agent_py_agent.agent.gateway_parts.multiprocess_background_request import (
    enqueue_source,
    freeze_source,
)
from agent_py_agent.agent.gateway_parts.multiprocess_coordinator_claim import (
    freeze_coordinator_claim,
)
from agent_py_agent.agent.gateway_parts.multiprocess_coordinator_execution import (
    coordinator_execution_scope,
)
from agent_py_agent.agent.gateway_parts.queue_service import claim_request
from agent_py_agent.agent.gateway_parts.request_binding import GatewayTaskBindingWriter
from agent_py_agent.agent.gateway_parts.request_transactions import request_transaction_ports_scope
from agent_py_agent.agent.gateway_parts.request_worker import AdmissionLimits
from agent_py_agent.agent.tooling.registry_workspace import freeze_workspace_ref
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli.chat_parts.chat_style import CHAT_RESPONSE_STYLE_INJECT
from agent_py_agent.cli.chat_parts.tui_actions import _tui_execution_options
from agent_py_agent.tests.test_gateway_active_input_transport import params_for, send
from agent_py_agent.tests.test_gateway_background_active_input import (
    claimed,
    gateway_scope,
    loop_params,
    model_runner,
)
from agent_py_agent.tests.test_gateway_c_http_wait import c_http


def _claim(gate, path):
    decision = gate.admit(path, (OwnerIdentity.local_main(), session_scope_for_request(read_json_file(path))),
                          AdmissionLimits(8, 8))
    assert decision['status'] == 'admitted', decision
    claim = claim_request(gate.paths, path, coordinator_snapshot=freeze_coordinator_claim(gate, decision))
    assert claim
    return claim


def _ask(server, paths, name, root, *, options=None):
    path = str(root.resolve())
    submitted_workspace = freeze_workspace_ref(root).to_record()
    code, result = send(server, message=name, workspace={'cwd': path, 'roots': [path]}, **(options or {}))
    assert code == 202, result
    receipt = inputs.read_gateway_input_receipt(paths, result['request_id'])
    assert receipt.prepared_request['gateway_workspace_receipt']['workspace_ref'] == submitted_workspace
    return receipt


def _thread(agent, root):
    return agent.conversation_store.threads.get_or_create({
        'canonical_user_id': 'local-agent', 'channel': 'chat', 'channel_conversation_id': 'active-cid',
        'channel_user_id': 'local-agent', 'cwd': str(root), 'runtime_workspace_roots': [str(root)],
    })


def _replace_directory(root):
    retired = root.with_name('retired-project')
    root.rename(retired)
    root.mkdir()
    assert root.stat().st_ino != retired.stat().st_ino


def _assert_finish_queued(gate, receipt):
    settled = inputs.read_gateway_input_receipt(gate.paths, receipt.request_id)
    assert settled.state == 'queued' and settled.transport == receipt.transport
    assert read_json_file(gate.paths.inbox / (receipt.request_id + '.json')) == receipt.prepared_request


def _steer(agent, gate, server, loop, root, mode, turn_id, monkeypatch, *, options=None):
    if mode == 'different':
        root = root.with_name('other-project')
        root.mkdir()
    elif mode == 'replaced':
        _replace_directory(root)
    elif mode == 'replace_at_commit':
        observe = producer.observe_input_target

        def replace_after_observation(*args, **kwargs):
            target = observe(*args, **kwargs)
            assert target[0] == 'exact'
            _replace_directory(root)
            return target

        monkeypatch.setattr(producer, 'observe_input_target', replace_after_observation)
    receipt = _ask(server, gate.paths, 'steer', root, options=options)
    queued = gate.paths.inbox / (receipt.request_id + '.json')
    if mode in ('different', 'replaced', 'replace_at_commit', 'queue_options'):
        assert receipt.transport is None and receipt.state == 'queued'
        assert read_json_file(queued) == receipt.prepared_request
        assert not guidance.inject_pending_turn_input(agent, loop)
    elif mode == 'replace_before_append':
        assert receipt.transport['target']['turn_id'] == turn_id
        assert guidance.has_pending_turn_input(agent, loop)
        _replace_directory(root)
        assert not guidance.has_pending_turn_input(agent, loop)
        assert not guidance.inject_pending_turn_input(agent, loop)
        assert not loop.active_turn_user_inputs and not queued.exists()
        assert agent.conversation_store.guidance.receipt(receipt.guidance_dedupe_key) is None
    elif mode == 'race':
        assert receipt.transport is None and receipt.state == 'pending' and not queued.exists()
        assert not guidance.inject_pending_turn_input(agent, loop)
    else:
        assert not queued.exists() and receipt.transport['target']['turn_id'] == turn_id
        assert guidance.inject_pending_turn_input(agent, loop)
        assert not guidance.inject_pending_turn_input(agent, loop)
        assert guidance.mark_injected_turn_input_submitted(agent, loop, provider_call_id='offline') == 1
        assert guidance.acknowledge_injected_turn_input(agent, loop) == 1
        assert inputs.reconcile_gateway_input_request(gate.paths, request_id=receipt.request_id,
                                                      conversation_store=agent.conversation_store) == 'consumed'
    return receipt


def _tui_wire(profile):
    if profile is None:
        return {}
    params = SimpleNamespace(args=SimpleNamespace(), prompt_files=[],
                             runtime_inject=['custom instruction'] if profile == 'custom' else [])
    options = _tui_execution_options(params, include_chat_style=True)
    if profile == 'legacy':
        # 旧 TUI 直接传入内置样式正文，没有结构化的样式来源标记。
        options = replace(options, cli_chat_style=False, inject=(CHAT_RESPONSE_STYLE_INJECT,))
    return options.to_payload()


@pytest.mark.parametrize(('mode', 'profile'), [
    *[pytest.param(mode, None, id=mode) for mode in
      ('same', 'different', 'replaced', 'replace_at_commit', 'replace_before_append')],
    pytest.param('same', 'tui', id='tui-style-same'),
    pytest.param('different', 'tui', id='tui-style-different-root'),
    pytest.param('queue_options', 'legacy', id='legacy-explicit-style'),
    pytest.param('queue_options', 'custom', id='tui-style-and-custom-inject'),
])
def test_foreground_steer_uses_executing_workspace(tmp_path, monkeypatch, mode, profile):
    with c_http(tmp_path, monkeypatch) as (agent, _, gate, _, _, server, _):
        root = tmp_path / 'project'
        root.mkdir()
        thread = _thread(agent, root)
        options = _tui_wire(profile)
        original = _ask(server, gate.paths, 'first', root, options=options)
        claim = _claim(gate, gate.paths.inbox / (original.request_id + '.json'))
        assert agent.conversation_store.claims.acquire({
            'thread_id': thread.thread_id, 'task_id': 'gateway:' + claim.request_id, 'reason': 'gateway_foreground_turn',
        })
        with coordinator_execution_scope(gate, claim, agent), request_transaction_ports_scope(agent):
            writer = GatewayTaskBindingWriter(claim.path, claim.request_id, execution_attempt_id=claim.execution_attempt_id,
                                              workspace_ref=freeze_workspace_ref(root))
            assert writer.bind_conversation_claim(thread.thread_id)
            assert writer.bind_runtime_authority({'invocation_run_id': claim.request_id, 'task_id': 'first-task',
                'agent_run_id': claim.request_id, 'run_id': 'first-run', 'attempt_id': 'first-attempt'})
            receipt = _steer(agent, gate, server, params_for(agent, claim, thread), root, mode,
                             claim.request_id, monkeypatch, options=options)
            if mode == 'replace_before_append':
                finish_pending_turn_inputs(agent, claim.request_id)
                _assert_finish_queued(gate, receipt)


@pytest.mark.parametrize('mode', ['same', 'different', 'replaced', 'replace_at_commit', 'replace_before_append', 'race'])
def test_background_steer_uses_published_workspace(tmp_path, monkeypatch, mode):
    with c_http(tmp_path, monkeypatch) as (agent, _, gate, _, _, server, _):
        root = tmp_path / 'project'
        root.mkdir()
        thread = _thread(agent, root)
        store = agent.conversation_store
        store.tasks.bind({'thread_id': thread.thread_id, 'task_id': 'ports-task', 'status': 'active'})
        wake = store.wakes.raise_signal({'thread_id': thread.thread_id, 'reason': 'ordinary-test'})
        ref = freeze_source(agent.home_paths.root, OwnerIdentity.local_main(), store.storage.wake_signal_path(wake), 'wake')
        path, _ = enqueue_source(gate.paths, agent.home_paths.root, ref)
        case = (gate, _claim(gate, path), agent, store, thread, None)
        workspace = freeze_workspace_ref(root)
        if mode == 'race':
            observe = producer.observe_input_target

            def renew_after_observation(*args, **kwargs):
                result = observe(*args, **kwargs)
                assert result[0] == 'exact'
                current = store.claims.load(thread.thread_id)
                assert store.claims.renew({'thread_id': thread.thread_id, 'claim_scope_id': current['claim_scope_id'],
                                           'claim_id': current['claim_id'], 'lease_seconds': 31})
                return result

            monkeypatch.setattr(producer, 'observe_input_target', renew_after_observation)

        receipts = []

        def run(bound):
            assert store.claims.load(thread.thread_id)['workspace_ref'] == workspace.to_record()
            receipts.append(_steer(agent, gate, server, loop_params(bound, thread), root, mode, bound.request_id, monkeypatch))
            return 'done'

        params = replace(model_runner(case, tmp_path, monkeypatch, run), workspace_ref=workspace)
        deps, args, row, _ = claimed(case, lambda _: execution._run_background_model_attempt(agent, '继续任务', params)[0])
        store.claims.renew({'thread_id': thread.thread_id, 'claim_scope_id': row['claim_scope_id'],
                            'claim_id': row['claim_id'], 'lease_seconds': 30})
        with gateway_scope('C', case):
            assert claims.run_with_heartbeat(deps, row['claim_id'], args, claim_scope_id=row['claim_scope_id']) == 'done'
        assert store.claims.load(thread.thread_id)['status'] == 'finished'
        if mode == 'replace_before_append':
            _assert_finish_queued(gate, receipts[0])
