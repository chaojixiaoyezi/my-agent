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
    all_tool_messages,
    extract_reply_text,
    feishu_user,
    local_main_user,
    messages_since_tag,
    text_reply,
    tool_calls_reply,
    tool_count_since_tag,
    tool_messages_since_tag,
)

pytestmark = pytest.mark.slow


def test_g185_13_memory_remember_list_search(tmp_path: Path) -> None:
    """项 13：记忆（remember 新增/列出、/client/memory 入口、memory_search 跨会话检索）。"""
    user = local_main_user("g185-13")
    mock = ScriptedMockLLMServer()

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        if messages_since_tag(payload, "MEM_QUERY_TURN"):
            if tool_count_since_tag(payload, "MEM_QUERY_TURN") == 0:
                return tool_calls_reply([("memory_search", {"query": "8088"})])
            return text_reply("MEM_QUERY_DONE")
        if messages_since_tag(payload, "MEM_ADD_TURN"):
            tcnt = tool_count_since_tag(payload, "MEM_ADD_TURN")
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
        return text_reply("MEM_FALLBACK")

    mock.set_handler(_handler)
    mock.start()
    gw = G185GatewayHarness(tmp_path=tmp_path, mock_llm=mock, users=(user,))
    try:
        gw.start()
        s1, b1 = gw.ask(user, "MEM_ADD_TURN 记住服务端口是8088")
        assert s1 == 200 and b1.get("ok") is True and len(tool_messages_since_tag(mock.recorded_requests, "MEM_ADD_TURN")) == 2
        ms, mb = gw.http_json("POST", "/client/memory", user, {"operation": "list", "conversation_id": user.conversation_id})
        assert ms == 200 and isinstance(mb, dict)
        mock.clear_recorded()
        s2, b2 = gw.ask(user, "MEM_QUERY_TURN 查一下端口记忆", conversation_id="g185-13-conv2")
        assert s2 == 200 and b2.get("ok") is True and len(tool_messages_since_tag(mock.recorded_requests, "MEM_QUERY_TURN")) == 1
    finally:
        gw.stop_gracefully()
        mock.close()


def test_g185_14_skills_user_create_edit_disable(tmp_path: Path) -> None:
    """项 14：用户自定义技能读取、修改内容后立即生效、删除停用后不再命中。"""
    user = local_main_user("g185-14")
    mock = ScriptedMockLLMServer()

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        if messages_since_tag(payload, "SKILL_TURN_3"):
            if tool_count_since_tag(payload, "SKILL_TURN_3") == 0:
                return tool_calls_reply([("skill_search", {"action": "get", "skill_id": "g185_custom_skill"})])
            return text_reply("SKILL_T3_DONE")
        if messages_since_tag(payload, "SKILL_TURN_2"):
            if tool_count_since_tag(payload, "SKILL_TURN_2") == 0:
                return tool_calls_reply([("skill_search", {"action": "get", "skill_id": "g185_custom_skill"})])
            return text_reply("SKILL_T2_DONE")
        if messages_since_tag(payload, "SKILL_TURN_1"):
            tcnt = tool_count_since_tag(payload, "SKILL_TURN_1")
            if tcnt == 0:
                return tool_calls_reply([("skill_search", {"action": "search", "query": "g185_custom_skill"})])
            if tcnt == 1:
                return tool_calls_reply([("skill_search", {"action": "get", "skill_id": "g185_custom_skill"})])
            return text_reply("SKILL_T1_DONE")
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
        assert s1 == 200 and b1.get("ok") is True and extract_reply_text(b1) == "SKILL_T1_DONE"
        t1_msgs = tool_messages_since_tag(mock.recorded_requests, "SKILL_TURN_1")
        assert any("VERSION_ONE_MARKER" in m for m in t1_msgs)

        time.sleep(2.1)
        skill_md.write_text(
            "---\nname: g185_custom_skill\ndescription: G185 自定义测试技能 V2\n---\n\n# G185 Skill\nVERSION_TWO_MARKER\n",
            encoding="utf-8",
        )
        mock.clear_recorded()
        s2, b2 = gw.ask(user, "SKILL_TURN_2")
        assert s2 == 200 and b2.get("ok") is True and extract_reply_text(b2) == "SKILL_T2_DONE"
        t2_msgs = tool_messages_since_tag(mock.recorded_requests, "SKILL_TURN_2")
        assert len(t2_msgs) == 1
        assert "VERSION_TWO_MARKER" in t2_msgs[0], f"turn2 skill_search(get) output: {t2_msgs[0]}"

        time.sleep(2.1)
        skill_md.unlink()
        skill_dir.rmdir()
        mock.clear_recorded()
        s3, b3 = gw.ask(user, "SKILL_TURN_3")
        assert s3 == 200 and b3.get("ok") is True and extract_reply_text(b3) == "SKILL_T3_DONE"
        t3_msgs = tool_messages_since_tag(mock.recorded_requests, "SKILL_TURN_3")
        assert len(t3_msgs) == 1
        assert "VERSION_TWO_MARKER" not in t3_msgs[0]
        assert '"found": false' in t3_msgs[0].lower() or "没有这个名称" in t3_msgs[0]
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
        msgs = all_tool_messages(mock.recorded_requests)
        assert len(msgs) == 6
    finally:
        gw.stop_gracefully()
        mock.close()


def test_g185_16_plugins_gateway_endpoints(tmp_path: Path) -> None:
    """项 16：网关 /client/plugins 目录与 /plugins list 命令接口启用状态与线上版一致。"""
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
        s_cat, b_cat = gw.http_json(
            "POST", "/client/plugins", user, {"operation": "catalog", "conversation_id": user.conversation_id}
        )
        assert s_cat == 200 and b_cat.get("ok") is True and isinstance(b_cat.get("catalog"), dict), f"cat={s_cat} {b_cat}"
        s_cmd, b_cmd = gw.http_json(
            "POST",
            "/client/plugins",
            user,
            {
                "operation": "command",
                "command": "/plugins list",
                "conversation_id": user.conversation_id,
                "catalog_revision": b_cat["catalog"]["revision"],
            },
        )
        assert s_cmd == 200 and b_cmd.get("ok") is True and isinstance(b_cmd, dict), f"cmd={s_cmd} {b_cmd}"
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
        assert len(all_tool_messages(mock.recorded_requests)) >= 1
    finally:
        gw.stop_gracefully()
        mock.close()


def test_g185_20_audit_records_requests_tool_calls_decision(tmp_path: Path) -> None:
    """项 20：管理员查询任务记录（requests）、调用明细（tool_calls）、决策用量（decision）。"""
    user = local_main_user("g185-20")
    mock = ScriptedMockLLMServer()

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        if messages_since_tag(payload, "AUDIT_TURN_20"):
            tcnt = tool_count_since_tag(payload, "AUDIT_TURN_20")
            if tcnt == 0:
                return tool_calls_reply([("audit_records", {"topic": "requests", "scope": "owner", "since_hours": 1})])
            if tcnt == 1:
                return tool_calls_reply([("audit_records", {"topic": "tool_calls", "scope": "owner", "since_hours": 1})])
            if tcnt == 2:
                return tool_calls_reply([("audit_records", {"topic": "decision", "scope": "owner", "since_hours": 1})])
            return text_reply("AUDIT_TURN_20_DONE")
        if messages_since_tag(payload, "WORK_TURN_20"):
            if tool_count_since_tag(payload, "WORK_TURN_20") == 0:
                return tool_calls_reply([("write_file", {"path": "audit_probe.txt", "content": "audit ok\n"})])
            return text_reply("WORK_TURN_20_DONE")
        return text_reply("ITEM20_FALLBACK")

    mock.set_handler(_handler)
    mock.start()
    gw = G185GatewayHarness(tmp_path=tmp_path, mock_llm=mock, users=(user,))
    try:
        gw.start()
        s1, b1 = gw.ask(user, "WORK_TURN_20")
        assert s1 == 200 and b1.get("ok") is True and extract_reply_text(b1) == "WORK_TURN_20_DONE"
        mock.clear_recorded()
        s2, b2 = gw.ask(user, "AUDIT_TURN_20")
        assert s2 == 200 and b2.get("ok") is True and extract_reply_text(b2) == "AUDIT_TURN_20_DONE"
        audit_msgs = tool_messages_since_tag(mock.recorded_requests, "AUDIT_TURN_20")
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

    gw = G185GatewayHarness(tmp_path=tmp_path, mock_llm=mock, users=(user,))
    owner_home = gw.owner_home_dir(user)
    ws = owner_home / "workspace"
    overflow_path = ws / "overflow.txt"
    recover_path = ws / "small_ok.txt"

    filler = ws / "filler_quota.bin"
    filler_size_box = [6 * 1024 * 1024]

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        if messages_since_tag(payload, "QUOTA_WRITE_RECOVER"):
            if tool_count_since_tag(payload, "QUOTA_WRITE_RECOVER") == 0:
                return tool_calls_reply([("write_file", {"path": str(recover_path), "content": "RECOVERED_OK\n"})])
            return text_reply("QUOTA_RECOVER_HANDLED")
        if messages_since_tag(payload, "QUOTA_WRITE_OVER"):
            if tool_count_since_tag(payload, "QUOTA_WRITE_OVER") == 0:
                if not filler.exists():
                    filler.write_bytes(b"A" * filler_size_box[0])
                return tool_calls_reply([("write_file", {"path": str(overflow_path), "content": "OVERFLOW_CONTENT\n"})])
            return text_reply("QUOTA_OVER_HANDLED")
        return text_reply("QUOTA_FALLBACK")

    mock.set_handler(_handler)
    mock.start()
    try:
        gw.start()
        ws.mkdir(parents=True, exist_ok=True)
        current_used = sum(p.stat().st_size for p in owner_home.rglob("*") if p.is_file())
        max_disk_mb = (current_used // (1024 * 1024)) + 8
        quota_file = owner_home / "quota.json"
        quota_payload = json.loads(quota_file.read_text(encoding="utf-8")) if quota_file.exists() else {}
        quota_payload["max_disk_mb"] = max_disk_mb
        quota_file.write_text(json.dumps(quota_payload), encoding="utf-8")
        filler_size_box[0] = (max_disk_mb * 1024 * 1024 - current_used) + 1024 * 1024

        gw.restart()
        mock.clear_recorded()
        s1, b1 = gw.ask(user, "QUOTA_WRITE_OVER")
        assert s1 == 200 and b1.get("ok") is True and extract_reply_text(b1) == "QUOTA_OVER_HANDLED", (
            f"s1={s1} b1={b1} log={gw.current_log_path.read_text(encoding='utf-8', errors='replace')[-1500:]}"
        )
        t1_msgs = tool_messages_since_tag(mock.recorded_requests, "QUOTA_WRITE_OVER")
        assert len(t1_msgs) == 1, f"t1_msgs={t1_msgs}"
        assert "OWNER_DISK_QUOTA_EXCEEDED" in t1_msgs[0] or "status=failed" in t1_msgs[0], f"t1_msg={t1_msgs[0]}"
        assert not overflow_path.exists()

        filler.unlink()
        mock.clear_recorded()
        s2, b2 = gw.ask(user, "QUOTA_WRITE_RECOVER")
        assert s2 == 200 and b2.get("ok") is True and extract_reply_text(b2) == "QUOTA_RECOVER_HANDLED", f"s2={s2} b2={b2}"
        t2_msgs = tool_messages_since_tag(mock.recorded_requests, "QUOTA_WRITE_RECOVER")
        assert len(t2_msgs) == 1 and "status=failed" not in t2_msgs[0], f"t2_msgs={t2_msgs}"
        assert recover_path.read_text(encoding="utf-8") == "RECOVERED_OK\n"
    finally:
        gw.stop_gracefully()
        mock.close()
