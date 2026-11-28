"""出站管理员入口真实走 Gateway HTTP、G1 和管理员密码校验。"""

from __future__ import annotations

import http.client
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from agent_py_agent.agent.gateway_parts.control_plane import GatewayControlPlane
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.local_client_token import load_local_client_credential
from agent_py_agent.agent.gateway_parts.multiprocess_coordinator import coordinator_guard
from agent_py_agent.agent.gateway_parts.multiprocess_drain_runtime import GatewayDrainRuntime
from agent_py_agent.agent.gateway_parts.multiprocess_takeover_runtime import (
    prepare_coordinator_takeover,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.admin_password import set_admin_password
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_policy import (
    owner_network_scope,
    resolve_effective_owner_policy,
)
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.cli.gateway_process import _build_gateway_auth_middleware

_ROUTE = "/admin/network-policies"
_PASSWORD = "Test-only admin password 094!"
_CANARY = "PRIVATE-MATERIAL-NEVER-RETURN"


@pytest.fixture
def gateway(tmp_path, request):
    root = tmp_path / "isolated"
    main = ensure_owner_home(root)
    other = ensure_owner_home(root, OwnerIdentity.provider_user("example", "fixture"))
    case = getattr(request, "param", 0)
    config = AgentConfig(
        my_agent_home=str(root), auth_enabled=True, gateway_auth_token="fixture-deploy-only",
        gateway_edge_identity_required=case != "deployment", enable_plugins=False, enable_subagents=False,
    )
    main_paths = home_paths_with_owner(home_paths(root), main)
    agent = SimpleNamespace(config=config, home_paths=main_paths)
    set_admin_password(root, _PASSWORD)
    paths = gateway_paths_from_root(root / "gateway")
    control = drain = None
    with ExitStack() as stack:
        if case == 2:
            stack.enter_context(coordinator_guard(paths.root, 2))
            takeover = prepare_coordinator_takeover(paths, 2, "egress-admin-test")
            control = GatewayControlPlane(config, root, paths, 2, takeover.c_run_id)
            drain = GatewayDrainRuntime(control)
            agent = None

        def start():
            middleware = None if case == "no_middleware" else _build_gateway_auth_middleware(config)
            server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(
                agent=agent, control_plane=control, drain_runtime=drain, auth_middleware=middleware,
            ))
            server.start()
            stack.callback(server.stop)
            return server

        server = start()
        port = server.server.server_address[1]
        credential = load_local_client_credential(root)
        defaults = {"X-Gateway-Token": credential, "X-User-Id": "admin", "X-Channel": "cli",
                    "X-My-Agent-Admin-Password": _PASSWORD}

        def request(path, data=None, *, headers=None):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                payload = None if data is None else json.dumps(data)
                wire = dict(defaults if headers is None else headers)
                if payload is not None:
                    wire["Content-Type"] = "application/json"
                connection.request("GET" if payload is None else "POST", path, body=payload, headers=wire)
                response = connection.getresponse()
                raw = response.read()
                assert credential.encode() not in raw
                assert _PASSWORD.encode() not in raw
                assert _CANARY.encode() not in raw
                return response.status, json.loads(raw)
            finally:
                connection.close()

        def restart():
            nonlocal server, port
            assert control is None
            server.stop()
            server = start()
            port = server.server.server_address[1]

        yield SimpleNamespace(root=root, main=main, other=other, request=request, headers=defaults, restart=restart)


def _get(gateway, owner):
    status, body = gateway.request(f"{_ROUTE}/get?owner_id={quote(owner.owner_id, safe='')}")
    assert status == 200
    return body["policy"]


def _update(owner, expected, *, enabled=True, egress=None):
    return {"owner_id": owner.owner_id, "expected_sha256": expected, "enabled": enabled, "egress": egress}


def test_admin_list_get_and_original_policy_diagnostics(gateway):
    document = json.loads(gateway.other.permissions_json.read_text())
    document["secret_private_key"] = _CANARY
    gateway.other.permissions_json.write_text(json.dumps(document), encoding="utf-8")
    status, body = gateway.request(_ROUTE)
    assert status == 200
    policies = {record["owner_id"]: record for record in body["entries"]}
    assert policies["local/main"]["effective_mode"] == "open"
    assert policies[gateway.other.owner_id]["effective_mode"] == "public_only"
    assert "broker" in body["egress"]
    assert _get(gateway, gateway.other)["permissions_sha256"] == policies[gateway.other.owner_id]["permissions_sha256"]
    gateway.other.permissions_json.write_text('{"network":{', encoding="utf-8")
    broken = _get(gateway, gateway.other)
    assert broken["diagnostics"] == [{"error_code": "OWNER_PERMISSIONS_INVALID", "field": "network"}]
    assert broken["effective_mode"] == "disabled"
    assert gateway.request(f"{_ROUTE}/get?owner_id=local%2Funknown")[0] == 404


@pytest.mark.parametrize("variant", ["no_g1", "g1_only", "missing_password", "wrong_password", "ordinary", "group", "subagent", "deployment_edge"])
def test_routes_reject_non_admin_or_unbound_subject(gateway, variant):
    headers = dict(gateway.headers)
    if variant == "no_g1":
        del headers["X-Gateway-Token"]
    elif variant == "g1_only":
        del headers["X-User-Id"]
        del headers["X-Channel"]
    elif variant == "missing_password":
        del headers["X-My-Agent-Admin-Password"]
    elif variant == "wrong_password":
        headers["X-My-Agent-Admin-Password"] = "wrong-fixture-password"
    elif variant == "ordinary":
        headers["X-User-Id"] = "ordinary-web-user"
    elif variant == "group":
        headers.update({"X-Channel": "feishu", "X-Channel-Chat-Type": "group", "X-Channel-Chat-Id": "fixture-group"})
    elif variant == "subagent":
        headers["X-Channel"] = "subagent"
    else:
        headers["X-Gateway-Token"] = "fixture-deploy-only"
    before = gateway.main.permissions_json.read_bytes()
    for route, data in ((_ROUTE, None), (f"{_ROUTE}/get?owner_id=local%2Fmain", None),
                        (f"{_ROUTE}/audit", None), (f"{_ROUTE}/update", {"forbidden": True})):
        assert gateway.request(route, data, headers=headers)[0] == 403
    assert gateway.main.permissions_json.read_bytes() == before


def test_cas_hot_scope_noop_and_audit_exactly_once(gateway):
    owner = gateway.other
    paths = home_paths_with_owner(home_paths(gateway.root), owner)
    live = SimpleNamespace(home_paths=paths, owner_policy=resolve_effective_owner_policy(paths))
    frozen = SimpleNamespace(home_paths=paths, owner_policy=resolve_effective_owner_policy(paths, parent_policy=live.owner_policy))
    digest = _get(gateway, owner)["permissions_sha256"]
    request = _update(owner, digest, egress={"mode": "open"})
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: gateway.request(f"{_ROUTE}/update", request), range(2)))
    assert sorted(status for status, _body in responses) == [200, 409]
    body = next(body for status, body in responses if status == 200)
    new_digest = body["policy"]["permissions_sha256"]
    assert new_digest != digest
    assert owner_network_scope(live)[1].mode == "open"
    assert owner_network_scope(frozen)[1].mode == "public_only"
    status, body = gateway.request(f"{_ROUTE}/update", {**request, "expected_sha256": new_digest})
    assert status == 200 and body["changed"] is False
    status, body = gateway.request(f"{_ROUTE}/audit?owner_id={quote(owner.owner_id, safe='')}&limit=1")
    assert status == 200
    assert len(body["entries"]) == 1 and body["next_cursor"] is None
    event = body["entries"][0]
    assert (event["kind"], event["old_sha256"], event["new_sha256"]) == ("policy_update", digest, new_digest)


@pytest.mark.parametrize("gateway", [0, 2], indirect=True, ids=["count0", "coordinator"])
def test_absent_first_update_and_invalid_policy_do_not_confuse_audit(gateway):
    owner = gateway.other
    owner.permissions_json.unlink()
    assert _get(gateway, owner)["permissions_sha256"] == "absent"
    invalid = _update(owner, "absent", egress={"allow": ["169.254.169.254"]})
    status, error = gateway.request(f"{_ROUTE}/update", invalid)
    assert status == 422 and error["field"] == "egress.allow"
    status, error = gateway.request(f"{_ROUTE}/update", {**invalid, "expected_sha256": "bad"})
    assert status == 422 and error["field"] == "expected_sha256"
    assert not owner.permissions_json.exists()
    status, body = gateway.request(f"{_ROUTE}/update", _update(owner, "absent", enabled=False))
    assert status == 200
    assert body["policy"]["effective_mode"] == "disabled"
    status, error = gateway.request(f"{_ROUTE}/audit?limit=101")
    assert status == 422 and error["field"] == "limit"
    status, audit = gateway.request(f"{_ROUTE}/audit")
    assert status == 200
    assert len(audit["entries"]) == 1
    assert audit["entries"][0]["old_sha256"] == "absent"


@pytest.mark.parametrize("fault", ["before_replace", "after_replace", "before_audit_commit", "after_audit_commit", "unknown"])
def test_failure_receipts_and_durable_audit_recovery(gateway, monkeypatch, fault):
    from agent_py_agent.agent.attempt.egress_audit import EgressAuditStore, EgressAuditUnavailable

    from agent_py_agent.agent.user_space import owner_policy

    owner = gateway.other
    old = _get(gateway, owner)["permissions_sha256"]
    request = _update(owner, old, enabled=False, egress={"mode": "allowlist", "allow": ["fixture.example"]})
    original_write = owner_policy.write_bytes_atomic_beneath
    original_append = EgressAuditStore.append_policy_update

    def failed_write(root, parts, raw):
        if parts[-1] != "permissions.json":
            return original_write(root, parts, raw)
        if fault == "after_replace":
            original_write(root, parts, raw)
        elif fault == "unknown":
            doc = json.loads(raw)
            doc["fixture_unrelated_edit"] = True
            original_write(root, parts, json.dumps(doc).encode())
        raise OSError("fixture replace failure")

    def failed_append(self, **values):
        if fault == "after_audit_commit":
            original_append(self, **values)
        raise EgressAuditUnavailable("fixture audit acknowledgement failure")

    with monkeypatch.context() as patch:
        if fault in {"before_audit_commit", "after_audit_commit"}:
            patch.setattr(EgressAuditStore, "append_policy_update", failed_append)
        else:
            patch.setattr(owner_policy, "write_bytes_atomic_beneath", failed_write)
        status, body = gateway.request(f"{_ROUTE}/update", request)
    assert status == 503
    observed = _get(gateway, owner)["permissions_sha256"]
    if fault == "unknown":
        assert body["effect_outcome"] == "unknown" and observed != old
        assert body["retry"] is False
        gateway.restart()
        status, retry = gateway.request(f"{_ROUTE}/update", request)
        assert status == 503 and retry["error_code"] == "EGRESS_AUDIT_RECOVERY_UNKNOWN"
        assert _get(gateway, owner)["permissions_sha256"] == observed
        assert gateway.request(f"{_ROUTE}/audit")[1]["entries"] == []
        return
    if fault == "before_replace":
        assert body["effect_outcome"] == "not_started" and observed == old
    else:
        assert body["effect_outcome"] == "committed" and observed != old
        assert body["permissions_sha256"] == observed
        assert body["retry"] is True

    gateway.restart()
    if fault != "before_replace":
        altered = {**request, "enabled": True}
        assert gateway.request(f"{_ROUTE}/update", altered)[0] == 409
    status, body = gateway.request(f"{_ROUTE}/update", request)
    assert status == 200, body
    if fault != "before_replace":
        assert body["changed"] is False and body["audit_recovered"] is True
        assert body["policy"]["permissions_sha256"] == observed
    assert gateway.request(f"{_ROUTE}/update", request)[0] == 409
    status, audit = gateway.request(f"{_ROUTE}/audit")
    assert status == 200
    assert len(audit["entries"]) == 1
    event = audit["entries"][0]
    assert event["old_sha256"] == old
    assert event["new_sha256"] == body["policy"]["permissions_sha256"]


def test_reports_registered_missing_and_disabled_owner_without_materializing(gateway, monkeypatch):
    from dataclasses import asdict

    from agent_py_agent.agent.attempt import egress_broker
    from agent_py_agent.agent.user_space.local_user_store import LocalUser, LocalUserStore

    store = LocalUserStore(gateway.root)
    for uid, status in (("reserved-user", "provisioning"), ("closed-user", "disabled")):
        provision = {"operation_id": "fixture", "phase": "reserved"}
        if status == "disabled":
            owner = ensure_owner_home(gateway.root, OwnerIdentity.local_user(uid))
            provision["home_identity"] = store.directory_identity(("owners", "local", uid))
        user = LocalUser(uid, status, 1, uid, "test-time", "test-time", 1, password_hash=_CANARY)
        operations = {}
        if status == "disabled":
            provision["phase"] = "committed"
            operations["fixture"] = {**asdict(user), "status": "enabled"}
        store.save(uid, {"schema": "local-user.v1", "user": asdict(user), "provision": provision, "operations": operations})
    monkeypatch.setitem(egress_broker._LAST_UNAVAILABLE, "reason", "EGRESS_PLATFORM_UNSUPPORTED")
    status, page = gateway.request(_ROUTE + "?limit=3")
    assert status == 200
    assert page["egress"]["last_unavailable"] == "unavailable:EGRESS_PLATFORM_UNSUPPORTED"
    entries = {record["owner_id"]: record for record in page["entries"]}
    assert entries["local/closed-user"]["owner_status"] == "disabled"
    missing = entries["local/reserved-user"]
    assert missing["owner_status"] == "provisioning"
    assert missing["diagnostics"] == [{"error_code": "OWNER_HOME_MISSING", "field": "owner_id"}]
    assert missing["permissions_sha256"] is None
    assert not store.owner_home("reserved-user").home_dir.exists()
    assert page["next_cursor"] is not None
    status, next_page = gateway.request(_ROUTE + "?cursor=" + quote(page["next_cursor"], safe=""))
    assert status == 200
    assert gateway.other.owner_id in {item["owner_id"] for item in next_page["entries"]}


def test_explicit_delegated_read_only_cannot_update(gateway):
    owner = gateway.main
    digest = _get(gateway, owner)["permissions_sha256"]
    request = {**_update(owner, digest, enabled=False), "delegated_scope": {"mode": "read_only"}}
    assert gateway.request(f"{_ROUTE}/update", request)[0] == 403
    assert _get(gateway, owner)["permissions_sha256"] == digest


def test_registered_inventory_pages_incrementally_without_rewalking(gateway, monkeypatch):
    from dataclasses import asdict

    from agent_py_agent.agent.gateway_parts import network_egress_admin
    from agent_py_agent.agent.user_space.local_user_store import LocalUser, LocalUserStore

    store = LocalUserStore(gateway.root)
    expected = {"local/main", gateway.other.owner_id}
    for number in range(network_egress_admin.MAX_EGRESS_ADMIN_PAGE_SIZE + 3):
        uid = f"fixture-{number:03}"
        user = LocalUser(uid, "provisioning", 1, uid, "test-time", "test-time", 1)
        store.save(uid, {"schema": "local-user.v1", "user": asdict(user), "operations": {},
                         "provision": {"operation_id": "fixture", "phase": "reserved"}})
        expected.add(f"local/{uid}")
    observed = []
    scanned = []
    original = network_egress_admin._registered_candidates

    def candidates(root):
        for item in original(root):
            scanned.append(item)
            yield item

    monkeypatch.setattr(network_egress_admin, "_registered_candidates", candidates)
    path = _ROUTE + "?limit=20"
    states = []
    for _ in range(12):
        before = len(scanned)
        status, page = gateway.request(path)
        assert status == 200
        assert len(scanned) - before <= network_egress_admin.MAX_EGRESS_ADMIN_PAGE_SIZE
        states.append(page["coverage"]["state"])
        observed.extend(entry["owner_id"] for entry in page["entries"])
        if page["next_cursor"] is None:
            break
        path = _ROUTE + "?limit=20&cursor=" + quote(page["next_cursor"], safe="")
    assert states[0] == "scanning" and states[-1] == "complete"
    assert len(observed) == len(set(observed)) == len(expected)
    assert set(observed) == expected
    assert len(scanned) == len(expected) - 2


def test_hot_reenable_matches_root_execution_and_panel_but_keeps_the_child_ceiling(gateway):
    from agent_py_agent.agent.agent_core.tool_runtime_ledger import _attach_owner_network_scope
    from agent_py_agent.agent.tooling.self_context import network_self_context

    owner = gateway.other
    digest = _get(gateway, owner)["permissions_sha256"]
    status, body = gateway.request(f"{_ROUTE}/update", _update(owner, digest, enabled=False))
    assert status == 200
    paths = home_paths_with_owner(home_paths(gateway.root), owner)
    root = SimpleNamespace(home_paths=paths, owner_policy=resolve_effective_owner_policy(paths))
    child = SimpleNamespace(home_paths=paths, owner_policy=resolve_effective_owner_policy(paths, parent_policy=root.owner_policy))
    assert network_self_context(root, {})["enabled"] is False
    assert network_self_context(child, {})["enabled"] is False

    digest = body["policy"]["permissions_sha256"]
    assert gateway.request(f"{_ROUTE}/update", _update(owner, digest, enabled=True))[0] == 200
    for agent, expected in [(root, True), (child, False)]:
        boundary = {}
        _attach_owner_network_scope(boundary, agent)
        assert (boundary.get("network_access_mode") != "disabled") is expected
        assert network_self_context(agent, boundary)["enabled"] is expected


@pytest.mark.parametrize("gateway", ["deployment", "no_middleware"], indirect=True)
def test_deployment_transport_keeps_original_edge_ruling_and_requires_proof(gateway, request):
    headers = {**gateway.headers, "X-Gateway-Token": "fixture-deploy-only"}
    status, _ = gateway.request(_ROUTE, headers=headers)
    assert status == (200 if request.node.callspec.params["gateway"] == "deployment" else 403)
    headers.pop("X-My-Agent-Admin-Password")
    assert gateway.request(_ROUTE, headers=headers)[0] == 403
