"""通过真实 Gateway HTTP 鉴权、原收件队列和受限 owner factory 验证本人工作区。"""
from __future__ import annotations

import json
import time
from contextlib import ExitStack
from secrets import token_hex

import pytest

from agent_py_agent.agent.gateway_parts.input_delivery_service import read_gateway_input_receipt
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.request_worker import _resolve_request_agent
from agent_py_agent.agent.tooling.runtime_contracts import ToolResult
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.tests.kept_helpers import kept_exists, kept_paths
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


def _call(portal, params, *, user="alice", conversation="portal-alice", channel="local",
          credential="local", extra_headers=None, key="portal-managed-input-one", route="/ask"):
    server, base, _accounts, _lifecycle = portal
    token = {"local": server._local_client_credential, "deployment": server.auth_middleware.auth_token,
             "none": ""}[credential]
    body = {**params, "conversation_id": conversation}
    if key:
        body["metadata"] = {**params.get("metadata", {}), "message_id": key}
    status, _, raw = native_request((server, base), "POST", route, body, user=user,
                                    headers={"X-Gateway-Token": token, "X-Channel": channel,
                                             "X-Conversation-Id": conversation, **(extra_headers or {})})
    return status, json.loads(raw)


def _metadata_thread(portal):
    from agent_py_agent.agent.gateway_parts.managed_owner_runtime import managed_owner_config
    from agent_py_agent.agent.gateway_parts.owner_conversation_store import (
        owner_conversation_store_from_config,
    )
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, home_paths_with_owner

    server, base, accounts, _ = portal
    conversation = "portal-alice"
    headers = {"X-Channel": "local", "X-Conversation-Id": conversation, "X-Gateway-Token": server._local_client_credential}
    base.config.gateway_per_user_owner_scoping = True
    route, body = "/client/models", {"operation": "list", "conversation_id": conversation}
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


@pytest.mark.parametrize("explicit", [False, True])
def test_metadata_only_thread_accepts_its_first_managed_workspace(portal, explicit):
    server, _, accounts, _ = portal
    threads, before = _metadata_thread(portal)
    cwd = _workspace(accounts, "alice")
    params = {"goal": "请读取项目说明", "workspace": {"cwd": str(cwd)}}
    if explicit:
        params["thread_id"] = before.thread_id
    status, response = _call(portal, params)
    assert status == 202, response
    bound = threads.require(before.thread_id)
    assert (bound.cwd, bound.runtime_workspace_roots) == (str(cwd), (str(cwd),))
    assert bound.revision == before.revision + 1
    assert (bound.model_profile_id, bound.model_selection_revision) == (before.model_profile_id, before.model_selection_revision)
    payload = read_json_file(server.paths.inbox / (response["request_id"] + ".json"))
    assert payload["conversation"]["thread_id"] == before.thread_id
    assert payload["gateway_workspace_receipt"]["workspace_path"] == str(cwd)
    assert _call(portal, params) == (status, response)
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
        return _call(portal, {"goal": "请读取项目说明", "workspace": {"cwd": str(cwd)}},
                     key="first-workspace-" + cwd.name)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(submit, (first, second)))
    assert sorted(status for status, _ in results) == [202, 400], results
    winner, = [response for status, response in results if status == 202]
    loser, = [response for status, response in results if status == 400]
    assert loser["error_code"] == "GATEWAY_WORKSPACE_INVALID" and loser["effect_outcome"] == "not_started"
    assert [path.stem for path in kept_paths(server.paths.inbox, "*.json")] == [winner["request_id"]]
    assert threads.require(before.thread_id).cwd == winner["workspace_path"]


@pytest.mark.parametrize("used", [False, True])
def test_managed_submit_cannot_first_bind_old_or_used_blank_thread(portal, used):
    from dataclasses import replace

    server, _, accounts, _ = portal
    threads, thread = _metadata_thread(portal)
    if used:
        threads.record_user_activity(thread.thread_id, request_id="earlier-turn")
    else:
        threads.update_atomic(thread.thread_id, lambda latest: replace(latest, metadata={
            key: value for key, value in latest.metadata.items() if key != "metadata_workspace_unbound"}))
    before = threads.require(thread.thread_id)
    status, result = _call(portal, {"goal": "读取项目", "workspace": {"cwd": str(_workspace(accounts, "alice"))}})
    assert status == 400 and result["error_code"] == "GATEWAY_WORKSPACE_INVALID"
    assert result["effect_outcome"] == "not_started" and not kept_paths(server.paths.inbox, "*.json")
    assert threads.require(thread.thread_id) == before


def test_directory_replaced_after_first_binding_reports_metadata_effect(portal, monkeypatch):
    from agent_py_agent.agent.gateway_parts import managed_portal

    server, _, accounts, _ = portal
    threads, before = _metadata_thread(portal)
    cwd = _workspace(accounts, "alice")
    bind = managed_portal._bound_thread

    def replace_after_binding(*args, **kwargs):
        bound = bind(*args, **kwargs)
        cwd.rename(cwd.with_name("old-inode"))
        cwd.mkdir()
        return bound

    monkeypatch.setattr(managed_portal, "_bound_thread", replace_after_binding)
    status, result = _call(portal, {"goal": "读取项目", "workspace": {"cwd": str(cwd)}})
    assert status == 400 and result["error_code"] == "GATEWAY_WORKSPACE_INVALID"
    assert result["effect_outcome"] == "committed" and threads.require(before.thread_id).cwd == str(cwd)
    assert not kept_paths(server.paths.inbox, "*.json") and not kept_paths(server.paths.root / "input_receipts", "*.json")




@pytest.mark.parametrize("account", ["enabled", "disabled", "deleted"])
def test_managed_receipt_settles_after_original_request_ends(portal, monkeypatch, account):
    from contextlib import nullcontext
    from uuid import uuid4

    from agent_py_agent.agent.backends import http
    from agent_py_agent.agent.gateway_parts import request_worker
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
    # 平常答复发布时顺手就结清了；这里看的是发布那一刻没能结清、留给对账车道的那一张。
    monkeypatch.setattr(request_worker, "_own_input_settlement", lambda *_args: nullcontext())
    status, accepted = _call(portal, {
        "goal": "请检查本人工作区", "workspace": {"cwd": str(_workspace(accounts, "alice"))},
    })
    assert status == 202, accepted
    request_id = accepted["request_id"]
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
    ("group", "GATEWAY_WORKSPACE_INVALID"),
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
    elif scenario == "group":
        options["extra_headers"] = {"X-Channel-Chat-Type": "group"}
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
    status, result = _call(portal, params, **options)
    assert status in {400, 403} and result["error_code"] == code, result
    if scenario != "missing_credential":
        assert result["effect_outcome"] == "not_started"
    if scenario == "disabled":
        assert status == 403 and result["error"]["retryable"] is False
        receipt = ToolResult(
            call_id="synthetic", tool_name="admin_controls", status="failed",
            error_code=result["error_code"], effect_outcome=result["effect_outcome"],
        ).to_dict()
        assert receipt["error_category"] == "permission"
        assert receipt["recommended_action"] == "report_blocker"
        assert receipt["retryable"] is False
        assert "管理员" in receipt["recovery_hint"]
    assert not kept_paths(server.paths.inbox, "*.json")
    assert not kept_paths(server.paths.root / "input_receipts", "*.json")





@pytest.mark.parametrize("key", [None, "ordinary-id"])
def test_ordinary_message_uses_personal_workspace_without_caller_scope(portal, key):
    server, _, accounts, _ = portal
    status, result = _call(portal, {"goal": "普通对话", "host_managed_business_ingress.v1": {"user_id": "bob"}}, key=key)
    assert status == 202, result
    row = read_json_file(server.paths.inbox / (result["request_id"] + ".json"))
    assert row["owner_id"] == "local/alice" and row["source"] == "business:sessions.submit"
    assert row["metadata"]["channel"] == "local" and row["metadata"]["ingress_source"] == "http:local"
    assert row["gateway_workspace_receipt"]["workspace_path"] == str(accounts.owner_home("alice").home_dir / "workspace")


def test_late_disable_reports_thread_metadata_without_queuing(portal, monkeypatch):
    from agent_py_agent.agent.gateway_parts import managed_portal

    server, _, accounts, lifecycle = portal
    cwd = _workspace(accounts, "alice")
    bind = managed_portal._bound_thread
    written = []

    def disable_after_binding(*args, **kwargs):
        thread_id, workspace, created = bind(*args, **kwargs)
        assert created
        written.append(thread_id)
        # 确定性交错：模拟存储端在二次校验前已发表停用，不嵌套获取同一账号锁。
        record = accounts.read_record("alice")
        record["user"].update(status="disabled", revision=2)
        accounts.save("alice", record)
        return thread_id, workspace, created

    monkeypatch.setattr(managed_portal, "_bound_thread", disable_after_binding)
    status, response = _call(portal, {
        "goal": "项目目录摘要", "workspace": {"cwd": str(cwd), "roots": [str(cwd)]},
    })
    assert status == 403 and response["error"]["code"] == "USER_DISABLED", response
    assert response["effect_outcome"] == "committed" and written
    assert not kept_paths(server.paths.inbox, "*.json")
    assert not kept_paths(server.paths.root / "input_receipts", "*.json")


def test_reuses_exact_managed_owner_when_shared_capacity_is_full(portal):
    from agent_py_agent.agent.gateway_parts import request_worker
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    server, base, accounts, _ = portal
    base.config.owner_agent_pool_max_agents = 1

    def submit(user, key):
        path = _workspace(accounts, user)
        status, result = _call(portal, {
            "goal": "项目摘要", "workspace": {"cwd": str(path), "roots": [str(path)]},
        }, user=user, conversation=f"managed-{user}", key=key)
        assert status == 202, result
        return read_json_file(server.paths.inbox / f"{result['request_id']}.json")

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


# 函数用途: 仅替换模型传输，沿用真实受理、认领、控制与回执结算。
def _scripted_provider(base, monkeypatch):
    from uuid import uuid4

    from agent_py_agent.agent.backends import http
    from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
    from agent_py_agent.tests.test_session_task_real_chain import ScriptedWire

    base.config.stream_enabled = False
    profile = str(uuid4())
    execute_model_profile_operation(base, "add", {"profile_id": profile, "profile": {
        "model_backend": "openai_compatible", "model_name": "managed-receipt-stub",
        "api_base": "http://127.0.0.1:9/v1", "api_key": token_hex(20),
    }})
    execute_model_profile_operation(base, "set_initial", {"profile_id": profile})
    wire = ScriptedWire()
    monkeypatch.setattr(http, "post_json", wire)
    return wire


# 函数用途: 走真实受理→认领→处理→对账链，把一条本人门户输入推进到终态未知并返回其原请求编号与参数。
def _terminal_unknown_submission(portal, monkeypatch):  # noqa: F811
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

    server, base, accounts, _lifecycle = portal
    ensure_gateway_folders(server.paths)
    _scripted_provider(base, monkeypatch)
    params = {"goal": "请检查本人工作区", "workspace": {"cwd": str(_workspace(accounts, "alice"))}}
    status, accepted = _call(portal, params)
    assert status == 202, accepted
    request_id = accepted["request_id"]
    claim = claim_request(server.paths, server.paths.inbox / f"{request_id}.json")
    assert claim is not None
    assert _process_claimed_gateway_request_path(base, server.paths, claim.path, claim.lease_owner, claim=claim)
    summary = reconcile_gateway_input_receipts(server.paths, base)
    raise_if_input_reconcile_unsettled(summary)
    receipt = read_gateway_input_receipt(server.paths, request_id, snapshot_only=True)
    assert receipt.state == "terminal_unknown", receipt
    return request_id, params, receipt


def test_terminal_replay_reports_original_request_identity_without_replay(portal, monkeypatch):  # noqa: F811
    server = portal[0]
    request_id, params, receipt = _terminal_unknown_submission(portal, monkeypatch)
    for _ in range(2):
        status, replay = _call(portal, params)
        assert status == 202 and replay["request_id"] == request_id
        assert replay["input_state"] == "terminal_unknown" and replay["delivery_status"] == "unknown"
        assert read_gateway_input_receipt(server.paths, request_id, snapshot_only=True) == receipt
        assert not kept_exists(server.paths.inbox / f"{request_id}.json")


def test_terminal_replay_with_changed_input_still_conflicts(portal, monkeypatch):  # noqa: F811
    server = portal[0]
    request_id, params, receipt = _terminal_unknown_submission(portal, monkeypatch)
    status, conflict = _call(portal, {**params, "goal": "另一条输入"})
    assert status == 409 and conflict["error_code"] == "IDEMPOTENCY_CONFLICT", conflict
    assert read_gateway_input_receipt(server.paths, request_id, snapshot_only=True) == receipt


def test_other_user_with_same_key_gets_independent_acceptance(portal, monkeypatch):  # noqa: F811
    request_id, _params, _receipt = _terminal_unknown_submission(portal, monkeypatch)
    accounts = portal[2]
    status, accepted = _call(portal,
                             {"goal": "请检查本人工作区", "workspace": {"cwd": str(_workspace(accounts, "bob"))}},
                             user="bob", conversation="portal-bob")
    assert status == 202 and accepted["request_id"] != request_id, accepted


def test_personal_queue_remains_readable_by_previous_ingress(portal):
    server, _base, accounts, _ = portal
    code, first = _call(portal, {"goal": "普通对话"}, key="legacy-queue")
    assert code == 202, first
    row = read_json_file(server.paths.inbox / (first["request_id"] + ".json"))
    assert row["owner_id"] == accounts.owner_home("alice").owner_id
    assert row["source"] == "business:sessions.submit" and row["metadata"]["ingress_source"] == "http:local"
    assert row["metadata"]["channel"] == "local"


@pytest.mark.parametrize("route", ["/ask", "/control", "/client/turn-stop"])
def test_personal_controls_switch_thread_and_preserve_ordinary_entry(portal, route):
    from agent_py_agent.agent.gateway_parts.control_operation_service import (
        read_gateway_control_operation,
    )

    server, base, _, _ = portal
    command_key = "command" if route == "/control" else "goal"
    code, first = _call(portal, {"goal": "第一轮"}, key="first")
    assert code == 202, first
    row = read_json_file(server.paths.inbox / (first["request_id"] + ".json"))
    old_thread = row["conversation"]["thread_id"]
    stop = ({"thread_id": old_thread, "message_id": "stop"} if route == "/client/turn-stop" else
            {command_key: "/stop"})
    code, stopped = _call(portal, stop, route=route, key="stop")
    assert code in {200, 202} and stopped["kind"] == "stop" and stopped["ok"], stopped
    receipt = read_gateway_control_operation(server.paths, stopped["operation_id"])
    assert (receipt.owner_provider, receipt.owner_kind, receipt.owner_id) == ("local", "user", "alice")
    assert not receipt.all_user_access and receipt.conversation_id == "portal-alice"
    assert not kept_exists(server.paths.inbox / (first["request_id"] + ".json"))
    route = "/ask" if route == "/client/turn-stop" else route
    code, new = _call(portal, {command_key: "/new"}, route=route, key="new")
    assert code == 200 and new["ok"] and new["details"]["binding_confirmed"], new
    assert _call(portal, {command_key: "/new"}, route=route, key="new") == (code, new)
    assert new["details"]["thread_id"] != old_thread
    code, after = _call(portal, {"goal": "新的一轮"}, key="next")
    assert code == 202, after
    queued = read_json_file(server.paths.inbox / (after["request_id"] + ".json"))
    assert queued["conversation"]["thread_id"] == new["details"]["thread_id"]
    assert queued["owner_id"] == "local/alice"
    assert not base.conversation_store.threads.resolve(channel="local", channel_conversation_id="portal-alice",
                                                      channel_user_id="alice")


@pytest.mark.parametrize("goal", ["/help", "/status", "/fixture-unknown"])
def test_personal_control_read_views_never_enqueue_a_message(portal, goal):
    server, base, _, _ = portal
    code, result = _call(portal, {"goal": goal})
    assert code == 200 and result["kind"] == (goal[1:] if goal != "/fixture-unknown" else "unsupported"), result
    assert result["ok"] is (goal != "/fixture-unknown")
    assert not kept_paths(server.paths.inbox, "*.json")
    assert not base.conversation_store.threads.resolve(channel="local", channel_conversation_id="portal-alice",
                                                     channel_user_id="alice")


def test_personal_close_reaches_own_session_lifecycle(portal, monkeypatch):
    from agent_py_agent.agent.gateway_parts import control_service

    seen = []
    original = control_service.request_memory_curator_for_session

    def observe(agent, *, event):
        seen.append((agent.home_paths.owner_id, event))
        return original(agent, event=event)

    monkeypatch.setattr(control_service, "request_memory_curator_for_session", observe)
    code, result = _call(portal, {"kind": "session_lifecycle", "event": "close"})
    assert code == 202 and result["disposition"] == "memory_curator_request", result
    assert seen == [("local/alice", "close")]
    assert not kept_paths(portal[0].paths.inbox, "*.json")


@pytest.mark.parametrize("stop_after_ack", [False, True], ids=["pending", "consumed"])
@pytest.mark.parametrize("route", ["/ask", "/client/turn-input"])
def test_running_personal_turn_steers_once_then_stops_and_starts_fresh(portal, route, monkeypatch, stop_after_ack):
    from agent_py_agent.agent.agent_core import _tool_loop_service
    from agent_py_agent.agent.backends import http
    from agent_py_agent.agent.gateway_parts.queue_service import (
        claim_request,
        ensure_gateway_folders,
    )
    from agent_py_agent.agent.gateway_parts.request_worker import (
        _process_claimed_gateway_request_path,
    )

    server, base, accounts, _ = portal
    ensure_gateway_folders(server.paths)
    wire = _scripted_provider(base, monkeypatch)
    code, first = _call(portal, {"goal": "第一轮"}, key="running")
    assert code == 202, first
    request_id = first["request_id"]
    claim = claim_request(server.paths, server.paths.inbox / f"{request_id}.json")
    assert claim
    old_thread = read_json_file(claim.path)["conversation"]["thread_id"]
    # 两种停止时机都由真实收件账裁决：未被模型消费的输入不能丢，已消费的绝不能重投。
    replies = {}
    acknowledge = _tool_loop_service.acknowledge_injected_turn_input

    def after_ack(agent, params, **kwargs):
        count = acknowledge(agent, params, **kwargs)
        if count and "join" in replies and "stop" not in replies:
            joined = replies["join"][1]
            receipt = read_gateway_input_receipt(server.paths, joined["request_id"], snapshot_only=True)
            guidance = agent.conversation_store.guidance.receipt(receipt.guidance_dedupe_key)
            if guidance and guidance.status == "consumed":
                replies["stop"] = _call(portal, {"goal": "/stop"}, key="stop")
        return count

    def respond(request):
        response = wire(request)
        if wire.calls and not replies:
            fields = {"goal": "补充说明"}
            if route == "/client/turn-input":
                fields["metadata"] = {"expected_turn_id": request_id}
            replies["join"] = _call(portal, fields, key="join", route=route)
            replies["replay"] = _call(portal, fields, key="join", route=route)
            replies["queued_at_join"] = bool(kept_paths(server.paths.inbox, "*.json"))
            if stop_after_ack:
                # 原工具循环执行一次只读动作，给补充输入一个真实的下一次模型消费机会。
                return wire._reply(request.payload, None, ("list_files", {"path": "."}))
            replies["stop"] = _call(portal, {"goal": "/stop"}, key="stop")
        return response

    if stop_after_ack:
        monkeypatch.setattr(_tool_loop_service, "acknowledge_injected_turn_input", after_ack)
    monkeypatch.setattr(http, "post_json", respond)
    assert _process_claimed_gateway_request_path(base, server.paths, claim.path, claim.lease_owner, claim=claim)
    assert "join" in replies
    code, joined = replies["join"]
    assert code == 202 and joined.get("target_turn_id") == request_id, joined
    assert joined["input_state"] == "active_pending" and replies["replay"] == replies["join"]
    # 停止可让 worker 先于最初的 HTTP 回包退出。只等该回包，不重发请求。
    deadline = time.monotonic() + 8
    while "stop" not in replies and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not replies["queued_at_join"] and "stop" in replies
    status, stopped = replies["stop"]
    assert status in {200, 202} and stopped["kind"] == "stop" and stopped["ok"], stopped
    assert not kept_exists(claim.path)
    terminal = read_json_file(server.paths.done / f"{request_id}.json")
    assert terminal["status"] == "interrupted" and terminal["cancel_requested"]
    input_id = joined["request_id"]
    receipt = read_gateway_input_receipt(server.paths, input_id, snapshot_only=True)
    assert receipt.target_turn_id == request_id
    service = base._managed_owner_pool.peek(accounts.owner_home("alice").identity)
    guidance = service.conversation_store.guidance.receipt(receipt.guidance_dedupe_key)
    assert guidance.status == ("consumed" if stop_after_ack else "rejected")
    pending = server.paths.inbox / f"{input_id}.json"
    if stop_after_ack:
        assert receipt.state == "consumed" and not kept_exists(pending)
    else:
        # 与普通入口一致：中断先到，未消费的原输入只回到同一编号、原线程的队列。
        assert receipt.state == "queued" and kept_paths(server.paths.inbox, "*.json") == [pending]
        assert read_json_file(pending)["conversation"]["thread_id"] == old_thread
    code, switched = _call(portal, {"goal": "/new"}, key="new")
    assert code == 200 and switched["ok"] and switched["details"]["thread_id"] != old_thread, switched
    code, next_turn = _call(portal, {"goal": "独立的一轮"}, key="next")
    assert code == 202 and next_turn["input_state"] == "queued", next_turn
    queued = read_json_file(server.paths.inbox / (next_turn["request_id"] + ".json"))
    assert queued["conversation"]["thread_id"] == switched["details"]["thread_id"]
    assert queued["owner_id"] == accounts.owner_home("alice").owner_id
    assert not next_turn.get("target_turn_id") and queued["request_id"] != input_id
    if not stop_after_ack:
        assert read_json_file(pending)["conversation"]["thread_id"] == old_thread


@pytest.mark.parametrize("case", ["disabled", "maintenance", "revision"])
def test_registered_refusal_explains_next_choice_without_changing_contract(tmp_path, case):
    from types import SimpleNamespace

    from agent_py_agent.agent.gateway_parts.http_handlers import _send_personal_control_error
    from agent_py_agent.agent.plugin_host.errors import HostAPIError
    from agent_py_agent.agent.user_space.local_user_store import LocalUser

    store = LocalUserStore(tmp_path)
    uid = "fixture"
    home = store.owner_home(uid).home_dir
    home.mkdir(parents=True)
    initial = LocalUser(uid, "enabled", 1, "示例", "t0", "t0", 1).to_dict()
    status = "disabled" if case == "disabled" else "enabled"
    record = {"schema": "local-user.v1", "user": {**initial, "status": status, "revision": 2},
              "provision": {"phase": "committed", "operation_id": "fixture-op",
                            "home_identity": store.directory_identity(("owners", "local", uid))},
              "operations": {"fixture-op": initial}}
    store.save(uid, record)
    if case == "maintenance":
        (home / "owner_status.json").write_text('{"status":"disabled"}', encoding="utf-8")

    with pytest.raises(HostAPIError) as refused:
        store.require_enabled(uid, revision=1 if case == "revision" else 2)
    sent = []
    _send_personal_control_error(SimpleNamespace(_send_json=lambda *args: sent.append(args)), refused.value)
    (http_status, response), = sent
    expected = (409, "USER_REVISION_CHANGED") if case == "revision" else (403, "USER_DISABLED")
    assert (http_status, response["error_code"]) == expected
    assert response["ok"] is False and response["effect_outcome"] == "not_started"
    message = response["message"]
    assert response["error"] == {"code": expected[1], "outcome": "not_started",
                                  "message": message, "retryable": False}
    assert expected[1] not in message and "未执行" in message
    if case == "revision":
        assert "变化" in message and "刷新" in message
    else:
        assert "停用" in message and "管理员" in message and "切换" in message
