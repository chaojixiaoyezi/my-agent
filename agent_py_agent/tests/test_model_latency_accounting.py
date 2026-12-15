"""耗时来自原模型时钟；重放、迟到事件、明细裁剪和持久增量不丢失或重复累计。"""
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.contracts.model_call_latency import model_call_latency_facts
from agent_py_agent.agent.contracts.model_call_ledger import (
    ModelCallFinishParams,
    ModelCallFirstTokenParams,
    ModelCallLedger,
    ModelCallLedgerContext,
    ModelCallLedgerOptions,
    ModelCallProviderAttemptParams,
    ModelCallStartedParams,
    ModelCallTimeoutParams,
)
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation.model_metrics import (
    public_model_metrics,
    publish_model_metrics,
)


# LLM: 每次建立独立虚拟时钟及原 ModelCallLedger，没有模型 I/O；测试可推进时钟验证分区与差值。
# 函数用途: 返回用于比较原记录和累计快照的虚拟时钟环境。
def _ledger():
    clock = SimpleNamespace(now=10.0)
    ledger = ModelCallLedger(ModelCallLedgerOptions(max_records=1), context=ModelCallLedgerContext(now=lambda: clock.now))
    return ledger, clock


# LLM: 使用原生命周期协议登记一次物理调用；purpose仅作为既有主/辅助/决策分桶事实，不代表运行授权。
# 函数用途: 给测试原账加入有准确请求身份的模型调用。
def _start(ledger, call_id, purpose="main"):
    ledger.started(ModelCallStartedParams(call_id, "fake", "fake", 10, request_id="request", run_id="run",
                                         metadata={"purpose": purpose, "auxiliary": purpose != "main"}))


def test_latency_accumulates_by_original_purpose_and_survives_evicted_details():
    ledger, clock = _ledger()
    _start(ledger, "main")
    clock.now += 2
    ledger.first_token(ModelCallFirstTokenParams("main"))
    clock.now += 5
    ledger.finished(ModelCallFinishParams("main", output_tokens=1))
    first = ledger.cumulative_summary(request_id="request", run_id="run")
    assert (first["model_latency_ms"], first["first_token_wait_ms"], first["post_first_token_ms"]) == (7000, 2000, 5000)
    _start(ledger, "decision", "decision")
    clock.now += 1
    ledger.timeout(ModelCallTimeoutParams("decision", 1, "wall_clock"))
    summary = ledger.cumulative_summary(request_id="request", run_id="run")
    assert len(ledger.records()) == 1
    assert summary["model_latency_ms"] == 8000
    assert summary["timed_model_call_count"] == 2
    assert summary["first_token_timed_call_count"] == summary["split_latency_call_count"] == 1
    assert summary["purpose_breakdown"]["main"]["model_latency_ms"] == 7000
    assert summary["purpose_breakdown"]["decision"]["model_latency_ms"] == 1000
    clock.now += 9
    ledger.provider_attempt(ModelCallProviderAttemptParams("decision", "late-http", "failed"))
    ledger.timeout(ModelCallTimeoutParams("decision", 10, "wall_clock"))
    late = ledger.cumulative_summary(request_id="request", run_id="run")
    assert late["model_latency_ms"] == 8000 and late["timed_model_call_count"] == 2


def test_stored_latency_uses_snapshot_delta_and_replay_keeps_original_total(tmp_path):
    store = ConversationStore(tmp_path)
    thread = store.threads.get_or_create({"canonical_user_id": "synthetic"})
    ledger, clock = _ledger()
    _start(ledger, "one")
    clock.now += 2
    ledger.first_token(ModelCallFirstTokenParams("one"))
    clock.now += 3
    ledger.finished(ModelCallFinishParams("one", output_tokens=1))
    request = {"thread_id": thread.thread_id, "request_id": "request", "run_id": "run",
               "model_calls": {"schema": "model_call_summary.v1", **ledger.cumulative_summary(request_id="request", run_id="run")}}
    store.model_usage.append_snapshot_once(request)
    _start(ledger, "two")
    clock.now += 1
    ledger.first_token(ModelCallFirstTokenParams("two"))
    clock.now += 2
    ledger.finished(ModelCallFinishParams("two", output_tokens=1))
    request["model_calls"] = {"schema": "model_call_summary.v1", **ledger.cumulative_summary(request_id="request", run_id="run")}
    store.model_usage.append_snapshot_once(request)
    store.model_usage.append_snapshot_once(request)
    events, errors = ConversationStore(tmp_path).model_usage.events_report(thread.thread_id)
    assert not errors and len(events) == 2
    assert sum(row.model_calls["model_latency_ms"] for row in events) == 8000
    assert sum(row.model_calls["first_token_wait_ms"] for row in events) == 3000
    assert sum(row.model_calls["post_first_token_ms"] for row in events) == 5000
    assert sum(row.model_calls["timed_model_call_count"] for row in events) == 2


def test_metrics_persist_request_latency_without_prompt_or_credential(tmp_path):
    store = ConversationStore(tmp_path)
    thread = store.threads.get_or_create({"canonical_user_id": "synthetic"})
    ledger, clock = _ledger()
    _start(ledger, "one", "auxiliary")
    clock.now += 4
    ledger.finished(ModelCallFinishParams("one", output_tokens=1))
    agent = SimpleNamespace(conversation_store=store, _model_call_ledger=ledger)
    params = SimpleNamespace(request_id="request", run_id="run", live_archive_state={},
                             task_attributes={"conversation_thread_id": thread.thread_id})
    metrics = publish_model_metrics(agent, params, pending=False)
    assert metrics["request_model_latency_ms"] == metrics["request_auxiliary_latency_ms"] == 4000
    assert metrics["request_timed_model_call_count"] == 1 and metrics["request_split_latency_call_count"] == 0
    assert publish_model_metrics(agent, params, pending=False)["request_model_latency_ms"] == 4000
    assert store.threads.require(thread.thread_id).model_metrics["request_model_latency_ms"] == 4000
    clean = public_model_metrics({**metrics, "prompt": "synthetic secret", "api_key": "synthetic secret"})
    assert "prompt" not in clean and "api_key" not in clean
    assert "request_model_latency_ms" not in public_model_metrics({"schema": "model_runtime_metrics.v1"})
    agent._model_call_ledger = SimpleNamespace(cumulative_summary=lambda **_: {})
    params.request_id = "another-request"
    params.live_archive_state = {}
    assert "request_model_latency_ms" not in publish_model_metrics(agent, params, pending=True)


@pytest.mark.parametrize("value", [None, True, -1, float("nan"), float("inf"), 1e308])
def test_unknown_or_invalid_clock_never_becomes_observed_zero(value):
    facts = model_call_latency_facts(SimpleNamespace(total_latency_seconds=value, first_token_latency_seconds=value))
    assert facts["timed_model_call_count"] == facts["first_token_timed_call_count"] == facts["split_latency_call_count"] == 0


def test_zero_latency_is_real_timed_observation():
    facts = model_call_latency_facts(SimpleNamespace(total_latency_seconds=0.0, first_token_latency_seconds=0.0))
    assert facts["timed_model_call_count"] == facts["first_token_timed_call_count"] == facts["split_latency_call_count"] == 1


def test_prepared_queue_time_is_separate_from_backend_first_token(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from agent_py_agent.agent.agent_core import tool_model_generation as generation
    from agent_py_agent.agent.agent_core.model.call_runtime import record_model_call_first_token
    from agent_py_agent.agent.gateway_parts import request_continuation
    from agent_py_agent.agent.gateway_parts.io import gateway_turn_transition
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.observability.task_call_inspector import (
        TaskCallInspector,
        bind_model_call_telemetry,
        record_model_call_telemetry,
    )
    from agent_py_agent.tests.test_hc_b13_executor_yield import _claim
    from agent_py_agent.tests.test_rework_r3_model_worker_cancellation import (
        _guard_request,
        _guard_state,
    )

    ledger, clock = _ledger()
    ledger.started(ModelCallStartedParams("queued", "test", "model", 100_000, run_id="run"))
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=tmp_path))
    bind_model_call_telemetry(ledger, "queued", agent, SimpleNamespace(task_id="ttft", run_id="run"))
    claim = _claim(tmp_path, "ttft")
    paths = gateway_paths_from_root(claim.path.parent.parent.parent)
    with gateway_turn_transition(paths, claim.request_id):
        pass
    record_wait = request_continuation._record_model_wait

    def prepared(*args, **kwargs):
        assert args[2] == "prepared"
        clock.now += 20.0
        return record_wait(*args, **kwargs)

    def generate(*args):
        clock.now += 0.25
        estimate = SimpleNamespace(prefill_seconds=3.0, first_token_seconds=1.0)
        record_model_call_first_token(ledger, "queued", "回答", estimate)
        clock.now += 1.75
        return "ok"

    monkeypatch.setattr(request_continuation, "_record_model_wait", prepared)
    monkeypatch.setattr(generation, "_generate_backend_response", generate)
    with ThreadPoolExecutor(max_workers=1) as pool:
        scheduler = request_continuation.GatewayRequestContinuations(pool)
        def steps():
            return generation._generate_through_wall_guard_steps(
                _guard_request(), _guard_state(ledger, "queued"), force_park=True)
        assert scheduler.submit(claim, steps).result(timeout=5) == "ok"
        scheduler.drain().result(timeout=5)

    row = ledger.finished(ModelCallFinishParams("queued", output_tokens=1))
    assert row.first_token_latency_seconds == 0.25
    assert row.cache_suspected
    assert row.total_latency_seconds == 22
    facts = model_call_latency_facts(row)
    assert (facts["first_token_wait_ms"], facts["post_first_token_ms"]) == (250, 1750)
    record_model_call_telemetry(ledger, row)
    info, = TaskCallInspector(tmp_path).get_task_call_detail("ttft")["rounds"]
    assert info["stages_ms"]["backend_dispatch_wait_ms"] == 20_000
    assert (info["first_token_wait_ms"], info["duration_ms"]) == (250, 22_000)


@pytest.mark.parametrize("unsent", [True, False])
def test_rejected_prompt_keeps_estimate_but_only_explicit_no_send_excludes_usage(tmp_path, unsent):
    from agent_py_agent.agent.contracts.model_call_ledger import (
        MODEL_CALL_NOT_SENT_EVENT,
        ModelCallFailureParams,
    )
    from agent_py_agent.agent.observability.task_call_inspector import (
        TaskCallInspector,
        bind_model_call_telemetry,
        record_model_call_telemetry,
    )

    ledger, _ = _ledger()
    _start(ledger, "preflight")
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=tmp_path))
    bind_model_call_telemetry(ledger, "preflight", agent, SimpleNamespace(task_id="usage", run_id="run"))
    if unsent:
        ledger.note_event("preflight", MODEL_CALL_NOT_SENT_EVENT)
    record = ledger.failed(ModelCallFailureParams("preflight", "RuntimeError"))
    record_model_call_telemetry(ledger, record)
    detail, = TaskCallInspector(tmp_path).get_task_call_detail("usage")["rounds"]
    assert detail["estimated_input_tokens"] == 10
    assert detail["prompt_tokens"] == detail["uncached_tokens"] == (0 if unsent else 10)
    assert detail.get("effect_outcome") == ("not_started" if unsent else None)
