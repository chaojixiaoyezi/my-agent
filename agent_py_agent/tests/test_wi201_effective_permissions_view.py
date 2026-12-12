# LLM: 用临时 owner、真实 self_map 工具与真实 Gateway HTTP 认证往返验证同一份只读权限快照，不访问网络或真实用户目录。
# 模块用途: 回归 #201 本人有效权限视图：两个读口一致、实时生效、仅本人只读、失败关闭与最小披露。
"""self_map(section="permissions") 与 GET /client/my-permissions 共用同一快照构建器。"""
from __future__ import annotations

import http.client
import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.models import ToolInvocationContext
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.agent.user_space.owner_policy import OwnerServiceStore as V13Store
from agent_py_agent.agent.user_space.owner_resolver import ensure_owner_home, home_paths_with_owner
from agent_py_agent.tests._tool_runtime_harness import execute_registry_test_call

_ROUTE = "/client/my-permissions"
_CANARY = "WI201-PRIVATE-CANARY-NEVER-RETURN"
_PRIVATE_HOST = "10.20.30.40"
# 权限分块中实时有效权限条目的公开编号（模型经 item 参数读取）。
EFFECTIVE_PERMISSIONS_ITEM_ID = "snapshot:effective_permissions"


class _ResidentPool:
    """只替换 owner 池的常驻查询接缝：返回测试已构造的真实 owner Agent，不构造新实例。"""

    def __init__(self):
        self.agents = {}

    def peek(self, owner):
        return self.agents.get((owner.provider, owner.owner_kind, owner.owner_id))


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "home"
    monkeypatch.setenv("MY_AGENT_HOME", str(root))
    monkeypatch.setenv("HOME", str(tmp_path / "os-home"))
    base_config = AgentConfig(model_backend="echo", my_agent_home=str(root), allowed_private_hosts=[_PRIVATE_HOST],
                              api_key=_CANARY, mcp_servers={"canary": {"command": "/nonexistent/" + _CANARY,
                                                                       "env": {"TOKEN": _CANARY}}})
    base = SimpleNamespace(config=base_config, home_paths=home_paths_with_owner(home_paths(root), ensure_owner_home(root)),
                           _owner_pool=_ResidentPool(), _managed_owner_pool=_ResidentPool())
    server = GatewayHTTPServer(0, gateway_paths_from_root(root / "gateway"), params=GatewayHTTPServerParams(agent=base))
    server.start()
    agents = []

    def agent(provider, kind, owner_id, *, resident=True, **overrides):
        config = AgentConfig(model_backend="echo", my_agent_home=str(root), my_agent_owner_provider=provider,
                             my_agent_owner_kind=kind, my_agent_owner_id=owner_id, execution_mode="local_unmanaged",
                             allowed_private_hosts=[_PRIVATE_HOST], api_key=_CANARY, **overrides)
        made = SimpleAgent(config, tmp_path / ("workspace-" + owner_id.replace("/", "-")))
        agents.append(made)
        if resident:
            pool = base._managed_owner_pool if provider == "local" and kind == "user" else base._owner_pool
            pool.agents[(provider, kind, owner_id.split("/")[-1])] = made
        return made

    def request(method, path=_ROUTE, *, user, channel, body=None):
        connection = http.client.HTTPConnection("127.0.0.1", server.server.server_address[1], timeout=20)
        headers = {"X-Gateway-Token": server._local_client_credential, "X-User-Id": user, "X-Channel": channel}
        payload = None if body is None else json.dumps(body).encode()
        if payload is not None:
            headers["Content-Type"] = "application/json"
        try:
            connection.request(method, path, body=payload, headers=headers)
            response = connection.getresponse()
            raw = response.read()
        finally:
            connection.close()
        assert _CANARY.encode() not in raw
        return response.status, json.loads(raw)

    lifecycle = LocalUserLifecycle(LocalUserStore(root))
    try:
        yield SimpleNamespace(root=root, base=base, agent=agent, request=request, lifecycle=lifecycle)
    finally:
        server.stop()
        for made in agents:
            close = getattr(made, "close", None)
            if callable(close):
                close()


def _chat(agent):
    result = execute_registry_test_call(agent.tools, "self_map",
                                        {"section": "permissions", "item": EFFECTIVE_PERMISSIONS_ITEM_ID})
    assert result.ok, result.output
    assert _CANARY not in result.output
    return json.loads(result.output)["item"]["snapshot"]


def _route(env, user, channel):
    status, body = env.request("GET", user=user, channel=channel)
    assert status == 200, body
    assert body["ok"] is True and body["read_only"] is True
    return body["snapshot"]


def _serve_as_base(env, main):
    # 生产中 Gateway 基础 Agent 就是本机 local/main 实例：工具表、配置与构造时冻结的 owner 策略同源。
    env.base.tools, env.base.config, env.base.owner_policy = main.tools, main.config, main.owner_policy


def _admin_views(env, main):
    _serve_as_base(env, main)
    chat, route = _chat(main), _route(env, "local-agent", "local")
    assert chat == route and route["identity"]["role"] == "admin"
    return route


def _write_json(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")


def _w2_rules(home, collection, rows):
    store = V13Store.read_only(home.owner_home_dir)
    records = {row.get("rule_id") or row["task_id"]: {**row, "owner_id": store.owner_id} for row in rows}
    path = home.owner_home_dir / "data" / "business_v13" / (collection + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    revision = json.loads(path.read_text())["revision"] + 1 if path.exists() else 1
    _write_json(path, {"schema_version": "business-v13.v1", "owner_id": store.owner_id, "collection": collection,
                       "revision": revision, "records": records, "receipts": {}})


def test_regular_feishu_owner_gets_identical_complete_snapshot_from_chat_and_route(env):
    agent = env.agent("feishu", "user", "ou-alpha")
    chat, route = _chat(agent), _route(env, "ou-alpha", "feishu")
    assert chat == route
    assert route["schema_version"] == "effective-permissions.v1" and route["unavailable_sections"] == []
    assert route["identity"] == {"state": "known", "owner_id": "providers/feishu/users/ou-alpha", "provider": "feishu",
                                 "owner_kind": "user", "role": "user", "groups": [],
                                 "audit_group": {"member": False, "source": "owner_kind"}}
    assert route["network"]["enabled"] is True and route["network"]["effective_mode"] == "open"
    assert set(route["network"]["egress"]) == {"mode", "allow", "deny", "denied_ports", "source"}
    assert route["private_hosts"]["applies_to_owner"] is True and route["private_hosts"]["entries"] == [_PRIVATE_HOST]
    assert "169.254.0.0/16" in route["baseline_denials"]["blocked_networks"]
    assert route["filesystem"]["scope"] == "owner_home" and route["filesystem"]["owner_home_path"] is None
    assert route["filesystem"]["owner_wall"] is True and route["filesystem"]["access_mode"] == "workspace-write"
    assert route["filesystem"]["owner_policy_source"] == "resident_agent"
    assert route["tools"]["disabled_tools"] == [] and route["approval"]["state"] == "known"
    assert route["policy_rules"]["scope_policy"]["domain_allow"] == []
    assert route["capabilities"]["state"] == "known" and "self_map" in route["capabilities"]["ready_tools"]
    # 默认页仍先展示原条目；快照条目按编号排在 policy:* 之后，不挤掉原第一页。
    page = json.loads(execute_registry_test_call(agent.tools, "self_map", {"section": "permissions"}).output)
    assert [row["id"] for row in page["items"]][:3] == ["current", "frozen_write_boundary", "persona"]


def test_local_owner_and_audit_group_account_snapshots_match_on_both_surfaces(env):
    env.lifecycle.create("alice", idempotency_key="wi201-create-alice")
    env.lifecycle.create("auditor", idempotency_key="wi201-create-auditor", in_audit_group=True)
    for user, member in (("alice", False), ("auditor", True)):
        chat, route = _chat(env.agent("local", "user", user)), _route(env, user, "local")
        assert chat == route
        identity = route["identity"]
        assert identity["owner_id"] == "local/" + user and identity["role"] == "user"
        assert identity["groups"] == (["audit_group"] if member else []) and identity["audit_group"]["member"] is member
        assert route["network"]["state"] == "known" and route["unavailable_sections"] == []
    admin = _admin_views(env, env.agent("local", "main", "local/main", resident=False))
    assert admin["filesystem"]["owner_home_path"] and admin["filesystem"]["owner_wall"] is True


def test_policy_edits_show_on_the_next_call_of_both_surfaces(env):
    agent = env.agent("feishu", "user", "ou-live")
    home = agent.home_paths
    permissions = json.loads(home.owner_permissions_json.read_text())
    permissions["network"]["egress"] = {"mode": "allowlist", "allow": ["api.example.com:443"], "denied_ports": [25]}
    _write_json(home.owner_permissions_json, permissions)
    tool_policy = json.loads(home.owner_tool_policy_json.read_text())
    tool_policy["disabled_tools"] = ["web_fetch"]
    _write_json(home.owner_tool_policy_json, tool_policy)
    _w2_rules(home, "scope_rules", [
        {"rule_id": "deny-domain", "kind": "domain_deny", "pattern": "blocked.example", "priority": 10, "enabled": True},
        {"rule_id": "deny-path", "kind": "path_deny", "priority": 5, "enabled": True,
         "pattern": str((home.owner_home_dir / "workspace" / "secret").resolve())}])
    _w2_rules(home, "scope_task_scopes", [{"task_id": "task-1", "workspace_subpaths": [],
                                           "network": "none"}])
    chat, route = _chat(agent), _route(env, "ou-live", "feishu")
    assert chat == route
    assert route["network"]["egress"]["mode"] == "allowlist" and route["network"]["egress"]["allow"] == ["api.example.com:443"]
    assert route["network"]["egress"]["denied_ports"] == [25]
    assert route["private_hosts"]["applies_to_owner"] is False and route["private_hosts"]["entries"] is None
    assert route["tools"]["disabled_tools"] == ["web_fetch"]
    scope = route["policy_rules"]["scope_policy"]
    assert scope["domain_deny"] == ["blocked.example"] and scope["path_deny"] == ["owner_home/workspace/secret"]
    assert scope["task_network_modes"] == {"inherit": 0, "none": 1, "allowlist": 0}
    permissions["network"]["enabled"] = False
    _write_json(home.owner_permissions_json, permissions)
    disabled = _route(env, "ou-live", "feishu")
    assert disabled == _chat(agent)
    assert disabled["network"]["enabled"] is False and disabled["network"]["effective_mode"] == "disabled"
    assert {"web_fetch", "web_search"} <= set(disabled["tools"]["network_disabled_tools"])


def test_cross_owner_selectors_and_mutations_are_rejected_without_side_effects(env):
    alpha, beta = env.agent("feishu", "user", "ou-alpha"), env.agent("feishu", "user", "ou-beta")
    document = json.loads(beta.home_paths.owner_permissions_json.read_text())
    document["network"]["egress"] = {"mode": "allowlist", "allow": ["beta-only.example:443"]}
    _write_json(beta.home_paths.owner_permissions_json, document)
    before = {path: path.read_bytes() for path in (alpha.home_paths.owner_permissions_json,
                                                    beta.home_paths.owner_permissions_json)}
    status, body = env.request("GET", _ROUTE + "?owner_id=providers%2Ffeishu%2Fusers%2Fou-beta",
                               user="ou-alpha", channel="feishu")
    assert status == 403 and body["error_code"] == "MY_PERMISSIONS_SELF_ONLY"
    assert body["effect_outcome"] == "not_started" and body["fields"] == ["owner_id"] and "ou-beta" not in json.dumps(body)
    status, body = env.request("POST", user="ou-alpha", channel="feishu",
                               body={"owner_id": "providers/feishu/users/ou-beta", "network": {"enabled": True}})
    assert status == 403 and body["error_code"] == "MY_PERMISSIONS_READ_ONLY" and body["effect_outcome"] == "not_started"
    status, body = env.request("POST", _ROUTE + "?owner_id=providers%2Ffeishu%2Fusers%2Fou-beta", user="ou-alpha",
                               channel="feishu", body={"network": {"enabled": True}})
    assert status == 403 and body["error_code"] == "MY_PERMISSIONS_READ_ONLY" and body["effect_outcome"] == "not_started"
    assert "ou-beta" not in json.dumps(body)
    assert {path: path.read_bytes() for path in before} == before
    own = _route(env, "ou-alpha", "feishu")
    assert own["identity"]["owner_id"] == "providers/feishu/users/ou-alpha"
    assert "beta-only.example" not in json.dumps(own)
    assert _route(env, "ou-beta", "feishu")["network"]["egress"]["allow"] == ["beta-only.example:443"]


def test_missing_and_corrupt_policy_files_fail_closed_with_existing_codes(env):
    agent = env.agent("feishu", "user", "ou-broken")
    home = agent.home_paths
    cases = (("missing", None, "OWNER_PERMISSIONS_UNAVAILABLE", "absent"),
             ("corrupt", '{"network":{', "OWNER_PERMISSIONS_INVALID", "invalid"),
             ("bad-egress", json.dumps({"schema_version": "permissions.v1",
                                        "network": {"enabled": True, "egress": {"mode": "everything"}}}),
              "OWNER_PERMISSIONS_INVALID", "invalid"))
    for _name, content, code, state in cases:
        if content is None:
            home.owner_permissions_json.unlink()
        else:
            home.owner_permissions_json.write_text(content, encoding="utf-8")
        snapshot = _route(env, "ou-broken", "feishu")
        assert snapshot == _chat(agent)
        for section in (snapshot["network"], snapshot["filesystem"]["document"]):
            assert section["state"] == "unavailable" and section["error_code"] == code
            assert section["document_state"] == state and section["effect_outcome"] == "not_started"
            assert section["next_action"]
        assert snapshot["filesystem"]["document"]["shell_access_mode"] is None
        # 有效档位仍是运行时同一条链的结果（常驻 Agent 冻结的 owner 策略），不因文档损坏而放宽。
        assert snapshot["filesystem"]["owner_wall"] is True and snapshot["filesystem"]["access_mode"] == "workspace-write"
        assert snapshot["network"]["enabled"] is None and snapshot["network"]["egress"] is None
        assert snapshot["private_hosts"]["applies_to_owner"] is False and snapshot["private_hosts"]["entries"] is None
        assert {"web_fetch", "web_search"} <= set(snapshot["tools"]["network_disabled_tools"])
        assert "network" in snapshot["unavailable_sections"]
    home.owner_tool_policy_json.write_text("{not json", encoding="utf-8")
    _w2_rules(home, "scope_rules", [])
    (home.owner_home_dir / "data" / "business_v13" / "scope_rules.json").write_text("{broken", encoding="utf-8")
    snapshot = _route(env, "ou-broken", "feishu")
    for section in ("tools", "approval", "filesystem"):
        assert snapshot[section]["state"] == "unavailable" and snapshot[section]["error_code"] == "APPROVAL_MODE_UNAVAILABLE"
        assert snapshot[section]["document_state"] == "invalid"
    # 审批状态不可用时文件有效档位失败关闭：owner 墙开启、不给出任何访问档位。
    assert snapshot["filesystem"]["owner_wall"] is True and snapshot["filesystem"]["access_mode"] is None
    assert "disabled_tools" not in snapshot["tools"]
    # 坏审批策略时原执行器在 handler 前就以同一原码拒绝全部工具（含 self_map），聊天口同样失败关闭。
    blocked = execute_registry_test_call(agent.tools, "self_map",
                                         {"section": "permissions", "item": EFFECTIVE_PERMISSIONS_ITEM_ID})
    assert not blocked.ok and "APPROVAL_MODE_UNAVAILABLE" in blocked.output and _CANARY not in blocked.output
    home.owner_tool_policy_json.unlink()
    missing = _route(env, "ou-broken", "feishu")
    assert missing == _chat(agent)
    assert missing["tools"]["document_state"] == "absent" and missing["tools"]["error_code"] == "APPROVAL_MODE_UNAVAILABLE"
    assert missing["filesystem"]["state"] == "unavailable" and missing["filesystem"]["owner_wall"] is True
    rules = missing["policy_rules"]
    assert rules["state"] == "partial" and {"collection": "scope_rules", "error_code": "STORE_UNAVAILABLE"} in rules["errors"]
    assert rules["scope_policy"]["rules_state"] == "unavailable" and rules["scope_policy"]["domain_deny"] is None


def test_secrets_admin_paths_and_cold_owner_state_are_not_disclosed(env):
    agent = env.agent("feishu", "user", "ou-private")
    home = agent.home_paths
    permissions = json.loads(home.owner_permissions_json.read_text())
    permissions["secret_private_key"] = _CANARY
    permissions["filesystem"]["dangerous_paths"] = [str(env.root / "admin-private")]
    _write_json(home.owner_permissions_json, permissions)
    tool_policy = json.loads(home.owner_tool_policy_json.read_text())
    tool_policy["credential_note"] = _CANARY
    _write_json(home.owner_tool_policy_json, tool_policy)
    _w2_rules(home, "scope_rules", [{"rule_id": "note-rule", "kind": "domain_allow", "pattern": "docs.example",
                                     "priority": 1, "enabled": True, "note": _CANARY}])
    snapshot = _chat(agent)
    assert snapshot == _route(env, "ou-private", "feishu")
    rendered = json.dumps(snapshot, ensure_ascii=False)
    assert _CANARY not in rendered and str(env.root) not in rendered
    document = snapshot["filesystem"]["document"]
    assert document["dangerous_path_count"] == 1 and document["dangerous_paths"] is None
    cold = _route(env, "ou-cold", "feishu")
    assert cold["identity"]["owner_id"] == "providers/feishu/users/ou-cold"
    assert cold["capabilities"] == {"state": "not_observed", "reason_code": "OWNER_AGENT_NOT_RESIDENT",
                                    "next_action": cold["capabilities"]["next_action"], "ready_tools": None,
                                    "tool_categories": None, "mcp_servers": None}
    assert "canary" not in json.dumps(cold["capabilities"]) and str(env.root) not in json.dumps(cold)
    # 冷 owner 目录尚未建立：各文档按"不存在"报告（原码不变），文件有效档位失败关闭。
    for section in (cold["network"], cold["tools"], cold["approval"], cold["filesystem"]["document"]):
        assert section["state"] == "unavailable" and section["document_state"] == "absent"
    assert cold["network"]["error_code"] == "OWNER_PERMISSIONS_UNAVAILABLE"
    assert cold["filesystem"]["owner_wall"] is True and cold["filesystem"]["access_mode"] is None
    assert not (env.root / "owners" / "providers" / "feishu" / "users" / "ou-cold").exists()


# 冷的已登记本地普通用户：快照按其受管运行配置构建（不继承宿主 allowed_private_hosts / access_mode / path_access_mode），
#   与常驻时一致；账号登记不可读时不回落成宿主配置。
def test_cold_registered_local_user_uses_its_managed_runtime_config(env):
    import dataclasses

    from agent_py_agent.agent.gateway_parts.managed_owner_runtime import managed_owner_config
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    env.base.config = dataclasses.replace(env.base.config, access_mode="full-access", path_access_mode="full")
    env.lifecycle.create("carol", idempotency_key="wi201-create-carol")
    cold = _route(env, "carol", "local")
    assert cold["private_hosts"]["count"] == 0 and _PRIVATE_HOST not in json.dumps(cold)
    assert cold["filesystem"]["owner_wall"] is True and cold["filesystem"]["access_mode"] == "workspace-write"
    assert cold["filesystem"]["path_access_mode"] == "normal"
    permissions_json = env.lifecycle.store.owner_home("carol").permissions_json
    permissions = json.loads(permissions_json.read_text())
    permissions["network"] = {"enabled": True, "egress": {"mode": "public_only", "allow": []}}
    _write_json(permissions_json, permissions)
    cold = _route(env, "carol", "local")
    assert cold["private_hosts"]["applies_to_owner"] is True and cold["private_hosts"]["entries"] == []
    assert _PRIVATE_HOST not in json.dumps(cold)
    owner = OwnerIdentity.local_user("carol")
    config = dataclasses.replace(managed_owner_config(env.root, owner, env.base.config), model_backend="echo",
                                 execution_mode="local_unmanaged")
    resident = SimpleAgent(config, env.root.parent / "workspace-carol")
    try:
        env.base._managed_owner_pool.agents[("local", "user", "carol")] = resident
        warm = _route(env, "carol", "local")
        assert warm["capabilities"]["state"] != "not_observed"
        # 只有能力分块（常驻才可观测）与 owner 策略来源标注（常驻冻结 / 冷读文件）按设计不同。
        assert warm["filesystem"].pop("owner_policy_source") == "resident_agent"
        cold["filesystem"].pop("owner_policy_source")
        assert {key: value for key, value in warm.items() if key != "capabilities"} == {
            key: value for key, value in cold.items() if key != "capabilities"}
    finally:
        env.base._managed_owner_pool.agents.pop(("local", "user", "carol"), None)
        close = getattr(resident, "close", None)
        if callable(close):
            close()
    (env.root / "local_users" / "carol.json").write_text("{", encoding="utf-8")
    status, body = env.request("GET", user="carol", channel="local")
    assert status != 200 or _PRIVATE_HOST not in json.dumps(body), body
    assert status in {403, 503}, body


def test_child_caller_sees_only_the_frozen_boundary_item(env):
    agent = env.agent("feishu", "user", "ou-parent")
    agent._current_run_params = RunParams(task_attributes={"parent_run_id": "run-parent-201"})
    result = agent.tools.tools["self_map"].execute_scoped(
        {"section": "permissions", "item": EFFECTIVE_PERMISSIONS_ITEM_ID},
        ToolInvocationContext(agent.tools.runtime_snapshot()))
    assert result.ok, result.output
    item = json.loads(result.output)["item"]
    assert item["state"] == "withheld" and item["snapshot"] is None
    assert item["reason_code"] == "EFFECTIVE_PERMISSIONS_FROZEN_BOUNDARY"
    assert item["operation_entry"] == {"tool": "self_map", "arguments": {"section": "permissions", "item": "current"}}


def test_filesystem_tier_follows_the_runtime_scope_and_access_chain(env):
    def effective(view):
        return {key: view["filesystem"][key] for key in ("scope", "owner_wall", "access_mode", "path_access_mode")}

    host_full = {"scope": "host_full_access", "owner_wall": False, "access_mode": "full-access", "path_access_mode": "full"}
    main = env.agent("local", "main", "local/main", resident=False)
    tool_policy = main.home_paths.owner_tool_policy_json
    legacy = json.loads(tool_policy.read_text())
    assert "permission_mode" not in legacy
    # 本机管理员显式 Full Access，部署 workspace-write：解除 owner 墙，访问档位同为 full-access（不再自相矛盾）。
    _write_json(tool_policy, {**legacy, "permission_mode": "full-access"})
    view = _admin_views(env, main)
    assert effective(view) == host_full and view["approval"]["mode"] == "full-access"
    # (a) 部署 restricted：即使本机管理员显式 Full Access，运行时仍收为 restricted 并保留 owner 墙。
    view = _admin_views(env, env.agent("local", "main", "local/main", resident=False, access_mode="restricted"))
    assert view["approval"]["mode"] == "full-access"
    assert effective(view) == {"scope": "owner_home", "owner_wall": True, "access_mode": "restricted",
                               "path_access_mode": "normal"}
    user = env.agent("feishu", "user", "ou-restricted", access_mode="restricted")
    assert _chat(user) == _route(env, "ou-restricted", "feishu")
    assert effective(_route(env, "ou-restricted", "feishu"))["access_mode"] == "restricted"
    # (c) 旧本机管理员：tool_policy 未写 permission_mode、部署 full-access，运行时沿原配置解除 owner 墙。
    _write_json(tool_policy, legacy)
    view = _admin_views(env, env.agent("local", "main", "local/main", resident=False, access_mode="full-access"))
    assert view["approval"]["source"] == "deployment" and view["approval"]["mode"] != "full-access"
    assert effective(view) == host_full
    # (b) 普通用户 permissions.json 的 shell 档位收窄：运行时按更严档位，文档层照录原值。
    narrow = env.agent("feishu", "user", "ou-narrow")
    permissions = json.loads(narrow.home_paths.owner_permissions_json.read_text())
    permissions["shell"] = {"access_mode": "restricted"}
    _write_json(narrow.home_paths.owner_permissions_json, permissions)
    narrow = env.agent("feishu", "user", "ou-narrow")  # owner 策略在 Agent 构造时冻结，按生产路径重建后生效。
    chat, route = _chat(narrow), _route(env, "ou-narrow", "feishu")
    assert chat == route and route["filesystem"]["document"]["shell_access_mode"] == "restricted"
    assert effective(route) == {"scope": "owner_home", "owner_wall": True, "access_mode": "restricted",
                                "path_access_mode": "normal"}
