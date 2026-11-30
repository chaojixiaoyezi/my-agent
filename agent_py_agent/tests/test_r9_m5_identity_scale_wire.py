"""身份账本增长和刷新后的真实门户与网络策略回环。"""

from __future__ import annotations

import hashlib
import http.client
import json
from contextlib import contextmanager
from types import SimpleNamespace
from urllib.parse import urlencode

from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.local_client_token import load_local_client_credential
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.session_lock.passwords import hash_password
from agent_py_agent.agent.session_lock.store import SessionLockStore
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.admin_password import set_admin_password
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.identity_store import remember_provider_display_names
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.cli.gateway_process import _build_gateway_auth_middleware
from agent_py_agent.tests.test_plugin_host_gateway_composition import production_call
from agent_py_agent.tests.test_plugin_host_gateway_composition import (
    production_host as production_host,
)

_ADMIN_PASSWORD = "Fixture-only Admin Credential 34!"
_USER_PASSWORD = "FixtureUserPassword65"
_ALIAS = "scale.login"
_DISPLAY = "压测登录用户"
_ROUTE = "/admin/network-policies"


@contextmanager
def _network_gateway(root):
    home = home_paths(root)
    main = ensure_owner_home(root)
    config = AgentConfig(my_agent_home=str(root), auth_enabled=True, gateway_auth_token="fixture-scale-deploy",
                         gateway_edge_identity_required=True, enable_plugins=False, enable_subagents=False)
    set_admin_password(root, _ADMIN_PASSWORD)
    agent = SimpleNamespace(config=config, home_paths=home_paths_with_owner(home, main))
    server = GatewayHTTPServer(0, gateway_paths_from_root(root / "network-policy-gateway"), params=GatewayHTTPServerParams(
        agent=agent, auth_middleware=_build_gateway_auth_middleware(config),
    ))
    server.start()
    try:
        token = load_local_client_credential(root)
        headers = {"X-Gateway-Token": token, "X-User-Id": "admin", "X-Channel": "cli",
                   "X-My-Agent-Admin-Password": _ADMIN_PASSWORD, "Content-Type": "application/json"}

        def request(path, payload=None):
            conn = http.client.HTTPConnection("127.0.0.1", server.server.server_address[1], timeout=15)
            try:
                if payload is None:
                    conn.request("GET", path, headers=headers)
                else:
                    conn.request("POST", path, json.dumps(payload), headers=headers)
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()

        yield request
    finally:
        server.stop()


def _identifier(index):
    return "ou_" + hashlib.sha256(f"r9-isolated-owner-{index}".encode()).hexdigest()[:32]


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_same_identity_through_5000_records_and_4999_refreshes(production_host):
    root = production_host[2].root
    home = home_paths(root)
    subject = _identifier(0)
    owner = ensure_owner_home(root, OwnerIdentity.provider_user("feishu", subject))
    ledger = home.provider_identity_dir / "feishu.jsonl"
    credentials = SessionLockStore(root / "session_lock" / "private_chat_locks.db")
    credentials.write_credentials(subject, login_username=_ALIAS, password_hash=hash_password(_USER_PASSWORD))
    assert remember_provider_display_names(home, provider="feishu", names={subject: _DISPLAY}) == 1
    original_inode = ledger.stat().st_ino
    original_policy_hash = _digest(owner.permissions_json)
    identity = {"owner_id": owner.owner_id, "open_id": subject, "login_username": _ALIAS, "display_name": _DISPLAY}
    selectors = (_ALIAS.upper(), subject, _DISPLAY, owner.owner_id)

    def inspect_phase(request, rows, minimum_size):
        original_ledger = ledger.read_bytes()
        assert len(original_ledger) > minimum_size
        assert len(original_ledger.splitlines()) == rows and ledger.stat().st_ino == original_inode
        for selector in ({"login_username": _ALIAS.upper()}, {"user_id": subject}):
            session = production_call(production_host, "users.auth.login", {
                "password": _USER_PASSWORD, "account_source": "feishu", **selector,
            })
            assert {key: session[key] for key in identity} == identity
        for target in selectors:
            status, response = request(_ROUTE + "/get?" + urlencode({"owner_id": target}))
            assert status == 200, response
            policy = response["policy"]
            assert {key: policy[key] for key in identity} == identity
            assert "identity_load_errors" not in policy and policy["permissions_sha256"] == original_policy_hash
        status, response = request(_ROUTE)
        assert status == 200
        listed = next(policy for policy in response["entries"] if policy["owner_id"] == owner.owner_id)
        assert {key: listed[key] for key in identity} == identity
        assert ledger.read_bytes() == original_ledger
        assert _digest(owner.permissions_json) == original_policy_hash
        print(json.dumps({"rows": rows, "bytes": len(original_ledger), "ledger_sha256": _digest(ledger),
                          "policy_sha256": original_policy_hash, "login_200": 2, "policy_get_200": 4,
                          "policy_list_200": 1}))

    with _network_gateway(root) as request:
        inspect_phase(request, 1, 0)
        # 保证短根目录下的数据也超过 5 MiB，阈值不依赖测试工作目录长度。
        suffix = "同一档案的主体身份和展示记录仍使用原账本" * 2
        names = {_identifier(i): f"规模验证合成用户{i:04d}第一阶段，{suffix}" for i in range(1, 5000)}
        assert remember_provider_display_names(home, provider="feishu", names=names) == 4999
        inspect_phase(request, 5000, 2 * 1024 * 1024)
        updates = {uid: "刷新后" + name for uid, name in names.items()}
        assert remember_provider_display_names(home, provider="feishu", names=updates) == 4999
        inspect_phase(request, 9999, 5 * 1024 * 1024)

        duplicate_id = _identifier(1)
        duplicate = ensure_owner_home(root, OwnerIdentity.provider_user("feishu", duplicate_id))
        assert remember_provider_display_names(home, provider="feishu", names={duplicate_id: _DISPLAY}) == 1
        before = (_digest(ledger), _digest(owner.permissions_json), _digest(duplicate.permissions_json))
        status, refused = request(_ROUTE + "/update", {"owner_id": _DISPLAY, "expected_sha256": original_policy_hash,
                                                        "enabled": True, "egress": {"mode": "public_only"}})
        assert status == 409 and refused["error_code"] == "OWNER_IDENTITY_AMBIGUOUS"
        assert refused["effect_outcome"] == "not_started"
        assert {item["owner_id"] for item in refused["candidates"]} == {owner.owner_id, duplicate.owner_id}
        assert before == (_digest(ledger), _digest(owner.permissions_json), _digest(duplicate.permissions_json))
        for target in (_ALIAS.upper(), subject, owner.owner_id):
            status, body = request(_ROUTE + "/get?" + urlencode({"owner_id": target}))
            assert status == 200 and body["policy"]["owner_id"] == owner.owner_id
        print(json.dumps({"ambiguous_409": True, "unchanged_ledger_sha256": before[0],
                          "unchanged_target_and_neighbor_permissions": list(before[1:])}))
