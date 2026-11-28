"""通过真实 Gateway HTTP 鉴权、原收件队列和受限 owner factory 验证本人工作区。"""
from __future__ import annotations

import json
from contextlib import ExitStack
from secrets import token_hex

import pytest

from agent_py_agent.agent.gateway_parts.input_delivery_service import read_gateway_input_receipt
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.request_worker import _resolve_request_agent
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
    with ExitStack() as lease:
        managed = _resolve_request_agent(base, pending, lease, managed_paths=server.paths)
        assert managed is not base
        assert managed._managed_owner_generation.user_id == "alice"
        assert managed.home_paths.owner_id == accepted["owner_id"]
        thread = managed.conversation_store.threads.require(accepted["thread_id"])
        assert thread.cwd == accepted["workspace_path"]
        assert not managed.conversation_store.storage.message_path(thread.thread_id).exists()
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


@pytest.mark.parametrize(("scenario", "code"), [
    ("missing_credential", "LOCAL_CREDENTIAL_REQUIRED"),
    ("disabled", "USER_DISABLED"),
    ("web", "GATEWAY_WORKSPACE_INVALID"),
    ("foreign", "GATEWAY_WORKSPACE_INVALID"),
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
    else:
        target = _workspace(accounts, "bob")
        if scenario == "dangling":
            target = cwd / "broken"
            target.symlink_to(cwd / "missing")
        params["workspace"] = {"cwd": str(target), "roots": [str(target)]}
    status, result = _call(portal, "sessions.submit", params, **options)
    assert status in {400, 403} and result["error"]["code"] == code, result
    assert result["effect_outcome"] == "not_started"
    assert not list(server.paths.inbox.glob("*.json"))
    assert not list((server.paths.root / "input_receipts").glob("*.json"))


def test_cold_coordinator_managed_submit_and_session_reads(tmp_path, monkeypatch):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.control_plane import GatewayControlPlane
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.multiprocess_coordinator import coordinator_guard
    from agent_py_agent.agent.gateway_parts.multiprocess_drain_runtime import GatewayDrainRuntime
    from agent_py_agent.agent.gateway_parts.multiprocess_takeover_runtime import (
        prepare_coordinator_takeover,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.settings import AgentConfig

    root = tmp_path / "owner"
    config = AgentConfig(my_agent_home=str(root), business_spaces_enabled=True,
                         gateway_per_user_owner_scoping=False, model_backend="echo")
    # 共享模板和调度索引由原宿主准备，后续真实 C 仅持配置及租约。
    SimpleAgent(config, tmp_path / "startup-workspace")
    accounts = LocalUserStore(root)
    lifecycle = LocalUserLifecycle(accounts)
    for user in ("alice", "bob"):
        lifecycle.create(user, idempotency_key="coordinator-managed-create-" + user)
    cwd = _workspace(accounts, "alice")
    paths = gateway_paths_from_root(tmp_path / "gateway")

    def forbidden(*args, **kwargs):
        pytest.fail("Coordinator 未经受限 worker 不得创建业务 Agent")

    actual_agent_constructor = SimpleAgent.__init__
    monkeypatch.setattr(SimpleAgent, "__init__", forbidden)
    with coordinator_guard(paths.root, 2):
        controller = prepare_coordinator_takeover(paths, 2, "managed-workspace-C")
        control = GatewayControlPlane(config, root, paths, 2, controller.c_run_id, agent_root=tmp_path)
        runtime = GatewayDrainRuntime(control)
        server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(control_plane=control, drain_runtime=runtime))
        server.start()
        try:
            portal = server, None, accounts, lifecycle
            params = {"goal": "项目目录摘要", "workspace": {"cwd": str(cwd), "roots": [str(cwd)]}}
            status, result = _call(portal, "sessions.submit", params)
            assert status == 202, result
            data = result["data"]
            receipt = read_gateway_input_receipt(paths, data["request_id"], snapshot_only=True)
            assert receipt.state == "queued"
            assert receipt.prepared_request["metadata"]["gateway_admin_binding_version"]
            assert receipt.prepared_request["conversation"]["thread_id"] == data["thread_id"]
            assert read_json_file(paths.inbox / f"{data['request_id']}.json") == receipt.prepared_request
            status, listed = _call(portal, "sessions.list", {"include_inflight": False})
            assert status == 200 and listed["data"]["owner_id"] == data["owner_id"], listed
            assert [row["thread_id"] for row in listed["data"]["items"]] == [data["thread_id"]]
            status, space = _call(portal, "sessions.space.get")
            assert status == 200 and space["data"]["space_id"] is None, space
            status, other = _call(portal, "sessions.list", {"include_inflight": False}, user="bob")
            assert status == 200 and other["data"]["items"] == [], other
            status, waiting = _call(portal, "spaces.list")
            assert status == 503 and waiting["error_code"] == "COORDINATOR_BUSINESS_NOT_READY"
            status, waiting = _call(portal, "sessions.list", user="unregistered")
            assert status == 503 and waiting["error_code"] == "COORDINATOR_BUSINESS_NOT_READY"
            assert server.agent is None
        finally:
            server.stop()
        monkeypatch.setattr(SimpleAgent, "__init__", actual_agent_constructor)
        _claim_with_restricted_worker(control, runtime, receipt, monkeypatch)


def _claim_with_restricted_worker(control, runtime, receipt, monkeypatch):
    from os import getpid
    from types import SimpleNamespace

    from agent_py_agent.agent.common.managed_owner_generation import (
        current_managed_owner_generation,
        require_agent_managed_owner_generation,
    )
    from agent_py_agent.agent.gateway_parts import multiprocess_mode, request_worker
    from agent_py_agent.agent.gateway_parts.multiprocess_admission import (
        _read_reservation,
        coordinator_admission_gate,
        reservation_file,
        session_scope_for_request,
    )
    from agent_py_agent.agent.gateway_parts.multiprocess_bootstrap import freeze_worker_bootstrap
    from agent_py_agent.agent.gateway_parts.multiprocess_dispatch_claim import (
        ClaimCandidate,
        freeze_claim_snapshot,
    )
    from agent_py_agent.agent.gateway_parts.multiprocess_execution import execute_worker_claim
    from agent_py_agent.agent.gateway_parts.multiprocess_native_materialize import (
        materialize_coordinator_owner_home,
    )
    from agent_py_agent.agent.gateway_parts.multiprocess_route import WorkerPartition
    from agent_py_agent.agent.gateway_parts.multiprocess_worker_agent import create_worker_pool
    from agent_py_agent.agent.gateway_parts.queue_service import (
        claim_request,
        ensure_gateway_folders,
    )
    from agent_py_agent.agent.gateway_parts.request_context import revalidated_request_workspace
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    paths = control.paths
    ensure_gateway_folders(paths)
    owner = OwnerIdentity.local_user("alice")
    gate = coordinator_admission_gate(control, paths, SimpleNamespace(coordinator_worker_count=2))
    runtime.retain_admission(gate)
    pending = paths.inbox / f"{receipt.request_id}.json"
    decision = gate.admit(pending, (owner, session_scope_for_request(receipt.prepared_request)),
                          request_worker.AdmissionLimits(8, 8))
    assert decision["status"] == "admitted", decision
    # 真机 W 先借原 native client 请求 C 物化；本组件验证直接调用同一宿主物化叶。
    materialize_coordinator_owner_home(control.home_root, owner)
    stamped = read_json_file(pending)
    launch = multiprocess_mode.WorkerLaunch(
        WorkerPartition(stamped["route"]["worker"], 2, control.c_run_id),
        paths.root, control.home_root, getpid(), "managed-workspace-test-W",
        workspace_roots=(control.agent_root,),
    )
    monkeypatch.setattr(multiprocess_mode, "_WORKER_PARTITION", launch.partition)
    frozen = freeze_worker_bootstrap(launch)
    reservation = _read_reservation(reservation_file(paths, receipt.request_id))
    snapshot = freeze_claim_snapshot(frozen, ClaimCandidate(pending, stamped, reservation))
    claim = claim_request(paths, pending, worker_snapshot=snapshot)
    pool = create_worker_pool(frozen, control.config, control.agent_root)
    checked = []

    def observe_execution(agent, worker_paths, processing, worker_id, *, claim):
        generation = require_agent_managed_owner_generation(agent, "managed_portal_test")
        assert current_managed_owner_generation() is generation
        assert generation.user_id == "alice"
        assert agent.home_paths.owner_id == receipt.prepared_request["owner_id"]
        assert worker_paths.root == paths.root and processing == claim.path
        payload = read_json_file(processing)
        workspace = revalidated_request_workspace(agent, payload)
        assert workspace["workspace_path"] == receipt.prepared_request["workspace"]["cwd"]
        assert workspace["workspace_roots"] == receipt.prepared_request["workspace"]["roots"]
        checked.append(agent)
        return True

    # 观察真实认领与受限租用之后的首个调用，避免测试在模型端点产生网络或费用。
    monkeypatch.setattr(request_worker, "_process_claimed_gateway_request_path", observe_execution)
    try:
        assert execute_worker_claim(snapshot, claim, pool) is True
        assert len(checked) == 1 and current_managed_owner_generation() is None
    finally:
        pool.managed_owner_pool.release_idle(0)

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


def test_count0_reuses_exact_managed_owner_when_shared_capacity_is_full(portal):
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
