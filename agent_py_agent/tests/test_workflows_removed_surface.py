"""Regression tests for removing workflows as a model/user product citizen."""

from __future__ import annotations

from dataclasses import replace

from agent_py_agent.agent.command_catalog import COMMAND_CATALOG, COMMAND_INDEX
from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.tooling.runtime_contracts import ToolCall
from agent_py_agent.cli.chat_parts.tui_business_spaces import handle_tui_business_command
from agent_py_agent.cli.parser import build_parser

EXPECTED_WORKFLOWS_UNKNOWN_MSG = (
    "工作流已去掉：请把步骤写进监控的那段话，不用动脑子的步骤用固定脚本 (scripts) 完成。"
)


def _make_feishu_user_agent(tmp_path, monkeypatch) -> SimpleAgent:
    home_root = tmp_path / "my-agent-home"
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MY_AGENT_HOME", str(home_root))
    cfg = AgentConfig(
        my_agent_owner_provider="feishu",
        my_agent_owner_kind="user",
        my_agent_owner_id="ou_test_wfsurf_01",
    )
    return SimpleAgent(cfg, ws)


def test_workflows_tool_absent_from_feishu_user_model_tool_list(tmp_path, monkeypatch):
    """Feishu user owner: workflows tool is absent and on-disk workflow data stays untouched."""
    home_root = tmp_path / "my-agent-home"
    wf_file = (
        home_root
        / "owners"
        / "providers"
        / "feishu"
        / "users"
        / "ou_test_wfsurf_01"
        / "workflows"
        / "legacy_flow"
        / "workflow.json"
    )
    wf_file.parent.mkdir(parents=True, exist_ok=True)
    wf_file.write_text('{"id":"legacy_flow"}', encoding="utf-8")

    agent = _make_feishu_user_agent(tmp_path, monkeypatch)
    assert "workflows" not in agent.tools.tools
    assert "workflows" not in {spec.name for spec in agent.tools.specs()}
    assert "workflows" not in {spec.name for spec in agent.tools.model_visible_specs()}
    # Existing workflow data on disk must stay untouched.
    assert wf_file.exists()
    assert wf_file.read_text(encoding="utf-8") == '{"id":"legacy_flow"}'


def test_calling_workflows_tool_returns_precise_unknown_tool_message(tmp_path, monkeypatch):
    """Feishu user owner: calling workflows returns the exact DESIGN.md message, keyed only on workflows."""
    agent = _make_feishu_user_agent(tmp_path, monkeypatch)
    snapshot = agent.tools.runtime_snapshot(run_id="run-wfsurf-unknown")

    wf_call = ToolCall(
        call_id="call-wf-1",
        tool_name="workflows",
        arguments={"action": "list"},
        source_protocol="native",
        run_id="run-wfsurf-unknown",
        turn_id="turn-1",
        attempt_id="attempt-1",
        schema_hash="sha256:" + "0" * 64,
    )
    wf_res = agent.tools.execute_tool(
        wf_call,
        write_boundary=None,
        runtime_snapshot=snapshot,
    ).result
    assert not wf_res.ok
    assert wf_res.effect_outcome == "not_started"
    assert EXPECTED_WORKFLOWS_UNKNOWN_MSG in wf_res.output
    assert wf_res.metadata.get("next_action") == EXPECTED_WORKFLOWS_UNKNOWN_MSG

    other_call = replace(wf_call, call_id="call-other-1", tool_name="no_such_tool_wfsurf")
    other_res = agent.tools.execute_tool(
        other_call,
        write_boundary=None,
        runtime_snapshot=snapshot,
    ).result
    assert not other_res.ok
    assert EXPECTED_WORKFLOWS_UNKNOWN_MSG not in other_res.output


def test_tui_and_feishu_no_longer_have_workflow_command(tmp_path, monkeypatch):
    """TUI/CLI and Feishu command catalog no longer expose /workflow."""
    assert "workflow" not in COMMAND_INDEX
    assert all(spec.name != "workflow" for spec in COMMAND_CATALOG)
    assert parse_conversation_control("/workflow") is None
    assert parse_conversation_control("/workflow demo") is None

    agent = _make_feishu_user_agent(tmp_path, monkeypatch)
    printed: list[str] = []
    assert handle_tui_business_command("/workflow", agent=agent, print_line=printed.append) is False
    assert handle_tui_business_command("/workflow list", agent=agent, print_line=printed.append) is False
    assert printed == []

    parser = build_parser()
    subparsers_action = next(
        action for action in parser._actions if getattr(action, "choices", None) is not None
    )
    assert "workflow" not in subparsers_action.choices
