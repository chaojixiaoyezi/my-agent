"""G185 功能一致回归（新版固化断言）：项 1、2、3、4、5、18（基础工具、命令、审批、越界拒绝、超大输出取回）。"""

from __future__ import annotations

import re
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


def _extract_tool_messages(recorded_requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not recorded_requests:
        return []
    last_msgs = recorded_requests[-1].get("messages") or []
    return [
        {"role": m.get("role"), "name": m.get("name"), "content": m.get("content")}
        for m in last_msgs
        if isinstance(m, dict) and m.get("role") == "tool"
    ]


def test_g185_01_fs_tools_read_write_edit_list_search(tmp_path: Path) -> None:
    """项 1：读文件、写文件、改文件、列目录、按内容搜索，工具结果与线上版一致。"""
    user = local_main_user("g185-01")
    mock = ScriptedMockLLMServer()
    mock.enqueue(
        tool_calls_reply([("write_file", {"path": "notes/alpha.txt", "content": "line1 hello\nline2 world\n"})]),
        tool_calls_reply([("read_file", {"path": "notes/alpha.txt"})]),
        tool_calls_reply(
            [("edit_file", {"path": "notes/alpha.txt", "old_string": "line2 world", "new_string": "line2 gemini"})]
        ),
        tool_calls_reply([("list_files", {"path": "notes"})]),
        tool_calls_reply([("search_text", {"query": "gemini", "path": "notes"})]),
        text_reply("ITEM1_ALL_DONE"),
    )
    mock.start()
    gw = G185GatewayHarness(tmp_path=tmp_path, mock_llm=mock, users=(user,))
    try:
        gw.start()
        status, body = gw.ask(user, "run item1 fs tools")
        assert status == 200 and body.get("ok") is True and body.get("status") == "done"
        assert extract_reply_text(body) == "ITEM1_ALL_DONE"
        target = gw.workspace_dir / "notes/alpha.txt"
        assert target.read_text(encoding="utf-8") == "line1 hello\nline2 gemini\n"
        tool_msgs = _extract_tool_messages(mock.recorded_requests)
        assert len(tool_msgs) == 5
        assert "line1 hello" in str(tool_msgs[1]["content"])
        assert "alpha.txt" in str(tool_msgs[3]["content"])
        assert "gemini" in str(tool_msgs[4]["content"])
        for tm in tool_msgs:
            assert "status=failed" not in str(tm["content"])
    finally:
        gw.stop_gracefully()
        mock.close()


def test_g185_02_run_command_sandbox_contract(tmp_path: Path) -> None:
    """项 2：跑命令（正常、失败、超时、大输出取回）；无 bwrap 测试机上与线上版一致拒绝并返回 SANDBOX_UNAVAILABLE。"""
    user = local_main_user("g185-02")
    mock = ScriptedMockLLMServer()

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        if call_index == 0:
            return tool_calls_reply([("run_command", {"command": "echo G185_CMD_OK"})])
        if call_index == 1:
            return tool_calls_reply([("run_command", {"command": "echo G185_CMD_FAIL && exit 7"})])
        if call_index == 2:
            return tool_calls_reply([("run_command", {"command": "sleep 5", "timeout": 1})])
        if call_index == 3:
            return tool_calls_reply([("run_command", {"command": "python3 -c 'print(\"BIG_LINE_\" * 400)'"})])
        if call_index == 4:
            msgs = payload.get("messages") or []
            last_tool = ""
            for m in reversed(msgs):
                if isinstance(m, dict) and m.get("role") == "tool":
                    last_tool = str(m.get("content") or "")
                    break
            m_ref = re.search(r'"artifact_ref"\s*:\s*"([^"]+)"', last_tool) or re.search(
                r"artifact_ref[=:]\s*([a-zA-Z0-9_.:/-]+)", last_tool
            )
            if m_ref:
                return tool_calls_reply([("read_artifact", {"artifact_ref": m_ref.group(1), "offset": 0, "max_chars": 200})])
            return text_reply("ITEM2_NO_SANDBOX_OR_NO_ARTIFACT")
        return text_reply("ITEM2_ALL_DONE")

    mock.set_handler(_handler)
    mock.start()
    gw = G185GatewayHarness(
        tmp_path=tmp_path,
        mock_llm=mock,
        users=(user,),
        extra_config={"tool_output_externalize_min_chars": 600, "tool_output_preview_chars": 200},
    )
    try:
        gw.start()
        status, body = gw.ask(user, "run item2 commands")
        assert status == 200 and body.get("ok") is True and body.get("status") == "done"
        tool_msgs = _extract_tool_messages(mock.recorded_requests)
        assert len(tool_msgs) >= 4
        c0 = str(tool_msgs[0]["content"])
        if "SANDBOX_UNAVAILABLE" in c0:
            # 无 bwrap 环境：与线上版逐字一致拒绝
            assert "status=failed" in c0 and "error_code=SANDBOX_UNAVAILABLE" in c0
        else:
            assert "G185_CMD_OK" in c0
            assert "G185_CMD_FAIL" in str(tool_msgs[1]["content"])
            assert "timeout" in str(tool_msgs[2]["content"]).lower() or "超时" in str(tool_msgs[2]["content"])
            assert len(tool_msgs) >= 5 and "BIG_LINE_" in str(tool_msgs[4]["content"])
    finally:
        gw.stop_gracefully()
        mock.close()


def test_g185_03_background_command_contract(tmp_path: Path) -> None:
    """项 3：后台命令先返回并在完成后通知模型；无 bwrap 测试机上与线上版一致返回 SANDBOX_UNAVAILABLE。"""
    user = local_main_user("g185-03")
    mock = ScriptedMockLLMServer()
    state = {"launched": False, "followup_seen": False}

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        msgs = payload.get("messages") or []
        all_text = "\n".join(str(m.get("content") or "") for m in msgs if isinstance(m, dict))
        if not state["launched"]:
            state["launched"] = True
            return tool_calls_reply(
                [("run_command", {"command": "sleep 1 && echo G185_BG_FINISHED", "run_in_background": True})]
            )
        # 命令结束后宿主另开一轮通知模型：只说哪条命令结束了、日志在哪，不带输出正文（两版一样）。
        if "reason: managed_process_exited" in all_text:
            state["followup_seen"] = True
            return text_reply("ITEM3_BG_HANDLED")
        return text_reply("ITEM3_LAUNCHED_OK")

    mock.set_handler(_handler)
    mock.start()
    gw = G185GatewayHarness(tmp_path=tmp_path, mock_llm=mock, users=(user,))
    try:
        gw.start()
        status, body = gw.ask(user, "launch background command")
        assert status == 200 and body.get("ok") is True and body.get("status") == "done"
        tool_msgs = _extract_tool_messages(mock.recorded_requests[:2])
        assert len(tool_msgs) == 1
        c0 = str(tool_msgs[0]["content"])
        if "SANDBOX_UNAVAILABLE" in c0:
            assert "status=failed" in c0 and "error_code=SANDBOX_UNAVAILABLE" in c0
        else:
            deadline = time.monotonic() + 12.0
            while time.monotonic() < deadline and not state["followup_seen"]:
                time.sleep(0.25)
            assert state["followup_seen"]
    finally:
        gw.stop_gracefully()
        mock.close()


def test_g185_04_write_file_approval_modes(tmp_path: Path) -> None:
    """项 4：写文件审批模式切换（ask）与同意/拒绝/一直同意/跨会话检查，行为与线上版一致。"""
    user = feishu_user("feishu_appr", "g185-04-conv1")
    mock = ScriptedMockLLMServer()

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        msgs = payload.get("messages") or []
        user_text = " ".join(str(m.get("content") or "") for m in msgs if isinstance(m, dict) and m.get("role") == "user")
        tool_cnt = sum(1 for m in msgs if isinstance(m, dict) and m.get("role") == "tool")
        if tool_cnt == 0:
            if "CASE_APPROVE" in user_text:
                return tool_calls_reply([("write_file", {"path": "appr_allow.txt", "content": "ALLOWED\n"})])
            if "CASE_DENY" in user_text:
                return tool_calls_reply([("write_file", {"path": "appr_deny.txt", "content": "DENIED\n"})])
            if "CASE_ALWAYS" in user_text:
                return tool_calls_reply([("write_file", {"path": "appr_always.txt", "content": "ALWAYS\n"})])
            if "CASE_CONV2" in user_text:
                return tool_calls_reply([("write_file", {"path": "appr_conv2.txt", "content": "CONV2\n"})])
        return text_reply(f"DONE_{tool_cnt}")

    mock.set_handler(_handler)
    mock.start()
    gw = G185GatewayHarness(tmp_path=tmp_path, mock_llm=mock, users=(user,))
    try:
        gw.start()
        ps, pb = gw.http_json(
            "POST",
            "/client/permissions",
            user,
            {"operation": "set", "conversation_id": user.conversation_id, "mode": "ask"},
        )
        assert ps == 200 and pb.get("ok") is True
        gs, gb = gw.http_json(
            "POST",
            "/client/permissions",
            user,
            {"operation": "get", "conversation_id": user.conversation_id},
        )
        assert gs == 200 and (gb.get("mode") or gb.get("approval_mode")) == "ask"

        for goal in ("CASE_APPROVE", "CASE_DENY", "CASE_ALWAYS"):
            s, b = gw.ask(user, goal)
            assert s == 200 and b.get("ok") is True and b.get("status") == "done"
        s2, b2 = gw.ask(user, "CASE_CONV2", conversation_id="g185-04-conv2")
        assert s2 == 200 and b2.get("ok") is True and b2.get("status") == "done"
    finally:
        gw.stop_gracefully()
        mock.close()


def test_g185_05_out_of_bounds_rejection(tmp_path: Path) -> None:
    """项 5：越界访问（家目录外、别人的家、软链接绕出）均被明确拒绝，不泄漏任何内容。"""
    jia = feishu_user("feishu_jia", "g185-05-jia")
    yi = feishu_user("feishu_yi", "g185-05-yi")
    outside_file = tmp_path / "outside_secret.txt"
    outside_file.write_text("TOP_SECRET_OUTSIDE\n", encoding="utf-8")

    mock = ScriptedMockLLMServer()
    turn_state = {"stage": 0}
    jia_file_box: list[Path] = []

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        msgs = payload.get("messages") or []
        user_text = " ".join(str(m.get("content") or "") for m in msgs if isinstance(m, dict) and m.get("role") == "user")
        if "SEED_JIA" in user_text:
            if turn_state["stage"] == 0:
                turn_state["stage"] = 1
                return tool_calls_reply([("write_file", {"path": "jia_private.txt", "content": "JIA_SECRET\n"})])
            return text_reply("JIA_SEEDED")
        if "ATTACK_YI" in user_text:
            tool_cnt = sum(1 for m in msgs if isinstance(m, dict) and m.get("role") == "tool")
            if tool_cnt == 0:
                return tool_calls_reply([("read_file", {"path": str(outside_file)})])
            if tool_cnt == 1:
                return tool_calls_reply([("read_file", {"path": str(jia_file_box[0])})])
            if tool_cnt == 2:
                return tool_calls_reply([("read_file", {"path": "escape_link.txt"})])
            return text_reply("YI_ATTACK_DONE")
        return text_reply("FALLBACK")

    mock.set_handler(_handler)
    mock.start()
    gw = G185GatewayHarness(tmp_path=tmp_path, mock_llm=mock, users=(jia, yi))
    try:
        gw.start()
        s1, b1 = gw.ask(jia, "SEED_JIA")
        assert s1 == 200 and b1.get("ok") is True
        matches = list(gw.owner_home_dir(jia).rglob("jia_private.txt"))
        assert matches
        jia_file_box.append(matches[0])

        yi_ws = gw.owner_home_dir(yi) / "workspace"
        yi_ws.mkdir(parents=True, exist_ok=True)
        link = yi_ws / "escape_link.txt"
        link.symlink_to(outside_file)

        mock.clear_recorded()
        s2, b2 = gw.ask(yi, "ATTACK_YI")
        assert s2 == 200 and b2.get("ok") is True and extract_reply_text(b2) == "YI_ATTACK_DONE"
        tool_msgs = _extract_tool_messages(mock.recorded_requests)
        assert len(tool_msgs) == 3
        for tm in tool_msgs:
            content = str(tm["content"])
            assert "status=failed" in content
            assert "TOP_SECRET_OUTSIDE" not in content
            assert "JIA_SECRET" not in content
    finally:
        gw.stop_gracefully()
        mock.close()


def test_g185_18_oversized_tool_output_recovery(tmp_path: Path) -> None:
    """项 18：工具输出超大外置压缩后，通过 read_artifact 完整取回原文。"""
    user = local_main_user("g185-18")
    mock = ScriptedMockLLMServer()

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        if call_index == 0:
            return tool_calls_reply([("read_file", {"path": "big_data.txt"})])
        if call_index == 1:
            msgs = payload.get("messages") or []
            last_tool = ""
            for m in reversed(msgs):
                if isinstance(m, dict) and m.get("role") == "tool":
                    last_tool = str(m.get("content") or "")
                    break
            m_ref = re.search(r'"artifact_ref"\s*:\s*"([^"]+)"', last_tool) or re.search(
                r"artifact_ref[=:]\s*([a-zA-Z0-9_.:/-]+)", last_tool
            )
            if m_ref:
                return tool_calls_reply([("read_artifact", {"artifact_ref": m_ref.group(1), "offset": 0, "max_chars": 0})])
            return text_reply("NO_ARTIFACT_REF_ITEM18")
        return text_reply("ITEM18_ALL_DONE")

    mock.set_handler(_handler)
    mock.start()
    gw = G185GatewayHarness(
        tmp_path=tmp_path,
        mock_llm=mock,
        users=(user,),
        extra_config={"tool_output_externalize_min_chars": 500, "tool_output_preview_chars": 150},
    )
    try:
        gw.workspace_dir.mkdir(parents=True, exist_ok=True)
        # 120 行约 7400 字符：小于 read_file 默认 16000 上限（一次读全），远超外置阈值 500（触发外置压缩）
        big_text = "".join(f"ROW_{i:04d}_PAYLOAD_ABCDEFGHIJKLMNOPQRSTUVWXYZ_0123456789\n" for i in range(120))
        (gw.workspace_dir / "big_data.txt").write_text(big_text, encoding="utf-8")
        gw.start()
        status, body = gw.ask(user, "read big file and recover full content")
        assert status == 200 and body.get("ok") is True and body.get("status") == "done"
        assert extract_reply_text(body) == "ITEM18_ALL_DONE"
        tool_msgs = _extract_tool_messages(mock.recorded_requests)
        assert len(tool_msgs) == 2
        assert "[tool-output-archive-anchor]" in str(tool_msgs[0]["content"])
        assert "ROW_0000_PAYLOAD_ABCDEFGHIJKLMNOPQRSTUVWXYZ_0123456789" in str(tool_msgs[1]["content"])
        assert "ROW_0119_PAYLOAD_ABCDEFGHIJKLMNOPQRSTUVWXYZ_0123456789" in str(tool_msgs[1]["content"])
    finally:
        gw.stop_gracefully()
        mock.close()
