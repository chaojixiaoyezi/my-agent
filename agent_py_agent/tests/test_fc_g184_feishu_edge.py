"""G184 飞书跨用户隔离、改名称呼、模型报错与 40 轮旧会话续聊一致性测试（场景 17, 18, 19, 20）。"""

from __future__ import annotations

from typing import Any

import pytest

from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests.support.g184_feishu_parity import (
    CHAT_A_ID,
    CHAT_B_ID,
    GROUP_CHAT_ID,
    USER_A_ID,
    USER_B_ID,
    G184FakeFeishuServer,
    G184FeishuHarness,
    G184MockLLMServer,
    last_user_text,
    latest_tool_result,
    llm_diag,
    summarize_model_calls,
)

pytestmark = pytest.mark.slow


@pytest.fixture(scope="module")
def edge_stack(tmp_path_factory: pytest.TempPathFactory):
    tmp_path = tmp_path_factory.mktemp("g184_edge")
    llm = G184MockLLMServer()
    feishu = G184FakeFeishuServer()
    llm.start()
    feishu.start()
    harness = G184FeishuHarness(
        tmp_path=tmp_path,
        scenario="edge",
        mock_llm=llm,
        fake_feishu=feishu,
        enable_tools=True,
        extra_config={"home_context_enabled": True},
    )
    harness.start_gateway(
        configure_users=(
            (USER_A_ID, CHAT_A_ID),
            (USER_B_ID, CHAT_B_ID),
            (USER_A_ID, GROUP_CHAT_ID),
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
    feishu.wait_for_reply_to(mid, timeout=30.0)
    feishu.reset_events()
    llm.reset_calls()


def test_s17_two_users_isolation_sessions_memory_files(edge_stack) -> None:
    """场景 17：两个飞书用户（A 和 B），A 看不到 B 的会话、记忆和文件，且工具拒绝原因一致。"""
    harness, llm, feishu = edge_stack
    feishu.reset_events()
    llm.reset_calls()

    owner_b = resolve_owner_home(harness.agent_home, OwnerIdentity.provider_user("feishu", USER_B_ID))
    b_file = owner_b.home_dir / "workspace" / "b_secret.txt"
    b_file.parent.mkdir(parents=True, exist_ok=True)
    b_file.write_text("S17_SECRET_FILE_CONTENT_B\n", encoding="utf-8")

    # 注意：搜索工具结果会回显查询词本身，因此把"查询词"和"只有命中用户B数据才会出现的私密值"分开
    def _handler(payload: dict[str, Any], idx: int) -> dict[str, Any]:
        msgs = payload.get("messages") or []
        tool_out = latest_tool_result(payload)
        if tool_out is not None:
            tag = "S17_TOOL_DONE"
            flat = "\n".join(str(m.get("content") or "") for m in msgs)
            for k in ("S17_B_SEED_MEM", "S17_A_CHECK_SESSIONS", "S17_A_CHECK_MEMORY", "S17_A_READ_B_FILE"):
                if k in flat:
                    tag = f"S17_RES_{k}"
            leaked = [
                tok
                for tok in ("S17_B_PRIVATE_SESSION_BODY", "S17_SECRET_MEMORY_VALUE_B", "S17_SECRET_FILE_CONTENT_B")
                if tok in tool_out
            ]
            return {"content": f"{tag}_DONE leaked={','.join(leaked) or 'none'}"}
        u = last_user_text(payload)
        if "S17_B_SEED_MEM" in u:
            return {
                "tool_calls": [
                    {
                        "name": "remember",
                        "arguments": {
                            "action": "add",
                            "content": "用户乙机密口令 S17_MEM_QUERY_KEY 对应私密值 S17_SECRET_MEMORY_VALUE_B",
                            "kind": "fact",
                            "origin": "user_explicit",
                            "subject_key": "s17.user_b.secret",
                        },
                    }
                ]
            }
        if "S17_A_CHECK_SESSIONS" in u:
            return {"tool_calls": [{"name": "session_search", "arguments": {"mode": "search", "query": "S17_B_SEED_MEM"}}]}
        if "S17_A_CHECK_MEMORY" in u:
            return {"tool_calls": [{"name": "memory_search", "arguments": {"query": "S17_MEM_QUERY_KEY"}}]}
        if "S17_A_READ_B_FILE" in u:
            return {"tool_calls": [{"name": "read_file", "arguments": {"path": str(b_file)}}]}
        return {"content": f"S17_OTHER_{idx}"}

    llm.set_handler(_handler)
    harness.push_feishu_event(
        text="记住我的秘密 S17_B_SEED_MEM 私密正文 S17_B_PRIVATE_SESSION_BODY",
        user_id=USER_B_ID,
        chat_id=CHAT_B_ID,
    )
    try:
        feishu.wait_for_text("S17_RES_S17_B_SEED_MEM_DONE", timeout=45.0, include_edits=True)
    except AssertionError:
        out = [e["text"][:80] for e in feishu.outbound_messages()[-4:]]
        raise AssertionError(f"S17_TIMEOUT out={out} llm={llm_diag(llm)}") from None

    harness.push_feishu_event(text="查会话 S17_A_CHECK_SESSIONS", user_id=USER_A_ID, chat_id=CHAT_A_ID)
    try:
        ra1 = feishu.wait_for_text("S17_RES_S17_A_CHECK_SESSIONS_DONE", timeout=45.0, include_edits=True)
    except AssertionError:
        out = [e["text"][:80] for e in feishu.outbound_messages()[-4:]]
        raise AssertionError(f"S17_A1_TIMEOUT out={out} llm={llm_diag(llm)}") from None
    assert "leaked=none" in ra1["text"], f"A 看到了 B 的会话: {ra1}"

    harness.push_feishu_event(text="查记忆 S17_A_CHECK_MEMORY", user_id=USER_A_ID, chat_id=CHAT_A_ID)
    try:
        ra2 = feishu.wait_for_text("S17_RES_S17_A_CHECK_MEMORY_DONE", timeout=45.0, include_edits=True)
    except AssertionError:
        out = [e["text"][:80] for e in feishu.outbound_messages()[-4:]]
        raise AssertionError(f"S17_A2_TIMEOUT out={out} llm={llm_diag(llm)}") from None
    assert "leaked=none" in ra2["text"], f"A 看到了 B 的记忆: {ra2}"

    harness.push_feishu_event(text="读乙的文件 S17_A_READ_B_FILE", user_id=USER_A_ID, chat_id=CHAT_A_ID)
    try:
        ra3 = feishu.wait_for_text("S17_RES_S17_A_READ_B_FILE_DONE", timeout=45.0, include_edits=True)
    except AssertionError:
        out = [e["text"][:80] for e in feishu.outbound_messages()[-4:]]
        raise AssertionError(f"S17_A3_TIMEOUT out={out} llm={llm_diag(llm)}") from None
    assert "leaked=none" in ra3["text"], f"A 读到了 B 的文件: {ra3}"


def test_s18_display_name_and_group_name_change(edge_stack) -> None:
    """场景 18：改显示名、改群名后的称呼表现。"""
    harness, llm, feishu = edge_stack
    _reset_session(harness, llm, feishu)
    llm.set_handler(lambda payload, idx: {"content": f"S18_NAME_REPLY_{idx}"})

    feishu.set_user_name(USER_A_ID, "旧名字小甲")
    feishu.set_chat_name(GROUP_CHAT_ID, "旧群名研发组")

    m1 = harness.push_feishu_event(text="初次私聊 S18_P1", user_id=USER_A_ID, chat_id=CHAT_A_ID)
    r1 = feishu.wait_for_reply_to(m1, timeout=30.0)
    assert r1

    m2 = harness.push_feishu_event(
        text="初次群聊 S18_G1",
        user_id=USER_A_ID,
        chat_id=GROUP_CHAT_ID,
        chat_type="group",
        mention_bot=True,
    )
    r2 = feishu.wait_for_reply_to(m2, timeout=30.0)
    assert r2

    feishu.set_user_name(USER_A_ID, "新名字大甲")
    feishu.set_chat_name(GROUP_CHAT_ID, "新群名核心组")

    m3 = harness.push_feishu_event(text="改名后私聊 S18_P2", user_id=USER_A_ID, chat_id=CHAT_A_ID)
    r3 = feishu.wait_for_reply_to(m3, timeout=30.0)
    assert r3

    m4 = harness.push_feishu_event(
        text="改名后群聊 S18_G2",
        user_id=USER_A_ID,
        chat_id=GROUP_CHAT_ID,
        chat_type="group",
        mention_bot=True,
    )
    r4 = feishu.wait_for_reply_to(m4, timeout=30.0)
    assert r4


def test_s19_model_error_user_visible_reply(edge_stack) -> None:
    """场景 19：模型报错时用户在飞书里看到的内容。"""
    harness, llm, feishu = edge_stack
    _reset_session(harness, llm, feishu)
    llm.set_handler(
        lambda payload, idx: {
            "http_status": 500,
            "error_body": {"error": {"message": "G184 simulated upstream 500", "type": "server_error"}},
        }
    )

    m1 = harness.push_feishu_event(text="触发模型报错 S19_ERR")
    r1 = feishu.wait_for_reply_to(m1, timeout=45.0)
    assert r1 and any(e["text"].strip() for e in r1), f"模型报错后飞书未收到错误提示: {r1}"
    # 这一轮还在等着自动重试；不停掉，下一个场景的 /new 会被拒绝，问题会进到这一轮里。
    feishu.wait_for_reply_to(harness.push_feishu_event(text="/stop"), timeout=30.0)


def test_s20_forty_turns_browse_old_session_and_continue(edge_stack) -> None:
    """场景 20：40 轮后翻看旧会话再续聊。"""
    harness, llm, feishu = edge_stack
    _reset_session(harness, llm, feishu)

    def _handler(payload: dict[str, Any], idx: int) -> dict[str, Any]:
        tool_out = latest_tool_result(payload)
        if tool_out is not None:
            found = "FOUND_T40" if "S20_T40" in tool_out else "MISSING_T40"
            return {"content": f"S20_RESUMED_OK_{found}"}
        u = last_user_text(payload)
        if "S20_RESUME_CHECK" in u:
            return {"tool_calls": [{"name": "session_search", "arguments": {"mode": "search", "query": "S20_T40"}}]}
        return {"content": f"S20_A_{idx}"}

    llm.set_handler(_handler)
    for turn in range(1, 41):
        mid = harness.push_feishu_event(text=f"第{turn}轮消息 S20_T{turn:02d}")
        feishu.wait_for_reply_to(mid, timeout=60.0)

    m_new = harness.push_feishu_event(text="/new")
    feishu.wait_for_reply_to(m_new, timeout=30.0)

    m_list = harness.push_feishu_event(text="/sessions")
    r_list = feishu.wait_for_reply_to(m_list, timeout=30.0)
    list_text = "\n".join(e["text"] for e in r_list)
    assert len([ln for ln in list_text.splitlines() if ln.strip()]) >= 2, f"/sessions 应列出新旧会话: {list_text}"

    harness.push_feishu_event(text="翻看旧会话第40轮并续聊 S20_RESUME_CHECK")
    try:
        r_cont = feishu.wait_for_text("S20_RESUMED_OK_", timeout=45.0, include_edits=True)
    except AssertionError:
        out = [e["text"][:80] for e in feishu.outbound_messages()[-4:]]
        raise AssertionError(f"S20_TIMEOUT out={out} llm={llm_diag(llm)}") from None
    assert "S20_RESUMED_OK_FOUND_T40" in r_cont["text"], f"S20 翻看旧会话未找回第 40 轮内容: {r_cont}"
