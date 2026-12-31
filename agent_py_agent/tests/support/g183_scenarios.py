"""G183 终端 24 件事（1-23 可运行场景；24 无此功能）统一剧本定义。

同一套剧本函数既可用于线上版（8b2cd7dc5）vs 新版（9162578ef）对照记录，
也可由 test_fc_g183_same_terminal.py 在新版上独立逐条执行。
"""

from __future__ import annotations

import base64
import json
import signal
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent_py_agent.agent.conversation.input_media import (
    import_input_media_bytes,
    owner_input_media_root,
)
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests.support.g183_same_terminal import (
    G183GatewayHarness,
    G183MockLLMServer,
    normalize_obj,
    wait_until,
)

# 1x1 合法 PNG 字节（用于第 15 项图片附件测试）
_TINY_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)


def _model_summary(requests: list[dict[str, Any]], harness: G183GatewayHarness) -> list[dict[str, Any]]:
    """提取模型看到的完整请求体并归一化动态字段。"""
    out: list[dict[str, Any]] = []
    for req in requests:
        tools = req.get("tools")
        tool_names = []
        if isinstance(tools, list):
            for t in tools:
                if isinstance(t, dict):
                    fn = t.get("function")
                    if isinstance(fn, dict) and fn.get("name"):
                        tool_names.append(str(fn["name"]))
                    elif t.get("name"):
                        tool_names.append(str(t["name"]))
        item = {
            "model": req.get("model"),
            "stream": req.get("stream"),
            "reasoning_effort": req.get("reasoning_effort"),
            "messages": req.get("messages"),
            "tool_names": tool_names,
            "tool_count": len(tool_names),
        }
        out.append(
            normalize_obj(
                item,
                home_dir=harness.agent_home,
                workspace_dir=harness.workspace_dir,
                tmp_path=harness.tmp_path,
                port=harness.port,
                llm_port=harness.mock_llm.port,
            )
        )
    return out


def _norm(obj: Any, harness: G183GatewayHarness) -> Any:
    return normalize_obj(
        obj,
        home_dir=harness.agent_home,
        workspace_dir=harness.workspace_dir,
        tmp_path=harness.tmp_path,
        port=harness.port,
        llm_port=harness.mock_llm.port,
    )


def _with_harness(
    tmp_path: Path,
    scenario: str,
    fn: Callable[[G183GatewayHarness, G183MockLLMServer], dict[str, Any]],
    *,
    repo_root_override: Path | None = None,
    extra_config: dict[str, Any] | None = None,
    deployment_policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    llm = G183MockLLMServer()
    llm.start()
    harness = G183GatewayHarness(
        tmp_path=tmp_path,
        scenario=scenario,
        mock_llm=llm,
        repo_root_override=repo_root_override,
        extra_config=dict(extra_config or {}),
        deployment_policy=deployment_policy,
    )
    try:
        harness.start_gateway()
        user_visible = fn(harness, llm)
        model_visible = _model_summary(llm.snapshot_requests(), harness)
        return {
            "scenario": scenario,
            "user_visible": _norm(user_visible, harness),
            "model_visible": model_visible,
        }
    finally:
        harness.stop_gateway()
        llm.close()


# 1. 问一句、再接着问一句
def run_s01_two_turns(tmp_path: Path, *, repo_root_override: Path | None = None) -> dict[str, Any]:
    def _body(h: G183GatewayHarness, llm: G183MockLLMServer) -> dict[str, Any]:
        def _handler(payload: dict[str, Any], idx: int) -> dict[str, Any]:
            if idx == 0:
                return {"reply": "好的，记住你的幸运数字是 777。"}
            return {"reply": "你刚才说的幸运数字是 777。"}

        llm.set_handler(_handler)
        s1, b1, r1 = h.ask_and_wait("第一句：我的幸运数字是 777", conv_id="conv-s01")
        s2, b2, r2 = h.ask_and_wait("第二句：我刚才说的数字是多少？", conv_id="conv-s01")
        return {
            "turn1": {"http_status": s1, "ask": b1, "result": r1},
            "turn2": {"http_status": s2, "ask": b2, "result": r2},
        }

    return _with_harness(tmp_path, "s01_two_turns", _body, repo_root_override=repo_root_override)


# 2. 流式回答：分片顺序、最后一片、完整答案
def run_s02_streaming(tmp_path: Path, *, repo_root_override: Path | None = None) -> dict[str, Any]:
    def _body(h: G183GatewayHarness, llm: G183MockLLMServer) -> dict[str, Any]:
        llm.set_handler(
            lambda payload, idx: {
                "chunks": ["流式第一段-", "流式第二段-", "流式第三段"],
                "chunk_delay": 0.04,
            }
        )
        st, body = h.ask("请流式回答三段话", conv_id="conv-s02")
        req_id = str(body.get("request_id") or "")
        sse_events: list[dict[str, Any]] = []
        if req_id:
            sse_events = h.stream_sse(req_id, timeout=30.0)
        res = h.wait_result(req_id) if req_id else {}
        return {
            "ask_status": st,
            "ask": body,
            "sse_events": sse_events,
            "result": res,
        }

    return _with_harness(tmp_path, "s02_streaming", _body, repo_root_override=repo_root_override)


# 3. 正在答的时候补一句（/client/turn-input）：模型在同一轮里看到它
def run_s03_turn_input(tmp_path: Path, *, repo_root_override: Path | None = None) -> dict[str, Any]:
    def _body(h: G183GatewayHarness, llm: G183MockLLMServer) -> dict[str, Any]:
        gate = threading.Event()

        def _handler(payload: dict[str, Any], idx: int) -> dict[str, Any]:
            if idx == 0:
                return {
                    "wait_event": gate,
                    "delay": 10.0,
                    "tool_calls": [
                        {
                            "id": "call_s03_1",
                            "name": "session_search",
                            "arguments": json.dumps({"mode": "recent", "limit": 1}),
                        }
                    ],
                }
            return {"reply": "同一轮已收到补充：火星计划。"}

        llm.set_handler(_handler)
        st, body = h.ask("帮我查一下最近记录并总结", conv_id="conv-s03")
        assert st in (200, 202), f"s03 ask failed: {st} {body}"
        req_id = str(body.get("request_id") or "")
        llm.wait_for_request_count(1, timeout=45.0, diag_fn=lambda: (body, h.get_json(f'/result/{req_id}')))
        ti_st, ti_body = h.turn_input(
            "补充一句：请顺便提到火星计划",
            conv_id="conv-s03",
            expected_turn_id=req_id,
        )
        gate.set()
        res = h.wait_result(req_id, timeout=60.0)
        return {
            "ask_status": st,
            "turn_input_status": ti_st,
            "turn_input": ti_body,
            "result": res,
        }

    return _with_harness(
        tmp_path,
        "s03_turn_input",
        _body,
        repo_root_override=repo_root_override,
        extra_config={"enable_tools": True},
    )


# 4. /btw 插话（control_commands.py 中真实命令，无顶层 /steer）
def run_s04_btw_steer(tmp_path: Path, *, repo_root_override: Path | None = None) -> dict[str, Any]:
    def _body(h: G183GatewayHarness, llm: G183MockLLMServer) -> dict[str, Any]:
        gate = threading.Event()

        def _handler(payload: dict[str, Any], idx: int) -> dict[str, Any]:
            if idx == 0:
                return {
                    "wait_event": gate,
                    "delay": 10.0,
                    "tool_calls": [
                        {
                            "id": "call_s04_1",
                            "name": "session_search",
                            "arguments": json.dumps({"mode": "recent", "limit": 1}),
                        }
                    ],
                }
            return {"reply": "已按 /btw 插话要求加入代号蓝鲸。"}

        llm.set_handler(_handler)
        st, body = h.ask("请先查一下最近记录", conv_id="conv-s04")
        assert st in (200, 202), f"s04 ask failed: {st} {body}"
        req_id = str(body.get("request_id") or "")
        llm.wait_for_request_count(1, timeout=45.0, diag_fn=lambda: (body, h.get_json(f'/result/{req_id}')))
        btw_st, btw_body = h.control("/btw 顺便加入代号蓝鲸", conv_id="conv-s04")
        gate.set()
        res = h.wait_result(req_id, timeout=60.0)
        return {
            "ask_status": st,
            "btw_status": btw_st,
            "btw": btw_body,
            "result": res,
        }

    return _with_harness(
        tmp_path,
        "s04_btw_steer",
        _body,
        repo_root_override=repo_root_override,
        extra_config={"enable_tools": True},
    )


# 5. /stop、/interrupt：停得下来，停完下一句正常
def run_s05_stop_interrupt(tmp_path: Path, *, repo_root_override: Path | None = None) -> dict[str, Any]:
    def _body(h: G183GatewayHarness, llm: G183MockLLMServer) -> dict[str, Any]:
        gate1 = threading.Event()
        gate2 = threading.Event()

        def _handler(payload: dict[str, Any], idx: int) -> dict[str, Any]:
            if idx == 0:
                return {"wait_event": gate1, "delay": 15.0, "reply": "不应该看到的慢回复1"}
            if idx == 1:
                return {"reply": "停完/stop后正常回复"}
            if idx == 2:
                return {"wait_event": gate2, "delay": 15.0, "reply": "不应该看到的慢回复2"}
            return {"reply": "停完/interrupt后正常回复"}

        llm.set_handler(_handler)
        # /stop
        s1, b1 = h.ask("慢任务1", conv_id="conv-s05")
        assert s1 in (200, 202), f"s05 ask1 failed: {s1} {b1}"
        req1 = str(b1.get("request_id") or "")
        llm.wait_for_request_count(1, timeout=45.0, diag_fn=lambda: (b1, h.get_json(f'/result/{req1}')))
        stop_st, stop_body = h.control("/stop", conv_id="conv-s05")
        res1 = h.wait_result(req1, timeout=45.0)
        gate1.set()
        s2, b2, r2 = h.ask_and_wait("停完后的正常问题1", conv_id="conv-s05")

        # /interrupt
        s3, b3 = h.ask("慢任务2", conv_id="conv-s05")
        assert s3 in (200, 202), f"s05 ask2 failed: {s3} {b3}"
        req3 = str(b3.get("request_id") or "")
        llm.wait_for_request_count(3, timeout=45.0, diag_fn=lambda: (b3, h.get_json(f'/result/{req3}')))
        int_st, int_body = h.control("/interrupt", conv_id="conv-s05")
        res3 = h.wait_result(req3, timeout=45.0)
        gate2.set()
        s4, b4, r4 = h.ask_and_wait("中断后的正常问题2", conv_id="conv-s05")

        return {
            "stop_cmd": {"http_status": stop_st, "body": stop_body},
            "stopped_result": res1,
            "after_stop": {"http_status": s2, "result": r2},
            "interrupt_cmd": {"http_status": int_st, "body": int_body},
            "interrupted_result": res3,
            "after_interrupt": {"http_status": s4, "result": r4},
        }

    return _with_harness(tmp_path, "s05_stop_interrupt", _body, repo_root_override=repo_root_override)


# 6. /new：开新会话，旧的还在列表里，回到旧的能接着聊
def run_s06_new_session(tmp_path: Path, *, repo_root_override: Path | None = None) -> dict[str, Any]:
    def _body(h: G183GatewayHarness, llm: G183MockLLMServer) -> dict[str, Any]:
        llm.set_handler(lambda payload, idx: {"reply": f"回复第{idx}轮"})
        s1, _, r1 = h.ask_and_wait("旧会话第一句：记住关键词苹果派", conv_id="conv-s06-old")
        new_st, new_body = h.control("/new 新会话标题", conv_id="conv-s06-old")
        list_st, list_body = h.history(operation="list", conv_id="conv-s06-old")
        s2, _, r2 = h.ask_and_wait("新会话里问一句", conv_id="conv-s06-new")
        # 回到旧会话列表确认旧会话还在，并继续在旧会话中聊
        list2_st, list2_body = h.history(operation="list", conv_id="conv-s06-new")
        s3, _, r3 = h.ask_and_wait("回到旧会话继续问：苹果派还在吗", conv_id="conv-s06-old")
        return {
            "old_turn1": {"http_status": s1, "result": r1},
            "new_cmd": {"http_status": new_st, "body": new_body},
            "list_after_new": {"http_status": list_st, "body": list_body},
            "new_turn": {"http_status": s2, "result": r2},
            "list_with_both": {"http_status": list2_st, "body": list2_body},
            "back_to_old": {"http_status": s3, "result": r3},
        }

    return _with_harness(tmp_path, "s06_new_session", _body, repo_root_override=repo_root_override)


# 7. /client/history 列会话、翻页、往前翻旧消息；/client/display-page
def run_s07_history_and_display_page(
    tmp_path: Path, *, repo_root_override: Path | None = None
) -> dict[str, Any]:
    def _body(h: G183GatewayHarness, llm: G183MockLLMServer) -> dict[str, Any]:
        def _handler(payload: dict[str, Any], idx: int) -> dict[str, Any]:
            if idx == 2:
                return {"reply": ("超长回复段落内容示例-" * 600)}
            return {"reply": f"历史测试回复#{idx + 1}"}

        llm.set_handler(_handler)
        for i in range(10):
            h.ask_and_wait(f"历史消息第 {i + 1} 句", conv_id="conv-s07-a")
        h.ask_and_wait("第二个会话的消息", conv_id="conv-s07-b")

        list_st, list_body = h.history(operation="list", conv_id="conv-s07-a")
        p1_st, p1_body = h.history(conv_id="conv-s07-a", limit=2)
        cursor = p1_body.get("before_message_cursor")
        p2_st, p2_body = (
            h.history(conv_id="conv-s07-a", limit=2, before_message_cursor=cursor)
            if cursor
            else (0, {})
        )

        # 查找是否有 display_events 中的 archive reference
        ref = None
        for page_body in (p1_body, p2_body):
            for ev in page_body.get("display_events") or []:
                if isinstance(ev, dict):
                    cand = ev.get("reference") or ev.get("archive_reference") or ev.get("display_ref")
                    if cand:
                        ref = cand
                        break
            if ref:
                break
        dp_valid = h.display_page(conv_id="conv-s07-a", reference=ref, page_index=0) if ref else (0, {})
        dp_invalid_st, dp_invalid_body = h.display_page(
            conv_id="conv-s07-a",
            reference="invalid-ref-g183",
            page_index=0,
        )
        return {
            "list": {"http_status": list_st, "body": list_body},
            "page1": {"http_status": p1_st, "body": p1_body},
            "page2": {"http_status": p2_st, "body": p2_body},
            "display_page_valid": {"has_ref": bool(ref), "http_status": dp_valid[0], "body": dp_valid[1]},
            "display_page_invalid": {"http_status": dp_invalid_st, "body": dp_invalid_body},
        }

    return _with_harness(
        tmp_path,
        "s07_history_display",
        _body,
        repo_root_override=repo_root_override,
    )


# 8. /status、/context：数字和文字
def run_s08_status_context(tmp_path: Path, *, repo_root_override: Path | None = None) -> dict[str, Any]:
    def _body(h: G183GatewayHarness, llm: G183MockLLMServer) -> dict[str, Any]:
        llm.set_handler(
            lambda payload, idx: {
                "reply": "状态检查前的第一句回复。",
                "usage": {"prompt_tokens": 250, "completion_tokens": 50, "total_tokens": 300},
            }
        )
        h.ask_and_wait("先聊一句再看状态", conv_id="conv-s08")
        st_status, body_status = h.control("/status", conv_id="conv-s08")
        st_ctx, body_ctx = h.control("/context", conv_id="conv-s08")
        return {
            "status_cmd": {"http_status": st_status, "body": body_status},
            "context_cmd": {"http_status": st_ctx, "body": body_ctx},
        }

    return _with_harness(tmp_path, "s08_status_context", _body, repo_root_override=repo_root_override)


# 9. /compact：手动压缩，压完接着问，模型看到的摘要和保留的消息
def run_s09_compact(tmp_path: Path, *, repo_root_override: Path | None = None) -> dict[str, Any]:
    def _body(h: G183GatewayHarness, llm: G183MockLLMServer) -> dict[str, Any]:
        def _handler(payload: dict[str, Any], idx: int) -> dict[str, Any]:
            all_text = json.dumps(payload.get("messages") or [], ensure_ascii=False)
            if "压缩" in all_text or "摘要" in all_text or "summary" in all_text.lower() or "compact" in all_text.lower():
                if idx >= 3 and "第四轮" not in all_text:
                    return {"reply": "【压缩摘要】用户依次提到了红苹果、蓝香蕉、绿葡萄。"}
            return {"reply": f"收到第 {idx + 1} 轮水果消息。"}

        llm.set_handler(_handler)
        h.ask_and_wait("第一轮：红苹果", conv_id="conv-s09")
        h.ask_and_wait("第二轮：蓝香蕉", conv_id="conv-s09")
        h.ask_and_wait("第三轮：绿葡萄", conv_id="conv-s09")
        cmp_st, cmp_body = h.control("/compact 保留所有水果名称", conv_id="conv-s09")
        # 若 /compact 返回异步 control_id 或已完成，等结果稳定后发第四轮
        if cmp_body.get("control_state") in {"running", "queued"} and cmp_body.get("operation_id"):
            op_id = str(cmp_body["operation_id"])
            wait_until(
                lambda: h.get_json(f"/control-status/{op_id}")[1].get("control_state")
                in {"completed", "failed", "cancelled"},
                timeout=30.0,
                desc="compact control completed",
            )
            _, cmp_body = h.get_json(f"/control-status/{op_id}")
        s4, _, r4 = h.ask_and_wait("第四轮：请复述我们聊过的水果", conv_id="conv-s09")
        return {
            "compact": {"http_status": cmp_st, "body": cmp_body},
            "turn4": {"http_status": s4, "result": r4},
        }

    return _with_harness(
        tmp_path,
        "s09_compact",
        _body,
        repo_root_override=repo_root_override,
        extra_config={"memory_compact_remote_enabled": False},
    )


# 10. 聊到自动压缩：把上下文上限设小，连问到自动压缩，前后都要一样
def run_s10_auto_compact(tmp_path: Path, *, repo_root_override: Path | None = None) -> dict[str, Any]:
    def _body(h: G183GatewayHarness, llm: G183MockLLMServer) -> dict[str, Any]:
        def _handler(payload: dict[str, Any], idx: int) -> dict[str, Any]:
            all_text = json.dumps(payload.get("messages") or [], ensure_ascii=False)
            if "摘要" in all_text or "压缩" in all_text or "compact" in all_text.lower():
                if "自动压缩测试" in all_text and "最终核对" not in all_text:
                    return {
                        "reply": "【自动压缩摘要】已记录自动压缩测试各轮内容。",
                        "usage": {"prompt_tokens": 400, "completion_tokens": 50, "total_tokens": 450},
                    }
            prompt_tokens = 4500 * (idx + 1)
            return {
                "reply": f"自动压缩回复#{idx + 1}：" + ("填充文本" * 80),
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": 120,
                    "total_tokens": prompt_tokens + 120,
                },
            }

        llm.set_handler(_handler)
        turns = []
        for i in range(5):
            st, _, res = h.ask_and_wait(
                f"自动压缩测试第{i + 1}轮：" + ("长内容词组" * 80),
                conv_id="conv-s10",
            )
            turns.append({"turn": i + 1, "http_status": st, "result": res})
        st_ctx, body_ctx = h.control("/context", conv_id="conv-s10")
        st_final, _, res_final = h.ask_and_wait("最终核对：自动压缩之后还能正常问答", conv_id="conv-s10")
        return {
            "turns": turns,
            "context_after": {"http_status": st_ctx, "body": body_ctx},
            "final_turn": {"http_status": st_final, "result": res_final},
        }

    return _with_harness(
        tmp_path,
        "s10_auto_compact",
        _body,
        repo_root_override=repo_root_override,
        extra_config={
            "model_context_window_tokens": 64000,
            "memory_compact_trigger_percent": 50,
            "force_compact_trigger_percent": True,
            "memory_compact_auto_trigger_max_tokens": 12000,
            "memory_compact_remote_enabled": False,
        },
    )


# 11. /effort、/verbose、/model 查看和切换、/permissions 切换模式
def run_s11_effort_verbose_model_permissions(
    tmp_path: Path, *, repo_root_override: Path | None = None
) -> dict[str, Any]:
    def _body(h: G183GatewayHarness, llm: G183MockLLMServer) -> dict[str, Any]:
        llm.set_handler(lambda payload, idx: {"reply": "切换参数后的测试回复。"})
        eff_v1 = h.control("/effort", conv_id="conv-s11")
        eff_set = h.control("/effort high", conv_id="conv-s11")
        eff_v2 = h.control("/effort", conv_id="conv-s11")

        verb_v1 = h.control("/verbose", conv_id="conv-s11")
        verb_set = h.control("/verbose full", conv_id="conv-s11")
        verb_v2 = h.control("/verbose", conv_id="conv-s11")

        mod_list1 = h.models(operation="list", conv_id="conv-s11")
        second_profile_id = "22222222-2222-4222-8222-222222222222"
        mod_add = h.models(
            operation="add",
            conv_id="conv-s11",
            profile_id=second_profile_id,
            profile={
                "model_backend": "openai_compatible",
                "model_name": "g183-mock-model-2",
                "api_base": llm.api_base,
                "api_key": "g183-test-key-2",
                "model_context_window_tokens": 96000,
            },
        )
        mod_sel = h.models(operation="select", conv_id="conv-s11", profile_id=second_profile_id)
        if mod_sel[1].get("error_code") == "MODEL_METADATA_BUSY":  # 上一句的收尾还占着，照提示重读列表再选
            h.models(operation="list", conv_id="conv-s11")
            mod_sel = h.models(operation="select", conv_id="conv-s11", profile_id=second_profile_id)
        mod_cmd = h.control("/model", conv_id="conv-s11")

        perm_g1 = h.permissions(operation="get", conv_id="conv-s11")
        perm_set = h.permissions(operation="set", conv_id="conv-s11", mode="auto")
        perm_g2 = h.permissions(operation="get", conv_id="conv-s11")

        s_ask, _, r_ask = h.ask_and_wait("确认新模型与参数生效", conv_id="conv-s11")
        return {
            "effort": {"view1": eff_v1, "set": eff_set, "view2": eff_v2},
            "verbose": {"view1": verb_v1, "set": verb_set, "view2": verb_v2},
            "models": {"list1": mod_list1, "add": mod_add, "select": mod_sel, "cmd": mod_cmd},
            "permissions": {"get1": perm_g1, "set": perm_set, "get2": perm_g2},
            "ask_after": {"http_status": s_ask, "result": r_ask},
        }

    return _with_harness(tmp_path, "s11_controls", _body, repo_root_override=repo_root_override)


# 12. /memory、/remember：记一条、列出来、删掉；下一句模型看得到、删了以后看不到
def run_s12_memory_remember(tmp_path: Path, *, repo_root_override: Path | None = None) -> dict[str, Any]:
    def _body(h: G183GatewayHarness, llm: G183MockLLMServer) -> dict[str, Any]:
        # 1) 记一条
        rem_st, rem_body = h.memory(
            operation="remember",
            conv_id="conv-s12",
            content="测试项目代号是北极星42",
            kind="fact",
        )
        entry_id = ""
        if rem_body.get("records"):
            entry_id = str(rem_body["records"][0].get("entry_id") or "")

        # 2) 列出来 & 搜索
        rec_st, rec_body = h.memory(operation="recent", conv_id="conv-s12", include_status=True)
        src_st, src_body = h.memory(operation="search", conv_id="conv-s12", query="北极星42")

        # 3) 下一句模型看得到
        llm.set_handler(lambda payload, idx: {"reply": "我看到记忆里的项目代号是北极星42。"})
        s1, _, r1 = h.ask_and_wait("我的测试项目代号是什么？", conv_id="conv-s12")

        # 4) 删掉（通过 remember 工具 action=remove 触发删除候选，再用 /memory candidates 预览确认）
        remove_step: dict[str, Any] = {"entry_id": entry_id}
        if entry_id:
            def _remove_handler(payload: dict[str, Any], idx: int) -> dict[str, Any]:
                if idx == 1:
                    return {
                        "tool_calls": [
                            {
                                "id": "call_s12_rm",
                                "name": "remember",
                                "arguments": json.dumps(
                                    {
                                        "action": "remove",
                                        "entry_id": entry_id,
                                        "origin": "user_explicit",
                                    }
                                ),
                            }
                        ]
                    }
                return {"reply": "已提交删除记忆请求。"}

            llm.set_handler(_remove_handler)
            s_rm, _, r_rm = h.ask_and_wait("请删除关于北极星42的那条记忆", conv_id="conv-s12")
            remove_step["remove_turn"] = {"http_status": s_rm, "result": r_rm}

            # 检查是否有待审候选并确认
            cand_st, cand_body = h.control("/memory candidates", conv_id="conv-s12")
            remove_step["candidates_list"] = {"http_status": cand_st, "body": cand_body}
            # 如果返回了候选 ID，尝试 preview + confirm
            msg_text = str(cand_body.get("message") or "")
            import re as _re

            m_cid = _re.search(r"(memcand-[A-Za-z0-9_-]+|cand_[A-Za-z0-9_-]+|[0-9a-f]{16,})", msg_text)
            if m_cid:
                cid = m_cid.group(1)
                pv_st, pv_body = h.control(f"/memory candidates preview {cid}", conv_id="conv-s12")
                remove_step["preview"] = {"http_status": pv_st, "body": pv_body}
                pv_msg = str(pv_body.get("message") or "")
                m_confirm = _re.search(r"(/memory candidates confirm [^\n]+)", pv_msg)
                if m_confirm:
                    cf_st, cf_body = h.control(m_confirm.group(1).strip(), conv_id="conv-s12")
                    remove_step["confirm"] = {"http_status": cf_st, "body": cf_body}

        # 5) 删后再列 + 再问一句确认模型看不到
        rec2_st, rec2_body = h.memory(operation="recent", conv_id="conv-s12", include_status=False)
        llm.set_handler(lambda payload, idx: {"reply": "记忆中已无该项目代号。"})
        s2, _, r2 = h.ask_and_wait("现在还记得我的测试项目代号吗？", conv_id="conv-s12-after")

        return {
            "remember": {"http_status": rem_st, "body": rem_body},
            "recent_before": {"http_status": rec_st, "body": rec_body},
            "search_before": {"http_status": src_st, "body": src_body},
            "turn_before_delete": {"http_status": s1, "result": r1},
            "delete_flow": remove_step,
            "recent_after": {"http_status": rec2_st, "body": rec2_body},
            "turn_after_delete": {"http_status": s2, "result": r2},
        }

    return _with_harness(
        tmp_path,
        "s12_memory",
        _body,
        repo_root_override=repo_root_override,
        extra_config={"enable_tools": True},
    )


# 13. /goal：设目标、改、停
def run_s13_goal(tmp_path: Path, *, repo_root_override: Path | None = None) -> dict[str, Any]:
    def _body(h: G183GatewayHarness, llm: G183MockLLMServer) -> dict[str, Any]:
        import re as _re

        g_set = h.control("/goal 完成终端24项功能对照", conv_id="conv-s13")
        g_view1 = h.control("/goal", conv_id="conv-s13")
        goal_id = str(g_set[1].get("goal_id") or "")
        if not goal_id:
            m_gid = _re.search(r"编号[：:]\s*([^\s\n]+)", str(g_view1[1].get("message") or ""))
            if m_gid:
                goal_id = m_gid.group(1).strip()
        g_api = h.goal_api(operation="view", conv_id="conv-s13", goal_id=goal_id)
        g_edit = h.control("/goal edit 完成终端终审对照", conv_id="conv-s13")
        g_pause = h.control("/goal pause", conv_id="conv-s13")
        g_resume = h.control("/goal resume", conv_id="conv-s13")
        g_clear = h.control("/goal clear", conv_id="conv-s13")
        g_view2 = h.control("/goal", conv_id="conv-s13")
        return {
            "set": g_set,
            "view1": g_view1,
            "goal_api": g_api,
            "edit": g_edit,
            "pause": g_pause,
            "resume": g_resume,
            "clear": g_clear,
            "view2": g_view2,
        }

    return _with_harness(tmp_path, "s13_goal", _body, repo_root_override=repo_root_override)


# 14. 两个窗口开同一个会话：两边都收得到答案和通知（/client/notices）
def run_s14_two_windows_notices(tmp_path: Path, *, repo_root_override: Path | None = None) -> dict[str, Any]:
    def _body(h: G183GatewayHarness, llm: G183MockLLMServer) -> dict[str, Any]:
        llm.set_handler(lambda payload, idx: {"reply": "双窗口同步回复内容。"})
        # 先创建会话
        h.ask_and_wait("窗口1初始化会话", conv_id="conv-s14")
        # 两个窗口分别拉取基线游标（声明 foreground_messages 能力以接收前台回答通知）
        caps = {"foreground_messages": True}
        w1_init_st, w1_init = h.notices(conv_id="conv-s14", client_capabilities=caps)
        w2_init_st, w2_init = h.notices(conv_id="conv-s14", client_capabilities=caps)

        # 窗口1发新问题
        s_ask, _, r_ask = h.ask_and_wait("窗口1发送同步问题", conv_id="conv-s14")

        # 两个窗口分别按自己的游标拉取 notices
        w1_next_st, w1_next = h.notices(
            conv_id="conv-s14",
            after=w1_init.get("cursor", w1_init.get("message_cursor", 0)),
            event_after=w1_init.get("event_cursor", 0),
            event_stream_id=w1_init.get("event_stream_id", ""),
            client_capabilities=caps,
        )
        w2_next_st, w2_next = h.notices(
            conv_id="conv-s14",
            after=w2_init.get("cursor", w2_init.get("message_cursor", 0)),
            event_after=w2_init.get("event_cursor", 0),
            event_stream_id=w2_init.get("event_stream_id", ""),
            client_capabilities=caps,
        )
        return {
            "w1_init": {"http_status": w1_init_st, "body": w1_init},
            "w2_init": {"http_status": w2_init_st, "body": w2_init},
            "ask": {"http_status": s_ask, "result": r_ask},
            "w1_next": {"http_status": w1_next_st, "body": w1_next},
            "w2_next": {"http_status": w2_next_st, "body": w2_next},
        }

    return _with_harness(tmp_path, "s14_two_windows", _body, repo_root_override=repo_root_override)


# 15. 带图片或文件的提问（终端真实支持的 input_media 协议）
def run_s15_image_attachment(tmp_path: Path, *, repo_root_override: Path | None = None) -> dict[str, Any]:
    def _body(h: G183GatewayHarness, llm: G183MockLLMServer) -> dict[str, Any]:
        llm.set_handler(lambda payload, idx: {"reply": "已看到你发送的 1x1 白色 PNG 图片。"})
        owner_home = resolve_owner_home(h.agent_home, OwnerIdentity.local_main()).home_dir
        media_root = owner_input_media_root(owner_home)
        ref = import_input_media_bytes(_TINY_PNG_BYTES, media_root, media_type="image/png", name="tiny.png")
        st, body, res = h.ask_and_wait("请查看这张图片附件", conv_id="conv-s15", input_media=[ref])
        return {
            "ask_status": st,
            "ask": body,
            "result": res,
        }

    return _with_harness(
        tmp_path,
        "s15_image_attachment",
        _body,
        repo_root_override=repo_root_override,
        extra_config={"model_input_modalities": ["text", "image"]},
    )


# 16. 同一条消息编号重发：不重复执行，拿到同一个结果
def run_s16_idempotent_resend(tmp_path: Path, *, repo_root_override: Path | None = None) -> dict[str, Any]:
    def _body(h: G183GatewayHarness, llm: G183MockLLMServer) -> dict[str, Any]:
        llm.set_handler(lambda payload, idx: {"reply": f"幂等结果#{idx}"})
        s1, b1, r1 = h.ask_and_wait(
            "同一条消息编号测试",
            conv_id="conv-s16",
            message_id="msg-g183-idem-fixed-001",
        )
        s2, b2, r2 = h.ask_and_wait(
            "同一条消息编号测试",
            conv_id="conv-s16",
            message_id="msg-g183-idem-fixed-001",
        )
        return {
            "first": {"http_status": s1, "ask": b1, "result": r1},
            "second": {"http_status": s2, "ask": b2, "result": r2},
            "same_request_id": b1.get("request_id") == b2.get("request_id"),
            "llm_call_count": len(llm.snapshot_requests()),
        }

    return _with_harness(tmp_path, "s16_idempotent", _body, repo_root_override=repo_root_override)


# 17. 模型报错（500、限流 429、上下文超长）：用户看到的话和重试次数一样
def run_s17_model_errors(tmp_path: Path, *, repo_root_override: Path | None = None) -> dict[str, Any]:
    def _body(h: G183GatewayHarness, llm: G183MockLLMServer) -> dict[str, Any]:
        # 500
        llm.set_handler(
            lambda payload, idx: {
                "status": 500,
                "error_body": {"error": {"message": "Internal server error mock", "type": "server_error"}},
            }
        )
        c0 = len(llm.snapshot_requests())
        s500, _, r500 = h.ask_and_wait("触发500错误", conv_id="conv-s17-500", timeout=60.0)
        c1 = len(llm.snapshot_requests())

        # 429 限流
        llm.set_handler(
            lambda payload, idx: {
                "status": 429,
                "headers": {"Retry-After": "0"},
                "error_body": {"error": {"message": "Rate limit exceeded mock", "type": "rate_limit_error"}},
            }
        )
        s429, _, r429 = h.ask_and_wait("触发429限流", conv_id="conv-s17-429", timeout=60.0)
        c2 = len(llm.snapshot_requests())

        # 上下文超长
        llm.set_handler(
            lambda payload, idx: {
                "status": 400,
                "error_body": {
                    "error": {
                        "message": "This model's maximum context length is 4096 tokens.",
                        "type": "invalid_request_error",
                        "code": "context_length_exceeded",
                    }
                },
            }
        )
        s_ctx, _, r_ctx = h.ask_and_wait("触发上下文超长", conv_id="conv-s17-ctx", timeout=60.0)
        c3 = len(llm.snapshot_requests())

        return {
            "err_500": {"http_status": s500, "result": r500, "attempts": c1 - c0},
            "err_429": {"http_status": s429, "result": r429, "attempts": c2 - c1},
            "err_ctx": {"http_status": s_ctx, "result": r_ctx, "attempts": c3 - c2},
        }

    return _with_harness(
        tmp_path,
        "s17_model_errors",
        _body,
        repo_root_override=repo_root_override,
        extra_config={
            "model_retry_backoff_seconds": [0.05, 0.05, 0.05],
            "model_retry_jitter_ratio": 0.0,
            "provider_in_slot_backoff_max_seconds": 0.2,
            "provider_transient_turn_resume_max_count": 0,
        },
        deployment_policy={
            "schema_version": "deployment-policy.v1",
            "runtime_guards": {
                "provider_transient_auto_resume_delays_seconds": [],
            },
        },
    )


# 18. 正在答的时候重启网关：重启以后这一句怎么收场、会话能不能接着聊
def run_s18_gateway_restart_mid_turn(
    tmp_path: Path, *, repo_root_override: Path | None = None
) -> dict[str, Any]:
    def _body(h: G183GatewayHarness, llm: G183MockLLMServer) -> dict[str, Any]:
        gate = threading.Event()

        def _handler(payload: dict[str, Any], idx: int) -> dict[str, Any]:
            if idx == 0:
                return {"wait_event": gate, "delay": 20.0, "reply": "重启前的未完成回复"}
            return {"reply": "重启后继续聊的正常回复。"}

        llm.set_handler(_handler)
        s1, b1 = h.ask("重启测试：正在回答中的问题", conv_id="conv-s18")
        assert s1 in (200, 202), f"s18 ask failed: {s1} {b1}"
        req1 = str(b1.get("request_id") or "")
        llm.wait_for_request_count(1, timeout=45.0, diag_fn=lambda: (b1, h.get_json(f'/result/{req1}')))
        h.restart_gateway(sig=signal.SIGTERM)
        gate.set()

        res_after = h.wait_result(req1, timeout=45.0)
        st_after, _ = h.get_json(f"/result/{req1}")
        s2, _, r2 = h.ask_and_wait("重启后接着聊一句", conv_id="conv-s18")
        return {
            "before_ask_status": s1,
            "interrupted_result_http": st_after,
            "interrupted_result": res_after,
            "after_restart_turn": {"http_status": s2, "result": r2},
        }

    return _with_harness(tmp_path, "s18_restart", _body, repo_root_override=repo_root_override)


# 19. 连问 40 句以后翻最早的一句、搜索旧内容（session_search）
def run_s19_40_turns_history_and_search(
    tmp_path: Path, *, repo_root_override: Path | None = None
) -> dict[str, Any]:
    def _body(h: G183GatewayHarness, llm: G183MockLLMServer) -> dict[str, Any]:
        def _handler(payload: dict[str, Any], idx: int) -> dict[str, Any]:
            if idx == 40:
                return {
                    "tool_calls": [
                        {
                            "id": "call_s19_search",
                            "name": "session_search",
                            "arguments": json.dumps({"mode": "search", "query": "ALPHA_SEED_01"}),
                        }
                    ]
                }
            if idx == 41:
                return {"reply": "通过 session_search 找到了第1句中的 ALPHA_SEED_01。"}
            return {"reply": f"第{idx + 1:02d}轮简短回复"}

        llm.set_handler(_handler)
        for i in range(1, 41):
            extra_tag = " ALPHA_SEED_01" if i == 1 else ""
            h.ask_and_wait(f"第{i:02d}句提问{extra_tag}", conv_id="conv-s19")

        # 往前翻页直到最早一句
        pages_count = 0
        earliest_turns: list[dict[str, Any]] = []
        cursor = None
        while pages_count < 15:
            kwargs: dict[str, Any] = {"conv_id": "conv-s19", "limit": 6}
            if cursor:
                kwargs["before_message_cursor"] = cursor
            st, body = h.history(**kwargs)
            pages_count += 1
            earliest_turns = list(body.get("turns") or [])
            if not body.get("has_older") or not body.get("before_message_cursor"):
                break
            cursor = body["before_message_cursor"]

        found_turn1_in_history = any(
            "ALPHA_SEED_01" in str(t.get("user_message") or "") for t in earliest_turns
        )

        # 第 41 句：模型调用 session_search 搜索旧内容
        s41, _, r41 = h.ask_and_wait("请搜索本会话最早提到的 ALPHA_SEED_01", conv_id="conv-s19")
        return {
            "pages_traversed": pages_count,
            "found_turn1_in_history": found_turn1_in_history,
            "earliest_user_msg": earliest_turns[0].get("user_message") if earliest_turns else "",
            "search_turn": {"http_status": s41, "result": r41},
        }

    return _with_harness(
        tmp_path,
        "s19_40_turns_search",
        _body,
        repo_root_override=repo_root_override,
        extra_config={"enable_tools": True},
    )


# 20. 用量数字：40 句以后 /status 或用量接口给出的次数、token 数
def run_s20_usage_after_40_turns(
    tmp_path: Path, *, repo_root_override: Path | None = None
) -> dict[str, Any]:
    def _body(h: G183GatewayHarness, llm: G183MockLLMServer) -> dict[str, Any]:
        llm.set_handler(
            lambda payload, idx: {
                "reply": f"用量统计第{idx + 1:02d}轮回复",
                "usage": {"prompt_tokens": 100, "completion_tokens": 25, "total_tokens": 125},
            }
        )
        for i in range(1, 41):
            h.ask_and_wait(f"用量第{i:02d}句", conv_id="conv-s20")

        st_status, body_status = h.control("/status", conv_id="conv-s20")
        st_ctx, body_ctx = h.control("/context", conv_id="conv-s20")
        return {
            "status_cmd": {"http_status": st_status, "body": body_status},
            "context_cmd": {"http_status": st_ctx, "body": body_ctx},
        }

    return _with_harness(tmp_path, "s20_usage_40", _body, repo_root_override=repo_root_override)


# 21. 空消息、超长消息：拒绝的原因文字一样
def run_s21_empty_and_oversized(
    tmp_path: Path, *, repo_root_override: Path | None = None
) -> dict[str, Any]:
    def _body(h: G183GatewayHarness, llm: G183MockLLMServer) -> dict[str, Any]:
        empty_st, empty_body = h.ask("", conv_id="conv-s21")
        ws_st, ws_body = h.ask("   ", conv_id="conv-s21")
        ws_res: dict[str, Any] = {}
        if ws_st in (200, 202) and ws_body.get("request_id"):
            ws_res = h.wait_result(str(ws_body["request_id"]), timeout=30.0)
        big_payload = "超长消息内容" * 3000  # ~54 KB > 8192 bytes limit
        big_st, big_body = h.ask(big_payload, conv_id="conv-s21")
        return {
            "empty": {"http_status": empty_st, "body": empty_body},
            "whitespace": {"http_status": ws_st, "body": ws_body, "result": ws_res},
            "oversized": {"http_status": big_st, "body": big_body},
        }

    return _with_harness(
        tmp_path,
        "s21_empty_oversized",
        _body,
        repo_root_override=repo_root_override,
        extra_config={"gateway_inbox_owner_pending_max_bytes": 8192},
    )


# 22. 换工作目录（/dir）
def run_s22_switch_workspace(tmp_path: Path, *, repo_root_override: Path | None = None) -> dict[str, Any]:
    def _body(h: G183GatewayHarness, llm: G183MockLLMServer) -> dict[str, Any]:
        ws2 = tmp_path / "alt_work_dir"
        ws2.mkdir(parents=True, exist_ok=True)
        llm.set_handler(lambda payload, idx: {"reply": "已在新工作目录下回答。"})
        d1 = h.control("/dir", conv_id="conv-s22")
        d2 = h.control(f"/dir {ws2}", conv_id="conv-s22")
        d3 = h.control("/dir", conv_id="conv-s22")
        s1, _, r1 = h.ask_and_wait("当前工作目录是什么？", conv_id="conv-s22")
        d4 = h.control(f"/dir {h.workspace_dir}", conv_id="conv-s22")
        d5 = h.control("/dir", conv_id="conv-s22")
        return {
            "dir_initial": d1,
            "dir_switch": d2,
            "dir_after_switch": d3,
            "ask_in_ws2": {"http_status": s1, "result": r1},
            "dir_reset": d4,
            "dir_after_reset": d5,
        }

    return _with_harness(tmp_path, "s22_dir", _body, repo_root_override=repo_root_override)


# 23. 人设、AGENTS.md 改了以后下一句就生效
def run_s23_agents_md_hot_reload(
    tmp_path: Path, *, repo_root_override: Path | None = None
) -> dict[str, Any]:
    def _body(h: G183GatewayHarness, llm: G183MockLLMServer) -> dict[str, Any]:
        llm.set_handler(lambda payload, idx: {"reply": f"AGENTS热更新回复#{idx + 1}"})
        owner_home = resolve_owner_home(h.agent_home, OwnerIdentity.local_main()).home_dir
        owner_home.mkdir(parents=True, exist_ok=True)
        agents_file = owner_home / "AGENTS.md"
        agents_file.write_text("# 项目指令\n必须遵守 RULE_ALPHA_V1。\n", encoding="utf-8")
        s1, _, r1 = h.ask_and_wait("第一句测试 AGENTS.md", conv_id="conv-s23")

        # Linux 同文件连写隔 0.03s 确保 mtime 变化
        time.sleep(0.03)
        agents_file.write_text("# 项目指令\n必须遵守 RULE_BETA_V2。\n", encoding="utf-8")
        s2, _, r2 = h.ask_and_wait("第二句测试 AGENTS.md 热更新", conv_id="conv-s23")
        return {
            "turn1": {"http_status": s1, "result": r1},
            "turn2": {"http_status": s2, "result": r2},
        }

    return _with_harness(
        tmp_path,
        "s23_agents_md",
        _body,
        repo_root_override=repo_root_override,
        extra_config={"home_context_enabled": True},
    )


ALL_SCENARIOS: list[tuple[str, Callable[..., dict[str, Any]]]] = [
    ("01_two_turns", run_s01_two_turns),
    ("02_streaming", run_s02_streaming),
    ("03_turn_input", run_s03_turn_input),
    ("04_btw_steer", run_s04_btw_steer),
    ("05_stop_interrupt", run_s05_stop_interrupt),
    ("06_new_session", run_s06_new_session),
    ("07_history_and_display_page", run_s07_history_and_display_page),
    ("08_status_context", run_s08_status_context),
    ("09_compact", run_s09_compact),
    ("10_auto_compact", run_s10_auto_compact),
    ("11_effort_verbose_model_permissions", run_s11_effort_verbose_model_permissions),
    ("12_memory_remember", run_s12_memory_remember),
    ("13_goal", run_s13_goal),
    ("14_two_windows_notices", run_s14_two_windows_notices),
    ("15_image_attachment", run_s15_image_attachment),
    ("16_idempotent_resend", run_s16_idempotent_resend),
    ("17_model_errors", run_s17_model_errors),
    ("18_gateway_restart_mid_turn", run_s18_gateway_restart_mid_turn),
    ("19_40_turns_history_and_search", run_s19_40_turns_history_and_search),
    ("20_usage_after_40_turns", run_s20_usage_after_40_turns),
    ("21_empty_and_oversized", run_s21_empty_and_oversized),
    ("22_switch_workspace", run_s22_switch_workspace),
    ("23_agents_md_hot_reload", run_s23_agents_md_hot_reload),
]
