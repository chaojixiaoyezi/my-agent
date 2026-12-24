"""用真实 HTTP 在同一 owner 下核对 /ask 和 /control 的回执、鉴权和操作重放。"""
import http.client
import json
import time
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.gateway_parts import control_operation_service as ops
from agent_py_agent.agent.gateway_parts.control_service import (
    GatewayControlScope,
    build_gateway_status_snapshot,
)
from agent_py_agent.agent.gateway_parts.conversation_status_view import (
    is_snapshot_conversation_control,
)
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_nonblocking_model_switch import post_model


@contextmanager
def parity_case(tmp_path, monkeypatch, *, kind="user"):
    from agent_py_agent.agent.gateway_parts.model_control_cards import model_control_host
    from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
    from agent_py_agent.agent.user_space.group_authorization_context import (
        bind_group_interaction_host,
        group_configuration_guard,
    )
    from agent_py_agent.agent.user_space.owner_resolver import owner_identity_from_config
    from agent_py_agent.tests.test_credential_callback_replay import _card

    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "home"))
    agent, _, row, _ = _card(tmp_path, kind)
    host = model_control_host(agent, owner_identity_from_config(agent.config))
    thread = row["scope"]["thread_id"]
    bind_group_interaction_host(agent, host, {**row, "thread_id": thread}, row["actor_id"])
    profile = {
        "model_backend": "openai_compatible", "api_base": "https://model.example.invalid/v1",
        "model_name": "parity-model", "api_key": "synthetic-parity-key", "model_context_window_tokens": 8192,
    }
    execute_model_profile_operation(host, "add", {
        "profile_id": "b00f0289-a209-40fe-a3b7-a01cdf972abb", "profile": profile,
    }, thread_id=thread, configuration_guard=group_configuration_guard)
    delivered = []

    def send(target, card, *, idempotency_key):
        delivered.append((target, card, idempotency_key))
        return {"message_id": f"om_parity_{len(delivered)}", "chat_id": row["chat_id"]}

    monkeypatch.setattr(agent.channel_registry.adapter_for("feishu"), "send_control_card", send)
    server = GatewayHTTPServer(0, gateway_paths_from_root(tmp_path / "gateway"),
                               params=GatewayHTTPServerParams(agent=agent))
    server.start()
    try:
        yield agent, host, row, server, delivered
    finally:
        server.stop()


def parity_request(row, *, text, group=False, message="parity-message"):
    conversation = row["owner"]["owner_id"] if group else "parity-session"
    metadata = {"message_id": message, "channel_chat_type": "group" if group else "p2p"}
    if group:
        metadata["channel_chat_id"] = conversation
    return {"command": text, "goal": text, "prompt": text, "conversation_id": conversation, "metadata": metadata}


def control_files(server):
    return {str(path.relative_to(server.paths.root)): path.read_bytes()
            for directory in [server.paths.root / 'control_operations', server.paths.inbox]
            if directory.exists() for path in directory.rglob('*') if path.is_file()}


@pytest.mark.parametrize('route', ['/control', '/ask'])
@pytest.mark.parametrize('group', [False, True], ids=['user', 'group'])
@pytest.mark.parametrize('text', ['/model', '/agents show', '/memory candidates'])
def test_actual_domain_parity_keeps_owner_and_terminal_replay(tmp_path, monkeypatch, route, group, text):
    with parity_case(tmp_path, monkeypatch, kind='group' if group else 'user') as (agent, host, row, server, delivered):
        body = parity_request(row, text=text, group=group)
        status, result = post_model(server, body, route=route, actor=row['actor_id'])
        assert status == 200 and result.get('ok') is True, result
        receipt = ops.read_gateway_control_operation(server.paths, result['operation_id'], read_only=True)
        assert receipt.state == 'completed'
        assert receipt.command_text == text
        assert (receipt.owner_provider, receipt.owner_kind, receipt.owner_id) == (
            'feishu', 'group' if group else 'user', row['owner']['owner_id'])
        assert receipt.user_id == row['actor_id']
        before = control_files(server)
        assert post_model(server, body, route=route, actor=row['actor_id']) == (status, result)
        assert control_files(server) == before
        assert len(delivered) == (1 if text == '/model' else 0)
        if delivered:
            assert delivered[0][0] == (row['owner']['owner_id'] if group else row['actor_id'])
        assert server.agent is agent


@pytest.mark.parametrize('route', ['/control', '/ask'])
@pytest.mark.parametrize('template', ['/model {id}', '/model default {id}'])
def test_actual_text_model_selection_and_default_parity(tmp_path, monkeypatch, route, template):
    from agent_py_agent.agent.settings.model_profiles import (
        model_profiles_path,
        read_model_profiles,
    )

    with parity_case(tmp_path, monkeypatch) as (agent, host, row, server, delivered):
        profile_id = 'b00f0289-a209-40fe-a3b7-a01cdf972abb'
        text = template.format(id=profile_id)
        body = parity_request(row, text=text)
        status, result = post_model(server, body, route=route, actor=row['actor_id'])
        assert status == 200 and result.get('ok') is True, result
        receipt = ops.read_gateway_control_operation(server.paths, result['operation_id'], read_only=True)
        assert receipt.state == 'completed' and receipt.command_text == text
        thread = host.conversation_store.threads.resolve(
            channel='feishu', channel_conversation_id='parity-session', channel_user_id=row['actor_id'])
        if 'default' in text:
            assert read_model_profiles(model_profiles_path(host.home_paths))['selected'] == profile_id
        else:
            assert thread.model_profile_id == profile_id
            assert thread.model_selection_revision == 2 and thread.model_selection_source == 'explicit'
        before = control_files(server)
        assert post_model(server, body, route=route, actor=row['actor_id']) == (status, result)
        assert control_files(server) == before and not delivered


@pytest.mark.parametrize('route', ['/control', '/ask'])
@pytest.mark.parametrize('text', ['/model', '/agents show', '/memory candidates'])
@pytest.mark.parametrize('failure', ['credential', 'message_id'])
def test_actual_control_rejection_has_no_domain_or_business_side_effect(tmp_path, monkeypatch, route, text, failure):
    with parity_case(tmp_path, monkeypatch) as (agent, host, row, server, delivered):
        body = parity_request(row, text=text)
        if failure == 'message_id':
            body['metadata'].pop('message_id')
        before = control_files(server)
        owner_before = {str(p.relative_to(host.home_paths.owner_home_dir)): p.read_bytes()
                        for p in host.home_paths.owner_home_dir.rglob('*') if p.is_file()}
        status, result = post_model(server, body, route=route, actor=row['actor_id'], credential=failure != 'credential')
        assert status == (403 if failure == 'credential' else 400), result
        if failure == 'message_id':
            assert result['error_code'] == 'CONTROL_OPERATION_ID_REQUIRED'
        assert control_files(server) == before and not delivered and server.agent is agent
        assert {str(p.relative_to(host.home_paths.owner_home_dir)): p.read_bytes()
                for p in host.home_paths.owner_home_dir.rglob('*') if p.is_file()} == owner_before


@pytest.mark.parametrize('route,field', [('/ask', 'goal'), ('/ask', 'prompt'), ('/control', 'command'), ('/control', 'prompt')])
def test_actual_route_uses_original_text_authority_over_other_body_fields(tmp_path, monkeypatch, route, field):
    with parity_case(tmp_path, monkeypatch) as (agent, host, row, server, delivered):
        body = parity_request(row, text='/model')
        body.pop('goal')
        body.pop('prompt')
        body.pop('command')
        body[field] = '/model'
        body['command' if route == '/ask' else 'goal'] = '/delegate enable'
        if field != 'prompt':
            body['prompt'] = '/memory candidates'
        status, result = post_model(server, body, route=route, actor=row['actor_id'])
        assert status == 200 and result.get('ok') is True, result
        receipt = ops.read_gateway_control_operation(server.paths, result['operation_id'], read_only=True)
        assert receipt.command_text == '/model' and receipt.state == 'completed'
        assert len(delivered) == 1 and delivered[0][0] == row['actor_id']
        assert body[field] == '/model' and server.agent is agent


@pytest.mark.parametrize('route', ['/control', '/ask'])
@pytest.mark.parametrize('text', ['/model', '/agents show', '/memory candidates'])
def test_cross_entry_replay_and_conflict_keep_authenticated_owner(tmp_path, monkeypatch, route, text):
    with parity_case(tmp_path, monkeypatch) as (agent, host, row, server, delivered):
        body = parity_request(row, text=text)
        body.update(user_id='ou_foreign', channel='local',
                    owner={'provider': 'local', 'owner_kind': 'main', 'owner_id': 'main'})
        status, result = post_model(server, body, route=route, actor=row['actor_id'])
        assert status == 200 and result['ok'], result
        receipt = ops.read_gateway_control_operation(server.paths, result['operation_id'], read_only=True)
        assert (receipt.owner_provider, receipt.owner_kind, receipt.owner_id, receipt.user_id) == (
            'feishu', 'user', row['actor_id'], row['actor_id'])
        before = control_files(server)
        other = '/ask' if route == '/control' else '/control'
        assert post_model(server, body, route=other, actor=row['actor_id']) == (status, result)
        alternate = '/agents write "new rule"'
        changed = {**body, 'command': alternate, 'goal': alternate, 'prompt': alternate}
        code, refusal = post_model(server, changed, route=other, actor=row['actor_id'])
        assert code == 409 and refusal['error_code'] == 'IDEMPOTENCY_CONFLICT'
        assert control_files(server) == before and len(delivered) == (1 if text == '/model' else 0)
        assert server.agent is agent


@pytest.mark.parametrize('route', ['/control', '/ask'])
@pytest.mark.parametrize('group', [False, True], ids=['user', 'group'])
def test_agents_write_uses_original_preview_confirmation_and_owner(tmp_path, monkeypatch, route, group):
    with parity_case(tmp_path, monkeypatch, kind='group' if group else 'user') as (agent, host, row, server, delivered):
        text = '明确确认后写入的原用户规则\n保留尾空白  '
        body = parity_request(row, text='/agents write ' + json.dumps(text, ensure_ascii=False), group=group)
        path = host.home_paths.owner_home_dir / 'AGENTS.md'
        before = path.read_bytes()
        status, preview = post_model(server, body, route=route, actor=row['actor_id'])
        assert status == 200 and preview['ok'] and preview['details']['state'] == 'preview', preview
        assert preview['details']['value'] == text and path.read_bytes() == before
        confirmation = preview['details']['confirm_command']
        confirm_body = parity_request(row, text=confirmation, group=group, message='parity-confirm')
        status, done = post_model(server, confirm_body, route=route, actor=row['actor_id'])
        assert status == 200 and done['ok'] and done['details']['state'] == 'completed', done
        assert path.read_text() == text
        receipt = ops.read_gateway_control_operation(server.paths, done['operation_id'], read_only=True)
        assert receipt.state == 'completed'
        assert (receipt.owner_provider, receipt.owner_kind, receipt.owner_id) == (
            'feishu', 'group' if group else 'user', row['owner']['owner_id'])
        files = control_files(server)
        assert post_model(server, confirm_body, route=route, actor=row['actor_id']) == (status, done)
        assert control_files(server) == files and path.read_text() == text and not delivered


@pytest.mark.parametrize('route', ['/control', '/ask'])
def test_memory_candidate_uses_original_preview_and_cancel_without_promotion(tmp_path, monkeypatch, route):
    from agent_py_agent.agent.memory_store.candidate_models import CandidateObservation, MemoryScope

    with parity_case(tmp_path, monkeypatch) as (agent, _host, actor, server, _delivered):
        service = agent.memory_candidates
        row = service.observe(CandidateObservation(
            candidate_type='project', content='本项目用UTC记录时间', subject_key='preview.transaction',
            scope=MemoryScope('personal', 'personal'), origin='reviewed', promotion_target='long_term',
        ))
        service.transition(row, 'pending_review', reviewer=actor['actor_id'])

        def send(text, message):
            return post_model(server, parity_request(actor, text=text, message=message), route=route, actor=actor['actor_id'])

        status, preview = send('/memory candidates preview ' + row.candidate_id, 'parity-memory-preview')
        assert status == 200 and preview['ok'] and preview['details']['state'] == 'preview', preview
        assert service.get(row.candidate_id).status == 'pending_review'
        cancel = preview['details']['cancel_command']
        status, done = send(cancel, 'parity-memory-cancel')
        assert status == 200 and done['ok'] and done['details']['state'] == 'cancelled', done
        receipt = ops.read_gateway_control_operation(server.paths, done['operation_id'], read_only=True)
        assert receipt.state == 'completed' and service.get(row.candidate_id).status == 'pending_review'
        before = control_files(server)
        assert send(cancel, 'parity-memory-cancel') == (status, done)
        assert control_files(server) == before


@pytest.mark.parametrize("text,expected", [
    ("/status", True), ("/status extra", False), ("/compact status", False),
    ("/stop", False), ("/btw 移动已有内容", False), ("/admin status", False),
])
def test_only_actual_conversation_status_uses_the_snapshot(text, expected):
    assert is_snapshot_conversation_control(parse_conversation_control(text)) is expected

def _pending(request_id, actor, conversation, *, status="pending"):
    return {
        "id": request_id, "kind": "ask", "status": status, "user_id": actor, "prompt": request_id,
        "conversation": {"channel": "feishu", "channel_conversation_id": conversation,
                         "canonical_user_id": actor, "channel_user_id": actor},
    }

def test_snapshot_source_is_owner_scoped_and_never_builds_an_owner(tmp_path):
    home = tmp_path / "cold-home"
    paths = gateway_paths_from_root(tmp_path / "spool")
    write_json_file_atomic(paths.processing / "exact.json",
                           _pending("exact", "alice", "session", status="processing"))
    write_json_file_atomic(paths.processing / "foreign.json",
                           _pending("foreign", "bob", "session", status="processing"))
    write_json_file_atomic(paths.inbox / "other-session.json", _pending("other-session", "alice", "other"))
    scope = GatewayControlScope("alice", "feishu", "session")
    result, coverage = build_gateway_status_snapshot(
        paths, scope, AgentConfig(), home, OwnerIdentity.provider_user("feishu", "alice"),
    )
    assert result["task_status"]["state"] == "running" and result["request_id"] == "exact"
    assert result["task_status"]["queued_count"] == 0 and coverage == "partial"
    assert "foreign" not in json.dumps(result)
    assert not home.exists()
    assert not (paths.root / "control_operations").exists()

def _wire(case, method, path, body=None, *, credential=True, actor="alice"):
    headers = {"Content-Type": "application/json", "X-Channel": case.owner.provider,
               "X-User-Id": actor, "X-Conversation-Id": "control-session"}
    if credential:
        headers["X-Gateway-Token"] = case.server._local_client_credential
    port = case.server.server.server_address[1]
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request(method, path, json.dumps(body) if body is not None else None, headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()

def test_live_stop_invalidates_own_status_without_waiting_for_blocked_refresh(tmp_path, monkeypatch):
    from threading import Event
    from types import SimpleNamespace

    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts import conversation_status_view as status_view
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.io import read_json_snapshot

    agent = SimpleAgent(AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False), tmp_path)
    paths = gateway_paths_from_root(tmp_path / "gateway")
    kept_files.enable_gateway_on_startup(paths.root)
    processing = paths.processing / "same-request.json"
    write_json_file_atomic(processing, _pending("same-request", "alice", "control-session", status="processing"))
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent))
    server.start()
    blocked, release = Event(), Event()
    build = status_view.build_gateway_status_snapshot

    def pause_refresh(*args):
        if blocked.is_set():
            assert release.wait(5)
        return build(*args)

    monkeypatch.setattr(status_view, "build_gateway_status_snapshot", pause_refresh)
    case = SimpleNamespace(server=server, owner=OwnerIdentity.provider_user("feishu", "alice"))

    def query():
        code, result = _wire(case, "POST", "/control", {"command": "/status", "conversation_id": "control-session"})
        assert code == 200 and "operation_id" not in result, result
        return result

    def wait_for_status():
        deadline = time.monotonic() + 5
        while True:
            result = query()
            if result["ok"]:
                return result
            assert time.monotonic() < deadline, result
            time.sleep(0.02)

    try:
        before = wait_for_status()
        assert before["task_status"]["state"] == "running"
        blocked.set()
        code, stop = _wire(case, "POST", "/control", {
            "command": "/stop", "conversation_id": "control-session",
            "metadata": {"message_id": "physical-stop"},
        })
        assert code in {200, 202} and stop["kind"] == "stop", stop
        assert read_json_snapshot(processing).payload["cancel_requested"] is True
        stale = query()
        assert not stale["ok"] and stale["error_code"] == "CONVERSATION_STATUS_WRITE_PENDING"
        release.set()
        after = wait_for_status()
        assert after["request_id"] == "same-request"
        assert after["task_status"]["state"] == "stopping"
        assert after["read_view"]["applied_seq"] > before["read_view"]["applied_seq"]
    finally:
        release.set()
        server.stop()


@pytest.mark.parametrize("text", ["/route true", "/route status", "/status", "/schedule"])
def test_first_ask_slash_keeps_original_execution(tmp_path, monkeypatch, text):
    from agent_py_agent.agent.user_space.owner_resolver import resolve_owner_home
    from agent_py_agent.tests.test_gateway_delegated_scope_contract import _gateway, _post

    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, paths):
        target = resolve_owner_home(agent.home_paths.root, OwnerIdentity.provider_group("feishu", "new-room")).home_dir
        assert not target.exists()
        body = {"prompt": text, "conversation_id": "new-room", "metadata": {"message_id": "single-control",
                "channel_chat_type": "group", "channel_chat_id": "new-room"}}
        status, result = _post(server, agent, "/ask", body, user="member", conversation="new-room")
        assert status == 200 and result["ok"], result
        if text == "/status":
            assert result["kind"] == "status" and "operation_id" not in result
        else:
            receipt = ops.read_gateway_control_operation(paths, result["operation_id"], read_only=True)
            assert receipt.state == "completed" and receipt.result["ok"]
            assert (receipt.owner_provider, receipt.owner_kind, receipt.owner_id) == ("feishu", "group", "new-room")
            assert target.is_dir()
