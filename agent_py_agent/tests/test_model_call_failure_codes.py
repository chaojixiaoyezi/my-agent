"""真实模型账本的失败码回归：仅合成异常，检查原 sink 与 SQLite。"""

from __future__ import annotations

import sqlite3
import ssl
from contextlib import closing
from types import SimpleNamespace
from urllib.error import URLError

import pytest

from agent_py_agent.agent.agent_core.model.call_runtime import record_model_call_failed
from agent_py_agent.agent.agent_core.model.llm_metrics import make_record_sink
from agent_py_agent.agent.agent_core.tool_model_generation import ModelCallAbandonedError
from agent_py_agent.agent.backends.errors import (
    ProviderConnectionError,
    ProviderRequestRejectedError,
    ProviderResponseError,
    ProviderTimeoutError,
    ProviderTransientError,
    ProviderUsageLimitError,
)
from agent_py_agent.agent.contracts.model_call_ledger import (
    ModelCallAdmissionClosedError,
    ModelCallAdmissionClosure,
    ModelCallLedger,
    ModelCallLedgerOptions,
    ModelCallStartedParams,
)
from agent_py_agent.agent.conversation.compact_guard import ConversationCompactError
from agent_py_agent.agent.runtime_db.schema import runtime_db_path


def _with_ssl_cause():
    exc = ProviderTransientError("synthetic disconnect")
    exc.__cause__ = URLError(ssl.SSLEOFError("synthetic EOF"))
    return exc


def _stored_failure(home, exc):
    agent = SimpleNamespace(
        config=SimpleNamespace(llm_call_records_enabled=True),
        home_paths=SimpleNamespace(owner_id="synthetic-owner", owner_home_dir=home),
    )
    ledger = ModelCallLedger(ModelCallLedgerOptions(record_sink=make_record_sink(agent)))
    ledger.started(ModelCallStartedParams("synthetic-call", "synthetic-backend", "synthetic-model", 3))
    record_model_call_failed(ledger, "synthetic-call", exc)
    record, = ledger.records()
    with closing(sqlite3.connect(runtime_db_path(home))) as conn:
        row, = conn.execute(
            "SELECT status, error_code, metadata_json FROM llm_call_records WHERE call_id=?",
            ("synthetic-call",),
        ).fetchall()
    return record, row


@pytest.mark.parametrize(
    ("make_error", "expected"),
    [
        pytest.param(
            lambda: ProviderUsageLimitError(
                "synthetic rate warning",
                status_code=429,
                details={"provider_error": {"error": {"code": "rate_limit_error"}}},
            ),
            "rate_limit_error",
            id="429-supplier-code",
        ),
        pytest.param(
            lambda: ProviderUsageLimitError("rate_limit_error is only prose here", status_code=429),
            "ProviderUsageLimitError",
            id="429-no-structured-code",
        ),
        pytest.param(
            lambda: ProviderTimeoutError("synthetic first-event timeout", stage="first_event"),
            "ProviderTimeoutError",
            id="first-event-timeout",
        ),
        pytest.param(_with_ssl_cause, "SSLEOFError", id="ssl-eof-under-urlerror"),
        pytest.param(
            lambda: ProviderRequestRejectedError(
                "synthetic rejection",
                status_code=422,
                details={"provider_error": {"error": {"code": "invalid_input"}}},
            ),
            "PROVIDER_REQUEST_REJECTED",
            id="4xx-retains-product-code",
        ),
        pytest.param(
            lambda: ProviderConnectionError("synthetic connection failure"),
            "PROVIDER_CONNECTION_FAILED",
            id="connection-retains-product-code",
        ),
        pytest.param(
            lambda: ProviderTransientError("synthetic busy", details={"error_code": "upstream_busy"}),
            "upstream_busy",
            id="structured-detail-code",
        ),
        pytest.param(
            lambda: ProviderResponseError("synthetic response failure", error_code="upstream_failure"),
            "upstream_failure",
            id="structured-attribute-code",
        ),
        pytest.param(
            lambda: ModelCallAbandonedError("synthetic abandoned call"),
            "MODEL_CALL_ABANDONED_BEFORE_SEND",
            id="abandoned-original-code",
        ),
        pytest.param(
            lambda: ConversationCompactError("synthetic compact reason", code="COMPACT_RETRY_PAYLOAD_CHANGED"),
            "COMPACT_RETRY_PAYLOAD_CHANGED",
            id="compact-original-code",
        ),
        pytest.param(
            lambda: ModelCallAdmissionClosedError(ModelCallAdmissionClosure("Stopped", "HOST_STOPPED")),
            "MODEL_CALL_ADMISSION_CLOSED",
            id="admission-original-code",
        ),
        pytest.param(lambda: RuntimeError("synthetic failure"), "RuntimeError", id="generic-typed-cause"),
    ],
)
def test_failed_call_reason_is_persisted_without_changing_type(tmp_path, make_error, expected):
    exc = make_error()
    record, (status, code, _) = _stored_failure(tmp_path, exc)
    assert status == record.status == "failed"
    assert record.error_type == type(exc).__name__
    assert code == record.error_code == expected


@pytest.mark.parametrize("field", ["provider_payload", "explicit_attribute"])
def test_sensitive_shape_is_not_recorded_in_failure_code(tmp_path, caplog, field):
    marker = "sk" + "-" + "dummy" * 6
    if field == "provider_payload":
        exc = ProviderUsageLimitError(
            "synthetic rate warning", status_code=429, details={"provider_error": {"code": marker}}
        )
    else:
        exc = ProviderResponseError("synthetic response failure", error_code=marker)
    record, (status, code, metadata) = _stored_failure(tmp_path, exc)
    expected = type(exc).__name__
    if marker in record.error_code + code + metadata + caplog.text:
        caplog.clear()
        pytest.fail("a synthetic sensitive-shaped value reached the record or log (value omitted)", pytrace=False)
    assert status == "failed"
    assert code == record.error_code == expected


def test_timed_out_call_row_names_its_timeout_stage(tmp_path):
    from agent_py_agent.agent.agent_core.model.call_runtime import (
        ModelCallTimeoutFacts,
        record_model_call_timeout,
    )

    agent = SimpleNamespace(
        config=SimpleNamespace(llm_call_records_enabled=True),
        home_paths=SimpleNamespace(owner_id="synthetic-owner", owner_home_dir=tmp_path),
    )
    ledger = ModelCallLedger(ModelCallLedgerOptions(record_sink=make_record_sink(agent)))
    ledger.started(ModelCallStartedParams("synthetic-call", "synthetic-backend", "synthetic-model", 3))
    record_model_call_timeout(ledger, ModelCallTimeoutFacts("synthetic-call", 30.0, "first_event", elapsed_seconds=30.0))
    record, = ledger.records()
    with closing(sqlite3.connect(runtime_db_path(tmp_path))) as conn:
        row, = conn.execute(
            "SELECT status, error_code FROM llm_call_records WHERE call_id=?", ("synthetic-call",)).fetchall()
    assert (record.status, record.error_code) == ("timed_out", "")
    assert row == ("failed", "timeout_first_event")
