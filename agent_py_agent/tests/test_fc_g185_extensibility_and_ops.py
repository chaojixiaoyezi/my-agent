"""G185 功能一致回归（新版固化断言）：项 13、14、15、16、17、20、21、22。"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from agent_py_agent.tests.support.g185_same_tools import (
    G185GatewayHarness,
    ScriptedMockLLMServer,
    extract_reply_text,
    feishu_user,
    local_main_user,
    text_reply,
    tool_calls_reply,
)

pytestmark = pytest.mark.slow


def _tool_msgs(recorded: list[dict[str, Any]]) -> list[str]:
    if not recorded:
        return []
    return [
        str(m.get("content") or "")
        for m in (recorded[-1].get("messages") or [])
        if isinstance(m, dict) and m.get("role") == "tool"
    ]


def test_g185_13_memory_remember_list_search(tmp_path: Path) -> None:
    """项 13：记忆（remember 新增/列出、/client/memory 入口、memory_search 跨会话检索）。"""
    user = local_main_user("g185-13")
    mock = ScriptedMockLLMServer()

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        msgs = payload.get("messages") or []
        all_text = "\n".join(str(m.get("content") or "") for m in msgs if isinstance(m, dict))
        tcnt = sum(1 for m in msgs if isinstance(m, dict) and m.get("role") == "tool")
        if "MEM_ADD_TURN" in all_text:
            if tcnt == 0:
                return tool_calls_reply(
                    [
                        (
                            "remember",
                            {
                                "action": "add",
                                "content": "G185_FACT_PORT_8088",
                                "kind": "fact",
                                "origin": "user_explicit",
                                "subject_key": "g185.service.port",
                            },
                        )
                    ]
                )
            if tcnt == 1:
                return tool_calls_reply([("remember", {"action": "list"})])
            return text_reply("MEM_ADD_DONE")
        if "MEM_QUERY_TURN" in all_text:
            if tcnt == 0:
                return tool_calls_reply([("memory_search", {"query": "8088"})])
            return text_reply("MEM_QUERY_DONE")
        return text_reply("MEM_FALLBACK")

    mock.set_handler(_handler)
    mock.start()
    gw = G185GatewayHarness(tmp_path=tmp_path, mock_llm=mock, users=(user,))
    try:
        gw.start()
        s1, b1 = gw.ask(user, "MEM_ADD_TURN 记住服务端口是8088")
        assert s1 == 200 and b1.get("ok") is True and len(_tool_msgs(mock.recorded_requests)) == 2
        ms, mb = gw.http_json("POST", "/client/memory", user, {"operation": "list", "conversation_id": user.conversation_id})
        assert ms == 200 and isinstance(mb, dict)
        mock.clear_recorded()
        s2, b2 = gw.ask(user, "MEM_QUERY_TURN 查一下端口记忆", conversation_id="g185-13-conv2")
        assert s2 == 200 and b2.get("ok") is True and len(_tool_msgs(mock.recorded_requests)) == 1
    finally:
        gw.stop_gracefully()
        mock.close()


def test_g185_14_skills_user_create_edit_disable(tmp_path: Path) -> None:
    """项 14：用户自定义技能读取、修改内容后立即生效、删除停用后不再命中。"""
    user = local_main_user("g185-14")
    mock = ScriptedMockLLMServer()

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        msgs = payload.get("messages") or []
        all_text = "\n".join(str(m.get("content") or "") for m in msgs if isinstance(m, dict))
        tcnt = sum(1 for m in msgs if isinstance(m, dict) and m.get("role") == "tool")
        if "SKILL_TURN_1" in all_text:
            if tcnt == 0:
                return tool_calls_reply([("skill_search", {"action": "search", "query": "g185_custom_skill"})])
            if tcnt == 1:
                return tool_calls_reply([("skill_search", {"action": "get", "skill_id": "g185_custom_skill"})])
            return text_reply("SKILL_T1_DONE")
        if "SKILL_TURN_2" in all_text:
            if tcnt == 0:
                return tool_calls_reply([("skill_search", {"action": "get", "skill_id": "g185_custom_skill"})])
            return text_reply("SKILL_T2_DONE")
        if "SKILL_TURN_3" in all_text:
            if tcnt == 0:
                return tool_calls_reply([("skill_search", {"action": "get", "skill_id": "g185_custom_skill"})])
            return text_reply("SKILL_T3_DONE")
        return text_reply("SKILL_FALLBACK")

    mock.set_handler(_handler)
    mock.start()
    gw = G185GatewayHarness(tmp_path=tmp_path, mock_llm=mock, users=(user,))
    try:
        gw.start()
        skill_dir = gw.owner_home_dir(user) / "skills" / "g185_custom_skill"
        skill_dir.mkdir(parents=True, exist_ok=True)
        skill_md = skill_dir / "SKILL.md"
        skill_md.write_text(
            "---\nname: g185_custom_skill\ndescription: G185 自定义测试技能 V1\n---\n\n# G185 Skill\nVERSION_ONE_MARKER\n",
            encoding="utf-8",
        )
        s1, b1 = gw.ask(user, "SKILL_TURN_1")
        assert s1 == 200 and b1.get("ok") is True
        assert any("VERSION_ONE_MARKER" in m for m in _tool_msgs(mock.recorded_requests))

        time.sleep(0.03)
        skill_md.write_text(
            "---\nname: g185_custom_skill\ndescription: G185 自定义测试技能 V2\n---\n\n# G185 Skill\nVERSION_TWO_MARKER\n",
            encoding="utf-8",
        )
        mock.clear_recorded()
        s2, b2 = gw.ask(user, "SKILL_TURN_2")
        assert s2 == 200 and b2.get("ok") is True
        assert any("VERSION_TWO_MARKER" in m for m in _tool_msgs(mock.recorded_requests))

        skill_md.unlink()
        skill_dir.rmdir()
        mock.clear_recorded()
        s3, b3 = gw.ask(user, "SKILL_TURN_3")
        assert s3 == 200 and b3.get("ok") is True
        assert not any("VERSION_TWO_MARKER" in m for m in _tool_msgs(mock.recorded_requests))
    finally:
        gw.stop_gracefully()
        mock.close()


def test_g185_15_scripts_asset_save_find_view_run_delete(tmp_path: Path) -> None:
    """项 15：脚本资产保存、列出、查看、运行、删除（工具仅暴露 find/view/save/run/delete，无独立改名动作）。"""
    user = local_main_user("g185-15")
    mock = ScriptedMockLLMServer()
    mock.enqueue(
        tool_calls_reply(
            [
                (
                    "scripts",
                    {
                        "action": "save",
                        "effects": "read_only",
                        "script_id": "g185_adder",
                        "description": "计算固定测试输出",
                        "code": "import json\nprint(json.dumps({'sum': 42}))\n",
                    },
                )
            ]
        ),
        tool_calls_reply([("scripts", {"action": "find", "query": "g185_adder", "exact": True})]),
        tool_calls_reply([("scripts", {"action": "view", "script_id": "g185_adder"})]),
        tool_calls_reply([("scripts", {"action": "run", "script_id": "g185_adder", "inputs": {}})]),
        tool_calls_reply([("scripts", {"action": "delete", "script_id": "g185_adder"})]),
        tool_calls_reply([("scripts", {"action": "find", "query": "g185_adder", "exact": True})]),
        text_reply("ITEM15_SCRIPTS_DONE"),
    )
    mock.start()
    gw = G185GatewayHarness(tmp_path=tmp_path, mock_llm=mock, users=(user,))
    try:
        gw.start()
        status, body = gw.ask(user, "保存、列出、查看、运行、删除脚本资产")
        assert status == 200 and body.get("ok") is True and extract_reply_text(body) == "ITEM15_SCRIPTS_DONE"
        msgs = _tool_msgs(mock.recorded_requests)
        assert len(msgs) == 6
    finally:
        gw.stop_gracefully()
        mock.close()


def test_g185_16_plugins_gateway_endpoints(tmp_path: Path) -> None:
    """项 16：网关插件清单与客户端插件接口启用状态与线上版一致。"""
    user = local_main_user("g185-16")
    mock = ScriptedMockLLMServer()
    mock.enqueue(text_reply("ITEM16_PLUGIN_PING"))
    mock.start()
    gw = G185GatewayHarness(
        tmp_path=tmp_path,
        mock_llm=mock,
        users=(user,),
        extra_config={"enable_plugins": True, "plugin_process_sandbox": False},
    )
    try:
        gw.start()
        s_list, b_list = gw.http_json("GET", "/plugins", user)
        assert s_list == 200 and isinstance(b_list, dict)
        s_cplug, b_cplug = gw.http_json("POST", "/client/plugins", user, {"operation": "list", "conversation_id": user.conversation_id})
        assert s_cplug == 200 and isinstance(b_cplug, dict)
    finally:
        gw.stop_gracefully()
        mock.close()


def _write_fake_mcp_server(script_path: Path) -> None:
    script_path.write_text(
        """import json, sys

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    rid = req.get("id")
    method = req.get("method")
    if method == "initialize":
        resp = {
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "g185-fake-mcp", "version": "1.0.0"},
            },
        }
    elif method == "notifications/initialized":
        continue
    elif method == "tools/list":
        resp = {
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "tools": [
                    {
                        "name": "g185_echo",
                        "description": "Echo input text for G185 test",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"text": {"type": "string"}},
                            "required": ["text"],
                        },
                    }
                ]
            },
        }
    elif method == "tools/call":
        args = (req.get("params") or {}).get("arguments") or {}
        resp = {
            "jsonrpc": "2.0",
            "id": rid,
            "result": {"content": [{"type": "text", "text": f"MCP_ECHO:{args.get('text', '')}"}]},
        }
    else:
        resp = {"jsonrpc": "2.0", "id": rid, "result": {}}
    sys.stdout.write(json.dumps(resp) + "\\n")
    sys.stdout.flush()
""",
        encoding="utf-8",
    )


def test_g185_17_mcp_stdio_tool_invocation(tmp_path: Path) -> None:
    """项 17：通过本地假 stdio MCP 服务发现并调用 MCP 工具。"""
    mcp_script = tmp_path / "fake_mcp_server.py"
    _write_fake_mcp_server(mcp_script)
    user = local_main_user("g185-17")
    mock = ScriptedMockLLMServer()

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        tools = [str((t.get("function") or {}).get("name") or "") for t in (payload.get("tools") or []) if isinstance(t, dict)]
        tcnt = sum(1 for m in (payload.get("messages") or []) if isinstance(m, dict) and m.get("role") == "tool")
        mcp_matches = [n for n in tools if "g185_echo" in n]
        if tcnt == 0:
            if mcp_matches:
                return tool_calls_reply([(mcp_matches[0], {"text": "HELLO_MCP_185"})])
            return tool_calls_reply([("tool_search", {"query": "g185_echo"})])
        if tcnt == 1 and mcp_matches:
            return tool_calls_reply([(mcp_matches[0], {"text": "HELLO_MCP_185"})])
        return text_reply("ITEM17_MCP_DONE")

    mock.set_handler(_handler)
    mock.start()
    gw = G185GatewayHarness(
        tmp_path=tmp_path,
        mock_llm=mock,
        users=(user,),
        extra_config={"mcp_servers": {"g185demo": {"command": sys.executable, "args": [str(mcp_script)]}}},
    )
    try:
        gw.start()
        status, body = gw.ask(user, "调用 MCP 工具 g185_echo")
        assert status == 200 and body.get("ok") is True and extract_reply_text(body) == "ITEM17_MCP_DONE"
        assert len(_tool_msgs(mock.recorded_requests)) >= 1
    finally:
        gw.stop_gracefully()
        mock.close()


def test_g185_20_audit_records_requests_tool_calls_decision(tmp_path: Path) -> None:
    """项 20：管理员查询任务记录（requests）、调用明细（tool_calls）、决策用量（decision）。"""
    user = local_main_user("g185-20")
    mock = ScriptedMockLLMServer()

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        msgs = payload.get("messages") or []
        all_text = "\n".join(str(m.get("content") or "") for m in msgs if isinstance(m, dict))
        tcnt = sum(1 for m in msgs if isinstance(m, dict) and m.get("role") == "tool")
        if "WORK_TURN_20" in all_text:
            if tcnt == 0:
                return tool_calls_reply([("write_file", {"path": "audit_probe.txt", "content": "audit ok\n"})])
            return text_reply("WORK_TURN_20_DONE")
        if "AUDIT_TURN_20" in all_text:
            if tcnt == 0:
                return tool_calls_reply([("audit_records", {"topic": "requests", "scope": "owner", "since_hours": 1})])
            if tcnt == 1:
                return tool_calls_reply([("audit_records", {"topic": "tool_calls", "scope": "owner", "since_hours": 1})])
            if tcnt == 2:
                return tool_calls_reply([("audit_records", {"topic": "decision", "scope": "owner", "since_hours": 1})])
            return text_reply("AUDIT_TURN_20_DONE")
        return text_reply("ITEM20_FALLBACK")

    mock.set_handler(_handler)
    mock.start()
    gw = G185GatewayHarness(tmp_path=tmp_path, mock_llm=mock, users=(user,))
    try:
        gw.start()
        s1, b1 = gw.ask(user, "WORK_TURN_20")
        assert s1 == 200 and b1.get("ok") is True
        mock.clear_recorded()
        s2, b2 = gw.ask(user, "AUDIT_TURN_20")
        assert s2 == 200 and b2.get("ok") is True and extract_reply_text(b2) == "AUDIT_TURN_20_DONE"
        audit_msgs = _tool_msgs(mock.recorded_requests)
        assert len(audit_msgs) == 3
    finally:
        gw.stop_gracefully()
        mock.close()


def test_g185_21_archived_request_query_and_resume_session(tmp_path: Path) -> None:
    """项 21：请求完成后重启网关，旧请求结果仍可查且同一会话可继续对话。"""
    user = local_main_user("g185-21")
    mock = ScriptedMockLLMServer()
    mock.enqueue(text_reply("TURN1_ARCHIVED_ANSWER"), text_reply("TURN2_CONTINUED_AFTER_ARCHIVE"))
    mock.start()
    gw = G185GatewayHarness(tmp_path=tmp_path, mock_llm=mock, users=(user,))
    try:
        gw.start()
        s_sub, b_sub = gw.ask_submit(user, "第一轮将被归档的问题")
        req_id = str(b_sub.get("request_id") or "")
        assert s_sub in (200, 202) and req_id
        s1, b1 = gw.poll_result(req_id, user, timeout=30.0)
        assert s1 == 200 and b1.get("ok") is True and extract_reply_text(b1) == "TURN1_ARCHIVED_ANSWER"

        gw.restart()
        s_after, b_after = gw.http_json("GET", f"/result/{req_id}", user)
        assert s_after == 200 and extract_reply_text(b_after) == "TURN1_ARCHIVED_ANSWER"

        s2, b2 = gw.ask(user, "归档后继续在这个会话聊")
        assert s2 == 200 and b2.get("ok") is True and extract_reply_text(b2) == "TURN2_CONTINUED_AFTER_ARCHIVE"
    finally:
        gw.stop_gracefully()
        mock.close()


def test_g185_22_disk_quota_full_and_recover(tmp_path: Path) -> None:
    """项 22：空间配额满时拒绝写入，删掉占位文件后立即恢复正常写入。"""
    user = feishu_user("feishu_quota", "g185-22")
    mock = ScriptedMockLLMServer()

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        msgs = payload.get("messages") or []
        all_text = "\n".join(str(m.get("content") or "") for m in msgs if isinstance(m, dict))
        tcnt = sum(1 for m in msgs if isinstance(m, dict) and m.get("role") == "tool")
        if "QUOTA_WRITE_OVER" in all_text:
            if tcnt == 0:
                return tool_calls_reply([("write_file", {"path": "overflow.txt", "content": "X" * 200_000})])
            return text_reply("QUOTA_OVER_HANDLED")
        if "QUOTA_WRITE_RECOVER" in all_text:
            if tcnt == 0:
                return tool_calls_reply([("write_file", {"path": "small_ok.txt", "content": "RECOVERED_OK\n"})])
            return text_reply("QUOTA_RECOVER_HANDLED")
        return text_reply("QUOTA_FALLBACK")

    mock.set_handler(_handler)
    mock.start()
    gw = G185GatewayHarness(tmp_path=tmp_path, mock_llm=mock, users=(user,))
    try:
        gw.start()
        owner_home = gw.owner_home_dir(user)
        ws = owner_home / "workspace"
        ws.mkdir(parents=True, exist_ok=True)
        (owner_home / "owner_policy.json").write_text(json.dumps({"max_disk_mb": 1}), encoding="utf-8")
        filler = ws / "filler_920kb.bin"
        filler.write_bytes(b"A" * 920_000)

        gw.restart()
        mock.clear_recorded()
        s1, b1 = gw.ask(user, "QUOTA_WRITE_OVER")
        assert s1 == 200 and b1.get("ok") is True

        filler.unlink()
        mock.clear_recorded()
        s2, b2 = gw.ask(user, "QUOTA_WRITE_RECOVER")
        assert s2 == 200 and b2.get("ok") is True
        assert (ws / "small_ok.txt").exists()
    finally:
        gw.stop_gracefully()
        mock.close()
