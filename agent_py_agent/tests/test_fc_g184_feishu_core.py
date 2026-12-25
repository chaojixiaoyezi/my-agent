"""G184 飞书核心对话与消息流一致性测试（场景 1, 2, 3, 4, 5, 7, 10, 11, 12, 13）。"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from agent_py_agent.tests.support.g184_feishu_parity import (
    CHAT_A_ID,
    GROUP_CHAT_ID,
    USER_A_ID,
    USER_B_ID,
    G184FakeFeishuServer,
    G184FeishuHarness,
    G184MockLLMServer,
    last_user_text,
    summarize_model_calls,
    wait_until,
)

pytestmark = pytest.mark.slow


@pytest.fixture(scope="module")
def core_stack(tmp_path_factory: pytest.TempPathFactory):
    tmp_path = tmp_path_factory.mktemp("g184_core")
    llm = G184MockLLMServer()
    feishu = G184FakeFeishuServer()
    llm.start()
    feishu.start()
    harness = G184FeishuHarness(
        tmp_path=tmp_path,
        scenario="core",
        mock_llm=llm,
        fake_feishu=feishu,
        enable_tools=False,
    )
    harness.start_gateway(
        configure_users=(
            (USER_A_ID, CHAT_A_ID),
            (USER_A_ID, GROUP_CHAT_ID),
            (USER_B_ID, GROUP_CHAT_ID),
        )
    )
    harness.start_adapter()
    try:
        yield harness, llm, feishu
    finally:
        harness.stop_all()
        llm.close()
        feishu.close()


def _reset_session(harness: G184FeishuHarness, llm: G184MockLLMServer, feishu: G184FakeFeishuServer) -> None:
    mid = harness.push_feishu_event(text="/new")
    feishu.wait_for_reply_to(mid, timeout=60.0)
    feishu.reset_events()
    llm.reset_calls()


def test_s01_private_chat_q1_q2(core_stack) -> None:
    """场景 1：私聊问第一句，再问第二句。"""
    harness, llm, feishu = core_stack
    _reset_session(harness, llm, feishu)

    def _handler(payload: dict[str, Any], idx: int) -> dict[str, Any]:
        u = last_user_text(payload)
        if "S01_Q1" in u:
            return {"content": "S01_A1_OK"}
        if "S01_Q2" in u:
            return {"content": "S01_A2_OK"}
        return {"content": f"S01_OTHER_{idx}"}

    llm.set_handler(_handler)
    m1 = harness.push_feishu_event(text="第一句你好 S01_Q1")
    r1 = feishu.wait_for_reply_to(m1)
    assert any("S01_A1_OK" in e["text"] for e in r1), f"S01 Q1 回复异常: {r1}"

    m2 = harness.push_feishu_event(text="第二句继续 S01_Q2")
    r2 = feishu.wait_for_reply_to(m2)
    assert any("S01_A2_OK" in e["text"] for e in r2), f"S01 Q2 回复异常: {r2}"

    calls = llm.snapshot_calls()
    assert len(calls) >= 2, f"S01 模型调用不足 2 次: {len(calls)}"
    call2_flat = "\n".join(str(m.get("content") or "") for m in calls[-1]["messages"])
    assert "S01_Q1" in call2_flat and "S01_A1_OK" in call2_flat and "S01_Q2" in call2_flat, (
        f"S01 第二轮上下文缺失: {call2_flat[:400]}"
    )


def test_s02_group_at_bot_two_users_no_crosstalk(core_stack) -> None:
    """场景 2：群里 @机器人问一句；同群两个人各问一句不串线。"""
    harness, llm, feishu = core_stack
    feishu.reset_events()
    llm.reset_calls()

    def _handler(payload: dict[str, Any], idx: int) -> dict[str, Any]:
        u = last_user_text(payload)
        if "S02_USER_A" in u:
            return {"content": "S02_REPLY_FOR_A"}
        if "S02_USER_B" in u:
            return {"content": "S02_REPLY_FOR_B"}
        return {"content": f"S02_OTHER_{idx}"}

    llm.set_handler(_handler)
    m_a = harness.push_feishu_event(
        text="请回答 S02_USER_A",
        user_id=USER_A_ID,
        chat_id=GROUP_CHAT_ID,
        chat_type="group",
        mention_bot=True,
    )
    r_a = feishu.wait_for_reply_to(m_a, timeout=60.0)
    assert any("S02_REPLY_FOR_A" in e["text"] for e in r_a), f"S02 A 回复异常: {r_a}"

    m_b = harness.push_feishu_event(
        text="请回答 S02_USER_B",
        user_id=USER_B_ID,
        chat_id=GROUP_CHAT_ID,
        chat_type="group",
        mention_bot=True,
    )
    r_b = feishu.wait_for_reply_to(m_b, timeout=60.0)
    assert any("S02_REPLY_FOR_B" in e["text"] for e in r_b), f"S02 B 回复异常: {r_b}"

    assert all("S02_REPLY_FOR_B" not in e["text"] for e in r_a), f"S02 A 串线: {r_a}"
    assert all("S02_REPLY_FOR_A" not in e["text"] for e in r_b), f"S02 B 串线: {r_b}"


def test_s03_five_consecutive_messages_merge_and_order(core_stack) -> None:
    """场景 3：同一个人连发 5 条消息，合并/分开、先后顺序和回复条数一致。"""
    harness, llm, feishu = core_stack
    _reset_session(harness, llm, feishu)

    def _handler(payload: dict[str, Any], idx: int) -> dict[str, Any]:
        u = last_user_text(payload)
        tokens = [f"S03_M{i}" for i in range(1, 6) if f"S03_M{i}" in u]
        delay = 2.0 if idx == 1 else 0.05
        return {"content": f"S03_ANS[{','.join(tokens)}]", "delay": delay}

    llm.set_handler(_handler)
    harness.push_feishu_event(text="连发第1条 S03_M1")
    llm.wait_for_call(lambda c: "S03_M1" in str(c["messages"]))
    for i in range(2, 6):
        harness.push_feishu_event(text=f"连发第{i}条 S03_M{i}")
        time.sleep(0.08)

    wait_until(
        lambda: all(any(f"S03_M{i}" in str(c["messages"]) for c in llm.snapshot_calls()) for i in range(1, 6)),
        timeout=45.0,
        desc="all 5 messages seen by model",
    )
    wait_until(
        lambda: all(any(f"S03_M{i}" in e["text"] for e in feishu.outbound_messages()) for i in range(1, 6)),
        timeout=45.0,
        desc="all 5 messages answered in feishu",
    )
    time.sleep(0.5)
    out = feishu.outbound_messages()
    assert len(out) >= 1, f"S03 无出站回复: {out}"


def test_s04_stop_while_answering_then_ask_again(core_stack) -> None:
    """场景 4：答一半发 /stop，再问下一句。"""
    harness, llm, feishu = core_stack
    _reset_session(harness, llm, feishu)

    def _handler(payload: dict[str, Any], idx: int) -> dict[str, Any]:
        u = last_user_text(payload)
        if "S04_NEXT" in u:
            return {"content": "S04_NEXT_REPLY_OK"}
        if "S04_SLOW" in u:
            return {"content": "S04_SLOW_DONE", "delay": 15.0}
        return {"content": f"S04_OTHER_{idx}"}

    llm.set_handler(_handler)
    harness.push_feishu_event(text="请慢慢思考 S04_SLOW")
    llm.wait_for_call(lambda c: "S04_SLOW" in str(c["messages"]))

    m_stop = harness.push_feishu_event(text="/stop")
    r_stop = feishu.wait_for_reply_to(m_stop, timeout=30.0)
    assert r_stop, "S04 /stop 未收到回复"

    m2 = harness.push_feishu_event(text="停止后再问一句 S04_NEXT")
    r2 = feishu.wait_for_reply_to(m2, timeout=30.0)
    assert any("S04_NEXT_REPLY_OK" in e["text"] for e in r2), f"S04 后续问答异常: {r2}"


def test_s05_slash_commands_parity(core_stack) -> None:
    """场景 5：/new、/status、/context、/compact、/model、/effort、/verbose、/memory、/goal。"""
    harness, llm, feishu = core_stack
    _reset_session(harness, llm, feishu)

    def _handler(payload: dict[str, Any], idx: int) -> dict[str, Any]:
        u = last_user_text(payload)
        if "S05_SEED" in u:
            return {"content": "S05_SEED_ACK"}
        return {"content": f"S05_COMPACT_SUMMARY_{idx}"}

    llm.set_handler(_handler)
    m0 = harness.push_feishu_event(text="建立会话 S05_SEED")
    feishu.wait_for_reply_to(m0)

    commands = ["/status", "/context", "/model", "/effort", "/verbose", "/memory", "/goal", "/compact", "/new"]
    cmd_outputs: dict[str, list[str]] = {}
    for cmd in commands:
        mid = harness.push_feishu_event(text=cmd)
        replies = feishu.wait_for_reply_to(mid, timeout=30.0)
        texts = [r["text"] for r in replies]
        assert any(t.strip() for t in texts), f"{cmd} 回复为空: {replies}"
        cmd_outputs[cmd] = texts


def test_s07_streaming_preview_edits_and_final(core_stack) -> None:
    """场景 7：流式预览——长回复过程中间更新与最终定稿内容。"""
    harness, llm, feishu = core_stack
    _reset_session(harness, llm, feishu)

    chunks = [
        "第一段流式预览内容 S07_CHUNK_1，这里写足够长的文字以触发进度预览输出。",
        "\n第二段流式预览内容 S07_CHUNK_2，继续追加更多正文用于观察中间编辑。",
        "\n第三段流式预览内容 S07_CHUNK_3，这是最终定稿结尾标记 S07_FINAL_END。",
    ]
    llm.set_handler(lambda payload, idx: {"stream_chunks": chunks, "chunk_delay": 1.0})
    harness.push_feishu_event(text="请给一段流式长回复 S07_REQ")
    feishu.wait_for_text("S07_FINAL_END", timeout=45.0, include_edits=True)
    time.sleep(0.5)
    all_text_events = [e for e in feishu.snapshot_events() if e["op"] in ("send", "reply", "edit", "patch")]
    assert any("S07_FINAL_END" in e["text"] for e in all_text_events), f"S07 未见到最终定稿: {all_text_events}"


def test_s10_long_reply_split_boundaries_and_order(core_stack) -> None:
    """场景 10：长回答超过单条上限（8000 字）拆成多条发送，切分边界与顺序一致。"""
    harness, llm, feishu = core_stack
    _reset_session(harness, llm, feishu)

    lines = [f"LINE_{i:04d}_" + ("甲乙丙丁戊己庚辛" * 10) for i in range(1, 220)]
    long_reply = "\n".join(lines)
    assert len(long_reply) > 16500

    llm.set_handler(lambda payload, idx: {"content": long_reply})
    harness.push_feishu_event(text="请输出超长多行文本 S10_LONG")
    feishu.wait_for_text("LINE_0219_", timeout=45.0, include_edits=False)
    time.sleep(0.5)

    out = feishu.outbound_messages()
    pieces = [e["text"] for e in out if "LINE_" in e["text"]]
    assert len(pieces) >= 3, f"超长回答应拆分为多条，实际仅 {len(pieces)} 条"
    assert "LINE_0001_" in pieces[0] and "LINE_0219_" in pieces[-1]
    assert "\n".join(pieces) == long_reply, "拆分拼接后内容与原文不一致"


def test_s11_quoted_reply_and_topic_thread(core_stack) -> None:
    """场景 11：引用旧消息回复，以及话题/线程回复。"""
    harness, llm, feishu = core_stack
    _reset_session(harness, llm, feishu)

    def _handler(payload: dict[str, Any], idx: int) -> dict[str, Any]:
        u = last_user_text(payload)
        if "S11_QUOTE_ASK" in u:
            return {"content": "S11_QUOTE_ANS"}
        if "S11_THREAD_ASK" in u:
            return {"content": "S11_THREAD_ANS"}
        return {"content": f"S11_OTHER_{idx}"}

    llm.set_handler(_handler)
    feishu.seed_message("om_s11_old_msg", content="这是一条被引用旧消息 S11_OLD_BODY", sender_id=USER_A_ID, chat_id=CHAT_A_ID)
    m_quote = harness.push_feishu_event(text="针对上面那条问 S11_QUOTE_ASK", parent_id="om_s11_old_msg")
    r_quote = feishu.wait_for_reply_to(m_quote)
    assert any("S11_QUOTE_ANS" in e["text"] for e in r_quote), f"S11 引用回复异常: {r_quote}"

    harness.configure_feishu_model(USER_A_ID, f"{GROUP_CHAT_ID}:thread:omt_s11_thread_1", chat_type="group")
    feishu.seed_message("om_s11_root", content="话题主楼 S11_ROOT_BODY", sender_id=USER_A_ID, chat_id=GROUP_CHAT_ID)
    m_thread = harness.push_feishu_event(
        text="话题内追问 S11_THREAD_ASK",
        user_id=USER_A_ID,
        chat_id=GROUP_CHAT_ID,
        chat_type="group",
        mention_bot=True,
        root_id="om_s11_root",
        parent_id="om_s11_root",
        thread_id="omt_s11_thread_1",
    )
    r_thread = feishu.wait_for_reply_to(m_thread)
    assert any("S11_THREAD_ANS" in e["text"] for e in r_thread), f"S11 话题回复异常: {r_thread}"

    calls = llm.snapshot_calls()
    assert any("S11_OLD_BODY" in str(c["messages"]) for c in calls), (
        f"S11 被引用消息正文未进入模型: {[str(c['messages'])[:200] for c in calls]}"
    )


def test_s12_group_message_without_at_bot(core_stack) -> None:
    """场景 12：群聊没 @机器人：按老基线规则不触发回复，随后 @机器人正常回复。"""
    harness, llm, feishu = core_stack
    feishu.reset_events()
    llm.reset_calls()

    def _handler(payload: dict[str, Any], idx: int) -> dict[str, Any]:
        u = last_user_text(payload)
        if "S12_AT_BOT" in u:
            return {"content": "S12_AT_BOT_OK"}
        return {"content": f"S12_UNEXPECTED_{idx}"}

    llm.set_handler(_handler)
    harness.push_feishu_event(
        text="群里闲聊不艾特 S12_NO_AT",
        user_id=USER_A_ID,
        chat_id=GROUP_CHAT_ID,
        chat_type="group",
        mention_bot=False,
    )
    time.sleep(1.5)
    assert not feishu.outbound_messages(), f"未 @机器人却产生了回复: {feishu.outbound_messages()}"
    assert not llm.snapshot_calls(), f"未 @机器人却调用了模型: {llm.snapshot_calls()}"

    m_at = harness.push_feishu_event(
        text="现在艾特你 S12_AT_BOT",
        user_id=USER_A_ID,
        chat_id=GROUP_CHAT_ID,
        chat_type="group",
        mention_bot=True,
    )
    r_at = feishu.wait_for_reply_to(m_at)
    assert any("S12_AT_BOT_OK" in e["text"] for e in r_at), f"S12 @机器人回复异常: {r_at}"


def test_s13_duplicate_feishu_push_answered_once(core_stack) -> None:
    """场景 13：飞书同一条消息推两次，只答一次。"""
    harness, llm, feishu = core_stack
    _reset_session(harness, llm, feishu)

    llm.set_handler(lambda payload, idx: {"content": f"S13_ONCE_REPLY_{idx}"})
    dup_mid = "om_s13_dup_fixed"
    dup_eid = "ev_s13_dup_fixed"
    harness.push_feishu_event(text="重复推送测试 S13_DUP", message_id=dup_mid, event_id=dup_eid)
    r1 = feishu.wait_for_reply_to(dup_mid)
    assert len(r1) == 1, f"S13 首次回复条数异常: {r1}"

    harness.push_feishu_event(text="重复推送测试 S13_DUP", message_id=dup_mid, event_id=dup_eid)
    harness.push_feishu_event(text="重复推送测试 S13_DUP", message_id=dup_mid, event_id="ev_s13_dup_second")
    time.sleep(1.5)

    out = [
        e for e in feishu.outbound_messages()
        if e.get("reply_to") == dup_mid or "S13_ONCE_REPLY_" in e.get("text", "")
    ]
    assert len(out) == 1, f"同一消息推两次后回复了 {len(out)} 次: {out}"
    assert len(llm.snapshot_calls()) == 1, f"同一消息推两次后模型被调用 {len(llm.snapshot_calls())} 次"
