"""唤醒毒丸判定的纯函数合同：结果分类、同因连续段、总上限、两类退避与结案判定。

判定只看结构化事实（admission 码、异常类型与 error_code、报告字段），不读文案；未知码默认计数。
正向对照与反向断言成对出现；最后两例用纯函数重放 204f4ddf9 与 7b83c8730 的失败形态。
"""
from __future__ import annotations

import sqlite3
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends.errors import (
    ModelNotConfiguredError,
    ProviderConfigurationError,
    ProviderConnectionError,
    ProviderQuotaExhaustedError,
    ProviderRequestRejectedError,
    ProviderResponseError,
    ProviderTimeoutError,
    ProviderTransientError,
    ProviderUsageLimitError,
)
from agent_py_agent.agent.capability.skill_snapshot import SkillSnapshotError
from agent_py_agent.agent.contracts.model_call_ledger import (
    ModelCallAdmissionClosedError,
    ModelCallAdmissionClosure,
)
from agent_py_agent.agent.conversation import wake_poison
from agent_py_agent.agent.conversation.background_execution import BackgroundCompactSliceYield
from agent_py_agent.agent.conversation.wake_poison import (
    WAKE_ATTEMPT_ABANDONED,
    WAKE_ATTEMPT_GATEWAY_STOPPED,
    WAKE_ATTEMPT_PATH_CLAIMED,
    WAKE_ATTEMPT_PATH_QUOTA_FALLBACK,
    WAKE_ATTEMPT_PATH_REDELIVERY,
    WAKE_ATTEMPT_SUCCESS,
    WAKE_CLAIM_CANCELLED,
    WAKE_CLAIM_FINISHED,
    WAKE_CLAIM_NOT_EXECUTED,
    WAKE_CLAIM_YIELDED,
    WAKE_EXPECTED_WAIT_ADMISSIONS,
    WAKE_POISON_SAME_CAUSE_LIMIT_COUNT,
    WAKE_POISON_TOTAL_LIMIT_COUNT,
    WAKE_REASON_CHANNEL_UNAVAILABLE,
    WAKE_REASON_COMPACT_YIELD,
    WAKE_REASON_GATEWAY_STOPPED,
    WAKE_REASON_LEDGER_CORRUPT,
    WAKE_REASON_QUOTA_FALLBACK,
    WAKE_REASON_RUN_CANCELLED,
    WAKE_REASON_WAKE_NOT_SETTLED,
    WAKE_REDELIVERY_GIVE_UP_SECONDS,
    WAKE_UNCOUNTED_STALL_SECONDS,
    WAKE_VERDICT_BATCH_FAILURE,
    WAKE_VERDICT_FAILURE,
    WAKE_VERDICT_NEUTRAL,
    WAKE_VERDICT_REDELIVERY_FAILURE,
    WakeAttemptFacts,
    WakeAttemptVerdict,
    WakePoisonState,
    ensure_writable_state,
    ledger_corrupt_decision,
    mark_stall_alerted,
    needs_isolation,
    next_poison_state,
    poison_backoff_seconds,
    quarantine_decision,
    redelivery_backoff_seconds,
    stall_alert,
    verdict_for_admission,
    verdict_for_attempt,
    verdict_for_batch,
    verdict_for_error,
    verdict_for_missing_report,
    verdict_for_report,
)
from agent_py_agent.agent.runtime_db.operations import (
    RuntimeExecutionBusyError,
    RuntimeRecoveryRequiredError,
)
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.settings.model_provider_schema import ModelProfileError


def _failure(code: str) -> WakeAttemptVerdict:
    return WakeAttemptVerdict(WAKE_VERDICT_FAILURE, code)


def _feed(verdicts, *, start: float = 1000.0, step: float = 10.0) -> WakePoisonState:
    state = WakePoisonState()
    for index, verdict in enumerate(verdicts):
        state = next_poison_state(state, verdict, now=start + index * step)
    return state


def _sqlite_error(code: int | None) -> sqlite3.OperationalError:
    error = sqlite3.OperationalError("database is locked")
    if code is not None:
        error.sqlite_errorcode = code
    return error


# 合同清单写死在测试里：被测集合少一项或多一项都要让测试变红。
EXPECTED_WAITS = ("turn_interrupted", "terminal_task_link", "authority_recovery_required",
                  "wake_source_not_pending", "wake_source_changed", "im_subagent_capacity")


class TestAdmission:
    @pytest.mark.parametrize("admission", EXPECTED_WAITS)
    def test_expected_waits_are_not_counted(self, admission):
        assert verdict_for_admission(admission) == WakeAttemptVerdict(WAKE_VERDICT_NEUTRAL, f"admission:{admission}")

    def test_expected_wait_set_is_exactly_the_contract(self):
        assert frozenset(EXPECTED_WAITS) == WAKE_EXPECTED_WAIT_ADMISSIONS

    @pytest.mark.parametrize("admission", ["host_delivery_consumed", "wake_source_unreadable", "future_code_v9"])
    def test_any_other_admission_counts_without_registration(self, admission):
        assert verdict_for_admission(admission) == _failure(f"admission:{admission}")

    def test_empty_admission_is_a_caller_bug(self):
        with pytest.raises(ValueError):
            verdict_for_admission("  ")


class TestError:
    @pytest.mark.parametrize("error", [
        ProviderTransientError("overloaded"),
        ProviderUsageLimitError("rate limited"),
        ProviderTimeoutError("slow", stage="first_event"),
        ProviderQuotaExhaustedError("quota"),
        ModelNotConfiguredError(),
        RuntimeExecutionBusyError("busy"),
        RuntimeRecoveryRequiredError("unknown run"),
        InterruptedError(),
        BlockingIOError(),
        TimeoutError(),
        BackgroundCompactSliceYield(),
        _sqlite_error(5),
        _sqlite_error(6),
        _sqlite_error(517),
        OSError(28, "no space left"),
        _sqlite_error(13),
        KeyboardInterrupt(),
    ], ids=lambda error: type(error).__name__)
    def test_transient_types_are_not_counted(self, error):
        verdict = verdict_for_error(error)
        assert verdict.kind == WAKE_VERDICT_NEUTRAL and verdict.reason_code.startswith("error:")

    @pytest.mark.parametrize(("error", "reason"), [
        (ProviderRequestRejectedError("expired key", status_code=401), "error:PROVIDER_REQUEST_REJECTED:http_401"),
        (ProviderRequestRejectedError("billing", status_code=402), "error:PROVIDER_REQUEST_REJECTED:http_402"),
        (ProviderRequestRejectedError("forbidden", status_code=403), "error:PROVIDER_REQUEST_REJECTED:http_403"),
        (ProviderRequestRejectedError("no such model", status_code=404), "error:PROVIDER_REQUEST_REJECTED:http_404"),
        (ProviderRequestRejectedError("proxy auth", status_code=407), "error:PROVIDER_REQUEST_REJECTED:http_407"),
        (ProviderConnectionError("dns"), "error:PROVIDER_CONNECTION_FAILED"),
        (ProviderConfigurationError("bad endpoint"), "error:PROVIDER_CONFIGURATION_INVALID"),
    ], ids=["401", "402", "403", "404", "407", "connection", "configuration"])
    def test_environment_faults_are_not_counted(self, error, reason):
        assert verdict_for_error(error) == WakeAttemptVerdict(WAKE_VERDICT_NEUTRAL, reason)

    @pytest.mark.parametrize("status", [400, 413, 422])
    def test_request_level_rejections_still_count_with_their_status(self, status):
        error = ProviderRequestRejectedError("bad request", status_code=status)
        assert verdict_for_error(error) == _failure(f"error:PROVIDER_REQUEST_REJECTED:http_{status}")

    def test_host_shutdown_admission_rejection_is_not_counted(self):
        """sol2 复审 J17 栅栏的同类问题（2026-10-02）：宿主停机关门后在途唤醒的新模型调用被拒，改前按普通异常计数，
        每次重启部署都给健康唤醒记一次失败。现在本身和显式原因链包装的都不计数，原因码仍按结构化规则生成。"""
        admission = ModelCallAdmissionClosedError(
            ModelCallAdmissionClosure("HostShutdownInterrupted", "MODEL_CALL_INTERRUPTED_HOST_SHUTDOWN"))
        wrapped = RuntimeError("wake turn failed")
        wrapped.__cause__ = admission
        assert verdict_for_error(admission) == WakeAttemptVerdict(WAKE_VERDICT_NEUTRAL, "error:MODEL_CALL_ADMISSION_CLOSED")
        assert verdict_for_error(wrapped) == WakeAttemptVerdict(WAKE_VERDICT_NEUTRAL, "error:host_stopping:RuntimeError")

    def test_shutdown_neutrals_between_real_failures_still_reach_quarantine(self):
        """sol2 建议：停机拒绝不计数，但也不清零已有的真实失败；五次同因失败中间穿插停机，仍按原阈值隔离。"""
        admission = ModelCallAdmissionClosedError(
            ModelCallAdmissionClosure("HostShutdownInterrupted", "MODEL_CALL_INTERRUPTED_HOST_SHUTDOWN"))
        neutral, failure = verdict_for_error(admission), _failure("error:SKILL_TASK_BINDING_INVALID")
        assert neutral.kind == WAKE_VERDICT_NEUTRAL
        state = _feed([failure, neutral, failure, neutral, failure, neutral, failure, neutral, failure])
        assert (state.same_cause_count, state.total_count) == (5, 5)
        assert quarantine_decision(state) is not None

    def test_base_exceptions_are_not_counted(self):
        assert verdict_for_error(KeyboardInterrupt()) == WakeAttemptVerdict(
            WAKE_VERDICT_NEUTRAL, "error:base_exception:KeyboardInterrupt")

    @pytest.mark.parametrize(("error", "code"), [
        (SkillSnapshotError("SKILL_TASK_BINDING_INVALID"), "error:SKILL_TASK_BINDING_INVALID"),
        (ProviderResponseError("empty", error_code="MODEL_EMPTY_RESPONSE"), "error:MODEL_EMPTY_RESPONSE"),
        (ProviderRequestRejectedError("400"), "error:PROVIDER_REQUEST_REJECTED"),
        (DataCorruptionError("bad ledger"), "error:data_corruption:DataCorruptionError"),
        (ModelProfileError("profile missing"), "error:data_parse:ModelProfileError"),
        (RuntimeError("boom"), "error:programmer_bug:RuntimeError"),
        (KeyError("x"), "error:programmer_bug:KeyError"),
        (_sqlite_error(None), "error:sqlite_uncertain:OperationalError"),
        (_sqlite_error(1), "error:sqlite_uncertain:OperationalError"),
        (OSError(5, "input/output error"), "error:io:OSError"),
        (_sqlite_error(10), "error:sqlite_uncertain:OperationalError"),
    ], ids=lambda value: value if isinstance(value, str) else type(value).__name__)
    def test_other_errors_count_with_a_structured_code(self, error, code):
        assert verdict_for_error(error) == _failure(code)

    def test_message_text_never_changes_the_cause(self):
        first = verdict_for_error(ValueError("SKILL_TASK_BINDING_INVALID"))
        second = verdict_for_error(ValueError("something else entirely"))
        assert first == second and "SKILL_TASK_BINDING_INVALID" not in first.reason_code
        assert verdict_for_error(SkillSnapshotError("SKILL_TASK_BINDING_INVALID", "detail a")) == verdict_for_error(
            SkillSnapshotError("SKILL_TASK_BINDING_INVALID", "detail b"))

    def test_owner_capacity_run_index_and_retryable_history_preparation_are_uncounted(self):
        from agent_py_agent.agent.gateway_parts.request_errors import (
            GatewayHistoryPreparationPending,
        )
        from agent_py_agent.agent.subagents.services.persistence.owner_capacity import (
            OwnerCapacityUnavailable,
        )
        from agent_py_agent.agent.subagents.services.persistence.run_index import (
            SubagentRunIndexUnavailable,
        )

        assert verdict_for_error(SubagentRunIndexUnavailable("index busy")).kind == WAKE_VERDICT_NEUTRAL
        assert verdict_for_error(OwnerCapacityUnavailable("owner lock busy")).kind == WAKE_VERDICT_NEUTRAL

        retryable_history = GatewayHistoryPreparationPending(
            {"id": "req-1"},
            "thread-1",
            {"preflight_reason": "background_repair_pending"},
        )
        assert retryable_history.retryable is True
        assert verdict_for_error(retryable_history).kind == WAKE_VERDICT_NEUTRAL

        stuck_history = GatewayHistoryPreparationPending(
            {"id": "req-2"},
            "thread-1",
            {"repair_error": True},
        )
        assert stuck_history.retryable is False
        assert verdict_for_error(stuck_history) == _failure("error:GATEWAY_HISTORY_INDEX_PENDING")


class TestReport:
    def test_handled_report_is_success(self):
        assert verdict_for_report(SimpleNamespace(wake_handled=True), delivery_frozen=False) == WAKE_ATTEMPT_SUCCESS

    def test_missing_report_and_unsettled_rerun_count(self):
        assert verdict_for_missing_report() == _failure("run:no_report")
        unsettled = SimpleNamespace(wake_handled=False)
        assert verdict_for_report(unsettled, delivery_frozen=False) == _failure("run:delivery_not_committed")

    def test_unsettled_with_frozen_delivery_is_a_redelivery_failure(self):
        verdict = verdict_for_report(SimpleNamespace(wake_handled=False), delivery_frozen=True)
        assert verdict == WakeAttemptVerdict(WAKE_VERDICT_REDELIVERY_FAILURE, WAKE_REASON_CHANNEL_UNAVAILABLE)


    def test_none_is_not_a_report(self):
        with pytest.raises(ValueError):
            verdict_for_report(None, delivery_frozen=False)


class TestErrorCodeShape:
    @pytest.mark.parametrize("code", ["   ", "lower_case", "HAS SPACE", "X detail=1", ""])
    def test_malformed_error_codes_fall_back_to_category_and_class(self, code):
        error = RuntimeError("boom")
        error.error_code = code
        assert verdict_for_error(error) == _failure("error:programmer_bug:RuntimeError")

    def test_surrounding_whitespace_is_trimmed_from_a_real_code(self):
        error = RuntimeError("boom")
        error.error_code = "  SKILL_TASK_BINDING_INVALID "
        assert verdict_for_error(error) == _failure("error:SKILL_TASK_BINDING_INVALID")


class TestStreak:
    def test_same_cause_quarantines_exactly_at_the_limit(self):
        almost = _feed([_failure("error:X")] * (WAKE_POISON_SAME_CAUSE_LIMIT_COUNT - 1))
        assert quarantine_decision(almost) is None
        decision = quarantine_decision(next_poison_state(almost, _failure("error:X"), now=5000.0))
        assert decision is not None and decision.to_dict() == {
            "reason_code": "error:X", "same_cause_count": WAKE_POISON_SAME_CAUSE_LIMIT_COUNT,
            "total_count": WAKE_POISON_SAME_CAUSE_LIMIT_COUNT, "redelivery_failures": 0, "mixed_causes": False}

    def test_changed_cause_restarts_the_streak_but_total_keeps_counting(self):
        state = _feed([_failure("error:X")] * 4 + [_failure("error:Y")])
        assert (state.reason_code, state.same_cause_count, state.total_count) == ("error:Y", 1, 5)
        assert quarantine_decision(state) is None

    def test_neutral_results_neither_count_nor_break_the_streak(self):
        pattern = [_failure("error:X"), WakeAttemptVerdict(WAKE_VERDICT_NEUTRAL)] * (WAKE_POISON_SAME_CAUSE_LIMIT_COUNT - 1) + [_failure("error:X")]
        state = _feed(pattern)
        assert (state.same_cause_count, state.total_count) == (WAKE_POISON_SAME_CAUSE_LIMIT_COUNT, WAKE_POISON_SAME_CAUSE_LIMIT_COUNT)
        assert quarantine_decision(state) is not None

    def test_alternating_causes_hit_the_total_limit_as_mixed(self):
        alternating = [_failure("error:A"), _failure("error:B")] * (WAKE_POISON_TOTAL_LIMIT_COUNT // 2)
        assert quarantine_decision(_feed(alternating[:-1])) is None
        decision = quarantine_decision(_feed(alternating))
        assert decision is not None and decision.mixed_causes is True
        assert (decision.reason_code, decision.total_count) == ("error:B", WAKE_POISON_TOTAL_LIMIT_COUNT)

    def test_success_clears_everything(self):
        state = _feed([_failure("error:X")] * 4 + [WAKE_ATTEMPT_SUCCESS])
        assert state == WakePoisonState() and quarantine_decision(state) is None

    def test_unknown_verdict_kind_is_rejected(self):
        with pytest.raises(ValueError):
            next_poison_state(WakePoisonState(), WakeAttemptVerdict("mystery", "x"), now=1.0)

    # LLM: W3中neutral不改变已有失败首末时间，但必须刷新自己的30秒冷却。
    # 函数用途: 验证真实失败时间保留且未计数重试不立即到期。
    def test_failure_timestamps_keep_the_first_and_move_the_last(self):
        state = next_poison_state(WakePoisonState(), _failure("error:X"), now=100.0)
        assert (state.first_failed_at, state.last_failed_at) == (100.0, 100.0)
        state = next_poison_state(state, _failure("error:Y"), now=250.0)
        assert (state.first_failed_at, state.last_failed_at) == (100.0, 250.0)
        state = next_poison_state(state, WakeAttemptVerdict(WAKE_VERDICT_NEUTRAL), now=400.0)
        assert (state.first_failed_at, state.last_failed_at, state.next_attempt_at) == (100.0, 250.0, 430.0)

    def test_abandoned_attempts_count_as_their_own_cause(self):
        state = _feed([WAKE_ATTEMPT_ABANDONED] * WAKE_POISON_SAME_CAUSE_LIMIT_COUNT)
        assert quarantine_decision(state).reason_code == "attempt:abandoned"


class TestBatchIsolation:
    def test_only_single_member_failures_count(self):
        failure = _failure("error:X")
        assert verdict_for_batch(failure, 1) == failure
        assert verdict_for_batch(failure, 3) == WakeAttemptVerdict(WAKE_VERDICT_BATCH_FAILURE, "error:X")
        for other in (WakeAttemptVerdict(WAKE_VERDICT_NEUTRAL), WAKE_ATTEMPT_SUCCESS):
            assert verdict_for_batch(other, 3) == other

    @pytest.mark.parametrize("size", [0, -1, True, 2.0])
    def test_batch_size_must_be_a_positive_integer(self, size):
        with pytest.raises(ValueError):
            verdict_for_batch(_failure("error:X"), size)

    def test_batch_failures_isolate_the_next_attempt_but_never_quarantine(self):
        batch = WakeAttemptVerdict(WAKE_VERDICT_BATCH_FAILURE, "error:X")
        state = next_poison_state(WakePoisonState(), batch, now=100.0)
        assert (state.batch_failures, state.next_attempt_at, needs_isolation(state)) == (1, 130.0, True)
        assert (state.same_cause_count, state.total_count) == (0, 0)
        assert quarantine_decision(_feed([batch] * 50)) is None
        assert needs_isolation(WakePoisonState()) is False

    def test_isolated_failures_count_and_keep_isolating_until_success(self):
        state = _feed([WakeAttemptVerdict(WAKE_VERDICT_BATCH_FAILURE, "error:X")]
                      + [_failure("error:X")] * (WAKE_POISON_SAME_CAUSE_LIMIT_COUNT - 1))
        assert needs_isolation(state) and quarantine_decision(state) is None
        assert quarantine_decision(next_poison_state(state, _failure("error:X"), now=9999.0)) is not None
        assert needs_isolation(next_poison_state(state, WAKE_ATTEMPT_SUCCESS, now=9999.0)) is False


class TestUncountedStall:
    WAIT = WakeAttemptVerdict(WAKE_VERDICT_NEUTRAL, "error:PROVIDER_CONNECTION_FAILED")

    # LLM: 两次neutral保持同一段起点、更新最新原因，并按第二次60秒退避而非保留零期限。
    # 函数用途: 验证未计数段元数据及递增冷却共同落入状态。
    def test_uncounted_run_tracks_count_start_and_latest_reason(self):
        state = next_poison_state(WakePoisonState(), self.WAIT, now=100.0)
        state = next_poison_state(state, WakeAttemptVerdict(WAKE_VERDICT_NEUTRAL, "admission:turn_interrupted"), now=200.0)
        assert (state.uncounted_count, state.uncounted_since, state.uncounted_reason_code) == (
            2, 100.0, "admission:turn_interrupted")
        assert (state.same_cause_count, state.total_count, state.next_attempt_at) == (0, 0, 260.0)

    def test_alert_fires_at_the_window_and_then_every_window(self):
        state = next_poison_state(WakePoisonState(), self.WAIT, now=0.0)
        assert stall_alert(state, now=WAKE_UNCOUNTED_STALL_SECONDS - 1) is None
        alert = stall_alert(state, now=WAKE_UNCOUNTED_STALL_SECONDS)
        assert alert is not None and alert.to_dict() == {
            "reason_code": "error:PROVIDER_CONNECTION_FAILED", "uncounted_count": 1, "uncounted_since": 0.0,
            "alert_number": 1}
        state = mark_stall_alerted(state, now=WAKE_UNCOUNTED_STALL_SECONDS)
        assert stall_alert(state, now=2 * WAKE_UNCOUNTED_STALL_SECONDS - 1) is None
        second = stall_alert(state, now=2 * WAKE_UNCOUNTED_STALL_SECONDS)
        assert second is not None and second.alert_number == 2

    def test_a_counted_failure_ends_the_run_and_its_alerts_but_other_kinds_do_not(self):
        state = mark_stall_alerted(next_poison_state(WakePoisonState(), self.WAIT, now=0.0), now=5.0)
        for kind, run in ((WAKE_VERDICT_BATCH_FAILURE, 2), (WAKE_VERDICT_REDELIVERY_FAILURE, 1)):
            kept = next_poison_state(state, WakeAttemptVerdict(kind, "x"), now=10.0)
            assert (kept.uncounted_count, kept.stall_alerts) == (run, 1)
        ended = next_poison_state(state, _failure("error:X"), now=10.0)
        assert (ended.uncounted_count, ended.uncounted_since, ended.uncounted_reason_code,
                ended.stall_alerts, ended.last_stall_alert_at) == (0, 0.0, "", 0, 0.0)

    # 批次失败同样不计数，所以也推进连续不计数段：一条唤醒一直批次失败，满 24 小时照样提醒。
    def test_batch_failures_advance_the_uncounted_run_and_raise_the_stall_alert(self):
        batch = WakeAttemptVerdict(WAKE_VERDICT_BATCH_FAILURE, "error:X")
        state = next_poison_state(WakePoisonState(), batch, now=100.0)
        assert (state.uncounted_count, state.uncounted_since, state.uncounted_reason_code) == (1, 100.0, "error:X")
        state = next_poison_state(state, batch, now=100.0 + WAKE_UNCOUNTED_STALL_SECONDS)
        assert state.uncounted_count == 2 and stall_alert(state, now=100.0 + WAKE_UNCOUNTED_STALL_SECONDS) is not None

    def test_the_alert_window_is_the_redelivery_window_of_24_hours(self):
        assert WAKE_UNCOUNTED_STALL_SECONDS == WAKE_REDELIVERY_GIVE_UP_SECONDS == 24 * 3600

    def test_uncounted_results_never_quarantine(self):
        assert quarantine_decision(_feed([self.WAIT] * 500)) is None

    # LLM: R2至少五次neutral且满24小时才隔离；不新增字段，失败计数仍保持零。
    # 函数用途: 验证达到最少次数后，临界点之前不隔离、恰满24小时隔离。
    @pytest.mark.parametrize("reason", ["", "error:RUN_RECOVERY_REQUIRED"])
    def test_uncounted_stall_quarantines_after_24h(self, reason):
        verdict = WakeAttemptVerdict(WAKE_VERDICT_NEUTRAL, reason)
        state = _feed([verdict] * (WAKE_POISON_SAME_CAUSE_LIMIT_COUNT - 1), start=100.0)
        before = next_poison_state(state, verdict, now=100.0 + WAKE_UNCOUNTED_STALL_SECONDS - 1)
        assert quarantine_decision(before) is None
        at_limit = next_poison_state(before, verdict, now=100.0 + WAKE_UNCOUNTED_STALL_SECONDS)
        decision = quarantine_decision(WakePoisonState.from_dict(at_limit.to_dict()))
        assert decision is not None
        assert decision.reason_code == (reason or "uncounted_stall_timeout")
        assert (decision.same_cause_count, decision.total_count, decision.mixed_causes) == (0, 0, False)

    # LLM: 旧提醒可证明时间跨度，但仍至少需要五次非batch尝试；纯批次始终豁免。
    # 函数用途: 验证兼容旧未退避账且不足五次neutral不隔离。
    def test_legacy_stall_alert_can_prove_timeout_but_batch_is_exempt(self):
        state = mark_stall_alerted(_feed([self.WAIT] * WAKE_POISON_SAME_CAUSE_LIMIT_COUNT, start=100.0),
                                   now=100.0 + WAKE_UNCOUNTED_STALL_SECONDS)
        state = replace(state, next_attempt_at=0.0)
        assert quarantine_decision(state) is not None
        assert quarantine_decision(replace(state, batch_failures=1)) is None

    # LLM: R2辨识重投写入的deadline，不能从900秒重投退避减去300秒neutral退避来造超时。
    # 函数用途: 验证五次neutral后交错重投，在24小时前不提前隔离，恰满才隔离。
    def test_redelivery_interleaving_does_not_quarantine_before_24h(self):
        state = _feed([self.WAIT] * WAKE_POISON_SAME_CAUSE_LIMIT_COUNT, start=0.0, step=100.0)
        redelivery = WakeAttemptVerdict(WAKE_VERDICT_REDELIVERY_FAILURE, WAKE_REASON_CHANNEL_UNAVAILABLE)
        for now in (1000.0, 2000.0, 3000.0, 4000.0, 5000.0):
            state = next_poison_state(state, redelivery, now=now)
            assert quarantine_decision(state) is None
        for now in (86300.0, 86390.0):
            before = next_poison_state(state, redelivery, now=now)
            assert quarantine_decision(before) is None
        at_limit = next_poison_state(state, redelivery, now=WAKE_UNCOUNTED_STALL_SECONDS)
        decision = quarantine_decision(at_limit)
        assert decision is not None and decision.reason_code == self.WAIT.reason_code

    # LLM: 历史重投不代表当前deadline仍由它写入；后续neutral覆盖后必须走neutral时间还原。
    # 函数用途: 验证共享期限不相等时不误用旧重投时间，仍能恰满一天结案。
    def test_neutral_after_redelivery_uses_its_own_rewritten_deadline(self):
        state = _feed([self.WAIT] * WAKE_POISON_SAME_CAUSE_LIMIT_COUNT, start=0.0, step=100.0)
        redelivery = WakeAttemptVerdict(WAKE_VERDICT_REDELIVERY_FAILURE, WAKE_REASON_CHANNEL_UNAVAILABLE)
        for now in (1000.0, 2000.0, 3000.0, 4000.0, 5000.0, 86000.0):
            state = next_poison_state(state, redelivery, now=now)
        before = next_poison_state(state, self.WAIT, now=86390.0)
        assert quarantine_decision(before) is None
        at_limit = next_poison_state(before, self.WAIT, now=WAKE_UNCOUNTED_STALL_SECONDS)
        assert quarantine_decision(at_limit) is not None

    # LLM: 提醒只证明时间，不代表已经重试至少五次；不足次数时任意提醒都不能隔离。
    # 函数用途: 验证少于五次neutral的旧账即使等满一天仍保留。
    @pytest.mark.parametrize("count", range(WAKE_POISON_SAME_CAUSE_LIMIT_COUNT))
    def test_uncounted_stall_requires_at_least_five_neutral_attempts(self, count):
        state = _feed([self.WAIT] * count, start=0.0)
        if count:
            state = mark_stall_alerted(state, now=WAKE_UNCOUNTED_STALL_SECONDS)
        assert quarantine_decision(state) is None

    # LLM: batch保持历史累计；R4明确窗口从首个neutral@100起算，不能把batch@0算成neutral起点。
    # 函数用途: 验证纯batch豁免，随后五次neutral在100+24小时才结案。
    def test_historical_batch_then_five_neutrals_can_quarantine(self):
        batch = WakeAttemptVerdict(WAKE_VERDICT_BATCH_FAILURE, "error:X")
        state = _feed([batch] * 10, start=0.0, step=WAKE_UNCOUNTED_STALL_SECONDS)
        assert quarantine_decision(state) is None
        state = next_poison_state(WakePoisonState(), batch, now=0.0)
        for now in (100.0, 200.0, 300.0, 400.0):
            state = next_poison_state(state, self.WAIT, now=now)
            assert quarantine_decision(state) is None
        before = next_poison_state(state, self.WAIT, now=WAKE_UNCOUNTED_STALL_SECONDS)
        assert quarantine_decision(before) is None
        state = next_poison_state(state, self.WAIT, now=100.0 + WAKE_UNCOUNTED_STALL_SECONDS)
        assert (state.uncounted_count, state.batch_failures) == (6, 1)
        decision = quarantine_decision(state)
        assert decision is not None and decision.reason_code == self.WAIT.reason_code

    # LLM: R3跨段批次累计不能扣掉新段neutral；两条分支各自只有五次neutral且走真实状态转移与严格读回。
    # 函数用途: 复现batch@0、failure@30后新段五次neutral的24小时边界。
    @pytest.mark.parametrize("latest,quarantines", [(86499.0, False), (86500.0, True)])
    def test_cross_streak_batch_does_not_deduct_new_neutrals(self, latest, quarantines):
        batch = WakeAttemptVerdict(WAKE_VERDICT_BATCH_FAILURE, "error:X")
        state = next_poison_state(WakePoisonState(), batch, now=0.0)
        state = next_poison_state(state, _failure("error:X"), now=30.0)
        assert (state.batch_failures, state.uncounted_count, state.last_failed_at) == (1, 0, 30.0)
        for now in (100.0, 200.0, 400.0, 800.0, latest):
            state = next_poison_state(state, self.WAIT, now=now)
            state = WakePoisonState.from_dict(state.to_dict())
        assert (state.batch_failures, state.uncounted_count, state.uncounted_since) == (1, 5, 100.0)
        assert needs_isolation(state) is True
        decision = quarantine_decision(state)
        assert (decision is not None) is quarantines
        if decision is not None:
            assert isinstance(decision, wake_poison.QuarantineDecision)
            assert decision.reason_code == self.WAIT.reason_code
            assert (decision.same_cause_count, decision.total_count, decision.mixed_causes) == (1, 1, False)

    # LLM: 即使直接调用公开纯函数，在计数失败后再次喂纯batch也不得冒充neutral超时；提醒同样不能授权隔离。
    # 函数用途: 保护跨段重置修复不会把长时间纯批次失败变成隔离结案。
    @pytest.mark.parametrize("prior_batches", [0, 1, 7])
    def test_cross_streak_pure_batches_remain_exempt(self, prior_batches):
        batch = WakeAttemptVerdict(WAKE_VERDICT_BATCH_FAILURE, "error:X")
        state = _feed([batch] * prior_batches, start=0.0, step=1.0)
        state = next_poison_state(state, _failure("error:X"), now=30.0)
        for now in (100.0, 200.0, 400.0, 800.0, 1000000.0):
            state = next_poison_state(state, batch, now=now)
            assert quarantine_decision(state) is None
        state = mark_stall_alerted(state, now=1000000.0)
        assert quarantine_decision(WakePoisonState.from_dict(state.to_dict())) is None

    # LLM: R4隔离只看neutral自己的24小时窗口；旧batch提醒窗口继续保留，不得授权提前结案。
    # 函数用途: 验证隔了一天才出现的五次neutral不能借用batch的起点。
    @pytest.mark.parametrize("latest,quarantines", [(91200.0, False), (176399.0, False), (176400.0, True)])
    def test_late_neutrals_start_their_own_stall_window(self, latest, quarantines):
        batch = WakeAttemptVerdict(WAKE_VERDICT_BATCH_FAILURE, "error:X")
        state = next_poison_state(WakePoisonState(), batch, now=0.0)
        state = mark_stall_alerted(state, now=86400.0)
        for now in (90000.0, 90100.0, 90300.0, 90600.0, latest):
            state = next_poison_state(state, self.WAIT, now=now)
            state = WakePoisonState.from_dict(state.to_dict())
        assert (state.batch_failures, state.uncounted_count, state.uncounted_since) == (1, 6, 0.0)
        assert (quarantine_decision(state) is not None) is quarantines

    # LLM: 旧模型的两个真实历史会压成同一状态；修复必须保留新段类型信息而非从deadline猜测。
    # 函数用途: 验证五次历史batch加新neutral与新纯batch不再混为同一持久状态。
    def test_neutral_and_pure_batch_histories_have_distinct_durable_windows(self):
        batch = WakeAttemptVerdict(WAKE_VERDICT_BATCH_FAILURE, "error:X")
        neutral = WakeAttemptVerdict(WAKE_VERDICT_NEUTRAL, "error:X")
        a = _feed([batch] * 5, start=0.0, step=1.0)
        a = next_poison_state(a, _failure("error:X"), now=30.0)
        b = next_poison_state(WakePoisonState(), _failure("error:X"), now=30.0)
        for now in (100.0, 200.0, 400.0, 800.0, 86500.0):
            a = next_poison_state(a, neutral, now=now)
        for now in (100.0, 200.0, 400.0, 800.0, 86770.0):
            b = next_poison_state(b, batch, now=now)
        a, b = (WakePoisonState.from_dict(state.to_dict()) for state in (a, b))
        assert a != b
        assert quarantine_decision(a) is not None
        assert quarantine_decision(b) is None

    # LLM: 历史有batch且没有neutral窗口证据的旧账不能凭原起点结案；首次新neutral才开始可信窗口。
    # 函数用途: 验证歧义旧账可读、不会误隔离，并在新窗口满24小时后实际收敛。
    def test_ambiguous_legacy_batch_state_restarts_a_trusted_neutral_window(self):
        legacy = WakePoisonState.from_dict({
            "uncounted_count": 100, "uncounted_since": 0.0, "uncounted_reason_code": self.WAIT.reason_code,
            "batch_failures": 1, "next_attempt_at": 90300.0,
        })
        assert quarantine_decision(legacy) is None
        for now in (90000.0, 90100.0, 90300.0, 90600.0):
            legacy = next_poison_state(legacy, self.WAIT, now=now)
            assert quarantine_decision(legacy) is None
        before = next_poison_state(legacy, self.WAIT, now=176399.0)
        assert quarantine_decision(before) is None
        at_limit = next_poison_state(legacy, self.WAIT, now=176400.0)
        assert quarantine_decision(WakePoisonState.from_dict(at_limit.to_dict())) is not None

    # LLM: 使用真实临时唤醒存储，不调模型、不发通知；至少五次neutral再核24小时隔离。
    # 函数用途: 验证五次未计数阻塞且满一天最终写成failed_permanently。
    def test_uncounted_timeout_moves_real_wake_to_quarantine(self, tmp_path):
        from agent_py_agent.tests.test_wake_attempt_store import _raise, _store

        store = _store(tmp_path)
        signal = _raise(store)
        verdict = verdict_for_error(RuntimeRecoveryRequiredError("blocked"))
        for index in range(WAKE_POISON_SAME_CAUSE_LIMIT_COUNT - 1):
            store.wakes.attempts.record(signal, verdict, now=100.0 + index * 1000.0)
        result = store.wakes.attempts.record(signal, verdict, now=100.0 + WAKE_UNCOUNTED_STALL_SECONDS)
        assert result.decision is not None
        settled = store.wakes.attempts.quarantine(signal.wake_signal_id, result.decision,
                                                now=100.0 + WAKE_UNCOUNTED_STALL_SECONDS)
        assert settled.settled is not None
        assert settled.settled.status == wake_poison.WAKE_STATUS_FAILED_PERMANENTLY
        assert store.wakes.pending_report()[0] == []


class TestBackoff:
    # LLM: RuntimeRecoveryRequiredError沿原neutral分类；只增加等待，不挪到计数失败或补成成功。
    # 函数用途: 验证真实阻塞异常按30到300秒递增退避。
    def test_uncounted_recovery_error_backs_off_without_counting_failures(self):
        state = WakePoisonState()
        verdict = verdict_for_error(RuntimeRecoveryRequiredError("unknown run"))
        for index, delay in enumerate((30.0, 60.0, 120.0, 240.0, 300.0, 300.0), 1):
            now = index * 1000.0
            state = next_poison_state(state, verdict, now=now)
            assert state.next_attempt_at == now + delay
            assert (state.uncounted_count, state.uncounted_since) == (index, 1000.0)
            assert (state.total_count, state.same_cause_count) == (0, 0)
            assert WakePoisonState.from_dict(state.to_dict()) == state

    # LLM: 回拨不得把重试期限放到当前未计数段起点或最近计数失败之前。
    # 函数用途: 验证neutral退避的时间下界。
    @pytest.mark.parametrize("state,expected", [
        (WakePoisonState(uncounted_count=1, uncounted_since=1000.0), 1060.0),
        (WakePoisonState(reason_code="error:X", same_cause_count=1, total_count=1,
                         first_failed_at=2000.0, last_failed_at=2000.0), 2030.0),
    ])
    def test_uncounted_backoff_respects_recorded_clock_floor(self, state, expected):
        result = next_poison_state(state, WakeAttemptVerdict(WAKE_VERDICT_NEUTRAL), now=940.0)
        assert result.next_attempt_at == expected

    def test_counted_failures_back_off_30_60_120_240_then_cap(self):
        assert [poison_backoff_seconds(n) for n in range(0, 8)] == [0.0, 30.0, 60.0, 120.0, 240.0, 300.0, 300.0, 300.0]
        state = next_poison_state(WakePoisonState(), _failure("error:X"), now=100.0)
        assert state.next_attempt_at == 130.0
        assert next_poison_state(state, _failure("error:X"), now=200.0).next_attempt_at == 260.0

    def test_backoff_grows_with_total_failures_even_when_causes_alternate(self):
        state = next_poison_state(WakePoisonState(), _failure("error:A"), now=100.0)
        state = next_poison_state(state, _failure("error:B"), now=200.0)
        assert (state.same_cause_count, state.next_attempt_at) == (1, 260.0)

    def test_redelivery_next_attempt_advances_with_each_failure(self):
        redelivery = WakeAttemptVerdict(WAKE_VERDICT_REDELIVERY_FAILURE, WAKE_REASON_CHANNEL_UNAVAILABLE)
        first = next_poison_state(WakePoisonState(), redelivery, now=1000.0)
        assert (first.next_attempt_at, first.first_redelivery_failed_at, first.last_redelivery_failed_at) == (
            1030.0, 1000.0, 1000.0)
        second = next_poison_state(first, redelivery, now=1100.0)
        assert (second.next_attempt_at, second.first_redelivery_failed_at, second.last_redelivery_failed_at) == (
            1160.0, 1000.0, 1100.0)

    def test_redelivery_uses_its_own_backoff_not_the_failure_one(self):
        redelivery = WakeAttemptVerdict(WAKE_VERDICT_REDELIVERY_FAILURE, WAKE_REASON_CHANNEL_UNAVAILABLE)
        state = _feed([redelivery] * 6, start=0.0, step=10.0)
        assert state.next_attempt_at == 50.0 + 900.0

    def test_redelivery_backs_off_to_a_fifteen_minute_cap(self):
        assert [redelivery_backoff_seconds(n) for n in (1, 2, 5, 6, 7, 60)] == [30.0, 60.0, 480.0, 900.0, 900.0, 900.0]


class TestRedelivery:
    def test_redelivery_failures_do_not_touch_the_failure_counts(self):
        redelivery = WakeAttemptVerdict(WAKE_VERDICT_REDELIVERY_FAILURE, WAKE_REASON_CHANNEL_UNAVAILABLE)
        state = _feed([redelivery] * 50)
        assert (state.same_cause_count, state.total_count, state.redelivery_failures) == (0, 0, 50)
        assert quarantine_decision(state) is None

    def test_redelivery_quarantines_once_the_window_reaches_24_hours(self):
        redelivery = WakeAttemptVerdict(WAKE_VERDICT_REDELIVERY_FAILURE, WAKE_REASON_CHANNEL_UNAVAILABLE)
        first = next_poison_state(WakePoisonState(), redelivery, now=0.0)
        just_before = next_poison_state(first, redelivery, now=WAKE_REDELIVERY_GIVE_UP_SECONDS - 1)
        assert quarantine_decision(just_before) is None
        at_limit = next_poison_state(just_before, redelivery, now=WAKE_REDELIVERY_GIVE_UP_SECONDS)
        decision = quarantine_decision(at_limit)
        assert decision is not None and decision.reason_code == "delivery:channel_unavailable"
        assert (decision.redelivery_failures, decision.mixed_causes) == (3, False)


# 本机时钟回拨（NTP 校时、休眠唤醒）时，"最近一次"的时间不能倒退，否则首次晚于最近一次，账就读不回来。
class TestClockRollback:
    def _readable(self, state):
        assert WakePoisonState.from_dict(state.to_dict()) == state
        return state

    def test_a_failure_after_a_60_second_rollback_keeps_time_moving_forward(self):
        state = next_poison_state(WakePoisonState(), _failure("error:X"), now=1000.0)
        state = self._readable(next_poison_state(state, _failure("error:X"), now=940.0))
        assert (state.first_failed_at, state.last_failed_at, state.same_cause_count) == (1000.0, 1000.0, 2)
        assert state.next_attempt_at == 1000.0 + poison_backoff_seconds(2)

    def test_a_redelivery_failure_after_a_rollback_keeps_time_moving_forward(self):
        redelivery = WakeAttemptVerdict(WAKE_VERDICT_REDELIVERY_FAILURE, "delivery:channel_unavailable")
        state = next_poison_state(WakePoisonState(), redelivery, now=1000.0)
        state = self._readable(next_poison_state(state, redelivery, now=940.0))
        assert (state.first_redelivery_failed_at, state.last_redelivery_failed_at) == (1000.0, 1000.0)
        assert state.next_attempt_at == 1000.0 + redelivery_backoff_seconds(2)

    def test_a_stall_alert_marked_after_a_rollback_is_not_before_the_run_start(self):
        state = next_poison_state(WakePoisonState(), TestUncountedStall.WAIT, now=1000.0)
        state = self._readable(mark_stall_alerted(state, now=940.0))
        assert state.last_stall_alert_at == 1000.0
        state = self._readable(mark_stall_alerted(state, now=2000.0))
        state = self._readable(mark_stall_alerted(state, now=1500.0))
        assert (state.stall_alerts, state.last_stall_alert_at) == (3, 2000.0)

    def test_uncounted_and_batch_results_after_a_rollback_stay_readable(self):
        state = next_poison_state(WakePoisonState(), TestUncountedStall.WAIT, now=1000.0)
        state = self._readable(next_poison_state(state, WakeAttemptVerdict(WAKE_VERDICT_BATCH_FAILURE, "error:X"), now=940.0))
        assert (state.uncounted_since, state.uncounted_count) == (1000.0, 2)


class TestReasonRequired:
    @pytest.mark.parametrize("kind", [WAKE_VERDICT_FAILURE, WAKE_VERDICT_BATCH_FAILURE, WAKE_VERDICT_REDELIVERY_FAILURE])
    @pytest.mark.parametrize("reason", ["", "   "], ids=["empty", "blank"])
    def test_failures_without_a_reason_are_rejected(self, kind, reason):
        with pytest.raises(ValueError):
            next_poison_state(WakePoisonState(), WakeAttemptVerdict(kind, reason), now=1.0)

    def test_neutral_and_success_do_not_need_a_reason(self):
        assert next_poison_state(WakePoisonState(), WakeAttemptVerdict(WAKE_VERDICT_NEUTRAL), now=1.0).uncounted_count == 1
        assert next_poison_state(WakePoisonState(), WAKE_ATTEMPT_SUCCESS, now=1.0) == WakePoisonState()


def test_ensure_writable_state_uses_the_same_rules_as_reading_back():
    state = _feed([_failure("error:X")])
    assert ensure_writable_state(state) == state
    for broken in (replace(state, first_failed_at=state.last_failed_at + 1), replace(state, reason_code=""),
                   replace(state, total_count=-1)):
        with pytest.raises(ValueError):
            ensure_writable_state(broken)


class TestStateShape:
    def test_round_trip(self):
        state = _feed([_failure("error:X"), _failure("error:X")])
        assert WakePoisonState.from_dict(state.to_dict()) == state

    # 类型用例都建立在一份其它字段完全自洽的状态上，确保拦下它的是类型检查而不是一致性检查。
    CONSISTENT = {"reason_code": "error:X", "same_cause_count": 1, "total_count": 2,
                  "first_failed_at": 1.0, "last_failed_at": 2.0}

    def test_the_consistent_base_is_accepted(self):
        assert WakePoisonState.from_dict({**WakePoisonState().to_dict(), **self.CONSISTENT}).total_count == 2

    @pytest.mark.parametrize("patch", [
        {"same_cause_count": True}, {"total_count": 1.5}, {"reason_code": 3}, {"next_attempt_at": "soon"},
        {"first_failed_at": -2.0}, {"last_failed_at": True}, {"redelivery_failures": -1},
    ])
    def test_bad_fields_are_rejected(self, patch):
        with pytest.raises(ValueError):
            WakePoisonState.from_dict({**WakePoisonState().to_dict(), **self.CONSISTENT, **patch})

    @pytest.mark.parametrize("patch", [
        {"last_failed_at": float("nan")}, {"next_attempt_at": float("inf")}, {"surprise": 1},
        {"same_cause_count": 3, "total_count": 2, "reason_code": "error:X", "first_failed_at": 1.0, "last_failed_at": 2.0},
        {"same_cause_count": 1, "total_count": 1, "reason_code": "", "first_failed_at": 1.0, "last_failed_at": 1.0},
        {"reason_code": "error:X"},
        {"total_count": 1, "same_cause_count": 1, "reason_code": "error:X", "first_failed_at": 5.0, "last_failed_at": 4.0},
        {"first_failed_at": 3.0},
        {"redelivery_failures": 1, "first_redelivery_failed_at": 9.0, "last_redelivery_failed_at": 8.0},
        {"last_redelivery_failed_at": 2.0},
        {"uncounted_reason_code": "error:X"},
        {"stall_alerts": 1},
        {"uncounted_count": 1, "uncounted_since": 5.0, "last_stall_alert_at": 6.0},
        {"uncounted_count": 1, "uncounted_since": 5.0, "stall_alerts": 1, "last_stall_alert_at": 4.0},
    ], ids=["nan", "inf", "unknown-key", "same-over-total", "count-without-code", "code-without-count",
            "first-after-last", "time-without-failure", "redelivery-first-after-last", "redelivery-time-without-failure",
            "uncounted-reason-without-run", "alerts-without-run", "alert-time-without-alert", "alert-before-run"])
    def test_non_finite_unknown_or_contradictory_states_are_rejected(self, patch):
        with pytest.raises(ValueError):
            WakePoisonState.from_dict({**WakePoisonState().to_dict(), **patch})

    def test_non_object_is_rejected(self):
        with pytest.raises(ValueError):
            WakePoisonState.from_dict(["not", "a", "dict"])


class TestNeutralWindowSchema:
    # LLM: 新字段的类型/窗口校验必须与原未知键拒绝共存；这里从真实状态构造再单独破坏一个条件。
    # 函数用途: 验证坏neutral计数、时间、越界及与批次矛盾的账仍拒绝读入。
    @pytest.mark.parametrize("patch", [
        {"neutral_count": True}, {"neutral_count": -1}, {"neutral_count": 1.5}, {"neutral_count": "5"},
        {"neutral_since": True}, {"neutral_since": -1.0}, {"neutral_since": float("inf")},
        {"neutral_count": None, "neutral_since": 100.0}, {"neutral_count": 0, "neutral_since": 100.0},
        {"neutral_count": 6}, {"neutral_since": 99.0}, {"batch_failures": 1}, {"neutral_future_key": 1},
    ])
    def test_invalid_neutral_windows_are_rejected(self, patch):
        state = _feed([WakeAttemptVerdict(WAKE_VERDICT_NEUTRAL)] * 5, start=100.0)
        with pytest.raises(ValueError):
            WakePoisonState.from_dict({**state.to_dict(), **patch})

    # LLM: 缺少新键的无batch旧账仍证明全段neutral；新字段不是放宽未知键校验的借口。
    # 函数用途: 验证旧纯neutral状态可读且保留已有24小时提醒证据。
    def test_unambiguous_legacy_neutral_window_is_preserved(self):
        state = WakePoisonState.from_dict({"uncounted_count": 5, "uncounted_since": 100.0,
            "stall_alerts": 1, "last_stall_alert_at": 86500.0})
        assert state.neutral_count is None
        assert quarantine_decision(state) is not None

    # LLM: counted failure终止旧窗口但不清掉批次隔离，success清空全部；下一次neutral必须重新起时。
    # 函数用途: 验证新窗口与既有failure/success生命周期一致。
    def test_failure_resets_window_but_success_clears_everything(self):
        batch = WakeAttemptVerdict(WAKE_VERDICT_BATCH_FAILURE, "error:X")
        state = next_poison_state(WakePoisonState(), batch, now=0.0)
        state = next_poison_state(state, WakeAttemptVerdict(WAKE_VERDICT_NEUTRAL), now=100.0)
        assert (state.neutral_count, state.neutral_since) == (1, 100.0)
        state = next_poison_state(state, _failure("error:X"), now=700.0)
        assert (state.neutral_count, state.neutral_since, state.batch_failures) == (0, 0.0, 1)
        state = next_poison_state(state, WakeAttemptVerdict(WAKE_VERDICT_NEUTRAL), now=900.0)
        assert (state.neutral_count, state.neutral_since) == (1, 900.0)
        assert next_poison_state(state, WAKE_ATTEMPT_SUCCESS, now=1000.0) == WakePoisonState()


class TestReplaysOfTodaysBadBuilds:
    def test_7b83c8730_programmer_bug_stops_after_five_claims(self):
        error = SkillSnapshotError("SKILL_TASK_BINDING_INVALID")
        state, now, claims = WakePoisonState(), 0.0, 0
        while quarantine_decision(state) is None and claims < 100:
            now = max(now, state.next_attempt_at)
            state = next_poison_state(state, verdict_for_error(error), now=now)
            claims += 1
        assert claims == WAKE_POISON_SAME_CAUSE_LIMIT_COUNT and now == 30 + 60 + 120 + 240
        assert quarantine_decision(state).reason_code == "error:SKILL_TASK_BINDING_INVALID"

    def test_204f4ddf9_nonexecuted_claim_stops_after_five_claims(self):
        state = _feed([verdict_for_admission("host_delivery_consumed")] * WAKE_POISON_SAME_CAUSE_LIMIT_COUNT)
        assert quarantine_decision(state).reason_code == "admission:host_delivery_consumed"


# 第 3 步 C1：一次尝试的结构化事实 → 判定总表（docs/design/WAKE_POISON_PILL.md 第 10 节；接线层只调这一处）。
class TestAttemptFacts:
    HANDLED = SimpleNamespace(wake_handled=True)
    UNHANDLED = SimpleNamespace(wake_handled=False)

    def test_new_reason_codes_are_exactly_the_contract(self):
        assert (WAKE_REASON_QUOTA_FALLBACK, WAKE_REASON_RUN_CANCELLED, WAKE_REASON_COMPACT_YIELD,
                WAKE_REASON_WAKE_NOT_SETTLED, WAKE_REASON_GATEWAY_STOPPED, WAKE_REASON_LEDGER_CORRUPT) == (
            "quota:fallback_notice", "run:cancelled", "run:compact_yield", "run:wake_not_settled",
            "attempt:gateway_stopped", "attempt:ledger_corrupt")
        assert WakeAttemptVerdict(WAKE_VERDICT_NEUTRAL, "attempt:gateway_stopped") == WAKE_ATTEMPT_GATEWAY_STOPPED

    @pytest.mark.parametrize("path", [WAKE_ATTEMPT_PATH_CLAIMED, WAKE_ATTEMPT_PATH_REDELIVERY, WAKE_ATTEMPT_PATH_QUOTA_FALLBACK])
    def test_an_error_wins_on_every_path(self, path):
        facts = WakeAttemptFacts(path=path, error=RuntimeError("boom"), report=self.HANDLED)
        assert verdict_for_attempt(facts) == verdict_for_error(RuntimeError("boom")) == _failure("error:programmer_bug:RuntimeError")
        transient = WakeAttemptFacts(path=path, error=ProviderTransientError("overloaded"))
        assert verdict_for_attempt(transient).kind == WAKE_VERDICT_NEUTRAL

    def test_quota_fallback_is_not_counted_even_when_nothing_was_delivered(self):
        facts = WakeAttemptFacts(path=WAKE_ATTEMPT_PATH_QUOTA_FALLBACK, report=self.UNHANDLED)
        assert verdict_for_attempt(facts) == WakeAttemptVerdict(WAKE_VERDICT_NEUTRAL, WAKE_REASON_QUOTA_FALLBACK)

    def test_redelivery_always_uses_the_frozen_delivery_rule(self):
        facts = WakeAttemptFacts(path=WAKE_ATTEMPT_PATH_REDELIVERY, report=self.UNHANDLED, delivery_frozen=False)
        assert verdict_for_attempt(facts) == WakeAttemptVerdict(WAKE_VERDICT_REDELIVERY_FAILURE, WAKE_REASON_CHANNEL_UNAVAILABLE)
        assert verdict_for_attempt(WakeAttemptFacts(path=WAKE_ATTEMPT_PATH_REDELIVERY, report=self.HANDLED)) == WAKE_ATTEMPT_SUCCESS
        with pytest.raises(ValueError):
            verdict_for_attempt(WakeAttemptFacts(path=WAKE_ATTEMPT_PATH_REDELIVERY, report=None))

    def test_not_executed_follows_the_admission_rule(self):
        waited = WakeAttemptFacts(claim_status=WAKE_CLAIM_NOT_EXECUTED, admission="turn_interrupted")
        assert verdict_for_attempt(waited) == WakeAttemptVerdict(WAKE_VERDICT_NEUTRAL, "admission:turn_interrupted")
        unknown = WakeAttemptFacts(claim_status=WAKE_CLAIM_NOT_EXECUTED, admission="host_delivery_consumed")
        assert verdict_for_attempt(unknown) == _failure("admission:host_delivery_consumed")
        with pytest.raises(ValueError):
            verdict_for_attempt(WakeAttemptFacts(claim_status=WAKE_CLAIM_NOT_EXECUTED, admission=""))

    @pytest.mark.parametrize(("status", "reason"), [(WAKE_CLAIM_CANCELLED, WAKE_REASON_RUN_CANCELLED),
                                                    (WAKE_CLAIM_YIELDED, WAKE_REASON_COMPACT_YIELD)])
    def test_cancelled_and_yielded_are_not_counted(self, status, reason):
        facts = WakeAttemptFacts(claim_status=status, report=self.UNHANDLED)
        assert verdict_for_attempt(facts) == WakeAttemptVerdict(WAKE_VERDICT_NEUTRAL, reason)

    def test_finished_without_a_report_counts_as_no_report(self):
        assert verdict_for_attempt(WakeAttemptFacts(claim_status=WAKE_CLAIM_FINISHED, report=None)) == _failure("run:no_report")

    def test_finished_and_handled_but_still_pending_counts_as_not_settled(self):
        facts = WakeAttemptFacts(claim_status=WAKE_CLAIM_FINISHED, report=self.HANDLED)
        assert verdict_for_attempt(facts) == _failure(WAKE_REASON_WAKE_NOT_SETTLED)

    def test_finished_and_unhandled_follows_the_report_rule(self):
        plain = WakeAttemptFacts(claim_status=WAKE_CLAIM_FINISHED, report=self.UNHANDLED, delivery_frozen=False)
        assert verdict_for_attempt(plain) == _failure("run:delivery_not_committed")
        frozen = WakeAttemptFacts(claim_status=WAKE_CLAIM_FINISHED, report=self.UNHANDLED, delivery_frozen=True)
        assert verdict_for_attempt(frozen) == WakeAttemptVerdict(WAKE_VERDICT_REDELIVERY_FAILURE, WAKE_REASON_CHANNEL_UNAVAILABLE)

    @pytest.mark.parametrize("facts", [WakeAttemptFacts(path="teleport"), WakeAttemptFacts(claim_status="exploded")])
    def test_unknown_path_or_claim_status_is_a_caller_bug(self, facts):
        with pytest.raises(ValueError):
            verdict_for_attempt(facts)

    def test_ledger_corrupt_decision_carries_no_counts(self):
        assert ledger_corrupt_decision().to_dict() == {"reason_code": WAKE_REASON_LEDGER_CORRUPT, "same_cause_count": 0,
                                                       "total_count": 0, "redelivery_failures": 0, "mixed_causes": False}


def test_environment_faults_are_judged_by_the_shared_backend_predicate(monkeypatch):
    from agent_py_agent.agent.backends import errors

    seen = []
    monkeypatch.setattr(errors, "is_provider_environment_fault", lambda exc: seen.append(type(exc).__name__) or True)
    assert verdict_for_error(RuntimeError("boom")).kind == WAKE_VERDICT_NEUTRAL
    assert seen == ["RuntimeError"] and wake_poison._is_uncounted is not None
