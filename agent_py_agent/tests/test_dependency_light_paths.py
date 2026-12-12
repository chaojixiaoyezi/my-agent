"""用新解释器核验轻量调用不需要加载执行端，避免测试收集顺序掩盖回边。"""
import subprocess
import sys
from textwrap import dedent

import pytest


@pytest.mark.parametrize(("module", "operation"), [
    ("capability.session_search_tool", """
        from agent_py_agent.agent.tooling.versioned_input_decoder import decode_tool_input
        result = decode_tool_input("session_search", {"query": "q", "current_thread": True, "cursor": 2}, version=1)
        assert result == ("session_search", {"query": "q", "mode": "thread_search"})
    """),
    ("scheduler.delivery_policy", """
        from agent_py_agent.agent.plugin_host.action_specs_v2_portal import portal_v2_action_specs
        assert any(s.name == "monitors.delivery.update" for s in portal_v2_action_specs())
    """),
    ("gateway_parts.standalone_inventory", """
        from pathlib import Path
        from types import SimpleNamespace
        from agent_py_agent.agent.gateway_parts.io import gateway_lock_retirement_scope
        from agent_py_agent.agent.gateway_parts.standalone_stop import STANDALONE_STOP_SCHEMA
        assert STANDALONE_STOP_SCHEMA == "gateway_standalone_stop.v1"
        assert "agent_py_agent.agent.gateway_parts.standalone_stop_writer" not in sys.modules
        try:
            with gateway_lock_retirement_scope(SimpleNamespace(root=Path.cwd()), None):
                raise AssertionError
        except ValueError as exc:
            assert str(exc) == "gateway_lock_retirement_requires_original_standalone_lifecycle"
    """),
    ("tooling.mcp_registration", """
        from agent_py_agent.agent.plugin_commands import render_mcp_server_section
        assert render_mcp_server_section(object()) == "MCP 服务：没有配置。"
    """),
    ("io.sqlite_pool", """
        from agent_py_agent.agent.common.capacity_profile import _physical_cap
        profile = {"inputs": {"nofile": {"usable": 256}}, "derived": {"fd_reserve": {"value": 64}}}
        assert _physical_cap("sqlite_fd_budget", profile) == 48
    """),
    ("subagents.capability_scope", """
        from agent_py_agent.agent.subagents.role_contracts import _tools_within_creation_scope
        assert _tools_within_creation_scope(["read_file"], {}) == ["read_file"]
        snapshot = {"schema_version": "direct_parent_tool_authority.v1", "available_tool_names": []}
        assert _tools_within_creation_scope(["read_file"], {"direct_parent_tool_authority": snapshot}) == []
    """),
    ("capability.router", """
        from agent_py_agent.agent.subagents.policies import _select_capability_hits
        assert _select_capability_hits([], None) == []
    """),
    ("user_space.feishu_cloud_authorization", """
        from agent_py_agent.agent.user_space.feishu_sheet_authorization import authorize_sheet_write
        assert authorize_sheet_write(None, None, {"action": "sheet_read"}, {}) is None
    """),
    ("plugin_permissions.host_grants", """
        from types import SimpleNamespace
        from agent_py_agent.agent.plugin_permissions.state import legacy_permissions
        entry = SimpleNamespace(manifest=SimpleNamespace(host_api_v9=True), activation=None, legacy_permission_json=None)
        assert legacy_permissions(entry) is None
    """),
    ("plugin_environment_plan", """
        from agent_py_agent.agent.plugin_activation_record import PluginActivation
        payload = {"phase": "preparing", "catalog_sha256": "", "plan": {
            "operation_id": "prepare", "plugin_id": "sample", "package_sha256": "a" * 64,
            "installation_revision": 1, "settings_revision": 0, "interpreter_fingerprint": "b" * 64,
        }}
        assert PluginActivation.from_payload(payload).to_payload() == payload
    """),
    ("conversation.background_shutdown", """
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from agent_py_agent.agent.common.global_write_commit import GlobalWriteCommitUnavailable
        from agent_py_agent.agent.user_space.owner_quota import _locked_owner_quota
        refusal = GlobalWriteCommitUnavailable()
        def refuse(operation):
            raise refusal
        with TemporaryDirectory() as root:
            try:
                with _locked_owner_quota(Path(root) / "quota.json", birth_commit=refuse):
                    raise AssertionError
            except GlobalWriteCommitUnavailable as exc:
                assert exc is refusal
    """),
    ("conversation.compact_request_budget", """
        from agent_py_agent.agent.conversation.compact_guard import ConversationCompactError
        from agent_py_agent.agent.runtime_errors import runtime_error_report
        exc = ConversationCompactError("无效尝试", code="COMPACT_ATTEMPT_BUDGET_EXHAUSTED")
        exc.attempt_facts = {}
        assert "compact_attempt" not in runtime_error_report(exc)
    """),
    ("backends.reasoning_control", """
        from agent_py_agent.agent.agent_core.orchestration.tool_spec_schemas import create_parameter_schema
        item = create_parameter_schema(input_media=True)["items"]["items"]["properties"]
        assert "ultra" in item["effort"]["enum"] and "input_media_refs" in item
    """),
])
def test_light_path_without_execution_module(module, operation):
    script = f"import sys\n{dedent(operation)}\nassert 'agent_py_agent.agent.{module}' not in sys.modules"
    subprocess.run([sys.executable, "-c", script], check=True, timeout=120)
