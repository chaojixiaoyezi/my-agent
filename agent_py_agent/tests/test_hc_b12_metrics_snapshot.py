import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timezone
from http.server import ThreadingHTTPServer
from threading import Event, Thread
from types import SimpleNamespace
from urllib.request import ProxyHandler, build_opener

import pytest

from agent_py_agent.agent.agent_core.model import llm_metrics
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.conversation.auxiliary_model_call import (
    AuxiliaryModelCallRequest,
    generate_auxiliary_model_response,
)
from agent_py_agent.agent.gateway_parts.http_service import GatewayHTTPHandler
from agent_py_agent.agent.llm_scale import cost_ledger
from agent_py_agent.agent.llm_scale.cost_ledger import (
    CostLedger,
    global_cost_ledger,
    local_cost_ledger,
)
from agent_py_agent.agent.observability import (
    concurrency_metrics,
    metrics,
    task_call_retention,
    task_rounds,
)
from agent_py_agent.agent.observability.message_stage_timeline import message_stage_timeline
from agent_py_agent.agent.observability.task_call_inspector import TaskCallInspector
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.tests.test_w3_s9_message_stage_timeline import _OWNER, _REQUEST, _T0, _seed


def test_gateway_metrics_scrape_freezes_buckets_total_and_labels(monkeypatch):
    registry = metrics.MetricsRegistry()
    monkeypatch.setattr(metrics, "_DEFAULT_REGISTRY", registry)
    monkeypatch.setattr(llm_metrics, "_METRICS", None)
    monkeypatch.setattr(concurrency_metrics, "_METRICS", None)
    llm_metrics.record_llm_call("first", 0.25, None, True)
    entered, release = Event(), Event()
    label_str = metrics._label_str

    def pause_at_first_histogram_series(labels):
        # Observe updates while formatting the captured histogram's first label.
        if labels == (("backend", "first"),) and not entered.is_set():
            entered.set()
            assert release.wait(5)
        return label_str(labels)

    monkeypatch.setattr(metrics, "_label_str", pause_at_first_histogram_series)
    with ThreadingHTTPServer(("127.0.0.1", 0), GatewayHTTPHandler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            def scrape():
                opener = build_opener(ProxyHandler({}))
                with opener.open(f"http://127.0.0.1:{server.server_port}/metrics", timeout=8) as response:
                    assert response.status == 200
                    return response.read().decode()

            with ThreadPoolExecutor(2) as pool:
                previous = pool.submit(scrape)
                try:
                    assert entered.wait(5)
                    update = pool.submit(llm_metrics.record_llm_call, "first", 0.5, None, True)
                    update.result(timeout=3)
                    llm_metrics.record_llm_call("new", 0.25, None, True)
                finally:
                    release.set()
                old = previous.result(timeout=5)
            new = scrape()
        finally:
            server.shutdown()
            thread.join(timeout=5)

    for payload, count, total in ((old, 1, "0.25"), (new, 2, "0.75")):
        prefix = "agent_llm_duration_seconds"
        series = '{backend="first"}'
        assert f"{prefix}_count{series} {count}\n" in payload
        assert f"{prefix}_sum{series} {total}\n" in payload
        assert f'{prefix}_bucket{{backend="first",le="+Inf"}} {count}\n' in payload
        buckets = [int(line.rsplit(" ", 1)[1]) for line in payload.splitlines()
                   if line.startswith(f'{prefix}_bucket{{backend="first"')]
        assert buckets == sorted(buckets)
    assert 'agent_llm_duration_seconds_count{backend="new"}' not in old
    assert 'agent_llm_duration_seconds_count{backend="new"} 1' in new


def test_series_budget_preserves_registered_labels_and_additive_overflow(monkeypatch):
    monkeypatch.setattr(metrics, "_MAX_LABEL_SERIES", 2)
    registry = metrics.MetricsRegistry()
    counter = registry.counter("counter_total")
    assert registry.counter("counter_total") is counter
    gauge = registry.gauge("inflight")
    histogram = registry.histogram("duration", buckets=(1.0,))
    for model in ("a", "b", "c", "d", "a"):
        labels = {"model": model}
        counter.inc(labels=labels)
        gauge.inc(labels=labels)
        histogram.observe(2, labels=labels)
    rendered = registry.render()
    assert 'counter_total{model="a"} 2' in rendered
    assert 'counter_total{overflow="true"} 2' in rendered
    assert 'duration_count{overflow="true"} 2' in rendered
    assert 'duration_sum{overflow="true"} 4' in rendered
    assert 'inflight{overflow="true"}' not in rendered
    assert 'model="c"' not in rendered


@pytest.mark.parametrize("owner_id", [_OWNER, "local/main"])
def test_timeline_rotation_and_late_tool_preserve_summary(tmp_path, monkeypatch, owner_id):
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

    gateway, owners, home = _seed(tmp_path, owner=owner_id)
    (home / "runtime.db").unlink()
    RuntimeRepository(home / "runtime.db")
    with sqlite3.connect(home / "runtime.db") as connection:
        connection.execute(
            "INSERT INTO task_runs (task_run_id, task_id, status, created_at, updated_at, closed_at) "
            "VALUES ('tr1', ?, 'COMPLETED', ?, ?, ?)",
            (_REQUEST, _T0 + 0.13, _T0 + 0.13, _T0 + 4.1),
        )
        connection.execute(
            "INSERT INTO agent_runs (agent_run_id, task_run_id, created_at, updated_at) "
            "VALUES ('ar1', 'tr1', ?, ?)",
            (_T0 + 0.13, _T0 + 0.13),
        )
        connection.execute(
            "INSERT INTO tool_operations "
            "(operation_id, agent_run_id, attempt_id, attempt_generation, tool_operation_generation, "
            "operation_type, status, created_at, updated_at, handler_started_at, settled_at) "
            "VALUES ('op1', 'ar1', 'att1', 1, 1, 'run_command', 'SUCCEEDED', ?, ?, ?, ?)",
            (_T0 + 2.25, _T0 + 2.3, _T0 + 2.26, _T0 + 2.3),
        )
    home.joinpath(*task_rounds._parts(_REQUEST)).unlink()
    monkeypatch.setattr(task_call_retention, "TELEMETRY_VOLUME_MAX_BYTES", 300)
    inspector = TaskCallInspector(home, owner_id=owner_id)
    bucket = task_call_retention.cold_segment_bucket
    for index in range(8):
        monkeypatch.setattr(task_call_retention, "cold_segment_bucket",
                            lambda period, at, index=index: bucket(period, _T0 + index * 86400))
        inspector.append_round(
            _REQUEST, {"started_at": _T0 + 0.2 + index * 0.1, "duration_ms": 100.0, "model": "m1"},
            create_if_missing=True, include_rounds=False,
        )
    args = dict(gateway_root=gateway, owners_dir=owners, request_id=_REQUEST)
    def forbid_round_body(*args, **kwargs):
        pytest.fail("时间线概要读取了合包轮次正文")

    with monkeypatch.context() as summary_patch:
        summary_patch.setattr(task_call_retention, "_read_round_rows", forbid_round_body)
        first = message_stage_timeline(**args, summary_only=True)
    assert "rounds" not in first["coverage"]
    assert first["summary"]["model_rounds"] == 8 and first["summary"]["managed_tool_count"] == 1
    with sqlite3.connect(home / "runtime.db") as connection:
        connection.execute(
            "INSERT INTO tool_operations "
            "(operation_id, agent_run_id, attempt_id, attempt_generation, tool_operation_generation, "
            "operation_type, status, created_at, updated_at, handler_started_at, settled_at) "
            "VALUES ('op2', 'ar1', 'att1', 1, 2, 'late', 'SUCCEEDED', ?, ?, ?, ?)",
            (_T0 + 3.0, _T0 + 3.1, _T0 + 3.01, _T0 + 3.1),
        )

    result = message_stage_timeline(**args)
    summary = message_stage_timeline(**args, summary_only=True)
    assert not result["coverage"] and not summary["coverage"]
    starts = [stage["round"] for stage in result["stages"] if stage["stage"] == "model_call_started"]
    assert starts == list(range(1, 9))
    assert summary["stages"] == [] and summary["summary"] == result["summary"]
    assert summary["summary"]["managed_tool_count"] == 2
    assert summary["summary"]["managed_tool_total_ms"] == 150.0

    reference = inspector._read(_REQUEST)["_rounds"]
    assert reference["segments"]
    with task_call_retention._pack_db(home) as db:
        oldest = db.execute(
            "SELECT segment, last_seq FROM rounds WHERE task_id=? ORDER BY first_seq LIMIT 1", (_REQUEST,)
        ).fetchone()
    (home / "data" / "telemetry" / "task_calls_segments" / oldest["segment"]).unlink()
    missing = message_stage_timeline(**args)
    assert missing["coverage"]["rounds"].startswith("partial:")
    starts = [stage["round"] for stage in missing["stages"] if stage["stage"] == "model_call_started"]
    # 未能读取某一代的剩余轮次时，后续代仍以原序号呈现。
    assert starts and starts[-1] == 8 and 1 not in starts
    assert missing["summary"]["model_rounds"] == len(starts)
    missing_summary = message_stage_timeline(**args, summary_only=True)
    assert missing_summary["coverage"]["rounds"] == "partial:segment_missing"
    assert missing_summary["summary"]["model_rounds"] == 8


@pytest.fixture
def ledger_day(monkeypatch) -> date:
    # 账本在 record 时按 UTC 分桶；让本例的所有写入与精确日账断言共享该日期。
    recorded_at = cost_ledger.datetime.now(timezone.utc)

    class LedgerDateTime(datetime):
        @classmethod
        def now(cls, tz):
            return recorded_at.astimezone(tz)

    monkeypatch.setattr(cost_ledger, "datetime", LedgerDateTime)
    return recorded_at.date()


def test_cost_ledger_preserves_total_and_reopens_daily_aggregate(tmp_path, ledger_day):
    ledger = CostLedger(max_tenants=3, max_runs=3)
    for index in range(10_000):
        ledger.record(0.25, tenant=f"tenant-{index}", run_id=f"run-{index}")
    assert ledger.total_cost() == 2500
    assert len(ledger._tenant_usd) == len(ledger._run_usd) == 3
    assert ledger.coverage()["tenant_evicted"] and ledger.coverage()["run_evicted"]

    database = tmp_path / "private" / "cost.sqlite3"
    persistent = CostLedger(max_tenants=2, max_runs=3, database=database)
    for index in range(10):
        persistent.record(0.25, tenant=f"tenant-{index % 4}", run_id=f"run-{index}")
    assert persistent.flush(timeout=5)
    reopened = CostLedger(database=database)
    assert not persistent._tenant_usd
    assert reopened.total_cost() == 2.5
    assert reopened.tenant_cost("tenant-0") == 0.75
    assert reopened.tenant_day_cost("tenant-0", ledger_day) == 0.75
    assert reopened.coverage()["tenant_scope"] == "persisted"


def test_local_model_cost_producer_coalesces_pending_calls(tmp_path, monkeypatch, ledger_day):
    agent = SimpleNamespace(config=SimpleNamespace(local_cost_persistence="daily", my_agent_owner_id="owner-test"),
                            home_paths=SimpleNamespace(system_metrics_dir=tmp_path / "system" / "metrics"))
    ledger = llm_metrics.cost_ledger_for_agent(agent)
    assert local_cost_ledger(tmp_path / "system" / "metrics") is ledger
    entered, release = Event(), Event()
    batch_sizes = []
    persist = ledger._persist

    def hold_first_batch(batch):
        batch_sizes.append(len(batch))
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
        persist(batch)

    monkeypatch.setattr(ledger, "_persist", hold_first_batch)
    response = SimpleNamespace(usage={"input_tokens": 1_000_000, "output_tokens": 0})
    llm_metrics.record_run_cost("owner-test", "initial", "claude-sonnet-4-6", response, ledger=ledger)
    try:
        assert entered.wait(5)
        for _ in range(100):
            llm_metrics.record_run_cost("owner-test", "later", "claude-sonnet-4-6", response, ledger=ledger)
        assert ledger.coverage()["pending_records"] == 101
        assert ledger.run_cost("later") == 300
    finally:
        release.set()
    assert ledger.flush(timeout=5)
    assert batch_sizes == [1, 1]
    assert ledger.total_cost() == 303
    assert ledger.tenant_day_cost("owner-test", ledger_day) == 303
    assert ledger.coverage()["process_persistence_errors"] == 0


def test_cost_selector_records_missing_daily_placement_with_fixed_labels(tmp_path, monkeypatch):
    registry = metrics.MetricsRegistry()
    monkeypatch.setattr(metrics, "_DEFAULT_REGISTRY", registry)
    config = SimpleNamespace(local_cost_persistence="daily", my_agent_owner_id="")
    agent = SimpleNamespace(config=config)
    assert llm_metrics.cost_ledger_for_agent(agent) is global_cost_ledger()
    config.my_agent_owner_id = "owner-test"
    assert llm_metrics.cost_ledger_for_agent(agent) is global_cost_ledger()
    agent.home_paths = SimpleNamespace(system_metrics_dir=tmp_path / "system" / "metrics")
    config.local_cost_persistence = "memory"
    assert llm_metrics.cost_ledger_for_agent(agent) is global_cost_ledger()
    config.local_cost_persistence = "daily"
    assert llm_metrics.cost_ledger_for_agent(agent) is local_cost_ledger(agent.home_paths.system_metrics_dir)
    rendered = registry.render()
    assert 'agent_llm_cost_accounting_issues_total{reason="owner_missing"} 1' in rendered
    assert 'agent_llm_cost_accounting_issues_total{reason="runtime_path_missing"} 1' in rendered
    assert "owner-test" not in rendered


def test_daily_cost_write_failure_is_partial_and_emits_fixed_metric(tmp_path, monkeypatch):
    registry = metrics.MetricsRegistry()
    monkeypatch.setattr(metrics, "_DEFAULT_REGISTRY", registry)
    obstructed = tmp_path / "metrics"
    obstructed.write_text("not a directory")
    ledger = local_cost_ledger(obstructed)
    published = Event()
    inc = metrics.Counter.inc

    def observe(counter, amount=1, labels=None):
        inc(counter, amount, labels)
        if labels == {"reason": "write_error"}:
            published.set()

    monkeypatch.setattr(metrics.Counter, "inc", observe)
    ledger.record(3.0, tenant="private-owner", run_id="private-run")
    assert ledger.flush(timeout=5)
    assert published.wait(5)
    coverage = ledger.coverage()
    assert coverage["process_status"] == "partial"
    assert coverage["process_persistence_errors"] == 1
    assert coverage["last_persistence_error_code"]
    assert ledger.run_cost("private-run") == 3.0
    rendered = registry.render()
    assert 'agent_llm_cost_accounting_issues_total{reason="write_error"} 1' in rendered
    assert "private-owner" not in rendered and "private-run" not in rendered


@pytest.mark.parametrize("mode", ("daily", "memory", None))
def test_compact_auxiliary_cost_uses_runtime_mode_and_owner(tmp_path, monkeypatch, mode, ledger_day):
    registry = metrics.MetricsRegistry()
    memory = CostLedger()
    monkeypatch.setattr(metrics, "_DEFAULT_REGISTRY", registry)
    monkeypatch.setattr(llm_metrics, "_METRICS", None)
    monkeypatch.setattr(concurrency_metrics, "_METRICS", None)
    monkeypatch.setattr(cost_ledger, "_GLOBAL_LEDGER", memory)
    paths = home_paths(tmp_path / "runtime")
    config = SimpleNamespace(my_agent_owner_id="private-owner-a", model_name="claude-sonnet-4-6")
    if mode is not None:
        config.local_cost_persistence = mode
    response = ModelResponse("private-summary", "fixture", usage={
        "input_tokens": 1_000_000, "output_tokens": 0, "private_usage_field": "private-usage-value",
    })

    def generate(prompt):
        assert prompt == "private-prompt"
        return response

    agent = SimpleNamespace(config=config, home_paths=paths, backend=SimpleNamespace(generate=generate))
    request = AuxiliaryModelCallRequest(
        agent=agent, prompt="private-prompt", request_id="private-request", run_id="private-run",
        purpose="conversation_compact_summary",
    )
    assert generate_auxiliary_model_response(request) is response
    if mode == "daily":
        daily = local_cost_ledger(paths.system_metrics_dir)
        assert daily.flush(timeout=5)
        database = paths.system_metrics_dir / "local-model-cost.sqlite3"
        with closing(sqlite3.connect(database)) as connection:
            rows = connection.execute("SELECT tenant, day, usd FROM cost_totals").fetchall()
        day = ledger_day.isoformat()
        assert set(rows) == {("", "", 3.0), ("private-owner-a", "", 3.0), ("private-owner-a", day, 3.0)}
        assert "private-usage-value" not in repr(rows)
        assert daily.tenant_cost("private-owner-b") == memory.total_cost() == 0
        assert daily.run_cost("private-run") == 3
    else:
        assert not paths.system_metrics_dir.exists()
        assert memory.tenant_cost("private-owner-a") == memory.run_cost("private-run") == 3
        assert memory.tenant_cost("private-owner-b") == 0
    exposition = registry.render()
    assert 'agent_llm_cost_usd_total{model="claude-sonnet-4-6"} 3' in exposition
    assert "private-" not in exposition
