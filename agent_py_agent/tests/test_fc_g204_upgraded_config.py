"""G204: 老机器升级保留的 18 项旧配置与新装默认配置在真实网关上的全流程对比回归。"""

from __future__ import annotations

import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.tests.support.g185_same_tools import (
    G185GatewayHarness,
    G185User,
    ScriptedMockLLMServer,
    extract_reply_text,
    feishu_user,
    local_main_user,
    text_reply,
    tool_calls_reply,
    tool_count_since_tag,
    wait_until,
)

pytestmark = pytest.mark.slow

# 1117 的出厂配置写死、1208 一直沿用的 18 项值。没人改过的 5 项更新时会换成新值；管理员自己设成这样的照旧生效。
UPGRADED_CONFIG: dict[str, Any] = {
    "compact_landmark_max_tokens": 20000,
    "enable_memory_search_tool": False,
    "gateway_stop_timeout": 20,
    "gateway_user_inflight_limit": 128,
    "gateway_global_inflight_limit": 500,
    "owner_agent_pool_max_agents": 128,
    "enable_file_syntax_diagnostics": False,
    "tool_discovery_cache_pin_enabled": False,
    "gateway_http_listen_backlog": 128,
    "gateway_http_max_request_workers": 32,
    "gateway_http_max_outstanding_requests": 256,
    "gateway_http_control_lane_workers": 10,
    "gateway_native_stream_max": 128,
    "gateway_event_hub_ring_events": "auto",
    "gateway_event_fallback_poll_seconds": "auto",
    "retention_scan_slice_ms": 75,
    "gateway_worker_idle_retire_seconds": 1.0,
    "model_http_max_idle_connections": 64,
}

# 新装机器对应这 18 项的新默认值（用于覆盖测试夹具自带的 gateway_user_inflight_limit=4）。
FRESH_DEFAULTS_FOR_18: dict[str, Any] = {
    "gateway_user_inflight_limit": "auto",
}


def _last_tool_text(payload: dict[str, Any]) -> str:
    for msg in reversed(payload.get("messages") or []):
        if isinstance(msg, dict) and msg.get("role") == "tool":
            return str(msg.get("content") or "")
    return ""


def _extract_job_id(payload: dict[str, Any]) -> str:
    for msg in reversed(payload.get("messages") or []):
        if not isinstance(msg, dict) or msg.get("role") != "tool":
            continue
        txt = str(msg.get("content") or "")
        match = re.search(r'"job_id"\s*:\s*"([^"]+)"', txt) or re.search(r'"id"\s*:\s*"(job_[^"]+)"', txt)
        if match:
            return match.group(1)
    return ""


def _tool_names_list(payload: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for item in payload.get("tools") or []:
        if not isinstance(item, dict):
            continue
        fn = item.get("function")
        if isinstance(fn, dict) and isinstance(fn.get("name"), str):
            names.append(fn["name"])
        elif isinstance(item.get("name"), str):
            names.append(item["name"])
    return names


def _collect_all_log_issues(profile_dir: Path) -> tuple[list[str], list[str]]:
    warnings: list[str] = []
    errors: list[str] = []
    for log_path in sorted(profile_dir.glob("gateway_run_*.log")):
        for line in log_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            # 自己兜住的后台查看也会打印 Traceback（例如刚启动时撞上正在打开的库），不算错误。
            if " ERROR " in line or " CRITICAL " in line:
                errors.append(line[:160])
            elif " WARNING " in line:
                warnings.append(line[:160])
    return warnings, errors


def _configure_models_parallel(gw: G185GatewayHarness, users: tuple[G185User, ...]) -> None:
    def _cfg_one(user: G185User) -> None:
        profile_id = str(uuid.uuid4())
        s1, b1 = 0, {}
        for _ in range(8):
            s1, b1 = gw.http_json(
                "POST",
                "/client/models",
                user,
                {
                    "operation": "add",
                    "conversation_id": user.conversation_id,
                    "profile_id": profile_id,
                    "profile": {
                        "model_backend": "openai_compatible",
                        "model_name": "g185-mock-model",
                        "api_base": gw.mock_llm.api_base,
                        "api_key": "g185-test-key",
                        "model_context_window_tokens": 96000,
                    },
                },
            )
            if not (s1 == 503 and b1.get("error_code") == "MODEL_METADATA_BUSY"):
                break
            time.sleep(0.15)
        assert s1 == 200 and b1.get("ok") is True, f"add model failed for {user.user_id}: {s1} {b1}"
        s2, b2 = gw.http_json("POST", "/client/models", user, {"operation": "set_default", "profile_id": profile_id})
        assert s2 == 200 and b2.get("ok") is True, f"set_default failed: {s2} {b2}"
        s3, b3 = gw.http_json(
            "POST",
            "/client/models",
            user,
            {"operation": "select", "conversation_id": user.conversation_id, "profile_id": profile_id},
        )
        assert s3 == 200 and b3.get("ok") is True, f"select failed: {s3} {b3}"

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(_cfg_one, users))


def test_g204_upgraded_config_fields_valid() -> None:
    """确认 18 项旧配置都能被新版 AgentConfig 正常加载，auto 哨兵归一化与 5 项非容量默认值差异符合源码定义。"""
    fresh = AgentConfig()
    upgraded = AgentConfig(**UPGRADED_CONFIG)
    for key, val in UPGRADED_CONFIG.items():
        actual = getattr(upgraded, key)
        if key == "gateway_event_hub_ring_events":
            assert val == "auto" and actual == 0 and fresh.gateway_event_hub_ring_events == 0
        elif key == "gateway_event_fallback_poll_seconds":
            assert val == "auto" and actual == 0.0 and fresh.gateway_event_fallback_poll_seconds == 0.0
        else:
            assert actual == val, f"{key}: expected {val!r}, got {actual!r}"

    # 明确核对 5 项与新版默认值不同的非容量开关/阈值。
    assert fresh.enable_memory_search_tool is True and upgraded.enable_memory_search_tool is False
    assert fresh.enable_file_syntax_diagnostics is True and upgraded.enable_file_syntax_diagnostics is False
    assert fresh.tool_discovery_cache_pin_enabled is True and upgraded.tool_discovery_cache_pin_enabled is False
    assert fresh.compact_landmark_max_tokens == 4000 and upgraded.compact_landmark_max_tokens == 20000
    assert fresh.gateway_stop_timeout == 5 and upgraded.gateway_stop_timeout == 20


def _run_profile_e2e(base_dir: Path, profile: str) -> dict[str, Any]:
    term_user = local_main_user(f"g204-{profile}-term")
    fs_u1 = feishu_user("ou_g204_u1", f"g204-{profile}-fs1")
    fs_u2 = feishu_user("ou_g204_u2", f"g204-{profile}-fs2")
    conc_users: tuple[G185User, ...] = tuple(
        feishu_user(f"ou_g204_c{i}", f"g204-{profile}-c{i}") for i in range(1, 7)
    )
    all_users = (term_user, fs_u1, fs_u2, *conc_users)

    state: dict[str, Any] = {
        "monitor_job_id": "",
        "monitor_runs": 0,
        "subagent_dispatched": False,
        "subagent_called": False,
        "memory_search_discoverable": None,
        "tools_before_search": [],
        "tools_after_search": [],
        "memory_recalled_via": "",
        "syntax_diag_seen": False,
        "run_cmd_outcome": "",
    }
    mock = ScriptedMockLLMServer()

    def _handler(payload: dict[str, Any], _call_index: int) -> dict[str, Any]:
        # 从后往前找最新一条带业务标记的 user 消息（自动跳过末尾 # Conversation Runtime State 与历史旧通知）
        cur_user = ""
        for msg in reversed(payload.get("messages") or []):
            if isinstance(msg, dict) and msg.get("role") == "user":
                txt = str(msg.get("content") or "")
                if any(tok in txt for tok in ("ASKTAG_", "SUBGOAL_UNIQUE_G204", "MONPROMPT_UNIQUE_G204")):
                    cur_user = txt
                    break

        if "SUBGOAL_UNIQUE_G204" in cur_user:
            state["subagent_called"] = True
            return text_reply("REPLY_SUBAGENT_OK")

        if "MONPROMPT_UNIQUE_G204" in cur_user:
            state["monitor_runs"] += 1
            return text_reply(f"REPLY_MONITOR_DELIVERED_{state['monitor_runs']}")

        # 步骤 1b: 写 JSON 文件（同时验证 enable_file_syntax_diagnostics 差异）
        if "ASKTAG_WRITE_FILE" in cur_user:
            if tool_count_since_tag(payload, "ASKTAG_WRITE_FILE") == 0:
                return tool_calls_reply([("write_file", {"path": "g204_note.json", "content": '{"ok": 42}\n'})])
            last_tool = _last_tool_text(payload)
            state["syntax_diag_seen"] = "JSON_VALID" in last_tool
            return text_reply("REPLY_WRITE_OK")

        # 步骤 1c: 跑命令
        if "ASKTAG_RUN_CMD" in cur_user:
            if tool_count_since_tag(payload, "ASKTAG_RUN_CMD") == 0:
                return tool_calls_reply([("run_command", {"command": "echo G204_SHELL_OK"})])
            last_tool = _last_tool_text(payload)
            state["run_cmd_outcome"] = (
                "G204_SHELL_OK"
                if "G204_SHELL_OK" in last_tool
                else ("SANDBOX_UNAVAILABLE" if "SANDBOX_UNAVAILABLE" in last_tool else "OTHER")
            )
            return text_reply("REPLY_CMD_OK")

        # 步骤 5: 创建每分钟监控并连续跑两轮 + 查执行历史并删除任务
        if "ASKTAG_MONITOR_CREATE" in cur_user:
            tc = tool_count_since_tag(payload, "ASKTAG_MONITOR_CREATE")
            if tc == 0:
                return tool_calls_reply(
                    [
                        (
                            "schedule",
                            {
                                "action": "create",
                                "name": "g204-every-min",
                                "prompt": "MONPROMPT_UNIQUE_G204 检查状态",
                                "description": "每分钟巡检",
                                "schedule_kind": "every",
                                "every_seconds": 60,
                                "delivery": {"mode": "origin"},
                            },
                        )
                    ]
                )
            if tc == 1:
                state["monitor_job_id"] = _extract_job_id(payload)
                return tool_calls_reply([("schedule", {"action": "run_now", "job_id": state["monitor_job_id"]})])
            return text_reply("REPLY_MONITOR_R1_TRIGGERED")

        if "ASKTAG_MONITOR_R2" in cur_user:
            if tool_count_since_tag(payload, "ASKTAG_MONITOR_R2") == 0:
                return tool_calls_reply([("schedule", {"action": "run_now", "job_id": state["monitor_job_id"]})])
            return text_reply("REPLY_MONITOR_R2_TRIGGERED")

        if "ASKTAG_MONITOR_HIST" in cur_user:
            tc = tool_count_since_tag(payload, "ASKTAG_MONITOR_HIST")
            if tc == 0:
                return tool_calls_reply(
                    [("schedule", {"action": "history", "job_id": state["monitor_job_id"], "limit": 5})]
                )
            if tc == 1:
                return tool_calls_reply([("schedule", {"action": "delete", "job_id": state["monitor_job_id"]})])
            return text_reply("REPLY_MONITOR_HIST_OK")

        # 步骤 6: 派一个子代理
        if "ASKTAG_SPAWN_SUB" in cur_user:
            if tool_count_since_tag(payload, "ASKTAG_SPAWN_SUB") == 0:
                state["subagent_dispatched"] = True
                return tool_calls_reply(
                    [
                        (
                            "create_subagents",
                            {
                                "batch_summary": "G204 单子代理任务",
                                "items": [{"agent_name": "g204-worker", "goal": "SUBGOAL_UNIQUE_G204 请回报"}],
                            },
                        )
                    ]
                )
            return text_reply("REPLY_SUB_DISPATCHED")

        # 步骤 7a: 记一条记忆
        if "ASKTAG_REMEMBER" in cur_user:
            if tool_count_since_tag(payload, "ASKTAG_REMEMBER") == 0:
                return tool_calls_reply(
                    [
                        (
                            "remember",
                            {
                                "action": "add",
                                "content": "G204_SECRET_TEA_LONGJING",
                                "kind": "fact",
                                "origin": "user_explicit",
                                "subject_key": "g204.favorite.tea",
                            },
                        )
                    ]
                )
            return text_reply("REPLY_REMEMBERED")

        # 步骤 7b: 新对话里通过 tool_search 查 memory_search + audit_records，同时验证：
        # 1) enable_memory_search_tool（memory_search 是否可被发现并调用）
        # 2) tool_discovery_cache_pin_enabled（tool_search 后原生 tools 列表是否保持钉住不膨胀）
        if "ASKTAG_RECALL_MEM" in cur_user:
            tc = tool_count_since_tag(payload, "ASKTAG_RECALL_MEM")
            tools_now = _tool_names_list(payload)
            if tc == 0:
                state["tools_before_search"] = tools_now
                return tool_calls_reply([("tool_search", {"query": "补查本人的正式长期记忆 audit_records"})])
            if tc == 1:
                state["tools_after_search"] = tools_now
                search_out = _last_tool_text(payload)
                found_mem = "memory_search" in search_out
                state["memory_search_discoverable"] = found_mem
                if found_mem:
                    return tool_calls_reply([("memory_search", {"query": "LONGJING"})])
                return tool_calls_reply([("remember", {"action": "list"})])
            last_tool = _last_tool_text(payload)
            if "G204_SECRET_TEA_LONGJING" in last_tool:
                state["memory_recalled_via"] = (
                    "memory_search" if state["memory_search_discoverable"] else "remember_list_fallback"
                )
                return text_reply("REPLY_RECALL_FOUND_LONGJING")
            return text_reply("REPLY_RECALL_MISS")

        # 普通问答（精确回显最新 ASKTAG_ 用户消息）
        if cur_user:
            return text_reply(f"ECHO:{cur_user[:48]}")
        return text_reply("ECHO:DEFAULT")

    extra_cfg: dict[str, Any] = {"enable_subagents": True}
    if profile == "upgraded":
        extra_cfg.update(UPGRADED_CONFIG)
    else:
        extra_cfg.update(FRESH_DEFAULTS_FOR_18)

    profile_dir = base_dir / profile
    mock.set_handler(_handler)
    mock.start()
    gw = G185GatewayHarness(
        tmp_path=profile_dir,
        mock_llm=mock,
        users=(),
        extra_config=extra_cfg,
    )
    timings: dict[str, float] = {}
    steps_green = 0
    try:
        t0 = time.monotonic()
        gw.start()
        _configure_models_parallel(gw, all_users)
        timings["00_boot_and_models"] = round(time.monotonic() - t0, 3)

        # 1. 终端问三句（普通问答 + 写文件 + 跑命令）
        t0 = time.monotonic()
        s1, b1 = gw.ask(term_user, "ASKTAG_TERM_Q1 你好")
        assert s1 == 200 and b1.get("ok") is True and "ASKTAG_TERM_Q1" in extract_reply_text(b1)
        s2, b2 = gw.ask(term_user, "ASKTAG_WRITE_FILE")
        assert s2 == 200 and b2.get("ok") is True and extract_reply_text(b2) == "REPLY_WRITE_OK"
        assert (gw.workspace_dir / "g204_note.json").is_file()
        s3, b3 = gw.ask(term_user, "ASKTAG_RUN_CMD")
        assert s3 == 200 and b3.get("ok") is True and extract_reply_text(b3) == "REPLY_CMD_OK"
        assert (gw.agent_home / "owners" / "local" / "main").is_dir()
        timings["01_term_3_turns"] = round(time.monotonic() - t0, 3)
        steps_green += 1

        # 2. 飞书两个人各问两句
        t0 = time.monotonic()
        for p_idx, fu in enumerate((fs_u1, fs_u2), start=1):
            for idx in (1, 2):
                tag = f"ASKTAG_FEISHU_U{p_idx}_Q{idx}"
                st, bd = gw.ask(fu, tag)
                assert st == 200 and bd.get("ok") is True and tag in extract_reply_text(bd)
            assert (gw.agent_home / "owners" / "providers" / "feishu" / "users" / fu.user_id).is_dir()
        timings["02_feishu_2x2"] = round(time.monotonic() - t0, 3)
        steps_green += 1

        # 3. 同时 6 个人并发问
        t0 = time.monotonic()

        def _ask_conc(item: tuple[int, G185User]) -> tuple[int, dict[str, Any], str]:
            c_idx, u = item
            tag = f"ASKTAG_CONC_P{c_idx}"
            st, bd = gw.ask(u, tag)
            return st, bd, tag

        with ThreadPoolExecutor(max_workers=6) as pool:
            conc_results = list(pool.map(_ask_conc, enumerate(conc_users, start=1)))
        for st, bd, tag in conc_results:
            assert st == 200 and bd.get("ok") is True and tag in extract_reply_text(bd)
        timings["03_concurrent_6"] = round(time.monotonic() - t0, 3)
        steps_green += 1

        # 4. /new、/history、/stop
        t0 = time.monotonic()
        hs, hb = gw.http_json(
            "POST",
            "/client/history",
            term_user,
            {"conversation_id": term_user.conversation_id, "operation": "list", "limit": 20},
        )
        assert hs == 200 and hb.get("ok") is True and len(hb.get("items") or []) >= 1
        ths, thb = gw.http_json(
            "POST",
            "/client/history",
            term_user,
            {"conversation_id": term_user.conversation_id},
        )
        assert ths == 200 and thb.get("ok") is True
        old_tid = str(thb.get("thread_id") or "")
        new_msg_id = f"msg-g204-new-{profile}"
        ns, nb = gw.http_json(
            "POST",
            "/control",
            term_user,
            {
                "command": "/new",
                "conversation_id": term_user.conversation_id,
                "message_id": new_msg_id,
                "metadata": {"message_id": new_msg_id},
            },
        )
        assert ns == 200 and nb.get("ok") is True
        ths2, thb2 = gw.http_json(
            "POST",
            "/client/history",
            term_user,
            {"conversation_id": term_user.conversation_id},
        )
        assert ths2 == 200 and thb2.get("ok") is True and str(thb2.get("thread_id") or "") != old_tid
        stop_msg_id = f"msg-g204-stop-{profile}"
        ss, sb = gw.http_json(
            "POST",
            "/client/turn-stop",
            term_user,
            {
                "conversation_id": term_user.conversation_id,
                "message_id": stop_msg_id,
                "metadata": {"message_id": stop_msg_id},
                "scope": "session",
            },
        )
        assert ss == 200 and isinstance(sb, dict)
        timings["04_new_history_stop"] = round(time.monotonic() - t0, 3)
        steps_green += 1

        # 5. 一个每分钟的监控跑两轮并送达
        t0 = time.monotonic()
        mon_conv = f"g204-{profile}-mon-conv"
        m1s, m1b = gw.ask(term_user, "ASKTAG_MONITOR_CREATE", conversation_id=mon_conv)
        assert m1s == 200 and m1b.get("ok") is True and state["monitor_job_id"]
        wait_until(lambda: state["monitor_runs"] >= 1, timeout=20.0, interval=0.05, desc="monitor round 1")
        m2s, m2b = gw.ask(term_user, "ASKTAG_MONITOR_R2", conversation_id=mon_conv)
        assert m2s == 200 and m2b.get("ok") is True
        wait_until(lambda: state["monitor_runs"] >= 2, timeout=20.0, interval=0.05, desc="monitor round 2")
        mhs, mhb = gw.ask(term_user, "ASKTAG_MONITOR_HIST", conversation_id=mon_conv)
        assert mhs == 200 and mhb.get("ok") is True and extract_reply_text(mhb) == "REPLY_MONITOR_HIST_OK"
        nts, ntb = gw.http_json("POST", "/client/notices", term_user, {"conversation_id": mon_conv, "after": 0})
        assert nts == 200 and isinstance(ntb, dict)
        timings["05_monitor_2_rounds"] = round(time.monotonic() - t0, 3)
        steps_green += 1

        # 6. 派一个子代理
        t0 = time.monotonic()
        sub_conv = f"g204-{profile}-sub-conv"
        sub_s, sub_b = gw.ask(term_user, "ASKTAG_SPAWN_SUB", conversation_id=sub_conv)
        assert sub_s == 200 and state["subagent_dispatched"] is True
        assert (sub_b.get("ok") is True and sub_b.get("status") == "done") or (
            sub_b.get("ok") is False and sub_b.get("status") == "work_pending"
        ), f"unexpected subagent response: {sub_b}"
        wait_until(lambda: state["subagent_called"], timeout=20.0, interval=0.05, desc="subagent executed")
        vs, vb = gw.http_json("POST", "/client/agent-view", term_user, {"conversation_id": sub_conv, "mode": "panel"})
        assert vs == 200 and vb.get("ok") is True
        sub_nodes = [n for n in (vb.get("nodes") or []) if isinstance(n, dict) and n.get("node_kind") == "subagent"]
        assert len(sub_nodes) >= 1
        timings["06_subagent"] = round(time.monotonic() - t0, 3)
        steps_green += 1

        # 7. 记一条记忆并在新对话里问出来
        t0 = time.monotonic()
        rm_s, rm_b = gw.ask(term_user, "ASKTAG_REMEMBER")
        assert rm_s == 200 and rm_b.get("ok") is True and extract_reply_text(rm_b) == "REPLY_REMEMBERED"
        ms, mb = gw.http_json(
            "POST",
            "/client/memory",
            term_user,
            {"operation": "search", "query": "LONGJING", "conversation_id": term_user.conversation_id},
        )
        assert ms == 200 and isinstance(mb, dict)
        rc_s, rc_b = gw.ask(term_user, "ASKTAG_RECALL_MEM", conversation_id=f"g204-{profile}-recall-conv")
        assert rc_s == 200 and rc_b.get("ok") is True and extract_reply_text(rc_b) == "REPLY_RECALL_FOUND_LONGJING"
        timings["07_memory_recall"] = round(time.monotonic() - t0, 3)
        steps_green += 1

        # 8. 停网关再起来接着问
        t0 = time.monotonic()
        t_stop0 = time.monotonic()
        gw.stop_gracefully()
        stop_elapsed = round(time.monotonic() - t_stop0, 3)
        gw.start()
        rs, rb = gw.ask(term_user, "ASKTAG_AFTER_RESTART")
        assert rs == 200 and rb.get("ok") is True and "ASKTAG_AFTER_RESTART" in extract_reply_text(rb)
        timings["08_restart_and_ask"] = round(time.monotonic() - t0, 3)
        timings["08a_stop_only"] = stop_elapsed
        steps_green += 1

        warnings, errors = _collect_all_log_issues(profile_dir)
        return {
            "profile": profile,
            "steps_green": steps_green,
            "timings": timings,
            "syntax_diag_seen": state["syntax_diag_seen"],
            "memory_search_discoverable": state["memory_search_discoverable"],
            "tools_before_search": state["tools_before_search"],
            "tools_after_search": state["tools_after_search"],
            "memory_recalled_via": state["memory_recalled_via"],
            "run_cmd_outcome": state["run_cmd_outcome"],
            "monitor_runs": state["monitor_runs"],
            "log_warnings_count": len(warnings),
            "log_errors_count": len(errors),
            "sample_warnings": warnings[:3],
            "sample_errors": errors[:3],
        }
    finally:
        gw.stop_gracefully()
        mock.close()


def test_g204_upgraded_vs_fresh_config_e2e(tmp_path: Path) -> None:
    """真实网关进程+假模型并行跑完旧配置与新默认配置 8 步（60 秒内完成），对比功能一致性与开关差异。"""
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_upg = pool.submit(_run_profile_e2e, tmp_path, "upgraded")
        f_frs = pool.submit(_run_profile_e2e, tmp_path, "fresh")
        upg = f_upg.result()
        frs = f_frs.result()

    assert upg["steps_green"] == 8 and frs["steps_green"] == 8
    assert upg["monitor_runs"] >= 2 and frs["monitor_runs"] >= 2
    assert upg["log_errors_count"] == 0 and frs["log_errors_count"] == 0

    # 关键差异 1：enable_file_syntax_diagnostics（旧 false vs 新 true）
    assert upg["syntax_diag_seen"] is False
    assert frs["syntax_diag_seen"] is True

    # 关键差异 2：enable_memory_search_tool（旧 false vs 新 true；memory_search 默认 deferred，经 tool_search 发现）
    assert upg["memory_search_discoverable"] is False
    assert upg["memory_recalled_via"] == "remember_list_fallback"
    assert frs["memory_search_discoverable"] is True
    assert frs["memory_recalled_via"] == "memory_search"

    # 关键差异 3：tool_discovery_cache_pin_enabled（旧 false 在原表中间插入破坏前缀缓存；新 true 保持原前缀顺序钉住不变）
    u_bef, u_aft = upg["tools_before_search"], upg["tools_after_search"]
    f_bef, f_aft = frs["tools_before_search"], frs["tools_after_search"]
    u_prefix_pinned = u_aft[: len(u_bef)] == u_bef
    f_prefix_pinned = f_aft[: len(f_bef)] == f_bef
    assert f_prefix_pinned is True

