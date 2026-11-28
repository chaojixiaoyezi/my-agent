# LLM: 运行参数只携当前身份、typed原输入和宿主回调；输入快照不从模型attrs恢复，本片展示不进序列化结果。
# 模块用途: 定义主链执行参数和准备/循环结果；最终上下文直接从这些原输入构造，不再重复包收口字段。

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ...conversation.business_contracts import BusinessExecutionContext
from ...memory_store.recall import MemoryRecallScope
from ...path_access_policy import DelegableScope, recorded_delegable_scope
from ...tooling.registry_workspace import WorkspaceRef, workspace_ref_from_boundary

if TYPE_CHECKING:
    from ...capability.decision_recommendation import CapabilityPresentationSelection
    from ...conversation.host_actor import HostChannelActor
    from ...conversation.host_message_context import HostMessageContext


@dataclass(frozen=True)
class RecoveryEligibility:
    """原恢复事实的只读投影；发现可恢复不等于授予 claim 或执行权。"""

    eligible: bool = False
    reason_code: str = "RECOVERY_UNKNOWN"
    source_revision: str | int | None = None
    next_check_at: float | None = None
    handoff_ref: str | None = None

    @classmethod
    def from_block(cls, block: dict[str, Any] | None) -> RecoveryEligibility:
        """显式适配旧阻塞映射；未知格式 fail-closed，绝不解释 notice/message。"""
        if block is None:
            return cls(eligible=True, reason_code="")
        if not isinstance(block, dict):
            return cls()
        reason_code = block.get('reason_code')
        if not isinstance(reason_code, str) or not reason_code:
            reason_code = {
                'authority_state_unreadable': 'RECOVERY_AUTHORITY_UNREADABLE',
                'unknown_run_status': 'RECOVERY_RUN_UNKNOWN',
                'attempt_unknown_terminal': 'RECOVERY_ATTEMPT_UNKNOWN',
            }.get(block.get('reason'), 'RECOVERY_UNKNOWN')
        return cls(False, reason_code, block.get('source_revision'), block.get('next_check_at'), block.get('handoff_ref'))


# LLM: 消息/回合/运行/尝试身份独立；typed媒体/引用及opaque输入source仅本次宿主专有，source不持久化/不继承子任务，原TaskLink/SessionTask仍权威。
# 类用途: 收拢一次代理调用与宿主专有身份；模型可写属性不作认证来源，不执行模型或写文件。
@dataclass
class RunParams:
    host_foreground_interactive: bool = field(default=False, kw_only=True, repr=False, metadata={"host_only": True})
    delegated_read_only: bool = field(default=False, kw_only=True, repr=False, metadata={"host_only": True})
    inject: list[str] | None = None
    prompt_files: list[str] | None = None
    save: bool | None = None
    allowed_tools: list[str] | None = None
    write_boundary: dict[str, object] | None = None
    request_id: str = ""
    # Host-generated identity for one concrete invocation of a stable run.
    # It is intentionally separate from request_id because scheduled work can
    # retry the same durable request in a fresh execution attempt.
    attempt_id: str = ""
    run_id: str = ""
    task_id: str = ""
    task_attributes: dict | None = None
    # 宿主专有冻结身份，不能从模型 attributes 或工具参数恢复；replace 在同一片内保留。
    host_channel_actor: HostChannelActor | None = None
    # 仅Gateway受理后注入；不从模型attributes或子任务恢复，当前请求重试由replace保留。
    host_session_space: dict | None = field(default=None, kw_only=True, repr=False, metadata={"host_only": True})
    # 前台已受理空间的只读记忆范围；不代表SessionTask，也不授予工具/工作流权限。
    memory_recall_scope: MemoryRecallScope | None = field(default=None, kw_only=True, repr=False, metadata={"host_only": True})
    delegable_scope: DelegableScope | None = field(default=None, kw_only=True, repr=False, metadata={"host_only": True})
    workspace_ref: WorkspaceRef | None = field(default=None, kw_only=True, repr=False, metadata={"host_only": True})
    # 仅当前认证入站请求的引用绑定；不写模型 attrs、不继承到新请求或子代理，不承担群授权。
    host_message_references: tuple[tuple[str, str], ...] = ()
    # 同一次认证入站的唯一typed输入；消息引用字段仅为其原只读投影，不从模型attrs构造。
    host_message_context: HostMessageContext | None = None
    delivery_contract: dict | None = None
    system_prompt_override: str | None = None
    source: str = "run"
    resume_context: bool | None = None
    recovery_task_refs: list[str] | None = None
    recovery_content_paths: list[str] | None = None
    recovery_next_actions: list[str] | None = None
    on_chunk: object = None
    compact_auto_continue_depth: int = 0
    compact_auto_no_tool_continue_depth: int = 0
    context_scope: str = "default"
    # 方法目录逐 run 冻结：None 尚未读取，空元组表示无在用项；不进入持久任务 attrs。
    conversation_methods: tuple[dict, ...] | None = None
    root_user_prompt: str = ""
    carried_archive_tool_calls: list[dict[str, object]] | None = None
    carried_active_turn_user_inputs: list[dict[str, object]] | None = None
    # 同进程overflow的原生历史，只用于相同宿主请求恢复；不恢复执行权、快照或持久状态。
    native_compact_carry: object | None = None
    # LLM: 本轮上下文压力的结构化触发来源（compact_progress.COMPACT_TRIGGER_*），由溢出结果的 runtime_source 写入，
    #   只透传给恢复宿主的压缩进度事件；空串表示尚未溢出（首次准备按预检记）。
    compact_trigger_source: str = ""
    conversation_turn_id: str = ""
    # 回合触发类型（runtime/turn_trigger.TurnTrigger），None 是普通用户轮；只由后台运行时按唤醒信封构造，
    # 决定当前回合以“用户任务”还是“宿主事件”开头，不授予权限，也不进持久状态。
    turn_trigger: object | None = None
    # 宿主在同一活动回合或子代理 attempt 内共享；不从 task_attributes、提示词或模型历史恢复批准。
    runtime_rejected_actions: list[dict[str, str]] = field(default_factory=list)
    # Gateway injects one exact-turn transition callback. Runtime invokes it at
    # reservation and provider-submission edges; generic/local runs leave it empty.
    active_turn_transition_callback: object = None
    # 原Gateway宿主仅在实际invocation绑定；不序列化、不从task_attributes/模型恢复，不授新权限。
    pending_turn_input_source: object = field(default=None, repr=False, compare=False)
    # Gateway/direct 宿主回调发布本消息实际选择的 task/run/attempt；不是 prompt 或持久任务属性，
    # 沿 dataclasses.replace 续轮保留，发布失败必须在模型/工具开始前收口；callable 接口仍确认原 Store 的任务晋升。
    conversation_task_binding_callback: object = None
    # The conversation layer supplies one immutable, already-bounded completed transcript seed.
    # Native protocol maps it to provider messages; text protocol renders it once.
    conversation_history_seed: object = None
    # 本次实际采用的摘要范围和视图只在运行参数链中传递，不写入任务或线程持久态。
    compact_context: object | None = None
    # 宿主绑定本次精确 owner/thread/turn 的异常历史出口；只保存已有事实，不投递回复或续跑。
    partial_turn_callback: object = None
    capability_presentation: CapabilityPresentationSelection | None = None
    capability_presentation_evaluated: bool = False
    capability_presentation_turn_id: str = ""
    capability_presentation_callback: Callable[[CapabilityPresentationSelection | None], object] | None = field(
        default=None, repr=False, compare=False,
    )
    # 宿主可选的观察出口：收到一次能力推荐决策的结构化观测（码、版本、名称与计数），只写观察记录，不改展示或判定。
    capability_presentation_observer: Callable[[dict], object] | None = field(
        default=None, repr=False, compare=False,
    )
    # CLI 自动续跑契约(2026-08-14 根因3 设计 v2): 首轮创建后贯穿所有续跑轮,
    # 保证同一 task/run/thread 链路(不每轮隐式生成新根)。
    # - continuation_seq: 0=首轮, 1..N=续跑轮(事件账本/终态分层用)
    # - continuation_root_task_id / root_run_id / root_thread_id: 首轮稳定 ID,
    #   续跑轮复用(不新建 task/run/thread 根)
    # - parent_attempt_id: 上一轮 attempt_id(树形链, 首轮为空)
    # - continuation_prompt: 本轮续跑提示(带 is_continuation 标记, 不伪装用户请求)
    continuation_seq: int = 0
    continuation_root_task_id: str = ""
    continuation_root_run_id: str = ""
    continuation_root_thread_id: str = ""
    continuation_root_request_id: str = ""
    continuation_parent_attempt_id: str = ""
    continuation_prompt: str = ""
    # 上一轮收口原因(缺口F, 双席复核 seq1835): 续跑消息结构化 metadata
    # 的一部分, 系统内部事件可追溯每轮续跑原因, 不依赖提示文本解析。
    continuation_reason: str = ""
    # 每轮由宿主沿准确 SessionTask/TaskRun 绑定恢复；不从 task_attributes 或当前默认空间推导。
    business_context: BusinessExecutionContext | None = field(
        default=None, kw_only=True, repr=False, metadata={"host_only": True}
    )

    def __post_init__(self) -> None:
        if self.workspace_ref is not None and type(self.workspace_ref) is not WorkspaceRef:
            raise TypeError("workspace_ref 必须是宿主 WorkspaceRef 或 None")
        if self.workspace_ref is None and self.context_scope == "task_local":
            self.workspace_ref = workspace_ref_from_boundary(self.write_boundary)
        if self.delegable_scope is not None and type(self.delegable_scope) is not DelegableScope:
            raise TypeError("delegable_scope 必须是宿主 DelegableScope 或 None")
        if self.delegable_scope is None and self.context_scope == "task_local" and isinstance(self.write_boundary, dict):
            self.delegable_scope = recorded_delegable_scope(self.write_boundary.get("delegable_scope"))
        if self.memory_recall_scope is not None and type(self.memory_recall_scope) is not MemoryRecallScope:
            raise TypeError("memory_recall_scope 必须是宿主 MemoryRecallScope 或 None")
        if self.business_context is not None and not isinstance(self.business_context, BusinessExecutionContext):
            raise TypeError("business_context 必须是宿主 BusinessExecutionContext 或 None")


@dataclass(frozen=True)
class RuntimeContextRequest:
    user_prompt: str
    inject: list[str] | None
    resume_context: bool | None
    context_scope: str = "default"
    allowed_tools: list[str] | None = None
    write_boundary: dict[str, object] | None = None
    request_id: str = ""
    run_id: str = ""
    task_id: str = ""
    source: str = "run"
    save: bool | None = None
    task_attributes: dict | None = None
    workspace_ref: WorkspaceRef | None = field(default=None, kw_only=True, repr=False, metadata={"host_only": True})


# LLM: 已解析参数保留原opaque source/宿主回调/拒绝与逻辑turn；source不授权/不序列化，临时carry不替代原工具/权限快照或archive。
# 类用途: 将准备后的会话、展示、原生接续材料交给唯一工具循环；异常与展示仍分别沿原宿主出口回传。
@dataclass
class RuntimeLoopParams:
    user_prompt: str
    root_user_prompt: str
    memories: list
    runtime_injections: list
    routed_context: Any
    resume_context_section: str
    allowed_tools: list | None = None
    prompt_files: list | None = None
    write_boundary: dict | None = None
    task_attributes: dict | None = None
    delivery_contract: dict | None = None
    system_prompt_override: str | None = None
    on_chunk: object = None
    request_id: str = ""
    attempt_id: str = ""
    run_id: str = ""
    task_id: str = ""
    source: str = "run"
    context_scope: str = "default"
    save: bool | None = None
    carried_archive_tool_calls: list[dict[str, object]] | None = None
    carried_active_turn_user_inputs: list[dict[str, object]] | None = None
    native_compact_carry: object | None = None
    conversation_turn_id: str = ""
    # 同 RunParams.turn_trigger，原样传给工具循环。
    turn_trigger: object | None = None
    runtime_rejected_actions: list[dict[str, str]] = field(default_factory=list)
    active_turn_transition_callback: object = None
    # 原Gateway宿主仅在实际invocation绑定；不序列化、不从task_attributes/模型恢复，不授新权限。
    pending_turn_input_source: object = field(default=None, repr=False, compare=False)
    # LLM: 同RunParams的宿主前台事实与渠道actor，只由_runtime_loop_params复制；不序列化、不从模型或
    #   task_attributes恢复，不授新权限。
    # 字段用途: 把本次宿主签发的前台事实与发起人原样交给工具循环参数。
    host_foreground_interactive: bool = field(default=False, repr=False, compare=False)
    delegated_read_only: bool = field(default=False, kw_only=True, repr=False, metadata={"host_only": True})
    host_channel_actor: HostChannelActor | None = field(default=None, repr=False, compare=False)
    tool_runtime_snapshot: object = None
    tool_protocol_snapshot: object = None
    conversation_history_seed: object = None
    compact_context: object | None = None
    partial_turn_callback: object = None
    capability_presentation: CapabilityPresentationSelection | None = None
    capability_presentation_evaluated: bool = False
    capability_presentation_turn_id: str = ""
    capability_presentation_callback: Callable[[CapabilityPresentationSelection | None], object] | None = field(
        default=None, repr=False, compare=False,
    )
    # 宿主可选的观察出口：收到一次能力推荐决策的结构化观测（码、版本、名称与计数），只写观察记录，不改展示或判定。
    capability_presentation_observer: Callable[[dict], object] | None = field(
        default=None, repr=False, compare=False,
    )
    # RunParams 的同次 host-only 快照；装配透传由 W5 完成，不引入模型参数或执行授权。
    business_context: BusinessExecutionContext | None = field(
        default=None, kw_only=True, repr=False, metadata={"host_only": True}
    )

    def __post_init__(self) -> None:
        if self.business_context is not None and not isinstance(self.business_context, BusinessExecutionContext):
            raise TypeError("business_context 必须是宿主 BusinessExecutionContext 或 None")


@dataclass
class PreparedRuntimeContext:
    memories: list
    runtime_injections: list
    routed_context: Any
    resume_context_result: Any
    resume_context_section: str
    main_context_bundle_path: str = ""
    main_context_bundle_markdown_path: str = ""
    tool_runtime_snapshot: object = None
    tool_protocol_snapshot: object = None


# LLM: 原循环结果仅在typed overflow交回临时carry，不使用canonical消息反推ToolCall身份。
# 类用途: 将执行结果交给原收尾，让宿主保留同轮完整IR及准确插话释放ID。
@dataclass
class RuntimeLoopResult:
    final_prompt: str
    final_response: Any
    tool_rounds: int
    compression_snapshot_id: str
    compression_snapshot_path: str
    compression_applied: bool
    executed_tools: list[str]
    archive_tool_calls: list[dict[str, object]]
    active_turn_user_inputs: list[dict[str, object]]
    tool_runtime_evidence: dict[str, object]
    canonical_native_messages: list[dict[str, object]]
    native_compact_carry: object | None = None




# LLM: 原执行种子只传本工作片展示选择；工具和Skill授权仍来自原快照，None保持旧展示，不写共享Agent状态。
# 类用途: 将准备好的目录和能力名卡选择交给工具循环，不再次请求决策模型。
@dataclass
class RuntimeToolLoopSeed:
    params: RuntimeLoopParams
    memories: list
    tool_catalog_section: str
    tool_recommendations_section: str
    tool_runtime_snapshot: object = None
    tool_protocol_snapshot: object = None
    effective_contract_snapshot: object = None
    selected_skill_ids: tuple[str, ...] | None = None
    required_skill_ids: tuple[str, ...] = ()
