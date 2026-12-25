"""G1 受托读只返回原 owner 的视图，同时核验落盘、交互签名和实际投递。"""

import json
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_py_agent.agent.conversation import reasoning_probe
from agent_py_agent.agent.delivery import ChannelCapabilities
from agent_py_agent.agent.gateway_parts import model_control_cards
from agent_py_agent.agent.gateway_parts.control_service import (
    GatewayControlScope,
    resolve_gateway_scope_owner,
)
from agent_py_agent.agent.gateway_parts.model_profile_service import _scoped_model_host
from agent_py_agent.agent.settings.model_profiles import model_profiles_path, selected_model_config
from agent_py_agent.agent.user_space.group_authorization_context import group_configuration_guard
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.agent.user_space.owner_resolver import home_paths_with_owner, resolve_owner_home
from agent_py_agent.tests.test_gateway_delegated_scope_contract import (
    READ_ONLY,
    _error,
    _gateway,
    _post,
)
from agent_py_agent.tests.test_model_oauth import setup as add_oauth_provider
from agent_py_agent.tests.test_model_profiles import add

_MODELS = "/client/models"
_OPERATIONS = ("list", "auxiliary_list", "embedding_list", "decision_read", "decision_models",
               "auth_status", "auth_parameters")
_COMMANDS = ("/model", "/effort", "/effort help", "/help", "/status")


def _files(root):
    # SQLite 的 POSIX 记录锁按进程持有，不能由持锁进程打开并关闭同一文件。
    snapshot = """
import hashlib
import json
import mmap
import os
import sys
from pathlib import Path

root = Path(sys.argv[1])
files = {}
for path in root.rglob("*"):
    # -shm 是读者在共享内存里的登记，任何只读打开都会动它；内容在主文件和 -wal 里，一个字节都不许变。
    if path.is_file() and not path.name.endswith("-shm"):
        with path.open("rb") as source:
            if sys.platform == "win32" and os.fstat(source.fileno()).st_size:
                # 只读映射可读取 Windows 锁定的字节，也保留这些字节的原始摘要。
                with mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
                    digest = hashlib.sha256(mapped)
            else:
                digest = hashlib.file_digest(source, "sha256")
            files[str(path.relative_to(root))] = digest.hexdigest()
print(json.dumps(files))
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", snapshot, str(root)],
        check=True, stdout=subprocess.PIPE, encoding="utf-8", timeout=30,
    )
    return json.loads(result.stdout)


@pytest.fixture
def wire(tmp_path, monkeypatch):
    signed, sent = [], []
    sign = model_control_cards.sign_interaction_reference

    def sign_and_count(owner_home, payload, **options):
        signed.append(payload["thread_id"])
        return sign(owner_home, payload, **options)

    def deliver(target, card, *, idempotency_key):
        sent.append(target)
        return {"message_id": f"om_read_test_{len(sent)}", "chat_id": target}

    monkeypatch.setattr(model_control_cards, "sign_interaction_reference", sign_and_count)
    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _):
        agent.channel_registry.register_adapter(
            "feishu", SimpleNamespace(send_control_card=deliver),
            capabilities=ChannelCapabilities(control_cards=True, proactive=True),
        )

        def send(scope, route, operation, *, delegation=READ_ONLY, trusted=True, **options):
            field = "operation" if route == _MODELS else "command" if route == "/control" else "goal"
            body = {field: operation, "conversation_id": scope.conversation_id,
                    "metadata": {**scope.metadata, "message_id": uuid4().hex}, **options}
            if operation in {"auth_status", "auth_parameters"}:
                body["provider_id"] = "account"
            if delegation is not None:
                body["delegated_scope"] = delegation
            return _post(server, agent, route, body, user=scope.user_id, channel=scope.channel,
                         conversation=scope.conversation_id, trusted=trusted)

        yield agent, send, signed, sent


def _check_zero(root, before, counters, scope, route, operation, send, **kwargs):
    status, reply = send(scope, route, operation, **kwargs)
    assert _files(root) == before, (route, operation)
    assert counters == ([], []), (route, operation)
    assert not reply.get("operation_id"), reply
    return status, reply


@pytest.mark.parametrize("binding", ("cold", "selected", "legacy_blank", "group"))
def test_bound_or_cold_views_preserve_all_files_and_send_nothing(tmp_path, wire, binding):
    agent, send, signed, sent = wire
    group = binding == "group"
    conversation = "oc_bound_group" if group else "private-conversation"
    scope = GatewayControlScope("ou_read_test", "feishu", conversation, metadata={
        "channel_chat_type": "group" if group else "p2p", "channel_chat_id": conversation,
    })
    owner = resolve_gateway_scope_owner(agent, scope)
    assert owner.owner_kind == ("group" if group else "user")
    thread_id, selected = "", "default"
    if binding == "cold":
        home = home_paths_with_owner(agent.home_paths, resolve_owner_home(agent.home_paths.root, owner))
        host = SimpleNamespace(home_paths=home, config=agent.config)
    else:
        host, thread = _scoped_model_host(agent, scope)
        thread_id = thread.thread_id

    auth_profile = add_oauth_provider(host, configuration_guard=group_configuration_guard)
    if binding in {"selected", "group"}:
        selected, _ = add(host, model_name="owner-selected", configuration_guard=group_configuration_guard)
        status, result = send(scope, _MODELS, "select", delegation=None, profile_id=selected)
        assert status == 200 and result["ok"] and result["selected"] == selected, result
        assert result["thread_id"] == thread_id
        config = selected_model_config(host, profile_id=selected)
        reasoning_probe._save_record(host, selected, {
            "status": "completed", "fingerprint": reasoning_probe.model_fingerprint(config),
            "verdict": "supported", "reason": "max_above_low", "measure": "reasoning",
            "low_median": 357, "max_median": 8417, "default_median": 912,
        })
        notice = reasoning_probe.host_notice("reasoning_probe", "CACHED_RESULT", "待送达检测结果")
        assert reasoning_probe.queue_host_notice(host.conversation_store, thread_id, notice)
    elif binding == "legacy_blank":
        # 真实旧线程保留通道绑定，早于选择版本字段，尚无会话专属模型。
        path = host.conversation_store.storage.thread_path(thread_id)
        row = json.loads(path.read_bytes())
        row.update(schema_version="conversation_thread.v9", model_profile_id="")
        for field in ("model_selection_revision", "model_selection_source", "model_selection_last_explicit_revision"):
            row.pop(field, None)
        path.write_text(json.dumps(row), encoding="utf-8")
        assert host.conversation_store.threads.require(thread_id).model_profile_id == ""

    # 迁移或清理后原配置有效，但读者不能补造锁侧车。
    path = model_profiles_path(host.home_paths)
    path.with_name(path.name + ".lock").unlink(missing_ok=True)
    before = _files(tmp_path)
    for route, operations in ((_MODELS, _OPERATIONS), ("/ask", _COMMANDS), ("/control", _COMMANDS)):
        for operation in operations:
            status, reply = _check_zero(tmp_path, before, (signed, sent), scope, route, operation, send)
            assert status == 200 and reply["ok"], (route, operation, reply)
            if route != _MODELS:
                assert reply["kind"] == operation.split()[0][1:] and reply["message"]
                if operation.startswith("/effort") and binding in {"selected", "group"}:
                    assert "8417" in reply["message"]
            elif operation == "list":
                assert reply["thread_id"] == thread_id and reply["selected"] == selected
                assert auth_profile in {row["id"] for row in reply["profiles"]}
            elif operation == "auth_status":
                assert reply["status"] == "signed_out"
            elif operation == "auth_parameters":
                assert reply["parameters"]["mode"] == "oauth_device"
            elif operation == "decision_read":
                assert reply["schema"] == "decision_settings_view.v1"
            elif operation == "decision_models":
                assert reply["scope"] == "owner" and isinstance(reply["profiles"], list)
            else:
                assert isinstance(reply["choices"], list)


def test_ordinary_model_menu_still_signs_delivers_and_commits(tmp_path, wire):
    _agent, send, signed, sent = wire
    scope = GatewayControlScope("ou_read_test", "feishu", "private-conversation")
    before = _files(tmp_path)
    status, reply = send(scope, "/control", "/model", delegation=None)
    assert status == 200 and reply["ok"] and reply["operation_id"], reply
    assert len(signed) == 1 and sent == [scope.user_id]
    assert _files(tmp_path) != before


def test_delegated_personal_views_are_read_only(tmp_path, wire):
    agent, send, signed, sent = wire
    store = LocalUserStore(agent.home_paths.root)
    LocalUserLifecycle(store).create("reviewer", idempotency_key="managed-read-test")
    local = GatewayControlScope("reviewer", "local", "portal-review")
    before = _files(tmp_path)
    for command in _COMMANDS:
        status, reply = _check_zero(tmp_path, before, (signed, sent), local, "/ask", command, send)
        assert status == 200 and reply["ok"] and reply["kind"] == command.split()[0][1:], reply


def test_delegation_denials_precede_every_effect(tmp_path, wire):
    _agent, send, signed, sent = wire
    scope = GatewayControlScope("ou_read_test", "feishu", "private-conversation")
    before = _files(tmp_path)
    for route, view, edit in ((_MODELS, "list", "select"), ("/ask", "/model", "/new"),
                              ("/control", "/help", "/stop")):
        status, reply = _check_zero(tmp_path, before, (signed, sent), scope, route, view,
                                    send, delegation={"mode": "unknown"})
        assert (status, *_error(reply)) == (400, "DELEGATED_SCOPE_INVALID", "not_started")
        status, reply = _check_zero(tmp_path, before, (signed, sent), scope, route, edit, send)
        assert (status, *_error(reply)) == (403, "DELEGATED_SCOPE_DENIED", "not_started")


def test_corrupt_binding_rejects_both_model_reads_without_repair(tmp_path, wire):
    agent, send, signed, sent = wire
    scope = GatewayControlScope("ou_read_test", "feishu", "broken-binding")
    host, thread = _scoped_model_host(agent, scope)
    bindings = host.conversation_store.storage.bindings_path
    assert thread.thread_id in json.loads(bindings.read_bytes()).values()
    bindings.write_bytes(b'{"incomplete":')
    before = _files(tmp_path)

    for route, operation, expected in ((_MODELS, "list", 409), ("/control", "/model", 200)):
        status, reply = _check_zero(tmp_path, before, (signed, sent), scope, route, operation, send)
        assert (status, reply["ok"], reply["error_code"]) == (expected, False, "MODEL_SELECTION_CONDITION_MISMATCH")
        details = reply if route == _MODELS else reply["details"]
        assert (details["field"], details["effect_outcome"]) == ("channel_binding", "not_started")


def test_warm_general_pool_preserves_managed_model_access_and_revocation(tmp_path, wire):
    from agent_py_agent.agent.gateway_parts.request_worker import _resolve_request_agent_for_owner
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    agent, send, signed, sent = wire
    store = LocalUserStore(agent.home_paths.root)
    lifecycle = LocalUserLifecycle(store)
    lifecycle.create("reviewer", idempotency_key="managed-model-create")
    scope = GatewayControlScope("reviewer", "local", "portal-review")
    home = home_paths_with_owner(agent.home_paths, store.owner_home(scope.user_id))
    profile, _ = add(SimpleNamespace(home_paths=home, config=agent.config), model_name="managed-only")
    other = OwnerIdentity.provider_user("feishu", "ou_another")
    resident = _resolve_request_agent_for_owner(agent, other)
    assert agent._owner_pool.peek(other) is resident

    before = _files(tmp_path)
    for route, operation in ((_MODELS, "list"), ("/control", "/model")):
        status, reply = _check_zero(tmp_path, before, (signed, sent), scope, route, operation, send)
        assert status == 200 and reply["ok"] is True, reply
        if route == _MODELS:
            assert profile in {row["id"] for row in reply["profiles"]}
        else:
            assert "managed-only" in reply["message"]

    lifecycle.disable(scope.user_id, idempotency_key="managed-model-disable")
    before = _files(tmp_path)
    for route, operation, expected in ((_MODELS, "list", 403), ("/control", "/model", 200)):
        status, reply = _check_zero(tmp_path, before, (signed, sent), scope, route, operation, send)
        assert (status, reply["ok"], reply["error_code"]) == (expected, False, "USER_DISABLED"), reply
        details = reply if route == _MODELS else reply["details"]
        assert details["effect_outcome"] == "not_started"
