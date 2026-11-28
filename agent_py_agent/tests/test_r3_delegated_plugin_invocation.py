from dataclasses import replace

import pytest

from agent_py_agent.agent.gateway_parts import plugin_command_service
from agent_py_agent.agent.plugin_runtime import PluginMCPClient
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.tooling.delegated_scope import (
    delegated_read_only_scope,
    delegated_tool_denial,
)
from agent_py_agent.tests.test_gateway_delegated_scope_contract import (
    READ_ONLY,
    _error,
    _gateway,
    _post,
)
from agent_py_agent.tests.test_plugin_invocation import enabled_plugin


def test_real_host_policy_denies_self_declared_read_only_before_approval_or_operation(tmp_path, monkeypatch):
    manager, source, text = enabled_plugin(tmp_path)
    revision = manager.catalog().revision
    selected = manager._business_selection(text, revision)
    assert selected.installation.manifest.tools[0].requested_effect == "read_only"
    client = PluginMCPClient(manager.context.owner, selected.installation)
    try:
        tool, = client.discover_tools(client.start())
        assert tool.model_spec.name == selected.tool_name
        assert delegated_tool_denial(tool, selected.arguments).evidence["delegated_effect"] == "dangerous"
    finally:
        client.stop()

    def unexpected(*args, **kwargs):
        pytest.fail("受托拒绝须早于线程建档、审批、操作登记及插件进程启动")

    repo = RuntimeRepository(runtime_db_path(manager.context.owner.home_dir), read_only=True)
    def operation_counts():
        with repo._runtime_connection() as conn:
            return tuple(conn.execute("""SELECT (SELECT count(*) FROM tool_operations),
                (SELECT count(*) FROM runtime_events WHERE event_type='host_command.registered')""").fetchone())

    before = operation_counts()
    monkeypatch.setattr(manager, "_thread", unexpected)
    monkeypatch.setattr(PluginMCPClient, "__init__", unexpected)
    assert manager.prepare_delegated_invocation(text, revision=revision, request_id="no-write") is None
    with delegated_read_only_scope(True):
        result = manager.command(text, revision=revision, request_id="no-write", request_permission=unexpected)
        assert (result["error_code"], result["effect_outcome"]) == ("DELEGATED_SCOPE_DENIED", "not_started")
    assert operation_counts() == before
    assert not source.with_suffix(".calls").exists()


def test_frozen_help_and_display_keep_their_static_receipts(tmp_path, monkeypatch):
    manager, _, _ = enabled_plugin(tmp_path)
    catalog = manager.catalog()
    plugin, = catalog.plugins
    panel = replace(plugin.actions[0], name="panel", arguments=(), kind="display", target="line")
    catalog = replace(catalog, plugins=(replace(plugin, actions=(*plugin.actions, panel)),))
    monkeypatch.setattr(manager, "_catalog", lambda _: catalog)
    for command, field, expected in (("read --help", "ok", True), ("panel", "reason", "display_client_only")):
        result = manager.prepare_delegated_invocation(f"/plugins@sample-peek {command}", revision=catalog.revision,
                                                        request_id="static")
        assert result[field] == expected

def test_authenticated_plugin_help_and_streamed_business_denial(tmp_path, monkeypatch):
    manager, source, text = enabled_plugin(tmp_path)
    context = manager.context

    def installed_manager(base, scope, is_admin=None):
        assert (scope.user_id, scope.channel, scope.conversation_id) == (
            context.actor_id, context.channel, context.conversation_id)
        return manager

    monkeypatch.setattr(plugin_command_service, "_scope_management", installed_manager)
    with _gateway(tmp_path, monkeypatch) as (server, agent, _):
        def post(command, **fields):
            return _post(server, agent, "/client/plugins", {
                "operation": "command", "command": command, "catalog_revision": manager.catalog().revision,
                "conversation_id": context.conversation_id, "plugin_request_id": "wire-delegated",
                "delegated_scope": READ_ONLY, **fields,
            }, user=context.actor_id, channel=context.channel, conversation=context.conversation_id)

        code, result = post("/plugins@sample-peek read --help")
        assert code == 200 and result["ok"], result
        for flags in ({}, {"stream": True}):
            code, result = post(text, **flags)
            assert (code, *_error(result)) == (403, "DELEGATED_SCOPE_DENIED", "not_started"), result
    assert not source.with_suffix(".calls").exists()
