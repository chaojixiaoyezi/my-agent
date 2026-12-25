"""G185 功能一致回归（新版固化断言）：项 6、7、8、9、19（子代理与目标模式）。"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from agent_py_agent.tests.support.g185_same_tools import (
    G185GatewayHarness,
    ScriptedMockLLMServer,
    extract_reply_text,
    local_main_user,
    messages_since_tag,
    text_reply,
    tool_calls_reply,
    tool_count_since_tag,
    wait_until,
)

pytestmark = pytest.mark.slow


def _has_user_msg(payload: dict[str, Any], tag: str) -> bool:
    return any(
        isinstance(m, dict) and m.get("role") == "user" and tag in str(m.get("content") or "")
        for m in (payload.get("messages") or [])
    )


def _panel_subagent_run_ids(panel: dict[str, Any]) -> list[str]:
    nodes = panel.get("nodes") or []
    return [
        str(n.get("run_id") or "")
        for n in nodes
        if isinstance(n, dict) and n.get("node_kind") == "subagent" and n.get("run_id")
    ]


def _assert_subagent_dispatch_ok(status: int, body: dict[str, Any]) -> None:
    """派发后台子代理后，前台回合正常结束：子代理未完时为 work_pending（ok=False），已完时为 done（ok=True）。"""
    assert status == 200, f"unexpected HTTP {status}: {body}"
    is_done = body.get("ok") is True and body.get("status") == "done"
    is_pending = body.get("ok") is False and body.get("status") == "work_pending"
    assert is_done or is_pending, f"unexpected subagent dispatch response: {body}"


def test_g185_06_single_subagent_and_view(tmp_path: Path) -> None:
    """项 6：建一个子代理干活并汇报，父代理收到且 /client/agent-view 可见。"""
    user = local_main_user("g185-06")
    mock = ScriptedMockLLMServer()
    state = {"sub_called": False}

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        if _has_user_msg(payload, "SUB_GOAL_ITEM6_UNIQUE"):
            state["sub_called"] = True
            return text_reply("SUB6_REPORT_PAYLOAD_OK")
        if messages_since_tag(payload, "PARENT_ASK_ITEM6") and tool_count_since_tag(payload, "PARENT_ASK_ITEM6") == 0:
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
        _assert_subagent_dispatch_ok(status, body)
        wait_until(lambda: state["sub_called"], timeout=25.0, interval=0.2, desc="subagent item6 called")
        vs, vb = gw.http_json(
            "POST", "/client/agent-view", user, {"conversation_id": user.conversation_id, "mode": "panel"}
        )
        assert vs == 200 and isinstance(vb, dict) and vb.get("ok") is True, f"agent-view failed: {vs} {vb}"
        run_ids = _panel_subagent_run_ids(vb)
        assert len(run_ids) >= 1, f"expected subagent in panel: {vb}"
    finally:
        gw.stop_gracefully()
        mock.close()


def test_g185_07_three_parallel_subagents_and_stop(tmp_path: Path) -> None:
    """项 7：一次建 3 个子代理并行，停掉其中一个再全部停掉。"""
    user = local_main_user("g185-07")
    mock = ScriptedMockLLMServer()
    slow_gate = {"release": False}

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        if any(_has_user_msg(payload, tag) for tag in ("SUB7_A", "SUB7_B", "SUB7_C")):
            deadline = time.monotonic() + 8.0
            while not slow_gate["release"] and time.monotonic() < deadline:
                time.sleep(0.1)
            return text_reply("SUB7_DONE")
        if messages_since_tag(payload, "PARENT_ASK_ITEM7") and tool_count_since_tag(payload, "PARENT_ASK_ITEM7") == 0:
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
        _assert_subagent_dispatch_ok(status, body)
        vs, vb = gw.http_json(
            "POST", "/client/agent-view", user, {"conversation_id": user.conversation_id, "mode": "panel"}
        )
        assert vs == 200 and isinstance(vb, dict) and vb.get("ok") is True, f"agent-view failed: {vs} {vb}"
        run_ids = _panel_subagent_run_ids(vb)
        assert len(run_ids) == 3, f"expected 3 subagents in panel: {vb}"
        def _stop_with_retry(rid: str, op_id: str) -> tuple[int, dict[str, Any]]:
            status_code, resp_body = 0, {}
            for _ in range(6):
                status_code, resp_body = gw.http_json(
                    "POST",
                    "/client/agent-stop",
                    user,
                    {"conversation_id": user.conversation_id, "run_id": rid, "operation_id": op_id},
                )
                if not (status_code == 503 and resp_body.get("error_code") == "AGENT_STOP_UNAVAILABLE"):
                    break
                time.sleep(0.3)
            return status_code, resp_body

        s1, b1 = _stop_with_retry(run_ids[0], "g185-07-stop-0")
        assert s1 in (200, 202) and b1.get("ok") is True, f"stop[0] failed: {s1} {b1}"
        for idx, rid in enumerate(run_ids[1:], start=1):
            sa, ba = _stop_with_retry(rid, f"g185-07-stop-{idx}")
            assert sa in (200, 202) and ba.get("ok") is True, f"stop[{idx}] failed: {sa} {ba}"
    finally:
        slow_gate["release"] = True
        gw.stop_gracefully()
        mock.close()


def test_g185_08_subagent_tool_writes_file_for_parent(tmp_path: Path) -> None:
    """项 8：子代理调用 write_file 写产物文件，父代理能读取到内容。"""
    user = local_main_user("g185-08")
    mock = ScriptedMockLLMServer()
    out_file_rel = "sub8_artifact.txt"
    state = {"sub_done": False}

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        if _has_user_msg(payload, "SUB8_WRITE_TASK"):
            if tool_count_since_tag(payload, "SUB8_WRITE_TASK") == 0:
                return tool_calls_reply([("write_file", {"path": out_file_rel, "content": "SUB8_ARTIFACT_CONTENT\n"})])
            state["sub_done"] = True
            return text_reply("SUB8_WROTE_FILE")
        if messages_since_tag(payload, "PARENT_READ_ITEM8"):
            if tool_count_since_tag(payload, "PARENT_READ_ITEM8") == 0:
                return tool_calls_reply([("read_file", {"path": out_file_rel})])
            return text_reply("PARENT8_READ_DONE")
        if messages_since_tag(payload, "PARENT_ASK_ITEM8"):
            if tool_count_since_tag(payload, "PARENT_ASK_ITEM8") == 0:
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
        _assert_subagent_dispatch_ok(s1, b1)
        target = gw.workspace_dir / out_file_rel
        wait_until(
            lambda: target.exists() and state["sub_done"],
            timeout=25.0,
            interval=0.25,
            desc="sub8 artifact written and subagent finished",
        )

        def _sub8_terminal() -> bool:
            vs, vb = gw.http_json(
                "POST", "/client/agent-view", user, {"conversation_id": user.conversation_id, "mode": "panel"}
            )
            if vs != 200 or not isinstance(vb, dict):
                return False
            subs = [n for n in (vb.get("nodes") or []) if isinstance(n, dict) and n.get("node_kind") == "subagent"]
            return bool(subs) and all(n.get("terminal") is True for n in subs)

        wait_until(_sub8_terminal, timeout=20.0, interval=0.25, desc="sub8 terminal in panel")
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
        if _has_user_msg(payload, "SUB9_LONG_TASK"):
            time.sleep(4.0)
            return text_reply("SUB9_FINISHED_AFTER_WAIT")
        if messages_since_tag(payload, "PARENT_ASK_ITEM9") and tool_count_since_tag(payload, "PARENT_ASK_ITEM9") == 0:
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
        _assert_subagent_dispatch_ok(s1, b1)
        time.sleep(1.0)
        gw.restart()
        vs, vb = gw.http_json(
            "POST", "/client/agent-view", user, {"conversation_id": user.conversation_id, "mode": "panel"}
        )
        assert vs == 200 and isinstance(vb, dict) and vb.get("ok") is True, f"agent-view after restart: {vs} {vb}"
    finally:
        gw.stop_gracefully()
        mock.close()


def test_g185_19_goal_mode_multi_round_completion(tmp_path: Path) -> None:
    """项 19：通过 /goal 启动持续目标，多轮调用工具写产物并调用 update_goal(complete) 收尾。"""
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
        if n == 4:
            return tool_calls_reply([("update_goal", {"status": "complete"})])
        return text_reply("GOAL_MODE_COMPLETED_ALL_ROUNDS")

    mock.set_handler(_handler)
    mock.start()
    gw = G185GatewayHarness(tmp_path=tmp_path, mock_llm=mock, users=(user,))
    try:
        gw.start()
        s_goal, b_goal = gw.ask_submit(user, "/goal 多轮完成目标任务并校验产物")
        assert s_goal == 200 and b_goal.get("ok") is True, f"/goal create failed: {s_goal} {b_goal}"
        step1 = gw.workspace_dir / "goal_step1.txt"
        step2 = gw.workspace_dir / "goal_step2.txt"
        wait_until(
            lambda: step1.exists() and step2.exists() and step["n"] >= 5,
            timeout=45.0,
            interval=0.2,
            desc="goal mode completed all rounds",
        )
        assert step1.read_text(encoding="utf-8") == "step1\n"
        assert step2.read_text(encoding="utf-8") == "step2\n"
        assert len(mock.recorded_requests) >= 5
        s_view, b_view = gw.ask_submit(user, "/goal")
        assert s_view == 200 and b_view.get("ok") is True, f"/goal view failed: {s_view} {b_view}"
        view_text = str(b_view.get("message") or extract_reply_text(b_view))
        assert "当前没有持续目标" in view_text, f"/goal view body: {b_view}"
    finally:
        gw.stop_gracefully()
        mock.close()
