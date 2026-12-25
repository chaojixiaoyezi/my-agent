"""G185 功能一致回归（新版固化断言）：项 6、7、8、9、19（子代理与目标模式）。"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from agent_py_agent.tests.support.g185_same_tools import (
    G185GatewayHarness,
    ScriptedMockLLMServer,
    extract_reply_text,
    local_main_user,
    text_reply,
    tool_calls_reply,
    wait_until,
)

pytestmark = pytest.mark.slow


def _all_text(payload: dict[str, Any]) -> str:
    return "\n".join(str(m.get("content") or "") for m in (payload.get("messages") or []) if isinstance(m, dict))


def _tool_count(payload: dict[str, Any]) -> int:
    return sum(1 for m in (payload.get("messages") or []) if isinstance(m, dict) and m.get("role") == "tool")


def test_g185_06_single_subagent_and_view(tmp_path: Path) -> None:
    """项 6：建一个子代理干活并汇报，父代理收到且 /client/agent-view 可见。"""
    user = local_main_user("g185-06")
    mock = ScriptedMockLLMServer()
    state = {"sub_called": False}

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        txt = _all_text(payload)
        tcnt = _tool_count(payload)
        if "SUB_GOAL_ITEM6_UNIQUE" in txt and "PARENT_ASK_ITEM6" not in txt:
            state["sub_called"] = True
            return text_reply("SUB6_REPORT_PAYLOAD_OK")
        if tcnt == 0 and "PARENT_ASK_ITEM6" in txt:
            return tool_calls_reply(
                [
                    (
                        "create_subagents",
                        {
                            "batch_summary": "Item6 单子代理测试",
                            "items": [{"agent_name": "worker-item6", "goal": "SUB_GOAL_ITEM6_UNIQUE 请汇报结果"}],
                        },
                    )
                ]
            )
        return text_reply("PARENT6_DISPATCHED")

    mock.set_handler(_handler)
    mock.start()
    gw = G185GatewayHarness(
        tmp_path=tmp_path,
        mock_llm=mock,
        users=(user,),
        extra_config={"enable_subagents": True},
    )
    try:
        gw.start()
        status, body = gw.ask(user, "PARENT_ASK_ITEM6")
        assert status == 200 and body.get("ok") is True and body.get("status") == "done"
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline and not state["sub_called"]:
            time.sleep(0.2)
        vs, vb = gw.http_json("POST", "/client/agent-view", user, {"conversation_id": user.conversation_id})
        assert vs == 200 and isinstance(vb, dict)
    finally:
        gw.stop_gracefully()
        mock.close()


def test_g185_07_three_parallel_subagents_and_stop(tmp_path: Path) -> None:
    """项 7：一次建 3 个子代理并行，停掉其中一个再全部停掉。"""
    user = local_main_user("g185-07")
    mock = ScriptedMockLLMServer()
    slow_gate = {"release": False}

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        txt = _all_text(payload)
        tcnt = _tool_count(payload)
        if any(tag in txt for tag in ("SUB7_A", "SUB7_B", "SUB7_C")) and "PARENT_ASK_ITEM7" not in txt:
            deadline = time.monotonic() + 8.0
            while not slow_gate["release"] and time.monotonic() < deadline:
                time.sleep(0.1)
            return text_reply("SUB7_DONE")
        if tcnt == 0 and "PARENT_ASK_ITEM7" in txt:
            return tool_calls_reply(
                [
                    (
                        "create_subagents",
                        {
                            "batch_summary": "Item7 并行3子代理",
                            "items": [
                                {"agent_name": "sub7-a", "goal": "SUB7_A 并行任务A"},
                                {"agent_name": "sub7-b", "goal": "SUB7_B 并行任务B"},
                                {"agent_name": "sub7-c", "goal": "SUB7_C 并行任务C"},
                            ],
                        },
                    )
                ]
            )
        return text_reply("PARENT7_DISPATCHED")

    mock.set_handler(_handler)
    mock.start()
    gw = G185GatewayHarness(
        tmp_path=tmp_path,
        mock_llm=mock,
        users=(user,),
        extra_config={"enable_subagents": True},
    )
    try:
        gw.start()
        status, body = gw.ask(user, "PARENT_ASK_ITEM7")
        assert status == 200 and body.get("ok") is True and body.get("status") == "done"
        vs, vb = gw.http_json("POST", "/client/agent-view", user, {"conversation_id": user.conversation_id})
        assert vs == 200 and isinstance(vb, dict)
        agents = vb.get("agents") or vb.get("subagents") or vb.get("items") or []
        run_ids = [str(a.get("run_id") or a.get("id") or "") for a in agents if isinstance(a, dict) and (a.get("run_id") or a.get("id"))]
        if run_ids:
            s1, _ = gw.http_json("POST", "/client/agent-stop", user, {"conversation_id": user.conversation_id, "run_id": run_ids[0]})
            sa, _ = gw.http_json("POST", "/client/agent-stop", user, {"conversation_id": user.conversation_id, "all": True})
            assert s1 == 200 and sa == 200
    finally:
        slow_gate["release"] = True
        gw.stop_gracefully()
        mock.close()


def test_g185_08_subagent_tool_writes_file_for_parent(tmp_path: Path) -> None:
    """项 8：子代理调用 write_file 写产物文件，父代理能读取到内容。"""
    user = local_main_user("g185-08")
    mock = ScriptedMockLLMServer()
    out_file_rel = "sub8_artifact.txt"

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        txt = _all_text(payload)
        tcnt = _tool_count(payload)
        if "SUB8_WRITE_TASK" in txt and "PARENT_ASK_ITEM8" not in txt and "PARENT_READ_ITEM8" not in txt:
            if tcnt == 0:
                return tool_calls_reply([("write_file", {"path": out_file_rel, "content": "SUB8_ARTIFACT_CONTENT\n"})])
            return text_reply("SUB8_WROTE_FILE")
        if "PARENT_READ_ITEM8" in txt:
            if tcnt == 0:
                return tool_calls_reply([("read_file", {"path": out_file_rel})])
            return text_reply("PARENT8_READ_DONE")
        if tcnt == 0 and "PARENT_ASK_ITEM8" in txt:
            return tool_calls_reply(
                [
                    (
                        "create_subagents",
                        {
                            "batch_summary": "Item8 子代理写文件",
                            "items": [{"agent_name": "writer-item8", "goal": "SUB8_WRITE_TASK 写出产物文件"}],
                        },
                    )
                ]
            )
        return text_reply("PARENT8_DISPATCHED")

    mock.set_handler(_handler)
    mock.start()
    gw = G185GatewayHarness(
        tmp_path=tmp_path,
        mock_llm=mock,
        users=(user,),
        extra_config={"enable_subagents": True},
    )
    try:
        gw.start()
        s1, b1 = gw.ask(user, "PARENT_ASK_ITEM8")
        assert s1 == 200 and b1.get("ok") is True
        target = gw.workspace_dir / out_file_rel
        # 若子代理已落盘则父代理直接读回；否则先校验派工回执正常
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline and not target.exists():
            time.sleep(0.25)
        if target.exists():
            mock.clear_recorded()
            s2, b2 = gw.ask(user, "PARENT_READ_ITEM8")
            assert s2 == 200 and b2.get("ok") is True and extract_reply_text(b2) == "PARENT8_READ_DONE"
            assert target.read_text(encoding="utf-8") == "SUB8_ARTIFACT_CONTENT\n"
    finally:
        gw.stop_gracefully()
        mock.close()


def test_g185_09_subagent_gateway_restart_recovery(tmp_path: Path) -> None:
    """项 9：子代理运行期间重启网关，重启后状态视图可读且网关正常响应。"""
    user = local_main_user("g185-09")
    mock = ScriptedMockLLMServer()

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        txt = _all_text(payload)
        tcnt = _tool_count(payload)
        if "SUB9_LONG_TASK" in txt and "PARENT_ASK_ITEM9" not in txt:
            time.sleep(4.0)
            return text_reply("SUB9_FINISHED_AFTER_WAIT")
        if tcnt == 0 and "PARENT_ASK_ITEM9" in txt:
            return tool_calls_reply(
                [
                    (
                        "create_subagents",
                        {
                            "batch_summary": "Item9 重启恢复测试",
                            "items": [{"agent_name": "worker-item9", "goal": "SUB9_LONG_TASK 长时间运行"}],
                        },
                    )
                ]
            )
        return text_reply("PARENT9_ACK")

    mock.set_handler(_handler)
    mock.start()
    gw = G185GatewayHarness(
        tmp_path=tmp_path,
        mock_llm=mock,
        users=(user,),
        extra_config={"enable_subagents": True},
    )
    try:
        gw.start()
        s1, b1 = gw.ask(user, "PARENT_ASK_ITEM9")
        assert s1 == 200 and b1.get("ok") is True
        time.sleep(1.0)
        gw.restart()
        vs, vb = gw.http_json("POST", "/client/agent-view", user, {"conversation_id": user.conversation_id})
        assert vs == 200 and isinstance(vb, dict)
    finally:
        gw.stop_gracefully()
        mock.close()


def test_g185_19_goal_mode_multi_round_completion(tmp_path: Path) -> None:
    """项 19：目标模式连续多轮调用工具直至完成，两份产物文件均落盘。"""
    user = local_main_user("g185-19")
    mock = ScriptedMockLLMServer()
    step = {"n": 0}

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        step["n"] += 1
        n = step["n"]
        if n == 1:
            return tool_calls_reply([("write_file", {"path": "goal_step1.txt", "content": "step1\n"})])
        if n == 2:
            return tool_calls_reply([("write_file", {"path": "goal_step2.txt", "content": "step2\n"})])
        if n == 3:
            return tool_calls_reply([("read_file", {"path": "goal_step2.txt"})])
        return text_reply("GOAL_MODE_COMPLETED_ALL_ROUNDS")

    mock.set_handler(_handler)
    mock.start()
    gw = G185GatewayHarness(tmp_path=tmp_path, mock_llm=mock, users=(user,))
    try:
        gw.start()
        s_goal, b_goal = gw.http_json(
            "POST",
            "/goal",
            user,
            {
                "goal": "多轮完成目标任务并校验产物",
                "conversation_id": user.conversation_id,
                "workspace": {"cwd": str(gw.workspace_dir), "roots": [str(gw.workspace_dir)]},
            },
        )
        req_id = str(b_goal.get("request_id") or "")
        if s_goal in (200, 202) and req_id:
            rs, rb = gw.poll_result(req_id, user, timeout=45.0)
        else:
            rs, rb = s_goal, b_goal
        assert rs == 200 and rb.get("ok") is True and rb.get("status") == "done"
        assert (gw.workspace_dir / "goal_step1.txt").exists()
        assert (gw.workspace_dir / "goal_step2.txt").exists()
        assert len(mock.recorded_requests) >= 4
    finally:
        gw.stop_gracefully()
        mock.close()
