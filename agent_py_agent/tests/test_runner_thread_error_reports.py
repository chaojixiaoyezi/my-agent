"""核验真实线程退出未确认与普通同码错误的诊断和出处。"""
from __future__ import annotations

import time

import pytest

from agent_py_agent.agent.backends import bounded_call
from agent_py_agent.agent.gateway_parts.request_errors import request_resource_exit_unconfirmed
from agent_py_agent.agent.runtime_errors import runtime_error_report
from agent_py_agent.tests.test_bounded_call_lifetime import _lost_ack
from agent_py_agent.tests.test_bounded_call_lifetime import tracked as tracked


def test_actual_bounded_worker_reports_only_its_original_exit_proof(monkeypatch, tracked):
    with _lost_ack(monkeypatch) as (seen, born, _release):
        with pytest.raises(bounded_call.BoundedCallExitUnconfirmedError) as caught:
            bounded_call.call_with_deadline(lambda: None, deadline=time.monotonic() + 0.3,
                                            resource_key="report-lost-ack", wait_for_exit=True)
        original = caught.value
        assert born.is_set() and seen["worker"] is original._call_origin.worker
        assert request_resource_exit_unconfirmed(original)
        report = runtime_error_report(original)
        assert report["error_code"] == "BOUNDED_CALL_EXIT_UNCONFIRMED"
        assert report["reason"] == "worker_exit_unconfirmed" and report["call_id"] == original.call_id
        assert report["category"] == "state" and report["recommended_action"] == "manual_review"
        assert not {"captured", "thread", "origin", "context_bundle"}.intersection(report)
        assert bounded_call.bounded_call_error_origin(original) is not None
        duplicate = type(original)(original.call_id, original.reason)
        duplicate._call_origin = original._call_origin
        assert bounded_call.bounded_call_error_origin(duplicate) is None


def test_ordinary_same_code_and_fields_never_gain_runner_authority():
    error = RuntimeError("ordinary failure")
    error.error_code = "TASK_RESOURCE_STOP_UNCONFIRMED"
    error.phase = "child_runner_worker_stop"
    error.runner_run_id = "claimed-run"
    error.runner_attempt_id = "claimed-attempt"
    assert not request_resource_exit_unconfirmed(error)
    report = runtime_error_report(error)
    assert report["category"] == "programmer_bug" and "recommended_action" not in report
