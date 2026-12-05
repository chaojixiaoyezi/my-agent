"""受托只读与受管门户走真实 G1、HTTP 和宿主工作区合同。"""

from __future__ import annotations

import http.client
import json
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.tests.support.ci_authenticated_gateway import (
    authenticated_headers,
    authenticated_middleware,
)

READ_ONLY = {"mode": "read_only"}


@contextmanager
def _gateway(tmp_path, monkeypatch, *, scoped=False):
    home = tmp_path / "home"
    monkeypatch.setenv("MY_AGENT_HOME", str(home))
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", business_spaces_enabled=True, enable_plugins=False,
                    enable_self_learning=False, enable_subagents=False,
                    gateway_per_user_owner_scoping=scoped, my_agent_home=str(home)),
        tmp_path / "workspace",
    )
    paths = gateway_paths(agent)
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(
        agent=agent, auth_middleware=authenticated_middleware(home),
    ))
    server.start()
    try:
        yield server, agent, paths
    finally:
        server.stop()


def _post(server, agent, path, body, *, user="u-1", channel="feishu", conversation="c-1",
          trusted=True, origin=None, method="POST"):
    headers = {"Content-Type": "application/json", "X-User-Id": user, "X-Channel": channel,
               "X-Conversation-Id": conversation}
    if trusted:
        headers.update(authenticated_headers(agent.home_paths.root))
    if origin:
        headers["Origin"] = origin
    port = server.server.server_address[1]
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        connection.request(method, path, json.dumps(body) if body is not None else None, headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def _message(text, **fields):
    return {"prompt": text, "conversation_id": "c-1", "metadata": {"message_id": uuid4().hex}, **fields}


def _business(action, params, *, key=None):
    identifier = key or uuid4().hex
    return {"action": action, "params": params, "request_id": identifier, "idempotency_key": identifier}


def _snapshot(paths, *owners):
    groups = (paths.inbox, paths.processing, paths.root / "input_receipts", paths.root / "control_operations")
    return {
        str(file): file.read_bytes()
        for group in (*groups, *owners)
        for file in Path(group).rglob("*")
        if file.is_file() and file.suffix in {".json", ".jsonl"}
    }


def _error(payload):
    nested = payload.get("error")
    error = nested.get("code") if isinstance(nested, dict) else payload.get("error_code")
    return error, payload.get("effect_outcome")


@pytest.mark.parametrize("value", (False, "read_only", {}, {"mode": "readonly"}, {"mode": "read_only", "extra": 1}))
def test_malformed_delegated_scope_rejected_before_ingress(tmp_path, monkeypatch, value):
    with _gateway(tmp_path, monkeypatch) as (server, agent, paths):
        state = _snapshot(paths, agent.conversation_store.storage.root)
        status, payload = _post(server, agent, "/ask", _message("test input", delegated_scope=value))
        assert status == 400
        assert _error(payload)[0] == "DELEGATED_SCOPE_INVALID"
        assert _snapshot(paths, agent.conversation_store.storage.root) == state


@pytest.mark.parametrize(("endpoint", "command", "field"), (
    ("/ask", "/new", "prompt"), ("/ask", "/stop", "prompt"),
    ("/control", "/new", "command"), ("/control", "/stop", "command"),
))
def test_delegated_control_rejected_before_ingress(tmp_path, monkeypatch, endpoint, command, field):
    with _gateway(tmp_path, monkeypatch) as (server, agent, paths):
        body = {"conversation_id": "c-1", "metadata": {"message_id": uuid4().hex},
                field: command, "delegated_scope": READ_ONLY}
        state = _snapshot(paths, agent.conversation_store.storage.root)
        status, payload = _post(server, agent, endpoint, body)
        assert status == 403, payload
        assert _error(payload) == ("DELEGATED_SCOPE_DENIED", "not_started")
        assert _snapshot(paths, agent.conversation_store.storage.root) == state


def test_delegated_status_keeps_native_read_command(tmp_path, monkeypatch):
    with _gateway(tmp_path, monkeypatch) as (server, agent, _):
        status, payload = _post(server, agent, "/control",
            {"command": "/status", "conversation_id": "c-1", "delegated_scope": READ_ONLY,
             "metadata": {"message_id": uuid4().hex}})
        assert status == 200, payload
        assert payload["kind"] == "status" and payload["ok"] is True


def _managed(agent):
    store = LocalUserStore(agent.home_paths.root)
    lifecycle = LocalUserLifecycle(store)
    for name in ("portal-alice", "portal-bob", "portal-disabled"):
        lifecycle.create(name, idempotency_key="test-create-" + name)
    lifecycle.disable("portal-disabled", idempotency_key="test-disable-portal-disabled")
    return {name: store.owner_home(name) for name in ("portal-alice", "portal-bob", "portal-disabled")}


@pytest.mark.parametrize(("user", "code"), (
    ("portal-alice", "MANAGED_USER_BUSINESS_SCOPE_REQUIRED"), ("portal-disabled", "USER_DISABLED"),
))
def test_managed_local_ask_never_enters_general_pool(tmp_path, monkeypatch, user, code):
    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, paths):
        owners = _managed(agent)
        root = owners[user].home_dir
        state = _snapshot(paths, root)
        status, payload = _post(server, agent, "/ask", _message("ordinary input"), user=user, channel="local")
        assert status == 403, payload
        assert _error(payload) == (code, "not_started")
        assert _snapshot(paths, root) == state


def _workspace(directory):
    return {"cwd": str(directory), "roots": [str(directory)]}


def test_managed_portal_submit_is_scoped_to_local_owner(tmp_path, monkeypatch):
    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, paths):
        owners = _managed(agent)
        owner = owners["portal-alice"]
        selected = owner.workspace_dir / "project"
        selected.mkdir()
        params = {"goal": "read the temporary project", "workspace": _workspace(selected),
                  "delegated_scope": READ_ONLY}
        submit = _business("sessions.submit", params)
        status, payload = _post(
            server, agent, "/client/business", submit, user="portal-alice", channel="local")
        assert status == 202 and payload["state"] == "accepted", payload
        data = payload["data"]
        assert data["owner_id"] == owner.owner_id
        assert data["workspace_path"] == str(selected.resolve())
        assert data["workspace_roots"] == [str(selected.resolve())]
        assert data["thread_id"] and data["request_id"]
        snapshot = _snapshot(paths, *[row.home_dir for row in owners.values()])
        repeated_status, repeated = _post(
            server, agent, "/client/business", submit, user="portal-alice", channel="local")
        assert repeated_status == status and repeated["data"] == data
        assert _snapshot(paths, *[row.home_dir for row in owners.values()]) == snapshot

        status, listing = _post(server, agent, "/client/business", _business("sessions.list", {}),
                                user="portal-alice", channel="local")
        assert status == 200, listing
        assert listing["data"]["owner_id"] == owner.owner_id
        assert data["thread_id"] in {row["thread_id"] for row in listing["data"]["items"]}
        status, other_listing = _post(server, agent, "/client/business", _business("sessions.list", {}),
                                      user="portal-bob", channel="local")
        assert status == 200, other_listing
        assert other_listing["data"]["owner_id"] == owners["portal-bob"].owner_id
        assert data["thread_id"] not in {row["thread_id"] for row in other_listing["data"]["items"]}
        status, web_listing = _post(server, agent, "/client/business", _business("sessions.list", {}),
                                    user="portal-alice", channel="web")
        if status == 200:
            assert web_listing["data"]["owner_id"] != owner.owner_id
            assert data["thread_id"] not in {row["thread_id"] for row in web_listing["data"]["items"]}
        else:
            assert status == 403 and _error(web_listing)[1] == "not_started", web_listing
        status, current_space = _post(server, agent, "/client/business", _business("sessions.space.get", {}),
                                      user="portal-alice", channel="local")
        assert status == 200 and current_space["state"] == "completed", current_space


@pytest.mark.parametrize(("scenario", "error"), (
    ("disabled", "USER_DISABLED"), ("foreign_directory", "GATEWAY_WORKSPACE_INVALID"),
    ("missing_directory", "GATEWAY_WORKSPACE_INVALID"), ("broken_symlink", "GATEWAY_WORKSPACE_INVALID"),
    ("owner_metadata", "GATEWAY_WORKSPACE_INVALID"), ("web", "GATEWAY_WORKSPACE_INVALID"),
))
def test_managed_portal_submit_fails_without_owner_side_effects(tmp_path, monkeypatch, scenario, error):
    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, paths):
        owners = _managed(agent)
        alice = owners["portal-alice"]
        user, channel = "portal-alice", "local"
        directory = alice.workspace_dir
        if scenario == "disabled":
            user = "portal-disabled"
            directory = owners[user].workspace_dir
        elif scenario == "foreign_directory":
            directory = owners["portal-bob"].workspace_dir
        elif scenario == "missing_directory":
            directory = alice.workspace_dir / "absent"
        elif scenario == "broken_symlink":
            directory = alice.workspace_dir / "broken"
            directory.symlink_to(alice.workspace_dir / "absent", target_is_directory=True)
        elif scenario == "owner_metadata":
            directory = alice.home_dir / "memory"
        elif scenario == "web":
            channel = "web"
        roots = [row.home_dir for row in owners.values()]
        snapshot = _snapshot(paths, *roots)
        status, payload = _post(server, agent, "/client/business",
            _business("sessions.submit", {"goal": "read the temporary project", "workspace": _workspace(directory)}),
            user=user, channel=channel)
        assert status in {400, 403}, payload
        assert _error(payload) == (error, "not_started")
        assert _snapshot(paths, *roots) == snapshot


@pytest.mark.parametrize("scenario", ("missing_credential", "cross_site", "disabled"))
@pytest.mark.parametrize(("action", "params"), (("sessions.space.get", {}), ("sessions.list", {})))
def test_portal_read_denial_leaves_managed_owner_unchanged(tmp_path, monkeypatch, scenario, action, params):
    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, paths):
        user = "portal-disabled" if scenario == "disabled" else "portal-alice"
        owner = _managed(agent)[user]
        snapshot = _snapshot(paths, owner.home_dir)
        status, payload = _post(server, agent, "/client/business", _business(action, params),
            user=user, channel="local", trusted=scenario != "missing_credential",
            origin="https://example.invalid" if scenario == "cross_site" else None)
        assert status == 403, payload
        assert _error(payload)[1] == "not_started"
        if scenario == "disabled":
            assert _error(payload)[0] == "USER_DISABLED"
        assert _snapshot(paths, owner.home_dir) == snapshot


def _live_request(agent, paths, *, bind_task=False):
    from agent_py_agent.agent.gateway_parts.io import write_json_file
    from agent_py_agent.agent.gateway_parts.request_binding import GatewayTaskBindingWriter
    from agent_py_agent.tests.test_gateway_conversation_control import (
        _bind_durable_task,
        _bind_live_main_request,
        _hold_foreground_lane,
        _request,
    )

    paths.processing.mkdir(parents=True, exist_ok=True)
    live = paths.processing / "req-live.json"
    write_json_file(live, _request("req-live"))
    _hold_foreground_lane(agent, live)
    _bind_live_main_request(agent, live)
    if bind_task:
        _thread, link = _bind_durable_task(agent, "req-live")
        assert GatewayTaskBindingWriter(live, "req-live")(link)
    return live


@pytest.mark.parametrize("scoped_input", ("workspace", "delegated"))
def test_scope_does_not_join_the_live_turn(tmp_path, monkeypatch, scoped_input):
    with _gateway(tmp_path, monkeypatch) as (server, agent, paths):
        live = _live_request(agent, paths)
        claim_before = live.read_bytes()
        directory = agent.home_paths.owner_home_dir / "workspace" / "fixture"
        directory.mkdir(parents=True)
        kwargs = ({"workspace": _workspace(directory)} if scoped_input == "workspace"
                  else {"delegated_scope": READ_ONLY})
        status, payload = _post(server, agent, "/ask", _message("new independent input", **kwargs))
        assert status == 202, payload
        assert payload["request_id"] and payload.get("target_turn_id") in {"", None}
        if scoped_input == "workspace":
            assert payload["workspace_path"] == str(directory.resolve())
            assert payload["workspace_roots"] == [str(directory.resolve())]
        assert live.read_bytes() == claim_before
        assert agent.conversation_store.guidance.pending("request", "req-live") == []


def test_workspace_ask_and_native_turn_input_share_receipts_under_distinct_delivery_contracts(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts.execution_target import read_gateway_execution_target
    from agent_py_agent.agent.gateway_parts.input_delivery_service import read_gateway_input_receipt
    from agent_py_agent.agent.gateway_parts.request_binding import (
        GatewayTaskBindingWriter,
        gateway_runtime_authority,
    )
    from agent_py_agent.agent.tooling.registry_workspace import freeze_workspace_ref

    with _gateway(tmp_path, monkeypatch) as (server, agent, paths):
        live = _live_request(agent, paths)
        running = json.loads(live.read_text())
        directory = agent.home_paths.owner_home_dir / "workspace" / "same"
        directory.mkdir(parents=True)
        another = directory.with_name("another")
        another.mkdir()
        ref = freeze_workspace_ref(directory, roots=[directory])
        authority = gateway_runtime_authority(running, "req-live")
        writer = GatewayTaskBindingWriter(live, "req-live", execution_attempt_id=running["execution_attempt_id"],
                                          workspace_ref=ref)
        assert writer.bind_runtime_authority({**authority, "invocation_run_id": "req-live"})
        target = read_gateway_execution_target(paths, agent.conversation_store, running["conversation_claim"]["thread_id"])
        assert target is not None and target.runtime_authority["workspace_ref"] == ref.to_record()
        turn_fields = {"expected_turn_id": target.turn_id, "expected_execution": target.to_dict()}
        ordinary = _message("independent input", workspace=_workspace(directory),
                            metadata={"message_id": "ordinary-workspace", **turn_fields})

        code, queued = _post(server, agent, "/ask", ordinary)
        assert code == 202 and queued["input_state"] == "queued", queued
        assert queued["workspace_path"] == str(directory.resolve())
        assert queued["workspace_roots"] == [str(directory.resolve())]
        state = read_gateway_input_receipt(paths, queued["request_id"])
        assert state.state == "queued" and not state.target_turn_id
        assert turn_fields.keys().isdisjoint(state.prepared_request["metadata"])
        assert not agent.conversation_store.guidance.pending("request", target.turn_id)
        assert _post(server, agent, "/client/turn-input", ordinary) == (code, queued)

        active = _message("bound supplement", workspace=_workspace(directory),
                          metadata={"message_id": "native-turn-input", **turn_fields})
        code, accepted = _post(server, agent, "/client/turn-input", active)
        assert code == 202 and accepted["target_turn_id"] == target.turn_id, accepted
        assert accepted["input_state"] == "active_pending"
        assert accepted["workspace_path"] == queued["workspace_path"]
        assert _post(server, agent, "/ask", active) == (code, accepted)
        assert _post(server, agent, "/client/turn-input", active) == (code, accepted)
        pending = agent.conversation_store.guidance.pending("request", target.turn_id)
        assert [item.message for item in pending] == [active["prompt"]]

        cross_workspace = _message("different workspace", workspace=_workspace(another),
                                   metadata={"message_id": "other-workspace", **turn_fields})
        code, different = _post(server, agent, "/client/turn-input", cross_workspace)
        assert code == 202 and different["input_state"] == "queued", different
        assert different["workspace_path"] == str(another.resolve())
        assert not different.get("target_turn_id")
        assert agent.conversation_store.guidance.pending("request", target.turn_id) == pending


@pytest.mark.parametrize(("fields", "status", "error"), [
    ({"delegated_scope": READ_ONLY}, 403, "DELEGATED_SCOPE_DENIED"),
    ({"delegated_scope": {}}, 400, "DELEGATED_SCOPE_INVALID"),
    ({"metadata": {"message_id": "new-input"}}, 400, "INVALID_ARGUMENTS"),
    ({"metadata": {"message_id": "new-input", "expected_turn_id": True}}, 400, "INVALID_ARGUMENTS"),
    ({"metadata": {"message_id": "new-input", "expected_turn_id": "req-live",
                   "expected_execution": {}}}, 400, "INVALID_ARGUMENTS"),
    ({"kind": "session_lifecycle"}, 400, "INVALID_ARGUMENTS"),
    ({"prompt": "/stop"}, 400, "INVALID_ARGUMENTS"),
])
def test_native_turn_input_checks_scope_and_target_before_acceptance(tmp_path, monkeypatch, fields, status, error):
    with _gateway(tmp_path, monkeypatch) as (server, agent, paths):
        _live_request(agent, paths)
        before = _snapshot(paths, agent.conversation_store.storage.root)
        body = _message("supplement", metadata={"message_id": "new-input", "expected_turn_id": "req-live"})
        code, response = _post(server, agent, "/client/turn-input", {**body, **fields})
        assert code == status and _error(response) == (error, "not_started"), response
        assert _snapshot(paths, agent.conversation_store.storage.root) == before


@contextmanager
def _dispatch(agent, paths, tmp_path):
    from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
    from agent_py_agent.cli.gateway_loops import GatewayRunContext, _gateway_request_loop

    ensure_gateway_folders(paths)
    stopped = threading.Event()
    context = GatewayRunContext(agent, paths, tmp_path / "not-read-config.yaml")
    loop = threading.Thread(target=_gateway_request_loop, args=(context, paths, stopped), daemon=True)
    loop.start()
    try:
        yield
    finally:
        stopped.set()
        loop.join(timeout=12)
        assert not loop.is_alive()


def _terminal(server, agent, request_id):
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        status, payload = _post(server, agent, f"/result/{request_id}", None, method="GET")
        if status == 200:
            return payload
        assert status in {202, 404}, payload
        time.sleep(0.05)
    pytest.fail(f"原请求 {request_id} 未发表终态")


def _profile(agent, provider):
    from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation

    profile_id = str(uuid4())
    profile = {"model_backend": "openai_compatible", "model_name": "portal-fixture",
               "api_base": provider.base_url, "api_key": "synthetic-key", "capability": "agentic"}
    assert execute_model_profile_operation(agent, "add", {"profile_id": profile_id, "profile": profile})["ok"]
    assert execute_model_profile_operation(agent, "set_default", {"profile_id": profile_id})["ok"]


def test_prepared_workspace_drift_never_reaches_model_or_history(tmp_path, monkeypatch):
    from agent_py_agent.tests.slo.fake_provider import FakeProvider

    with _gateway(tmp_path, monkeypatch) as (server, agent, paths), FakeProvider(tmp_path / "provider") as provider:
        _profile(agent, provider)
        base = agent.home_paths.owner_home_dir / "workspace"
        directory = base / "project"
        directory.mkdir(parents=True)
        replacement = base / "replacement"
        replacement.mkdir()
        status, accepted = _post(server, agent, "/ask", _message("private fixture", workspace=_workspace(directory)))
        assert status == 202 and accepted["workspace_path"] == str(directory.resolve()), accepted
        directory.rename(base / "old-project")
        directory.symlink_to(replacement, target_is_directory=True)
        history = agent.conversation_store.storage.root / "messages"
        before = _snapshot(paths, history)
        before_history = {name: raw for name, raw in before.items() if Path(name).is_relative_to(history)}
        with _dispatch(agent, paths, tmp_path):
            payload = _terminal(server, agent, accepted["request_id"])
        assert payload["error_code"] == "GATEWAY_WORKSPACE_INVALID", payload
        assert not provider.records
        after = _snapshot(paths, history)
        assert {name: raw for name, raw in after.items() if Path(name).is_relative_to(history)} == before_history


def _call(identifier, tool, arguments):
    return {"id": identifier, "type": "function",
            "function": {"name": tool, "arguments": json.dumps(arguments)}}


def test_delegated_model_reads_but_cannot_dispatch_write_handler(tmp_path, monkeypatch):
    from agent_py_agent.agent.tooling.action_policy import ActionPolicy
    from agent_py_agent.agent.tooling.executor import ToolExecutor
    from agent_py_agent.tests.slo.fake_provider import FakeProvider
    from agent_py_agent.tests.test_r2_portal_tools_scope import _test_tool

    decided = []
    default_denials = []
    probe = _test_tool("change")
    probe_name = probe.model_spec.name
    decide = ActionPolicy.decide
    execute = ToolExecutor.execute

    def observe_policy(policy, request):
        decided.append((request.call.tool_name, request.call.arguments.get("value")))
        return decide(policy, request)

    def observe_execution(executor, request):
        execution = execute(executor, request)
        if request.call.tool_name == probe_name and not request.call.arguments:
            default_denials.append(execution)
        return execution

    monkeypatch.setattr(ActionPolicy, "decide", observe_policy)
    monkeypatch.setattr(ToolExecutor, "execute", observe_execution)
    with _gateway(tmp_path, monkeypatch) as (server, agent, paths):
        agent.tools.register(probe)
        directory = agent.home_paths.owner_home_dir / "workspace" / "fixture"
        directory.mkdir(parents=True)
        target = directory / "existing.txt"
        original = f"fixture-{uuid4().hex}"
        target.write_text(original)
        write_target = directory / "must-not-exist.txt"
        calls = [
            _call("allowed-read", "read_file", {"path": str(target)}),
            _call("denied-write", "write_file", {"path": str(write_target), "content": "fixture"}),
            _call("denied-default", probe_name, {}),
            _call("allowed-explicit", probe_name, {"value": "view"}),
        ]
        script = [{"tool_calls": calls}, {"content": "fixture-complete"}]
        with FakeProvider(tmp_path / "provider", script=script) as provider:
            _profile(agent, provider)
            message = _message("read the fixture file", workspace=_workspace(directory), delegated_scope=READ_ONLY)
            with _dispatch(agent, paths, tmp_path):
                status, accepted = _post(server, agent, "/ask", message)
                assert status == 202, accepted
                terminal = _terminal(server, agent, accepted["request_id"])
            assert terminal["ok"] and terminal["status"] == "done", terminal
            assert terminal.get("error_code", "") == "", terminal
            assert terminal["response"] == "fixture-complete", terminal
            public_verification = terminal["channel_delivery"]["operation_verification"]
            assert public_verification["status"] == "not_started"
            assert public_verification["operation_count"] == public_verification["counts"]["not_started"] == 2
            assert {(group["tool"], group["status"], group["count"]) for group in public_verification["groups"]} == {
                ("write_file", "not_started", 1), (probe_name, "not_started", 1),
            }
            terminal_path = paths.terminal / f"{accepted['request_id']}.json"
            verification = json.loads(terminal_path.read_bytes())["terminal_response"]["operation_verification"]
            assert verification["status"] == "not_started"
            assert verification["operation_count"] == verification["counts"]["not_started"] == 2
            operations = {operation["call_id"]: operation for operation in verification["operations"]}
            assert set(operations) == {"denied-write", "denied-default"}
            for call_id, tool in (("denied-write", "write_file"), ("denied-default", probe_name)):
                operation = operations[call_id]
                assert operation["tool"] == tool and operation["handler_executed"] is False, operation
                assert operation["error_code"] == "DELEGATED_SCOPE_DENIED", operation
                assert operation["effect_outcome"] == operation["verification_status"] == "not_started", operation
            model_requests = [row["body"] for row in provider.records if not row["is_probe"]]
            assert len(model_requests) == 2
            returned_tools = [row for row in model_requests[-1]["messages"] if row["role"] == "tool"]
            assert any(original in str(row["content"]) for row in returned_tools)
            denied = [str(row["content"]) for row in returned_tools
                      if "DELEGATED_SCOPE_DENIED" in str(row["content"])]
            assert len(denied) == 2
            assert target.read_text() == original
            assert not write_target.exists()
            assert ("read_file", None) in decided and ("write_file", None) not in decided
            assert [value for name, value in decided if name == probe_name] == ["view"]
            assert probe.executions == 1
            [default_denial] = default_denials
            assert default_denial.call.arguments == {"value": "change"}
            assert default_denial.decision.evidence["delegated_effect"] == "mutating"
            assert default_denial.result.error_code == "DELEGATED_SCOPE_DENIED"
            assert default_denial.result.effect_outcome == "not_started"
            assert default_denial.result.handler_executed is False
            repo = agent.subagents.runtime_db
            run = repo.main_agent_run_for_task(accepted["request_id"])
            events = repo.events_for_agent_run(run["agent_run_id"], event_type="tool_completed")
            tool_results = [row["payload"] for row in events if row["event_type"] == "tool_completed"]
            assert any(row.get("tool") == "read_file" and row.get("handler_executed") is True for row in tool_results)
            writes = [row for row in tool_results if row.get("tool") == "write_file"]
            assert writes and all(row.get("error_code") == "DELEGATED_SCOPE_DENIED"
                       and row.get("handler_executed") is False for row in writes)


def test_delegated_turn_stop_leaves_foreground_claim_and_ordinary_control_intact(tmp_path, monkeypatch):
    with _gateway(tmp_path, monkeypatch) as (server, agent, paths):
        live = _live_request(agent, paths, bind_task=True)
        conversation = agent.conversation_store.storage.root
        before = _snapshot(paths, conversation)
        control = {"user_id": "u-1", "channel": "feishu", "scope": "thread",
                   "conversation_id": "c-1", "message_id": uuid4().hex, "expected_turn_id": "req-live"}
        status, payload = _post(server, agent, "/client/turn-stop", {**control, "delegated_scope": READ_ONLY})
        assert status == 403 and _error(payload) == ("DELEGATED_SCOPE_DENIED", "not_started"), payload
        assert _snapshot(paths, conversation) == before

        status, ordinary = _post(server, agent, "/client/turn-stop", {**control, "message_id": uuid4().hex})
        assert status in {200, 202} and ordinary.get("request_id") == "req-live", ordinary
        assert json.loads(live.read_text())["cancel_requested"] is True


def test_thread_reuse_does_not_retarget_workspace(tmp_path, monkeypatch):
    from agent_py_agent.tests.slo.fake_provider import FakeProvider

    with _gateway(tmp_path, monkeypatch) as (server, agent, paths), FakeProvider(tmp_path / "provider") as provider:
        _profile(agent, provider)
        base = agent.home_paths.owner_home_dir / "workspace"
        first_directory = base / "first"
        other_directory = base / "other"
        first_directory.mkdir(parents=True)
        other_directory.mkdir()
        history = agent.conversation_store.storage.root / "messages"
        with _dispatch(agent, paths, tmp_path):
            status, first = _post(server, agent, "/ask", _message("fixture task", workspace=_workspace(first_directory)))
            assert status == 202 and first["workspace_path"] == str(first_directory.resolve()), first
            assert _terminal(server, agent, first["request_id"])["ok"]
            count = len(provider.records)
            assert count > 0
            before = {str(path): path.read_bytes() for path in history.glob("*.jsonl")}
            assert before

            status, rejected = _post(server, agent, "/ask", _message("same thread", workspace=_workspace(other_directory)))
            if status == 202:
                rejected = _terminal(server, agent, rejected["request_id"])
            else:
                assert status in {400, 403}, rejected
            assert rejected["error_code"] == "GATEWAY_WORKSPACE_INVALID", rejected
            assert len(provider.records) == count
            assert {str(path): path.read_bytes() for path in history.glob("*.jsonl")} == before


@pytest.mark.parametrize("missing", ("declaration", "accepted_workspace"))
def test_incomplete_managed_workspace_record_fails_closed(tmp_path, monkeypatch, missing):
    from agent_py_agent.agent.gateway_parts.input_delivery_service import read_gateway_input_receipt
    from agent_py_agent.agent.gateway_parts.request_context import revalidated_request_workspace
    from agent_py_agent.agent.gateway_parts.workspace_scope import (
        GATEWAY_WORKSPACE_RECEIPT_KEY,
        GatewayWorkspaceScopeError,
    )

    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, paths):
        owner = _managed(agent)["portal-alice"]
        status, accepted = _post(server, agent, "/client/business", _business("sessions.submit", {
            "goal": "read the temporary project", "workspace": _workspace(owner.workspace_dir),
        }), user="portal-alice", channel="local")
        assert status == 202, accepted
        request_id = accepted["data"]["request_id"]
        original = read_gateway_input_receipt(paths, request_id, snapshot_only=True)
        before = _snapshot(paths, owner.home_dir)

        # 复用真实持久回执，仅对内存中的旧格式投影调用执行期校验。
        incomplete = dict(original.prepared_request)
        key = "workspace" if missing == "declaration" else GATEWAY_WORKSPACE_RECEIPT_KEY
        del incomplete[key]
        with pytest.raises(GatewayWorkspaceScopeError) as failure:
            revalidated_request_workspace(agent, incomplete)
        assert failure.value.error_code == "GATEWAY_WORKSPACE_INVALID"
        assert _snapshot(paths, owner.home_dir) == before
