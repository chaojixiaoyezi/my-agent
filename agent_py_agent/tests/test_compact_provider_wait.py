"""摘要请求的重试边界：只有模型采样重发，不能重放用户回合或提交第二个检查点。"""
from __future__ import annotations

import json
import time
from dataclasses import replace

import pytest

from agent_py_agent.agent.agent_core import provider_transient_auto_resume as retry
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.backends.errors import (
    ProviderQuotaExhaustedError,
    ProviderRequestRejectedError,
    ProviderTimeoutError,
    ProviderTransientError,
    ProviderUsageLimitError,
)
from agent_py_agent.agent.backends.provider_backoff import provider_retry_scope
from agent_py_agent.agent.backends.request_scope import provider_request_budget
from agent_py_agent.agent.conversation import compact_request_budget as budget
from agent_py_agent.agent.conversation.compact_guard import ConversationCompactError
from agent_py_agent.agent.conversation.compact_remote import (
    RemoteCompactionRequest,
    request_remote_compaction,
)
from agent_py_agent.agent.gateway_parts import request_execution
from agent_py_agent.agent.gateway_parts.request_errors import gateway_client_error_message
from agent_py_agent.agent.model_request_selection import _HOST
from agent_py_agent.tests.test_compact_remote_provider import BLOCK, _remote_agent
from agent_py_agent.tests.test_compact_request_budget import _request
from agent_py_agent.tests.test_gateway_compact_recovery import _history_request
from agent_py_agent.tests.test_gateway_model_adoption import fake_http


@pytest.fixture
def waits(monkeypatch):
    observed = []
    monkeypatch.setattr(retry, "wait_interruptibly", observed.append)
    return observed


def _limited():
    return ProviderUsageLimitError("private", status_code=429, details={"retry_after_seconds": 62})


def _quota():
    error = ProviderQuotaExhaustedError("private", details={"provider_error": {"resets_in_seconds": 600}})
    error.status_code = 429
    return error


def _ask(tmp_path, monkeypatch, attempt):
    fixture = _history_request(tmp_path, original_window=100_000, history_repeat=2500)
    fixture.agent.config.memory_compact_trigger_percent = 50
    notices, summaries, business = [], [], []

    def provider(wire):
        if not _HOST.get().compact_recovery.committed:
            summaries.append(wire)
            attempt(len(summaries))
        else:
            business.append(wire)

    fake_http(monkeypatch, fixture, on_business=provider)
    context = replace(fixture.context, on_chunk=notices.append)
    return fixture, context, notices, summaries, business


def test_gateway_only_retries_compaction_then_commits_once(tmp_path, monkeypatch, waits):
    def fail(count):
        if count <= 2:
            raise _limited()

    fixture, context, notices, summaries, business = _ask(tmp_path, monkeypatch, fail)
    result = request_execution._run_gateway_ask(context)
    assert result.response == "资料整理完成。" and len(business) == 1
    assert waits == [62, 62]
    assert len(summaries) == 3 and summaries[0] == summaries[1] == summaries[2]
    thread = fixture.agent.conversation_store.threads.require(fixture.thread_id)
    assert thread.compact_generation == 1
    path = fixture.agent.home_paths.owner_compact_dir / "conversations" / f"{fixture.thread_id}.jsonl"
    rows = map(json.loads, path.read_text(encoding="utf-8").splitlines())
    assert [row["generation"] for row in rows if row.get("schema") == "conversation_compact_checkpoint.v3"] == [1]
    text = "".join(notices)
    assert text.count("模型服务繁忙，压缩稍后自动重试") == 1
    assert not any(word in text for word in ("切换", "压缩诊断", "private"))


def test_gateway_quota_is_not_another_transient_429(tmp_path, monkeypatch, waits):
    def fail(_count):
        raise _quota()

    fixture, context, notices, summaries, business = _ask(tmp_path, monkeypatch, fail)
    with pytest.raises(ConversationCompactError) as caught:
        request_execution._run_gateway_ask(context)
    assert len(summaries) == 1 and not waits and not business
    assert fixture.agent.conversation_store.threads.require(fixture.thread_id).compact_generation == 0
    response = {}
    request_execution._apply_gateway_request_failure(fixture.agent, {"request": context.request}, response, caught.value)
    assert response["error_code"] == "COMPACT_PROVIDER_QUOTA_EXHAUSTED"
    message = response["user_error"]
    assert "额度" in message and "10 分钟" in message
    assert not any(word in message + "".join(notices) for word in ("自动重试", "切换", "诊断", "private", "/model"))


def _send(monkeypatch, failure):
    calls = []

    def sample(request):
        calls.append(request)
        if len(calls) == 1:
            raise failure
        return ModelResponse(text="完成摘要", backend="fake")

    monkeypatch.setattr(budget, "generate_auxiliary_model_response", sample)
    return calls


@pytest.mark.parametrize("error", [
    ProviderTransientError("private", status_code=503),
    ProviderTimeoutError("private", stage="first_event"),
    ConnectionResetError("private"),
])
def test_transient_retry_is_identical(monkeypatch, waits, error):
    calls = _send(monkeypatch, error)
    result = budget.generate_bounded_compact_response(_request("历史"))
    assert result.text == "完成摘要" and len(waits) == 1 and waits[0] > 0
    assert len(calls) == 2 and calls[0] is calls[1]


@pytest.mark.parametrize("status", [429, 502, 599])
def test_provider_status_without_error_words(monkeypatch, waits, status):
    error = RuntimeError("private")
    error.status_code = status
    calls = _send(monkeypatch, error)
    assert budget.generate_bounded_compact_response(_request("历史")).text == "完成摘要"
    assert len(calls) == 2 and len(waits) == 1


@pytest.mark.parametrize("error", [
    RuntimeError("HTTP 429 timeout rate limit"),
    ProviderRequestRejectedError("HTTP 503", status_code=400),
    ProviderTimeoutError("HTTP 429", stage="wall_clock"),
    InterruptedError("HTTP 429"),
])
def test_never_infer_supply_from_text(monkeypatch, waits, error):
    calls = _send(monkeypatch, error)
    with pytest.raises(type(error)):
        budget.generate_bounded_compact_response(_request("历史"))
    assert len(calls) == 1 and not waits


@pytest.mark.parametrize("outer", ["resumed", "request"])
def test_no_retry_beyond_outer_deadline_or_ack_of_business_episode(monkeypatch, waits, outer):
    calls = _send(monkeypatch, _limited())
    ack = []
    with provider_retry_scope(
        slot_release=True, deadline_wall=time.time() + (4 if outer == "resumed" else 300),
        budget_seconds=300, logical_call_id="business", episode_generation=1, resumed=True,
        acknowledge_episode=lambda *args: ack.append(args) or True,
    ) as scope, provider_request_budget(4 if outer == "request" else 300):
        with pytest.raises(ProviderUsageLimitError) as caught:
            budget.generate_bounded_compact_response(_request("历史"))
        assert caught.value.error_code == "PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED"
        assert scope.logical_call_id == "business" and not ack
    assert len(calls) == 1 and not waits


def test_quota_priority_even_with_prior_transient_context():
    caught = ConversationCompactError("failed", code="COMPACT_PROVIDER_QUOTA_EXHAUSTED")
    caught.__cause__ = _quota()
    caught.__cause__.__context__ = _limited()
    assert not request_execution._is_compact_transient_failure(caught)


@pytest.mark.parametrize("quota", [False, True])
def test_remote_compact_does_not_resend_quota_as_client_summary(monkeypatch, waits, quota):
    def reply():
        if len(calls) == 1:
            raise _quota() if quota else _limited()
        return ModelResponse(text="", backend="fake", assistant_content_blocks=[BLOCK])

    agent, calls = _remote_agent(monkeypatch, reply)
    request = RemoteCompactionRequest(agent=agent, prompt="p", messages=[])
    if quota:
        with pytest.raises(ProviderQuotaExhaustedError):
            request_remote_compaction(request)
        assert len(calls) == 1 and not waits
    else:
        assert request_remote_compaction(request)["schema"] == "provider_compaction.v1"
        assert len(calls) == 2 and calls[0] is calls[1] and waits == [62]


@pytest.mark.parametrize("code", ["COMPACT_PREFIX_TOO_LARGE", "COMPACT_CANDIDATE_TOO_LARGE", "COMPACT_SOURCE_EMPTY"])
def test_capacity_message_no_commands_or_diagnostics(code):
    message = gateway_client_error_message(code)
    assert "保留" in message
    assert not any(word in message for word in ("诊断", "请查看", "/model", "服务器"))


@pytest.mark.parametrize("control", ["over_cap", "not_eligible"])
def test_no_retry_if_provider_minimum_cannot_be_met_or_replay_disabled(monkeypatch, waits, control):
    error = _limited()
    if control == "over_cap":
        error.provider_retry_after_seconds = 121
    else:
        error.provider_retry_eligible = False
    calls = _send(monkeypatch, error)
    with pytest.raises(ProviderUsageLimitError) as caught:
        budget.generate_bounded_compact_response(_request("历史"))
    assert caught.value.provider_retry_eligible is False
    assert len(calls) == 1 and not waits


def test_status_line_reaches_default_plain_window(tmp_path, monkeypatch, waits):
    from agent_py_agent.agent.conversation.compact_request_budget import compact_wait_notice
    from agent_py_agent.agent.gateway_parts.response_renderer import project_gateway_stream_chunk
    from agent_py_agent.agent.gateway_parts.stream_writer import BufferedChunkStreamWriter

    path = tmp_path / "stream.jsonl"
    writer = BufferedChunkStreamWriter(path)
    try:
        with compact_wait_notice(writer):
            for _ in range(2):
                _send(monkeypatch, _limited())
                budget.generate_bounded_compact_response(_request("历史"))
    finally:
        writer.close()
    rows = [project_gateway_stream_chunk(json.loads(line)) for line in path.read_text().splitlines()]
    assert waits == [62, 62]
    assert [(text.strip(), final) for text, final in rows if text] == [("模型服务繁忙，压缩稍后自动重试。", False)]


def test_no_automatic_replay_after_cancellation_during_backoff(monkeypatch):
    stopped = []
    calls = _send(monkeypatch, _limited())
    monkeypatch.setattr(retry, "wait_interruptibly", stopped.append)
    with pytest.raises(InterruptedError):
        budget.generate_bounded_compact_response(_request("历史"), interrupt_check=lambda: bool(stopped))
    assert len(calls) == 1 and stopped == [62]


def test_header_from_structured_http_error_is_a_minimum(monkeypatch, waits):
    from urllib.error import HTTPError

    error = HTTPError("https://example.invalid", 429, "private", {"Retry-After": "74"}, None)
    calls = _send(monkeypatch, error)
    assert budget.generate_bounded_compact_response(_request("历史")).text == "完成摘要"
    assert len(calls) == 2 and waits == [74]


def test_queue_and_transport_see_the_earlier_admission_deadline(monkeypatch):
    from agent_py_agent.agent.backends.provider_backoff import (
        current_provider_circuit_deadline,
        current_provider_retry_scope,
    )

    deadlines = []

    def sample(request):
        deadlines.append(current_provider_circuit_deadline())
        return ModelResponse(text="完成摘要", backend="fake")

    monkeypatch.setattr(budget, "generate_auxiliary_model_response", sample)
    with provider_retry_scope(
        slot_release=True, deadline_wall=time.time() + 15, budget_seconds=300, resumed=True,
        acknowledge_episode=lambda *_: pytest.fail("摘要不能确认主采样的恢复期"),
    ):
        outer = current_provider_circuit_deadline()
        assert outer is not None
        assert current_provider_retry_scope(unvalidated_call=True).remaining() is None
        budget.generate_bounded_compact_response(_request("历史"))
        assert deadlines == [outer] and current_provider_circuit_deadline() == outer


@pytest.mark.parametrize("stop", [False, True])
def test_final_compact_backoff_keeps_provider_minimum_or_closes_without_commands(tmp_path, monkeypatch, stop):
    from agent_py_agent.tests.test_provider_transient_turn_resume import (
        _echo_agent,
        _gateway,
        _processing,
        _raise,
        _run_turn,
    )

    agent = _echo_agent(tmp_path, provider_transient_turn_resume_max_count=2)
    paths = _gateway(agent)
    ident = "gwreq-compact-wait"
    previous = {"schema_version": "gateway_active_turn_recovery.v1", "provider_resume_count": 2}
    _processing(paths, ident, **({"active_turn_recovery": previous} if stop else {}))
    cause = _limited()
    minimum = time.time() + 62
    cause.provider_retry_not_before_at = minimum
    error = ConversationCompactError("private", code="COMPACT_PROVIDER_RATE_LIMITED")
    error.__cause__ = cause
    monkeypatch.setattr(request_execution, "_run_gateway_ask", _raise(error))
    response = _run_turn(agent, paths, ident)
    if stop:
        assert "provider_transient_resume" not in response and response["status"] == "failed"
        assert "服务" in response["user_error"] and "停止" in response["user_error"]
        assert all(w not in response["user_error"] for w in ("‘继续’", "切换", "诊断", "/model", "private"))
    else:
        marker = response["provider_transient_resume"]
        assert marker["not_before_at"] == minimum and marker["resume_count"] == 1
