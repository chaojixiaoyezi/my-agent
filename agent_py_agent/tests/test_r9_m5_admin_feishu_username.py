"""通过原 SQLite 账号、CLI、管理员工具及会话控制验证飞书账号名兜底。"""
from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.gateway_parts.control_service import (
    GatewayControlScope,
    execute_gateway_conversation_control,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.users_control_service import execute_users_direct
from agent_py_agent.agent.session_lock.store import SessionLockStore
from agent_py_agent.agent.tooling.admin_controls_tool import AdminControlsTool
from agent_py_agent.agent.user_space.admin_channel_identity import bind_admin_channel_identity
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.identity_store import (
    ProviderIdentityRecord,
)
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.cli.parser import build_parser
from agent_py_agent.tests.support.home_records import seed_provider_identity

_UID = "ou_example_001"
_FEISHU = OwnerIdentity.provider_user("feishu", _UID)


@pytest.fixture
def homes(tmp_path):
    root = home_paths(tmp_path)
    admin = home_paths_with_owner(root, resolve_owner_home(tmp_path, OwnerIdentity.local_main()))
    user = home_paths_with_owner(root, resolve_owner_home(tmp_path, _FEISHU))
    user.owner_home_dir.mkdir(parents=True)
    return admin, user


def _store(admin):
    store = SessionLockStore(admin.root / "session_lock/private_chat_locks.db")
    store.set_password_hash(_UID, "private-fixture-hash", now=30.0)
    return store


def _cli(capsys, *args):
    parsed = build_parser().parse_args(["credentials", *args, "--json"])
    exit_code = parsed.func(parsed)
    report = json.loads(capsys.readouterr().out)
    return exit_code, report


def _gateway(agent, text, owner):
    command = parse_conversation_control(text)
    paths = gateway_paths_from_root(agent.home_paths.root / "gateway")
    return execute_gateway_conversation_control(
        agent, paths, command, GatewayControlScope("actor", "feishu", "session", resolved_owner=owner),
    )


def test_cli_gateway_admin_tool_share_feishu_alias(homes, monkeypatch, capsys):
    admin, _ = homes
    store = _store(admin)
    monkeypatch.setenv("MY_AGENT_HOME", str(admin.root))
    agent = SimpleNamespace(home_paths=admin)
    exit_code, report = _cli(capsys, "feishu-bind", _UID, "Alice.Example")
    assert exit_code == 0 and report["account_source"] == "feishu"
    assert report["owner_id"] == f"providers/feishu/users/{_UID}"
    assert report["open_id"] == _UID and report["login_username"].casefold() == "alice.example"
    assert store.user_id_for_login_username("ALICE.EXAMPLE") == _UID
    info = _gateway(agent, f"/users feishu-info {_UID}", OwnerIdentity.local_main()).to_dict()
    assert info["ok"] and info["details"]["login_username"] == report["login_username"]
    assert "private-fixture-hash" not in json.dumps(info)
    tool = AdminControlsTool(agent)
    bound = tool.execute({"action": "set_feishu_login_username", "open_id": _UID,
                          "login_username": "Second"})
    assert bound.ok and json.loads(bound.output)["login_username"].casefold() == "second"
    cleared = _gateway(agent, f"/users feishu-clear {_UID}", OwnerIdentity.local_main())
    assert cleared.ok and cleared.details["login_username"] is None
    tool_info = tool.execute({"action": "get_feishu_login_username", "open_id": _UID})
    assert tool_info.ok and json.loads(tool_info.output)["login_username"] is None
    assert store.password_hash(_UID) == "private-fixture-hash" and store.last_activity(_UID) == 30.0
    assert not list((admin.root / "local_users").glob("*.json"))


def test_read_does_not_create_missing_store_and_write_needs_password(homes, monkeypatch, capsys):
    admin, _ = homes
    monkeypatch.setenv("MY_AGENT_HOME", str(admin.root))
    exit_code, report = _cli(capsys, "feishu-info", _UID)
    assert exit_code == 0 and report["login_username"] is None and not report["has_password"]
    exit_code, report = _cli(capsys, "feishu-bind", _UID, "alice")
    assert exit_code == 1 and report["error_code"] == "PASSWORD_NOT_CONFIGURED"
    assert report["effect_outcome"] == "not_started"
    assert not (admin.root / "session_lock").exists()


def test_untrusted_actor_and_invalid_parameters_never_write(homes):
    admin, user = homes
    store = _store(admin)
    agent = SimpleNamespace(home_paths=admin)
    untrusted = SimpleNamespace(home_paths=user)
    text = f"/users feishu-bind {_UID} alice"
    command = parse_conversation_control(text)
    assert execute_users_direct(untrusted, command).error_code == "COMMAND_ADMIN_REQUIRED"
    assert _gateway(agent, text, _FEISHU).error_code == "COMMAND_ADMIN_REQUIRED"
    request = {"action": "set_feishu_login_username", "open_id": _UID, "login_username": "alice"}
    assert AdminControlsTool(untrusted).execute(request).error_code == "ADMIN_CONTROL_DENIED"
    subagent = SimpleNamespace(home_paths=admin, tools=SimpleNamespace(owner_type="subagent"))
    assert AdminControlsTool(subagent).execute(request).error_code == "ADMIN_CONTROL_DENIED"
    tool = AdminControlsTool(agent)
    invalid = tool.execute(dict(request, owner_id="local/main"))
    assert invalid.error_code == "TOOL_INVALID_ARGUMENTS" and invalid.effect_outcome == "not_started"
    unknown = tool.execute(dict(request, action="unknown"))
    assert not unknown.ok
    invalid_command = parse_conversation_control(f"{text} extra")
    assert not invalid_command.valid and not execute_users_direct(agent, invalid_command).ok
    missing = execute_users_direct(agent, parse_conversation_control("/users feishu-bind ou_missing alice"))
    assert missing.error_code == "OWNER_IDENTITY_NOT_FOUND"
    assert store.login_username(_UID) is None


def test_credential_database_symlink_and_admin_identity_are_rejected(homes):
    admin, _ = homes
    agent = SimpleNamespace(home_paths=admin)
    outside = admin.root / "outside.db"
    outside.write_text("database stand-in")
    session_dir = admin.root / "session_lock"
    session_dir.mkdir()
    (session_dir / "private_chat_locks.db").symlink_to(outside)
    command = parse_conversation_control(f"/users feishu-bind providers/feishu/users/{_UID} alice")
    report = execute_users_direct(agent, command)
    assert report.error_code == "STORE_UNAVAILABLE"
    assert report.details["effect_outcome"] == "not_started"
    assert outside.read_text() == "database stand-in"
    bind_admin_channel_identity(admin.root, "feishu", _UID)
    assert execute_users_direct(agent, command).error_code == "ADMIN_OWNER_FORBIDDEN"


def test_exact_open_id_cannot_change_another_bound_owner(homes):
    admin, _ = homes
    store = _store(admin)
    seed_provider_identity(admin, ProviderIdentityRecord("feishu", _UID, "user", "ou_other"))
    command = parse_conversation_control(f"/users feishu-bind {_UID} alice")
    result = execute_users_direct(SimpleNamespace(home_paths=admin), command)
    assert result.error_code == "IDENTITY_OWNER_MISMATCH"
    assert store.login_username(_UID) is None


def test_gateway_http_feishu_username_round_trip(homes, monkeypatch):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths
    from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent

    admin, _ = homes
    monkeypatch.setenv("MY_AGENT_HOME", str(admin.root))
    agent = SimpleAgent(AgentConfig(model_backend="echo"), admin.root)
    store = _store(admin)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent))
    server.start()
    try:
        config = AgentConfig(gateway_port=server.server.server_address[1])
        client = GatewayChatClientAgent(None, config, admin.root, [admin.root], agent.home_paths)
        for operation, alias in (("bind", "wire.user"), ("info", None), ("clear", None)):
            suffix = f" {alias}" if alias else ""
            status, body = client.post_gateway_json("/control", {
                "conversation_id": "admin-test",
                "command": f"/users feishu-{operation} {_UID}{suffix}",
                "metadata": {"message_id": f"feishu-username-{operation}"},
            }, timeout=6)
            assert status == 200 and body["ok"], body
            expected = "wire.user" if operation in {"bind", "info"} else None
            assert body["details"]["login_username"] == expected
            assert store.login_username(_UID) == expected
    finally:
        server.stop()


def test_managed_target_aliases_and_public_views(homes, monkeypatch, capsys):
    admin, user = homes
    store = _store(admin)
    store.write_credentials(_UID, login_username="Alice.Example", require_existing=True)
    seed_provider_identity(admin, ProviderIdentityRecord("feishu", _UID, "user", _UID, display_name="Alice Example"))
    agent = SimpleNamespace(home_paths=admin)
    tool = AdminControlsTool(agent)
    expected = {
        "owner_id": user.owner_id, "display_name": "Alice Example",
        "open_id": _UID, "login_username": "alice.example",
    }
    for target in (user.owner_id, _UID, "ALICE.EXAMPLE", "Alice Example"):
        for action in ("get", "list_owners", "set"):
            params = {"action": action, "owner_id": target}
            if action == "set":
                params["controls"] = {"decision_model_allowed": False}
            result = tool.execute(params)
            assert result.ok, result
            report = json.loads(result.output)
            row = report["owners"][0] if action == "list_owners" else report["owner"]
            assert {key: row[key] for key in expected} == expected
            assert "private-fixture-hash" not in result.output
            assert str(admin.root) not in result.output
    all_owners = tool.execute({"action": "list_owners"})
    assert all_owners.ok and any(row.get("display_name") == "Alice Example"
                                for row in json.loads(all_owners.output)["owners"])

    monkeypatch.setenv("MY_AGENT_HOME", str(admin.root))
    exit_code, report = _cli(capsys, "feishu-info", "Alice Example")
    assert exit_code == 0 and {key: report[key] for key in expected} == expected
    with_quotes = parse_conversation_control('/users feishu-bind "Alice Example" renamed')
    assert with_quotes.valid and with_quotes.name == "Alice Example"
    marked = execute_users_direct(agent, with_quotes)
    assert marked.ok and marked.details["login_username"] == "renamed"
    cleared = tool.execute({"action": "clear_feishu_login_username", "owner_id": "RENAMED"})
    assert cleared.ok and store.login_username(_UID) is None


def test_ambiguous_display_name_prevents_mutating_any_owner(homes, monkeypatch, capsys):
    admin, user = homes
    other_id = "ou_example_002"
    other = resolve_owner_home(admin.root, OwnerIdentity.provider_user("feishu", other_id))
    other.home_dir.mkdir(parents=True)
    store = _store(admin)
    store.set_password_hash(other_id, "other-private-hash")
    for uid, alias in ((_UID, "first"), (other_id, "second")):
        seed_provider_identity(admin, ProviderIdentityRecord("feishu", uid, "user", uid, display_name="同名"))
        store.write_credentials(uid, login_username=alias, require_existing=True)
    agent = SimpleNamespace(home_paths=admin)
    tool = AdminControlsTool(agent)
    denied = tool.execute({"action": "set", "owner_id": "同名", "controls": {"decision_model_allowed": False}})
    assert denied.error_code == "OWNER_IDENTITY_AMBIGUOUS" and denied.effect_outcome == "not_started"
    assert json.loads(denied.output)["candidates"] == [
        {"owner_id": user.owner_id, "open_id": _UID, "login_username": "first", "display_name": "同名"},
        {"owner_id": other.owner_id, "open_id": other_id, "login_username": "second", "display_name": "同名"},
    ]
    assert not user.owner_tool_policy_json.exists() and not other.tool_policy_json.exists()
    monkeypatch.setenv("MY_AGENT_HOME", str(admin.root))
    exit_code, report = _cli(capsys, "feishu-clear", "同名")
    assert exit_code == 1 and report["effect_outcome"] == "not_started"
    assert report["candidates"] == json.loads(denied.output)["candidates"]
    result = execute_users_direct(agent, parse_conversation_control("/users feishu-clear 同名"))
    assert result.error_code == "OWNER_IDENTITY_AMBIGUOUS" and result.details == {
        key: report[key] for key in ("effect_outcome", "next_action", "candidates")
    }
    assert store.login_username(_UID) == "first" and store.login_username(other_id) == "second"


def test_read_only_admin_views_keep_old_sqlite_schema(homes):
    admin, user = homes
    seed_provider_identity(admin, ProviderIdentityRecord("feishu", _UID, "user", _UID, display_name="老用户"))
    db = admin.root / "session_lock/private_chat_locks.db"
    db.parent.mkdir()
    connection = sqlite3.connect(db)
    try:
        connection.execute("CREATE TABLE private_chat_locks(user_id TEXT PRIMARY KEY, password_hash TEXT)")
        connection.execute("INSERT INTO private_chat_locks VALUES (?, ?)", (_UID, "legacy-private-hash"))
        connection.commit()
    finally:
        connection.close()
    before = db.read_bytes()
    tool = AdminControlsTool(SimpleNamespace(home_paths=admin))
    for action in ("get", "list_owners", "get_feishu_login_username"):
        result = tool.execute({"action": action, "owner_id": user.owner_id})
        assert result.ok, result.output
        report = json.loads(result.output)
        row = report["owners"][0] if action == "list_owners" else report.get("owner", report)
        assert row["open_id"] == _UID and row["display_name"] == "老用户"
        assert row["login_username"] is None
        assert "legacy-private-hash" not in result.output and str(admin.root) not in result.output
    assert db.read_bytes() == before


def test_authenticated_network_tool_uses_same_permissions_for_four_selectors(tmp_path, monkeypatch):
    from agent_py_agent.agent.user_space.owner_resolver import ensure_owner_home
    from agent_py_agent.tests.test_gateway_delegated_scope_contract import _gateway
    from agent_py_agent.tests.test_r9_admin_network_policy_tool import _accept_turn

    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, paths):
        home = agent.home_paths
        owner = ensure_owner_home(home.root, _FEISHU)
        other_id = "ou_example_002"
        other = ensure_owner_home(home.root, OwnerIdentity.provider_user("feishu", other_id))
        store = _store(home)
        store.set_password_hash(other_id, "second-private-hash")
        for uid, alias, display in ((_UID, "alice.example", "Alice Example"), (other_id, "other", "Other")):
            store.write_credentials(uid, login_username=alias, require_existing=True)
            seed_provider_identity(home, ProviderIdentityRecord("feishu", uid, "user", uid, display_name=display))

        def check(execute, _actor):
            alias = "ALICE.EXAMPLE"
            for index, target in enumerate((alias, "Alice Example", _UID, owner.owner_id)):
                read = execute({"action": "get_network_policy", "owner_id": target})
                assert read.ok, read.output
                payload = json.loads(read.output)["policy"]
                assert payload["open_id"] == _UID and payload["owner_id"] == owner.owner_id
                assert payload["login_username"] == "alice.example" and payload["display_name"] == "Alice Example"
                # 可变标识写入须绑定读取回执的规范 owner_id，防止账号名/显示名改指他人后误写。
                updated = execute({
                    "action": "update_network_policy", "owner_id": target,
                    "expected_sha256": payload["permissions_sha256"], "enabled": bool(index % 2), "egress": None,
                    "expected_owner_id": payload["owner_id"],
                })
                assert updated.ok, updated.output
                assert json.loads(updated.output)["policy"]["owner_id"] == owner.owner_id

            seed_provider_identity(home, ProviderIdentityRecord("feishu", other_id, "user", other_id,
                                                                display_name="Alice Example"))
            before = owner.permissions_json.read_bytes(), other.permissions_json.read_bytes()
            ambiguous = execute({
                "action": "update_network_policy", "owner_id": "Alice Example",
                "expected_sha256": payload["permissions_sha256"], "enabled": False, "egress": None,
            })
            assert not ambiguous.ok and ambiguous.effect_outcome == "not_started"
            report = json.loads(ambiguous.output)
            assert report["error_code"] == "OWNER_IDENTITY_AMBIGUOUS"
            assert [candidate["owner_id"] for candidate in report["candidates"]] == [owner.owner_id, other.owner_id]
            assert (owner.permissions_json.read_bytes(), other.permissions_json.read_bytes()) == before

        _accept_turn(server, agent, paths, check)
