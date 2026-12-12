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


def _call(portal, params, *, user="alice", conversation="portal-alice", channel="local",
          credential="local", extra_headers=None, key="portal-managed-input-one"):
    server, base, _accounts, _lifecycle = portal
    token = {"local": server._local_client_credential, "deployment": server.auth_middleware.auth_token,
             "none": ""}[credential]
    body = {**params, "conversation_id": conversation}
    if key:
        body["metadata"] = {"message_id": key}
    status, _, raw = native_request((server, base), "POST", "/ask", body, user=user,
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
    assert [path.stem for path in server.paths.inbox.glob("*.json")] == [winner["request_id"]]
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
    assert result["effect_outcome"] == "not_started" and not list(server.paths.inbox.glob("*.json"))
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
    assert not list(server.paths.inbox.glob("*.json")) and not list((server.paths.root / "input_receipts").glob("*.json"))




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
    assert not list(server.paths.inbox.glob("*.json"))
    assert not list((server.paths.root / "input_receipts").glob("*.json"))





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
    assert not list(server.paths.inbox.glob("*.json"))
    assert not list((server.paths.root / "input_receipts").glob("*.json"))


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


# 函数用途: 走真实受理→认领→处理→对账链，把一条本人门户输入推进到终态未知并返回其原请求编号与参数。
def _terminal_unknown_submission(portal, monkeypatch):  # noqa: F811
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
    from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
    from agent_py_agent.tests.test_session_task_real_chain import ScriptedWire

    server, base, accounts, _lifecycle = portal
    ensure_gateway_folders(server.paths)
    base.config.stream_enabled = False
    profile = str(uuid4())
    execute_model_profile_operation(base, "add", {"profile_id": profile, "profile": {
        "model_backend": "openai_compatible", "model_name": "managed-receipt-stub",
        "api_base": "http://127.0.0.1:9/v1", "api_key": "synthetic-model-credential",
    }})
    execute_model_profile_operation(base, "set_initial", {"profile_id": profile})
    monkeypatch.setattr(http, "post_json", ScriptedWire())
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
        assert not (server.paths.inbox / f"{request_id}.json").exists()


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
