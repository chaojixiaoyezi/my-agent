# LLM: 只用临时根、合成密码与真实 Gateway HTTP 往返；门户令牌经原 CLI/服务签发，响应与审计账都不得含密码、散列、令牌或宿主路径。
# 模块用途: 验证 #204 受信任门户统一认证接口：四类账号往返、失败/锁定/撤销、门户凭据与传输门、CLI 签发及控制车道隔离。
from __future__ import annotations

import http.client
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from email.message import Message
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import feishu_oauth_service, http_lanes, portal_auth_http
from agent_py_agent.agent.gateway_parts.http_routes import match_gateway_http_route
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.session_lock.passwords import hash_password
from agent_py_agent.agent.session_lock.service import UNLOCK_MAX_FAILURES_COUNT, UnlockService
from agent_py_agent.agent.session_lock.store import SessionLockStore
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space import portal_credentials, portal_identity, user_auth
from agent_py_agent.agent.user_space.admin_channel_identity import bind_admin_channel_identity
from agent_py_agent.agent.user_space.admin_password import (
    ADMIN_PASSWORD_MAX_FAILURES_COUNT,
    set_admin_password,
)
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.agent.user_space.owner_resolver import ensure_owner_home, home_paths_with_owner
from agent_py_agent.agent.user_space.portal_credentials import (
    issue_portal_credential,
    revoke_portal_credential,
)
from agent_py_agent.agent.user_space.totp_sso_auth import TotpSSOAuthService
from agent_py_agent.agent.user_space.totp_sso_auth import _write as _totp_write
from agent_py_agent.cli import credential_commands
from agent_py_agent.cli.gateway_process import _build_gateway_auth_middleware
from agent_py_agent.tests.test_local_user_auth_and_password_api import (
    NEW_PASSWORD,
    PASSWORD,
    create_user,
    feishu_user,
)

_ADMIN_PASSWORD = "Synthetic-admin-password-204!"
_CLIENT_IP = "203.0.113.7"
_VERIFY = "/portal-auth/verify-password"
_INTROSPECT = "/portal-auth/introspect"
_STATUS = "/portal-auth/status"
_PRINCIPAL_FIELDS = {"username", "display_name", "role", "owner_id", "auth_source", "status", "revision", "pwd_fp",
                     "can_write", "read_only", "in_audit_group"}


# LLM: 真实 Gateway（G1 中间件、车道路由与控制执行池）；普通池与控制池各 2 个 worker，便于证明控制车道独立。
# 函数用途: 启动隔离根上的 Gateway，并签发一个门户令牌。
@pytest.fixture
def portal(tmp_path):
    root = tmp_path / "isolated"
    main = ensure_owner_home(root)
    config = AgentConfig(
        my_agent_home=str(root), auth_enabled=True, gateway_auth_token="fixture-deploy-only",
        enable_plugins=False, enable_subagents=False, gateway_http_max_request_workers=2,
        gateway_http_max_outstanding_requests=4, gateway_http_control_lane_workers=2,
    )
    agent = SimpleNamespace(config=config, home_paths=home_paths_with_owner(home_paths(root), main))
    set_admin_password(root, _ADMIN_PASSWORD)
    token, _ = issue_portal_credential(root, "websoc")
    secrets_seen = [_ADMIN_PASSWORD, PASSWORD, NEW_PASSWORD, token, token.split(".", 1)[1], "scrypt$", str(root)]
    with ExitStack() as stack:
        server = GatewayHTTPServer(0, gateway_paths_from_root(root / "gateway"), params=GatewayHTTPServerParams(
            agent=agent, auth_middleware=_build_gateway_auth_middleware(config)))
        server.start()
        stack.callback(server.stop)
        port = server.server.server_address[1]

        def request(path, data=None, *, headers=None, method=None):
            wire = {"X-My-Agent-Portal-Token": token} if headers is None else dict(headers)
            payload = None if data is None else json.dumps(data)
            if payload is not None:
                wire["Content-Type"] = "application/json"
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
            try:
                connection.request(method or ("GET" if payload is None else "POST"), path, body=payload, headers=wire)
                response = connection.getresponse()
                raw = response.read()
            finally:
                connection.close()
            for secret in secrets_seen:
                assert secret.encode() not in raw
            return response.status, json.loads(raw)

        def verify(username, password, **extra):
            return request(_VERIFY, {"username": username, "password": password, "client_ip": _CLIENT_IP, **extra})

        def introspect(principal):
            return request(_INTROSPECT, {key: principal[key] for key in
                                         ("owner_id", "username", "auth_source", "revision", "pwd_fp")})

        yield SimpleNamespace(root=root, token=token, port=port, server=server, request=request, verify=verify,
                              introspect=introspect, secrets=secrets_seen)


# 函数用途: 读取门户审计账活动段的全部记录。
def _audit(root):
    path = portal_identity.portal_auth_audit_path(root)
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# 函数用途: 建立绑定登录账号名的飞书门户用户。
def _feishu(root, uid, alias):
    home, store, row = feishu_user(root, uid)
    store.write_credentials(uid, login_username=alias)
    return home, store


# 函数用途: 确认三条门户路由走控制车道且属于独立的 portal_token 档。
def test_portal_routes_use_control_lane_and_portal_tier():
    for method, path in (("POST", _VERIFY), ("POST", _INTROSPECT), ("GET", _STATUS)):
        route = match_gateway_http_route(method, path)
        assert route is not None and route.access_tier == "portal_token"
        assert (method, route.template) in http_lanes.HTTP_CONTROL_ROUTES
        line = f"{method} {path} HTTP/1.1\r\n".encode()
        assert http_lanes.classify_peeked_request(line) == "control"
        assert http_lanes.control_sublane(line) == "control"


# 函数用途: 管理员、本地用户、审计员与飞书门户账号的核验与复核往返，结果只含公开主体事实并写入脱敏审计账。
def test_verify_and_introspect_roundtrip_for_all_sources(portal):
    root = portal.root
    create_user(root, "alice")
    LocalUserLifecycle(LocalUserStore(root)).create(
        "bob", password=PASSWORD, in_audit_group=True, idempotency_key="portal_create_bob_01", actor_owner="local/main")
    _, carol_store = _feishu(root, "ou_carol", "Carol.Web")
    carol_activity = carol_store.last_activity("ou_carol")

    expected = {
        "admin": ("admin", _ADMIN_PASSWORD, "admin", "local/main", "admin", False, True, True),
        "alice": ("alice", PASSWORD, "user", "local/alice", "local_user", False, True, False),
        "bob": ("bob", PASSWORD, "auditor", "local/bob", "local_user", True, False, True),
        "CAROL.WEB": ("carol.web", PASSWORD, "user", "providers/feishu/users/ou_carol", "feishu_portal", False, True, False),
    }
    principals = {}
    for login, (username, password, role, owner_id, source, read_only, can_write, audit_group) in expected.items():
        status, body = portal.verify(login, password)
        assert status == 200 and body["ok"] is True, body
        principal = body["principal"]
        assert set(principal) == _PRINCIPAL_FIELDS
        assert (principal["username"], principal["role"], principal["owner_id"], principal["auth_source"],
                principal["read_only"], principal["can_write"], principal["in_audit_group"], principal["status"]) == (
            username, role, owner_id, source, read_only, can_write, audit_group, "active")
        assert type(principal["revision"]) is int and len(principal["pwd_fp"]) == portal_identity.PORTAL_PWD_FP_HEX_CHARS
        principals[username] = principal
        status, body = portal.introspect(principal)
        assert status == 200 and body == {"ok": True, "active": True, "reason_code": "ACTIVE", "principal": principal}
    assert len({principal["pwd_fp"] for principal in principals.values()}) == 4
    # M1-ADV-3：飞书修订在 JS/TS 与 Go any 的安全整数内（2^53），门户原样回传即可复核。
    assert all(0 <= principal["revision"] < 2**53 for principal in principals.values())
    # 只读核验：飞书密码核验不刷新私聊活跃时间（verify_only），不会顺带解除闲置锁。
    assert carol_store.last_activity("ou_carol") == carol_activity
    # pwd_fp 是带密钥摘要，不是原凭据指纹或散列的片段。
    alice = LocalUserStore(root).read_user("alice")
    assert principals["alice"]["pwd_fp"] not in alice.password_hash
    raw_fp = user_auth._credential_fingerprint(root, user_auth._current_credential(root, "local", "alice", ""))
    assert principals["alice"]["pwd_fp"] not in raw_fp

    status, body = portal.request(_STATUS)
    assert status == 200 and body == {"ok": True, "initialized": True, "multi_user": True,
                                      "supported_sources": ["admin", "local_user", "feishu_portal"]}
    records = _audit(root)
    # 审计目标记规范账号名（CAROL.WEB 登录记为 carol.web），不记调用方输入原文。
    assert [(item["route"], item["portal_id"], item["target"], item["result_code"]) for item in records] == [
        row for username, *_rest in expected.values()
        for row in (("verify-password", "websoc", username, "OK"), ("introspect", "websoc", username, "ACTIVE"))
    ]
    assert {item["client_ip"] for item in records if item["route"] == "verify-password"} == {_CLIENT_IP}
    assert {item["peer_ip"] for item in records} == {"127.0.0.1"}
    text = portal_identity.portal_auth_audit_path(root).read_text(encoding="utf-8")
    for secret in portal.secrets[:-1]:
        assert secret not in text
    assert not any(principal["pwd_fp"] in text for principal in principals.values())


# 函数用途: 错误密码、锁定、停用、改密与角色变化分别给出合同错误码，并让旧门户会话立即失效。
def test_failures_lockout_and_revocation(portal):
    root = portal.root
    create_user(root, "alice")
    LocalUserLifecycle(LocalUserStore(root)).create(
        "bob", password=PASSWORD, in_audit_group=True, idempotency_key="portal_create_bob_01", actor_owner="local/main")
    _feishu(root, "ou_dave", "dave")
    _, erin_store = _feishu(root, "ou_erin", "erin")
    frank_home, _ = _feishu(root, "ou_frank", "frank")
    _feishu(root, "ou_boss", "boss")
    bind_admin_channel_identity(root, "feishu", "ou_boss")

    sessions = {name: portal.verify(name, PASSWORD)[1]["principal"] for name in ("alice", "bob", "erin")}
    admin = portal.verify("admin", _ADMIN_PASSWORD)[1]["principal"]
    for username in ("nobody", "alice", "dave", "admin"):
        status, body = portal.verify(username, "Wrong-password-1")
        assert (status, body["error_code"]) == (401, "INVALID_CREDENTIALS"), (username, body)
        assert body["ok"] is False and body["message"]

    # 管理员：按门户分账的原失败节流，第 5 次失败起 429 并附剩余秒数。
    codes = [portal.verify("admin", "Wrong-password-1") for _ in range(ADMIN_PASSWORD_MAX_FAILURES_COUNT - 1)]
    assert [status for status, _ in codes[:-1]] == [401] * (ADMIN_PASSWORD_MAX_FAILURES_COUNT - 2)
    status, body = codes[-1]
    assert status == 429 and body["error_code"] == "AUTH_LOCKED_OUT" and body["retry_after_seconds"] > 0
    status, body = portal.verify("admin", _ADMIN_PASSWORD)
    assert status == 429 and body["error_code"] == "AUTH_LOCKED_OUT"
    assert portal.introspect(admin)[1]["active"] is True

    # 飞书：与飞书卡片共用 #200 私聊锁库的单调退避，锁定期内正确密码也拒绝，旧会话复核失效。
    for _ in range(UNLOCK_MAX_FAILURES_COUNT - 1):
        portal.verify("dave", "Wrong-password-1")
    status, body = portal.verify("dave", PASSWORD)
    assert status == 429 and body["error_code"] == "AUTH_LOCKED_OUT" and body["retry_after_seconds"] >= 1

    # 飞书：已绑定管理员与停用账号只在验对密码后公开状态。
    assert portal.verify("boss", "Wrong-password-1")[1]["error_code"] == "INVALID_CREDENTIALS"
    status, body = portal.verify("boss", PASSWORD)
    assert (status, body["error_code"]) == (403, "ADMIN_CHANNEL_BOUND_FORBIDDEN")
    (frank_home.home_dir / "owner_status.json").write_text(json.dumps({"status": "disabled"}), encoding="utf-8")
    assert portal.verify("frank", "Wrong-password-1")[1]["error_code"] == "INVALID_CREDENTIALS"
    status, body = portal.verify("frank", PASSWORD)
    assert (status, body["error_code"]) == (403, "ACCOUNT_DISABLED")

    # 改密、停用、角色变化立即让已签发的门户会话失效，失效时不返回新主体。
    erin_store.write_credentials("ou_erin", password_hash=hash_password(NEW_PASSWORD))
    lifecycle = LocalUserLifecycle(LocalUserStore(root))
    lifecycle.disable("alice", idempotency_key="portal_disable_alice_01")
    lifecycle.set_audit_group_membership("bob", in_audit_group=False)
    outcomes = {name: portal.introspect(principal) for name, principal in sessions.items()}
    assert {name: (status, body["active"], body["reason_code"], body["principal"])
            for name, (status, body) in outcomes.items()} == {
        "alice": (200, False, "ACCOUNT_DISABLED", None),
        "bob": (200, False, "REVISION_CHANGED", None),
        "erin": (200, False, "PASSWORD_CHANGED", None),
    }
    assert portal.verify("alice", PASSWORD)[1]["error_code"] == "ACCOUNT_DISABLED"
    status, body = portal.verify("bob", PASSWORD)
    assert status == 200 and body["principal"]["role"] == "user" and body["principal"]["read_only"] is False
    status, body = portal.verify("erin", NEW_PASSWORD)
    assert status == 200 and portal.introspect(body["principal"])[1]["active"] is True
    forged = {**body["principal"], "pwd_fp": "0" * portal_identity.PORTAL_PWD_FP_HEX_CHARS}
    assert portal.introspect(forged)[1]["reason_code"] == "PASSWORD_CHANGED"
    assert portal.introspect({**body["principal"], "auth_source": "admin"})[1]["reason_code"] == "PRINCIPAL_NOT_FOUND"
    set_admin_password(root, NEW_PASSWORD, old_password=_ADMIN_PASSWORD)
    assert portal.introspect(admin)[1]["reason_code"] == "PASSWORD_CHANGED"
    results = [(item["target"], item["result_code"]) for item in _audit(root)]
    assert ("dave", "AUTH_LOCKED_OUT") in results and ("boss", "ADMIN_CHANNEL_BOUND_FORBIDDEN") in results


# LLM: M1 门户复核建议（ADV-1/2/4/5）：本地账号失败节流与锁定、先验密再公开停用、第二因素限速附剩余秒数、
#   验证期间改密不签出新凭据指纹、未解析用户名不以原文入审计账、门户令牌验过一次后不再每请求 scrypt。
# 函数用途: 钉住本地账号门户核验的节流、顺序、并发改密栅栏、审计脱敏与令牌核验缓存。
def test_local_user_lockout_order_fences_audit_and_token_cache(portal, monkeypatch):
    root = portal.root
    create_user(root, "alice")
    create_user(root, "carl")
    create_user(root, "tina")

    # 本地账号按门户+账号分账：第 5 次失败起 429 并附剩余秒数，锁定期内正确密码也拒绝；别的账号不受牵连。
    codes = [portal.verify("alice", "Wrong-password-1") for _ in range(ADMIN_PASSWORD_MAX_FAILURES_COUNT)]
    assert [status for status, _ in codes[:-1]] == [401] * (ADMIN_PASSWORD_MAX_FAILURES_COUNT - 1)
    status, body = codes[-1]
    assert status == 429 and body["error_code"] == "AUTH_LOCKED_OUT" and body["retry_after_seconds"] > 0
    status, body = portal.verify("alice", PASSWORD)
    assert status == 429 and body["error_code"] == "AUTH_LOCKED_OUT"
    assert portal.verify("carl", PASSWORD)[0] == 200

    # 停用状态只在密码正确后公开。
    LocalUserLifecycle(LocalUserStore(root)).disable("carl", idempotency_key="portal_disable_carl_01")
    assert portal.verify("carl", "Wrong-password-1")[1]["error_code"] == "INVALID_CREDENTIALS"
    assert portal.verify("carl", PASSWORD)[1]["error_code"] == "ACCOUNT_DISABLED"

    # 第二因素限速：429 附剩余秒数（读原 TOTP 状态的失败窗口）。
    # 函数用途: 模拟原 MFA 链处于限速窗口。
    def limited(self, user_id, code=None):
        raise HostAPIError("TOTP_RATE_LIMITED", 429)

    with monkeypatch.context() as patch:
        patch.setattr(TotpSSOAuthService, "require_second_factor", limited)
        patch.setattr(TotpSSOAuthService, "rate_limit_remaining", lambda self, user_id: 120)
        status, body = portal.verify("tina", PASSWORD, totp_code="000000")
    assert (status, body["error_code"], body["retry_after_seconds"]) == (429, "TOTP_RATE_LIMITED", 120)
    _totp_write(root, "tina.json", {"failure_until": 1120, "failures": 10})
    assert TotpSSOAuthService(root, clock=lambda: 1000).rate_limit_remaining("tina") == 120
    assert TotpSSOAuthService(root, clock=lambda: 2000).rate_limit_remaining("tina") == 0

    # 验密之后、签出主体之前被改密：拒绝（PASSWORD_CHANGED），不给旧密码的登录签出新凭据的 pwd_fp。
    # 函数用途: 在第二因素检查处并发改掉本地账号密码。
    def reset_during_mfa(self, user_id, code=None):
        LocalUserLifecycle(LocalUserStore(root)).set_password(
            "tina", password=NEW_PASSWORD, idempotency_key="portal_reset_tina_01")

    with monkeypatch.context() as patch:
        patch.setattr(TotpSSOAuthService, "require_second_factor", reset_during_mfa)
        status, body = portal.verify("tina", PASSWORD)
    assert (status, body["error_code"]) == (401, "PASSWORD_CHANGED")
    assert portal.verify("tina", NEW_PASSWORD)[0] == 200
    real_verify_admin = portal_identity.verify_admin_password

    # 函数用途: 管理员验密成功后立即被改密。
    def admin_reset(home_root, password, **options):
        check = real_verify_admin(home_root, password, **options)
        set_admin_password(home_root, NEW_PASSWORD, old_password=_ADMIN_PASSWORD)
        return check

    with monkeypatch.context() as patch:
        patch.setattr(portal_identity, "verify_admin_password", admin_reset)
        status, body = portal.verify("admin", _ADMIN_PASSWORD)
    assert (status, body["error_code"]) == (401, "PASSWORD_CHANGED")
    assert portal.verify("admin", NEW_PASSWORD)[0] == 200

    # 未解析的用户名（可能是误填的密码）不以原文入账，只记带密钥摘要；现存账号仍记账号名。
    typed = "Typed-secret-in-username-9!"
    assert portal.verify(typed, "Wrong-password-1")[1]["error_code"] == "INVALID_CREDENTIALS"
    record = _audit(root)[-1]
    assert record["target"] is None and len(record["target_digest"]) == portal_identity.PORTAL_PWD_FP_HEX_CHARS
    assert typed not in portal_identity.portal_auth_audit_path(root).read_text(encoding="utf-8")
    assert ("alice", "AUTH_LOCKED_OUT") in [(item["target"], item["result_code"]) for item in _audit(root)]

    # 门户令牌：验过一次后按缓存放行（不再每请求 scrypt）；轮换与吊销立即生效。
    calls = []
    real_verify = portal_credentials.verify_password
    monkeypatch.setattr(portal_credentials, "verify_password",
                        lambda secret, hashed: calls.append(hashed) or real_verify(secret, hashed))
    with portal_credentials._VERIFIED_TOKENS_LOCK:
        portal_credentials._VERIFIED_TOKENS.clear()
    assert [portal.request(_STATUS)[0] for _ in range(3)] == [200, 200, 200] and len(calls) == 1
    rotated, _ = issue_portal_credential(root, "websoc", rotate=True)
    assert portal.request(_STATUS)[0] == 401
    portal.secrets.extend([rotated, rotated.split(".", 1)[1]])
    assert portal.request(_STATUS, headers={"X-My-Agent-Portal-Token": rotated})[0] == 200
    assert revoke_portal_credential(root, "websoc") is True
    assert portal.request(_STATUS, headers={"X-My-Agent-Portal-Token": rotated})[0] == 401


# 函数用途: 正确密码的 scrypt（账本锁外）进行中被并发失败推到锁定时，成功登记读到锁定余量即 429，不签出主体。
def test_local_user_lockout_raised_during_password_check_refuses_success(portal, monkeypatch):
    create_user(portal.root, "dora")
    real = portal_identity.verify_password

    # 函数用途: 在验密期间模拟同一门户+账号的并发错误尝试触发锁定。
    def racing(password, password_hash):
        for _ in range(ADMIN_PASSWORD_MAX_FAILURES_COUNT):
            portal_identity._local_user_attempt(portal.root, "portal-auth:websoc:dora", False)
        return real(password, password_hash)

    monkeypatch.setattr(portal_identity, "verify_password", racing)
    status, body = portal.verify("dora", PASSWORD)
    assert status == 429 and body["error_code"] == "AUTH_LOCKED_OUT" and body["retry_after_seconds"] > 0


# 函数用途: 本地账号启用第二因素后，只给密码的核验失败关闭，不绕过原 MFA。
def test_local_user_second_factor_is_not_bypassed(portal, monkeypatch):
    create_user(portal.root, "alice")
    calls = []

    def require(self, user_id, code=None):
        calls.append((user_id, code))
        if code != "123456":
            raise HostAPIError("TOTP_REQUIRED" if code is None else "TOTP_INVALID", 401)

    monkeypatch.setattr(TotpSSOAuthService, "require_second_factor", require)
    status, body = portal.verify("alice", PASSWORD)
    assert (status, body["error_code"]) == (401, "TOTP_REQUIRED") and "totp_code" in body["message"]
    assert portal.verify("alice", PASSWORD, totp_code="000000")[1]["error_code"] == "TOTP_INVALID"
    assert portal.verify("alice", PASSWORD, totp_code="123456")[0] == 200
    assert calls == [("alice", None), ("alice", "000000"), ("alice", "123456")]


# 函数用途: 门户凭据、传输与请求格式门在读取正文前失败关闭；宿主 Gateway 凭据不能代替门户令牌。
def test_portal_credential_transport_and_request_gates(portal, monkeypatch):
    reads = []
    original = portal_auth_http._json_body
    monkeypatch.setattr(portal_auth_http, "_json_body",
                        lambda *args: reads.append(args[0].path) or original(*args))
    body = {"username": "admin", "password": _ADMIN_PASSWORD, "client_ip": _CLIENT_IP}
    from agent_py_agent.agent.gateway_parts.local_client_token import load_local_client_credential

    g1 = {"X-Gateway-Token": load_local_client_credential(portal.root), "X-User-Id": "admin", "X-Channel": "cli"}
    for headers in ({}, {"X-My-Agent-Portal-Token": "websoc.not-the-secret"}, g1,
                    {"X-My-Agent-Portal-Token": "other." + portal.token.split(".", 1)[1]}):
        status, error = portal.request(_VERIFY, body, headers=headers)
        assert (status, error["error_code"]) == (401, "PORTAL_AUTH_REQUIRED"), headers
        assert portal.request(_STATUS, headers=headers)[0] == 401
    status, error = portal.request(_VERIFY, body, headers={"X-My-Agent-Portal-Token": portal.token,
                                                         "Origin": "https://portal.example"})
    assert (status, error["error_code"]) == (403, "PORTAL_ORIGIN_FORBIDDEN")
    assert reads == []

    for invalid in ({**body, "portal_id": "spoofed"}, {"username": "admin", "password": _ADMIN_PASSWORD},
                    {**body, "client_ip": "not-an-ip"}, {**body, "username": "x" * 200}, {**body, "password": 7}):
        status, error = portal.request(_VERIFY, invalid)
        assert (status, error["error_code"]) == (400, "PORTAL_AUTH_REQUEST_INVALID"), invalid
    status, error = portal.request(_INTROSPECT, {"owner_id": "local/main", "username": "admin", "auth_source": "ldap",
                                                 "revision": 1, "pwd_fp": "ab"})
    assert (status, error["error_code"]) == (400, "PORTAL_AUTH_REQUEST_INVALID")
    assert portal.request("/portal-auth/verify-password", method="GET")[0] == 404

    revoke_portal_credential(portal.root, "websoc")
    assert portal.request(_STATUS)[1]["error_code"] == "PORTAL_AUTH_REQUIRED"
    failed = [item for item in _audit(portal.root) if item["result_code"] == "PORTAL_AUTH_REQUIRED"]
    assert failed and all(item["portal_id"] is None for item in failed)

    # 跨主机明文连接一律 403；回环或直接 TLS 才继续核门户令牌。
    headers = Message()
    headers["X-My-Agent-Portal-Token"] = portal.token
    remote = SimpleNamespace(client_address=("192.0.2.10", 40000), connection=object(), headers=headers)
    with pytest.raises(portal_identity.PortalAuthError) as refused:
        portal_auth_http._authorize(remote, portal.root)
    assert (refused.value.status, refused.value.code) == (403, "PORTAL_TRANSPORT_FORBIDDEN")


# 函数用途: CLI 签发的令牌只显示一次；列表、文件与轮换后的旧令牌都不能再取回或使用明文。
def test_cli_issues_rotates_and_revokes_portal_tokens(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("agent_py_agent.cli.admin_identity_commands._local_admin_home", lambda args: tmp_path)
    run = credential_commands.cmd_portal_credentials

    assert run(SimpleNamespace(credentials_action="portal-create", portal_id="websoc", json=True)) == 0
    created = json.loads(capsys.readouterr().out)
    token = created["token"]
    assert token.startswith("websoc.") and created["portal"]["revision"] == 1
    assert run(SimpleNamespace(credentials_action="portal-create", portal_id="websoc", json=False)) == 1
    assert "PORTAL_CREDENTIAL_EXISTS" in capsys.readouterr().out
    assert run(SimpleNamespace(credentials_action="portal-list", portal_id=None, json=True)) == 0
    listing = capsys.readouterr().out
    assert token.split(".", 1)[1] not in listing and json.loads(listing)["portals"][0]["portal_id"] == "websoc"
    stored = (tmp_path / "config" / "portal-credentials.json").read_text(encoding="utf-8")
    assert token.split(".", 1)[1] not in stored and "scrypt$" in stored

    assert run(SimpleNamespace(credentials_action="portal-rotate", portal_id="websoc", json=False)) == 0
    rotated = capsys.readouterr().out.strip().splitlines()[-1]
    from agent_py_agent.agent.user_space.portal_credentials import authenticate_portal_token

    assert authenticate_portal_token(tmp_path, token) is None
    assert authenticate_portal_token(tmp_path, rotated) == "websoc"
    assert run(SimpleNamespace(credentials_action="portal-revoke", portal_id="websoc", json=False)) == 0
    assert authenticate_portal_token(tmp_path, rotated) is None
    assert run(SimpleNamespace(credentials_action="portal-revoke", portal_id="websoc", json=False)) == 1
    assert run(SimpleNamespace(credentials_action="portal-create", portal_id="Bad Id", json=False)) == 1
    assert "PORTAL_ID_INVALID" in capsys.readouterr().out


# LLM: 普通池的两个 worker 都被长请求占住（模拟长回合），门户接口仍由控制执行池即时作答；放行后普通请求正常结束。
# 函数用途: 证明 /portal-auth/* 不排在普通车道长请求之后。
def test_portal_auth_stays_fast_while_general_lane_is_saturated(portal, monkeypatch):
    create_user(portal.root, "alice")
    assert portal.server.server._request_executor._max_workers == 2 and portal.server.server._lanes is not None
    release, entered = threading.Event(), threading.Semaphore(0)

    def long_turn(handler, server):
        entered.release()
        release.wait(30)
        handler._send_json(200, {"ok": True, "slow": True})

    monkeypatch.setattr(feishu_oauth_service, "handle_feishu_oauth_callback", long_turn)
    results = []

    def general_request():
        results.append(portal.request("/feishu/oauth/callback?state=x", headers={}))

    threads = [threading.Thread(target=general_request) for _ in range(2)]
    try:
        for thread in threads:
            thread.start()
        for _ in threads:
            assert entered.acquire(timeout=10)
        timings = []
        for call in (lambda: portal.request(_STATUS), lambda: portal.verify("alice", PASSWORD),
                     lambda: portal.verify("admin", _ADMIN_PASSWORD)):
            started = time.monotonic()
            status, body = call()
            timings.append(time.monotonic() - started)
            assert status == 200, body
        principal = portal.verify("alice", PASSWORD)[1]["principal"]
        # 并发一批门户请求（不超过控制车道的在途上限），仍全部在普通池占满期间完成。
        burst = (lambda: portal.introspect(principal), lambda: portal.verify("alice", PASSWORD),
                 lambda: portal.verify("admin", _ADMIN_PASSWORD), lambda: portal.request(_STATUS))
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=len(burst)) as pool:
            answers = list(pool.map(lambda call: call(), burst))
        timings.append(time.monotonic() - started)
        assert [status for status, _ in answers] == [200] * len(burst), answers
        assert answers[0][1]["active"] is True
        assert max(timings) < 5.0, timings
        assert not results and all(thread.is_alive() for thread in threads)
    finally:
        release.set()
        for thread in threads:
            thread.join(15)
    assert [status for status, _ in results] == [200, 200]


# 函数用途: 让飞书慢验密在核验期间先执行一次身份变更，再按原实现验密；返回已触发的 open_id 列表。
def _race_feishu_password_check(monkeypatch, change):
    real = user_auth._unlock_feishu_user
    fired = []

    # 函数用途: 第一次验密前执行变更，其余透传原实现。
    def racing(root, uid, password, *, expected, verify_only=False):
        if not fired:
            fired.append(uid)
            change()
        return real(root, uid, password, expected=expected, verify_only=verify_only)

    monkeypatch.setattr(user_auth, "_unlock_feishu_user", racing)
    return fired


# 函数用途: 读取飞书账号在共享私聊锁库失败退避账中的失败次数与剩余锁定秒数。
def _feishu_failure_ledger(root, uid):
    service = UnlockService(SessionLockStore.open_existing(root))
    failures, _deadline = service.store.unlock_failure_state(uid, boot_id=service._boot_id, now=service._monotonic())
    return failures, service.lockout_remaining(uid)


# LLM: Q10：飞书慢验密期间账号被绑定为管理员、owner 被停用或身份绑定换代（改绑到另一 owner）时，门户不能用验密前
#   读到的有效凭据出具可写主体：验密后经同一权威读口重读并比对，按合同既有码拒绝（403 绑定管理员 / 403 停用 /
#   401 PASSWORD_CHANGED），不返回主体；密码已验对，这次拒绝不计入失败退避账；旧主体的复核同样失效。身份未变时照常成功。
# 函数用途: 验证飞书门户核验在验密后按当前有效身份复核。
@pytest.mark.parametrize("change, expected, reason", [
    ("admin_binding", (403, "ADMIN_CHANNEL_BOUND_FORBIDDEN"), "ADMIN_CHANNEL_BOUND_FORBIDDEN"),
    ("owner_disabled", (403, "ACCOUNT_DISABLED"), "ACCOUNT_DISABLED"),
    ("rebound_owner", (401, "PASSWORD_CHANGED"), None),
    ("unchanged", (200, None), "ACTIVE"),
])
def test_feishu_verify_rereads_identity_changed_during_password_check(portal, monkeypatch, change, expected, reason):
    root = portal.root
    home, _store = _feishu(root, "ou_gwen", "gwen")
    feishu_user(root, "ou_merged")
    status, body = portal.verify("gwen", PASSWORD)
    assert status == 200, body
    before = body["principal"]
    assert before["can_write"] is True

    # 函数用途: 在验密期间执行本用例的身份变更。
    def mutate():
        if change == "admin_binding":
            bind_admin_channel_identity(root, "feishu", "ou_gwen")
        elif change == "owner_disabled":
            (home.home_dir / "owner_status.json").write_text(json.dumps({"status": "disabled"}), encoding="utf-8")
        elif change == "rebound_owner":
            row = {"schema_version": "provider-identity.v1", "provider": "feishu", "provider_subject_id": "ou_gwen",
                   "owner_kind": "user", "owner_id": "ou_merged", "display_name": "同名", "status": "active"}
            with (root / "identity/provider_identity/feishu.jsonl").open("a") as handle:
                handle.write(json.dumps(row) + "\n")

    fired = _race_feishu_password_check(monkeypatch, mutate)
    status, body = portal.verify("gwen", PASSWORD)
    assert fired == ["ou_gwen"]
    assert _feishu_failure_ledger(root, "ou_gwen") == (0, 0.0)
    if change == "unchanged":
        assert status == 200 and body["principal"] == before
    else:
        assert (status, body["error_code"]) == expected, body
        assert body["ok"] is False and "principal" not in body
    status, body = portal.introspect(before)
    assert status == 200
    assert body["active"] is (change == "unchanged")
    if reason is not None:
        assert body["reason_code"] == reason
    # 对照：真正的错误密码仍计入同一失败退避账（证明上面的读数不是空读）。
    assert portal.verify("gwen", "Wrong-password-1")[1]["error_code"] == "INVALID_CREDENTIALS"
    assert _feishu_failure_ledger(root, "ou_gwen")[0] == 1
