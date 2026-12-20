# LLM: 此模块拥有结构化近期尾部选择、持久会话压缩失败熔断与四字段可降级续跑分类器；不解析错误自然语言做控制或修改会话正文/游标，硬配额、取消与权限边界保持不可降级。
# 模块用途: 给唯一会话压缩链提供近期完整回合选择和连续失败熔断，防止截断对话或重复空烧模型。

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, TypeAlias
from uuid import uuid4

from ..runtime_errors import RecoverableRuntimeError
from .compact_headroom import FloorProof, exposure_revision
from .compact_message_source import CompactMessageSource, estimate_compact_messages
from .message_replay import message_rows_iterator
from .models import ConversationThread, MessageLogEntry
from .native_history import iter_provider_history_messages_from_rows
from .store_threads import IdleCompactActivityChanged

if TYPE_CHECKING:
    from .store import ConversationStore


# LLM: 所有压缩生产者在高开销及写入边界共用此只读回调合同；回调报错按失败关闭处理，丢弃未提交候选比丢失停止信号安全。
# 类型用途: 表示一次压缩是否已被当前回合要求停止；只读状态，不允许回调自己修改压缩账本。
CompactInterruptCheck: TypeAlias = Callable[[], bool]


# LLM: 只装候选容量的非负整数计量，字段名即公开进度字段名（与 compact_progress.COMPACT_CAPACITY_PROGRESS_FIELDS
#   由测试锁同步）；不带摘要正文、消息或路径，也不写进线程记录。改字段要同步 normalizer、TUI 白名单和两处生产者。
#   fixed_tokens 是同一投影器“只计量”入口在“空摘要、无保留”形态下的实测值，测不出为 None（公开字段里缺失，不写 0）；retained_ir_items/retained_ir_tokens 只统计
#   没被摘要、仍留在请求里的原生 IR，与只算工具/会话保留条数的 retained_items 分开，三个数都不由估算相减得出。
# 类用途: 说明“候选为什么装不下”：最小候选的完整下一请求多大、输入上限多少、其中摘要与固定开销各约占多少、
#   保留了几条（工具/会话、原生 IR 分开）、试了几个候选。
@dataclass(frozen=True)
class CompactCapacityFacts:
    candidate_tokens: int
    input_ceiling_tokens: int
    summary_tokens: int
    fixed_tokens: int | None
    retained_items: int
    retained_ir_items: int
    retained_ir_tokens: int
    candidates_tried: int


def matching_floor_proof(proof: FloorProof | None, *, surface_key: str, ceiling: int) -> bool:
    """仅接受同一展示和发送上限下已证明的固定下界。"""
    return bool(proof is not None and surface_key and proof.surface_key == surface_key
                and proof.ceiling == ceiling and proof.lower_bound >= ceiling)


def stored_fixed_floor_proof(thread: ConversationThread) -> FloorProof | None:
    """旧诊断和格式不明的记录不构成固定容量证明。"""
    record = (thread.metadata or {}).get("compact_over_ceiling")
    if (not isinstance(record, dict) or record.get("schema") != "compact_over_ceiling.v1"
            or type(record.get("lower_bound")) is not int or type(record.get("ceiling")) is not int
            or not isinstance(record.get("surface_key"), str) or not isinstance(record.get("floor_wire_digest"), str)):
        return None
    return FloorProof(record["lower_bound"], record["ceiling"], record["surface_key"], record["floor_wire_digest"])


@dataclass(frozen=True)
class CompactRecoveryFacts:
    """同次失败恢复预算与未提交证明；原工具可能已执行，不能把整个任务说成未执行。"""
    current_tokens: int
    trigger_tokens: int
    recovery_target_tokens: int
    context_window_tokens: int
    physical_input_ceiling_tokens: int
    known_output_reserve_tokens: int
    requested_output_tokens: int | None
    prior_tool_results: int
    pressure_forced: bool
    compact_committed: bool = False
    next_request_sent: bool | None = False
    prior_tools_replayed: bool = False


# LLM: 压缩失败是类型化运行时事实，调用方不得从文字推断重试分类。
#   capacity 只是失败时的诊断计量，不参与重试、熔断或错误码判定。
# 类用途: 表示摘要候选或 checkpoint 未通过，Gateway 会按可恢复运行时错误如实上报。
class ConversationCompactError(RecoverableRuntimeError):
    category = "conversation_compact"

    # LLM: 压缩专用code与通用运行时error_code必须一致，供Gateway原样传播。
    # 函数用途: 保留具体压缩失败原因，避免外围把窗口越界误报成会话文件损坏；容量类失败可附带候选计量。
    def __init__(self, message: str, *, code: str, capacity: CompactCapacityFacts | None = None,
                 recovery_facts: CompactRecoveryFacts | None = None, fixed_floor_proof: FloorProof | None = None) -> None:
        super().__init__(message)
        self.code = str(code)
        self.error_code = self.code
        self.capacity = capacity
        self.recovery_facts = recovery_facts
        self.fixed_floor_proof = fixed_floor_proof


class RefusedCompactCheckpointAdvanced(ConversationCompactError):
    """上一请求已被明确拒绝，现有更新的已提交检查点；不授予重放旧正文的资格。"""

    def __init__(self, previous, thread):
        super().__init__("供应商已明确拒绝上一请求；检查点已前移，旧载荷未重发。",
                         code="COMPACT_REFUSED_CHECKPOINT_ADVANCED")
        self.previous = previous
        self.thread = thread


@dataclass
class CompactAttemptBudget:
    """同一次候选的物理调用账本：remaining 是缓存、纠正、缩窗及底层重试共用且永不回补的重试配额；
    冻结来源的每个连续片段只在覆盖位置严格前进时得到一次首发额度，有效片段的数量由来源长度与请求几何决定。"""

    remaining: int
    consumed_by_stage: dict[str, int]
    empty_count: int = 0
    exhausted_cause: str = ""
    attempt_id: str = field(default_factory=lambda: uuid4().hex, repr=False, compare=False, kw_only=True)
    source_frontier: int = field(default=-1, compare=False, kw_only=True)
    source_grant_pending: bool = field(default=False, repr=False, compare=False, kw_only=True)
    # S1-6（V2-W9）：最近一次物理调用的终态计数（finish_reason / completion_tokens / reasoning_tokens / content_chars），
    #   不含正文与 prompt；只供尝试结束时的事实与错误摘要使用，不参与任何判定。
    last_response: dict[str, object] = field(default_factory=dict, repr=False, compare=False, kw_only=True)

    def consume(self, stage: str) -> bool:
        if stage == "segment" and self.source_grant_pending:
            # 片段首发只用已验证推进授予的额度；同一位置之后的缩窗重发、纠正与传输重试照常扣重试配额。
            self.source_grant_pending = False
        elif self.remaining > 0:
            self.remaining -= 1
        else:
            self.exhausted_cause = stage
            return False
        self.consumed_by_stage[stage] = self.consumed_by_stage.get(stage, 0) + 1
        return True

    # 函数用途: 与 consume 同一判定，供发送前的准入检查使用，不扣减任何额度。
    def admits(self, stage: str) -> bool:
        return (stage == "segment" and self.source_grant_pending) or self.remaining > 0

    # 函数用途: 来源冻结后，为严格前进且仍在来源范围内的片段起点授予一次首发额度；空回复、错误和纠正不推进位置，不能回补。
    def grant_source_segment(self, offset: int, extent: int) -> bool:
        if not 0 <= offset < extent or offset <= self.source_frontier:
            return False
        self.source_frontier = offset
        self.source_grant_pending = True
        return True

    # 函数用途: 记下最近一次物理调用的终态计数；reasoning_tokens 只在供应方上报时保留，非法值记 None。
    def note_response(self, *, finish_reason: object, completion_tokens: object, reasoning_tokens: object,
                      content_chars: object) -> None:
        counts = {name: value if type(value) is int and 0 <= value < 2**63 else None for name, value in (
            ("completion_tokens", completion_tokens), ("reasoning_tokens", reasoning_tokens),
            ("content_chars", content_chars))}
        reasoning = counts.pop("reasoning_tokens")
        self.last_response = {"finish_reason": finish_reason if _finish_label(finish_reason) else None, **counts,
                              **({"reasoning_tokens": reasoning} if reasoning is not None else {})}


class CompactAttemptExhausted(ConversationCompactError):
    """仅记录已知尝试事实，混合失败不能归因为全空。"""

    def __init__(self, budget: CompactAttemptBudget, stage: str, *, handoff_failure: str = "") -> None:
        self.attempt_facts = {
            "compact_attempt_id": budget.attempt_id,
            "remaining": budget.remaining,
            "consumed_by_stage": dict(budget.consumed_by_stage),
            "empty_count": budget.empty_count,
            "exhausted_cause": stage,
            "source_frontier": budget.source_frontier,
            "finish_reason": budget.last_response.get("finish_reason"),
            "completion_tokens": budget.last_response.get("completion_tokens"),
            "content_chars": budget.last_response.get("content_chars"),
            **({"reasoning_tokens": budget.last_response["reasoning_tokens"]}
               if "reasoning_tokens" in budget.last_response else {}),
        }
        all_empty = 0 < budget.empty_count == sum(budget.consumed_by_stage.values())
        code = "COMPACT_EMPTY_BUDGET_EXHAUSTED" if all_empty else "COMPACT_ATTEMPT_BUDGET_EXHAUSTED"
        if handoff_failure:
            error = compact_handoff_unavailable(handoff_failure)
            super().__init__(str(error), code=error.code)
            return
        super().__init__(
            f"摘要尝试结束（{stage}，已观察空回复 {budget.empty_count} 次）。"
            "旧检查点及其覆盖游标保留；请缩小待摘要来源或核查摘要模型后继续。",
            code=code,
        )


_COMPACT_SEND_STAGES = frozenset({"cached", "auxiliary", "segment", "segment_repair", "transient"})
_COMPACT_EXHAUSTED_STAGES = _COMPACT_SEND_STAGES | {
    "cached_fallback", "cached_empty_no_variant", "segment_empty_no_variant", "vision_empty_no_variant",
}


def public_compact_attempt_facts(exc: BaseException) -> dict[str, object]:
    """允许原恢复包装透传同码事实；仅发布摘要尝试编号、阶段和计数。"""
    if not isinstance(exc, ConversationCompactError):
        return {}
    attempt = exc if isinstance(exc, CompactAttemptExhausted) else exc.__cause__
    if not isinstance(attempt, CompactAttemptExhausted) or attempt.code != exc.code:
        return {}
    facts = attempt.attempt_facts
    if type(facts) is not dict:
        return {}
    attempt_id = facts.get("compact_attempt_id")
    counts = facts.get("consumed_by_stage")
    cause = facts.get("exhausted_cause")
    if (type(attempt_id) is not str or len(attempt_id) != 32
            or any(char not in "0123456789abcdef" for char in attempt_id)
            or type(cause) is not str or cause not in _COMPACT_EXHAUSTED_STAGES
            or type(counts) is not dict or len(counts) > len(_COMPACT_SEND_STAGES)
            or any(key not in _COMPACT_SEND_STAGES or type(value) is not int or not 0 <= value < 2**63
                   for key, value in counts.items())):
        return {}
    remaining, empty, frontier = (facts.get(key) for key in ("remaining", "empty_count", "source_frontier"))
    if (type(remaining) is not int or not 0 <= remaining < 2**63
            or type(empty) is not int or not 0 <= empty <= sum(counts.values())
            or type(frontier) is not int or not -1 <= frontier < 2**63):
        return {}
    # S1-6（V2-W9）：最近一次调用的终态计数；缺省为 None，reasoning_tokens 只在供应方上报时出现。
    finish = facts.get("finish_reason")
    observed = {name: facts.get(name) for name in ("completion_tokens", "content_chars", "reasoning_tokens")
                if name != "reasoning_tokens" or name in facts}
    if ((finish is not None and not _finish_label(finish))
            or any(value is not None and (type(value) is not int or not 0 <= value < 2**63)
                   for value in observed.values())):
        return {}
    return {
        "compact_attempt_id": attempt_id, "remaining": remaining, "consumed_by_stage": dict(counts),
        "empty_count": empty, "exhausted_cause": cause, "source_frontier": frontier,
        "finish_reason": finish, **observed,
    }


# 函数用途: 终态标签只收有界机器码（与摘要诊断同一形状），其余一律不发表。
def _finish_label(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", value) is not None


def compact_handoff_unavailable(reason: str) -> ConversationCompactError:
    return ConversationCompactError(
        f"没有可提交的七节交接摘要（{reason}）。旧检查点与其覆盖游标已保留。"
        "请检查摘要模型能否按要求输出完整交接，再从原检查点继续。",
        code="COMPACT_EMPTY_SUMMARY",
    )


class CompactSurfaceSupersededError(ConversationCompactError):
    """获得候选后展示事实已推进。当前尝试让位，不积累熔断失败。"""


def local_compact_recovery_exhausted(*, capacity: CompactCapacityFacts | None = None,
                                     recovery_facts: CompactRecoveryFacts | None = None) -> ConversationCompactError:
    """宿主共同的局部收敛后再溢出终点；保留原预算，后续是否真的发送必须重新核实。"""
    facts = replace(recovery_facts, next_request_sent=None) if recovery_facts is not None else None
    return ConversationCompactError(
        "COMPACT_LOCAL_RECOVERY_EXHAUSTED：临时工具视图已收敛一次但仍要求容量恢复，禁止重复相同候选。"
        "原记录保留，旧工具不重放；附带的是该次恢复原预算，后续请求发送状态待核实。"
        "下一步：调整 memory_compact_auto_trigger_max_tokens 或 memory_compact_summary_max_output_tokens 后继续。",
        code="COMPACT_LOCAL_RECOVERY_EXHAUSTED", capacity=capacity, recovery_facts=facts,
    )


# LLM: 此类型化失败在持久线程熔断冷却期间阻止重复调用模型。
# 类用途: 表示同一会话连续压缩失败已经熔断，冷却结束后才允许下一次真实尝试。
class ConversationCompactCircuitOpenError(ConversationCompactError):
    category = "conversation_compact_circuit"


class CompactInterruptedByUser(InterruptedError):
    """仅由成功读取的停止信号触发，检查器自身故障仍按异常处理。"""


# LLM: 会话、活动回合归档及原生IR压缩必须共用同一中断语义；检查点或CAS前抛出取消，已成功CAS绝不事后回滚。
# 函数用途: 在压缩的模型调用、内存候选、恢复点和最终提交前统一检查用户停止信号。
def raise_if_compact_interrupted(check: CompactInterruptCheck | None) -> None:
    if check is None:
        return
    try:
        interrupted = bool(check())
    except Exception as exc:
        raise InterruptedError("conversation compact interrupt check failed") from exc
    if interrupted:
        raise CompactInterruptedByUser("conversation compact interrupted by user")


# LLM: 优先保留有界的完整用户与助手回合后缀，再以不保留尾部的分区重试一次，防止单个巨大近期回合让压缩完全不可行。
# 函数用途: 以只读范围先保留近期完整对话，必要时用完整来源重试，不物化全部行。
def compact_partitions(
    rows: Sequence[MessageLogEntry],
    *,
    max_turns: int,
    max_tail_tokens: int,
) -> tuple[tuple[Sequence[MessageLogEntry], Sequence[MessageLogEntry]], ...]:
    prefix, tail = split_recent_complete_turns(
        rows,
        max_turns=max_turns,
        max_tail_tokens=max_tail_tokens,
    )
    if prefix and tail:
        return ((prefix, tail), (rows, []))
    return ((rows, []),)


# LLM: 被保护回合只按结构确定：用户消息之后、下个用户消息之前至少有一条助手消息；自然语言措辞不参与裁决。
# 函数用途: 在同一可重放历史上选择完整问答尾部，原token上限不变，分区只保存范围。
def split_recent_complete_turns(
    rows: Sequence[MessageLogEntry],
    *,
    max_turns: int,
    max_tail_tokens: int,
) -> tuple[Sequence[MessageLogEntry], Sequence[MessageLogEntry]]:
    if max_turns <= 0 or max_tail_tokens <= 0 or len(rows) < 2:
        return rows, []
    user_starts = [index for index, row in enumerate(rows) if row.role == "user"]
    complete_starts = _complete_turn_starts(rows, user_starts)
    selected_start = len(rows)
    for selected_turns, start in enumerate(reversed(complete_starts), start=1):
        if start <= 0 or selected_turns > max_turns:
            break
        if _message_rows_tokens(rows[start:]) > max_tail_tokens:
            break
        selected_start = start
    if selected_start >= len(rows):
        return rows, []
    return rows[:selected_start], rows[selected_start:]


# LLM: 完整回合只依角色裁决；找到assistant即短路时也关闭地址读取，不依赖生成器GC。
# 函数用途: 在同一只读范围找出含assistant回复的user起点，不复制正文。
def _complete_turn_starts(
    rows: Sequence[MessageLogEntry],
    user_starts: list[int],
) -> list[int]:
    complete: list[int] = []
    for position, start in enumerate(user_starts):
        end = user_starts[position + 1] if position + 1 < len(user_starts) else len(rows)
        with message_rows_iterator(rows[start + 1 : end]) as turn:
            if any(row.role == "assistant" for row in turn):
                complete.append(start)
    return complete


# LLM: 尾部预算包含规范原生工具历史，不只计可见正文，否则短最终回复可能掩盖数十万保留token。
# 函数用途: 流式计量可见正文和真实原生历史，避免试算巨大完整回合时物化全部正文。
def _message_rows_tokens(rows: Sequence[MessageLogEntry]) -> int:
    return max(
        estimate_compact_messages(CompactMessageSource(lambda: ({'role': row.role, 'content': row.content} for row in rows))),
        estimate_compact_messages(CompactMessageSource(lambda: iter_provider_history_messages_from_rows(rows))),
    )


# LLM: 熔断状态持久化在ConversationThread，只阻止重复自动摘要，不改变会话记录、任务或记忆权威。
# 函数用途: 判断同一会话是否在连续失败后的冷却期内，避免每条消息都重复烧模型。
def compact_circuit_is_open(
    thread: ConversationThread,
    policy: object,
    *,
    now: float,
) -> bool:
    threshold = max(0, int(getattr(policy, "failure_threshold", 0) or 0))
    cooldown = max(
        0.0,
        float(getattr(policy, "failure_cooldown_seconds", 0.0) or 0.0),
    )
    if threshold <= 0 or thread.compact_consecutive_failures < threshold:
        return False
    return (now - thread.compact_failure_updated_at) < cooldown


# LLM: 原模型/I/O错误优先于尽力记账异常；但闲置活动或消息CAS拒绝必须原样上抛，交Gateway干净让位。
# 函数用途: 向原线程失败写口传递闲置基线，存储竞争不吞掉、不增加失败数。
def record_compact_failure(
    store: ConversationStore,
    thread: ConversationThread,
    *,
    code: str,
    now: float,
    expected_user_activity_generation: int | None = None,
    expected_message_tail: dict[str, object] | None = None,
    fixed_floor_proof: FloorProof | None = None,
) -> None:
    expected = {}
    if expected_user_activity_generation is not None or expected_message_tail is not None:
        expected = {"expected_user_activity_generation": expected_user_activity_generation,
                    "expected_message_tail": expected_message_tail}
    if fixed_floor_proof is not None:
        expected.update(fixed_floor_proof=fixed_floor_proof, expected_exposure_revision=exposure_revision(thread))
    try:
        store.threads.record_compact_failure(
            thread.thread_id,
            failure_code=code,
            expected_generation=thread.compact_generation,
            now=now,
            **expected,
        )
    except IdleCompactActivityChanged:
        raise
    except Exception:
        return


# LLM: B 路径（随图摘要）的 typed 失败只写线程 compact_vision_failed_generation，不增加 compact_consecutive_failures、
#   不触发熔断冷却；同代次下一次压缩读到它就选归档引用。存储异常吞掉，与 record_compact_failure 同一口径。
# 函数用途: 记录一次随图摘要失败，让同代次的下一次压缩改走归档引用。
def record_compact_vision_failure(
    store: ConversationStore,
    thread: ConversationThread,
    *,
    now: float,
) -> None:
    from .store_threads import record_thread_compact_vision_failure

    try:
        record_thread_compact_vision_failure(
            store.threads,
            thread.thread_id,
            expected_generation=thread.compact_generation,
            now=now,
        )
    except Exception:
        return


# LLM: 失败分类优先读类型化供应商或运行时error_code，再回退到异常身份；不解析异常正文，只输出有界字母数字错误码。
# 函数用途: 把真实异常的结构化错误码转成稳定 Compact 错误码，供熔断状态和界面诊断展示。
def compact_exception_code(exc: BaseException) -> str:
    typed_code = str(getattr(exc, "error_code", "") or "").strip()
    source = (
        str(exc.code)
        if isinstance(exc, ConversationCompactError)
        else (typed_code or exc.__class__.__name__)
    )
    name = "".join(
        character if character.isalnum() else "_"
        for character in source.upper()
    )[:96].strip("_")
    if name.startswith("COMPACT_"):
        return name
    return f"COMPACT_{name or 'FAILED'}"


# 压缩调用撞模型额度用完时 compact_exception_code 给出的码：COMPACT_ 前缀加 ProviderQuotaExhaustedError.error_code。
COMPACT_PROVIDER_QUOTA_EXHAUSTED = "COMPACT_PROVIDER_QUOTA_EXHAUSTED"


# LLM: 只认结构化事实：ConversationCompactError 的码等于 COMPACT_PROVIDER_QUOTA_EXHAUSTED，或它的 __cause__ 链上有
#   ProviderQuotaExhaustedError；不看文案，其它异常类型一律 False。后台各处不直接调它，统一经 is_provider_quota_failure；
#   backends.errors.is_provider_quota_exhausted_error 的 isinstance 语义不变。改动时联测 test_compact_quota_wake.py。
# 函数用途: 判断一次压缩失败是不是因为模型额度用完，让后台按额度用完处理（发额度通知、Goal 记 usage_limited）。
def compact_error_is_provider_quota(exc: BaseException) -> bool:
    from ..backends.errors import is_provider_quota_exhausted_error

    if not isinstance(exc, ConversationCompactError):
        return False
    if exc.code == COMPACT_PROVIDER_QUOTA_EXHAUSTED:
        return True
    seen: set[int] = set()
    cause = exc.__cause__
    while cause is not None and id(cause) not in seen:
        if is_provider_quota_exhausted_error(cause):
            return True
        seen.add(id(cause))
        cause = cause.__cause__
    return False


# LLM: 会话层「模型额度用完」的唯一判定：直接的 ProviderQuotaExhaustedError，或 compact_error_is_provider_quota 认得的压缩包装
#   （大线程请求前先压缩，压缩调用撞额度时就是这种形态）。唤醒额度分路（runtime._run_wake_signal）、车道环境暂停
#   （cli/gateway_lane_retry._next_failure）、持久策略失败账（background_claim._counts_as_policy_failure）和毒丸不计数
#   （wake_poison._is_transient）都只读这一处。只看类型、结构化错误码和异常链，不看文案。放在会话层是因为后端层
#   （backends.errors）不能反向依赖会话层；那里的 is_provider_quota_exhausted_error 仍是 isinstance，后端内部调用方不受影响。
#   改动时联测 test_compact_quota_wake.py。
# 函数用途: 判断一次后台失败是不是模型额度用完（包括压缩时撞到的），让唤醒、车道、策略失败账和毒丸口径一致。
def is_provider_quota_failure(exc: BaseException) -> bool:
    from ..backends.errors import is_provider_quota_exhausted_error

    return is_provider_quota_exhausted_error(exc) or compact_error_is_provider_quota(exc)


# LLM: 检查压缩调用异常链中是否存在瞬态提供者错误（限流、超时、不可用），供车道退避与毒丸统一判定。
# 函数用途: 判定压缩异常是否由瞬态提供者失败引发（排除额度用完），便于调度退避而非永久停等用户输入。
def is_compact_transient_provider_failure(exc: BaseException) -> bool:
    from ..backends.errors import ProviderTimeoutError, ProviderTransientError

    if is_provider_quota_failure(exc):
        return False
    transient_codes = {
        "PROVIDER_RATE_LIMITED",
        "PROVIDER_UNAVAILABLE",
        "PROVIDER_TIMEOUT",
        "TRANSIENT_ERROR",
        "PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED",
        "COMPACT_PROVIDER_RATE_LIMITED",
        "COMPACT_PROVIDER_UNAVAILABLE",
        "COMPACT_PROVIDER_TIMEOUT",
        "COMPACT_TRANSIENT_ERROR",
        "COMPACT_TRANSIENT_FAILURE",
    }
    queue: list[BaseException] = [exc]
    seen: set[int] = set()
    links_checked = 0
    while queue and links_checked < 6:
        curr = queue.pop(0)
        if curr is None or id(curr) in seen:
            continue
        seen.add(id(curr))
        links_checked += 1
        if isinstance(curr, (ProviderTransientError, ProviderTimeoutError, TimeoutError, ConnectionError)):
            return True
        code = compact_exception_code(curr)
        if (
            code in transient_codes
            or (code.startswith("COMPACT_") and any(sub in code for sub in ("TIMEOUT", "TRANSIENT", "RATE_LIMIT", "UNAVAILABLE", "503", "429")))
        ):
            if not is_provider_quota_failure(curr):
                return True
        err_code = str(getattr(curr, "error_code", "") or "").strip().upper()
        if (
            err_code in transient_codes
            or (err_code.startswith("COMPACT_") and any(sub in err_code for sub in ("TIMEOUT", "TRANSIENT", "RATE_LIMIT", "UNAVAILABLE", "503", "429")))
        ):
            if not is_provider_quota_failure(curr):
                return True
        c_code = str(getattr(curr, "code", "") or "").strip().upper()
        if (
            c_code in transient_codes
            or (c_code.startswith("COMPACT_") and any(sub in c_code for sub in ("TIMEOUT", "TRANSIENT", "RATE_LIMIT", "UNAVAILABLE", "503", "429")))
        ):
            if not is_provider_quota_failure(curr):
                return True
        for next_link in (getattr(curr, "__cause__", None), getattr(curr, "__context__", None)):
            if isinstance(next_link, BaseException) and id(next_link) not in seen:
                queue.append(next_link)
    return False


# LLM: 工具循环内与宿主恢复统一先规范化 code/error_code/reason_code/failure_reason 四字段；
#   任一硬阻断码优先于瞬态异常类型。仅显式标注摘要解析的分支允许包含 JSONDecodeError；未知或结构性分支（含未标注 JSON 错误）一律保持不可降级失败关闭。
# 函数用途: 用统一结构化错误码判定摘要能否续跑，补齐软码但不让瞬断类型洗掉取消、权限或CAS硬停。
def compact_degradation_decision(
    exc: BaseException,
    *,
    degrade_eligible: bool = False,
) -> tuple[bool, str]:
    import builtins
    from asyncio import CancelledError as AsyncCancelledError
    from concurrent.futures import CancelledError as FutureCancelledError
    from json import JSONDecodeError
    from urllib.error import HTTPError, URLError

    from ..backends.errors import (
        ProviderConfigurationError,
        ProviderQuotaExhaustedError,
        ProviderTimeoutError,
        ProviderTransientError,
        provider_error_http_status,
    )
    from ..common.cancellation import ToolCancelled
    from ..runtime_errors import DataCorruptionError

    hard = {
        "AUTHORITY_CONFLICT", "PIN_CONFLICT", "LEDGER_CORRUPT", "STORE_CORRUPT",
        "SCOPE_VIOLATION", "OWNER_MISMATCH", "SOURCE_CHANGED", "REQUEST_PROJECTION_UNKNOWN",
        "REQUEST_PROJECTION_CHANGED", "TOOL_COVERAGE_UNKNOWN", "REQUEST_NON_TEXT",
        "PROVIDER_QUOTA_EXHAUSTED", "QUOTA_EXCEEDED", "INSUFFICIENT_QUOTA", "BILLING",
        "AUTHENTICATION_ERROR", "INVALID_API_KEY", "CANCELLED", "CANCELED", "INTERRUPTED",
        "CAS_CONFLICT", "SCOPE_MISMATCH", "USER_CANCELLED", "AUTH_ERROR", "PERMISSION_DENIED",
    }
    soft = {"FAILED", "SUMMARY_EMPTY", "EMPTY_SUMMARY", "BUDGET_EXCEEDED", "TIMEOUT", "CIRCUIT_OPEN",
            "MODEL_CALL_FAILED", "PARSE_FAILED", "BACKEND_UNAVAILABLE"}
    if degrade_eligible:
        soft = soft | {"CANDIDATE_TOO_LARGE", "SOURCE_EMPTY"}
    pending, seen, eligible = [(exc, False)], set(), False
    reason = compact_exception_code(exc)
    while pending:
        current, parse_scope = pending.pop()
        visit = (id(current), parse_scope)
        if visit in seen:
            continue
        seen.add(visit)
        code = compact_exception_code(current).removeprefix("COMPACT_")
        codes = {code}
        for field in ("error_code", "code", "reason_code", "failure_reason"):
            value = getattr(current, field, None)
            if isinstance(value, str):
                codes.add(value.strip().upper().removeprefix("COMPACT_"))
        status = provider_error_http_status(current)
        if isinstance(current, HTTPError) and type(current.code) is int:
            status = current.code
        if codes & hard:
            return False, f"COMPACT_{sorted(codes & hard)[0]}"
        parse_scope = parse_scope or "PARSE_FAILED" in codes
        parse_leaf = parse_scope and isinstance(current, JSONDecodeError)
        if (status in {401, 402, 403, 407}
                or (isinstance(current, ValueError) and not parse_leaf)
                or isinstance(current, (ToolCancelled, AsyncCancelledError, FutureCancelledError,
                    KeyboardInterrupt, SystemExit, InterruptedError, PermissionError, DataCorruptionError,
                    ProviderQuotaExhaustedError, ProviderConfigurationError,
                    TypeError, LookupError, AssertionError))):
            return False, compact_exception_code(current)
        if current is exc and codes & soft:
            reason = f"COMPACT_{sorted(codes & soft)[0]}"
        known_soft = parse_leaf or bool(codes & soft) or status == 429 or (status is not None and status >= 500)
        known_soft = known_soft or isinstance(current, (ProviderTransientError, ProviderTimeoutError, TimeoutError, ConnectionError))
        # HTTPError继承URLError，但明确的永久4xx不能按网络瞬断放行；429/5xx已在上面判定。
        known_soft = known_soft or (isinstance(current, URLError) and not isinstance(current, HTTPError))
        # 只有真实异常组可作透明容器；任意未知叶/包装分支都拒绝，不能被外层soft洗白。
        if not known_soft and not isinstance(current, builtins.BaseExceptionGroup):
            return False, compact_exception_code(current)
        eligible = eligible or known_soft
        pending.extend((item, parse_scope) for item in (current.__cause__, current.__context__) if item is not None)
        if isinstance(current, builtins.BaseExceptionGroup):
            pending.extend((item, parse_scope) for item in current.exceptions)
    return eligible, reason


def compact_failure_is_degradable(
    exc: BaseException,
    *,
    degrade_eligible: bool = False,
) -> tuple[bool, str]:
    return compact_degradation_decision(exc, degrade_eligible=degrade_eligible)


# LLM: 两条压缩链（会话 transcript 与活动回合）的 failed 进度都从这里取失败字段：安全错误码，加上错误自带的
#   容量计量（若有；测不出为 None 的项整项缺失）。只读异常对象，不改熔断账；字段必须经 compact_progress 白名单才会外发。
# 函数用途: 把一次压缩失败整理成进度事件要带的字段，让“候选过大”失败留下候选大小与上限。
def compact_failure_progress_fields(exc: BaseException) -> dict[str, object]:
    fields: dict[str, object] = {"error_code": compact_exception_code(exc)}
    capacity = getattr(exc, "capacity", None)
    if isinstance(capacity, CompactCapacityFacts):
        # 测不出的计量（None）整项缺失，不交给 normalizer 补成 0。
        fields.update({key: value for key, value in asdict(capacity).items() if value is not None})
    return fields


__all__ = [
    "CompactAttemptBudget",
    "CompactAttemptExhausted",
    "CompactCapacityFacts",
    "compact_handoff_unavailable",
    "public_compact_attempt_facts",
    "CompactRecoveryFacts",
    "CompactInterruptCheck",
    "ConversationCompactCircuitOpenError",
    "ConversationCompactError",
    "compact_circuit_is_open",
    "compact_degradation_decision",
    "compact_exception_code",
    "compact_failure_progress_fields",
    "compact_failure_is_degradable",
    "compact_partitions",
    "is_compact_transient_provider_failure",
    "is_provider_quota_failure",
    "local_compact_recovery_exhausted",
    "raise_if_compact_interrupted",
    "record_compact_failure",
    "record_compact_vision_failure",
    "split_recent_complete_turns",
]
