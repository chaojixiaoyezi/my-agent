"""从同一条真实网关链路取三次 HTTP 请求，冻结 d50edfe6c 的模型可见集合。"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_py_agent.tests.tools.cache_prefix_replay import CHANNELS, encode, measure

COMMON = {
    "apply_patch",
    "cancel_subagents",
    "create_subagents",
    "edit_file",
    "list_agents",
    "list_files",
    "list_pending_requests",
    "process_session",
    "read_artifact",
    "read_file",
    "request_credentials",
    "resolve_capability_requests",
    "run_command",
    "search_text",
    "self_map",
    "send_guidance",
    "session_search",
    "skill_search",
    "task_progress",
    "terminal_session",
    "tool_search",
    "write_file",
}
MAIN = COMMON | {"find_files", "audit_records", "get_goal", "create_goal", "update_goal"}
BACKGROUND = {"manage_requirement_provenance", "scripts", "web_fetch", "web_search"}


def _requests(root, channel):
    # 只有本用例要求第六轮前已有子代理完成唤醒，常规回放保留原有调度时序。
    directory = root / "d50edfe6c" / channel
    for name in ("home", "agent", "tmp", "raw"):
        (directory / name).mkdir(parents=True)
    subprocess.run(
        [
            "nice",
            "-n",
            "10",
            sys.executable,
            "-c",
            "from types import SimpleNamespace; "
            "from agent_py_agent.tests.tools.cache_prefix_replay import worker; "
            f"worker(SimpleNamespace(worker={channel!r}, sessions=1, turns=6), child_wake_timeout=90)",
        ],
        cwd=directory,
        check=True,
        env=dict(
            HOME=str(directory / "home"),
            MY_AGENT_HOME=str(directory / "agent"),
            TMPDIR=str(directory / "tmp"),
            PYTHONPATH=str(Path(__file__).resolve().parents[2]),
            PYTHONHASHSEED="0",
            PATH=os.defpath + os.pathsep + str(Path(sys.executable).parent),
            LANG="en_US.UTF-8",
            NO_PROXY="*",
            PYTHONNOUSERSITE="1",
        ),
    )
    rows = [
        r
        for r in measure(directory)
        if r["kind"] == "后台" or (r["turn"] == 6 and r["kind"] == "主对话")
    ]
    assert [(r["turn"], r.get("wake")) for r in rows] == [
        (5, "reason: subagent_runner_finished"),
        (6, None),
        (6, "reason: scheduled_job_due"),
    ]
    child, main, timer = rows
    return [
        json.loads((directory / "raw" / f"{r['n']:04d}.json").read_bytes())
        for r in (main, timer, child)
    ]


@pytest.mark.parametrize("channel", CHANNELS)
def test_background_shares_system_and_all_common_schemas(tmp_path, channel):
    bodies = _requests(tmp_path, channel)
    extra = BACKGROUND | ({"send_message"} if channel == "feishu" else set())
    names = [[t["function"]["name"] for t in body["tools"]] for body in bodies]
    assert [set(group) for group in names] == [
        MAIN,
        MAIN | extra | {"schedule"},
        COMMON | extra | {"manage_handoff_board"},
    ]
    assert all(len(group) == len(set(group)) for group in names)

    # 保留传输字段顺序、描述和完整 schema。禁止先排序再比较或只比较工具名。
    prefixes = []
    for body in bodies:
        system = body["messages"][0]
        assert system["role"] == "system" and system["content"]
        front = {k: v for k, v in body.items() if k not in ("messages", "tools", "tool_choice")}
        front.update(system=[system], tools=body["tools"][: len(COMMON)])
        prefixes.append(encode(front))
    assert len(set(prefixes)) == 1
    assert all(set(group[: len(COMMON)]) == COMMON for group in names)


def test_recovery_summary_keeps_the_frozen_catalog(tmp_path):
    from agent_py_agent.agent.agent_core.compact_request_recovery import _summary_surface
    from agent_py_agent.agent.agent_core.tool_request_projection import ToolLoopRequestInput
    from agent_py_agent.agent.conversation.compact_provider_surface import (
        conversation_compact_provider_prompt,
    )
    from agent_py_agent.agent.prompting_parts.builder import (
        PromptBuilder,
        PromptBuildRequest,
        ToolSections,
    )
    from agent_py_agent.agent.prompting_parts.cache_layout import CacheStructuredPrompt
    from agent_py_agent.agent.settings.config import AgentConfig

    builder = PromptBuilder(AgentConfig(prompt_files=[]), tmp_path)
    catalog = CacheStructuredPrompt("原生协议", stable_user_prefix="折叠目录")
    request = PromptBuildRequest(
        user_prompt="核对记录",
        memories=[],
        tools=ToolSections(native_tool_use=True, tool_catalog_section=catalog),
    )
    prepared = ToolLoopRequestInput(
        prompt_input=builder.prepare_render_input(request), system_instruction=""
    )
    prompt = conversation_compact_provider_prompt(_summary_surface(prepared), "归纳")
    assert prompt.cache_layout.stable_prefix.endswith("原生协议")
    assert prompt.cache_layout.stable_user_prefix == "折叠目录"
    assert prompt.count("折叠目录") == 1
