"""LLM: 供应商准入延后重排与续跑退避抖动（2026-11-27 60 路压测 P1：w46 data_corruption）。

真机证据：上一模型调用成功后 note_success 清掉了内存里的失败期（logical_call_id 为空），同一回合的下一调用被
端点共享退避（ProviderRetryBlocked）拦下；重排标记不带失败期身份，旧实现把这种正常形态当成
"provider admission deferral cannot advance the retry episode" 数据损坏，整轮以 data_corruption 失败。

规则：
- 准入延后（请求从未发出）只按共享退避放行时刻重排，计数与失败期一律以请求文件为准，不推进、不清除。
- 其余失败期身份失配仍 fail-closed，但错误信息写清失配字段与标记/文件两侧的值。
- 续跑退避加只向后的抖动错峰；抖动不得把原本赶得上请求期限的续跑推过期限。
"""

from __future__ import annotations

import time

import pytest

from agent_py_agent.agent.concurrency import retry as retry_module
from agent_py_agent.agent.gateway_parts import recovery
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.queue_service import claim_request
from agent_py_agent.agent.gateway_parts.recovery import (
    ProviderTransientResume,
    provider_resume_count,
    provider_retry_episode,
    requeue_provider_transient_processing,
)
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.tests.test_hc65_terminal_replay_and_request_episodes import _claim


# 函数用途: 构造一份处于 processing 的最小请求载荷。
def _fresh(**marker):
    payload = {"id": "req-1", "status": "processing", "execution_attempt_id": "att-1", "lease_epoch": 3,
               "lease_owner": "owner-a"}
    if marker:
        payload["active_turn_recovery"] = dict({"schema_version": recovery._ACTIVE_TURN_RECOVERY_SCHEMA,
                                                "request_id": "req-1"}, **marker)
    return payload


# 函数用途: 生成一份带活动失败期（call-a/代次 1、已续跑 2 次）的请求载荷。
def _fresh_with_episode(first_failed_at=None, deadline_at=None):
    now = time.time()
    return _fresh(provider_logical_call_id="call-a", provider_episode_generation=1, provider_resume_count=2,
                  provider_first_failed_at=first_failed_at or now - 60,
                  provider_retry_deadline_at=deadline_at or now + 3600)


# 函数用途: 固定抖动取值（0~1 的比例，乘以抖动上限）。
def _pin_jitter(monkeypatch, fraction):
    monkeypatch.setattr(retry_module.random, "uniform", lambda low, high: low + (high - low) * fraction)


def test_deferral_without_episode_identity_requeues_instead_of_data_corruption(monkeypatch):
    _pin_jitter(monkeypatch, 0.0)
    before = time.time()
    not_before = before + 40
    payload = recovery._provider_transient_requeued_payload(
        _fresh(provider_resume_count=1), "req-1", "att-1",
        ProviderTransientResume(0, "PROVIDER_RETRY_BLOCKED", not_before_at=not_before, admission_deferred=True))
    marker = payload["active_turn_recovery"]
    assert payload["status"] == "pending" and payload["not_before_at"] == pytest.approx(not_before, abs=0.01)
    # 计数以文件为准（标记里的 0 不覆盖已用掉的 1 次），也不推进。
    assert marker["provider_resume_count"] == 1 == provider_resume_count(payload)
    assert "provider_logical_call_id" not in marker and provider_retry_episode(payload) is None
    # 准入延后从不开始失败期计时。
    assert marker["provider_first_failed_at"] == 0.0 and marker["provider_retry_deadline_at"] == 0.0


def test_deferral_without_identity_keeps_the_active_episode_untouched(monkeypatch):
    _pin_jitter(monkeypatch, 0.0)
    fresh = _fresh_with_episode()
    before = provider_retry_episode(fresh)
    payload = recovery._provider_transient_requeued_payload(
        fresh, "req-1", "att-1",
        ProviderTransientResume(7, "PROVIDER_RETRY_BLOCKED", not_before_at=time.time() + 5, admission_deferred=True))
    assert provider_retry_episode(payload) == before
    assert provider_resume_count(payload) == 2


def test_failure_update_without_identity_still_fails_closed_with_field_details():
    with pytest.raises(DataCorruptionError) as caught:
        recovery._provider_transient_requeued_payload(
            _fresh_with_episode(), "req-1", "att-1", ProviderTransientResume(3, "PROVIDER_UNAVAILABLE"))
    message = str(caught.value)
    assert "missing the active episode identity" in message
    assert "fields=logical_call_id,episode_generation" in message
    assert "file_logical_call_id='call-a'" in message and "file_episode_generation=1" in message


@pytest.mark.parametrize(("call_id", "generation", "fields"), [
    ("call-b", 1, "fields=logical_call_id "),
    ("call-a", 2, "fields=episode_generation "),
])
def test_episode_mismatch_names_exactly_the_mismatched_field(call_id, generation, fields):
    with pytest.raises(DataCorruptionError) as caught:
        recovery._provider_transient_requeued_payload(
            _fresh_with_episode(), "req-1", "att-1",
            ProviderTransientResume(3, "PROVIDER_UNAVAILABLE", logical_call_id=call_id, episode_generation=generation))
    message = str(caught.value)
    assert "requires success acknowledgement" in message and fields in message
    assert f"marker_logical_call_id={call_id!r}" in message and f"marker_episode_generation={generation}" in message


def test_invalid_identity_and_flag_name_the_bad_field():
    with pytest.raises(DataCorruptionError, match="fields=episode_generation "):
        recovery._provider_transient_requeued_payload(
            _fresh(), "req-1", "att-1",
            ProviderTransientResume(1, "PROVIDER_UNAVAILABLE", logical_call_id="call-a", episode_generation=0))
    with pytest.raises(DataCorruptionError, match="field=admission_deferred type=int"):
        recovery._provider_transient_requeued_payload(
            _fresh(), "req-1", "att-1", ProviderTransientResume(1, "PROVIDER_UNAVAILABLE", admission_deferred=1))


@pytest.mark.parametrize(("count", "base"), [(1, 30.0), (2, 120.0)])
def test_resume_delay_is_jittered_only_forward(monkeypatch, count, base):
    for fraction, factor in ((0.0, 1.0), (1.0, 1.5)):
        _pin_jitter(monkeypatch, fraction)
        before = time.time()
        payload = recovery._provider_transient_requeued_payload(
            _fresh(), "req-1", "att-1", ProviderTransientResume(count, "PROVIDER_UNAVAILABLE"))
        after = time.time()
        assert before + base * factor <= payload["not_before_at"] <= after + base * factor


def test_jitter_never_pushes_a_resume_past_the_request_deadline(monkeypatch):
    _pin_jitter(monkeypatch, 1.0)
    now = time.time()
    # 基础退避 30 s 赶得上 40 s 后的期限；满抖动 45 s 会越过期限，此时回落到无抖动的放行时刻。
    fresh = _fresh(provider_resume_count=0, provider_first_failed_at=now - 1, provider_retry_deadline_at=now + 40)
    payload = recovery._provider_transient_requeued_payload(
        fresh, "req-1", "att-1", ProviderTransientResume(1, "PROVIDER_UNAVAILABLE"))
    assert payload["not_before_at"] < now + 40
    assert payload["not_before_at"] == pytest.approx(time.time() + 30, abs=1.0)


# LLM: 端到端走真实请求文件：成功清掉失败期后的准入延后能重排、重新认领，且不留下失败期。
# 函数用途: 复现 w46 形态（标记无失败期身份）并确认请求回到队列可再次认领。
def test_requeue_after_success_cleared_episode_reclaims_cleanly(tmp_path):
    _, paths, first = _claim(tmp_path)
    assert requeue_provider_transient_processing(paths, first.path, first.request_id, ProviderTransientResume(
        0, "PROVIDER_RETRY_BLOCKED", not_before_at=time.time(), expected_execution_attempt_id=first.execution_attempt_id,
        expected_lease_epoch=first.lease_epoch, admission_deferred=True,
    ))
    pending = paths.inbox / first.path.name
    payload = read_json_file(pending)
    assert payload["status"] == "pending" and provider_retry_episode(payload) is None
    assert provider_resume_count(payload) == 0
    second = claim_request(paths, pending)
    assert second is not None and second.request_id == first.request_id
