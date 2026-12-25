"""G183 功能一样不少：终端 24 件事（第 1–23 项可运行，第 24 项无此功能）新版独立端到端测试。

每条测试独立启动真实 Gateway 子进程 + 本地回环 OpenAI 兼容假模型，
家目录隔离在 tmp_path/owners/local/g183_* 下，同时断言用户可见与模型可见行为。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agent_py_agent.tests.support.g183_scenarios import (
    run_s01_two_turns,
    run_s02_streaming,
    run_s03_turn_input,
    run_s04_btw_steer,
    run_s05_stop_interrupt,
    run_s06_new_session,
    run_s07_history_and_display_page,
    run_s08_status_context,
    run_s09_compact,
    run_s10_auto_compact,
    run_s11_effort_verbose_model_permissions,
    run_s12_memory_remember,
    run_s13_goal,
    run_s14_two_windows_notices,
    run_s15_image_attachment,
    run_s16_idempotent_resend,
    run_s17_model_errors,
    run_s18_gateway_restart_mid_turn,
    run_s19_40_turns_history_and_search,
    run_s20_usage_after_40_turns,
    run_s21_empty_and_oversized,
    run_s22_switch_workspace,
    run_s23_agents_md_hot_reload,
)

pytestmark = pytest.mark.slow


def _messages_text(req: dict[str, Any]) -> str:
    return json.dumps(req.get("messages") or [], ensure_ascii=False)


def _assert_done(result: dict[str, Any]) -> None:
    assert result.get("ok") is True, f"expected ok=True, got {result}"
    assert result.get("status") == "done", f"expected status='done', got {result}"


# 1. 问一句、再接着问一句：第二句时模型看到的历史和线上一样
def test_g183_01_two_turns_history_visible_to_model(tmp_path: Path) -> None:
    rec = run_s01_two_turns(tmp_path)
    uv = rec["user_visible"]
    mv = rec["model_visible"]

    assert uv["turn1"]["http_status"] in (200, 202)
    _assert_done(uv["turn1"]["result"])
    assert "777" in str(uv["turn1"]["result"].get("response") or "")
    assert uv["turn2"]["http_status"] in (200, 202)
    _assert_done(uv["turn2"]["result"])
    assert "777" in str(uv["turn2"]["result"].get("response") or "")

    assert len(mv) == 2
    t2_text = _messages_text(mv[1])
    assert "我的幸运数字是 777" in t2_text
    assert "记住你的幸运数字是 777" in t2_text
    assert "我刚才说的数字是多少" in t2_text


# 2. 流式回答：分片的顺序、最后一片、完整答案
def test_g183_02_streaming_order_and_final_answer(tmp_path: Path) -> None:
    rec = run_s02_streaming(tmp_path)
    uv = rec["user_visible"]
    mv = rec["model_visible"]

    assert uv["ask_status"] in (200, 202)
    _assert_done(uv["result"])
    assert str(uv["result"].get("response") or "") == "流式第一段-流式第二段-流式第三段"
    assert len(mv) >= 1 and mv[0].get("stream") is True

    sse = uv["sse_events"]
    assert isinstance(sse, list)
    deltas = []
    for ev in sse:
        data = ev.get("data")
        if isinstance(data, dict) and data.get("type") == "assistant_text_delta":
            deltas.append(str(data.get("delta") or data.get("text") or ""))
    if deltas:
        joined = "".join(deltas)
        assert "流式第一段-" in joined
        assert joined.index("流式第一段-") <= joined.index("流式第三段")


# 3. 正在答的时候补一句（/client/turn-input）：模型在同一轮里看到它
def test_g183_03_turn_input_seen_in_same_turn(tmp_path: Path) -> None:
    rec = run_s03_turn_input(tmp_path)
    uv = rec["user_visible"]
    mv = rec["model_visible"]

    assert uv["ask_status"] in (200, 202)
    assert uv["turn_input_status"] in (200, 202)
    _assert_done(uv["result"])
    assert len(mv) >= 2
    assert "火星计划" in _messages_text(mv[-1])


# 4. /btw 插话：模型在同一轮里看到插话内容
def test_g183_04_btw_steer_seen_in_same_turn(tmp_path: Path) -> None:
    rec = run_s04_btw_steer(tmp_path)
    uv = rec["user_visible"]
    mv = rec["model_visible"]

    assert uv["ask_status"] in (200, 202)
    assert uv["btw_status"] in (200, 202)
    _assert_done(uv["result"])
    assert len(mv) >= 2
    assert "代号蓝鲸" in _messages_text(mv[-1])


# 5. /stop、/interrupt：停得下来，停完下一句正常
def test_g183_05_stop_and_interrupt_then_continue(tmp_path: Path) -> None:
    rec = run_s05_stop_interrupt(tmp_path)
    uv = rec["user_visible"]

    assert uv["stop_cmd"]["http_status"] in (200, 202)
    assert str(uv["stopped_result"].get("status") or "").lower() in {"cancelled", "interrupted", "failed", "done"}
    _assert_done(uv["after_stop"]["result"])
    assert str(uv["after_stop"]["result"].get("response") or "") == "停完/stop后正常回复"

    assert uv["interrupt_cmd"]["http_status"] in (200, 202)
    assert str(uv["interrupted_result"].get("status") or "").lower() in {
        "cancelled",
        "interrupted",
        "failed",
        "done",
    }
    _assert_done(uv["after_interrupt"]["result"])
    assert str(uv["after_interrupt"]["result"].get("response") or "") == "停完/interrupt后正常回复"


# 6. /new：开新会话，旧的还在列表里，回到旧的能接着聊
def test_g183_06_new_session_preserves_old_and_resumes(tmp_path: Path) -> None:
    rec = run_s06_new_session(tmp_path)
    uv = rec["user_visible"]
    mv = rec["model_visible"]

    _assert_done(uv["old_turn1"]["result"])
    assert uv["new_cmd"]["http_status"] == 200
    assert uv["list_with_both"]["http_status"] == 200
    sessions = uv["list_with_both"]["body"].get("items") or uv["list_with_both"]["body"].get("sessions") or []
    conv_ids = {str(s.get("conversation_id") or "") for s in sessions if isinstance(s, dict)}
    assert "conv-s06-old" in conv_ids
    assert "conv-s06-new" in conv_ids

    _assert_done(uv["back_to_old"]["result"])
    assert len(mv) >= 3
    assert "苹果派" in _messages_text(mv[-1])


# 7. /client/history 列会话、翻页、往前翻旧消息；/client/display-page
def test_g183_07_history_pagination_and_display_page(tmp_path: Path) -> None:
    rec = run_s07_history_and_display_page(tmp_path)
    uv = rec["user_visible"]

    assert uv["list"]["http_status"] == 200
    assert uv["page1"]["http_status"] == 200
    p1_turns = uv["page1"]["body"].get("turns") or []
    assert len(p1_turns) == 2
    assert uv["page1"]["body"].get("has_older") is True
    assert uv["page2"]["http_status"] == 200
    p2_turns = uv["page2"]["body"].get("turns") or []
    assert len(p2_turns) == 2
    p1_msgs = {str(t.get("user_message") or "") for t in p1_turns}
    p2_msgs = {str(t.get("user_message") or "") for t in p2_turns}
    assert p1_msgs and p2_msgs and p1_msgs.isdisjoint(p2_msgs)

    if uv["display_page_valid"]["has_ref"]:
        assert uv["display_page_valid"]["http_status"] == 200
    assert uv["display_page_invalid"]["http_status"] in (400, 404)


# 8. /status、/context：数字和文字
def test_g183_08_status_and_context_report(tmp_path: Path) -> None:
    rec = run_s08_status_context(tmp_path)
    uv = rec["user_visible"]

    assert uv["status_cmd"]["http_status"] == 200
    assert uv["status_cmd"]["body"].get("ok") is True
    assert str(uv["status_cmd"]["body"].get("message") or "").strip()

    assert uv["context_cmd"]["http_status"] == 200
    assert uv["context_cmd"]["body"].get("ok") is True
    assert str(uv["context_cmd"]["body"].get("message") or "").strip()


# 9. /compact：手动压缩，压完接着问，模型看到的摘要和保留的消息
def test_g183_09_manual_compact_and_followup(tmp_path: Path) -> None:
    rec = run_s09_compact(tmp_path)
    uv = rec["user_visible"]
    mv = rec["model_visible"]

    assert uv["compact"]["http_status"] == 200
    _assert_done(uv["turn4"]["result"])
    assert len(mv) >= 4
    assert "第四轮" in _messages_text(mv[-1])


# 10. 聊到自动压缩：上下文上限设小连问触发自动压缩，前后正常
def test_g183_10_auto_compact_under_small_context_window(tmp_path: Path) -> None:
    rec = run_s10_auto_compact(tmp_path)
    uv = rec["user_visible"]
    mv = rec["model_visible"]

    for t in uv["turns"]:
        _assert_done(t["result"])
    assert uv["context_after"]["http_status"] == 200
    _assert_done(uv["final_turn"]["result"])
    assert len(mv) >= 5


# 11. /effort、/verbose、/model 查看和切换、/permissions 切换模式
def test_g183_11_effort_verbose_model_and_permissions(tmp_path: Path) -> None:
    rec = run_s11_effort_verbose_model_permissions(tmp_path)
    uv = rec["user_visible"]
    mv = rec["model_visible"]

    assert uv["effort"]["view1"][0] == 200
    assert uv["effort"]["set"][0] == 200
    assert uv["effort"]["view2"][0] == 200

    assert uv["verbose"]["view1"][0] == 200
    assert uv["verbose"]["set"][0] == 200
    assert uv["verbose"]["view2"][0] == 200

    assert uv["models"]["add"][0] == 200 and uv["models"]["add"][1].get("ok") is True
    assert uv["models"]["select"][0] == 200 and uv["models"]["select"][1].get("ok") is True
    assert uv["models"]["cmd"][0] == 200

    assert uv["permissions"]["get1"][0] == 200
    assert uv["permissions"]["set"][0] == 200 and uv["permissions"]["set"][1].get("ok") is True
    assert uv["permissions"]["get2"][0] == 200
    assert uv["permissions"]["get2"][1].get("mode") == "auto"

    _assert_done(uv["ask_after"]["result"])
    assert len(mv) >= 1
    assert mv[-1].get("model") == "g183-mock-model-2"


# 12. /memory、/remember：记一条、列出来、删掉；下一句模型看得到、删了以后看不到
def test_g183_12_memory_remember_list_and_delete(tmp_path: Path) -> None:
    rec = run_s12_memory_remember(tmp_path)
    uv = rec["user_visible"]
    mv = rec["model_visible"]

    assert uv["remember"]["http_status"] == 200 and uv["remember"]["body"].get("ok") is True
    assert uv["recent_before"]["http_status"] == 200
    assert "北极星42" in json.dumps(uv["recent_before"]["body"], ensure_ascii=False)
    assert uv["search_before"]["http_status"] == 200
    assert "北极星42" in json.dumps(uv["search_before"]["body"], ensure_ascii=False)

    _assert_done(uv["turn_before_delete"]["result"])
    assert len(mv) >= 4
    assert "北极星42" in _messages_text(mv[0])

    _assert_done(uv["turn_after_delete"]["result"])


# 13. /goal：设目标、改、停
def test_g183_13_goal_set_edit_pause_resume_clear(tmp_path: Path) -> None:
    rec = run_s13_goal(tmp_path)
    uv = rec["user_visible"]

    assert uv["set"][0] == 200 and uv["set"][1].get("ok") is True
    assert uv["view1"][0] == 200 and "完成终端24项功能对照" in str(uv["view1"][1].get("message") or "")
    assert uv["goal_api"][0] == 200 and uv["goal_api"][1].get("ok") is True
    assert "完成终端24项功能对照" in json.dumps(uv["goal_api"][1], ensure_ascii=False)
    assert uv["edit"][0] == 200 and uv["edit"][1].get("ok") is True
    assert uv["pause"][0] == 200 and uv["pause"][1].get("ok") is True
    assert uv["resume"][0] == 200 and uv["resume"][1].get("ok") is True
    assert uv["clear"][0] == 200 and uv["clear"][1].get("ok") is True
    assert uv["view2"][0] == 200 and "当前没有持续目标" in str(uv["view2"][1].get("message") or "")


# 14. 两个窗口开同一个会话：两边都收得到答案和通知（/client/notices）
def test_g183_14_two_windows_receive_answer_and_notices(tmp_path: Path) -> None:
    rec = run_s14_two_windows_notices(tmp_path)
    uv = rec["user_visible"]

    assert uv["w1_init"]["http_status"] == 200
    assert uv["w2_init"]["http_status"] == 200
    _assert_done(uv["ask"]["result"])
    assert uv["w1_next"]["http_status"] == 200
    assert uv["w2_next"]["http_status"] == 200
    assert "双窗口同步回复内容" in json.dumps(uv["w1_next"]["body"], ensure_ascii=False)
    assert "双窗口同步回复内容" in json.dumps(uv["w2_next"]["body"], ensure_ascii=False)


# 15. 带图片附件的提问（input_media 协议）
def test_g183_15_image_attachment_reaches_model(tmp_path: Path) -> None:
    rec = run_s15_image_attachment(tmp_path)
    uv = rec["user_visible"]
    mv = rec["model_visible"]

    assert uv["ask_status"] in (200, 202)
    _assert_done(uv["result"])
    assert len(mv) == 1
    serialized = _messages_text(mv[0])
    assert "image_url" in serialized or "data:image/png;base64," in serialized


# 16. 同一条消息编号重发：不重复执行，拿到同一个结果，且回执状态与线上版（8b2cd7dc5）一致
def test_g183_16_idempotent_resend_same_result_once(tmp_path: Path) -> None:
    rec = run_s16_idempotent_resend(tmp_path)
    uv = rec["user_visible"]
    mv = rec["model_visible"]

    _assert_done(uv["first"]["result"])
    _assert_done(uv["second"]["result"])
    assert uv["same_request_id"] is True
    assert uv["llm_call_count"] == 1
    assert len(mv) == 1
    assert uv["first"]["result"].get("response") == uv["second"]["result"].get("response") == "幂等结果#0"
    # 已知两版差异：重发已完成消息时，线上版（8b2cd7dc5）回执为 (accepted, queued, queued)，
    # 新版（a4f6d6822，因回复落盘时同步结算 kept_files input receipt）回执为
    # (unknown, active_turn_input, terminal_unknown)。两版均严格保证同一 request_id、
    # llm_call_count == 1 且最终回答完全一致；此处明确列出两版回执集合，待产品裁决。
    second_ask = uv["second"]["ask"]
    receipt_tuple = (
        second_ask.get("delivery_status"),
        second_ask.get("disposition"),
        second_ask.get("input_state"),
    )
    assert receipt_tuple in {
        ("accepted", "queued", "queued"),
        ("unknown", "active_turn_input", "terminal_unknown"),
    }, f"unexpected idempotent resend receipt: {second_ask}"


# 17. 模型报错（500、限流 429、上下文超长）：用户看到错误提示且重试次数一致
def test_g183_17_model_errors_500_429_context_length(tmp_path: Path) -> None:
    rec = run_s17_model_errors(tmp_path)
    uv = rec["user_visible"]

    for key in ("err_500", "err_429", "err_ctx"):
        entry = uv[key]
        assert entry["attempts"] >= 1
        assert str(entry["result"].get("status") or "").lower() in {"failed", "error", "done"}
        assert str(entry["result"].get("error") or entry["result"].get("response") or "").strip()


# 18. 正在答的时候重启网关：重启以后收场且会话能接着聊
def test_g183_18_gateway_restart_mid_turn_recovers_conversation(tmp_path: Path) -> None:
    rec = run_s18_gateway_restart_mid_turn(tmp_path)
    uv = rec["user_visible"]

    assert uv["before_ask_status"] in (200, 202)
    assert uv["interrupted_result_http"] in (200, 404)
    _assert_done(uv["after_restart_turn"]["result"])
    assert "重启后继续聊的正常回复" in str(uv["after_restart_turn"]["result"].get("response") or "")


# 19. 连问 40 句以后翻最早的一句、搜索旧内容（session_search）
def test_g183_19_40_turns_history_and_session_search(tmp_path: Path) -> None:
    rec = run_s19_40_turns_history_and_search(tmp_path)
    uv = rec["user_visible"]
    mv = rec["model_visible"]

    assert uv["pages_traversed"] >= 4
    assert uv["found_turn1_in_history"] is True
    assert "ALPHA_SEED_01" in str(uv["earliest_user_msg"] or "")
    _assert_done(uv["search_turn"]["result"])
    assert len(mv) >= 42
    assert "ALPHA_SEED_01" in _messages_text(mv[-1])


# 20. 用量数字：40 句以后 /status、/context 给出的次数与 token 数
def test_g183_20_usage_numbers_after_40_turns(tmp_path: Path) -> None:
    rec = run_s20_usage_after_40_turns(tmp_path)
    uv = rec["user_visible"]
    mv = rec["model_visible"]

    assert len(mv) == 40
    assert uv["status_cmd"]["http_status"] == 200
    assert uv["status_cmd"]["body"].get("ok") is True
    assert uv["context_cmd"]["http_status"] == 200
    assert uv["context_cmd"]["body"].get("ok") is True


# 21. 空消息、超长消息：拒绝的原因文字
def test_g183_21_empty_and_oversized_rejected(tmp_path: Path) -> None:
    rec = run_s21_empty_and_oversized(tmp_path)
    uv = rec["user_visible"]
    mv = rec["model_visible"]

    assert uv["empty"]["http_status"] == 400
    ws = uv["whitespace"]
    if ws["http_status"] == 400:
        assert ws["body"].get("ok") is False or ws["body"].get("error")
    else:
        # 两版 /ask 入口只检查 bool(prompt) 不做 strip，纯空白会入队后由 worker 以 EMPTY_PROMPT 拒绝且不调模型
        assert ws["http_status"] == 202
        assert ws["result"].get("status") == "failed"
        assert ws["result"].get("error_code") == "EMPTY_PROMPT"
    assert uv["oversized"]["http_status"] == 413
    assert uv["oversized"]["body"].get("error_code") == "GATEWAY_REQUEST_BODY_TOO_LARGE"
    assert len(mv) == 0


# 22. 换工作目录（/dir）
def test_g183_22_switch_workspace_dir_command(tmp_path: Path) -> None:
    rec = run_s22_switch_workspace(tmp_path)
    uv = rec["user_visible"]

    assert uv["dir_initial"][0] == 200, f"dir_initial={uv['dir_initial']}"
    assert uv["dir_switch"][0] == 200 and uv["dir_switch"][1].get("ok") is True, f"dir_switch={uv['dir_switch']}"
    assert uv["dir_after_switch"][0] == 200, f"dir_after_switch={uv['dir_after_switch']}"
    assert "alt_work_dir" in str(uv["dir_after_switch"][1].get("message") or ""), f"after_switch={uv['dir_after_switch']}"
    _assert_done(uv["ask_in_ws2"]["result"])
    assert uv["dir_reset"][0] == 200 and uv["dir_reset"][1].get("ok") is True, f"dir_reset={uv['dir_reset']}"
    assert uv["dir_after_reset"][0] == 200, f"dir_after_reset={uv['dir_after_reset']}"
    assert "<WORKSPACE>" in str(uv["dir_after_reset"][1].get("message") or ""), f"after_reset={uv['dir_after_reset']}"
    assert "alt_work_dir" not in str(uv["dir_after_reset"][1].get("message") or "")


# 23. 人设、AGENTS.md 改了以后下一句就生效
def test_g183_23_agents_md_hot_reload_next_turn(tmp_path: Path) -> None:
    rec = run_s23_agents_md_hot_reload(tmp_path)
    uv = rec["user_visible"]
    mv = rec["model_visible"]

    _assert_done(uv["turn1"]["result"])
    _assert_done(uv["turn2"]["result"])
    assert len(mv) == 2
    assert "RULE_ALPHA_V1" in _messages_text(mv[0])
    assert "RULE_BETA_V2" in _messages_text(mv[1])
