
from __future__ import annotations

import heapq
import logging
import sys
import threading
import time
import uuid
import weakref
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, fields
from itertools import count
from operator import attrgetter
from typing import Any

from ..backends.transport_timing import PROGRESS_STATUS
from ..common.fast_dataclass import fast_frozen, fast_replace
from .model_call_latency import MODEL_LATENCY_FIELDS, model_call_latency_facts

# LLM: 本模块是调用和累计用量的事实源；drain 仅读原弱集、记录与保留令牌以观察物理退出。
# 模块用途: 记录模型调用、真实用量与计时和传输事实，按 request/run 统计，并为宿主退出观察提供原对象快照。

# 门槛2 终审边界②(steward seq1622-2): stage 合同单一事实源下沉到账本层。
# ProviderTimeoutError 构造入口与 ModelCallLedger.timeout 写入入口共用同一
# 集合——异常生产入口封闭不能只靠异常构造器, 账本写入也必须 fail-closed,
# 否则旁路调用可写入未登记 stage 污染账本语义。四值 = 三值 + legacy
# provider_wall(历史兼容读取, 读取端按 wall_clock 族处理)。
TIMEOUT_STAGES = frozenset(
    {"first_event", "stream_idle", "wall_clock", "provider_declared", "provider_wall"}
)
# LLM: 超时"等待位置"的封闭集合（诊断用），与 TIMEOUT_STAGES 分开、且不参与任何放行/退避判定：
#   stage 回答"这次超时算哪一类"（决定重试语义），wait_phase 回答"超时卡在连接的哪一侧"（只供事后统计）。
#   handshake = WebSocket/TLS 握手还没完成、连接没打开。修法 A 把握手超时归成 first_event 才能被
#   回合层重试，代价是账本里两种超时不可区分，wait_phase 只补回这个区分，绝不回写 stage；
#   空串 = 调用方没有更细的位置可标注（历史记录与其余路径，读取端不要用空串回推"已连接"）。
#   值集合保持最小，将来要细分（如显式区分"已连接后等首事件"）再扩展。改动联测 test_responses_websocket。
TIMEOUT_WAIT_PHASES = frozenset({"", "handshake"})
MODEL_CALL_SUBMISSION_SKIPPED_EVENT = "submission_skipped_after_abandon"
MODEL_CALL_NOT_SENT_EVENT = "not_sent"
_TERMINAL_STATUSES = frozenset({"failed", "finished", "timed_out"})
# to_summary 输出的状态分布键（顺序即输出顺序）；新增状态只改这里，在途/终态归类随之推导。
_SUMMARY_STATUSES = ("started", "first_token", "finished", "failed", "timed_out")
# LLM: to_summary 状态分布里的在途占用：调用转入终态时从这里减回（observe_update），是此刻的在途数而不是累计事实；
#   终态首个获胜、不再改，只有终态计数随调用单调累计。由状态表减终态推导（以后加的非终态自动归入），
#   持久用量增量账（store_usage）据此只对终态做倒退校验。
MODEL_CALL_LIVE_STATUSES = frozenset(_SUMMARY_STATUSES) - _TERMINAL_STATUSES
# 没拿到供应商用量就结束的终态；已发起过 HTTP 尝试时，其本地估算输入单独记在 estimated.unfinished_*。
_UNFINISHED_STATUSES = frozenset({"failed", "timed_out"})
# 账本列名来自固定的用量字段，加载时生成并绑定读法，避免每次累计和汇总重新拼接属性名。
_USAGE_FIELD_KEYS = tuple(
    (
        name,
        sys.intern(f"provider_{name}"),
        sys.intern(f"provider_{name}_reported_call_count"),
        sys.intern(f"estimated_{name}") if name in ("input_tokens", "output_tokens") else None,
    )
    for name in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_write_input_tokens")
)
_PROVIDER_REPORTED_COUNT_READERS = tuple(
    (f"{name}_reported_call_count", attrgetter(count_key))
    for name, _, count_key, _ in _USAGE_FIELD_KEYS
)
_RECORD_TOKEN_READERS = tuple(
    (name, attrgetter(name))
    for name in ("accounted_input_tokens", "output_tokens", "cached_input_tokens", "cache_creation_input_tokens")
)
_PARTITIONED_USAGE_KEYS = (
    *(provider_key for _, provider_key, _, _ in _USAGE_FIELD_KEYS),
    *(estimated_key for _, _, _, estimated_key in _USAGE_FIELD_KEYS if estimated_key is not None),
    "estimated_unfinished_input_tokens",
    "estimated_unfinished_call_count",
    *(count_key for _, _, count_key, _ in _USAGE_FIELD_KEYS),
)
_PARTITIONED_USAGE_READERS = tuple((name, attrgetter(name)) for name in _PARTITIONED_USAGE_KEYS)
_PURPOSE_BUCKETS = ("main", "auxiliary", "decision", "probe:tool_capability")
# 进行中的调用多久没有任何活动（开始、首字、流活动、HTTP 尝试）就算失联，单位秒（6 小时）。远超任何供应商首字/静默超时，
#   只防“永远收不到结束或失败”的在途明细无限堆积：失联明细和已结束明细一样可以被裁，并计入 stale_open_calls_trimmed。
_OPEN_CALL_STALE_SECONDS = 21_600.0
_LOGGER = logging.getLogger(__name__)
# 停机准入栅栏关门后再登记新调用时抛出的固定错误码；已登记的调用不受影响，仍按首个终态规则结清。
MODEL_CALL_ADMISSION_CLOSED_ERROR_CODE = "MODEL_CALL_ADMISSION_CLOSED"


@fast_frozen
@dataclass(frozen=True, slots=True, weakref_slot=True)
class ModelCallLedgerOptions:
    max_records: int = 128
    # 在途调用无活动超过这么多秒算失联、可被裁剪（防泄漏），默认见 _OPEN_CALL_STALE_SECONDS。
    open_call_stale_seconds: float = _OPEN_CALL_STALE_SECONDS
    # 首终态提交后才通知，持久层失败不能改变模型调用结果。
    record_sink: Callable[[ModelCallRecord], None] | None = None


_DEFAULT_MODEL_CALL_CLOCK = time.monotonic


@fast_frozen
@dataclass(frozen=True, slots=True, weakref_slot=True)
class ModelCallLedgerContext:
    now: Callable[[], float] = _DEFAULT_MODEL_CALL_CLOCK


@fast_frozen
@dataclass(frozen=True, slots=True, weakref_slot=True)
class ModelCallStartedParams:
    call_id: str
    backend: str
    model: str
    input_tokens: int
    output_tokens_estimate: int = 0
    request_id: str = ""
    run_id: str = ""
    is_probe: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)


@fast_frozen
@dataclass(frozen=True, slots=True, weakref_slot=True)
class ModelCallFirstTokenParams:
    call_id: str
    output_tokens_seen: int = 1
    cache_suspected: bool = False


@fast_frozen
@dataclass(frozen=True, slots=True, weakref_slot=True)
class ModelCallActivityParams:
    call_id: str
    output_tokens_seen: int = 0


# LLM: provider_usage_fields=None 保留旧信封级来源；显式字段列表只声明已报告事实，不能用估算补供应商缺值。
# 类用途: 描述一次成功收尾的用量和结束事实，允许输入与输出各自保留不同来源。
@fast_frozen
@dataclass(frozen=True, slots=True, weakref_slot=True)
class ModelCallFinishParams:
    call_id: str
    output_tokens: int = 0
    input_tokens: int | None = None
    cached_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    provider_usage_reported: bool = False
    cache_suspected: bool = False
    # LLM: 流末结构化事实：空正文/断流类事故必须能从调用账本直接读出，而不是事后从别的事件反推。
    # 字段用途: 记录 provider stop_reason、运行时归一原因与本轮结束原因（诊断用，不参与裁决）。
    stop_reason: str = ""
    runtime_reason: str = ""
    turn_end_reason: str = ""
    truncated: bool = False
    provider_usage_fields: tuple[str, ...] | None = None


@fast_frozen
@dataclass(frozen=True, slots=True, weakref_slot=True)
class ModelCallTimeoutParams:
    call_id: str
    timeout_seconds: float
    timeout_stage: str
    # 门槛2: 掐断时刻的真实墙钟经过(now - record.started_at), 证据链贯通——
    # record 层时间戳 + 参数层 elapsed 双持, 不再断在调用点。
    elapsed_seconds: float = 0.0
    # 门槛2(终审补证 seq1613c): 最后活动到超时的静默时长; None=缺失/未计算,
    # 数值(含 0.0)=真实计算——「缺失/回退」与「真实零静默」结构化可辨识。
    idle_silence_seconds: float | None = None
    # 只用于诊断的等待位置（TIMEOUT_WAIT_PHASES 之一，空串=调用方没标注）；不参与任何放行/退避/重试判定。
    timeout_wait_phase: str = ""


@fast_frozen
@dataclass(frozen=True, slots=True, weakref_slot=True)
class ModelCallFailureParams:
    call_id: str
    error_type: str
    error_code: str = ""


@fast_frozen
@dataclass(frozen=True, slots=True, weakref_slot=True)
class ModelCallProviderAttemptParams:
    call_id: str
    attempt_id: str
    status: str
    method: str = ""
    path: str = ""
    http_status: int = 0
    error_type: str = ""
    retry_scheduled: bool = False
    request_surface: dict[str, Any] = field(default_factory=dict)
    # 字段用途: 传输分段计时快照（phase 当前阶段、phase_ms 已完成阶段毫秒），只有开启计时的调用才有。
    transport: dict[str, Any] = field(default_factory=dict)


# LLM: 调用身份及首个终态固定；可追加传输事实，provider_usage_fields 缺失仍沿历史全有或全无来源解释。
# 类用途: 保存一次物理模型调用的生命周期、token 来源和 HTTP 观察结果，供原累计账本更新。
@fast_frozen
@dataclass(frozen=True, slots=True, weakref_slot=True)
class ModelCallRecord:
    call_id: str
    backend: str
    model: str
    input_tokens: int
    output_tokens_estimate: int = 0
    request_id: str = ""
    run_id: str = ""
    status: str = "started"
    started_at: float = 0.0
    last_activity_at: float = 0.0
    first_token_at: float | None = None
    finished_at: float | None = None
    timeout_at: float | None = None
    failure_at: float | None = None
    first_token_latency_seconds: float | None = None
    total_latency_seconds: float | None = None
    output_tokens: int = 0
    accounted_input_tokens: int = 0
    cached_input_tokens: int = 0
    # LLM: 流末结构化事实（诊断）：空正文/断流事故不再需要从 attempt 事件侧反推。
    # 字段用途: 保存 provider stop_reason、运行时归一原因与本轮结束原因。
    stop_reason: str = ""
    runtime_reason: str = ""
    turn_end_reason: str = ""
    truncated: bool = False
    cache_creation_input_tokens: int = 0
    provider_usage_reported: bool = False
    output_tokens_seen: int = 0
    timeout_seconds: float | None = None
    timeout_stage: str = ""
    # 字段用途: 超时那一刻的连接侧位置（TIMEOUT_WAIT_PHASES 之一，只用于诊断）；handshake=握手未完成，空串=未标注。
    timeout_wait_phase: str = ""
    # 字段用途: 超时那一刻最后一次 HTTP 尝试正处在的传输阶段（transport_timing.TRANSPORT_PHASES 之一），未计时为空串。
    timeout_transport_phase: str = ""
    # 门槛2: 调用点算出的掐断时刻墙钟经过(now - started_at), 与 total_latency_seconds
    # 双持——total_latency 是 ledger 落账时刻自己算的, elapsed 是掐断时刻调用点算的,
    # 两者同源同值, 互相校验防账本自证。
    elapsed_seconds: float = 0.0
    # 门槛2(终审补证 seq1613c): 最后活动到超时的静默时长; None=缺失/未计算,
    # 数值(含 0.0)=真实计算——「缺失/回退」与「真实零静默」可辨识。
    idle_silence_seconds: float | None = None
    error_type: str = ""
    error_code: str = ""
    provider_attempt_count: int = 0
    provider_attempts: tuple[dict[str, Any], ...] = ()
    is_probe: bool = False
    cache_suspected: bool = False
    events: tuple[str, ...] = ("started",)
    metadata: dict[str, Any] = field(default_factory=dict)
    provider_usage_fields: tuple[str, ...] | None = None

    # 从账本准入到物理工作项开始。早期取消或无需调度的账本可没有这个观测。
    backend_dispatch_wait_seconds: float | None = None

    @property
    def effect_outcome(self) -> str:
        # 不能用“没有 HTTP 观察”反推没发送；只有发送边界明确拒绝才有这个结论。
        if self.status not in {"failed", "timed_out"} or self.provider_attempt_count:
            return ""
        if self.first_token_at is not None or self.provider_usage_reported:
            return ""
        if MODEL_CALL_SUBMISSION_SKIPPED_EVENT in self.events or MODEL_CALL_NOT_SENT_EVENT in self.events:
            return "not_started"
        return ""

    def elapsed_to_token(self, observed_at: float) -> float:
        return max(0.0, observed_at - self.started_at - (self.backend_dispatch_wait_seconds or 0.0))

    def usage_facts(self) -> dict[str, int | bool | None]:
        """只投影首个完成终态。没报缓存不等于零，更不能用首字延迟猜命中。"""
        if self.status != "finished":
            return {}
        reported = self.provider_usage_fields
        fields = reported or ()
        read = self.cached_input_tokens if "cache_read_input_tokens" in fields else None
        write = self.cache_creation_input_tokens if "cache_write_input_tokens" in fields else None
        return {
            "input_tokens": self.accounted_input_tokens, "output_tokens": self.output_tokens,
            "total_tokens": self.accounted_input_tokens + self.output_tokens,
            "input_reported": "input_tokens" in fields if reported is not None else None,
            "output_reported": "output_tokens" in fields if reported is not None else None,
            "cache_read_input_tokens": read, "cache_write_input_tokens": write,
            "cache_hit": read > 0 if read is not None else None,
        }

    # LLM: 只投影已有结构化事实；None 与空列表分别表示历史来源未知和本次未报告任何已知 token 字段。
    # 函数用途: 生成可序列化的调用明细，保留按字段用量来源以便诊断部分报告。
    def to_dict(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "backend": self.backend,
            "model": self.model,
            "input_tokens": self.input_tokens,
            "output_tokens_estimate": self.output_tokens_estimate,
            "request_id": self.request_id,
            "run_id": self.run_id,
            "status": self.status,
            "started_at": self.started_at,
            "last_activity_at": self.last_activity_at,
            "first_token_at": self.first_token_at,
            "backend_dispatch_wait_seconds": self.backend_dispatch_wait_seconds,
            "finished_at": self.finished_at,
            "timeout_at": self.timeout_at,
            "failure_at": self.failure_at,
            "first_token_latency_seconds": self.first_token_latency_seconds,
            "total_latency_seconds": self.total_latency_seconds,
            "output_tokens": self.output_tokens,
            "accounted_input_tokens": self.accounted_input_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "cache_creation_input_tokens": self.cache_creation_input_tokens,
            "provider_usage_reported": self.provider_usage_reported,
            "provider_usage_fields": list(self.provider_usage_fields) if self.provider_usage_fields is not None else None,
            "output_tokens_seen": self.output_tokens_seen,
            "timeout_seconds": self.timeout_seconds,
            "timeout_stage": self.timeout_stage,
            "timeout_wait_phase": self.timeout_wait_phase,
            "timeout_transport_phase": self.timeout_transport_phase,
            "elapsed_seconds": self.elapsed_seconds,
            "idle_silence_seconds": self.idle_silence_seconds,
            "error_type": self.error_type,
            "error_code": self.error_code,
            **({"effect_outcome": outcome} if (outcome := self.effect_outcome) else {}),
            "provider_attempt_count": self.provider_attempt_count,
            "provider_attempts": [dict(item) for item in self.provider_attempts],
            "is_probe": self.is_probe,
            "cache_suspected": self.cache_suspected,
            "events": list(self.events),
            "metadata": dict(self.metadata),
        }


# LLM: 原累计及用途分区共用计数实现，不建第二账本；同 call_id 更新按差值累计耗时，时钟缺失保留覆盖计数。
# 类用途: 增量累计调用、HTTP 尝试、token 和耗时，供总计与各用途分区使用同一计算规则。
@dataclass(slots=True)
class _ModelCallTotals:
    logical_call_counts: dict[tuple[str, str], int] = field(default_factory=dict)
    closed_logical_call_count: int = 0
    physical_model_attempt_count: int = 0
    provider_http_attempt_count: int = 0
    provider_http_retry_count: int = 0
    status_counts: dict[str, int] = field(default_factory=dict)
    # 按名记物理尝试次数：同一累计账分几次落盘时，增量行靠次数差值说清“这一行的调用用了哪些后端/模型”。
    backend_attempt_counts: dict[str, int] = field(default_factory=dict)
    model_attempt_counts: dict[str, int] = field(default_factory=dict)
    accounted_input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    provider_usage_call_count: int = 0
    estimated_usage_call_count: int = 0
    provider_input_tokens: int = 0
    provider_output_tokens: int = 0
    provider_cache_read_input_tokens: int = 0
    provider_cache_write_input_tokens: int = 0
    estimated_input_tokens: int = 0
    estimated_output_tokens: int = 0
    estimated_unfinished_input_tokens: int = 0
    estimated_unfinished_call_count: int = 0
    provider_input_tokens_reported_call_count: int = 0
    provider_output_tokens_reported_call_count: int = 0
    provider_cache_read_input_tokens_reported_call_count: int = 0
    provider_cache_write_input_tokens_reported_call_count: int = 0
    latency_totals: dict[str, int] = field(default_factory=lambda: dict.fromkeys(MODEL_LATENCY_FIELDS, 0))

    # LLM: 每个新 call_id 恰好调用一次；同 call_id 的状态变化必须走 observe_update，避免重复累计。
    #   后端/模型在 started 时定下、之后的更新不改，所以按名尝试次数只在这里加，保证只增不减。
    # 函数用途: 把一条新模型调用加入累计统计，并登记逻辑回合、后端、模型、初始状态及原时钟耗时。
    def observe_new(self, record: ModelCallRecord) -> None:
        logical_call_id = _logical_call_id(record)
        self.logical_call_counts[logical_call_id] = (
            self.logical_call_counts.get(logical_call_id, 0) + 1
        )
        self.physical_model_attempt_count += 1
        self.provider_http_attempt_count += max(0, record.provider_attempt_count)
        self.provider_http_retry_count += max(0, record.provider_attempt_count - 1)
        self.status_counts[record.status] = self.status_counts.get(record.status, 0) + 1
        if record.backend:
            self.backend_attempt_counts[record.backend] = self.backend_attempt_counts.get(record.backend, 0) + 1
        if record.model:
            self.model_attempt_counts[record.model] = self.model_attempt_counts.get(record.model, 0) + 1
        self._observe_usage_delta(None, record)
        self._observe_latency_delta(None, record)

    # LLM: replacement delta 维护当前终态分布和尝试数；身份字段变化也必须成对撤销旧值再登记新值。
    # 函数用途: 在同一调用收到首 token、完成、失败、超时或 HTTP 尝试事件时更新累计统计及耗时差值。
    def observe_update(
        self,
        previous: ModelCallRecord,
        current: ModelCallRecord,
    ) -> None:
        previous_logical = _logical_call_id(previous)
        current_logical = _logical_call_id(current)
        if previous_logical != current_logical:
            _decrement_counter(self.logical_call_counts, previous_logical)
            self.logical_call_counts[current_logical] = (
                self.logical_call_counts.get(current_logical, 0) + 1
            )
        if previous.status != current.status:
            _decrement_counter(self.status_counts, previous.status)
            self.status_counts[current.status] = self.status_counts.get(current.status, 0) + 1
        provider_delta = current.provider_attempt_count - previous.provider_attempt_count
        retry_delta = max(0, current.provider_attempt_count - 1) - max(
            0,
            previous.provider_attempt_count - 1,
        )
        self.provider_http_attempt_count = max(
            0,
            self.provider_http_attempt_count + provider_delta,
        )
        self.provider_http_retry_count = max(
            0,
            self.provider_http_retry_count + retry_delta,
        )
        # 迟到回报可能遇到已裁剪后重建的 scope。零值只保存出现过的名字，不对外报告尝试。
        if current.backend:
            self.backend_attempt_counts.setdefault(current.backend, 0)
        if current.model:
            self.model_attempt_counts.setdefault(current.model, 0)
        self._observe_usage_delta(previous, current)
        self._observe_latency_delta(previous, current)

    # LLM: 与用量同一新旧记录差值更新；迟到 HTTP 和重放不重复累计计时，明细被裁后原 scope 仍保留覆盖次数与毫秒。
    # 函数用途: 在原累计容器内保存模型时钟事实，供匿名耗时诊断和持久增量复用。
    def _observe_latency_delta(self, previous: ModelCallRecord | None, current: ModelCallRecord) -> None:
        old, new = model_call_latency_facts(previous), model_call_latency_facts(current)
        for name in MODEL_LATENCY_FIELDS:
            self.latency_totals[name] = max(0, self.latency_totals[name] + new[name] - old[name])

    # LLM: 按原记录与新记录的差值更新；信封级调用次数保持历史意义，字段级计次只累计显式已报事实。
    # 函数用途: 增量更新 token 总量及来源，部分报告不会把缺失字段的估算误写成供应商真值。
    def _observe_usage_delta(
        self,
        previous: ModelCallRecord | None,
        current: ModelCallRecord,
    ) -> None:
        old = previous or ModelCallRecord("", "", "", 0)
        for field_name, read in _RECORD_TOKEN_READERS:
            setattr(self, field_name, max(0, read(self) + read(current) - read(old)))
        old_reported = int(old.provider_usage_reported and old.status == "finished")
        new_reported = int(
            current.provider_usage_reported and current.status == "finished"
        )
        old_estimated = int(
            not old.provider_usage_reported and old.status == "finished"
        )
        new_estimated = int(
            not current.provider_usage_reported and current.status == "finished"
        )
        self.provider_usage_call_count = max(
            0, self.provider_usage_call_count + new_reported - old_reported
        )
        self.estimated_usage_call_count = max(
            0, self.estimated_usage_call_count + new_estimated - old_estimated
        )
        old_usage = _partitioned_usage(old)
        new_usage = _partitioned_usage(current)
        for field_name, read in _PARTITIONED_USAGE_READERS:
            setattr(
                self,
                field_name,
                max(
                    0,
                    int(read(self))
                    + int(new_usage[field_name])
                    - int(old_usage[field_name]),
                ),
            )

    # LLM: 旧总量和信封调用计数保持意义；新字段计数仅代表明确报告，不能把 legacy None 解释成真实零。
    #   backends/models 仍是累计出现过的名字集合；backend_attempt_counts/model_attempt_counts 是按名物理尝试次数，
    #   store_usage 落增量行时靠它们的差值算本行身份，改名或改口径要同步 store_usage._IDENTITY_FIELDS。
    # 函数用途: 生成公开统计快照，区分缺失和真实零用量、耗时，保留按名尝试次数与原计时覆盖计数。
    def to_summary(self) -> dict[str, object]:
        logical_count = self.closed_logical_call_count + len(self.logical_call_counts)
        physical_count = max(0, self.physical_model_attempt_count)
        statuses = {
            status: max(0, int(self.status_counts.get(status, 0)))
            for status in _SUMMARY_STATUSES
        }
        backends = sorted(self.backend_attempt_counts)
        models = sorted(self.model_attempt_counts)
        return {
            **self.latency_totals,
            "logical_model_turn_count": logical_count,
            "physical_model_attempt_count": physical_count,
            "model_retry_count": max(0, physical_count - logical_count),
            "provider_http_attempt_count": max(0, self.provider_http_attempt_count),
            "provider_http_retry_count": max(0, self.provider_http_retry_count),
            "status_counts": statuses,
            "backends": backends,
            "models": models,
            "backend_attempt_counts": {k: self.backend_attempt_counts[k] for k in backends if self.backend_attempt_counts[k]},
            "model_attempt_counts": {k: self.model_attempt_counts[k] for k in models if self.model_attempt_counts[k]},
            "accounted_input_tokens": max(0, self.accounted_input_tokens),
            "output_tokens": max(0, self.output_tokens),
            "total_tokens": max(
                0, self.accounted_input_tokens + self.output_tokens
            ),
            "cached_input_tokens": max(0, self.cached_input_tokens),
            "cache_creation_input_tokens": max(
                0, self.cache_creation_input_tokens
            ),
            "provider_usage_call_count": max(0, self.provider_usage_call_count),
            "estimated_usage_call_count": max(0, self.estimated_usage_call_count),
            "usage_breakdown": {
                "schema": "model_usage_breakdown.v1",
                "provider": {
                    "input_tokens": max(0, self.provider_input_tokens),
                    "output_tokens": max(0, self.provider_output_tokens),
                    "cache_read_input_tokens": max(
                        0, self.provider_cache_read_input_tokens
                    ),
                    "cache_write_input_tokens": max(
                        0, self.provider_cache_write_input_tokens
                    ),
                    "call_count": max(0, self.provider_usage_call_count),
                    **{key: max(0, read(self)) for key, read in _PROVIDER_REPORTED_COUNT_READERS},
                },
                "estimated": {
                    "input_tokens": max(0, self.estimated_input_tokens),
                    "output_tokens": max(0, self.estimated_output_tokens),
                    "call_count": max(0, self.estimated_usage_call_count),
                    # 超时/失败且已发起 HTTP 尝试的调用：发送前本地估算的输入，不是供应商回报
                    "unfinished_input_tokens": max(0, self.estimated_unfinished_input_tokens),
                    "unfinished_call_count": max(0, self.estimated_unfinished_call_count),
                },
            },
        }


# LLM: 显式 provider_usage_fields 按字段拆账；None 只为旧调用保留原信封级分类，不能推断旧字段是否真实报告。
#   超时/失败且已发起过 HTTP 尝试的调用，其发送前本地估算输入单独进 estimated_unfinished_*，不冒充供应商回报；
#   没发出尝试的（准入忙、许可拒绝、配置错误）不计，因为请求根本没离开本机。
# 函数用途: 将成功调用的每个 token 字段归到供应商或本地估算，并独立记录已报告字段的次数及未完成调用的估算输入。
def _partitioned_usage(record: ModelCallRecord) -> dict[str, int]:
    empty = dict.fromkeys(_PARTITIONED_USAGE_KEYS, 0)
    if record.status in _UNFINISHED_STATUSES and record.provider_attempt_count > 0:
        empty["estimated_unfinished_input_tokens"] = max(0, int(record.input_tokens))
        empty["estimated_unfinished_call_count"] = 1
    if record.status != "finished":
        return empty
    explicit_fields = record.provider_usage_fields
    reported = set(explicit_fields) if explicit_fields is not None else None
    legacy_reported = reported is None and bool(record.provider_usage_reported)
    values = (record.accounted_input_tokens, record.output_tokens, record.cached_input_tokens, record.cache_creation_input_tokens)
    for (name, provider_key, count_key, estimated_key), value in zip(_USAGE_FIELD_KEYS, values, strict=True):
        is_reported = legacy_reported if reported is None else name in reported
        if is_reported:
            empty[provider_key] = max(0, int(value))
        elif estimated_key is not None:
            empty[estimated_key] = max(0, int(value))
        empty[count_key] = int(explicit_fields is not None and is_reported)
    return empty


def _model_counters(usage: dict[str, int], calls: int, hits: int) -> dict[str, int]:
    """与原账一样保留估算分量；缓存值为已知数之和，覆盖次数单列。"""
    inputs = usage["provider_input_tokens"] + usage["estimated_input_tokens"]
    outputs = usage["provider_output_tokens"] + usage["estimated_output_tokens"]
    reads = usage["provider_cache_read_input_tokens_reported_call_count"]
    return {
        "call_count": calls, "input_tokens": inputs, "output_tokens": outputs, "total_tokens": inputs + outputs,
        "estimated_input_tokens": usage["estimated_input_tokens"],
        "estimated_output_tokens": usage["estimated_output_tokens"],
        "cache_read_input_tokens": usage["provider_cache_read_input_tokens"],
        "cache_write_input_tokens": usage["provider_cache_write_input_tokens"],
        "cache_hit_count": hits, "cache_miss_count": reads - hits, "cache_unknown_count": calls - reads,
        **{name: usage["provider_" + name] for name, _ in _PROVIDER_REPORTED_COUNT_READERS},
    }


# LLM: 用途来自宿主结构化 metadata；未声明 decision 的辅助调用仍归辅助，普通调用默认归主桶，
#   工具能力探测按显式 purpose 标签独立成桶，与业务调用分开统计。
# 函数用途: 为累计账选一个互斥用途分区，不读取提示词、后端名或响应正文猜测用途。
def model_call_purpose(record: ModelCallRecord) -> str:
    if record.metadata.get("purpose") == "decision":
        return "decision"
    if record.metadata.get("purpose") == "probe:tool_capability":
        return "probe:tool_capability"
    return "auxiliary" if record.metadata.get("auxiliary") is True else "main"


# 类用途: 在同一个 scope 内维护累计值和用途分区。
@dataclass(slots=True)
class _ModelCallAggregate(_ModelCallTotals):
    retry_logical_call_ids: dict[tuple[str, str], str] | None = None
    usage_scope_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    _single_purpose: str = ""
    _partitions: dict[str, _ModelCallTotals] | None = None
    _single_model: str | None = None
    _single_hits: int = 0
    _model_groups: dict[str, dict[str, int]] | None = None

    def _model_snapshot(self) -> dict[str, dict[str, int]]:
        if self._model_groups is not None:
            return {name: row.copy() for name, row in self._model_groups.items()}
        if not self._single_model:
            return {}
        usage = {name: read(self) for name, read in _PARTITIONED_USAGE_READERS}
        return {self._single_model: _model_counters(usage, self.status_counts["finished"], self._single_hits)}

    def _finish_model(self, record: ModelCallRecord) -> None:
        # 只计首个完成终态。单模型复用原总量；第二个模型结算前才分离，不保留调用明细。
        # 空名字不可归属，仍触发分离，避免把未注明模型的调用算给另一个模型。
        hit = int(record.cached_input_tokens > 0 and "cache_read_input_tokens" in (record.provider_usage_fields or ()))
        if self._model_groups is None:
            if self._single_model is None:
                self._single_model = record.model or ""
            if self._single_model == (record.model or ""):
                self._single_hits += hit
                return
            self._model_groups = self._model_snapshot()
        if record.model:
            group = self._model_groups.setdefault(record.model, {})
            for name, value in _model_counters(_partitioned_usage(record), 1, hit).items():
                group[name] = group.get(name, 0) + value

    @property
    def purpose_totals(self) -> dict[str, _ModelCallTotals]:
        # 单用途直接读总账。只在读取时投影，避免长期保存指向自己的引用环。
        if self._partitions is not None:
            return self._partitions
        return {self._single_purpose: self} if self._single_purpose else {}

    def _partition_for_write(self, record: ModelCallRecord) -> _ModelCallTotals | None:
        purpose = model_call_purpose(record)
        if self._partitions is None:
            if not self._single_purpose or self._single_purpose == purpose:
                self._single_purpose = purpose
                return None
            # 在第二种用途首次入账之前分离旧值。叶子仅有标量和计数字典。
            previous = _ModelCallTotals()
            for item in fields(_ModelCallTotals):
                value = getattr(self, item.name)
                setattr(previous, item.name, value.copy() if isinstance(value, dict) else value)
            self._partitions = {self._single_purpose: previous}
            self._single_purpose = ""
        bucket = self._partitions.get(purpose)
        if bucket is None:
            bucket = self._partitions[purpose] = _ModelCallTotals()
        return bucket

    def observe_new(self, record: ModelCallRecord) -> None:
        if record.status == "finished":
            self._finish_model(record)
        bucket = self._partition_for_write(record)
        _ModelCallTotals.observe_new(self, record)
        if bucket is not None:
            bucket.observe_new(record)

    def observe_update(self, previous: ModelCallRecord, current: ModelCallRecord) -> None:
        if current.status == "finished" and previous.status != "finished":
            self._finish_model(current)
        bucket = self._partition_for_write(current)
        _ModelCallTotals.observe_update(self, previous, current)
        if bucket is not None:
            bucket.observe_update(previous, current)

    def to_summary(self, *, include_model_usage: bool = False) -> dict[str, object]:
        # 每次投影都生成独立的嵌套快照，单用途桶和总计也不能共享可变输出。
        empty = _ModelCallTotals()
        buckets = self.purpose_totals
        return {
            **_ModelCallTotals.to_summary(self),
            **({"usage_by_model": self._model_snapshot()} if include_model_usage else {}),
            "purpose_breakdown": {
                "schema": "model_call_purpose_breakdown.v1",
                **{name: _ModelCallTotals.to_summary(buckets.get(name, empty)) for name in _PURPOSE_BUCKETS},
            },
        }


# LLM: 只供无累计态的旧明细和空摘要使用；运行中的 request/run 必须优先读取原 ledger 的增量累计态。
# 函数用途: 复用累计规则投影一组保留明细，避免兼容入口另维护用量来源和用途规则。
def summarize_model_call_records(
    records: tuple[ModelCallRecord, ...] | list[ModelCallRecord], *, include_model_usage: bool = False,
) -> dict[str, object]:
    aggregate = _ModelCallAggregate()
    for record in records:
        aggregate.observe_new(record)
    return aggregate.to_summary(include_model_usage=include_model_usage)


# LLM: 句柄只能由 ledger.retain_call 建立；每个持有者独立释放，worker 句柄必须随真实退出释放，不能由超时 caller 代劳。
# 类用途: 在有界 worker 尚未退出时保留准确调用明细及累计作用域，支持 finally 释放或上下文管理。
class ModelCallRetention:
    # LLM: 构造只绑定原账本与 call_id，登记由持锁的 retain_call 完成；不得直接构造并假定已有保留权。
    # 函数用途: 创建精确保留令牌，由原账本登记并管理其有效期。
    def __init__(self, ledger: ModelCallLedger, call_id: str) -> None:
        self._ledger = ledger
        self._call_id = call_id

    # LLM: 已释放句柄不可重用，不允许同名新调用继承旧保留权；有效性只读取原账本令牌集合。
    # 函数用途: 进入实际 worker 或 caller 的保留区间，拒绝已失效句柄。
    def __enter__(self) -> ModelCallRetention:
        with self._ledger._lock:
            if self not in self._ledger._retained_calls.get(self._call_id, ()):
                raise RuntimeError("模型调用保留句柄已释放。")
        return self

    # LLM: 异常退出也必须释放准确令牌；不吞异常，不改变调用成功、失败或超时状态。
    # 函数用途: 离开上下文时解除本持有者的保留，让原异常继续传播。
    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.release()

    # LLM: 释放在原 ledger 锁内幂等执行；多个持有者互不代替，最后一个释放才允许裁剪。
    # 函数用途: 在实际资源生命周期结束的 finally 中解除自己的保留，不启动清理线程。
    def release(self) -> None:
        self._ledger._release_retained_call(self)


# LLM: 关门原因是结构化事实：error_type/error_code 同时用于把在途调用记成 failed 终态，和拒绝之后的新调用时附带说明。
# 类用途: 记录本进程模型调用准入为什么关闭（例如 Gateway 停机），结清与拒绝引用同一份原因。
@dataclass(frozen=True)
class ModelCallAdmissionClosure:
    error_type: str
    error_code: str


# LLM: 准入关闭后到来的新 call_id 一律抛它，调用方据此不发请求；重复登记同一 call_id 仍返回原记录、不抛。
#   已被准确同一关门原因结清的迟到响应也沿它回到恢复出口，禁止当成 finished、签发成功来源或执行工具。
#   不是供应商错误，不参与供应商重试；错误码固定，关门原因放在 closure，不改变账本的首终态规则。
# 类用途: 表示宿主已进入停机结清，新请求未发出或在途调用已中断，供原恢复链按停机收尾。
class ModelCallAdmissionClosedError(RuntimeError):
    error_code = MODEL_CALL_ADMISSION_CLOSED_ERROR_CODE

    # LLM: 只携带唯一准入表的结构化原因，供调用方识别停机；不改账本、不得从模型正文建立原因。
    # 函数用途: 带上关门原因建立停机错误，消息只含错误码，不含提示词或正文。
    def __init__(self, closure: ModelCallAdmissionClosure) -> None:
        RuntimeError.__init__(self, f"model call admission closed: {closure.error_code}")
        self.closure = closure


class _InflightStartIndex:
    """在原账本锁或准入表锁内维护有界的开始时间堆。"""

    def __init__(self) -> None:
        self.entries: dict[str, tuple[float, int, str]] = {}
        self.heap: list[tuple[float, int, str]] = []
        self.sequence = count()

    def put(self, key: str, started_at: float) -> None:
        previous = self.entries.get(key)
        if previous is not None and previous[0] == started_at:
            return
        entry = (started_at, next(self.sequence), key)
        self.entries[key] = entry
        heapq.heappush(self.heap, entry)
        self._prune()

    def remove(self, keys: Iterable[str]) -> None:
        for key in keys:
            self.entries.pop(key, None)
        self._prune()

    def _prune(self) -> None:
        if len(self.heap) > 2 * len(self.entries) + 32:
            self.heap[:] = self.entries.values()
            heapq.heapify(self.heap)
        while self.heap and self.entries.get(self.heap[0][2]) is not self.heap[0]:
            heapq.heappop(self.heap)

    def oldest(self) -> float | None:
        return self.heap[0][0] if self.heap else None


# LLM: 本进程唯一的模型调用准入表。每本账本构造时在 lock 内弱登记，所以关门快照一定包含关门前建的全部账本；
#   ModelCallLedger.started 在账本锁内读 closure，所以每次登记要么早于这本账被结清（会被结清成 failed），要么被拒绝，
#   没有“快照之后迟到”的窗口，也不靠再扫一次。只由停机结清关门，进程内不重开；弱引用不延长账本寿命。
#   测试按用例换整张表隔离（tests/conftest.py 的 _isolate_model_call_admission）。
# 类用途: 让宿主停机时一次性关闭本进程所有模型调用账本的新调用准入，并找到所有要结清的账本。
class _ModelCallAdmissionRegistry:
    # 函数用途: 建立空的进程准入表：登记锁、账本弱引用集合和关门原因（未关门为 None）。
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.custom_clock_inflight: dict[str, tuple[weakref.ReferenceType[ModelCallLedger], int, float]] = {}
        self.default_clock_inflight: dict[str, tuple[weakref.ReferenceType[ModelCallLedger], int]] = {}
        self.default_clock_starts = _InflightStartIndex()
        self.default_clock_count = 0
        self.ledgers: weakref.WeakSet[ModelCallLedger] = weakref.WeakSet()
        self.closure: ModelCallAdmissionClosure | None = None


    def remove_inflight(self, ledger_id: str) -> None:
        self.custom_clock_inflight.pop(ledger_id, None)
        previous = self.default_clock_inflight.pop(ledger_id, None)
        if previous is not None:
            self.default_clock_count -= previous[1]
            self.default_clock_starts.remove((ledger_id,))

    def publish_inflight(
        self,
        ledger: ModelCallLedger,
        active_count: int,
        oldest: float | None,
    ) -> None:
        ledger_id = ledger.ledger_id
        if oldest is None:
            self.remove_inflight(ledger_id)
        elif ledger.context.now is _DEFAULT_MODEL_CALL_CLOCK:
            previous = self.default_clock_inflight.get(ledger_id)
            self.default_clock_count += active_count - (previous[1] if previous is not None else 0)
            self.default_clock_inflight[ledger_id] = (ledger._admission_ref, active_count)
            self.default_clock_starts.put(ledger_id, oldest)
        else:
            self.custom_clock_inflight[ledger_id] = (ledger._admission_ref, active_count, oldest)


_ADMISSION_REGISTRY = _ModelCallAdmissionRegistry()


# LLM: 构造时登记进进程准入表，停机关门后 started 拒绝新调用。
# 类用途: 线程安全地登记调用及用途用量，并保留仍有物理观察来源的准确记录，避免迟到响应重新打开终态。
class ModelCallLedger:
    # 函数用途: 初始化原调用账、累计统计和保留令牌集合，不另建执行池或记账入口。
    def __init__(
        self,
        options: ModelCallLedgerOptions | None = None,
        context: ModelCallLedgerContext | None = None,
    ) -> None:
        self.options = options or ModelCallLedgerOptions()
        self.context = context or ModelCallLedgerContext()
        self._records: list[ModelCallRecord] = []
        self._index: dict[str, int] = {}
        self._scope_aggregates: dict[tuple[str, str], _ModelCallAggregate] = {}
        self._retained_calls: dict[str, set[ModelCallRetention]] = {}
        self._inflight = _InflightStartIndex()
        self._stale_open_calls_trimmed = 0
        self._lock = threading.RLock()
        self.ledger_id = uuid.uuid4().hex
        self._admission_ref = _register_ledger_admission(self)

    # LLM: 只保留已经存在的 call；caller 和 worker 可各持令牌，各自 finally 释放，worker 总量沿原 bounded 准入限制。
    # 函数用途: 立即为准确调用登记一个保留句柄，避免正常裁剪先于逻辑收尾或物理退出。
    def retain_call(self, call_id: str) -> ModelCallRetention:
        with self._lock:
            self._require_record(call_id)
            token = ModelCallRetention(self, call_id)
            self._retained_calls.setdefault(call_id, set()).add(token)
            return token

    # LLM: 建立调用与 caller 保留必须处在同一原锁内，避免首次登记后被其他线程裁剪；此入口不预分配 worker 保留。
    # 函数用途: 原子建立一次调用并返回 caller 句柄，供有界调用等待和逻辑收尾使用。
    def started_retained(self, params: ModelCallStartedParams) -> tuple[ModelCallRecord, ModelCallRetention]:
        with self._lock:
            record = self.started(params)
            return record, self.retain_call(record.call_id)

    # LLM: 仅移除本令牌；重复释放无副作用，最后一个持有者离开后同步恢复明细及 scope 的原裁剪上限。
    # 函数用途: 回收一个准确调用保留权，不替其他 caller 或 worker 提前释放。
    def _release_retained_call(self, token: ModelCallRetention) -> None:
        with self._lock:
            tokens = self._retained_calls.get(token._call_id)
            if tokens is None or token not in tokens:
                return
            tokens.remove(token)
            if not tokens:
                del self._retained_calls[token._call_id]
            self._trim_records()
            self._trim_scope_aggregates()

    # LLM: call_id 是一次物理调用的唯一身份；重复启动不得改身份、清空用量或重开终态，真正重试必须使用新 call_id。
    #   新调用先过进程准入栅栏（在本账本锁内读关门状态）：停机关门后抛 ModelCallAdmissionClosedError，不建记录。
    # 函数用途: 建立调用明细与累计记录，重复登记时返回原记录；宿主停机关门后拒绝新调用。
    def started(self, params: ModelCallStartedParams) -> ModelCallRecord:
        with self._lock:
            if params.call_id in self._index:
                return self._require_record(params.call_id)
            _require_call_admission()
            now = float(self.context.now())
            record = ModelCallRecord(
                call_id=params.call_id,
                backend=params.backend,
                model=params.model,
                input_tokens=max(0, int(params.input_tokens)),
                output_tokens_estimate=max(0, int(params.output_tokens_estimate)),
                request_id=params.request_id,
                run_id=params.run_id,
                started_at=now,
                last_activity_at=now,
                is_probe=params.is_probe,
                metadata=dict(params.metadata),
            )
            self._append_or_replace(record)
            return record

    def mark_backend_started(self, call_id: str) -> None:
        """工位首次认领才开始量首包；总时长、超时和停机仍从准入计算。"""
        with self._lock:
            record = self._require_record(call_id)
            if record.backend_dispatch_wait_seconds is not None or record.status != "started":
                return
            delay = max(0.0, float(self.context.now()) - record.started_at)
            self._replace(fast_replace(record, backend_dispatch_wait_seconds=delay), activity_only=True)

    # LLM: 首 token 只推进活动调用；超时或失败后的迟到流事件不能把终态重开，也不能改变终态时延。
    # 函数用途: 为尚未终结的调用登记首段输出及延迟，重复或迟到通知直接返回原记录。
    def first_token(self, params: ModelCallFirstTokenParams) -> ModelCallRecord:
        with self._lock:
            record = self._require_record(params.call_id)
            if record.first_token_at is not None or record.status in _TERMINAL_STATUSES:
                return record
            now = float(self.context.now())
            updated = fast_replace(
                record,
                status="first_token",
                first_token_at=now,
                last_activity_at=now,
                first_token_latency_seconds=record.elapsed_to_token(now),
                output_tokens_seen=max(0, int(params.output_tokens_seen)),
                cache_suspected=record.cache_suspected or params.cache_suspected,
                events=record.events + ("first_token",),
            )
            self._replace(updated)
            return updated

    # LLM: 流活动只更新活动调用，不增加事件数组；终态时钟和输出计数不能被迟到片段改写。
    # 函数用途: 更新尚在运行的流式输出进度，供闲置超时判断使用。
    def activity(self, params: ModelCallActivityParams) -> ModelCallRecord:
        """Record streamed output activity without growing the event ledger."""

        with self._lock:
            record = self._require_record(params.call_id)
            if record.status in _TERMINAL_STATUSES:
                return record
            now = float(self.context.now())
            updated = fast_replace(
                record,
                last_activity_at=now,
                output_tokens_seen=(
                    record.output_tokens_seen
                    + max(0, int(params.output_tokens_seen))
                ),
            )
            # 此入口只改活动时钟/观察到的输出；两字段均不进入累计usage/latency，不能每chunk重算四个桶。
            self._replace(updated, activity_only=True)
            return updated

    # LLM: 首个终态获胜；重复成功和取消后迟到成功均不改写原状态、用量或时间，字段来源随首次收尾冻结。
    # 函数用途: 一次性记录成功调用及各 token 字段来源，保留旧调用未声明来源时的历史解释。
    def finished(self, params: ModelCallFinishParams) -> ModelCallRecord:
        with self._lock:
            record = self._require_record(params.call_id)
            if record.status in _TERMINAL_STATUSES:
                return record
            now = float(self.context.now())
            updated = fast_replace(
                record,
                status="finished",
                finished_at=now,
                last_activity_at=now,
                total_latency_seconds=max(0.0, now - record.started_at),
                output_tokens=max(0, int(params.output_tokens)),
                accounted_input_tokens=max(
                    0,
                    int(
                        record.input_tokens
                        if params.input_tokens is None
                        else params.input_tokens
                    ),
                ),
                cached_input_tokens=max(0, int(params.cached_input_tokens)),
                cache_creation_input_tokens=max(
                    0, int(params.cache_creation_input_tokens)
                ),
                provider_usage_reported=bool(params.provider_usage_reported),
                provider_usage_fields=tuple(params.provider_usage_fields) if params.provider_usage_fields is not None else None,
                cache_suspected=record.cache_suspected or params.cache_suspected,
                stop_reason=str(params.stop_reason or record.stop_reason or ""),
                runtime_reason=str(params.runtime_reason or record.runtime_reason or ""),
                turn_end_reason=str(params.turn_end_reason or record.turn_end_reason or ""),
                truncated=bool(params.truncated or record.truncated),
                events=_append_event(record.events, "finished"),
            )
            self._replace(updated)
        self._notify_record_sink(updated)
        return updated

    # LLM: 超时阶段必须属于原合同；只有活动调用能首次终结，迟到或重复 timeout 不覆盖成功与失败。
    # 函数用途: 保存首次超时的阶段和时长，保持调用终态单调。
    def timeout(self, params: ModelCallTimeoutParams) -> ModelCallRecord:
        # 门槛2 终审边界②: 账本写入 stage 封闭——未知 stage 抛 ValueError
        # (fail-closed), 与 ProviderTimeoutError 构造入口同一合同集合, 防旁路
        # 调用把未登记 stage 写进账本(legacy 读取语义由 TIMEOUT_STAGES 承载)。
        if params.timeout_stage not in TIMEOUT_STAGES:
            raise ValueError(
                f"未知 timeout_stage: {params.timeout_stage!r} "
                f"(合法: {sorted(TIMEOUT_STAGES)})"
            )
        # 诊断 wait_phase 同样 fail-closed（与 ProviderTimeoutError 构造入口共用 TIMEOUT_WAIT_PHASES）：
        # wait_phase 不参与任何判定，但必须拦住未登记值，防止旁路调用污染统计口径。
        if params.timeout_wait_phase not in TIMEOUT_WAIT_PHASES:
            raise ValueError(
                f"未知 timeout_wait_phase: {params.timeout_wait_phase!r} "
                f"(合法: {sorted(TIMEOUT_WAIT_PHASES)})"
            )
        with self._lock:
            record = self._require_record(params.call_id)
            if record.status in _TERMINAL_STATUSES:
                return record
            now = float(self.context.now())
            updated = fast_replace(
                record,
                status="timed_out",
                timeout_at=now,
                last_activity_at=now,
                timeout_seconds=max(0.0, float(params.timeout_seconds)),
                timeout_stage=params.timeout_stage,
                timeout_wait_phase=params.timeout_wait_phase,
                timeout_transport_phase=_last_transport_phase(record),
                elapsed_seconds=max(0.0, float(params.elapsed_seconds)),
                idle_silence_seconds=(
                    max(0.0, float(params.idle_silence_seconds))
                    if params.idle_silence_seconds is not None
                    else None
                ),
                total_latency_seconds=max(0.0, now - record.started_at),
                events=_append_event(record.events, "timeout"),
            )
            self._replace(updated)
        self._notify_record_sink(updated)
        return updated

    # LLM: 失败只终结活动调用；不能把已成功或已超时记录改成另一失败，首次错误码和耗时保持稳定。
    # 函数用途: 一次性登记调用失败，重复或迟到异常仅返回原记录。
    def failed(self, params: ModelCallFailureParams) -> ModelCallRecord:
        with self._lock:
            record = self._require_record(params.call_id)
            if record.status in _TERMINAL_STATUSES:
                return record
            updated = self._failed_locked(record, params)
        self._notify_record_sink(updated)
        return updated

    def _failed_locked(self, record: ModelCallRecord, params: ModelCallFailureParams) -> ModelCallRecord:
        """普通失败与停机批量结清共用写入，调用者持原账本锁。"""
        now = float(self.context.now())
        updated = fast_replace(
            record, status="failed", failure_at=now, last_activity_at=now,
            total_latency_seconds=max(0.0, now - record.started_at),
            error_type=params.error_type, error_code=params.error_code,
            events=_append_event(record.events, "failed"),
        )
        self._replace(updated)
        return updated

    def _notify_record_sink(self, record: ModelCallRecord) -> None:
        """外部 I/O 不持账本锁；异常只记类型，避免异常正文泄漏请求。"""
        sink = self.options.record_sink
        if sink is not None:
            try:
                sink(record)
            except Exception as error:
                _LOGGER.warning("model call record sink failed (%s)", type(error).__name__)

    # LLM: 终态之后仍可追加的结构化事件（例如被放弃调用的迟到线程按复核结果跳过发出）；只进 events，
    #   不改状态、时钟、用量、错误码或尝试计数，重复同名事件按 _append_event 去重。改动时联查 test_model_call_ledger。
    # 函数用途: 给一条调用追加一个不改变终态的事件名，供验收按结构化事实核对。
    def note_event(self, call_id: str, event: str) -> ModelCallRecord:
        with self._lock:
            record = self._require_record(call_id)
            updated = fast_replace(record, events=_append_event(record.events, event))
            self._replace(updated)
            return updated

    # LLM: 物理观察允许晚于逻辑终态，但只修改 HTTP 事实及诊断；终态时钟、状态和用量不变，请求面仅按同线程或 run 且同用途比较。
    #   status=PROGRESS_STATUS 只替换该尝试的 transport 分段计时，不改状态、完成/活动时间、尝试数和事件，未知尝试忽略。
    # 函数用途: 记录真实 HTTP 尝试、传输分段计时与缓存前缀变化，保留取消后仍在退出的 worker 观察结果。
    def provider_attempt(
        self,
        params: ModelCallProviderAttemptParams,
    ) -> ModelCallRecord:
        with self._lock:
            record = self._require_record(params.call_id)
            if params.status == PROGRESS_STATUS:
                progressed = fast_replace(record, provider_attempts=_with_transport(record.provider_attempts, params))
                self._replace(progressed)
                return progressed
            attempts = [dict(item) for item in record.provider_attempts]
            index = next(
                (
                    idx
                    for idx, item in enumerate(attempts)
                    if str(item.get("attempt_id") or "") == params.attempt_id
                ),
                None,
            )
            now = float(self.context.now())
            metadata = dict(record.metadata)
            if params.request_surface and "request_surface" not in metadata:
                from ..backends.cache_diagnostics import compare_request_surfaces

                thread_id = metadata.get("thread_id")
                # RF-W5：基线还须同一调用用途（main/decision/具体辅助用途）；当前记录没登记用途时沿用旧规则。
                purpose = str(metadata.get("purpose") or "")
                previous = next((item for item in reversed(self._records) if item.call_id != record.call_id
                    and item.metadata.get("request_surface")
                    and (item.metadata.get("thread_id") == thread_id if thread_id else item.run_id == record.run_id)
                    and (not purpose or str(item.metadata.get("purpose") or "") == purpose)), None)
                metadata["request_surface"] = params.request_surface
                metadata["cache_diagnostic"] = compare_request_surfaces(
                    previous.metadata["request_surface"] if previous else {}, params.request_surface,
                )
            payload = _attempt_payload(params, None if index is None else attempts[index], now)
            if index is None:
                attempts.append(payload)
            else:
                attempts[index] = payload
            updated = fast_replace(
                record,
                last_activity_at=record.last_activity_at if record.status in _TERMINAL_STATUSES else now,
                provider_attempt_count=len(attempts),
                metadata=metadata,
                provider_attempts=tuple(attempts),
                events=_append_event(record.events, f"provider_attempt_{params.status}"),
            )
            self._replace(updated)
            return updated

    def record(self, call_id: str) -> ModelCallRecord | None:
        """同锁精确读取现存快照；已淘汰/未知保持None，不额外保留或重建身份。"""
        with self._lock:
            index = self._index.get(call_id)
            return None if index is None else self._records[index]

    def records(self) -> tuple[ModelCallRecord, ...]:
        with self._lock:
            return tuple(self._records)

    def open_logical_call(self, *, request_id: str, run_id: str, purpose: str, identity: str) -> str:
        """只为仍可重试的输入保留身份；已关闭组再次发送时签发新 ID，不复用旧组。"""
        scope = _selected_scope_key(request_id=request_id, run_id=run_id) or ("request", "")
        with self._lock:
            aggregate = self._scope_aggregates.get(scope)
            if aggregate is None:
                aggregate = self._scope_aggregates[scope] = _ModelCallAggregate()
            key = (purpose, identity)
            if aggregate.retry_logical_call_ids is None:
                aggregate.retry_logical_call_ids = {}
            if key not in aggregate.retry_logical_call_ids:
                aggregate.retry_logical_call_ids[key] = f"{identity}:{uuid.uuid4().hex}"
            return aggregate.retry_logical_call_ids[key]

    def close_logical_call(self, *, request_id: str, run_id: str, purpose: str, logical_call_id: str) -> None:
        """宿主证明不会再重试后仅压实逻辑计数；物理回报与 residency 保留权不变。"""
        key = (purpose, logical_call_id)
        with self._lock:
            for scope in (("request", str(request_id or "").strip()), ("run", str(run_id or "").strip())):
                aggregate = self._scope_aggregates.get(scope)
                if aggregate is None:
                    continue
                bucket = aggregate._partitions.get(purpose) if aggregate._partitions is not None else None
                for totals in (aggregate, bucket):
                    if totals is not None and totals.logical_call_counts.pop(key, 0):
                        totals.closed_logical_call_count += 1
                retry_key = (purpose, logical_call_id.rpartition(":")[0])
                retries = aggregate.retry_logical_call_ids
                if retries and retries.get(retry_key) == logical_call_id:
                    del retries[retry_key]
                    if not retries:
                        aggregate.retry_logical_call_ids = None

    # LLM: request_id 优先；累计容器的唯一代次随摘要返回，进程重启或 LRU 重建不得沿用旧游标。
    # 函数用途: 查询一次请求的完整累计用量及统计代次，前后台交接复用、真正新调用另计。
    def cumulative_summary(
        self,
        *,
        request_id: str = "",
        run_id: str = "",
        include_model_usage: bool = False,
    ) -> dict[str, object] | None:
        scope_key = _selected_scope_key(request_id=request_id, run_id=run_id)
        if scope_key is None:
            return None
        with self._lock:
            aggregate = self._scope_aggregates.get(scope_key)
            if aggregate is None:
                return None
            return {**aggregate.to_summary(include_model_usage=include_model_usage), "usage_scope_id": aggregate.usage_scope_id}

    # LLM: 新 call_id 先进入累计态再裁剪明细；重复 call_id 只走 replacement delta，不能重复计数。
    # 函数用途: 新增或替换一条模型调用记录，并维持累计统计与明细索引一致。
    def _append_or_replace(self, record: ModelCallRecord) -> None:
        if record.call_id in self._index:
            self._replace(record)
            return
        self._index[record.call_id] = len(self._records)
        self._records.append(record)
        if record.status not in _TERMINAL_STATUSES:
            self._inflight.put(record.call_id, record.started_at)
            self._publish_inflight()
        for aggregate in self._aggregates_for(record):
            aggregate.observe_new(record)
        self._trim_records()

    # LLM: 生命周期更新共用原锁与scope LRU；activity仅改两个非累计字段，其它状态/时延/HTTP变化仍完整计算delta。
    # 函数用途: 原子替换调用明细，并只在统计事实变化的入口更新累计桶。
    def _replace(self, record: ModelCallRecord, *, activity_only: bool = False) -> None:
        index = self._index[record.call_id]
        previous = self._records[index]
        for aggregate in self._aggregates_for(record):
            if not activity_only:
                aggregate.observe_update(previous, record)
        self._records[index] = record
        if record.status in _TERMINAL_STATUSES and previous.status not in _TERMINAL_STATUSES:
            self._drop_inflight((record.call_id,))

    def _drop_inflight(self, call_ids: Iterable[str]) -> None:
        self._inflight.remove(call_ids)
        self._publish_inflight()

    def _publish_inflight(self) -> None:
        # 账本锁始终先于准入表锁，仅发布在途集合的计数和最早开始时间。
        registry = _ADMISSION_REGISTRY
        with registry.lock:
            registry.publish_inflight(self, len(self._inflight.entries), self._inflight.oldest())

    # LLM: 原 scope 容器身份不随 pin 改变；保留调用的 request/run 在物理观察结束前不得被 LRU 淘汰。
    # 函数用途: 取得调用所属累计容器，并按普通窗口与准确保留权清理历史统计。
    def _aggregates_for(self, record: ModelCallRecord) -> tuple[_ModelCallAggregate, ...]:
        aggregates: list[_ModelCallAggregate] = []
        for scope_key in _model_call_scope_keys(record):
            aggregate = self._scope_aggregates.pop(scope_key, None)
            if aggregate is None:
                aggregate = _ModelCallAggregate()
            self._scope_aggregates[scope_key] = aggregate
            aggregates.append(aggregate)
        self._trim_scope_aggregates()
        return tuple(aggregates)

    # LLM: 有保留令牌和仍活跃的调用保留所属 request/run 的累计容器：
    #   否则长调用收尾时会落进一个新建的空容器，这次请求的用量与状态计数就丢了。
    # 函数用途: 清理历史累计容器，同时保留物理调用来源和进行中调用。
    def _trim_scope_aggregates(self) -> None:
        max_scopes = max(2, max(1, int(self.options.max_records)) * 2)
        if len(self._scope_aggregates) <= max_scopes:
            return
        keep = set(tuple(self._scope_aggregates)[-max_scopes:])
        for call_id in self._retained_calls:
            keep.update(_model_call_scope_keys(self._require_record(call_id)))
        keep.update(_live_open_scope_keys(self._records, float(self.context.now()), self.options.open_call_stale_seconds))
        for scope_key in tuple(self._scope_aggregates):
            if scope_key not in keep:
                del self._scope_aggregates[scope_key]

    def _require_record(self, call_id: str) -> ModelCallRecord:
        if call_id not in self._index:
            raise KeyError(f"unknown model call id: {call_id}")
        return self._records[self._index[call_id]]

    # LLM: 普通明细仍只保留最新 max_records 条；裁剪只针对已结束的历史，还在进行（started/first_token）且近期有活动的调用
    #   一律保留：调用方随后还要写首字、活动和终态，停机结清（close_model_call_admission）也要看得到。显式活令牌仍可多留已终态记录
    #   （迟到的物理观察）。防泄漏：超过 open_call_stale_seconds 无活动的在途调用算失联，和已结束明细一样可裁，并累计
    #   stale_open_calls_trimmed、打一条只含计数的警告。2026-10-02 生产缺陷：长压缩期间同一 agent 上另一会话发了约 139 次
    #   调用，进行中的摘要调用明细被裁，收尾时 _require_record 抛 KeyError，压缩记成 COMPACT_KEYERROR。
    #   改动同步 test_model_call_ledger_open_calls。
    # 函数用途: 清理过期的已结束或失联明细，但让尚未收尾的 caller 或 worker 继续向准确调用写事实。
    def _trim_records(self) -> None:
        max_records = max(1, int(self.options.max_records))
        if len(self._records) <= max_records:
            return
        now, stale_seconds = float(self.context.now()), float(self.options.open_call_stale_seconds)
        keep = set(self._retained_calls) | {record.call_id for record in self._records[-max_records:]}
        keep.update(record.call_id for record in self._records if _is_live_open_call(record, now, stale_seconds))
        if len(keep) == len(self._records):
            # 大量 live/pinned 超过窗口时仍保留原数组与索引；只有实际淘汰才需要重排。
            return
        self._stale_open_calls_trimmed += _count_stale_open_trimmed(self._records, keep, stale_seconds)
        stale = self._inflight.entries.keys() - keep
        self._records = [record for record in self._records if record.call_id in keep]
        if stale:
            self._drop_inflight(stale)
        self._rebuild_index()

    # LLM: 只读计数：因长时间无活动被当作失联裁掉的在途调用累计数（防泄漏规则触发次数），供诊断与测试核对，不落盘。
    # 函数用途: 返回本账本累计裁掉的失联在途调用数。
    def stale_open_calls_trimmed(self) -> int:
        with self._lock:
            return self._stale_open_calls_trimmed

    def _rebuild_index(self) -> None:
        self._index = {record.call_id: index for index, record in enumerate(self._records)}


# LLM: 只在 ModelCallLedger.__init__ 末尾调用：在准入表锁内弱登记，与 close_model_call_admission 的关门快照互斥。
# 函数用途: 把新建的账本登记进本进程模型调用准入表，停机时才找得到它。
def _register_ledger_admission(ledger: ModelCallLedger) -> weakref.ReferenceType[ModelCallLedger]:
    registry = _ADMISSION_REGISTRY
    ledger_id = ledger.ledger_id

    def discard(_reference):
        with registry.lock:
            registry.remove_inflight(ledger_id)

    with registry.lock:
        registry.ledgers.add(ledger)
    return weakref.ref(ledger, discard)


# LLM: 只读本进程准入表的关门原因（停机开始后生效，进程内不重开），不改任何状态。账本登记新调用时用它拒绝；
#   “停机后不再发起新工作”的调用方（例如自动派发入口 background.dispatch.auto_start_tasks）也读这一个结构化事实，不另设标记。
# 函数用途: 返回本进程模型调用准入的关门原因；还没关门返回 None。
def model_call_admission_closure() -> ModelCallAdmissionClosure | None:
    registry = _ADMISSION_REGISTRY
    with registry.lock:
        return registry.closure


# LLM: 只在 ModelCallLedger.started 持账本锁时调用（锁序固定为账本锁→准入表锁，关门方从不在持准入表锁时拿账本锁）。
# 函数用途: 准入已关闭就抛 ModelCallAdmissionClosedError，让这次新调用不被登记、不发请求。
def _require_call_admission() -> None:
    closure = model_call_admission_closure()
    if closure is not None:
        raise ModelCallAdmissionClosedError(closure)


def seal_model_call_admission(closure: ModelCallAdmissionClosure) -> ModelCallAdmissionClosure:
    """只封住新调用。原调用和物理句柄仍须独立结算。"""
    registry = _ADMISSION_REGISTRY
    with registry.lock:
        if registry.closure is None:
            registry.closure = closure
        return registry.closure


# LLM: 宿主停机结清的唯一入口：确认关门后取全部在册账本，放锁后逐本在账本锁内把仍在途（started/
#   first_token）的调用记成 failed（带关门原因的类型与错误码）。已终态记录不动，迟到的成功/失败也不重开（首个终态规则）；
#   重复调用沿用第一次的关门原因，只返回本次新结清的记录（已无在途则为空）。返回记录供宿主写停机事件，这里不写盘。
#   物理线程可能仍在退出：迟到的 HTTP 观察照常写进 failed 记录，保留句柄照常释放，见 provider_attempt / ModelCallRetention。
# 函数用途: 关闭本进程模型调用准入，把所有账本里仍在途的调用记成被停机中断，返回被结清的记录。
def close_model_call_admission(closure: ModelCallAdmissionClosure) -> tuple[ModelCallRecord, ...]:
    closure = seal_model_call_admission(closure)
    registry = _ADMISSION_REGISTRY
    with registry.lock:
        ledgers = list(registry.ledgers)
    return tuple(record for ledger in ledgers for record in _fail_open_calls(ledger, closure))


def model_call_inflight_snapshot() -> tuple[int, float]:
    """默认单调时钟只读一次进程累计；显式注入时钟保留原时间基准。"""
    registry = _ADMISSION_REGISTRY
    with registry.lock:
        count = registry.default_clock_count
        default_oldest = registry.default_clock_starts.oldest()
        active = registry.custom_clock_inflight.copy()
    oldest_age = max(0.0, _DEFAULT_MODEL_CALL_CLOCK() - default_oldest) if default_oldest is not None else 0.0
    for reference, ledger_count, started_at in active.values():
        ledger = reference()
        if ledger is not None:
            count += ledger_count
            oldest_age = max(oldest_age, float(ledger.context.now()) - started_at)
    return count, oldest_age


# LLM: 只读原 registry/ledger 锁内的准确对象；先释放 registry 锁再逐账取锁，保持原锁序。终态 retention 仍代表持有责任，不按年龄裁剪、不关闭或回收资源，不写第二账。
# 函数用途: 为宿主停止观察返回实际账本、当前调用记录及独立保留句柄；快照本身不证明物理 worker 已退出。
def model_call_drain_snapshot() -> tuple[
    tuple[ModelCallLedger, ModelCallRecord, tuple[ModelCallRetention, ...]], ...
]:
    with _ADMISSION_REGISTRY.lock:
        ledgers = tuple(_ADMISSION_REGISTRY.ledgers)
    rows = []
    for ledger in ledgers:
        with ledger._lock:
            rows.extend(
                (ledger, record, tuple(ledger._retained_calls.get(record.call_id, ())))
                for record in ledger._records
                if record.status in {"started", "first_token"} or ledger._retained_calls.get(record.call_id)
            )
    return tuple(rows)


# LLM: 调用方（决策入口、子代理失败分类、运行错误报告）认新调用拒绝或准确已结清迟到响应的唯一判定：只沿显式 __cause__（raise ... from）
#   往里找 ModelCallAdmissionClosedError，不沿 __context__、不读异常文本；有环防护。找不到返回 None。
# 函数用途: 从异常及其显式原因链里找出宿主停机事实，供调用方交回原停机恢复出口。
def find_model_call_admission_error(exc: BaseException | None) -> ModelCallAdmissionClosedError | None:
    seen: set[int] = set()
    current = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, ModelCallAdmissionClosedError):
            return current
        seen.add(id(current))
        current = current.__cause__
    return None


# LLM: 关门后才调用，所以本账本不会再有新调用进来；只改仍在途的记录，返回本次改写的记录。
# 函数用途: 把一本账本里仍在途的调用按关门原因记成 failed。
def _fail_open_calls(ledger: ModelCallLedger, closure: ModelCallAdmissionClosure) -> tuple[ModelCallRecord, ...]:
    with ledger._lock:
        updated = tuple(
            ledger._failed_locked(record, ModelCallFailureParams(
                call_id=record.call_id, error_type=closure.error_type, error_code=closure.error_code))
            for record in ledger._records if record.status not in _TERMINAL_STATUSES
        )
    for record in updated:
        ledger._notify_record_sink(record)
    return updated


# LLM: 在途且最近有活动（距最后活动不到 stale_seconds）才算仍在进行；已结束或失联的都不受裁剪豁免。只读。
# 函数用途: 判断一条调用记录是不是仍在进行、不能被裁剪。
def _is_live_open_call(record: ModelCallRecord, now: float, stale_seconds: float) -> bool:
    if record.status in _TERMINAL_STATUSES:
        return False
    return now - max(record.last_activity_at, record.started_at) < stale_seconds


# LLM: 进行中调用所属的 request/run 累计容器不能被 LRU 淘汰，否则收尾时落进新建的空容器、请求用量与计数丢失。只读。
# 函数用途: 返回所有仍在进行的调用所属的累计容器键。
def _live_open_scope_keys(records: list[ModelCallRecord], now: float, stale_seconds: float) -> set[tuple[str, str]]:
    return {key for record in records if _is_live_open_call(record, now, stale_seconds) for key in _model_call_scope_keys(record)}


# LLM: 数出这次会被裁掉的在途调用（没进保留名单又还没结束，即失联的），有就打一条只含计数的警告；只读，不改明细。
# 函数用途: 统计并报告本次因失联被裁的在途调用数。
def _count_stale_open_trimmed(records: list[ModelCallRecord], keep: set[str], stale_seconds: float) -> int:
    stale_open = sum(record.call_id not in keep and record.status not in _TERMINAL_STATUSES for record in records)
    if stale_open:
        _LOGGER.warning("model call ledger trimmed %d stale open calls (no activity for %.0fs)", stale_open, stale_seconds)
    return stale_open


def _append_event(events: tuple[str, ...], event: str) -> tuple[str, ...]:
    if events and events[-1] == event:
        return events
    return events + (event,)


# LLM: 同一 attempt_id 的新事件整体替换旧条目，只沿用首次 started_at；已有条目收到非 started 事件才记 finished_at。
#   本次事件没带计时快照时沿用该尝试上一份 transport，状态事件不能抹掉已记的分段计时。
# 函数用途: 生成一次 HTTP 尝试在调用记录里的条目。
def _attempt_payload(params: ModelCallProviderAttemptParams, previous: dict[str, Any] | None, now: float) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "attempt_id": params.attempt_id,
        "status": params.status,
        "method": params.method,
        "path": params.path,
        "http_status": max(0, int(params.http_status or 0)),
        "error_type": params.error_type,
        "retry_scheduled": bool(params.retry_scheduled),
        "started_at": now if previous is None else float(previous.get("started_at") or now),
    }
    if previous is not None and params.status != "started":
        payload["finished_at"] = now
    transport = params.transport or (previous or {}).get("transport")
    if transport:
        payload["transport"] = dict(transport)
    return payload


# LLM: 进度事件只换计时快照；找不到同 attempt_id 的条目时原样返回，不凭进度事件新建尝试。
# 函数用途: 把传输分段计时快照写到对应尝试上。
def _with_transport(attempts: tuple[dict[str, Any], ...],
                    params: ModelCallProviderAttemptParams) -> tuple[dict[str, Any], ...]:
    return tuple({**item, "transport": dict(params.transport)} if str(item.get("attempt_id") or "") == params.attempt_id
                 else item for item in attempts)


# LLM: 只读最后一次尝试的计时快照；没有尝试或没开计时返回空串，不按耗时猜阶段。
# 函数用途: 取超时那一刻最后一次 HTTP 尝试正处在的传输阶段。
def _last_transport_phase(record: ModelCallRecord) -> str:
    transport = record.provider_attempts[-1].get("transport") if record.provider_attempts else None
    return str(transport.get("phase") or "") if isinstance(transport, dict) else ""


# LLM: scope identity 只读结构化 request_id/run_id，禁止从 prompt、错误文案或路径推断。
# 函数用途: 列出一条调用所属的请求和运行统计键，空身份不建账。
def _model_call_scope_keys(record: ModelCallRecord) -> tuple[tuple[str, str], ...]:
    keys: list[tuple[str, str]] = []
    if record.request_id:
        keys.append(("request", record.request_id))
    if record.run_id:
        keys.append(("run", record.run_id))
    return tuple(keys)


# LLM: 查询优先级必须与旧 model_call_summary 筛选条件一致，避免同传两种 identity 时重复合并。
# 函数用途: 把调用方给出的 request/run 参数解析为唯一累计统计键。
def _selected_scope_key(
    *,
    request_id: str,
    run_id: str,
) -> tuple[str, str] | None:
    normalized_request = str(request_id or "").strip()
    if normalized_request:
        return ("request", normalized_request)
    normalized_run = str(run_id or "").strip()
    if normalized_run:
        return ("run", normalized_run)
    return None


# LLM: logical_call_id 只在同一用途桶中去重；不同用途不能因宿主误用同名 ID 而少计，也不能从自然语言推断身份。
# 函数用途: 取得带用途命名空间的逻辑回合键，使总计与各分区可以准确相加。
def _logical_call_id(record: ModelCallRecord) -> tuple[str, str]:
    return model_call_purpose(record), str(record.metadata.get("logical_call_id") or record.call_id)


# LLM: 引用计数归零时删除键，防逻辑回合或状态集合残留幽灵项。
# 函数用途: 安全减少内部引用计数，供罕见的同 call_id 身份或状态替换使用。
def _decrement_counter(counter: dict[Any, int], key: Any) -> None:
    remaining = int(counter.get(key, 0)) - 1
    if remaining > 0:
        counter[key] = remaining
    else:
        counter.pop(key, None)


__all__ = [
    "MODEL_CALL_ADMISSION_CLOSED_ERROR_CODE",
    "ModelCallActivityParams",
    "ModelCallAdmissionClosedError",
    "ModelCallAdmissionClosure",
    "ModelCallFailureParams",
    "ModelCallFinishParams",
    "ModelCallFirstTokenParams",
    "ModelCallLedger",
    "ModelCallLedgerContext",
    "ModelCallLedgerOptions",
    "ModelCallRecord",
    "ModelCallRetention",
    "ModelCallProviderAttemptParams",
    "ModelCallStartedParams",
    "ModelCallTimeoutParams",
    "close_model_call_admission",
    "find_model_call_admission_error",
    "model_call_admission_closure",
    "seal_model_call_admission",
    "summarize_model_call_records",
]
