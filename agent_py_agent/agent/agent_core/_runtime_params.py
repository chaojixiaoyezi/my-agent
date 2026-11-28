# LLM: 本模块定义一次 run 和工具循环参数；replace 保留同轮控制及复核去重，临时建议标记不拥有权限或完成状态。
# 模块用途: 保存模型循环、执行、压缩和归档参数；降级标记及增长基线只随同轮replace传递，不进入canonical IR或新run。

from __future__ import annotations

from dataclasses import dataclass, field
from threading import RLock
from typing import TYPE_CHECKING, Any

from ..action_protocol import RunScope
from ..common.cancellation import CancellationToken
from ..concurrency.interrupt import is_interrupted
from .model.context_estimate_cache import ContextEstimateMemo

if TYPE_CHECKING:
    from ._tool_loop_service import MutationBook

# 参数减量第 3 批 D 组（2026-09-27）：协议违规修复机会次数不再是配置项 max_protocol_repairs，这里是唯一定义；
# ToolLoopExecuteParams.max_protocol_repairs 的字段默认值与 runtime/loop_support 装配参数都用它，response_decision 只读 params。
MAX_PROTOCOL_REPAIRS = 2


# LLM: 最终收口仅携原run参数与已采纳结果；attempt必须沿构造点显式传递，不从响应正文或来源反推身份。
# 类用途: 冻结最终归档和公开消息所需的原请求、尝试、运行与会话范围。
@dataclass(frozen=True)
class FinalizeContext:
    user_prompt: str
    final_prompt: str
    final_response: Any
    memories: list
    executed_tools: list
    archive_tool_calls: list
    routed_context: Any
    resume_context_result: Any
    runtime_injections: list
    compression_snapshot_id: str
    compression_snapshot_path: str
    compression_applied: bool
    request_id: str
    run_id: str
    task_id: str
    source: str
    do_save: bool
    task_attributes: dict | None
    recovery_task_refs: list | None
    recovery_content_paths: list | None
    recovery_next_actions: list | None
    tool_rounds: int = 0
    compact_auto_continue_depth: int = 0
    compact_auto_no_tool_continue_depth: int = 0
    main_context_bundle_path: str = ""
    main_context_bundle_markdown_path: str = ""
    delivery_contract: dict | None = None
    # 子代理 task_local 回合的 compact 阈值覆盖依赖这个字段；来源是 run params 的 context_scope。
    context_scope: str = "default"
    active_turn_user_inputs: list[dict[str, object]] = field(default_factory=list)
    tool_runtime_evidence: dict[str, object] = field(default_factory=dict)
    canonical_native_messages: list[dict[str, object]] = field(default_factory=list)
    # Typed sink used only to retrieve tool-boundary-confirmed assistant parts.
    on_chunk: object = None
    attempt_id: str = ""
    mutation_book: MutationBook | None = field(default=None, kw_only=True, repr=False, compare=False)


# LLM: ToolLoopExecuteParams保存本run事实；降级桩依四元来源，15%重试基线仅本轮replace传递，不序列化或授权。
# 类用途: 汇总本轮上下文、快照、取消和摘要范围；降级投影和重试基线与真实工具账分离，新run重置。
@dataclass(frozen=True)
class ToolLoopExecuteParams:
    user_prompt: str
    memories: list
    runtime_injections: list
    prompt_files: list
    tool_catalog_section: str
    tool_recommendations_section: str
    tool_context: list
    effective_on_chunk: Any
    allowed_tools: Any
    write_boundary: Any
    task_attributes: dict | None
    request_id: str
    run_id: str
    task_id: str
    one_shot_tool_calls: set
    executed_tools: list
    archive_tool_calls: list
    # Unique host-owned invocation identity.  Stable run/task ids remain the
    # durable lineage while provider call ids are namespaced by this attempt.
    attempt_id: str = ""
    # 会话运行时 run snapshot: catalog, search, native Schema and execution share one tool universe.
    tool_runtime_snapshot: Any = None
    # 仅活跃attempt内的弱通知订阅；不进入归档，replace沿当前执行片共享。
    _capability_update_source: Any = field(default=None, repr=False, compare=False)
    # 能力刷新副本只共享本请求的释放所有权；快照/权限值仍保持各副本不可变。
    _capability_refresh_lock: Any = field(default_factory=RLock, repr=False, compare=False)
    _provider_history_owners: Any = field(default=None, repr=False, compare=False)
    _capability_update_epoch: int = -1
    _capability_next_expiry: float = 0.0
    _capability_recheck_tools: frozenset[str] = frozenset()
    # The provider capability and native/text decision are fixed once per run.
    tool_protocol_snapshot: Any = None
    # The existing EffectiveContractSnapshot remains the sole task obligation authority.
    effective_contract_snapshot: Any = None
    selected_skill_ids: tuple[str, ...] | None = None
    required_skill_ids: tuple[str, ...] = ()
    in_use_method_ids: tuple[str, ...] = ()
    # 压缩带回的本轮尝试集合：frozen 参数内仅改此容器，replace 续轮共用；新 run 从空集合起步。
    conversation_method_carry_attempts: set[tuple[str, int]] = field(default_factory=set)
    # One host-owned token follows this run through shell/MCP/HTTP/long-poll boundaries.
    cancellation_token: CancellationToken = field(
        default_factory=lambda: CancellationToken(_external_check=is_interrupted)
    )
    tool_rounds: int = 0
    save: bool | None = None
    live_archive_state: dict[str, object] = field(default_factory=dict)
    # 请求局部纯数字缓存与同步对象不进入归档state，replace沿本轮共用；不同请求各自创建。
    _context_estimate_memo: ContextEstimateMemo = field(default_factory=ContextEstimateMemo, repr=False, compare=False)
    # 本请求的原生工具表转换缓存（S3）：只存（同一批 spec 对象, 转换结果），replace 沿本轮共用，不进归档。
    _native_tools_memo: dict[str, object] = field(default_factory=dict, repr=False, compare=False)
    # 本轮写入与 run_command 共用的决策请求去重；不持久化、不写归档、不挪用工具执行幂等集合。
    delivery_review_requested_records: set[str] = field(default_factory=set)
    # LLM: 空正文预算的进展事实：本轮「本次实际执行成功、非重放」的工具名（executed_tools 的
    #   新鲜执行子集）。旧成功回执重放时 ok=True 但 handler_executed=False、operation.replayed=True，
    #   不能算新完成的工作（review36 R36-1）；只供空正文预算恢复判据，不改 executed_tools 口径。
    # 字段用途: 记录本轮真正新执行成功的工具调用，供空正文续跑预算按进展恢复。
    fresh_successful_tools: list[str] = field(default_factory=list)
    # 原生 tool_use（native）下与 tool_context 文本链路并存的结构化 IR 历史
    # （AssistantTurn / ToolResult / UserTurn / CompactionSummary）；text 协议下恒为空，
    # 由 message_adapter 翻成厂商原生 messages。详见 agent_core/tool_ir_history.py。
    tool_ir_history: list = field(default_factory=list)
    # 仅本轮有效；不修改canonical历史，也不从旧会话/其它Owner恢复。
    compact_degradation_latched: bool = False
    compact_degradation_reason: str = ""
    # 本次摘要失败时的完整校准压力；普通续轮不更新，增长至少15%才再尝试摘要。
    compact_degraded_baseline_tokens: int = 0
    compact_degradation_stubs: dict[tuple[str, str, str, str], Any] = field(default_factory=dict, repr=False, compare=False)
    conversation_turn_id: str = ""
    # 回合触发类型（runtime/turn_trigger.TurnTrigger），None 是普通用户轮；决定当前回合开头、推荐节与原生历史保存。
    turn_trigger: object | None = None
    # LLM: Completed prior turns stay separate from current-turn IR so finalization can persist
    # only the new turn while provider requests still receive one chronological message list.
    # 字段用途: 保存已结束会话回合的原生消息前缀，当前 run 只在其后追加新 IR。
    provider_history_messages: list[dict[str, object]] = field(default_factory=list)
    system_prompt_override: str | None = None
    context_scope: str = "default"
    delivery_contract: dict | None = None
    run_scope: RunScope | None = None
    root_user_prompt: str = ""
    source: str = "run"
    runtime_guard_policy: object | None = None
    # Auxiliary presentation-only model turns (for example the model-authored
    # background receipt) must not drain user steering or task lifecycle input.
    # Those inputs belong to the real active task turn and remain pending until
    # that turn reaches its next model safe point.
    consume_pending_turn_input: bool = True
    # Real user turns added to this already-running task (currently /btw).
    # These structured packets cross compact continuations; provider text is
    # still emitted through UserTurn IR/tool_context at its chronological point.
    active_turn_user_inputs: list[dict[str, object]] = field(default_factory=list)
    # Gateway-only typed callback serializes reservation/submission with exact-turn close.
    active_turn_transition_callback: object = None
    # 原Gateway宿主仅在实际invocation绑定；不序列化、不从task_attributes/模型恢复，不授新权限。
    pending_turn_input_source: object = field(default=None, repr=False, compare=False)
    # LLM: 前台事实与渠道actor只从本次宿主RunParams经RuntimeLoopParams复制；不序列化、不从模型或
    #   task_attributes恢复，不授新权限，工具账本每次调用仍经owner_access重新核验。
    # 字段用途: 让工具执行时的前台管理员核验与审批诊断身份读到本次宿主签发的原值。
    host_foreground_interactive: bool = field(default=False, repr=False, compare=False)
    delegated_read_only: bool = field(default=False, kw_only=True, repr=False, metadata={"host_only": True})
    host_channel_actor: object = field(default=None, repr=False, compare=False)
    # Completed conversation history stays separate from the current run's tool IR. The seed is
    # immutable and already bounded/compacted by ConversationStore.
    conversation_history_seed: object = None
    # 本次应用的 Compact 视图仅供模型展示与来源隐藏，原 archive 仍保留全部调用。
    compact_context: object | None = None
    # Progressive disclosure: an explicit tool_search selection makes these
    # already-authorized deferred tools visible to the next model call only.
    loaded_tool_names: set[str] = field(default_factory=set)
    # action_candidate 自动执行计划（tool_context/decision_action_execute.HostAction）：决策点在记录观察调用时追加，
    # tool_loop/round_execution 在同一条记录之后取走并执行；只在本轮内存里，不持久化、不进 compact。
    host_actions: list = field(default_factory=list)
    # 会话运行时 turn snapshot: volatile wall-clock fields must not rewrite the
    # first provider message on every tool round and invalidate prompt caching.
    workspace_context_snapshot: str = ""
    clock_context_snapshot: str | None = None
    # RF-W5：本 run 开头冻结一次的稳定提示段（prompting_parts.builder.StablePromptSections）；None 时逐轮按旧路径计算。
    stable_prompt_sections: Any = None
    # 协议违规修复机会次数：模型输出格式偶发抖动时先给几次结构化重试再 break（代码常量，见模块顶部）。
    max_protocol_repairs: int = MAX_PROTOCOL_REPAIRS
    # 部署者显式开启 hard_failure_halt 后，同一工具同类失败连续达硬阈值的
    # 收口标记(tool_name, failure_class, count)。默认可恢复失败只返给模型
    # 换策略，不写本字段；同一批后续成功还会撤销早到的旧标记。
    repeated_failure_halt: tuple[str, str, int] | None = None
    # 显式硬门真收口标记:True 时本轮不再自动续跑,等用户提供新思路。
    repeated_failure_halt_exhausted: bool = False
    # 子代理(task_local)同一错误码在授权阶段连续失败达阈值时的连续段摘要；非空时本轮按
    # blocked + REPEATED_TOOL_AUTHORIZATION_FAILURE 收口交直属父级，同批后到的任一成功会撤销它。
    authorization_failure_halt: dict[str, object] | None = None
    # 当前回合“同一调用（工具名＋规范化参数摘要）拿到同一错误码”的连续段（主/子代理共用）；成功或换调用即清零，
    # 只活在本回合参数上，新回合从空开始。类型为 tool_guard.identical_failure.IdenticalFailureStreak。
    identical_failure_streak: object | None = None
    # 上述连续段达到 repeated_failure_halt_threshold 时的收口标记；非空时主代理本轮以 unfinished +
    # REPEATED_IDENTICAL_TOOL_FAILURE 结束（不可续跑，Goal 不自动开下一轮），子代理以 blocked 交直属父级。
    identical_failure_halt: object | None = None
    # 当前 run 内已由交互审批确认的精确 ActionPolicy binding；不持久化、不按工具名泛化。
    runtime_approved_actions: list[dict[str, str]] = field(default_factory=list)
    # 同一宿主执行链共享的拒绝/取消指纹，跨自动续轮和 Compact 保留；不跨子代理或新调用。
    # provider 重建 call identity 时仍按 tool_name + args_hash 阻止重复弹框，参数变化后可重新申请。
    runtime_rejected_actions: list[dict[str, str]] = field(default_factory=list)




@dataclass(frozen=True)
class ArchiveRunParams:
    do_save: bool
    user_prompt: str
    final_response: Any
    archive_tool_calls: list
    run_request_id: str
    run_id: str
    task_id: str
    source: str
    task_attributes: dict | None = None
    context_scope: str = "default"


@dataclass(frozen=True)
class EstimateTokenParams:
    user_prompt: str
    runtime_injections: list
    memories: list
    final_response: Any
    archive_tool_calls: list
    run_request_id: str
    turn_id: str
    final_prompt: str = ""
    context_scope: str = "default"
    task_attributes: dict | None = None
