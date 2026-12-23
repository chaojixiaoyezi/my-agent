"""G084: 额度耗尽/断供截断回合的历史持久化、回放、终态投影与 1208 兼容回归。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import gateway_model_observation as obs
from agent_py_agent.agent.backends import get_backend
from agent_py_agent.agent.conversation.background_history import BackgroundTurnHistory
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_model_observation import ForegroundSupplyUnavailable
from agent_py_agent.agent.gateway_parts import (
    _process_gateway_requests,
    gateway_paths,
)
from agent_py_agent.agent.gateway_parts.client_service import read_gateway_client_history
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.http_handlers import _public_result
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.request_history import (
    GatewayAssistantTurn,
    _queue_gateway_conversation_repair,
    repair_gateway_conversation_messages,
)
from agent_py_agent.agent.gateway_parts.response_renderer import (
    project_gateway_result_for_delivery,
    project_gateway_run_terminal_outcome,
    read_gateway_terminal_envelope_report,
)
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
from agent_py_agent.agent.turn_end import normalize_turn_end_reason, result_turn_end_reason
from agent_py_agent.cli.chat_parts.tui_worker_paths import _gateway_outcome
from agent_py_agent.tests.kept_helpers import kept_json
from agent_py_agent.tests.test_model_profiles import add

_ALLOWED_ASSISTANT_METADATA_KEYS = frozenset(
    {
        "conversation_request_id",
        "gateway_request_id",
        "delivery_artifacts",
        "assistant_part_id",
        "gateway_execution_attempt_id",
        "operation_verification",
        "terminal_tool_fold",
        "canonical_native_messages",
        "turn_end_reason",
        "background_transcript_request_id",
        "background_display_turn",
        "host_notices",
        "repair",
        "gateway_repair_queued_at_ns",
    }
)


def _setup_agent(tmp_path: Path, *, channel: str, conversation_id: str, user_id: str):
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            my_agent_home=str(tmp_path / "home"),
            prompt_files=[],
            enable_tools=False,
            stream_enabled=False,
            gateway_per_user_owner_scoping=False,
        ),
        tmp_path / "ws",
    )
    agent.backend = get_backend("echo", agent.config)
    paths = gateway_paths(agent)
    for folder in (paths.inbox, paths.processing, paths.done, paths.failed, paths.responses, paths.terminal):
        folder.mkdir(parents=True, exist_ok=True)
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": user_id,
            "channel": channel,
            "channel_conversation_id": conversation_id,
            "channel_user_id": user_id,
        }
    )
    profile_key, _ = add(agent, model_name="春风", model_context_window_tokens=250_000)
    execute_model_profile_operation(agent, "select", {"profile_id": profile_key}, thread_id=thread.thread_id)
    return agent, paths, thread


def _enqueue_and_run_quota_turn(
    agent: SimpleAgent,
    paths,
    *,
    request_id: str,
    channel: str,
    user_id: str,
    conversation_id: str,
    rich_transcript: bool,
    monkeypatch,
    outage_body: str,
) -> dict:
    def raise_neutral_outage(_self, _agent):
        raise ForegroundSupplyUnavailable(outage_body)

    monkeypatch.setattr(obs.ForegroundSupply, "before_probe", raise_neutral_outage)
    source = "cli_chat" if channel == "chat" else f"http:{channel}"
    payload = {
        "id": request_id,
        "request_id": request_id,
        "kind": "ask",
        "prompt": "查看今日摘要",
        "goal": "查看今日摘要",
        "source": source,
        "user_id": user_id,
        "metadata": {
            "user_id": user_id,
            "channel": channel,
            "channel_conversation_id": conversation_id,
            "message_id": f"msg-{request_id}",
        },
        "conversation": {
            "channel": channel,
            "channel_conversation_id": conversation_id,
            "channel_user_id": user_id,
            "canonical_user_id": user_id,
        },
        "client_capabilities": {"rich_transcript": rich_transcript},
    }
    write_json_file_atomic(paths.inbox / f"{request_id}.json", payload)
    processed = _process_gateway_requests(agent, paths)
    assert processed == 1
    return kept_json(paths.responses / f"{request_id}.json")


def test_evidence_c_quota_cut_dto_persists_unfinished_and_never_titles_turn_completed() -> None:
    """证据 C：ForegroundSupplyUnavailable 经持久投影后不得变成 interrupted/completed/回合完成，且不依赖文案猜测。"""
    for body in ("这条消息还没处理", "普通状态告知正文，不含任何额度或失败关键词。"):
        result = ForegroundSupplyUnavailable(body).host_result()
        wire = project_gateway_run_terminal_outcome(
            result,
            public_response=result.response,
            channel_delivery={"content": result.response},
        )
        history = BackgroundTurnHistory("synthetic-thread", "", "bg-main:synthetic-thread:req-1")
        history.finish()
        metadata = GatewayAssistantTurn(
            end_reason=result_turn_end_reason(result),
            gateway_status=wire["status"],
            display_snapshot=history.snapshot(),
        ).metadata()
        payload = metadata["background_display_turn"]["events"][-1]["payload"]

        assert normalize_turn_end_reason("unfinished") == "unfinished"
        assert result_turn_end_reason(result) == "unfinished"
        assert wire["turn_end_reason"] == "unfinished"
        assert wire["status_phase"] == "unfinished"
        assert wire["status_message"] == "未完成"
        assert metadata["turn_end_reason"] == "unfinished"
        assert payload["display"]["status"] == "unfinished"
        assert payload["title"] == "回合结束"
        assert payload["title"] != "回合完成"
        assert "未完成于" in payload["text"]
        assert "· 完成于 " not in payload["text"]


@pytest.mark.parametrize(
    ("channel", "user_id", "conversation_id", "rich_transcript"),
    [
        ("chat", "local-agent", "g084-chat-session", True),
        ("feishu", "ou_feishu_user", "oc_feishu_chat_plain", False),
        ("feishu", "ou_feishu_user", "oc_feishu_chat_rich", True),
    ],
)
def test_gateway_replay_and_terminal_projection_share_unfinished_judgment_for_tui_and_feishu(
    tmp_path: Path,
    monkeypatch,
    channel: str,
    user_id: str,
    conversation_id: str,
    rich_transcript: bool,
) -> None:
    """真实 Gateway 回合与历史回放在 TUI(chat) 与飞书(feishu) 共享同一结构化 unfinished 判定，存储不加新字段。"""
    agent, paths, thread = _setup_agent(
        tmp_path,
        channel=channel,
        conversation_id=conversation_id,
        user_id=user_id,
    )
    neutral_body = "中性告知文本：服务稍后继续。"
    request_id = f"req-{channel}-{int(rich_transcript)}"
    response = _enqueue_and_run_quota_turn(
        agent,
        paths,
        request_id=request_id,
        channel=channel,
        user_id=user_id,
        conversation_id=conversation_id,
        rich_transcript=rich_transcript,
        monkeypatch=monkeypatch,
        outage_body=neutral_body,
    )

    terminal_report = read_gateway_terminal_envelope_report(
        paths.terminal / f"{request_id}.json",
        request_id=request_id,
    )
    assert terminal_report.load_error is None
    envelope = terminal_report.payload
    assert envelope["status_phase"] == "unfinished"
    assert envelope["status_message"] == "未完成"

    public_res = _public_result(envelope["terminal_response"])
    delivered = project_gateway_result_for_delivery(response)
    for projected in (public_res, delivered):
        assert projected["turn_end_reason"] == "unfinished"
        assert projected["status_phase"] == "unfinished"
        assert projected["status_message"] == "未完成"
        assert projected["response"] == neutral_body

    ctx = SimpleNamespace(
        cfg=SimpleNamespace(state_lock=threading.Lock(), last_token_estimate_ref=[0]),
        job=SimpleNamespace(show_prompt=False),
    )
    _text, _recorded, tui_summary = _gateway_outcome(ctx, public_res)
    assert tui_summary.work_pending is True
    assert tui_summary.ok is False

    page = agent.conversation_store.messages.history_page_report(thread.thread_id, limit=16)
    assert not page.errors
    assistant_rows = [row for row in page.rows if row.role == "assistant"]
    assert len(assistant_rows) == 1
    meta = assistant_rows[0].metadata
    assert set(meta).issubset(_ALLOWED_ASSISTANT_METADATA_KEYS)
    assert meta["turn_end_reason"] == "unfinished"

    replay = read_gateway_client_history(
        agent,
        scope=GatewayControlScope(user_id=user_id, channel=channel, conversation_id=conversation_id),
        max_turns=10,
    )
    assert replay.ok is True
    timing_events = [
        ev for ev in replay.display_events
        if isinstance(ev.get("payload"), dict) and ev["payload"].get("source_kind") == "turn_timing"
    ]
    for ev in replay.display_events:
        payload = ev.get("payload")
        if isinstance(payload, dict):
            assert payload.get("title") != "回合完成"
    if rich_transcript:
        assert len(timing_events) == 1
        tp = timing_events[0]["payload"]
        assert tp["display"]["status"] == "unfinished"
        assert tp["title"] == "回合结束"
        assert "未完成于" in tp["text"]
        assert "· 完成于 " not in tp["text"]


def test_deferred_repair_and_release_1208_compat_read_persisted_unfinished_turn(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """延迟补交(repair)保持同一 unfinished 元数据，且 1208 发布版读取持久化会话库不崩溃、不显示回合完成。"""
    agent, paths, thread = _setup_agent(
        tmp_path,
        channel="chat",
        conversation_id="g084-1208-compat",
        user_id="local-agent",
    )
    request_id = "req-1208-compat"
    _enqueue_and_run_quota_turn(
        agent,
        paths,
        request_id=request_id,
        channel="chat",
        user_id="local-agent",
        conversation_id="g084-1208-compat",
        rich_transcript=True,
        monkeypatch=monkeypatch,
        outage_body="这条消息还没处理",
    )

    # 同时验证延迟 repair 队列写入并回放空正文 unfinished 终态不丢失、不变更存储格式
    repair_history = BackgroundTurnHistory(thread.thread_id, "", f"bg-main:{thread.thread_id}:req-repair")
    repair_history.finish()
    repair_snapshot = {**repair_history.snapshot(), "gateway_request_id": "req-repair"}
    repair_turn = GatewayAssistantTurn(
        native_messages=[{"role": "user", "content": "继续"}],
        end_reason="unfinished",
        gateway_status="done",
        display_snapshot=repair_snapshot,
    )
    assert repair_turn.permits_empty_content() is True
    conv_stub = SimpleNamespace(thread_id=thread.thread_id)
    _queue_gateway_conversation_repair(
        agent,
        {"source": "cli_chat", "metadata": {"channel": "chat"}},
        conv_stub,
        request_id="req-repair",
        role="assistant",
        content="",
        assistant_turn=repair_turn,
    )
    load_errors: list[dict] = []
    repair_gateway_conversation_messages(agent.conversation_store, thread.thread_id, load_errors)
    assert load_errors == []

    rel1208 = os.environ.get("MY_AGENT_RELEASE_1208_EXPORT", "")
    assert rel1208 and Path(rel1208).is_dir(), f"缺少 1208 导出目录: {rel1208!r}"
    store_root = str(agent.conversation_store.storage.root)
    script = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from agent_py_agent.agent.conversation.store import ConversationStore\n"
        "from agent_py_agent.agent.conversation.history_display import conversation_history_display_events\n"
        "from agent_py_agent.agent.turn_end import normalize_turn_end_reason\n"
        "store = ConversationStore(Path(sys.argv[1]), initialize=False)\n"
        "page = store.messages.history_page_report(sys.argv[2], limit=32)\n"
        "assert not page.errors, page.errors\n"
        "events = conversation_history_display_events(page.rows)\n"
        "timings = [e['payload'] for e in events if e.get('payload', {}).get('source_kind') == 'turn_timing']\n"
        "reasons = [r.metadata.get('turn_end_reason') for r in page.rows if r.role == 'assistant']\n"
        "for r in reasons:\n"
        "    _ = normalize_turn_end_reason(r)\n"
        "print(json.dumps({'reasons': reasons, 'titles': [t['title'] for t in timings], "
        "'statuses': [t['display']['status'] for t in timings]}, ensure_ascii=False))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "gil=0", "-c", script, store_root, thread.thread_id],
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONPATH": rel1208},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"1208 读取崩溃: stdout={proc.stdout}\nstderr={proc.stderr}"
    parsed = json.loads(proc.stdout.strip().splitlines()[-1])
    assert parsed["reasons"] == ["unfinished", "unfinished"]
    assert parsed["titles"] == ["回合结束", "回合结束"]
    assert parsed["statuses"] == ["unfinished", "unfinished"]
