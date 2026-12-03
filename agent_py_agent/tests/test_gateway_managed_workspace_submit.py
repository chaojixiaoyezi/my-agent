"""通过真实 Gateway HTTP 鉴权、原收件队列和受限 owner factory 验证本人工作区。"""
from __future__ import annotations

import json
from contextlib import ExitStack
from secrets import token_hex

import pytest

from agent_py_agent.agent.gateway_parts.input_delivery_service import read_gateway_input_receipt
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.request_worker import _resolve_request_agent
from agent_py_agent.agent.tooling.runtime_contracts import ToolResult
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.tests.test_mega_business_api_actions import (  # noqa: F401
    background_http,
    native_request,
)


@pytest.fixture
def portal(background_http):  # noqa: F811
    server, base = background_http
    base.config.gateway_per_user_owner_scoping = False
    base.config.gateway_edge_identity_required = True
    server.auth_middleware.auth_token = token_hex(32)
    accounts = LocalUserStore(base.home_paths.root)
    lifecycle = LocalUserLifecycle(accounts)
    for user in ("alice", "bob"):
        lifecycle.create(user, idempotency_key="portal-managed-create-" + user)
    return server, base, accounts, lifecycle


def _workspace(accounts, user):
    path = accounts.owner_home(user).home_dir / "workspace" / "project"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _call(portal, action, params=None, *, user="alice", conversation="portal-alice", channel="local",
          credential="local", extra_headers=None, key="portal-managed-input-one"):
    server, base, _accounts, _lifecycle = portal
    token = {"local": server._local_client_credential, "deployment": server.auth_middleware.auth_token,
             "none": ""}[credential]
    body = {"action": action, "request_id": "portal-test-request", "params": params or {}}
    if action == "sessions.submit":
        body["idempotency_key"] = key
    status, _, raw = native_request((server, base), "POST", "/client/business", body, user=user,
                                    headers={"X-Gateway-Token": token, "X-Channel": channel,
                                             "X-Conversation-Id": conversation, **(extra_headers or {})})
    return status, json.loads(raw)


def _metadata_thread(portal, source="models"):
    from agent_py_agent.agent.gateway_parts.managed_owner_runtime import managed_owner_config
    from agent_py_agent.agent.gateway_parts.owner_conversation_store import (
        owner_conversation_store_from_config,
    )
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, home_paths_with_owner

    server, base, accounts, _ = portal
    conversation = "portal-alice"
    headers = {"X-Channel": "local", "X-Conversation-Id": conversation, "X-Gateway-Token": server._local_client_credential}
    if source == "models":
        base.config.gateway_per_user_owner_scoping = True
        route, body = "/client/models", {"operation": "list", "conversation_id": conversation}
    else:
        route, body = "/client/business", {"action": "sessions.space.set", "request_id": "space-init",
            "idempotency_key": "session-space-before-submit", "expected_revision": 0, "params": {"space_id": None}}
    status, _, reply = native_request((server, base), "POST", route, body, user="alice", headers=headers)
    assert status == 200, reply
    home = home_paths_with_owner(base.home_paths, accounts.owner_home("alice"))
    config = managed_owner_config(home.root, OwnerIdentity.provider_user("local", "alice"), base.config)
    threads = owner_conversation_store_from_config(config, home, initialize=False).threads
    thread = threads.resolve(channel="local", channel_conversation_id=conversation, channel_user_id="alice")
    assert thread and not thread.cwd
    return threads, thread


@pytest.mark.parametrize("deleted", [False, True])
def test_idle_managed_status_without_receipt_does_not_use_the_bootstrap_owner(portal, deleted):
    from agent_py_agent.agent.gateway_parts.control_service import (
        GatewayControlScope,
        _gateway_task_status,
    )
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    server, base, accounts, _ = portal
    if deleted:
        (accounts.root / "local_users" / "alice.json").unlink()
    scope = GatewayControlScope("alice", "local", "portal-alice", resolved_owner=OwnerIdentity.local_user("alice"))
    pools = (getattr(base, "_owner_pool", None), getattr(base, "_managed_owner_pool", None))
    with ExitStack() as leases:
        idle = _gateway_task_status(base, server.paths, scope, None, leases)
    assert idle.state == "idle" and idle.user_role == "未知"
    assert idle.model_name == "" and idle.compact_generation is None
    assert idle.monitors == {"unavailable": True}
    assert (getattr(base, "_owner_pool", None), getattr(base, "_managed_owner_pool", None)) == pools


@pytest.mark.parametrize(("source", "explicit"), [("models", False), ("models", True), ("space", False), ("space", True)])
def test_metadata_only_thread_accepts_its_first_managed_workspace(portal, source, explicit):
    server, _, accounts, _ = portal
    threads, before = _metadata_thread(portal, source)
    cwd = _workspace(accounts, "alice")
    params = {"goal": "请读取项目说明", "workspace": {"cwd": str(cwd)}}
    if explicit:
        params["thread_id"] = before.thread_id
    status, response = _call(portal, "sessions.submit", params)
    assert status == 202 and response["data"]["thread_id"] == before.thread_id, response
    bound = threads.require(before.thread_id)
    assert (bound.cwd, bound.runtime_workspace_roots) == (str(cwd), (str(cwd),))
    assert bound.revision == before.revision + 1
    assert (bound.model_profile_id, bound.model_selection_revision) == (before.model_profile_id, before.model_selection_revision)
    assert before.metadata.get("session_space.v1") == bound.metadata.get("session_space.v1")
    payload = read_json_file(server.paths.inbox / (response["data"]["request_id"] + ".json"))
    assert payload["gateway_workspace_receipt"]["workspace_path"] == str(cwd)
    assert _call(portal, "sessions.submit", params) == (status, response)
    assert threads.require(before.thread_id).revision == bound.revision


def test_competing_managed_first_workspaces_queue_one_scope(portal):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    server, _, accounts, _ = portal
    threads, before = _metadata_thread(portal)
    first = _workspace(accounts, "alice")
    second = first.with_name("different-project")
    second.mkdir()
    barrier = Barrier(2)

    def submit(cwd):
        barrier.wait(timeout=5)
        return _call(portal, "sessions.submit", {"goal": "请读取项目说明", "workspace": {"cwd": str(cwd)}},
                     key="first-workspace-" + cwd.name)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(submit, (first, second)))
    assert sorted(status for status, _ in results) == [202, 400], results
    winner, = [response["data"] for status, response in results if status == 202]
    loser, = [response for status, response in results if status == 400]
    assert loser["error"]["code"] == "GATEWAY_WORKSPACE_INVALID" and loser["effect_outcome"] == "not_started"
    assert [path.stem for path in server.paths.inbox.glob("*.json")] == [winner["request_id"]]
    assert threads.require(before.thread_id).cwd == winner["workspace_path"]


@pytest.mark.parametrize("used", [False, True])
def test_managed_submit_cannot_first_bind_old_or_used_blank_thread(portal, used):
    from dataclasses import replace

    server, _, accounts, _ = portal
    threads, thread = _metadata_thread(portal, "space")
    if used:
        threads.record_user_activity(thread.thread_id, request_id="earlier-turn")
    else:
        threads.update_atomic(thread.thread_id, lambda latest: replace(latest, metadata={
            key: value for key, value in latest.metadata.items() if key != "metadata_workspace_unbound"}))
    before = threads.require(thread.thread_id)
    status, result = _call(portal, "sessions.submit", {"goal": "读取项目", "workspace": {"cwd": str(_workspace(accounts, "alice"))}})
    assert status == 400 and result["error"]["code"] == "GATEWAY_WORKSPACE_INVALID"
    assert result["effect_outcome"] == "not_started" and not list(server.paths.inbox.glob("*.json"))
    assert threads.require(thread.thread_id) == before


def test_directory_replaced_after_first_binding_reports_metadata_effect(portal, monkeypatch):
    from agent_py_agent.agent.gateway_parts import managed_workspace_submit

    server, _, accounts, _ = portal
    threads, before = _metadata_thread(portal, "space")
    cwd = _workspace(accounts, "alice")
    bind = managed_workspace_submit._bound_thread

    def replace_after_binding(*args, **kwargs):
        bound = bind(*args, **kwargs)
        cwd.rename(cwd.with_name("old-inode"))
        cwd.mkdir()
        return bound

    monkeypatch.setattr(managed_workspace_submit, "_bound_thread", replace_after_binding)
    status, result = _call(portal, "sessions.submit", {"goal": "读取项目", "workspace": {"cwd": str(cwd)}})
    assert status == 400 and result["error"]["code"] == "GATEWAY_WORKSPACE_INVALID"
    assert result["effect_outcome"] == "committed" and threads.require(before.thread_id).cwd == str(cwd)
    assert not list(server.paths.inbox.glob("*.json")) and not list((server.paths.root / "input_receipts").glob("*.json"))


@pytest.mark.parametrize("credential,delegated", [("local", False), ("deployment", True)])
def test_managed_submit_queues_canonical_receipt_and_leases_restricted_owner(portal, credential, delegated):
    from agent_py_agent.agent.gateway_parts.control_service import _request_agent_or_base

    server, base, accounts, _ = portal
    cwd = _workspace(accounts, "alice")
    declaration = {"cwd": str(cwd), "roots": [str(cwd.parent)]}
    params = {"goal": "请概述此项目", "workspace": declaration}
    if delegated:
        params["delegated_scope"] = {"mode": "read_only"}
    status, response = _call(portal, "sessions.submit", params, credential=credential)
    assert status == 202 and response["state"] == "accepted", response
    accepted = response["data"]
    assert accepted["owner_id"] == accounts.owner_home("alice").owner_id
    assert accepted["workspace_path"] == str(cwd.resolve())
    assert accepted["workspace_roots"] == [str(cwd.parent.resolve())]
    request_id = accepted["request_id"]
    receipt = read_gateway_input_receipt(server.paths, request_id, snapshot_only=True)
    pending = read_json_file(server.paths.inbox / f"{request_id}.json")
    assert receipt.state == "queued" and pending == receipt.prepared_request
    assert pending["conversation"]["thread_id"] == accepted["thread_id"]
    assert ("host_delegated_scope.v1" in pending["metadata"]) is delegated
    original_pool = getattr(base, "_managed_owner_pool", None)
    with ExitStack() as status_leases:
        assert _request_agent_or_base(base, pending, server.paths, status_leases) is None
    assert getattr(base, "_managed_owner_pool", None) is original_pool
    with ExitStack() as lease:
        managed = _resolve_request_agent(base, pending, lease, managed_paths=server.paths)
        assert managed is not base
        assert managed._managed_owner_generation.user_id == "alice"
        assert managed.home_paths.owner_id == accepted["owner_id"]
        thread = managed.conversation_store.threads.require(accepted["thread_id"])
        assert thread.cwd == accepted["workspace_path"]
        assert thread.runtime_workspace_roots == tuple(accepted["workspace_roots"])
        assert managed.tools.owner_scope_root == str(accounts.owner_home("alice").home_dir)
        assert not managed.conversation_store.storage.message_path(thread.thread_id).exists()
    with ExitStack() as status_leases:
        assert _request_agent_or_base(base, pending, server.paths, status_leases) is managed
    retry_status, retry = _call(portal, "sessions.submit", params, credential=credential)
    assert retry_status == 202 and retry["data"] == accepted
    status, conflict = _call(portal, "sessions.submit", {**params, "goal": "另一个输入"}, credential=credential)
    assert status == 409 and conflict["error"]["code"] == "IDEMPOTENCY_CONFLICT"

    status, own = _call(portal, "sessions.list", {"include_inflight": False}, credential=credential)
    assert status == 200, own
    assert [item["thread_id"] for item in own["data"]["items"]] == [accepted["thread_id"]]
    status, own_space = _call(portal, "sessions.space.get", credential=credential)
    assert status == 200 and own_space["data"]["space_id"] is None, own_space
    status, other = _call(portal, "sessions.list", {"include_inflight": False}, user="bob")
    assert status == 200 and other["data"]["items"] == [], other
    cwd.rename(cwd.with_name("old-project"))
    cwd.mkdir()
    status, drift = _call(portal, "sessions.submit", params, credential=credential)
    assert status == 400 and drift["error"]["code"] == "GATEWAY_WORKSPACE_INVALID", drift
    assert drift["effect_outcome"] == "not_started"
    assert read_gateway_input_receipt(server.paths, request_id, snapshot_only=True).prepared_request == pending


@pytest.mark.parametrize("account", ["enabled", "disabled", "deleted"])
def test_managed_receipt_settles_after_original_request_ends(portal, monkeypatch, account):
    from uuid import uuid4

    from agent_py_agent.agent.backends import http
    from agent_py_agent.agent.gateway_parts.input_delivery_service import (
        raise_if_input_reconcile_unsettled,
        reconcile_gateway_input_receipts,
    )
    from agent_py_agent.agent.gateway_parts.queue_service import (
        claim_request,
        ensure_gateway_folders,
    )
    from agent_py_agent.agent.gateway_parts.request_worker import (
        _process_claimed_gateway_request_path,
    )
    from agent_py_agent.agent.plugin_host.errors import HostAPIError
    from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
    from agent_py_agent.tests.test_session_task_real_chain import ScriptedWire

    server, base, accounts, lifecycle = portal
    ensure_gateway_folders(server.paths)
    base.config.stream_enabled = False
    profile = str(uuid4())
    execute_model_profile_operation(base, "add", {"profile_id": profile, "profile": {
        "model_backend": "openai_compatible", "model_name": "managed-receipt-stub",
        "api_base": "http://127.0.0.1:9/v1", "api_key": "synthetic-model-credential",
    }})
    execute_model_profile_operation(base, "set_initial", {"profile_id": profile})
    provider = ScriptedWire()
    monkeypatch.setattr(http, "post_json", provider)
    status, accepted = _call(portal, "sessions.submit", {
        "goal": "请检查本人工作区", "workspace": {"cwd": str(_workspace(accounts, "alice"))},
    })
    assert status == 202, accepted
    request_id = accepted["data"]["request_id"]
    headers = {"X-Channel": "local", "X-Conversation-Id": "portal-alice"}

    def get(route, user="alice"):
        code, _, raw = native_request((server, base), "GET", f"/{route}/{request_id}", user=user, headers=headers)
        return code, json.loads(raw)

    assert get("input-status")[1]["input_state"] == "queued"
    if account == "disabled":
        lifecycle.disable("alice", idempotency_key="portal-managed-disable-after-queue")
    elif account == "deleted":
        (accounts.root / "local_users" / "alice.json").unlink()
    claim = claim_request(server.paths, server.paths.inbox / f"{request_id}.json")
    assert claim is not None
    assert _process_claimed_gateway_request_path(base, server.paths, claim.path, claim.lease_owner, claim=claim)
    result_status, result = get("result")
    assert result_status == 200, result
    if account == "enabled":
        assert result["status"] == "done" and provider.calls, result
        queued = read_gateway_input_receipt(server.paths, request_id, snapshot_only=True)

        def pool_busy(_owner):
            raise HostAPIError("HOST_NOT_READY", 503)

        with monkeypatch.context() as transient:
            transient.setattr(base._managed_owner_pool, "acquire_pinned", pool_busy)
            deferred = reconcile_gateway_input_receipts(server.paths, base)
            raise_if_input_reconcile_unsettled(deferred)
            assert deferred["deferred_busy"] == 1 and not deferred["quarantined"], deferred
            assert read_gateway_input_receipt(server.paths, request_id, snapshot_only=True) == queued
    else:
        assert result["error_code"] == ("USER_DISABLED" if account == "disabled" else "TARGET_DENIED")
        assert not provider.calls

    summary = reconcile_gateway_input_receipts(server.paths, base)
    raise_if_input_reconcile_unsettled(summary)
    assert summary["terminal_unknown"] == 1 and not summary["quarantined"], summary
    receipt = read_gateway_input_receipt(server.paths, request_id, snapshot_only=True)
    assert receipt.state == "terminal_unknown" and not receipt.reconcile_error
    state_status, observed = get("input-status")
    assert state_status == 200 and observed["request_id"] == request_id
    assert observed["input_state"] == "terminal_unknown" and observed["delivery_status"] == "unknown"
    assert get("input-status", "bob")[0] == 403
    raise_if_input_reconcile_unsettled(reconcile_gateway_input_receipts(server.paths, base))
    assert read_gateway_input_receipt(server.paths, request_id, snapshot_only=True) == receipt


@pytest.mark.parametrize(("scenario", "code"), [
    ("missing_credential", "LOCAL_CREDENTIAL_REQUIRED"),
    ("disabled", "USER_DISABLED"),
    ("web", "GATEWAY_WORKSPACE_INVALID"),
    ("foreign", "GATEWAY_WORKSPACE_INVALID"),
    ("foreign_root", "GATEWAY_WORKSPACE_INVALID"),
    ("owner_state_root", "GATEWAY_WORKSPACE_INVALID"),
    ("dangling", "GATEWAY_WORKSPACE_INVALID"),
    ("cross_site", "CAPABILITY_DENIED"),
    ("other_thread", "GATEWAY_WORKSPACE_INVALID"),
    ("delegated_control", "DELEGATED_SCOPE_DENIED"),
])
def test_managed_submit_refuses_before_receipt_or_queue(portal, scenario, code):
    server, _, accounts, lifecycle = portal
    cwd = _workspace(accounts, "alice")
    options, params = {}, {"goal": "请概述此项目", "workspace": {"cwd": str(cwd), "roots": [str(cwd)]}}
    if scenario == "missing_credential":
        options["credential"] = "none"
    elif scenario == "disabled":
        lifecycle.disable("alice", idempotency_key="portal-managed-disable-alice")
    elif scenario == "web":
        options["channel"] = "web"
    elif scenario == "cross_site":
        options["extra_headers"] = {"Sec-Fetch-Site": "cross-site"}
    elif scenario == "other_thread":
        params["thread_id"] = "thread-different-session"
    elif scenario == "delegated_control":
        params.update(goal="/stop", delegated_scope={"mode": "read_only"})
    elif scenario in {"foreign_root", "owner_state_root"}:
        target = (_workspace(accounts, "bob") if scenario == "foreign_root"
                  else accounts.owner_home("alice").home_dir / "data")
        extra_root = cwd / "extra-root"
        extra_root.symlink_to(target, target_is_directory=True)
        params["workspace"]["roots"].append(str(extra_root))
    else:
        target = _workspace(accounts, "bob")
        if scenario == "dangling":
            target = cwd / "broken"
            target.symlink_to(cwd / "missing")
        params["workspace"] = {"cwd": str(target), "roots": [str(target)]}
    status, result = _call(portal, "sessions.submit", params, **options)
    assert status in {400, 403} and result["error"]["code"] == code, result
    assert result["effect_outcome"] == "not_started"
    if scenario == "disabled":
        assert status == 403 and result["error"]["retryable"] is False
        receipt = ToolResult(
            call_id=result["request_id"], tool_name="sessions.submit", status="failed",
            error_code=result["error"]["code"], effect_outcome=result["effect_outcome"],
        ).to_dict()
        assert receipt["error_category"] == "permission"
        assert receipt["recommended_action"] == "report_blocker"
        assert receipt["retryable"] is False
        assert "管理员" in receipt["recovery_hint"]
    assert not list(server.paths.inbox.glob("*.json"))
    assert not list((server.paths.root / "input_receipts").glob("*.json"))





@pytest.mark.parametrize("disabled", [False, True])
def test_generic_ask_cannot_submit_managed_owner(portal, disabled):
    server, base, accounts, lifecycle = portal
    path = _workspace(accounts, "alice")
    if disabled:
        lifecycle.disable("alice", idempotency_key="portal-ask-disable-alice")
    status, _, raw = native_request((server, base), "POST", "/ask", {
        "goal": "从普通入口请求执行", "workspace": {"cwd": str(path), "roots": [str(path)]},
        "host_managed_business_ingress.v1": {"user_id": "alice", "conversation_id": "portal-alice", "thread_id": "external"},
        "metadata": {"message_id": "portal-generic-attempt"},
    }, user="alice", headers={"X-Channel": "local"})
    payload = json.loads(raw)
    assert status == 403, payload
    assert payload["error_code"] == ("USER_DISABLED" if disabled else "MANAGED_USER_BUSINESS_SCOPE_REQUIRED")
    assert payload["effect_outcome"] == "not_started"
    assert not list(server.paths.inbox.glob("*.json"))


def test_late_disable_reports_thread_metadata_without_queuing(portal, monkeypatch):
    from agent_py_agent.agent.gateway_parts import managed_workspace_submit

    server, _, accounts, lifecycle = portal
    cwd = _workspace(accounts, "alice")
    bind = managed_workspace_submit._bound_thread
    written = []

    def disable_after_binding(*args, **kwargs):
        thread_id, workspace, created = bind(*args, **kwargs)
        assert created
        written.append(thread_id)
        lifecycle.disable("alice", idempotency_key="portal-ask-disable-after-binding")
        return thread_id, workspace, created

    monkeypatch.setattr(managed_workspace_submit, "_bound_thread", disable_after_binding)
    status, response = _call(portal, "sessions.submit", {
        "goal": "项目目录摘要", "workspace": {"cwd": str(cwd), "roots": [str(cwd)]},
    })
    assert status == 403 and response["error"]["code"] == "USER_DISABLED", response
    assert response["effect_outcome"] == "committed" and written
    assert not list(server.paths.inbox.glob("*.json"))
    assert not list((server.paths.root / "input_receipts").glob("*.json"))


def test_reuses_exact_managed_owner_when_shared_capacity_is_full(portal):
    from agent_py_agent.agent.gateway_parts import request_worker
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    server, base, accounts, _ = portal
    base.config.owner_agent_pool_max_agents = 1

    def submit(user, key):
        path = _workspace(accounts, user)
        status, result = _call(portal, "sessions.submit", {
            "goal": "项目摘要", "workspace": {"cwd": str(path), "roots": [str(path)]},
        }, user=user, conversation=f"managed-{user}", key=key)
        assert status == 202, result
        return read_json_file(server.paths.inbox / f"{result['data']['request_id']}.json")

    alice = submit("alice", "saturated-pool-alice")
    with ExitStack() as lease:
        scoped = _resolve_request_agent(base, alice, lease, managed_paths=server.paths)
        assert scoped.home_paths.owner_id == "local/alice"
    shared = request_worker._owner_pool(base)
    assert shared.gauges()["max_agents"] == shared.gauges()["total_live_instances"] == 1
    assert not shared.can_acquire(OwnerIdentity.local_user("alice"))
    assert request_worker._request_pool_has_capacity(base, alice)
    with ExitStack() as lease:
        assert _resolve_request_agent(base, alice, lease, managed_paths=server.paths) is scoped
        assert shared.gauges()["total_live_instances"] == 1
    bob = submit("bob", "saturated-pool-bob")
    assert not request_worker._request_pool_has_capacity(base, bob)
