"""单个合成 owner 的模型准入：只有虚拟时钟、内存状态和本地回声，不启动网关。"""
import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import provider_transient_auto_resume as resume
from agent_py_agent.agent.agent_core import tool_model_generation as main
from agent_py_agent.agent.backends import ModelResponse, provider_backoff
from agent_py_agent.agent.concurrency import interrupt, retry
from agent_py_agent.agent.llm_scale import hot_path
from agent_py_agent.agent.runtime_db import operations, recovery_guard
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred


class _Store(operations.RuntimeOperationsMixin):
    def __init__(self, root, owner):
        self.db_path = root / "runtime.db"
        self.db_path.touch()
        self.owner = owner
        self.now = self.blocked_until = 0.0
        self.reads, self.sent, self.waits, self.events = [], [], [], []
        self.busy = self.stop_on_wait = self.borrowed = False

    def monotonic(self):
        return self.now

    def wait(self, seconds):
        assert not self.borrowed and hot_path._limiter().in_flight() == 0
        self.waits.append(seconds)
        self.now += seconds
        if self.stop_on_wait:
            interrupt.set_interrupt(True)
            interrupt.wait_interruptibly(0)

    def read(self, kind):
        self.reads.append((kind, hot_path._limiter().in_flight()))
        if self.now < self.blocked_until:
            self.now += 0.25 if self.busy else 0.5
            if self.busy:
                exc = sqlite3.OperationalError("busy")
                exc.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise exc
            raise RuntimeDatabaseDeferred("sqlite_connection_capacity_database", effect_outcome="not_started")

    @contextmanager
    def _short_parked_runtime_connection(self, opener):
        self.borrowed = True
        try:
            self.read("fence")
            yield self
        finally:
            self.borrowed = False

    def execute(self, sql, *args):
        if sql.startswith("PRAGMA busy_timeout"):
            return SimpleNamespace(fetchone=lambda: (250,))
        assert "thread_stop_fences" in sql
        return SimpleNamespace(fetchone=lambda: None)

    def generate(self, prompt, **kwargs):
        self.sent.append((self.now, hot_path._limiter().in_flight()))
        return ModelResponse(text="ok", backend="echo")

    def call(self, runner=None):
        params = SimpleNamespace(attempt_id="attempt", run_id="run", task_id="", live_archive_state={},
                                 task_attributes={}, effective_on_chunk=None)
        state = main._ModelGenerationState(
            agent=self.agent, params=params, chunk_filter=None, ledger=SimpleNamespace(
                note_event=lambda cid, event: self.events.append((cid, event))),
            call_id="call", tool_rounds=0, first_token_timeout_seconds=10, on_chunk=None,
            retry_sink=None, liveness=main._CallLiveness(runner),
        )
        return main._invoke_backend_generate(self, "echo", state)


def _fixture(root, owner, monkeypatch):
    store = _Store(root, owner)
    store.agent = SimpleNamespace(
        home_paths=SimpleNamespace(owner_kind=owner.split("/")[0], owner_id=owner.split("/")[-1]),
        subagents=SimpleNamespace(runtime_db=store, workspace=root),
        config=SimpleNamespace(my_agent_owner_id=owner), backend=store,
    )
    monkeypatch.setenv("LLM_MAX_INFLIGHT", "1")
    monkeypatch.setattr(hot_path, "_RESOLVED", False)
    monkeypatch.setattr(hot_path, "_LIMITER", None)
    monkeypatch.setattr(operations, "time", store)
    monkeypatch.setattr(recovery_guard, "time", store)
    monkeypatch.setattr(retry, "apply_retry_jitter", lambda delay, **kw: delay)
    real_wait = interrupt.wait_interruptibly
    monkeypatch.setattr(interrupt, "wait_interruptibly", lambda delay: store.wait(delay) if delay else real_wait(0))
    return store


@pytest.fixture(params=["local/main", "feishu/synthetic"])
def store(request, tmp_path, monkeypatch):
    return _fixture(tmp_path, request.param, monkeypatch)


def test_capacity_clears_before_one_send(store):
    store.blocked_until = 2
    with provider_backoff.provider_retry_scope(slot_release=False) as scope:
        assert store.call().text == "ok"
        assert not scope.failure_count and not scope.first_failed_wall
    assert store.sent == [(store.now, 1)] and store.now >= 2
    assert store.waits[0] == 0.025 and max(store.waits) <= 1.0
    assert all(count == 0 for _, count in store.reads)


def test_stop_ends_busy_wait(store):
    store.busy = store.stop_on_wait = True
    store.blocked_until = 2
    with pytest.raises(InterruptedError):
        store.call()
    assert not store.sent and store.reads == [("fence", 0)] and store.waits == [0.025]


def test_request_budget_stops_busy_retries(store):
    store.blocked_until = 5
    store.busy = True
    with retry.bind_retry_remaining(lambda: 0.55 - store.now), pytest.raises(sqlite3.OperationalError):
        store.call()
    assert store.now == pytest.approx(0.55)
    assert not store.sent and not store.borrowed and hot_path._limiter().in_flight() == 0


def test_preflight_honors_active_attempt_deadline(store, monkeypatch):
    store.blocked_until = 10
    monkeypatch.setattr(provider_backoff, "time", SimpleNamespace(monotonic=store.monotonic, time=lambda: 100.0))
    with (provider_backoff.provider_retry_scope(slot_release=False, deadline_wall=100.51) as scope,
          provider_backoff.provider_attempt_scope(scope), retry.bind_retry_remaining(lambda: 4.0),
          pytest.raises(sqlite3.Error)):
        store.call()
    assert store.now == pytest.approx(0.51) and not store.sent and not scope.failure_count


def test_no_deadline_uses_default_budget(store):
    deadline = operations.model_read_deadline()
    assert deadline == store.now + resume.DEFAULT_PROVIDER_TRANSIENT_TOTAL_BUDGET_SECONDS
    assert recovery_guard.model_read_timeout_ms() is None
    with recovery_guard.model_read_budget(deadline):
        assert recovery_guard.model_read_timeout_ms() == 250
    assert recovery_guard.model_read_timeout_ms() is None


@pytest.mark.parametrize("error", [
    sqlite3.OperationalError("capacity"), sqlite3.OperationalError("timeout"),
    RuntimeDatabaseDeferred("sqlite_connection_capacity_process", effect_outcome="not_started"),
    recovery_guard.RuntimeDatabaseRecoveryRequired("timeout"),
])
def test_local_error_never_retries_provider(error):
    from agent_py_agent.agent.contracts.provider_error_classifier import (
        ProviderFailureReason,
        classify_provider_error,
    )

    result = classify_provider_error(error)
    assert result.reason is ProviderFailureReason.UNKNOWN and not result.retryable
    with pytest.raises(sqlite3.Error):
        resume._raise_unless_provider_transient(error)


def test_exhaustion_explains_local_pressure(store, monkeypatch):
    from agent_py_agent.agent.gateway_parts.request_errors import (
        gateway_client_error_message,
        gateway_im_error_message,
    )
    from agent_py_agent.agent.runtime_errors import fallback_error_code
    from agent_py_agent.agent.settings.runtime_guard_config import RuntimeGuardPolicy

    store.blocked_until = 5
    monkeypatch.setattr(resume, "wait_interruptibly", lambda delay: pytest.fail("unexpected provider pause"))
    with (provider_backoff.provider_retry_scope(slot_release=False) as scope,
          retry.bind_retry_remaining(lambda: 0.51 - store.now), pytest.raises(sqlite3.Error) as caught):
        resume.run_with_provider_transient_auto_resume(store.call, policy=RuntimeGuardPolicy())
    assert not scope.failure_count and not scope.first_failed_wall and not store.sent
    render = gateway_im_error_message if store.owner.startswith("feishu/") else gateway_client_error_message
    message = render(fallback_error_code(caught.value))
    assert "本地" in message and "未发送" in message and "继续" not in message and not caught.value.retryable


def test_runner_reads_and_loads_before_slot(store):
    from agent_py_agent.agent.runtime_context import (
        restore_current_subagent_context,
        set_current_subagent_context,
    )

    def status(run_id, attempt_id):
        store.read("status")
        return dict(current_attempt_id=attempt_id, status="running", stop_requested=False)

    def load(run_id):
        store.read("load")
        return SimpleNamespace(id=run_id, status="running", runner_abandoned_attempt_ids=(),
                               runner_active_attempt_id="attempt")

    store.runner_attempt_stop_status = status
    store.agent.subagents.load = load
    previous = set_current_subagent_context(store.agent, run_id="run", attempt_id="attempt")
    try:
        runner = main._capture_runner_model_admission(store.agent)
    finally:
        restore_current_subagent_context(store.agent, previous)
    assert runner is not None
    assert store.call(runner).text == "ok"
    assert store.reads == [("status", 0), ("load", 0)]
    store.blocked_until = 2
    assert store.call(runner).text == "ok"
    assert store.now >= 2 and store.reads[-1] == ("load", 0)
    assert len(store.sent) == 2 and not any(count for _, count in store.reads)


def test_runner_stopped_before_slot_records_skip(store):
    def stopped():
        raise InterruptedError("stopped")

    with pytest.raises(InterruptedError):
        store.call(stopped)
    assert not store.sent and store.events == [("call", main.MODEL_CALL_SUBMISSION_SKIPPED_EVENT)]


def test_interruptible_queue_stops_without_acquiring(store, monkeypatch):
    limiter = hot_path._limiter()
    waits = []

    def wait_for(predicate, timeout):
        waits.append(timeout)
        interrupt.set_interrupt(True)
        return False

    monkeypatch.setattr(limiter._condition, "wait_for", wait_for)
    with limiter.slot(), pytest.raises(InterruptedError), operations.model_transport_scope(store.agent, "attempt") as check:
        with hot_path.global_llm_admission_slot(after_wait=check):
            pytest.fail("unexpected admission")
    assert len(waits) == 1 and waits[0] <= 0.1
    assert limiter.in_flight() == 0


def test_runner_rechecks_after_queue_before_admission(store, monkeypatch):
    original = hot_path.global_llm_admission_slot

    @contextmanager
    def queued(*, after_wait):
        after_wait()
        with original():
            yield

    monkeypatch.setattr(hot_path, "global_llm_admission_slot", queued)
    assert store.call(lambda: store.read("runner")).text == "ok"
    assert store.reads == [("runner", 0), ("runner", 0)]
    assert store.sent == [(0, 1)]


def test_runner_interruption_after_invocation_is_not_a_skip(store, monkeypatch):
    def interrupted(prompt, **kwargs):
        raise InterruptedError("interrupted during echo")

    monkeypatch.setattr(store, "generate", interrupted)
    with pytest.raises(InterruptedError):
        store.call(lambda: store.read("runner"))
    assert store.reads == [("runner", 0)] and not store.events


def test_healthy_scope_age_does_not_expire_preflight(store):
    with provider_backoff.provider_retry_scope(slot_release=False, budget_seconds=1) as scope:
        # 已有很长一段健康执行，尚未发生过供应商失败；不应从 turn 开始扣故障期。
        store.now = scope._started_monotonic + 2
        with retry.bind_retry_remaining(lambda: 3.0):
            assert operations.model_read_deadline() == store.now + 3
            assert store.call().text == "ok"
        assert len(store.sent) == 1 and not scope.failure_count and scope.remaining() is None


def test_shorter_request_caps_active_retry_deadline(store, monkeypatch):
    monkeypatch.setattr(provider_backoff, "time", SimpleNamespace(monotonic=store.monotonic, time=lambda: 100.0))
    with (provider_backoff.provider_retry_scope(slot_release=False, deadline_wall=110) as scope,
          provider_backoff.provider_attempt_scope(scope), retry.bind_retry_remaining(lambda: 0.51)):
        assert operations.model_read_deadline() == pytest.approx(0.51)


@pytest.mark.parametrize("reason", ["sqlite_connection_capacity_database", "sqlite_connection_capacity_process"])
def test_projected_open_capacity_is_retried_within_original_read(store, monkeypatch, reason):
    from agent_py_agent.agent.io.readonly_sqlite import projection_read_failure

    def read(kind):
        store.reads.append(kind)
        if len(store.reads) == 1:
            cause = RuntimeDatabaseDeferred(reason, effect_scope="database_connection_admission",
                                            effect_outcome="not_started")
            raise projection_read_failure(cause, store.db_path, "not_started") from cause

    monkeypatch.setattr(store, "read", read)
    assert store.call().text == "ok"
    assert store.sent == [(store.now, 1)] and store.waits == [0.025]
    assert store.reads == ["fence", "fence"] and not store.borrowed


@pytest.mark.parametrize("failure", [
    "no_origin", "terminal", "unknown", "not_capacity", "transaction", "corruption",
    "wrong_scope", "different_reason", "generation", "already_started", "denied",
])
def test_projected_capacity_needs_both_layers_of_proof(store, monkeypatch, failure):
    from agent_py_agent.agent.io.readonly_sqlite import (
        ProjectionReadUnavailableError,
        projection_read_failure,
    )

    cause = RuntimeDatabaseDeferred("sqlite_connection_capacity_database", effect_scope="database_connection_admission",
                                    effect_outcome="not_started")
    issue = projection_read_failure(cause, store.db_path, "not_started")
    issue.__cause__ = cause
    if failure == "no_origin":
        issue.__cause__ = None
    elif failure == "terminal":
        cause.retryable = False
    elif failure == "unknown":
        cause.effect_outcome = "unknown"
    elif failure == "not_capacity":
        cause.reason = issue.reason = "recovery_pending"
    elif failure == "transaction":
        cause.admission_wait = "skipped_in_transaction"
    elif failure == "corruption":
        cause.sqlite_cleanup_error = sqlite3.OperationalError("synthetic")
        cause.sqlite_cleanup_error.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
    elif failure == "wrong_scope":
        cause.effect_scope = "projection_write"
    elif failure == "different_reason":
        cause.reason = "sqlite_connection_capacity_process"
    elif failure == "generation":
        issue.reason = "projection_generation_changed"
    elif failure == "already_started":
        issue.effect_outcome = "started"
    else:
        cause.error_code = "PERMISSION_DENIED"

    def read(kind):
        assert not store.reads
        store.reads.append(kind)
        raise issue

    monkeypatch.setattr(store, "read", read)
    with pytest.raises(ProjectionReadUnavailableError) as caught:
        store.call()
    assert caught.value is issue and store.reads == ["fence"]
    assert not store.sent and not store.waits and not store.borrowed


def _accounting_state(store, monkeypatch, runner=None):
    from agent_py_agent.agent.contracts.model_call_ledger import (
        ModelCallLedger,
        ModelCallStartedParams,
    )
    from agent_py_agent.agent.observability import metrics

    monkeypatch.setattr(metrics, "_DEFAULT_REGISTRY", metrics.MetricsRegistry())
    monkeypatch.setattr(main.llm_metrics, "_METRICS", None)
    ledger = ModelCallLedger()
    ledger.started(ModelCallStartedParams("call", "echo", "model", 100, run_id="run"))
    params = SimpleNamespace(attempt_id="attempt", run_id="run", task_id="", live_archive_state={},
                             task_attributes={}, effective_on_chunk=None)
    return main._ModelGenerationState(
        store.agent, params, None, ledger, "call", 0, 10, None, None, liveness=main._CallLiveness(runner),
    )


def _assert_outcome(state, outcome):
    from agent_py_agent.agent.observability import metrics

    rendered = metrics.default_registry().render()
    assert [s for s in rendered.splitlines() if s.startswith("agent_llm_calls_total{")] == [
        f'agent_llm_calls_total{{backend="_Store",outcome="{outcome}"}} 1'
    ]
    record, = state.ledger.records()
    assert not state.ledger._retained_calls and hot_path._limiter().in_flight() == 0
    if outcome == "not_sent":
        assert record.effect_outcome == record.to_dict()["effect_outcome"] == "not_started"
        assert not record.provider_attempt_count and "agent_llm_duration_seconds_count" not in rendered
    else:
        assert not record.effect_outcome and "effect_outcome" not in record.to_dict()
    return record


@pytest.mark.parametrize("runner", [False, True])
@pytest.mark.parametrize("fault", [InterruptedError, main.ToolCancelled, RuntimeDatabaseDeferred])
def test_recheck_refusal_and_stop_have_one_distinct_pre_send_outcome(store, monkeypatch, runner, fault):
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract
    from agent_py_agent.agent.gateway_parts.request_errors import (
        gateway_client_error_message,
        gateway_im_error_message,
    )

    stop = fault is not RuntimeDatabaseDeferred
    refusal = fault("stop" if stop else "connection_generation_conflict")
    read, slot = store.read, hot_path.global_llm_admission_slot

    def read_twice(kind):
        if store.reads:
            raise refusal
        read(kind)

    @contextmanager
    def queued(*, after_wait):
        after_wait()
        with slot():
            yield

    monkeypatch.setattr(store, "read", read_twice)
    monkeypatch.setattr(hot_path, "global_llm_admission_slot", queued)
    state = _accounting_state(store, monkeypatch, (lambda: store.read("runner")) if runner else None)
    with pytest.raises(fault) as caught:
        main._invoke_backend_generate(store, "echo", state)
    main.record_model_call_failed(state.ledger, state.call_id, caught.value)
    record = _assert_outcome(state, "not_sent")
    assert record.status == "failed" and not store.sent
    assert record.events.count(main.MODEL_CALL_SUBMISSION_SKIPPED_EVENT) == int(stop)
    if stop:
        assert record.error_code == "MODEL_CALL_ABANDONED_BEFORE_SEND"
        contract = error_contract(record.error_code)
        assert contract.code == record.error_code and "用户停止则按停止处理" in contract.recovery_hint
        assert not state.liveness.commit_if_current(lambda: pytest.fail("不得重发原尝试"))
        message = gateway_client_error_message(record.error_code)
        assert "未发送" in message and message == gateway_im_error_message(record.error_code)
    else:
        assert caught.value is refusal and refusal.effect_outcome == "unknown"
        assert record.error_code == refusal.error_code and record.events.count(main.MODEL_CALL_NOT_SENT_EVENT) == 1


def test_guard_settles_pre_send_timeout_once_even_before_late_worker_runs(store, monkeypatch):
    from agent_py_agent.agent.contracts.model_call_ledger import ModelCallTimeoutParams

    state = _accounting_state(store, monkeypatch)
    main._abandon_call(state)
    timed_out = state.ledger.timeout(ModelCallTimeoutParams("call", 1, "wall_clock"))
    assert timed_out.effect_outcome == "not_started"
    with pytest.raises(main.ModelCallAbandonedError):
        main._invoke_backend_generate(store, "echo", state)
    record = _assert_outcome(state, "not_sent")
    assert record.status == "timed_out" and record.events.count(main.MODEL_CALL_SUBMISSION_SKIPPED_EVENT) == 1
    assert not store.reads and not store.sent


def test_guard_cannot_infer_not_sent_after_handoff_without_http_observer(store, monkeypatch):
    state = _accounting_state(store, monkeypatch)

    def generate(*args, **kwargs):
        store.sent.append("entered")
        raise main._stop_model_call(state)

    monkeypatch.setattr(store, "generate", generate)
    with pytest.raises(InterruptedError) as caught:
        main._invoke_backend_generate(store, "echo", state)
    main.record_model_call_failed(state.ledger, state.call_id, caught.value)
    record = _assert_outcome(state, "error")
    # 原因码只如实写异常种类，不得写成"未发送"类的码。
    assert record.error_code == "InterruptedError" and main.MODEL_CALL_SUBMISSION_SKIPPED_EVENT not in record.events
    assert store.sent == ["entered"] and not record.provider_attempt_count
