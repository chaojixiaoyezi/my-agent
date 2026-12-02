# LLM: 用户决策 2 第 2 项：external / external_group / local 三份新 owner 网络模板相互独立、可热切换。external_group 存在
#   独立群组文档，主文档保持 bcbda47d8 读取端接受的两键形状；回滚校验用旧版本源码导出在子进程里真实运行（断言 __file__），
#   导出不在本机时跳过（发布验收机上必定存在，路径可由环境变量覆盖）。
# 模块用途: 验证三路分发、只改群组模板的热切换、两键文档回退、混合请求拒绝、全局修订号回放与冲突、管理入口审计和回滚可读。
from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.contracts.gates.network_safety import PERMANENT_LOOPBACK_NETWORKS
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.parameter_registry import (
    DEPLOYMENT_ONLY_KEYS,
    parameter_registry,
    running_value,
)
from agent_py_agent.agent.user_space import new_owner_network_defaults as defaults
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home

_KEY = "new_owner_network_template_external_group"
_DOCUMENT = ("config", "new_owner_network_defaults.json")
_GROUP_DOCUMENT = ("config", "new_owner_network_defaults.external_group.json")
_CLOSED = {"enabled": False}
_OPEN = {"enabled": True}
_LISTED = {"enabled": True, "egress": {"mode": "allowlist", "allow": ["api.example.com"]}}
_PUBLIC = {"enabled": True, "egress": {"mode": "public_only", "allow": []}}
_BASE_LOCAL = {"enabled": False, "egress": {"mode": "public_only", "allow": []}}
_THREE = {"external", "external_group", "local"}
# 旧版本可运行源码导出；不在本机时对应用例跳过。
_SEAL_EXPORT = Path(os.environ.get("MY_AGENT_B2_SEAL_EXPORT", "/private/tmp/r9_run/b2_sa/src_bcbda47d8"))
_LEGACY_EXPORT = Path(os.environ.get("MY_AGENT_B2_LEGACY_EXPORT", "/private/tmp/r9_run/b2_sa/src_3db9d1300"))

_OLD_RELEASE_PHASE = r'''
import json, sys
from pathlib import Path
import agent_py_agent
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
root, tag, update = Path(sys.argv[1]), sys.argv[2], json.loads(sys.argv[3])
seeds = {}
for kind, identity in (("user", OwnerIdentity.provider_user("feishu", "ou_old_" + tag)),
                       ("group", OwnerIdentity.provider_group("feishu", "oc_old_" + tag))):
    seeds[kind] = json.loads(ensure_owner_home(root, identity).permissions_json.read_text())["network"]
report = {"file": agent_py_agent.__file__, "seeds": seeds}
try:
    from agent_py_agent.agent.user_space import new_owner_network_defaults as d
except ImportError:
    d = None
if d is not None:
    snapshot = d.read_network_defaults(root)
    seeds["local"] = d.local_user_network_block(root, in_audit_group=False)
    report.update(revision=snapshot.revision, templates=snapshot.templates)
    if update:
        from agent_py_agent.agent.gateway_parts.network_egress_admin import update_network_defaults
        reply = update_network_defaults(root, {"expected_revision": snapshot.revision, **update},
                                        actor_owner_id="local/main")
        report["update"] = {"changed": reply["changed"], "revision": reply["defaults"]["revision"]}
        from agent_py_agent.agent.gateway_parts.network_egress_admin import list_egress_audit
        page = list_egress_audit(root, owner_id=None, decision=None, limit=50, cursor=None)
        report["audit"] = sorted((e["revision"], e["changed"]) for e in page["entries"] if e["kind"] == "defaults_update")
print(json.dumps(report))
'''


@pytest.fixture
def root(tmp_path):
    root = tmp_path / "isolated"
    ensure_owner_home(root)
    return root


# 函数用途: 按当前全局修订号提交模板修改（审计记入给定列表），返回提交后的快照。
def _update(root, ledger, **templates):
    request = {"expected_revision": defaults.read_network_defaults(root).revision, **templates}
    snapshot, changed, _replayed = defaults.update_network_defaults(
        root, request, actor_owner_id="local/main", publish_audit=lambda entry: ledger.append(entry) or True)
    assert changed
    return snapshot


# 函数用途: 经真实首次建档入口初始化一个 owner，返回其 permissions.json 的 network 块。
def _seed(root, identity):
    return json.loads(ensure_owner_home(root, identity).permissions_json.read_text(encoding="utf-8"))["network"]


# 函数用途: 以宿主管理员身份创建本地账号，返回其 permissions.json 的 network 块。
def _local(root, uid, *, in_audit_group=False):
    lifecycle = LocalUserLifecycle(LocalUserStore(root))
    lifecycle.create(uid, idempotency_key=f"create_{uid}_000000001", actor_owner="local/main",
                     in_audit_group=in_audit_group)
    return json.loads(lifecycle.store.owner_home(uid).permissions_json.read_text(encoding="utf-8"))["network"]


# 函数用途: 经新版本管理入口（真实出站审计账本）按当前全局修订号提交模板修改。
def _admin_update(root, **templates):
    from agent_py_agent.agent.gateway_parts.network_egress_admin import update_network_defaults

    request = {"expected_revision": defaults.read_network_defaults(root).revision, **templates}
    reply = update_network_defaults(root, request, actor_owner_id="local/main")
    assert reply["effect_outcome"] == "committed"
    return reply["defaults"]


# 函数用途: 用旧版本源码导出在子进程里读取模板、种子个人与群组 owner，可选地以旧版本管理入口提交一次修改。
def _old_release(export, root, tag, update=None):
    env = {**os.environ, "PYTHONPATH": str(export), "PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run([sys.executable, "-c", _OLD_RELEASE_PHASE, str(root), tag, json.dumps(update or {})],
                          env=env, cwd=root.parent, capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode == 0, done.stderr[-4000:]
    report = json.loads(done.stdout.strip().splitlines()[-1])
    assert report["file"].startswith(str(export)), report["file"]
    return report


def test_packaged_external_group_template_is_registered_like_the_other_two(root):
    from agent_py_agent.agent.settings.config import load_config
    from agent_py_agent.agent.settings.config_io import load_simple_yaml
    from agent_py_agent.agent.settings.user_config_capability import packaged_config_path

    assert json.loads(load_simple_yaml(packaged_config_path())[_KEY]) == _OPEN == getattr(AgentConfig(), _KEY)
    assert not [item for item in load_config(packaged_config_path()).config_warnings if _KEY in item]
    spec = parameter_registry()[_KEY]
    assert _KEY in DEPLOYMENT_ONLY_KEYS
    assert (spec.tier, spec.effect, spec.safety, spec.writable, spec.user_editable) == (
        "deployment", "immediate", "boundary", False, False)
    config = AgentConfig(my_agent_home=str(root))
    assert defaults.template_config_value(config, _KEY) == (_OPEN, "packaged_default")
    _update(root, [], external_group=_CLOSED)
    assert running_value(spec, config) == _CLOSED
    assert defaults.template_config_value(config, _KEY) == (_CLOSED, "admin_document")
    assert defaults.template_config_value(config, "new_owner_network_template_external") == (_OPEN, "packaged_default")


def test_three_way_routing_for_user_group_local_audit_group_and_unregistered_fallback(root):
    ledger = []
    _update(root, ledger, external=_LISTED, local=_PUBLIC)
    _update(root, ledger, external_group=_CLOSED)
    assert _seed(root, OwnerIdentity.provider_user("feishu", "ou_route")) == _LISTED
    assert _seed(root, OwnerIdentity.provider_group("feishu", "oc_route")) == _CLOSED
    assert _seed(root, OwnerIdentity.local_user("ghost")) == _LISTED  # 无账号登记的本地 owner 沿用 external
    assert _local(root, "alice") == _PUBLIC
    assert _local(root, "auditor", in_audit_group=True) == defaults.audit_group_network_block() == _BASE_LOCAL


def test_external_group_hot_update_affects_only_newly_created_groups(root):
    ledger = []
    earlier_group = ensure_owner_home(root, OwnerIdentity.provider_group("feishu", "oc_before"))
    earlier_bytes = earlier_group.permissions_json.read_bytes()
    _update(root, ledger, external=_LISTED)
    document = root.joinpath(*_DOCUMENT)
    document_bytes = document.read_bytes()
    snapshot = _update(root, ledger, external_group=_CLOSED)
    assert document.read_bytes() == document_bytes  # 只改群组模板不重写主文档
    assert snapshot.templates == {"external": _LISTED, "external_group": _CLOSED, "local": _BASE_LOCAL}
    assert (snapshot.revision, snapshot.external_group_explicit) == (2, True)
    assert _seed(root, OwnerIdentity.provider_group("feishu", "oc_after")) == _CLOSED
    assert _seed(root, OwnerIdentity.provider_user("feishu", "ou_after")) == _LISTED
    assert earlier_group.permissions_json.read_bytes() == earlier_bytes
    entries = list({entry["operation_id"]: entry for entry in ledger}.values())  # 修改前先原样补记上一条
    assert [entry["changed"] for entry in entries] == [["external"], ["external_group"]]
    group_entry = entries[-1]
    assert (group_entry["previous_revision"], group_entry["revision"]) == (1, 2)
    assert group_entry["before"].keys() == group_entry["after"].keys() == _THREE
    assert (group_entry["before"]["external_group"]["mode"], group_entry["after"]["external_group"]["mode"]) == (
        "allowlist", "default_closed")
    _update(root, ledger, external=_OPEN)  # 单独设置后，改 external 不再带动群组
    assert _seed(root, OwnerIdentity.provider_group("feishu", "oc_later")) == _CLOSED


def test_two_key_document_stays_valid_and_group_follows_external_until_set(root):
    ledger = []
    _update(root, ledger, external=_LISTED)
    document = json.loads(root.joinpath(*_DOCUMENT).read_text(encoding="utf-8"))
    assert document["templates"].keys() == {"external", "local"} and not root.joinpath(*_GROUP_DOCUMENT).exists()
    snapshot = defaults.read_network_defaults(root)
    assert snapshot.templates["external_group"] == _LISTED and not snapshot.external_group_explicit
    assert _seed(root, OwnerIdentity.provider_group("feishu", "oc_two_key")) == _LISTED
    _update(root, ledger, external=_CLOSED)
    assert defaults.external_group_owner_network_block(root) == _CLOSED  # 未单独设置：跟随 external
    _update(root, ledger, external_group=_CLOSED)  # 同值显式提交也钉住
    assert defaults.read_network_defaults(root).external_group_explicit
    _update(root, ledger, external=_LISTED)
    assert defaults.external_group_owner_network_block(root) == _CLOSED


def test_mixed_request_is_rejected_and_replay_and_conflict_use_the_global_revision(root):
    ledger = []
    publish = lambda entry: ledger.append(entry) or True  # noqa: E731
    with pytest.raises(defaults.NetworkDefaultsUpdateError) as caught:
        defaults.update_network_defaults(root, {"expected_revision": 0, "external": _CLOSED, "external_group": _CLOSED},
                                         actor_owner_id="local/main", publish_audit=publish)
    assert (caught.value.code, caught.value.field, caught.value.effect) == (
        "NEW_OWNER_NETWORK_DEFAULTS_REQUEST_INVALID", "external_group", "not_started")
    assert not root.joinpath(*_DOCUMENT).exists() and not root.joinpath(*_GROUP_DOCUMENT).exists()
    _update(root, ledger, external=_LISTED)
    request = {"expected_revision": 1, "external_group": _CLOSED}
    first = defaults.update_network_defaults(root, request, actor_owner_id="local/main", publish_audit=publish)
    again = defaults.update_network_defaults(root, request, actor_owner_id="local/main", publish_audit=publish)
    assert (first[0].revision, first[1:]) == (2, (True, False)) and (again[0].revision, again[1:]) == (2, (False, True))
    assert ledger[-1] == ledger[-2]  # 回放按原 operation_id 原样补记
    with pytest.raises(defaults.NetworkDefaultsUpdateError) as stale:
        defaults.update_network_defaults(root, {"expected_revision": 1, "external_group": _OPEN},
                                         actor_owner_id="local/main", publish_audit=publish)
    assert stale.value.code == "NEW_OWNER_NETWORK_DEFAULTS_CONFLICT" and stale.value.details["current_revision"] == 2
    external = defaults.update_network_defaults(root, {"expected_revision": 2, "external": _OPEN},
                                                actor_owner_id="local/main", publish_audit=publish)
    replayed = defaults.update_network_defaults(root, {"expected_revision": 2, "external": _OPEN},
                                                actor_owner_id="local/main", publish_audit=publish)
    assert (external[0].revision, replayed[0].revision, replayed[1:]) == (3, 3, (False, True))
    assert defaults.read_network_defaults(root).last_change["changed"] == ["external"]


def test_corrupt_group_document_fails_closed_for_groups_only(root):
    _update(root, [], external=_LISTED)
    _update(root, [], external_group=_CLOSED)
    root.joinpath(*_GROUP_DOCUMENT).write_text('{"schema_version": "x"}', encoding="utf-8")
    group_home = root / "owners" / "providers" / "feishu" / "groups" / "oc_blocked"
    with pytest.raises(OSError, match="NEW_OWNER_NETWORK_DEFAULTS_INVALID"):
        ensure_owner_home(root, OwnerIdentity.provider_group("feishu", "oc_blocked"))
    assert not group_home.exists()
    with pytest.raises(defaults.NetworkDefaultsUnavailable):
        defaults.read_network_defaults(root)
    assert _seed(root, OwnerIdentity.provider_user("feishu", "ou_unaffected")) == _LISTED
    assert _local(root, "bob") == _BASE_LOCAL


@pytest.fixture
def gateway(tmp_path):
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.local_client_token import load_local_client_credential
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.user_space.admin_password import set_admin_password
    from agent_py_agent.agent.user_space.home_layout import home_paths
    from agent_py_agent.agent.user_space.owner_resolver import home_paths_with_owner
    from agent_py_agent.cli.gateway_process import _build_gateway_auth_middleware

    root = tmp_path / "isolated"
    main = ensure_owner_home(root)
    config = AgentConfig(my_agent_home=str(root), auth_enabled=True, gateway_auth_token="fixture-deploy-only",
                         gateway_edge_identity_required=True, enable_plugins=False, enable_subagents=False)
    agent = SimpleNamespace(config=config, home_paths=home_paths_with_owner(home_paths(root), main))
    password = "Test-only admin password b2w2!"
    set_admin_password(root, password)
    with ExitStack() as stack:
        server = GatewayHTTPServer(0, gateway_paths_from_root(root / "gateway"), params=GatewayHTTPServerParams(
            agent=agent, auth_middleware=_build_gateway_auth_middleware(config)))
        server.start()
        stack.callback(server.stop)
        port = server.server.server_address[1]
        headers = {"X-Gateway-Token": load_local_client_credential(root), "X-User-Id": "admin", "X-Channel": "cli",
                   "X-My-Agent-Admin-Password": password}

        def request(path, data=None):
            connection = http.client.HTTPConnection(str(PERMANENT_LOOPBACK_NETWORKS[0][1]), port, timeout=10)
            try:
                body = None if data is None else json.dumps(data)
                wire = dict(headers, **({"Content-Type": "application/json"} if body is not None else {}))
                connection.request("GET" if body is None else "POST", path, body=body, headers=wire)
                response = connection.getresponse()
                return response.status, json.loads(response.read())
            finally:
                connection.close()

        yield SimpleNamespace(root=root, request=request)


def test_admin_route_updates_external_group_and_audits_all_three_sources(gateway):
    status, body = gateway.request("/admin/network-policies/defaults")
    assert status == 200
    view = body["defaults"]
    assert view["templates"].keys() == {*_THREE, "audit_group"} and view["templates"]["external_group"]["explicit"] is False
    assert view["applies_to"].keys() == {*_THREE, "audit_group"}
    status, body = gateway.request("/admin/network-policies/defaults/update",
                                   {"expected_revision": 0, "external": _CLOSED, "external_group": _CLOSED})
    assert status == 422 and body["error_code"] == "NEW_OWNER_NETWORK_DEFAULTS_REQUEST_INVALID"
    status, body = gateway.request("/admin/network-policies/defaults/update",
                                   {"expected_revision": 0, "external_group": _CLOSED})
    assert status == 200, body
    assert body["changed"] is True and body["effect_outcome"] == "committed"
    view = body["defaults"]
    assert view["revision"] == 1 and view["templates"]["external_group"]["explicit"] is True
    assert view["templates"]["external_group"]["network"] == _CLOSED and view["templates"]["external"]["network"] == _OPEN
    status, body = gateway.request("/admin/network-policies/audit")
    assert status == 200
    (entry,) = [item for item in body["entries"] if item["kind"] == "defaults_update"]
    assert entry["changed"] == ["external_group"] and entry["before"].keys() == entry["after"].keys() == _THREE
    assert (entry["previous_revision"], entry["revision"]) == (0, 1)
    assert _seed(gateway.root, OwnerIdentity.provider_group("feishu", "oc_http")) == _CLOSED
    assert _seed(gateway.root, OwnerIdentity.provider_user("feishu", "ou_http")) == _OPEN


@pytest.mark.skipif(not (_SEAL_EXPORT / "agent_py_agent").is_dir(), reason="bcbda47d8 export not present")
def test_bcbda47d8_reads_new_documents_and_keeps_seeding_and_updating_after_rollback(root):
    ledger = []
    _admin_update(root, external=_LISTED)
    before = _old_release(_SEAL_EXPORT, root, "a")
    assert (before["revision"], before["templates"]) == (1, {"external": _LISTED, "local": _BASE_LOCAL})
    assert before["seeds"] == {"user": _LISTED, "group": _LISTED, "local": _BASE_LOCAL}
    _admin_update(root, external_group=_CLOSED)  # 账本里已有一条新版本的三来源条目
    after = _old_release(_SEAL_EXPORT, root, "b", {"local": _PUBLIC})
    # 旧版本只认主文档：群组模板回滚期间不生效（群组按旧行为取 external），旧管理入口照常提交并入账。
    assert (after["revision"], after["templates"]) == (1, {"external": _LISTED, "local": _BASE_LOCAL})
    assert after["seeds"] == {"user": _LISTED, "group": _LISTED, "local": _BASE_LOCAL}
    assert after["update"] == {"changed": True, "revision": 2}
    # 旧账本接受旧版本的补记与新提交，并能列出新版本写入的三来源条目。
    assert after["audit"] == [[1, ["external"]], [2, ["external_group"]], [2, ["local"]]]
    snapshot = defaults.read_network_defaults(root)
    assert snapshot.revision == 3 and snapshot.last_change["changed"] == ["local"]
    assert snapshot.templates == {"external": _LISTED, "external_group": _CLOSED, "local": _PUBLIC}
    assert _seed(root, OwnerIdentity.provider_group("feishu", "oc_back")) == _CLOSED
    assert _update(root, ledger, external_group=_OPEN).revision == 4


@pytest.mark.skipif(not (_LEGACY_EXPORT / "agent_py_agent").is_dir(), reason="3db9d1300 export not present")
def test_3db9d1300_ignores_the_template_documents_and_seeds_as_before(root):
    _update(root, [], external=_LISTED)
    _update(root, [], external_group=_CLOSED)
    legacy = _old_release(_LEGACY_EXPORT, root, "legacy")
    assert legacy["seeds"] == {"user": _OPEN, "group": _OPEN} and "revision" not in legacy
