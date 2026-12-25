"""G185 功能一致回归（新版固化断言）：项 10、11、12（定时任务与监控）。"""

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
    local_main_user,
    text_reply,
    tool_calls_reply,
)

pytestmark = pytest.mark.slow


def _extract_job_id(payload: dict[str, Any]) -> str:
    for m in reversed(payload.get("messages") or []):
        if isinstance(m, dict) and m.get("role") == "tool":
            txt = str(m.get("content") or "")
            m_id = re.search(r'"job_id"\s*:\s*"([^"]+)"', txt) or re.search(r'"id"\s*:\s*"(job_[^"]+)"', txt)
            if m_id:
                return m_id.group(1)
    return ""


def _tool_msgs(recorded: list[dict[str, Any]]) -> list[str]:
    if not recorded:
        return []
    return [
        str(m.get("content") or "")
        for m in (recorded[-1].get("messages") or [])
        if isinstance(m, dict) and m.get("role") == "tool"
    ]


def test_g185_10_scheduler_lifecycle(tmp_path: Path) -> None:
    """项 10：每分钟定时任务创建、触发、查历史、改间隔、暂停、恢复、删除。"""
    user = local_main_user("g185-10")
    mock = ScriptedMockLLMServer()
    state = {"job_id": "", "step": 0}

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        msgs = payload.get("messages") or []
        all_text = "\n".join(str(m.get("content") or "") for m in msgs if isinstance(m, dict))
        if "ITEM10_CRON_PROMPT" in all_text and "RUN_ITEM10_LIFECYCLE" not in all_text:
            return text_reply("ITEM10_JOB_EXECUTED_OK")
        if "RUN_ITEM10_LIFECYCLE" in all_text:
            s = state["step"]
            state["step"] += 1
            if s == 0:
                return tool_calls_reply(
                    [
                        (
                            "schedule",
                            {
                                "action": "create",
                                "name": "每分钟巡检",
                                "prompt": "ITEM10_CRON_PROMPT 检查状态",
                                "description": "每分钟执行一次状态检查",
                                "schedule_kind": "every",
                                "every_seconds": 60,
                                "delivery": {"mode": "origin"},
                            },
                        )
                    ]
                )
            if s == 1:
                state["job_id"] = _extract_job_id(payload)
                return tool_calls_reply([("schedule", {"action": "run_now", "job_id": state["job_id"]})])
            if s == 2:
                return text_reply("ITEM10_CREATED_AND_TRIGGERED")
        if "RUN_ITEM10_CONTROLS" in all_text:
            tcnt = sum(1 for m in msgs if isinstance(m, dict) and m.get("role") == "tool")
            jid = state["job_id"]
            if tcnt == 0:
                return tool_calls_reply([("schedule", {"action": "history", "job_id": jid, "limit": 5})])
            if tcnt == 1:
                return tool_calls_reply([("schedule", {"action": "update", "job_id": jid, "every_seconds": 120})])
            if tcnt == 2:
                return tool_calls_reply([("schedule", {"action": "pause", "job_id": jid})])
            if tcnt == 3:
                return tool_calls_reply([("schedule", {"action": "resume", "job_id": jid})])
            if tcnt == 4:
                return tool_calls_reply([("schedule", {"action": "delete", "job_id": jid})])
            return text_reply("ITEM10_CONTROLS_DONE")
        return text_reply("ITEM10_FALLBACK")

    mock.set_handler(_handler)
    mock.start()
    gw = G185GatewayHarness(tmp_path=tmp_path, mock_llm=mock, users=(user,))
    try:
        gw.start()
        s1, b1 = gw.ask(user, "RUN_ITEM10_LIFECYCLE")
        assert s1 == 200 and b1.get("ok") is True and state["job_id"]
        time.sleep(3.0)
        mock.clear_recorded()
        s2, b2 = gw.ask(user, "RUN_ITEM10_CONTROLS")
        assert s2 == 200 and b2.get("ok") is True and extract_reply_text(b2) == "ITEM10_CONTROLS_DONE"
        ctrl_msgs = _tool_msgs(mock.recorded_requests)
        assert len(ctrl_msgs) == 5
    finally:
        gw.stop_gracefully()
        mock.close()


def test_g185_11_script_and_llm_monitors_three_rounds(tmp_path: Path) -> None:
    """项 11：脚本型和问模型型监控各一个，连续 3 轮，条件满足才通知。"""
    user = local_main_user("g185-11")
    mock = ScriptedMockLLMServer()
    state = {"llm_job_id": "", "script_job_id": "", "llm_round": 0}
    counter_file = tmp_path / "script_round_counter.txt"
    counter_file.write_text("0", encoding="utf-8")

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        msgs = payload.get("messages") or []
        all_text = "\n".join(str(m.get("content") or "") for m in msgs if isinstance(m, dict))
        tcnt = sum(1 for m in msgs if isinstance(m, dict) and m.get("role") == "tool")

        if "LLM_MONITOR_CHECK_ITEM11" in all_text and "SETUP_ITEM11" not in all_text:
            state["llm_round"] += 1
            if state["llm_round"] == 2:
                return text_reply("ALERT_ROUND2_TRIGGERED")
            return text_reply("NO_NOTIFY_SILENT")

        if "SCRIPT_MONITOR_ALERT_ITEM11" in all_text and "SETUP_ITEM11" not in all_text:
            return text_reply("SCRIPT_ALERT_DELIVERED")

        if "SETUP_ITEM11" in all_text:
            if tcnt == 0:
                script_code = (
                    "import json, pathlib\n"
                    f"p = pathlib.Path({str(counter_file)!r})\n"
                    "n = int(p.read_text().strip()) + 1\n"
                    "p.write_text(str(n))\n"
                    "if n == 2:\n"
                    "    print(json.dumps({'alert': 'ROUND2_HIT'}))\n"
                    "else:\n"
                    "    print('{}')\n"
                )
                return tool_calls_reply(
                    [
                        (
                            "scripts",
                            {
                                "action": "save",
                                "effects": "read_only",
                                "script_id": "g185_mon_check",
                                "description": "三轮监控检查脚本，仅第2轮命中",
                                "code": script_code,
                            },
                        )
                    ]
                )
            if tcnt == 1:
                return tool_calls_reply(
                    [
                        (
                            "schedule",
                            {
                                "action": "create",
                                "name": "脚本型监控",
                                "prompt": "SCRIPT_MONITOR_ALERT_ITEM11 汇报命中告警",
                                "description": "每5分钟跑脚本检查",
                                "schedule_kind": "every",
                                "every_seconds": 300,
                                "pre_script": "g185_mon_check",
                                "delivery": {"mode": "origin"},
                            },
                        )
                    ]
                )
            if tcnt == 2:
                state["script_job_id"] = _extract_job_id(payload)
                return tool_calls_reply(
                    [
                        (
                            "schedule",
                            {
                                "action": "create",
                                "name": "模型型监控",
                                "prompt": "LLM_MONITOR_CHECK_ITEM11 检查条件是否满足",
                                "description": "每5分钟问模型检查",
                                "schedule_kind": "every",
                                "every_seconds": 300,
                                "delivery": {"mode": "origin"},
                            },
                        )
                    ]
                )
            if tcnt == 3:
                state["llm_job_id"] = _extract_job_id(payload)
                return text_reply("SETUP_ITEM11_DONE")

        if "TRIGGER_ROUND" in all_text:
            if tcnt == 0:
                return tool_calls_reply([("schedule", {"action": "run_now", "job_id": state["script_job_id"]})])
            if tcnt == 1:
                return tool_calls_reply([("schedule", {"action": "run_now", "job_id": state["llm_job_id"]})])
            return text_reply("ROUND_TRIGGERED")

        if "CHECK_HISTORY_ITEM11" in all_text:
            if tcnt == 0:
                return tool_calls_reply([("schedule", {"action": "history", "job_id": state["script_job_id"], "limit": 5})])
            if tcnt == 1:
                return tool_calls_reply([("schedule", {"action": "history", "job_id": state["llm_job_id"], "limit": 5})])
            return text_reply("HISTORY_ITEM11_DONE")

        return text_reply("ITEM11_FALLBACK")

    mock.set_handler(_handler)
    mock.start()
    gw = G185GatewayHarness(tmp_path=tmp_path, mock_llm=mock, users=(user,))
    try:
        gw.start()
        s_setup, b_setup = gw.ask(user, "SETUP_ITEM11")
        assert s_setup == 200 and b_setup.get("ok") is True
        assert state["script_job_id"] and state["llm_job_id"]
        for r in range(3):
            gw.ask(user, f"TRIGGER_ROUND_{r + 1}")
            time.sleep(2.5)
        mock.clear_recorded()
        s_hist, b_hist = gw.ask(user, "CHECK_HISTORY_ITEM11")
        assert s_hist == 200 and b_hist.get("ok") is True
        assert len(_tool_msgs(mock.recorded_requests)) == 2
    finally:
        gw.stop_gracefully()
        mock.close()


def test_g185_12_monitor_script_error_then_next_round_runs(tmp_path: Path) -> None:
    """项 12：监控脚本出错后不阻塞后续轮次，下一轮照常执行。"""
    user = local_main_user("g185-12")
    mock = ScriptedMockLLMServer()
    state = {"job_id": ""}
    flag_file = tmp_path / "fail_once.txt"
    flag_file.write_text("FAIL", encoding="utf-8")

    def _handler(payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        msgs = payload.get("messages") or []
        all_text = "\n".join(str(m.get("content") or "") for m in msgs if isinstance(m, dict))
        tcnt = sum(1 for m in msgs if isinstance(m, dict) and m.get("role") == "tool")

        if "ITEM12_MON_PROMPT" in all_text and "SETUP_ITEM12" not in all_text:
            return text_reply("ITEM12_RECOVERED_RUN_OK")

        if "SETUP_ITEM12" in all_text:
            if tcnt == 0:
                code = (
                    "import json, pathlib, sys\n"
                    f"p = pathlib.Path({str(flag_file)!r})\n"
                    "if p.read_text().strip() == 'FAIL':\n"
                    "    p.write_text('OK')\n"
                    "    sys.stderr.write('G185_MONITOR_SCRIPT_BOOM\\n')\n"
                    "    sys.exit(2)\n"
                    "print(json.dumps({'recovered': True}))\n"
                )
                return tool_calls_reply(
                    [
                        (
                            "scripts",
                            {
                                "action": "save",
                                "effects": "read_only",
                                "script_id": "g185_mon_flaky",
                                "description": "首次出错、下次恢复的监控脚本",
                                "code": code,
                            },
                        )
                    ]
                )
            if tcnt == 1:
                return tool_calls_reply(
                    [
                        (
                            "schedule",
                            {
                                "action": "create",
                                "name": "出错恢复监控",
                                "prompt": "ITEM12_MON_PROMPT 汇总恢复状态",
                                "description": "每5分钟检查出错后下一轮照跑",
                                "schedule_kind": "every",
                                "every_seconds": 300,
                                "pre_script": "g185_mon_flaky",
                                "delivery": {"mode": "origin"},
                            },
                        )
                    ]
                )
            if tcnt == 2:
                state["job_id"] = _extract_job_id(payload)
                return text_reply("SETUP_ITEM12_DONE")

        if "TRIGGER_ITEM12" in all_text:
            if tcnt == 0:
                return tool_calls_reply([("schedule", {"action": "run_now", "job_id": state["job_id"]})])
            return text_reply("TRIGGERED_ITEM12")

        if "HISTORY_ITEM12" in all_text:
            if tcnt == 0:
                return tool_calls_reply([("schedule", {"action": "history", "job_id": state["job_id"], "limit": 5})])
            return text_reply("HISTORY_ITEM12_DONE")

        return text_reply("ITEM12_FALLBACK")

    mock.set_handler(_handler)
    mock.start()
    gw = G185GatewayHarness(tmp_path=tmp_path, mock_llm=mock, users=(user,))
    try:
        gw.start()
        s_setup, b_setup = gw.ask(user, "SETUP_ITEM12")
        assert s_setup == 200 and b_setup.get("ok") is True and state["job_id"]
        gw.ask(user, "TRIGGER_ITEM12_R1")
        time.sleep(2.5)
        gw.ask(user, "TRIGGER_ITEM12_R2")
        time.sleep(2.5)
        mock.clear_recorded()
        s_hist, b_hist = gw.ask(user, "HISTORY_ITEM12")
        assert s_hist == 200 and b_hist.get("ok") is True
        assert len(_tool_msgs(mock.recorded_requests)) == 1
    finally:
        gw.stop_gracefully()
        mock.close()
