"""G031: 前台额度耗尽与模型失联断供时，真实网关回合正文原样保留、不自动重派，且 TUI 尾标显示未完成于。"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from agent_py_agent.agent import gateway_model_observation as obs
from agent_py_agent.agent.backends import get_backend
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import (
    GatewayAskParams,
    _process_gateway_requests,
    gateway_paths,
    request_execution,
    submit_gateway_ask,
)
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
from agent_py_agent.cli.chat_parts.tui_block_renderer import (
    TuiRenderContext,
    render_tui_snapshot,
)
from agent_py_agent.cli.chat_parts.tui_markdown import fragments_text
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime
from agent_py_agent.cli.chat_parts.tui_worker_paths import _gateway_outcome
from agent_py_agent.tests.test_model_profiles import add

QUOTA_EXHAUSTED_BODY = (
    "当前模型的服务额度已用完，这条消息还没处理。额度恢复后，等待中的后台任务会自动继续。"
)


def _setup_gateway_turn_env(tmp_path: Path, session_id: str = "g031-session"):
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            my_agent_home=str(tmp_path / "home"),
            prompt_files=[],
            enable_tools=False,
            stream_enabled=False,
            gateway_per_user_owner_scoping=False,
            provider_transient_turn_resume_max_count=3,
            provider_transient_turn_resume_delays_seconds=(0.0,),
        ),
        tmp_path / "ws",
    )
    agent.backend = get_backend("echo", agent.config)
    paths = gateway_paths(agent)
    for folder in (paths.inbox, paths.processing, paths.done, paths.failed, paths.responses):
        folder.mkdir(parents=True, exist_ok=True)
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "local-agent",
            "channel": "chat",
            "channel_conversation_id": session_id,
            "channel_user_id": "local-agent",
        }
    )
    profile_key, _ = add(
        agent,
        model_name="春风",
        model_context_window_tokens=250_000,
    )
    execute_model_profile_operation(agent, "select", {"profile_id": profile_key}, thread_id=thread.thread_id)
    return agent, paths, session_id


def _execute_gateway_turn_and_count_dispatches(tmp_path: Path, monkeypatch) -> tuple[str, dict, int, int, int]:
    agent, paths, session_id = _setup_gateway_turn_env(tmp_path)
    dispatch_count = 0
    original_handler = request_execution._handle_gateway_request_steps

    def counted_handler(*args, **kwargs):
        nonlocal dispatch_count
        dispatch_count += 1
        return (yield from original_handler(*args, **kwargs))

    monkeypatch.setattr(request_execution, "_handle_gateway_request_steps", counted_handler)
    request_id, _req_path, response_path = submit_gateway_ask(
        paths,
        params=GatewayAskParams(
            prompt="请确认当前进度。",
            save=False,
            chat_session_id=session_id,
            agent=agent,
        ),
    )
    first_round = _process_gateway_requests(agent, paths)
    second_round = _process_gateway_requests(agent, paths)
    response = json.loads(response_path.read_text(encoding="utf-8"))
    return request_id, response, dispatch_count, first_round, second_round


def _render_tui_for_gateway_response(request_id: str, response: dict) -> tuple[object, object, str]:
    runtime = TuiRuntime("session-g031")
    cfg = SimpleNamespace(
        state_lock=threading.Lock(),
        last_token_estimate_ref=[0],
        tui_runtime=runtime,
        stop_event=threading.Event(),
    )
    ctx = SimpleNamespace(cfg=cfg, job=SimpleNamespace(show_prompt=False))
    _text, recorded, summary = _gateway_outcome(ctx, response)
    assert recorded is False

    adapter = runtime.begin_turn(request_id)
    adapter.finalize(summary)
    snapshot = runtime.store.snapshot()
    frame = render_tui_snapshot(snapshot, TuiRenderContext(width=120))
    rendered_lines = [fragments_text(line) for line in frame.transcript_lines if fragments_text(line)]
    timing_lines = [line for line in rendered_lines if line.startswith("✻ ")]
    timing_label = timing_lines[-1] if timing_lines else ""
    return summary, snapshot, timing_label


def test_quota_exhausted_preserves_body_and_does_not_requeue(tmp_path: Path, monkeypatch) -> None:
    """额度耗尽时正文一字不改，且在开启自动续跑配置下只派发 1 次、不会重排续跑。"""
    monkeypatch.setattr(obs, "foreground_outage", lambda _agent: True)
    _req_id, response, dispatch_count, first_round, second_round = _execute_gateway_turn_and_count_dispatches(
        tmp_path, monkeypatch
    )

    assert first_round == 1
    assert second_round == 0
    assert dispatch_count == 1
    assert response["response"] == QUOTA_EXHAUSTED_BODY
    assert response["runtime_source"] == "foreground_supply"
    assert not response.get("provider_transient_resume")
    assert not response.get("restart_resume")


def test_unreachable_model_preserves_body_and_does_not_requeue(tmp_path: Path, monkeypatch) -> None:
    """模型失联（unavailable）走同一 host_result() 时正文原样保留，只派发 1 次、不重排续跑。"""
    fixed_since = time.time() - 60.0

    def trigger_unavailable(self, _agent):
        self.since = fixed_since
        self.original = "春风"
        self.alternate = "秋月"
        self.unavailable()

    monkeypatch.setattr(obs.ForegroundSupply, "before_probe", trigger_unavailable)
    _req_id, response, dispatch_count, first_round, second_round = _execute_gateway_turn_and_count_dispatches(
        tmp_path, monkeypatch
    )

    assert first_round == 1
    assert second_round == 0
    assert dispatch_count == 1
    assert "起连不上模型（春风）和备用模型（秋月），这条消息还没处理，等待中的后台任务会自动重试。" in response["response"]
    assert response["runtime_source"] == "foreground_supply"
    assert not response.get("provider_transient_resume")
    assert not response.get("restart_resume")


def test_quota_exhausted_tui_turn_label_is_unfinished(tmp_path: Path, monkeypatch) -> None:
    """额度耗尽回合发给 TUI 的终态必须是 unfinished，尾标含'未完成于'且不含'完成于 '。"""
    monkeypatch.setattr(obs, "foreground_outage", lambda _agent: True)
    req_id, response, dispatch_count, _r1, _r2 = _execute_gateway_turn_and_count_dispatches(tmp_path, monkeypatch)
    assert dispatch_count == 1

    summary, snapshot, timing_label = _render_tui_for_gateway_response(req_id, response)

    assert response["response"] == QUOTA_EXHAUSTED_BODY
    assert summary.response_text == QUOTA_EXHAUSTED_BODY
    assert any(block.role == "assistant" and block.text == QUOTA_EXHAUSTED_BODY for block in snapshot.stable_blocks)
    assert snapshot.status.completion["status"] == "unfinished", (
        f"预期 completion.status == 'unfinished'，实际为 {snapshot.status.completion!r}，尾标={timing_label!r}"
    )
    assert "未完成于" in timing_label and "· 完成于 " not in timing_label and "Worked for" not in timing_label, (
        f"额度耗尽时 TUI 尾标仍显示完成态：{timing_label!r}"
    )


def test_unreachable_model_tui_turn_label_is_unfinished(tmp_path: Path, monkeypatch) -> None:
    """模型失联（unavailable）回合发给 TUI 的终态同样必须是 unfinished，尾标含'未完成于'。"""
    fixed_since = time.time() - 60.0

    def trigger_unavailable(self, _agent):
        self.since = fixed_since
        self.original = "春风"
        self.alternate = "秋月"
        self.unavailable()

    monkeypatch.setattr(obs.ForegroundSupply, "before_probe", trigger_unavailable)
    req_id, response, dispatch_count, _r1, _r2 = _execute_gateway_turn_and_count_dispatches(tmp_path, monkeypatch)
    assert dispatch_count == 1

    expected_body = response["response"]
    summary, snapshot, timing_label = _render_tui_for_gateway_response(req_id, response)

    assert "起连不上模型（春风）和备用模型（秋月），这条消息还没处理，等待中的后台任务会自动重试。" in expected_body
    assert summary.response_text == expected_body
    assert any(block.role == "assistant" and block.text == expected_body for block in snapshot.stable_blocks)
    assert snapshot.status.completion["status"] == "unfinished", (
        f"预期 completion.status == 'unfinished'，实际为 {snapshot.status.completion!r}，尾标={timing_label!r}"
    )
    assert "未完成于" in timing_label and "· 完成于 " not in timing_label and "Worked for" not in timing_label, (
        f"模型失联时 TUI 尾标仍显示完成态：{timing_label!r}"
    )
