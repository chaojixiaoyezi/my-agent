"""管理员网络策略沿已认证私聊进入真实运行时，并复用原权限 CAS 和审计。"""

from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.agent_core.runtime.loop_support import execute_tool_loop
from agent_py_agent.agent.agent_core.tool_runtime_ledger import write_boundary_with_runtime_ledger
from agent_py_agent.agent.attempt.egress_audit import EgressAuditStore
from agent_py_agent.agent.backends.base import EchoBackend
from agent_py_agent.agent.gateway_parts import network_egress_admin, request_worker
from agent_py_agent.agent.tooling.admin_controls_tool import AdminControlsTool
from agent_py_agent.agent.tooling.delegated_scope import delegated_read_only_scope
from agent_py_agent.agent.user_space.admin_channel_identity import (
    bind_admin_channel_identity,
    remove_admin_channel_identity,
)
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.tests._tool_runtime_harness import canonical_test_call
from agent_py_agent.tests.test_gateway_delegated_scope_contract import _gateway, _post


def _local_user(agent):
    store = LocalUserStore(agent.home_paths.root)
    LocalUserLifecycle(store).create("egress-alice", idempotency_key="test-create-egress-alice")
    return store.owner_home("egress-alice")


def _get(target):
    return {"action": "get_network_policy", "owner_id": target.owner_id}


def _update(target, digest, *, enabled=True, egress=None):
    return {"action": "update_network_policy", "owner_id": target.owner_id,
            "expected_sha256": digest, "enabled": enabled, "egress": egress}


def _accept_turn(server, agent, paths, callback, *, group=False):
    actor = "test-r9-private-admin"
    conversation = "test-r9-group" if group else actor
    root = agent.home_paths.root
    assert bind_admin_channel_identity(root, "feishu", actor)
    seen = []
    agent.backend = EchoBackend()

    def driver(running, params):
        run = running._current_run_params
        assert run.host_foreground_interactive is (not group)
        assert run.host_channel_actor.actor_id == actor
        assert run.host_channel_actor.channel == "feishu"
        assert run.host_channel_actor.entry_request_id == run.request_id
        assert running.home_paths.owner_id == "local/main"
        seen.append(run.request_id)
        snapshot = params.tool_runtime_snapshot
        boundary = write_boundary_with_runtime_ledger(running, params)

        def execute(arguments):
            call = canonical_test_call(snapshot, "admin_controls", arguments,
                                       call_id=uuid4().hex, attempt_id=params.attempt_id)
            return running.tools.execute_tool(call, write_boundary=boundary, runtime_snapshot=snapshot).result

        callback(execute, actor)
        return execute_tool_loop(running, params)

    agent._loop_driver = driver
    status, response = _post(server, agent, "/ask", {
        "prompt": "读取测试用户的网络策略。", "conversation_id": conversation,
        "metadata": {"message_id": uuid4().hex, "channel_chat_type": "group" if group else "p2p"},
    }, user=actor, conversation=conversation)
    assert status == 202, response
    assert request_worker._process_gateway_requests(agent, paths) == 1
    completed = request_worker.wait_for_gateway_response(paths, response["request_id"], 1)
    assert completed["status"] == "done", completed
    assert seen == [response["request_id"]]


def test_feishu_admin_network_policy_reads_updates_and_audits_exact_cas(tmp_path, monkeypatch):
    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, paths):
        target = _local_user(agent)
        root = agent.home_paths.root

        def check(execute, _actor):
            result = execute(_get(target))
            assert result.ok
            initial = json.loads(result.output)["policy"]
            assert initial["network"] == {"enabled": False, "egress": {"mode": "public_only", "allow": []}}
            assert initial["effective_mode"] == "disabled"
            digest = initial["permissions_sha256"]

            result = execute(_update(target, digest, egress=initial["network"]["egress"]))
            assert result.ok
            report = json.loads(result.output)
            assert report["changed"] is True and report["effect_outcome"] == "committed"
            assert report["policy"]["effective_mode"] == "public_only"
            new_digest = report["policy"]["permissions_sha256"]
            assert new_digest != digest

            stale = execute(_update(target, digest, enabled=False))
            assert not stale.ok and stale.effect_outcome == "not_started"
            assert stale.metadata["reported_error_code"] == "OWNER_PERMISSIONS_CONFLICT"
            assert json.loads(stale.output)["permissions_sha256"] == new_digest
            audit, = EgressAuditStore(root).page(owner_id=target.owner_id)["entries"]
            assert audit["kind"] == "policy_update" and audit["actor_owner_id"] == "local/main"
            assert (audit["old_sha256"], audit["new_sha256"]) == (digest, new_digest)

        _accept_turn(server, agent, paths, check)


def test_feishu_admin_revocation_before_locked_update_refuses_read_and_write(tmp_path, monkeypatch):
    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, paths):
        root = agent.home_paths.root
        target = _local_user(agent)
        original = target.permissions_json.read_bytes()

        def check(execute, actor):
            initial = json.loads(execute(_get(target)).output)["policy"]
            cas = network_egress_admin.cas_update_owner_network_permissions

            def revoke_then_acquire(*args, **kwargs):
                assert remove_admin_channel_identity(root, "feishu", actor)
                return cas(*args, **kwargs)

            monkeypatch.setattr(network_egress_admin, "cas_update_owner_network_permissions", revoke_then_acquire)
            denied = execute(_update(target, initial["permissions_sha256"]))
            assert not denied.ok and denied.error_code == "ADMIN_CONTROL_DENIED"
            assert denied.effect_outcome == "not_started"
            assert execute(_get(target)).error_code == "ADMIN_CONTROL_DENIED"

        _accept_turn(server, agent, paths, check)
        assert target.permissions_json.read_bytes() == original
        assert EgressAuditStore(root).page(owner_id=target.owner_id)["entries"] == []


def test_bound_feishu_admin_in_group_cannot_use_network_policy_tool(tmp_path, monkeypatch):
    # 共享主代理模式中群聊也能看到工具，但不能继承同一发送者在私聊中的授权。
    with _gateway(tmp_path, monkeypatch) as (server, agent, paths):
        target = _local_user(agent)
        root = agent.home_paths.root
        before = target.permissions_json.read_bytes()
        digest = network_egress_admin.get_owner_network(root, target.owner_id)["permissions_sha256"]

        def check(execute, _actor):
            for action in (_get(target), _update(target, digest)):
                denied = execute(action)
                assert not denied.ok and denied.error_code == "ADMIN_CONTROL_DENIED"
                assert denied.effect_outcome == "not_started"

        _accept_turn(server, agent, paths, check, group=True)
        assert target.permissions_json.read_bytes() == before
        assert EgressAuditStore(root).page(owner_id=target.owner_id)["entries"] == []


@pytest.mark.parametrize("actor_kind", ["user", "group", "subagent", "unverified", "delegated"])
def test_network_policy_cannot_be_called_outside_admin_foreground(bind_test_subagent_run, tmp_path, actor_kind):
    root = tmp_path / "home"
    main = ensure_owner_home(root)
    home = home_paths_with_owner(home_paths(root), main)
    run = RunParams(host_foreground_interactive=actor_kind != "unverified")
    agent = SimpleNamespace(home_paths=home, _current_run_params=run)
    store = LocalUserStore(root)
    LocalUserLifecycle(store).create("egress-alice", idempotency_key="test-create-egress-alice")
    target = store.owner_home("egress-alice")
    digest = network_egress_admin.get_owner_network(root, target.owner_id)["permissions_sha256"]
    original = target.permissions_json.read_bytes()
    if actor_kind == "user":
        agent.home_paths = home_paths_with_owner(home, target)
    if actor_kind == "group":
        group = ensure_owner_home(root, OwnerIdentity.provider_group("feishu", "test-group"))
        agent.home_paths = home_paths_with_owner(home, group)
    if actor_kind == "subagent":
        bind_test_subagent_run(agent, 'synthetic-child-run')
    with delegated_read_only_scope(actor_kind == "delegated"):
        for params in (_get(target), _update(target, digest)):
            denied = AdminControlsTool(agent).execute(params)
            assert not denied.ok and denied.effect_outcome == "not_started"
            assert denied.error_code == ("DELEGATED_SCOPE_DENIED" if actor_kind == "delegated" else "ADMIN_CONTROL_DENIED")
            assert "policy" not in json.loads(denied.output)
    assert target.permissions_json.read_bytes() == original
    assert EgressAuditStore(root).page(owner_id=target.owner_id)["entries"] == []
