# LLM: 真实账本 + 真实会话用量库 + 真实收口服务，复现长回合里 live Compact 摘要调用与主调用并发时的用量检查点和收口；
#   不连网络，时钟与调用状态迁移全部由测试驱动。
# 模块用途: Batch 1 N1/N2 回归：在途状态不是累计事实，用量投影故障不改判已完成回合。
from __future__ import annotations

import logging
import sqlite3
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import _finalization_service
from agent_py_agent.agent.agent_core._finalization_service import FinalizationService
from agent_py_agent.agent.agent_core.model.call_runtime import (
    record_model_call_finished,
    record_model_provider_attempt,
)
from agent_py_agent.agent.backends.base import ModelResponse
from agent_py_agent.agent.backends.cache_diagnostics import request_surface
from agent_py_agent.agent.contracts.model_call_ledger import (
    ModelCallFirstTokenParams,
    ModelCallLedger,
    ModelCallLedgerContext,
    ModelCallStartedParams,
)
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.tests.test_f7_usage_accounting_contract import _settle
from agent_py_agent.tests.test_pp1118_w3_usage_checkpoint import (
    _finalize_ctx,
    _loop_params,
    _make_agent,
    _UsageFakeBackend,
)

_LIVE_SUMMARY_PURPOSE = "compact_live_tool_summary"


# 函数用途: 让一次 live Compact 摘要调用进入首 token 在途状态（与主调用共用 request/run 用量范围）。
def _start_live_summary(ledger, clock, thread_id: str, call_id: str) -> None:
    ledger.started(ModelCallStartedParams(call_id, "fake", "same-model", 100, request_id="request", run_id="run",
        metadata={"thread_id": thread_id, "purpose": _LIVE_SUMMARY_PURPOSE, "auxiliary": True,
                  "logical_call_id": call_id}))
    surface = request_surface({"model": "same-model", "messages": [{"role": "user", "content": "summary"}]},
                              "https://provider.invalid/v1")
    record_model_provider_attempt(ledger, call_id, {"status": "started", "attempt_id": call_id + "-http",
                                                    "request_surface": surface})
    clock.now += 0.5
    ledger.first_token(ModelCallFirstTokenParams(call_id))


# 函数用途: 结束一次在途的 live Compact 摘要调用。
def _finish_live_summary(ledger, clock, call_id: str) -> None:
    clock.now += 1.0
    response = ModelResponse(text="摘要", backend="fake", usage={"prompt_tokens": 100, "completion_tokens": 10})
    record_model_call_finished(ledger, call_id, response)


# 函数用途: 组装真实账本、会话库与收口服务。
def _harness(tmp_path):
    store = ConversationStore(tmp_path / "home" / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": "synthetic-owner"})
    clock = SimpleNamespace(now=10.0)
    agent = _make_agent(tmp_path, store, _UsageFakeBackend([]), clock)
    ledger = ModelCallLedger(context=ModelCallLedgerContext(now=lambda: clock.now))
    agent._model_call_ledger = ledger
    params = _loop_params(thread.thread_id, request_id="request", run_id="run")
    return store, thread, clock, ledger, FinalizationService(agent), params


# 函数用途: 读回持久用量行（重新打开会话库，确认是落盘事实）。
def _persisted_rows(store, thread_id: str):
    events, errors = ConversationStore(store.storage.root).model_usage.events_report(thread_id)
    assert not errors
    return [event.model_calls for event in events]


def test_live_summary_in_flight_at_checkpoint_does_not_poison_later_checkpoints_or_finalize(tmp_path, caplog):
    store, thread, clock, ledger, service, params = _harness(tmp_path)
    caplog.set_level(logging.WARNING, logger="agent_py_agent.agent.agent_core._finalization_service")

    _settle(ledger, clock, thread.thread_id, call_id="main-a", purpose="main", seconds=2, cached=None)
    _start_live_summary(ledger, clock, thread.thread_id, "live-summary-b")
    # 主调用 A 收尾时摘要 B 正在出首 token：检查点必须照常落账。
    assert service.checkpoint_model_usage(params)
    _finish_live_summary(ledger, clock, "live-summary-b")
    last = _settle(ledger, clock, thread.thread_id, call_id="main-c", purpose="main", seconds=2, cached=None)
    # B 结束后在途计数回落，不是账本倒退；下一次检查点与最终收口都必须成功。
    assert service.checkpoint_model_usage(params)
    result = service.finalize(_finalize_ctx(params, last))
    assert result is not None
    assert "MODEL_USAGE_CHECKPOINT_FAILED" not in caplog.text
    assert "MODEL_USAGE_SETTLE_FAILED" not in caplog.text

    rows = _persisted_rows(store, thread.thread_id)
    assert rows, "checkpoints must persist usage rows"
    for row in rows:
        # 在途占用不写成累计事实；用途桶同一口径。
        assert row["status_counts"].get("started", 0) == 0
        assert row["status_counts"].get("first_token", 0) == 0
        for bucket in ("main", "auxiliary"):
            statuses = row.get("purpose_breakdown", {}).get(bucket, {}).get("status_counts", {})
            assert statuses.get("started", 0) == 0 and statuses.get("first_token", 0) == 0
    assert sum(row["physical_model_attempt_count"] for row in rows) == 3
    assert sum(row["status_counts"]["finished"] for row in rows) == 3
    assert sum(row["purpose_breakdown"]["auxiliary"]["status_counts"]["finished"] for row in rows) == 1
    assert sum(row["purpose_breakdown"]["main"]["status_counts"]["finished"] for row in rows) == 2
    summary = ConversationStore(store.storage.root).model_usage.summary(thread.thread_id)
    assert summary["provider"]["call_count"] == 3


def test_checkpoints_across_one_open_call_lifecycle_need_no_concurrency_to_stay_consistent(tmp_path):
    store, thread, clock, ledger, service, params = _harness(tmp_path)
    # 不需要 live Compact 也不需要第二个调用：同一调用 started→first_token→finished 之间各落一次账（重启前的失败路径收口即如此）。
    ledger.started(ModelCallStartedParams("main-open", "fake", "same-model", 100, request_id="request", run_id="run",
        metadata={"thread_id": thread.thread_id, "purpose": "main", "logical_call_id": "main-open"}))
    assert service.checkpoint_model_usage(params)
    clock.now += 0.5
    ledger.first_token(ModelCallFirstTokenParams("main-open"))
    assert service.checkpoint_model_usage(params)
    clock.now += 1.0
    last = ModelResponse(text="完成", backend="fake", usage={"prompt_tokens": 100, "completion_tokens": 10})
    record_model_call_finished(ledger, "main-open", last)
    assert service.checkpoint_model_usage(params)
    service.finalize(_finalize_ctx(params, last))
    rows = _persisted_rows(store, thread.thread_id)
    assert sum(row["physical_model_attempt_count"] for row in rows) == 1
    assert sum(row["status_counts"]["finished"] for row in rows) == 1
    assert all(row["status_counts"]["started"] == 0 == row["status_counts"]["first_token"] for row in rows)


def test_rows_persisted_with_live_status_counts_by_older_builds_do_not_fail_later_snapshots(tmp_path):
    store, thread, clock, ledger, service, params = _harness(tmp_path)
    _settle(ledger, clock, thread.thread_id, call_id="main-a", purpose="main", seconds=2, cached=None)
    _start_live_summary(ledger, clock, thread.thread_id, "live-summary-b")
    snapshot = ledger.cumulative_summary(request_id="request", run_id="run")
    assert snapshot["status_counts"]["first_token"] == 1
    # 旧版本写下的“中毒”行：同一用量范围的增量行把在途 first_token=1 当成累计数落盘（线上 40+ 范围已存在）。
    store.model_usage.append_once({
        "event_id": "usage-legacy-live-status-row", "thread_id": thread.thread_id, "request_id": "request",
        "run_id": "run", "task_id": "task-1", "source": "gateway",
        "model_calls": {"schema": "model_call_summary.v1", **snapshot},
    })
    _finish_live_summary(ledger, clock, "live-summary-b")
    last = _settle(ledger, clock, thread.thread_id, call_id="main-c", purpose="main", seconds=2, cached=None)
    assert service.checkpoint_model_usage(params)
    service.finalize(_finalize_ctx(params, last))
    rows = _persisted_rows(store, thread.thread_id)
    # 终态与物理尝试仍是精确累计：旧行 2 次尝试 + 后续增量 1 次。
    assert sum(row["physical_model_attempt_count"] for row in rows) == 3
    assert sum(row["status_counts"]["finished"] for row in rows) == 3
    # 聚合视图（索引 totals 驱动的线程摘要）不会把旧行的在途数永久累加成“卡住的 1”；终态仍精确。
    summary = ConversationStore(store.storage.root).model_usage.summary(thread.thread_id)
    buckets = {name: row for name, row in summary["purpose_breakdown"].items() if isinstance(row, dict)}
    assert all(row["status_counts"].get("first_token", 0) == 0 for row in buckets.values())
    assert buckets["auxiliary"]["status_counts"]["finished"] == 1
    assert buckets["main"]["status_counts"]["finished"] == 2


def test_terminal_status_regression_is_still_reported_as_corruption(tmp_path):
    store, thread, clock, ledger, service, params = _harness(tmp_path)
    _settle(ledger, clock, thread.thread_id, call_id="main-a", purpose="main", seconds=2, cached=None)
    snapshot = ledger.cumulative_summary(request_id="request", run_id="run")
    request = {"thread_id": thread.thread_id, "request_id": "request", "run_id": "run", "task_id": "task-1",
               "source": "gateway", "model_calls": {"schema": "model_call_summary.v1", **snapshot}}
    store.model_usage.append_snapshot_once(request)
    regressed = {**snapshot, "status_counts": {**snapshot["status_counts"], "finished": 0}}
    with pytest.raises(DataCorruptionError, match="status_counts.finished"):
        store.model_usage.append_snapshot_once({**request, "model_calls": {"schema": "model_call_summary.v1",
                                                                           **regressed}})
    regressed_tokens = {**snapshot, "output_tokens": 0}
    with pytest.raises(DataCorruptionError, match="output_tokens"):
        store.model_usage.append_snapshot_once({**request, "model_calls": {"schema": "model_call_summary.v1",
                                                                           **regressed_tokens}})


@pytest.mark.parametrize("error", [DataCorruptionError("model usage cumulative snapshot regressed: x"),
                                   OSError("disk full")])
def test_finalize_keeps_completed_turn_when_usage_settle_fails(tmp_path, caplog, monkeypatch, error):
    store, thread, clock, ledger, service, params = _harness(tmp_path)
    last = _settle(ledger, clock, thread.thread_id, call_id="main-a", purpose="main", seconds=2, cached=None)

    # 函数用途: 模拟用量投影存储故障或损坏，只影响用量账写入。
    def broken_append(request):
        raise error

    monkeypatch.setattr(store.model_usage, "append_snapshot_once", broken_append)
    caplog.set_level(logging.ERROR, logger="agent_py_agent.agent.agent_core._finalization_service")
    result = service.finalize(_finalize_ctx(params, last))
    assert str(getattr(result, "runtime_status", "ok") or "ok") == "ok"
    assert "MODEL_USAGE_SETTLE_FAILED" in caplog.text
    assert type(error).__name__ in caplog.text
    assert f"thread_id={thread.thread_id}" in caplog.text and "request_id=request" in caplog.text
    # 只有宿主写成的账本损坏文案进日志（可定位字段）；其它异常不带原文。
    assert ("regressed: x" in caplog.text) is isinstance(error, DataCorruptionError)


def test_finalize_still_propagates_interrupts_raised_while_settling_usage(tmp_path, monkeypatch):
    store, thread, clock, ledger, service, params = _harness(tmp_path)
    last = _settle(ledger, clock, thread.thread_id, call_id="main-a", purpose="main", seconds=2, cached=None)

    # 函数用途: 模拟收口期间到达的取消/期限中断。
    def interrupted(request):
        raise InterruptedError("stop requested")

    monkeypatch.setattr(store.model_usage, "append_snapshot_once", interrupted)
    with pytest.raises(InterruptedError):
        service.finalize(_finalize_ctx(params, last))


@pytest.mark.parametrize("error", [sqlite3.OperationalError("database is locked"), OSError("disk full")])
def test_a_token_count_that_cannot_be_written_never_costs_the_answer(tmp_path, caplog, monkeypatch, error):
    """12-22 实测：别的程序占住统计库 30 秒，三个已经写好的答复变成“任务处理失败”。"""
    _store, thread, clock, ledger, service, params = _harness(tmp_path)
    last = _settle(ledger, clock, thread.thread_id, call_id="main-a", purpose="main", seconds=2, cached=None)

    def refuse(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(_finalization_service, "append_session_token_usage", refuse)
    result = service.finalize(_finalize_ctx(params, last))
    assert result.response == last.text and result.runtime_status == "ok"
    assert result.cumulative_token_estimate == result.turn_token_estimate > 0
    assert "TOKEN_LEDGER_NOT_WRITTEN" in caplog.text and type(error).__name__ in caplog.text
