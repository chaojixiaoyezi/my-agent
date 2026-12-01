# LLM: #203 新 owner 网络默认模板：真实走 Gateway HTTP（G1 + 具名管理员 + 管理员密码）、真实首次建档入口
#   （core._resolve_home_paths / ensure_owner_home）与 LocalUserLifecycle 创建、出站审计账本读取路由；只替换审计存储故障接缝。
# 模块用途: 验证三种模式、无重启切换、既有 owner 不改写、审计组最小权限、本地重建、崩溃恢复钉住、基线保护、审计与越权拒绝。
from __future__ import annotations

import http.client
import json
import os
from contextlib import ExitStack
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.local_client_token import load_local_client_credential
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.admin_password import set_admin_password
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.agent.user_space.owner_policy import resolve_effective_owner_policy
from agent_py_agent.agent.user_space.owner_policy_seed_payloads import default_permissions_payload
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.cli.gateway_process import _build_gateway_auth_middleware

_DEFAULTS = "/admin/network-policies/defaults"
_UPDATE = "/admin/network-policies/defaults/update"
_AUDIT = "/admin/network-policies/audit"
_PASSWORD = "Test-only admin password 203!"
# 改动前写死的两份种子（逐字节意图保持的对照）。
_BASE_EXTERNAL_NETWORK = {"enabled": True}
_BASE_LOCAL_NETWORK = {"enabled": False, "egress": {"mode": "public_only", "allow": []}}
_MODES = {
    "default_open": {"enabled": True},
    "default_closed": {"enabled": False},
    "allowlist": {"enabled": True, "egress": {"mode": "allowlist", "allow": ["api.example.com", "*.corp.example"]}},
}


@pytest.fixture
def gateway(tmp_path):
    root = tmp_path / "isolated"
    main = ensure_owner_home(root)
    config = AgentConfig(my_agent_home=str(root), auth_enabled=True, gateway_auth_token="fixture-deploy-only",
                         gateway_edge_identity_required=True, enable_plugins=False, enable_subagents=False)
    agent = SimpleNamespace(config=config, home_paths=home_paths_with_owner(home_paths(root), main))
    set_admin_password(root, _PASSWORD)
    with ExitStack() as stack:
        server = GatewayHTTPServer(0, gateway_paths_from_root(root / "gateway"), params=GatewayHTTPServerParams(
            agent=agent, auth_middleware=_build_gateway_auth_middleware(config)))
        server.start()
        stack.callback(server.stop)
        port = server.server.server_address[1]
        credential = load_local_client_credential(root)
        headers = {"X-Gateway-Token": credential, "X-User-Id": "admin", "X-Channel": "cli",
                   "X-My-Agent-Admin-Password": _PASSWORD}

        def request(path, data=None, *, wire_headers=None, method=None):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                payload = None if data is None else json.dumps(data)
                wire = dict(headers if wire_headers is None else wire_headers)
                if payload is not None:
                    wire["Content-Type"] = "application/json"
                connection.request(method or ("GET" if payload is None else "POST"), path, body=payload, headers=wire)
                response = connection.getresponse()
                raw = response.read()
                assert credential.encode() not in raw and _PASSWORD.encode() not in raw
                return response.status, json.loads(raw)
            finally:
                connection.close()

        yield SimpleNamespace(root=root, main=main, config=config, request=request, headers=headers)


# 函数用途: 读取当前模板视图并断言成功。
def _view(gateway):
    status, body = gateway.request(_DEFAULTS)
    assert status == 200, body
    return body["defaults"]


# 函数用途: 按当前修订号提交模板修改并断言成功。
def _switch(gateway, **templates):
    status, body = gateway.request(_UPDATE, {"expected_revision": _view(gateway)["revision"], **templates})
    assert status == 200, body
    return body


# 函数用途: 经 Agent 构造同一入口（core._resolve_home_paths）初始化一个新飞书 owner，返回其 permissions.json。
def _new_feishu_owner(gateway, open_id):
    from agent_py_agent.agent.core import _resolve_home_paths

    config = AgentConfig(my_agent_home=str(gateway.root), my_agent_owner_provider="feishu",
                         my_agent_owner_kind="user", my_agent_owner_id=open_id)
    paths = _resolve_home_paths(config)
    return paths.owner_home_dir / "permissions.json", paths


# 函数用途: 以宿主管理员身份创建本地账号，返回其 permissions.json 路径。
def _new_local_user(root, uid, *, in_audit_group=False, key=None):
    lifecycle = LocalUserLifecycle(LocalUserStore(root))
    lifecycle.create(uid, idempotency_key=key or f"create_{uid}_000000001", actor_owner="local/main",
                     in_audit_group=in_audit_group)
    return lifecycle.store.owner_home(uid).permissions_json


# 函数用途: 读取权限文件的 network 块。
def _network(path):
    return json.loads(path.read_text(encoding="utf-8"))["network"]


# 函数用途: 列出出站审计账本中的模板修改条目。
def _defaults_audit(gateway):
    status, body = gateway.request(_AUDIT)
    assert status == 200, body
    return [entry for entry in body["entries"] if entry["kind"] == "defaults_update"]


def test_packaged_template_matches_previous_seeds_byte_for_byte(gateway):
    from agent_py_agent.agent.settings.config import load_config
    from agent_py_agent.agent.settings.config_io import load_simple_yaml
    from agent_py_agent.agent.settings.user_config_capability import packaged_config_path

    raw = load_simple_yaml(packaged_config_path())
    assert json.loads(raw["new_owner_network_template_external"]) == _BASE_EXTERNAL_NETWORK
    assert json.loads(raw["new_owner_network_template_local"]) == _BASE_LOCAL_NETWORK
    loaded = load_config(packaged_config_path())
    assert loaded.new_owner_network_template_external == _BASE_EXTERNAL_NETWORK
    assert loaded.new_owner_network_template_local == _BASE_LOCAL_NETWORK
    assert not [item for item in loaded.config_warnings if "new_owner_network_template" in item]
    view = _view(gateway)
    assert (view["revision"], view["source"], view["last_change"]) == (0, "packaged_default", None)
    feishu, _paths = _new_feishu_owner(gateway, "ou_bytes")
    expected = dict(default_permissions_payload(), network=_BASE_EXTERNAL_NETWORK)
    assert feishu.read_bytes() == (json.dumps(expected, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
    local = _new_local_user(gateway.root, "bytes")
    seed = {"schema_version": "permissions.v1", "filesystem": {"access_mode": "workspace-write"},
            "network": _BASE_LOCAL_NETWORK}
    assert local.read_bytes() == json.dumps(seed, ensure_ascii=False, sort_keys=True).encode()


@pytest.mark.parametrize("mode", sorted(_MODES))
def test_each_mode_applies_to_next_new_feishu_and_local_owner(gateway, mode):
    template = _MODES[mode]
    body = _switch(gateway, external=template, local=template)
    assert body["changed"] is True and body["effect_outcome"] == "committed"
    view = body["defaults"]
    assert view["templates"]["external"]["mode"] == view["templates"]["local"]["mode"] == mode
    feishu, paths = _new_feishu_owner(gateway, f"ou_{mode}")
    local = _new_local_user(gateway.root, mode.replace("_", ""))
    assert _network(feishu) == _network(local) == template
    policy = resolve_effective_owner_policy(paths)
    assert policy.network_enabled is template["enabled"]
    if mode == "allowlist":
        assert policy.network_egress.mode == "allowlist"
        assert policy.network_egress.allow == ("api.example.com", "*.corp.example")


def test_switch_closed_then_open_applies_to_subsequent_feishu_owners_without_restart(gateway):
    _switch(gateway, external=_MODES["default_closed"])
    closed, _ = _new_feishu_owner(gateway, "ou_first")
    assert _network(closed) == {"enabled": False}
    closed_bytes = closed.read_bytes()
    _switch(gateway, external=_MODES["default_open"])
    opened, _ = _new_feishu_owner(gateway, "ou_second")
    assert _network(opened) == {"enabled": True}
    _switch(gateway, external=_MODES["allowlist"])
    listed, _ = _new_feishu_owner(gateway, "ou_third")
    assert _network(listed) == _MODES["allowlist"]
    assert closed.read_bytes() == closed_bytes
    assert _view(gateway)["revision"] == 3


def test_existing_owner_permissions_are_never_rewritten_by_switches(gateway):
    feishu, _ = _new_feishu_owner(gateway, "ou_existing")
    group = ensure_owner_home(gateway.root, OwnerIdentity.provider_group("feishu", "oc_existing")).permissions_json
    regular = _new_local_user(gateway.root, "regular")
    auditor = _new_local_user(gateway.root, "auditor", in_audit_group=True)
    owners = (gateway.main.permissions_json, feishu, group, regular, auditor)
    before = {path: path.read_bytes() for path in owners}
    for mode in ("default_closed", "allowlist", "default_open", "default_closed"):
        _switch(gateway, external=_MODES[mode], local=_MODES[mode])
        _new_feishu_owner(gateway, "ou_existing")
        ensure_owner_home(gateway.root, OwnerIdentity.provider_group("feishu", "oc_existing"))
        ensure_owner_home(gateway.root, OwnerIdentity.local_user("regular"))
        assert {path: path.read_bytes() for path in owners} == before


@pytest.mark.parametrize("mode", sorted(_MODES))
def test_audit_group_accounts_keep_least_privilege_under_every_template(gateway, mode):
    _switch(gateway, external=_MODES[mode], local=_MODES[mode])
    auditor = _new_local_user(gateway.root, "auditor", in_audit_group=True)
    assert _network(auditor) == _BASE_LOCAL_NETWORK
    auditor.unlink()
    ensure_owner_home(gateway.root, OwnerIdentity.local_user("auditor"))
    assert _network(auditor) == _BASE_LOCAL_NETWORK
    assert _view(gateway)["templates"]["audit_group"]["mode"] == "default_closed"


def test_local_permissions_reseed_never_falls_back_to_open_network(gateway):
    regular = _new_local_user(gateway.root, "regular")
    auditor = _new_local_user(gateway.root, "auditor", in_audit_group=True)
    for path, uid in ((regular, "regular"), (auditor, "auditor")):
        path.unlink()
        ensure_owner_home(gateway.root, OwnerIdentity.local_user(uid))
        assert _network(path) == _BASE_LOCAL_NETWORK
    # 普通账号重建跟随当前本地模板；审计组仍固定最小权限。
    _switch(gateway, local=_MODES["allowlist"])
    for path, uid in ((regular, "regular"), (auditor, "auditor")):
        path.unlink()
        ensure_owner_home(gateway.root, OwnerIdentity.local_user(uid))
    assert _network(regular) == _MODES["allowlist"] and _network(auditor) == _BASE_LOCAL_NETWORK
    # 账号未启用或登记损坏时一律按关网重建（本地模板放行也不例外）。
    _switch(gateway, local=_MODES["default_open"])
    lifecycle = LocalUserLifecycle(LocalUserStore(gateway.root))
    lifecycle.disable("regular", idempotency_key="disable_regular_0001")
    regular.unlink()
    ensure_owner_home(gateway.root, OwnerIdentity.local_user("regular"))
    assert _network(regular) == _BASE_LOCAL_NETWORK
    (gateway.root / "local_users" / "auditor.json").write_text("{", encoding="utf-8")
    auditor.unlink()
    ensure_owner_home(gateway.root, OwnerIdentity.local_user("auditor"))
    assert _network(auditor) == _BASE_LOCAL_NETWORK
    assert _network(gateway.main.permissions_json) == _BASE_EXTERNAL_NETWORK


# 无模板文档时，没有账号登记的本地 owner（含 validate_local_user_id 拒绝、但路径段合法的 uid）与 #203 前逐字节相同：开网。
@pytest.mark.parametrize("uid", ["bob", "a"])
def test_unregistered_local_owner_seed_matches_pre_203_default(tmp_path, uid):
    root = tmp_path / "isolated"
    ensure_owner_home(root)
    seeded = ensure_owner_home(root, OwnerIdentity.provider_user("local", uid)).permissions_json
    assert json.loads(seeded.read_text(encoding="utf-8")) == dict(default_permissions_payload(), network={"enabled": True})


# 没有账号登记的本地 owner 跟随 external 模板、不受 local 模板影响；切换前已建的 owner 权限文件不被改写。
def test_unregistered_local_owner_follows_external_template_only(gateway):
    created = []
    for index, (mode, block) in enumerate(_MODES.items()):
        _switch(gateway, external=block)
        path = ensure_owner_home(gateway.root, OwnerIdentity.local_user(f"thin-{index}")).permissions_json
        assert _network(path) == block, mode
        created.append((path, path.read_bytes()))
    _switch(gateway, local=_MODES["default_closed"])
    latest = ensure_owner_home(gateway.root, OwnerIdentity.local_user("thin-local")).permissions_json
    assert _network(latest) == _MODES["allowlist"] == _view(gateway)["templates"]["external"]["network"]
    _switch(gateway, external=_MODES["default_closed"], local=_MODES["default_open"])
    after = ensure_owner_home(gateway.root, OwnerIdentity.local_user("thin-after")).permissions_json
    assert _network(after) == _MODES["default_closed"]
    for path, before in created:
        assert path.read_bytes() == before


# A3：首次写权限种子时注入一次 ENOSPC，最终路径不得留下空/半截文件；故障解除后再初始化即得到完整种子与可读网络策略。
def test_seed_write_failure_leaves_no_partial_permissions_and_retry_succeeds(tmp_path, monkeypatch):
    import errno
    import os as real_os

    from agent_py_agent.agent.user_space import owner_resolver
    from agent_py_agent.agent.user_space.owner_policy import read_owner_network_permissions

    class _FailFirstWrite:
        """只替换 owner_resolver 模块里的 os：首次写入权限种子正文（os.write 或 fdopen 句柄写）抛 ENOSPC，其余原样。"""

        failures = 1

        def __getattr__(self, name):
            return getattr(real_os, name)

        def _maybe_fail(self, data):
            text = bytes(data).decode("utf-8", "replace") if not isinstance(data, str) else data
            if self.failures and '"network"' in text:
                self.failures -= 1
                raise OSError(errno.ENOSPC, "injected ENOSPC")

        def write(self, descriptor, data):
            self._maybe_fail(data)
            return real_os.write(descriptor, data)

        def fdopen(self, descriptor, mode="r", encoding=None):
            inner, outer = real_os.fdopen(descriptor, mode, encoding=encoding), self

            class _Handle:
                def __enter__(self):
                    return self

                def __exit__(self, *exc_info):
                    inner.close()
                    return False

                def write(self, data):
                    outer._maybe_fail(data)
                    return inner.write(data)

            return _Handle()

    root = tmp_path / "isolated"
    ensure_owner_home(root)
    identity = OwnerIdentity.provider_user("feishu", "ou-enospc")
    injected = _FailFirstWrite()
    monkeypatch.setattr(owner_resolver, "os", injected)
    with pytest.raises(OSError):
        ensure_owner_home(root, identity)
    monkeypatch.undo()
    target = resolve_owner_home(root, identity).permissions_json
    assert injected.failures == 0  # 故障确实打在权限种子正文上
    assert not target.exists()
    assert not [path.name for path in target.parent.iterdir() if path.name.endswith(".seed")]
    ensure_owner_home(root, identity)
    assert json.loads(target.read_text(encoding="utf-8")) == dict(default_permissions_payload(), network={"enabled": True})
    snapshot, policy = read_owner_network_permissions(root, "providers/feishu/users/ou-enospc")
    assert snapshot.report.load_error is None and policy is not None


# M1-ADV-6：原子发布在 os.link 之后、删临时名之前被强杀，权限文件留下同 inode 的 .seed 临时名（st_nlink==2），
#   no-follow 读取方拒绝。再次初始化须只删这个临时名恢复单链接、策略可读；外部硬链接不动，仍按原规则拒绝。
def test_interrupted_seed_publish_second_link_is_released_on_next_init(tmp_path):
    from agent_py_agent.agent.user_space.owner_policy import read_owner_network_permissions

    root = tmp_path / "home"
    ensure_owner_home(root)
    identity = OwnerIdentity.provider_user("feishu", "ou-crash-window")
    target = ensure_owner_home(root, identity).permissions_json
    leftover = target.parent / f".{target.name}.k3x9q2.seed"
    os.link(target, leftover)
    assert os.lstat(target).st_nlink == 2
    snapshot, _policy = read_owner_network_permissions(root, "providers/feishu/users/ou-crash-window")
    assert snapshot.report.load_error is not None  # 中断窗口的残留确实让读取失败

    ensure_owner_home(root, identity)
    assert os.lstat(target).st_nlink == 1 and not leftover.exists()
    snapshot, policy = read_owner_network_permissions(root, "providers/feishu/users/ou-crash-window")
    assert snapshot.report.load_error is None and policy is not None

    external = tmp_path / "external-link.json"
    os.link(target, external)
    ensure_owner_home(root, identity)
    assert os.lstat(target).st_nlink == 2 and external.exists()


@pytest.mark.parametrize("crash_after_seed", [True, False])
def test_interrupted_local_provisioning_recovers_after_template_switch_without_rewrite(
        gateway, monkeypatch, crash_after_seed):
    _switch(gateway, local=_MODES["allowlist"])
    lifecycle = LocalUserLifecycle(LocalUserStore(gateway.root))
    key = "create_carol_000000001"
    original_seed = lifecycle.seed_policies

    def interrupted(uid):
        if crash_after_seed:
            original_seed(uid)
        raise HostAPIError("STORE_UNAVAILABLE", 503)

    with monkeypatch.context() as fault:
        fault.setattr(lifecycle, "seed_policies", interrupted)
        with pytest.raises(HostAPIError, match="STORE_UNAVAILABLE"):
            lifecycle.create("carol", idempotency_key=key, actor_owner="local/main")
    assert lifecycle.store.get("carol").status == "provision_failed"
    path = lifecycle.store.owner_home("carol").permissions_json
    written = path.read_bytes() if crash_after_seed else None
    _switch(gateway, local=_MODES["default_open"])
    result = lifecycle.create("carol", idempotency_key=key, actor_owner="local/main")
    assert result.user.status == "enabled"
    assert _network(path) == _MODES["allowlist"]
    if crash_after_seed:
        assert path.read_bytes() == written
    assert _network(_new_local_user(gateway.root, "dave")) == _MODES["default_open"]


@pytest.mark.parametrize("entry", [
    "169.254.169.254", "100.64.0.0/10", "fe80::1", "metadata.google.internal", "*.google.internal",
    "127.0.0.1", "127.0.0.1:8080", "::1", "::ffff:127.0.0.1", "localhost", "*.app.localhost", "app.localhost",
    "0.0.0.0", "::",
])
def test_template_rejects_permanent_baseline_targets(gateway, entry):
    request = {"expected_revision": 0, "external": {"enabled": True, "egress": {"mode": "allowlist",
                                                                                 "allow": ["api.example.com", entry]}}}
    status, body = gateway.request(_UPDATE, request)
    assert status == 422, body
    assert (body["error_code"], body["field"], body["effect_outcome"], body["index"]) == (
        "NEW_OWNER_NETWORK_DEFAULTS_BASELINE_PROTECTED", "external.egress.allow", "not_started", 1)
    assert body["next_action"] and body["retry"] is False
    assert not (gateway.root / "config" / "new_owner_network_defaults.json").exists()
    assert _view(gateway)["revision"] == 0 and _defaults_audit(gateway) == []


def test_template_validation_errors_are_specific_and_side_effect_free(gateway):
    cases = (
        ({"external": {"enabled": True}}, "NEW_OWNER_NETWORK_DEFAULTS_REQUEST_INVALID", "body"),
        ({"expected_revision": 0}, "NEW_OWNER_NETWORK_DEFAULTS_REQUEST_INVALID", "body"),
        ({"expected_revision": "0", "local": {"enabled": False}}, "NEW_OWNER_NETWORK_DEFAULTS_REQUEST_INVALID",
         "expected_revision"),
        ({"expected_revision": 0, "local": {"enabled": "no"}}, "NEW_OWNER_NETWORK_DEFAULTS_REQUEST_INVALID",
         "local.enabled"),
        ({"expected_revision": 0, "local": {"enabled": True, "egress": {"mode": "everything"}}},
         "NEW_OWNER_NETWORK_DEFAULTS_EGRESS_INVALID", "local.egress.mode"),
        ({"expected_revision": 0, "local": {"enabled": True, "egress": {"denied_ports": [70000]}}},
         "NEW_OWNER_NETWORK_DEFAULTS_EGRESS_INVALID", "local.egress.denied_ports"),
    )
    for request, code, field in cases:
        status, body = gateway.request(_UPDATE, request)
        assert (status, body["error_code"], body["field"], body["effect_outcome"]) == (422, code, field, "not_started")
    deny_only = {"enabled": True, "egress": {"mode": "public_only", "deny": ["169.254.169.254", "localhost"]}}
    _switch(gateway, external=deny_only)
    status, body = gateway.request(_UPDATE, {"expected_revision": 0, "external": {"enabled": False}})
    assert status == 409 and body["error_code"] == "NEW_OWNER_NETWORK_DEFAULTS_CONFLICT"
    assert body["current_revision"] == 1 and body["effect_outcome"] == "not_started"
    assert len(_defaults_audit(gateway)) == 1


def test_each_change_writes_exactly_one_audit_entry_in_the_admin_ledger(gateway):
    first = {"expected_revision": 0, "external": _MODES["allowlist"]}
    assert gateway.request(_UPDATE, first)[0] == 200
    status, replay = gateway.request(_UPDATE, first)
    assert status == 200 and replay["replayed"] is True and replay["changed"] is False
    noop = gateway.request(_UPDATE, {"expected_revision": 1, "external": _MODES["allowlist"]})[1]
    assert noop["changed"] is False and noop["effect_outcome"] == "not_started"
    _switch(gateway, local=_MODES["default_open"])
    entries = _defaults_audit(gateway)
    assert [(entry["previous_revision"], entry["revision"]) for entry in entries] == [(1, 2), (0, 1)]
    newest, oldest = entries
    assert oldest["owner_id"] == "local/main" and oldest["actor_owner_id"] == "local/main"
    assert oldest["changed"] == ["external"]
    assert oldest["before"]["external"]["mode"] == "default_open"
    assert oldest["after"]["external"]["mode"] == "allowlist"
    assert newest["changed"] == ["local"] and newest["after"]["local"]["mode"] == "default_open"
    assert "api.example.com" not in json.dumps(entries)
    view = _view(gateway)
    assert view["last_change"]["revision"] == 2 and view["audit"]["kind"] == "defaults_update"


def test_audit_store_failure_reports_side_effect_and_recovers_with_identical_request(gateway, monkeypatch):
    from agent_py_agent.agent.attempt.egress_audit import EgressAuditStore, EgressAuditUnavailable

    def unavailable(self, **values):
        raise EgressAuditUnavailable("fixture audit store unavailable")

    request = {"expected_revision": 0, "external": _MODES["default_closed"]}
    with monkeypatch.context() as fault:
        fault.setattr(EgressAuditStore, "append_defaults_update", unavailable)
        status, body = gateway.request(_UPDATE, request)
        assert status == 503 and body["error_code"] == "NEW_OWNER_NETWORK_DEFAULTS_AUDIT_PENDING"
        assert body["effect_outcome"] == "committed" and body["retry"] is True
        # 已生效：下一个新飞书 owner 立即按新模板关网。
        assert _network(_new_feishu_owner(gateway, "ou_pending")[0]) == {"enabled": False}
        status, body = gateway.request(_UPDATE, {"expected_revision": 1, "external": _MODES["default_open"]})
        assert status == 503 and body["error_code"] == "NEW_OWNER_NETWORK_DEFAULTS_AUDIT_UNAVAILABLE"
        assert body["effect_outcome"] == "not_started"
    assert _view(gateway)["revision"] == 1 and _defaults_audit(gateway) == []
    status, body = gateway.request(_UPDATE, request)
    assert status == 200 and body["replayed"] is True and body["effect_outcome"] == "committed"
    assert [(entry["revision"], entry["after"]["external"]["mode"]) for entry in _defaults_audit(gateway)] == [
        (1, "default_closed")]
    gateway.request(_UPDATE, request)
    assert len(_defaults_audit(gateway)) == 1


@pytest.mark.parametrize("variant", ["no_g1", "missing_password", "wrong_password", "ordinary", "group",
                                     "subagent", "deployment_token", "plugin_token", "plugin_token_as_g1"])
def test_unauthorized_callers_are_rejected_before_any_parameter_is_read(gateway, monkeypatch, variant):
    from agent_py_agent.agent import plugin_host_api
    from agent_py_agent.agent.gateway_parts import network_egress_admin_http

    headers = dict(gateway.headers)
    plugin_token = plugin_host_api.issue_host_api_env(SimpleNamespace(), "fixture.plugin").get(
        plugin_host_api.HOST_API_TOKEN_ENV, "fixture-plugin-token")
    if variant == "no_g1":
        del headers["X-Gateway-Token"]
    elif variant == "missing_password":
        del headers["X-My-Agent-Admin-Password"]
    elif variant == "wrong_password":
        headers["X-My-Agent-Admin-Password"] = "wrong-fixture-password"
    elif variant == "ordinary":
        headers["X-User-Id"] = "ordinary-web-user"
    elif variant == "group":
        headers.update({"X-Channel": "feishu", "X-Channel-Chat-Type": "group", "X-Channel-Chat-Id": "oc_group"})
    elif variant == "subagent":
        headers["X-Channel"] = "subagent"
    elif variant == "deployment_token":
        headers["X-Gateway-Token"] = "fixture-deploy-only"
    elif variant == "plugin_token":
        del headers["X-Gateway-Token"]
        headers["X-Plugin-Host-Token"] = plugin_token
    else:
        headers["X-Gateway-Token"] = plugin_token
    reads = []
    for name in ("_query", "_json_body"):
        original = getattr(network_egress_admin_http, name)
        monkeypatch.setattr(network_egress_admin_http, name,
                            lambda *args, _original=original, _name=name: reads.append(_name) or _original(*args))
    for path, data in ((f"{_DEFAULTS}?unexpected=1", None), (_DEFAULTS, None),
                       (_UPDATE, {"expected_revision": 0, "external": {"enabled": False}})):
        status, body = gateway.request(path, data, wire_headers=headers)
        # G1 前门（缺/错宿主凭据）或管理员门拒绝，均为 403 且未开始。
        assert status == 403 and body["error_code"] in {
            "ADMIN_AUTHORITY_REQUIRED", "LOCAL_CREDENTIAL_REQUIRED", "GATEWAY_EDGE_IDENTITY_FORBIDDEN"}
        assert body.get("effect_outcome", "not_started") == "not_started"
    assert reads == []
    assert not (gateway.root / "config" / "new_owner_network_defaults.json").exists()
    assert _network(_new_feishu_owner(gateway, "ou_after_denied")[0]) == {"enabled": True}


def test_template_keys_are_admin_api_only_for_registry_settings_and_model(gateway, tmp_path):
    from agent_py_agent.agent.runtime_context import (
        restore_current_subagent_context,
        set_current_subagent_context,
    )
    from agent_py_agent.agent.settings.config import load_config
    from agent_py_agent.agent.settings.parameter_changes import (
        ChangeOrigin,
        WritePaths,
        set_parameter,
        user_settings_write_scope,
    )
    from agent_py_agent.agent.settings.parameter_registry import parameter_registry, running_value
    from agent_py_agent.agent.tooling.user_config_tool import UserConfigTool

    key = "new_owner_network_template_external"
    spec = parameter_registry()[key]
    assert (spec.tier, spec.writable, spec.user_editable, spec.effect, spec.safety) == (
        "deployment", False, False, "immediate", "boundary")
    user_yaml = tmp_path / "desktop.yaml"
    user_yaml.write_text(f'{key}: {{"enabled": false}}\n', encoding="utf-8")
    loaded = load_config(user_yaml)
    assert loaded.new_owner_network_template_external == _BASE_EXTERNAL_NETWORK
    assert any(item.startswith(f"{key}:") for item in loaded.config_warnings)
    for scope in (None, user_settings_write_scope):
        with ExitStack() as stack:
            if scope is not None:
                stack.enter_context(scope())
            denied = set_parameter(key, '{"enabled": false}', paths=WritePaths(user_path=user_yaml),
                                   origin=ChangeOrigin("model", "fixture"))
            assert denied["ok"] is False and denied["code"] == "PARAMETER_SOURCE_READ_ONLY"
    _switch(gateway, external=_MODES["allowlist"])
    # 参数中心报告的运行值与种子同源。
    assert running_value(spec, gateway.config) == _MODES["allowlist"]
    assert _network(_new_feishu_owner(gateway, "ou_registry")[0]) == _MODES["allowlist"]
    main_agent = SimpleNamespace(config=gateway.config, home_paths=home_paths_with_owner(home_paths(gateway.root),
                                                                                       gateway.main))
    tool = UserConfigTool(main_agent)
    viewed = json.loads(tool.execute({"action": "view", "key": key}).output)
    assert json.loads(viewed["fact"]["effective"]) == _MODES["allowlist"] and viewed["fact"]["source"] == "admin_document"
    assert json.loads(viewed["fact"]["packaged_default"]) == _BASE_EXTERNAL_NETWORK
    written = tool.execute({"action": "set", "key": key, "value": '{"enabled": false}'})
    assert not written.ok
    feishu = ensure_owner_home(gateway.root, OwnerIdentity.provider_user("feishu", "ou_model"))
    ordinary = SimpleNamespace(config=gateway.config,
                               home_paths=home_paths_with_owner(home_paths(gateway.root), feishu))
    for action in ("view", "set"):
        denied = UserConfigTool(ordinary).execute({"action": action, "key": key, "value": '{"enabled": true}'})
        assert not denied.ok and denied.error_code == "TOOL_PERMISSION_DENIED"
    previous = set_current_subagent_context(main_agent, run_id="fixture-subagent-run", task_attributes={})
    try:
        denied = UserConfigTool(main_agent).execute({"action": "view", "key": key})
        assert not denied.ok and denied.error_code == "TOOL_PERMISSION_DENIED"
    finally:
        restore_current_subagent_context(main_agent, previous)
    assert _view(gateway)["templates"]["external"]["network"] == _MODES["allowlist"]


def test_invalid_admin_document_fails_closed_before_any_owner_directory(gateway):
    document = gateway.root / "config" / "new_owner_network_defaults.json"
    _switch(gateway, external=_MODES["default_open"])
    document.write_text('{"schema_version": "new-owner-network-defaults.v1"}', encoding="utf-8")
    status, body = gateway.request(_DEFAULTS)
    assert status == 503 and body["error_code"] == "NEW_OWNER_NETWORK_DEFAULTS_INVALID"
    owner_home = gateway.root / "owners" / "providers" / "feishu" / "users" / "ou_blocked"
    with pytest.raises(OSError, match="NEW_OWNER_NETWORK_DEFAULTS_INVALID"):
        ensure_owner_home(gateway.root, OwnerIdentity.provider_user("feishu", "ou_blocked"))
    assert not owner_home.exists()
    lifecycle = LocalUserLifecycle(LocalUserStore(gateway.root))
    with pytest.raises(HostAPIError, match="NEW_OWNER_NETWORK_DEFAULTS_INVALID"):
        lifecycle.create("erin", idempotency_key="create_erin_000000001", actor_owner="local/main")
    assert not lifecycle.store.owner_home("erin").home_dir.exists()
    auditor = _new_local_user(gateway.root, "frank", in_audit_group=True)
    assert _network(auditor) == _BASE_LOCAL_NETWORK
    document.unlink()
    assert lifecycle.create("erin", idempotency_key="create_erin_000000001",
                            actor_owner="local/main").user.status == "enabled"
