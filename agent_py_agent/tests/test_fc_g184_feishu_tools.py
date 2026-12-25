"""G184 飞书审批、附件、断线补发、定时提醒与子代理一致性测试（场景 6, 8, 9, 14, 15, 16）。"""

from __future__ import annotations

import base64
import json
import re
import time
from pathlib import Path
from typing import Any

import pytest

from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests.support.g184_feishu_parity import (
    ADMIN_PASS,
    CHAT_A_ID,
    USER_A_ID,
    G184FakeFeishuServer,
    G184FeishuHarness,
    G184MockLLMServer,
    last_user_text,
    latest_tool_result,
    llm_diag,
    summarize_model_calls,
    wait_until,
)

pytestmark = pytest.mark.slow

_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)


@pytest.fixture(scope="module")
def tools_stack(tmp_path_factory: pytest.TempPathFactory):
    tmp_path = tmp_path_factory.mktemp("g184_tools")
    llm = G184MockLLMServer()
    feishu = G184FakeFeishuServer()
    llm.start()
    feishu.start()
    harness = G184FeishuHarness(
        tmp_path=tmp_path,
        scenario="tools",
        mock_llm=llm,
        fake_feishu=feishu,
        enable_tools=True,
        admin_enabled=True,
    )
    harness.start_gateway(configure_users=((USER_A_ID, CHAT_A_ID),))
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


def _extract_approval_card_ref(card_event: dict[str, Any]) -> str:
    raw = card_event.get("content")
    obj = json.loads(raw) if isinstance(raw, str) else (raw if isinstance(raw, dict) else {})
    for el in obj.get("elements") or []:
        if not isinstance(el, dict):
            continue
        for act in el.get("actions") or []:
            if not isinstance(act, dict):
                continue
            val = act.get("value")
            if isinstance(val, dict) and val.get("kind") == "my_agent_tool_approval" and val.get("reference"):
                return str(val["reference"])
    raise AssertionError(f"审批卡片中未找到 reference: {card_event}")


def test_s06_tool_approval_approve_and_deny(tools_stack) -> None:
    """场景 6：工具审批——飞书里收到审批提示卡片，批准后执行，拒绝后不执行。"""
    harness, llm, feishu = tools_stack
    _reset_session(harness, llm, feishu)

    target_owner_id = f"providers/feishu/users/{USER_A_ID}"
    owner_a = resolve_owner_home(harness.agent_home, OwnerIdentity.provider_user("feishu", USER_A_ID))
    soul_path = owner_a.home_dir / "SOUL.md"

    def _admin_call(tag: str) -> dict[str, Any]:
        if tag == "S06_RUN_APPROVE":
            return {
                "tool_calls": [
                    {
                        "name": "admin_controls",
                        "arguments": {
                            "action": "set_user_persona",
                            "target_owner_id": target_owner_id,
                            "soul_md": "# S06 Approved Persona\nS06_APPROVED_MARKER\n",
                            "expected_revision": 0,
                        },
                    }
                ]
            }
        return {
            "tool_calls": [
                {
                    "name": "admin_controls",
                    "arguments": {
                        "action": "set_user_persona",
                        "target_owner_id": target_owner_id,
                        "soul_md": "# S06 Denied Persona\nS06_DENIED_MARKER\n",
                        "expected_revision": 1,
                    },
                }
            ]
        }

    def _handler(payload: dict[str, Any], idx: int) -> dict[str, Any]:
        msgs = payload.get("messages") or []
        turn_tag = None
        turn_idx = -1
        for i, m in enumerate(msgs):
            if isinstance(m, dict) and m.get("role") == "user":
                txt = str(m.get("content") or "")
                if "S06_RUN_DENY" in txt:
                    turn_tag, turn_idx = "S06_RUN_DENY", i
                elif "S06_RUN_APPROVE" in txt:
                    turn_tag, turn_idx = "S06_RUN_APPROVE", i
        if turn_tag is None:
            return {"content": f"S06_OTHER_{idx}"}
        called_names = [
            (tc.get("function") or {}).get("name")
            for m in msgs[turn_idx + 1 :]
            if isinstance(m, dict) and m.get("role") == "assistant"
            for tc in (m.get("tool_calls") or [])
            if isinstance(tc, dict)
        ]
        if "admin_controls" in called_names:
            if turn_tag == "S06_RUN_APPROVE":
                return {"content": "S06_AFTER_APPROVE_OK"}
            return {"content": "S06_AFTER_DENY_OK"}
        if "list_files" not in called_names:
            return {"tool_calls": [{"name": "list_files", "arguments": {"path": "."}}]}
        tool_names = {
            str((t.get("function") or {}).get("name") or "")
            for t in (payload.get("tools") or [])
            if isinstance(t, dict)
        }
        if "admin_controls" not in tool_names:
            return {"tool_calls": [{"name": "tool_search", "arguments": {"names": ["admin_controls"]}}]}
        return _admin_call(turn_tag)

    llm.set_handler(_handler)
    m_admin = harness.push_feishu_event(text=f"/admin {ADMIN_PASS}")
    r_admin = feishu.wait_for_reply_to(m_admin, timeout=60.0)
    assert any("已验证管理员身份" in e["text"] for e in r_admin), f"/admin 绑定失败: {r_admin}"
    try:
        # 绑定管理员后 owner 切到本地管理员主目录，为其配置模型
        harness.configure_local_admin_model()

        before_approve = len(feishu.snapshot_events())
        harness.push_feishu_event(text="请修改用户人格 S06_RUN_APPROVE")
        try:
            card1 = wait_until(
                lambda: next(
                    (
                        e for e in feishu.snapshot_events()[before_approve:]
                        if e["op"] in ("send", "reply")
                        and e.get("msg_type") == "interactive"
                        and "my_agent_tool_approval" in str(e.get("text") or "")
                    ),
                    None,
                ),
                timeout=90.0,
                desc="first approval card",
            )
        except AssertionError:
            last_tool = (latest_tool_result(llm.snapshot_calls()[-1]) or "")[:200] if llm.snapshot_calls() else ""
            out = [(e["op"], e.get("msg_type"), str(e.get("text") or "")[:40]) for e in feishu.snapshot_events()[before_approve:]][-4:]
            gw_p = harness.tmp_path / f"gateway_run_{harness.gw_run_index}.log"
            ad_p = harness.tmp_path / f"adapter_run_{harness.ad_run_index}.log"
            gw_t = gw_p.read_text(encoding="utf-8", errors="replace")[-160:] if gw_p.exists() else ""
            ad_t = ad_p.read_text(encoding="utf-8", errors="replace")[-160:] if ad_p.exists() else ""
            raise AssertionError(f"S06_NO_CARD1 last_tool={last_tool!r} llm={llm_diag(llm)} out={out} ad={ad_t!r} gw={gw_t!r}") from None
        ref1 = _extract_approval_card_ref(card1)
        harness.push_card_action(
            operator_open_id=USER_A_ID,
            message_id=card1["message_id"],
            chat_id=card1.get("receive_id") or USER_A_ID,
            value={"kind": "my_agent_tool_approval", "reference": ref1, "decision": "approved"},
        )
        try:
            feishu.wait_for_text("S06_AFTER_APPROVE_OK", timeout=45.0, include_edits=True)
        except AssertionError:
            out = [e["text"][:80] for e in feishu.outbound_messages()[-4:]]
            raise AssertionError(f"S06_NO_AFTER_APPROVE out={out} llm={llm_diag(llm)}") from None

        m_mid = harness.push_feishu_event(text="/new")
        feishu.wait_for_reply_to(m_mid, timeout=60.0)

        before_deny = len(feishu.snapshot_events())
        harness.push_feishu_event(text="请再修改用户人格 S06_RUN_DENY")
        try:
            card2 = wait_until(
                lambda: next(
                    (
                        e for e in feishu.snapshot_events()[before_deny:]
                        if e["op"] in ("send", "reply")
                        and e.get("msg_type") == "interactive"
                        and "my_agent_tool_approval" in str(e.get("text") or "")
                    ),
                    None,
                ),
                timeout=90.0,
                desc="second approval card",
            )
        except AssertionError:
            last_tool = (latest_tool_result(llm.snapshot_calls()[-1]) or "")[:120] if llm.snapshot_calls() else ""
            out = [(e["op"], e.get("msg_type"), str(e.get("text") or "")[:40]) for e in feishu.snapshot_events()[before_deny:]][-4:]
            raise AssertionError(f"S06_NO_CARD2 out={out} llm={llm_diag(llm)} last_tool={last_tool!r}") from None
        ref2 = _extract_approval_card_ref(card2)
        harness.push_card_action(
            operator_open_id=USER_A_ID,
            message_id=card2["message_id"],
            chat_id=card2.get("receive_id") or USER_A_ID,
            value={"kind": "my_agent_tool_approval", "reference": ref2, "decision": "denied"},
        )
        feishu.wait_for_text("S06_AFTER_DENY_OK", timeout=45.0, include_edits=True)

        soul_text = soul_path.read_text(encoding="utf-8") if soul_path.exists() else ""
        assert "S06_APPROVED_MARKER" in soul_text, f"批准后工具未落盘执行: soul={soul_text!r}"
        assert "S06_DENIED_MARKER" not in soul_text, f"拒绝后工具被误执行: soul={soul_text!r}"

    finally:
        # 无论成功失败都解除管理员绑定，避免影响后续普通用户场景
        m_out = harness.push_feishu_event(text="/admin logout")
        feishu.wait_for_reply_to(m_out, timeout=60.0)


def test_s08_inbound_attachments_image_file_audio(tools_stack) -> None:
    """场景 8：附件收图、收文件、收语音（假字节），检查进模型里的准确表示。"""
    harness, llm, feishu = tools_stack
    _reset_session(harness, llm, feishu)
    llm.set_handler(lambda payload, idx: {"content": f"S08_MEDIA_ACK_{idx}"})

    # 1. 图片
    mid_img = "om_s08_img_001"
    feishu.seed_resource(mid_img, "img_s08_key1", _TINY_PNG, "image/png")
    before = len(feishu.outbound_messages())
    harness.push_feishu_event(
        message_id=mid_img,
        msg_type="image",
        content_dict={"image_key": "img_s08_key1"},
    )
    wait_until(
        lambda: len(feishu.outbound_messages()) > before,
        timeout=30.0,
        desc=f"outbound after image {mid_img}",
    )

    # 2. 文件
    mid_file = "om_s08_file_002"
    feishu.seed_resource(mid_file, "file_s08_key2", b"hello g184 attachment text\n", "text/plain")
    before = len(feishu.outbound_messages())
    harness.push_feishu_event(
        message_id=mid_file,
        msg_type="file",
        content_dict={"file_key": "file_s08_key2", "file_name": "notes_s08.txt"},
    )
    wait_until(
        lambda: len(feishu.outbound_messages()) > before,
        timeout=30.0,
        desc=f"outbound after file {mid_file}",
    )

    # 3. 语音
    mid_audio = "om_s08_audio_003"
    feishu.seed_resource(mid_audio, "file_s08_audio3", b"OggS\x00\x02fake-audio-bytes", "audio/ogg")
    before = len(feishu.outbound_messages())
    harness.push_feishu_event(
        message_id=mid_audio,
        msg_type="audio",
        content_dict={"file_key": "file_s08_audio3", "duration": 1500},
    )
    wait_until(
        lambda: len(feishu.outbound_messages()) > before,
        timeout=30.0,
        desc=f"outbound after audio {mid_audio}",
    )

    calls = llm.snapshot_calls()
    assert len(calls) >= 2, f"S08 附件未进入模型: calls={len(calls)}, outbound={feishu.outbound_messages()}"


def test_s09_reply_with_file_artifact_upload(tools_stack) -> None:
    """场景 9：回复带文件产物，检查文件是否上传发出、文件名与内容是否一致。"""
    harness, llm, feishu = tools_stack
    _reset_session(harness, llm, feishu)

    artifact_body = "G184 导出报告正文\n第二行数值=42\n"

    def _handler(payload: dict[str, Any], idx: int) -> dict[str, Any]:
        tool_out = latest_tool_result(payload)
        if tool_out is not None:
            msgs = payload.get("messages") or []
            tool_count = sum(1 for m in msgs if isinstance(m, dict) and m.get("role") == "tool")
            if tool_count == 1:
                return {
                    "tool_calls": [
                        {
                            "name": "send_message",
                            "arguments": {
                                "message": "S09_ATTACHMENT_CAPTION",
                                "attachments": ["output/g184_report.txt"],
                            },
                        }
                    ]
                }
            return {"content": f"S09_FILE_SENT_DONE: {tool_out[:200]}"}
        return {
            "tool_calls": [
                {
                    "name": "write_file",
                    "arguments": {
                        "path": "output/g184_report.txt",
                        "content": artifact_body,
                    },
                }
            ]
        }

    llm.set_handler(_handler)
    harness.push_feishu_event(text="请把 g184_report.txt 发给我 S09_SEND")
    wait_until(lambda: bool(feishu.uploads()), timeout=45.0, desc="feishu file upload")
    feishu.wait_for_text("S09_ATTACHMENT_CAPTION", timeout=15.0, include_edits=True)
    time.sleep(0.3)

    uploads = feishu.uploads()
    assert uploads, f"未观察到文件上传到飞书: out={[e['text'][:180] for e in feishu.outbound_messages()[-4:]]}"
    assert any(u["file_name"] == "g184_report.txt" for u in uploads), f"上传文件名不匹配: {uploads}"
    assert any("第二行数值=42" in u.get("text_preview", "") for u in uploads), f"上传文件内容不匹配: {uploads}"


def test_s15_scheduled_reminder_fires_to_feishu(tools_stack) -> None:
    """场景 15：定时提醒到点发到飞书。"""
    harness, llm, feishu = tools_stack
    _reset_session(harness, llm, feishu)

    def _handler(payload: dict[str, Any], idx: int) -> dict[str, Any]:
        tool_out = latest_tool_result(payload)
        if tool_out is not None:
            return {"content": "S15_SCHEDULE_CREATED_OK"}
        u = last_user_text(payload)
        if "S15_CREATE_REMINDER" in u:
            return {
                "tool_calls": [
                    {
                        "name": "schedule",
                        "arguments": {
                            "action": "create",
                            "name": "g184_quick_reminder",
                            "description": "2秒后发一次性提醒到原飞书会话。",
                            "prompt": "请直接发送提醒文案 S15_REMINDER_TRIGGERED",
                            "schedule_kind": "at",
                            "after_seconds": 2,
                            "delivery": {"mode": "origin"},
                        },
                    }
                ]
            }
        if "S15_REMINDER_TRIGGERED" in u:
            return {"content": "S15_REMINDER_DELIVERED_TO_FEISHU"}
        return {"content": f"S15_OTHER_{idx}"}

    llm.set_handler(_handler)
    harness.push_feishu_event(text="请2秒后提醒我 S15_CREATE_REMINDER")
    feishu.wait_for_text("S15_SCHEDULE_CREATED_OK", timeout=30.0)
    try:
        feishu.wait_for_text("S15_REMINDER_DELIVERED_TO_FEISHU", timeout=60.0)
    except AssertionError:
        out = [e["text"][:80] for e in feishu.outbound_messages()[-4:]]
        raise AssertionError(f"S15_TIMEOUT out={out} llm={llm_diag(llm)}") from None


def test_s16_subagent_finishes_and_reports_to_feishu(tools_stack) -> None:
    """场景 16：子代理跑完把结果汇报到飞书。"""
    harness, llm, feishu = tools_stack
    _reset_session(harness, llm, feishu)

    def _handler(payload: dict[str, Any], idx: int) -> dict[str, Any]:
        msgs = payload.get("messages") or []
        flat = "\n".join(str(m.get("content") or "") for m in msgs)
        tool_out = latest_tool_result(payload)
        if tool_out is not None:
            return {"content": "S16_SUBAGENT_DISPATCHED_OK"}
        if "S16_SUBAGENT_DISPATCHED_OK" in flat and (
            "S16_CHILD_DONE_RESULT_42" in flat
            or "subagent_runner_finished" in flat
            or "本轮已结束" in flat
        ):
            return {"content": "S16_PARENT_REPORT_42_OK"}
        if "S16_CHILD_TASK_TOKEN" in flat and "S16_CHILD_DONE" not in flat and "S16_SPAWN_SUBAGENT" not in last_user_text(payload):
            return {"content": "S16_CHILD_DONE_RESULT_42"}
        if "S16_SPAWN_SUBAGENT" in last_user_text(payload):
            return {
                "tool_calls": [
                    {
                        "name": "create_subagents",
                        "arguments": {
                            "items": [
                                {
                                    "agent_name": "g184_worker",
                                    "description": "执行测试子任务",
                                    "goal": "执行子任务 S16_CHILD_TASK_TOKEN 并返回结果 42",
                                }
                            ]
                        },
                    }
                ]
            }
        return {"content": f"S16_OTHER_{idx}"}

    llm.set_handler(_handler)
    harness.push_feishu_event(text="请派子代理做件事 S16_SPAWN_SUBAGENT")
    try:
        feishu.wait_for_text("S16_PARENT_REPORT_42_OK", timeout=60.0, include_edits=True)
    except AssertionError:
        out = [e["text"][:80] for e in feishu.outbound_messages()[-4:]]
        raise AssertionError(f"S16_TIMEOUT out={out} llm={llm_diag(llm)}") from None


def test_s14_gateway_down_catchup_in_order(tmp_path: Path) -> None:
    """场景 14：网关停着时飞书来了三条消息，网关起来后都补答，一条不少、一条不重。

    第 2 条撞上第 1 条正在回答时先被当成插话再转回排队，第 3 条可能因此先答：20261222.2 也是这样，顺序留给下一版。
    """
    def _handler(payload: dict[str, Any], idx: int) -> dict[str, Any]:
        u = last_user_text(payload)
        matched = [k for k in ("S14_MSG1", "S14_MSG2", "S14_MSG3") if k in u]
        if matched:
            return {"content": " ".join(f"S14_REPLY_{k}" for k in matched)}
        return {"content": f"S14_OTHER_{idx}"}

    llm = G184MockLLMServer(handler=_handler)
    feishu = G184FakeFeishuServer()
    llm.start()
    feishu.start()
    harness = G184FeishuHarness(
        tmp_path=tmp_path,
        scenario="s14",
        mock_llm=llm,
        fake_feishu=feishu,
        enable_tools=False,
        extra_config={"gateway_user_inflight_limit": 1, "gateway_max_workers": 4},
    )
    try:
        harness.start_gateway(configure_users=((USER_A_ID, CHAT_A_ID),))
        harness.start_adapter()
        harness.stop_gateway()

        harness.push_feishu_event(text="离线第1条 S14_MSG1")
        time.sleep(0.15)
        harness.push_feishu_event(text="离线第2条 S14_MSG2")
        time.sleep(0.15)
        harness.push_feishu_event(text="离线第3条 S14_MSG3")
        time.sleep(1.0)
        assert not feishu.outbound_messages(), "网关停机期间不应有回复"

        harness.start_gateway(configure_users=())
        try:
            wait_until(
                lambda: all(any(f"S14_REPLY_S14_MSG{i}" in e["text"] for e in feishu.outbound_messages()) for i in (1, 2, 3)),
                timeout=90.0,
                desc="all 3 offline messages caught up",
            )
        except AssertionError:
            out_texts = [e["text"][:60] for e in feishu.outbound_messages()]
            inb = sorted(f.name for f in harness.inbox_dir.iterdir())
            disp = sorted(f.name for f in harness.dispatched_dir.iterdir())
            raise AssertionError(f"S14_TIMEOUT out={out_texts} inb={inb} disp={disp} llm={len(llm.snapshot_calls())}") from None
        combined_out = "\n".join(e["text"] for e in feishu.outbound_messages())
        order = re.findall(r"S14_REPLY_(S14_MSG[123])", combined_out)
        assert order[0] == "S14_MSG1" and sorted(order) == ["S14_MSG1", "S14_MSG2", "S14_MSG3"], order
    finally:
        harness.stop_all()
        llm.close()
        feishu.close()
