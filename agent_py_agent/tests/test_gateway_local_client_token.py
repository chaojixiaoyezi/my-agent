"""G1：只用临时数据根和随机端口传输替身，不读真实 secrets。

本片验证持久凭据、私有权限、启动硬门和宿主隐藏路径声明；不把路径声明
当成实际 Seatbelt/bwrap 隔离证据，也不为 Full Access 或旧开关提供凭据旁路。
"""
from __future__ import annotations

import json
import os
import re
import stat
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.auth.manager import AuthManager
from agent_py_agent.agent.auth.middleware import AuthMiddleware
from agent_py_agent.agent.gateway_parts import http_service, local_client_token
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
    GatewayLocalCredentialRequired,
)
from agent_py_agent.agent.gateway_parts.local_client_token import (
    LocalClientCredentialError,
    ensure_local_client_credential,
    load_local_client_credential,
    local_client_credential_path,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.plugin_sandbox import plugin_sandbox_spec
from agent_py_agent.agent.tooling.shell import _subprocess_text_env
from agent_py_agent.agent.user_space.home_layout import home_paths


def _credential_path(root):
    return local_client_credential_path(root)


def _agent(root):
    return SimpleNamespace(home_paths=home_paths(root))


def test_missing_creates_private_credential_and_restart_reuses(tmp_path, monkeypatch):
    token = ensure_local_client_credential(tmp_path)
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
    path = _credential_path(tmp_path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    before = path.read_bytes(), path.stat().st_mtime_ns
    monkeypatch.setattr(local_client_token, "secrets", SimpleNamespace(token_urlsafe=lambda _: pytest.fail("不得轮换")), raising=False)
    assert ensure_local_client_credential(tmp_path) == token
    assert load_local_client_credential(tmp_path) == token
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_concurrent_ensure_only_generates_once(tmp_path):
    with ThreadPoolExecutor(max_workers=4) as pool:
        tokens = list(pool.map(ensure_local_client_credential, [tmp_path] * 8))
    assert tokens[0] and len(set(tokens)) == 1
    assert load_local_client_credential(tmp_path) == tokens[0]


def test_read_missing_has_reason_without_creating(tmp_path):
    with pytest.raises(LocalClientCredentialError) as caught:
        load_local_client_credential(tmp_path)
    assert caught.value.reason_code == "LOCAL_CLIENT_CREDENTIAL_MISSING"
    assert not (tmp_path / "secrets").exists()


@pytest.mark.parametrize("target,mode", [("file", 0o644), ("directory", 0o755)])
def test_read_rejects_permissions_without_repair_or_rotation(tmp_path, target, mode):
    token = ensure_local_client_credential(tmp_path)
    assert token
    path = _credential_path(tmp_path)
    (path if target == "file" else path.parent).chmod(mode)
    with pytest.raises(LocalClientCredentialError) as caught:
        load_local_client_credential(tmp_path)
    assert caught.value.reason_code == "LOCAL_CLIENT_CREDENTIAL_PERMISSIONS"
    with pytest.raises(LocalClientCredentialError):
        ensure_local_client_credential(tmp_path)
    assert path.read_text().strip() == token
    assert token not in str(caught.value)


@pytest.mark.parametrize("content", [b"", b"bad", b"\xff", b"a" * 4096])
def test_read_corrupt_has_separate_reason_and_never_echoes(tmp_path, content):
    path = _credential_path(tmp_path)
    path.parent.mkdir(mode=0o700)
    path.write_bytes(content)
    path.chmod(0o600)
    with pytest.raises(LocalClientCredentialError) as caught:
        load_local_client_credential(tmp_path)
    assert caught.value.reason_code == "LOCAL_CLIENT_CREDENTIAL_INVALID"
    assert path.read_bytes() == content, "客户端只读，不能替宿主换凭据"
    token = ensure_local_client_credential(tmp_path)
    assert load_local_client_credential(tmp_path) == token == ensure_local_client_credential(tmp_path)
    assert path.stat().st_mode & 0o777 == 0o600


def test_read_rejects_symlink(tmp_path):
    token = ensure_local_client_credential(tmp_path)
    assert token
    path = _credential_path(tmp_path)
    target = tmp_path / "elsewhere"
    path.replace(target)
    path.symlink_to(target)
    with pytest.raises(LocalClientCredentialError) as caught:
        load_local_client_credential(tmp_path)
    assert caught.value.reason_code == "LOCAL_CLIENT_CREDENTIAL_INVALID"


def test_plugin_hidden_paths_include_credential_and_directory(tmp_path):
    home = tmp_path / "owners" / "local" / "main"
    spec = plugin_sandbox_spec(cwd=home, data_dir=home / "plugin-data", owner_home=home)
    assert _credential_path(tmp_path) in spec.hidden_paths
    # Linux H2 只盖目录；不能只登记文件却让 bwrap 忽略。
    assert tmp_path / "secrets" in spec.hidden_paths


@pytest.mark.parametrize("owner_scoped", [False, True])
def test_credential_never_enters_model_environment(tmp_path, monkeypatch, owner_scoped):
    monkeypatch.setattr(os, "environ", {"PATH": "/bin", "LANG": "C.UTF-8"})
    token = ensure_local_client_credential(tmp_path)
    assert token
    env = _subprocess_text_env(tmp_path if owner_scoped else None, sandboxed=True)
    assert token not in json.dumps(env)
    assert "GATEWAY_TOKEN" not in " ".join(env)


def test_start_hook_uses_canonical_root_and_restart_does_not_delete(tmp_path, monkeypatch, caplog):
    from agent_py_agent.tests._gateway_status_sampling import sample_status_once

    root = tmp_path / "data-root"
    agent = _agent(root)
    paths = gateway_paths_from_root(tmp_path / "separate-queue")
    class Listener:
        server_address = ("127.0.0.1", 0)
        def serve_forever(self):
            pass
        def shutdown(self):
            pass
        def server_close(self):
            pass
    monkeypatch.setattr(http_service, "GatewayBoundedHTTPServer", lambda *_: Listener())
    monkeypatch.setattr(http_service, "update_json_file_atomic", lambda *_: None)
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent))
    server.start()
    try:
        assert _credential_path(root).is_file()
        spec = plugin_sandbox_spec(
            cwd=agent.home_paths.owner_home_dir,
            data_dir=agent.home_paths.owner_home_dir / "plugin-data",
            owner_home=agent.home_paths.owner_home_dir,
        )
        assert _credential_path(root) in spec.hidden_paths
        token = load_local_client_credential(root)
        responses = []
        handler = SimpleNamespace(_send_json=lambda status, body: responses.append((status, body)))
        sample_status_once(handler, server)
        assert responses[-1][0] == 200
        assert token not in json.dumps(responses)
        assert token not in caplog.text
    finally:
        server.stop()
    server.start()
    try:
        assert load_local_client_credential(root) == token
    finally:
        server.stop()



@pytest.mark.parametrize("damage,expected_reason", [
    ("symlink", "LOCAL_CLIENT_CREDENTIAL_INVALID"),
    ("file_mode", "LOCAL_CLIENT_CREDENTIAL_PERMISSIONS"),
    ("dir_mode", "LOCAL_CLIENT_CREDENTIAL_PERMISSIONS"),
])
def test_unavailable_credential_refuses_start_with_reason_without_rotation(tmp_path, damage, expected_reason):
    # G1 必须有效；坏凭据在绑定监听器前拒绝，保留安全原因码，文件不覆盖、不轮换。
    root = tmp_path / "data-root"
    ensure_local_client_credential(root)
    path = _credential_path(root)
    if damage == "symlink":
        path.replace(tmp_path / "elsewhere")
        path.symlink_to(tmp_path / "elsewhere")
    elif damage == "file_mode":
        path.chmod(0o644)
    else:
        path.parent.chmod(0o755)
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    agent = _agent(root)
    server = GatewayHTTPServer(0, gateway_paths_from_root(tmp_path / "queue"),
                               params=GatewayHTTPServerParams(agent=agent))
    for _restart in range(2):
        with pytest.raises(GatewayLocalCredentialRequired) as caught:
            server.start()
        assert caught.value.reason_code == expected_reason
        assert server.server is None
        assert server.local_credential_status == f"unavailable:{expected_reason}"
        server.stop()

    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_agent_contract_violation_refuses_listener_with_structured_reason(tmp_path, monkeypatch):
    # 真 Agent 必须有 home_paths；坏合同不能伪装成普通的数据根降级。
    monkeypatch.setattr(http_service.GatewayHTTPHandler, "_handle_result",
                        lambda handler: handler._send_json(200, {"ok": True}))
    middleware = AuthMiddleware(AuthManager(admin_user_id="admin", auth_enabled=True))
    server = GatewayHTTPServer(0, gateway_paths_from_root(tmp_path / "queue"),
                               params=GatewayHTTPServerParams(agent=SimpleNamespace(), auth_middleware=middleware))
    with pytest.raises(GatewayLocalCredentialRequired) as caught:
        server.start()
    assert caught.value.reason_code == "agent_contract"
    assert server.local_credential_status == "unavailable:agent_contract"
    assert middleware.has_gateway_credential({}) is False
    assert server.server is None
    assert middleware.uncredentialed_loopback_snapshot() == {}
    server.stop()


def test_authenticated_agent_none_refuses_start_without_inventing_data_root(tmp_path, monkeypatch):
    # 没有 Agent 就没有受信 home_paths 根，即使队列路径看似生产布局也不据此写凭据。
    monkeypatch.setattr(http_service.GatewayHTTPHandler, "_handle_result",
                        lambda handler: handler._send_json(200, {"ok": True}))
    middleware = AuthMiddleware(AuthManager(admin_user_id="admin", auth_enabled=True))
    root = tmp_path / "data-root"
    gateway_root = root / "owners" / "local" / "main" / "workspace" / "runtime" / "services" / "gateway"
    server = GatewayHTTPServer(0, gateway_paths_from_root(gateway_root),
                               params=GatewayHTTPServerParams(agent=None, auth_middleware=middleware))
    with pytest.raises(GatewayLocalCredentialRequired) as caught:
        server.start()
    assert caught.value.reason_code == "LOCAL_CLIENT_CREDENTIAL_NO_DATA_ROOT"
    assert server.local_credential_status == "unavailable:LOCAL_CLIENT_CREDENTIAL_NO_DATA_ROOT"
    assert server.server is None
    assert middleware.uncredentialed_loopback_snapshot() == {}
    server.stop()

    assert not list(root.rglob("gateway-local-client-token"))


def test_n2_root_mismatch_with_derived_data_root_is_agent_contract(tmp_path, monkeypatch):
    # N2（luna4 G1 加固，9b 指出无用例）：home_paths.root 与由 owner_home_dir 推出的数据根不一致时，
    # 必须报合同违反，且两边 secrets/ 都不写任何凭据（不能悄悄按其中一边落盘）。
    monkeypatch.setattr(http_service.GatewayHTTPHandler, "_handle_result",
                        lambda handler: handler._send_json(200, {"ok": True}))
    data_root = tmp_path / "data-root"
    owner_home = data_root / "owners" / "local" / "main"
    owner_home.mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    agent = SimpleNamespace(home_paths=SimpleNamespace(root=elsewhere, owner_home_dir=owner_home))
    server = GatewayHTTPServer(0, gateway_paths_from_root(tmp_path / "queue"),
                               params=GatewayHTTPServerParams(agent=agent))
    with pytest.raises(GatewayLocalCredentialRequired) as caught:
        server.start()
    assert caught.value.reason_code == "agent_contract"
    assert server.server is None
    server.stop()

    assert not (data_root / "secrets").exists()
    assert not (elsewhere / "secrets").exists()


def test_n4_unresolvable_data_root_is_unavailable_and_writes_nothing(tmp_path, monkeypatch):
    # N4（luna4 G1 加固，9b 指出无用例）：owner home 不在任何 owners/ 布局下时推不出数据根，
    # 必须不可用且一个凭据文件都不写——不得退回 home_paths.root（那样凭据会落到插件沙箱不隐藏的位置）。
    monkeypatch.setattr(http_service.GatewayHTTPHandler, "_handle_result",
                        lambda handler: handler._send_json(200, {"ok": True}))
    root = tmp_path / "not-a-owner-layout"
    root.mkdir()
    agent = SimpleNamespace(home_paths=SimpleNamespace(root=root, owner_home_dir=root / "somewhere"))
    server = GatewayHTTPServer(0, gateway_paths_from_root(tmp_path / "queue"),
                               params=GatewayHTTPServerParams(agent=agent))
    with pytest.raises(GatewayLocalCredentialRequired) as caught:
        server.start()
    assert caught.value.reason_code == "LOCAL_CLIENT_CREDENTIAL_NO_DATA_ROOT"
    assert server.server is None
    server.stop()

    assert not list(root.rglob("gateway-local-client-token"))


def test_ensure_rejects_secrets_directory_symlink_without_writing(tmp_path):
    root = tmp_path / "data-root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    (root / "secrets").symlink_to(outside, target_is_directory=True)

    caught = None
    try:
        ensure_local_client_credential(root)
    except LocalClientCredentialError as exc:
        caught = exc

    assert list(outside.iterdir()) == []
    assert caught is not None
    assert caught.reason_code == "LOCAL_CLIENT_CREDENTIAL_INVALID"


@pytest.mark.parametrize("content", [b"", b"half-of-a-token"])
def test_a_damaged_credential_is_replaced_at_start_and_running_clients_go_on(tmp_path, content):
    """断电后凭据文件可能是空的或半截：谁都用不了它，服务换一份新的照常启动，已经开着的客户端下一次发送就用新的。"""
    from agent_py_agent.agent.gateway_parts.client_credentials import GatewayClientCredentials

    root = tmp_path / "data-root"
    old = ensure_local_client_credential(root)
    client = GatewayClientCredentials(root)
    assert client.headers() == {"X-Gateway-Token": old}
    _credential_path(root).write_bytes(content)
    server = GatewayHTTPServer(0, gateway_paths_from_root(tmp_path / "queue"),
                               params=GatewayHTTPServerParams(agent=_agent(root)))
    server.start()
    try:
        new = load_local_client_credential(root)
        assert new != old and client.headers() == {"X-Gateway-Token": new}
    finally:
        server.stop()
