# LLM: 仅描述当前 Compact 的临时来源与候选投影；不新增历史权威、持久计划或 tokenizer，提交仍由 compact 原 checkpoint/CAS 控制。
# 模块用途: 携带历史及可选保留工具区，让完整恢复请求在原Compact计量，成功提交后取回同一候选。
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .compact_guard import ConversationCompactError

if TYPE_CHECKING:
    from ..agent_core.runtime.context_compactor import RuntimeCompactPolicy
    from ..backends.base import NativeWireView
    from .compact_summary_view import AppliedCompactContext
    from .models import ConversationThread, MessageLogEntry


# LLM: 显式宿主可附加同线程的已裁决scope/view；来源行已按该视图筛选，不能再用全线程摘要或游标覆盖。
# 类用途: 让宿主与Compact共享只读可重放消息范围、摘要、策略和证据，不缓存正文或授予提交权。
@dataclass(frozen=True)
class ConversationCompactSource:
    thread: ConversationThread
    messages: Sequence[MessageLogEntry]
    policy: RuntimeCompactPolicy
    recent_operation_evidence: dict[str, object]
    compact_context: AppliedCompactContext | None = None


# LLM: is_candidate区分未提交代次；retained_tool_records为None表示不替换工具，空tuple表示已知全压，不可混淆。
#   measure_only 是显式的“只计量、不提交”入口（失败诊断量固定开销用）：宿主投影器据此放宽空摘要，只交回计量，
#   交回的材料不能被提交；普通候选一律为 False，非空摘要合同不变。
# 类用途: 绑定候选摘要、可重放保留原文/IR、证据及预计代次；IR的None是不替换，空元组是已知全压。
@dataclass(frozen=True)
class ConversationCompactView:
    thread_id: str
    compact_generation: int
    summary: str
    messages: Sequence[MessageLogEntry]
    operation_evidence: dict[str, object]
    recent_operation_evidence: dict[str, object]
    history_token_budget: int
    is_candidate: bool
    retained_tool_records: tuple[dict[str, object], ...] | None = field(default=None, repr=False)
    retained_ir_history: tuple[object, ...] | None = field(default=None, repr=False)
    measure_only: bool = field(default=False, kw_only=True)
    # 服务端压缩记录（compact_remote.provider_compaction_record）：候选自己的新记录，文字摘要候选为空字典。候选上下文和
    #   它投影出的请求都按它发压缩项，不能沿用上一代视图的记录（10-08 .16 真机：主请求带着上一代的项、第一代带占位文本）。
    provider_compaction: dict[str, object] = field(default_factory=dict, kw_only=True, repr=False)
    # 锁外预演或确认生效的线程工具表（仅供支持按工具表重算完整请求的宿主投影器使用；None 表示保持当前线程工具表）。
    active_loaded_tool_names: tuple[str, ...] | None = field(default=None, kw_only=True, repr=False)


# LLM: 计量必须来自完整请求，unknown 应抛结构化错误而非填零；material 属宿主，Compact 不解释也不持久化。
#   retained_ir_history 是宿主从本候选实际要发送的材料里取出的原生 IR（不含本候选自己的摘要/交接）；None 表示投影器
#   没有给出，调用方不得当作空。它只供失败诊断计量，不参与接受门或提交。
# 类用途: 把每个候选的输入计量与其准备材料绑定，保留候选回退时不误取最后一次投影。
@dataclass(frozen=True)
class ConversationCompactProjection:
    projected_tokens: int
    material: object = field(repr=False)
    retained_ir_history: tuple[object, ...] | None = field(default=None, repr=False)
    # True 表示宿主已按 view.active_loaded_tool_names 重新投影并计量完整请求，调用方不得再扣减估算 schema 差值。
    effective_loaded_tool_names_applied: bool = field(default=False, kw_only=True, repr=False)
    wire_view: NativeWireView | None = field(default=None, kw_only=True, repr=False)
    wire_params: object | None = field(default=None, kw_only=True, repr=False)
    wire_scope_key: str = field(default="", kw_only=True, repr=False)
    fixed_tool_tokens: int | None = field(default=None, kw_only=True, repr=False)


CompactRequestProjector = Callable[[ConversationCompactView], ConversationCompactProjection]


# LLM: 有projector就必须得到完整结构化投影；None/负数/bool不能降级原粗估或冒充零token，不解析错误正文。
# 函数用途: 检查内部宿主返回的容量合同，缺事实时让原Compact失败链保存原因。
def project_compact_request(projector: CompactRequestProjector | None, view: ConversationCompactView) -> ConversationCompactProjection | None:
    if projector is None:
        return None
    result = projector(view)
    if (not isinstance(result, ConversationCompactProjection)
            or type(result.projected_tokens) is not int or result.projected_tokens < 0 or result.material is None):
        raise ConversationCompactError("完整恢复请求投影不可用", code="COMPACT_REQUEST_PROJECTION_UNKNOWN")
    return result
