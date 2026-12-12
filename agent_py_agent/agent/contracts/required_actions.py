from __future__ import annotations

"""Host-owned action obligations derived before the executable tool turn.

The model may propose which real action a request needs, but only this typed
contract can prevent an unevidenced final answer.  Tool prose and tool output
text never mutate action state.
"""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .tool_choice import ToolChoice

if TYPE_CHECKING:
    from ..tooling.runtime_contracts import ToolCall, ToolResult

_ACTION_STATUSES = frozenset(
    {
        "open",
        "satisfied",
        "unfinished",
        "needs_user_input",
        "approval_required",
        "blocked",
    }
)
_EFFECTS = frozenset({"read_only", "mutating", "dangerous"})
_EXITS = frozenset({"unfinished", "needs_user_input", "approval_required", "blocked"})


@dataclass
class RequiredAction:
    action_id: str
    source_turn_id: str
    kind: str
    allowed_tools: tuple[str, ...]
    effect_ceiling: str
    status: str = "open"
    evidence_call_ids: list[str] = field(default_factory=list)
    acceptable_exits: tuple[str, ...] = (
        "unfinished",
        "needs_user_input",
        "approval_required",
        "blocked",
    )
    blocked_reason: str = ""
    description: str = ""
    success_criteria: str = ""
    no_tool_attempts: int = 0

    def __post_init__(self) -> None:
        self.action_id = str(self.action_id or "").strip()
        self.source_turn_id = str(self.source_turn_id or "").strip()
        self.kind = str(self.kind or "execute").strip().lower()
        self.allowed_tools = tuple(
            dict.fromkeys(
                str(item or "").strip() for item in self.allowed_tools if str(item or "").strip()
            )
        )
        self.effect_ceiling = str(self.effect_ceiling or "read_only").strip().lower()
        self.status = str(self.status or "open").strip().lower()
        self.acceptable_exits = tuple(
            dict.fromkeys(str(item or "").strip().lower() for item in self.acceptable_exits)
        )
        self.blocked_reason = str(self.blocked_reason or "").strip()
        self.description = str(self.description or "").strip()
        self.success_criteria = str(self.success_criteria or "").strip()
        self.no_tool_attempts = max(0, int(self.no_tool_attempts or 0))
        if not self.action_id or not self.source_turn_id:
            raise ValueError("required action needs action_id and source_turn_id")
        if self.effect_ceiling not in _EFFECTS:
            raise ValueError(f"invalid required action effect ceiling: {self.effect_ceiling}")
        if self.status not in _ACTION_STATUSES:
            raise ValueError(f"invalid required action status: {self.status}")
        if any(item not in _EXITS for item in self.acceptable_exits):
            raise ValueError("invalid required action acceptable exit")

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_id": self.action_id,
            "source_turn_id": self.source_turn_id,
            "kind": self.kind,
            "allowed_tools": list(self.allowed_tools),
            "effect_ceiling": self.effect_ceiling,
            "status": self.status,
            "evidence_call_ids": list(self.evidence_call_ids),
            "acceptable_exits": list(self.acceptable_exits),
            "blocked_reason": self.blocked_reason,
            "description": self.description,
            "success_criteria": self.success_criteria,
            "no_tool_attempts": self.no_tool_attempts,
        }


def tool_choice_for_required_actions(
    snapshot: object | None,
    provider_tools: list[dict[str, Any]] | None,
) -> ToolChoice:
    actions = tuple(getattr(snapshot, "required_actions", ()) or ())
    open_actions = [item for item in actions if item.status == "open"]
    if open_actions:
        # open action 不强制工具选择:强制 specific/required 会在"先读后改"等前置
        # 依赖链上死锁(真机铁证 2026-08-08:修 main.go 的 action allowed_tools=
        # [edit_file],模型 read_file 被 TOOL_CHOICE_VIOLATION 连拦 3 轮 break)。
        # 工具权限与 effect 上限由执行层 _required_action_decision 硬约束
        # (REQUIRED_ACTION_TOOL_NOT_ALLOWED / REQUIRED_ACTION_EFFECT_CEILING_EXCEEDED),
        # tool_choice 只决定"是否调用",由主循环模型自主(对齐 长期助手/会话运行时)。
        return ToolChoice.auto("open_required_action")
    if actions:
        # 动作全 settled 也不强制禁工具:模型写完文件后常需继续验证(编译/跑测试),
        # 强制 none 把"修完-验证"链切断 → TOOL_CHOICE_VIOLATION break(真机铁证
        # 2026-08-08: 模型 5 轮修完 main.go 后想 go build,被"the host disabled tools
        # for this informational model turn" 连拦 3 轮 break)。settled=无待办约束,
        # 工具选择权归主循环模型(对齐 长期助手/会话运行时,评估从不硬禁)。
        return ToolChoice.auto("required_actions_settled")
    assessment = getattr(snapshot, "required_action_assessment", None)
    if _assessment_failed(assessment):
        # 评估模型失败不应一票否决禁掉整轮工具：评估只是预判，主循环模型拥有完整上下文，
        # 让它自主决定是否调用(长期助手/会话运行时 均无预评估硬禁)。评估失败硬禁曾导致
        # 真实请求整 run 无工具可用(2026-08-08 真机铁证)。
        return ToolChoice.auto("required_action_assessment_failed")
    if isinstance(assessment, dict) and assessment.get("requires_action") is False:
        # informational 评估(纯询问/闲聊/催办)不硬禁工具:催办、追问进度是真实用户最常
        # 说的消息,评估模型判 False 时整 run 禁工具 → 模型按系统提示发起调用 →
        # TOOL_CHOICE_VIOLATION → 修复轮(教 JSON 格式)方向全错 → 3 轮 break 卡死
        # (2026-08-08 真机铁证:scrapy 复刻连续 3 请求 blocked)。工具是否调用由主循环
        # 模型自主决定,评估只影响 guidance 注入。
        return ToolChoice.auto("semantic_assessment_informational")
    return ToolChoice.auto("ordinary_tool_turn")


def settle_required_action(snapshot: object | None, call: ToolCall, result: ToolResult) -> None:
    action = _action_for_call(snapshot, call)
    if action is None:
        return
    if call.call_id not in action.evidence_call_ids:
        action.evidence_call_ids.append(call.call_id)
    if result.status == "approval_required":
        action.status = "approval_required"
        action.blocked_reason = result.error_code or "APPROVAL_REQUIRED"
        return
    if result.status == "cancelled":
        action.status = "blocked"
        action.blocked_reason = result.error_code or "CANCELLED"
        return
    if result.effect_outcome == "unknown":
        action.status = "blocked"
        action.blocked_reason = result.error_code or "TOOL_OPERATION_OUTCOME_UNKNOWN"
        return
    if result.ok and _result_proves_action(result):
        action.status = "satisfied"
        action.blocked_reason = ""
        return
    if not result.retryable and result.error_code in {
        "TOOL_NOT_IN_RUNTIME_SNAPSHOT",
        "TOOL_UNAVAILABLE",
        "TOOL_NOT_ALLOWED",
        "TOOL_OPERATION_STORE_UNAVAILABLE",
        "PATH_ACCESS_DENIED",
        "URL_ACCESS_DENIED",
        "SSRF_BLOCKED",
    }:
        action.status = "blocked"
        action.blocked_reason = result.error_code


def required_action_assessment_failed(snapshot: object | None) -> bool:
    """Whether a configured structured assessor failed strict validation."""

    return _assessment_failed(getattr(snapshot, "required_action_assessment", None))


def _assessment_failed(assessment: object) -> bool:
    return bool(
        isinstance(assessment, dict)
        and assessment.get("source") == "model_structured"
        and str(assessment.get("error") or "").strip()
    )


def _result_proves_action(result: ToolResult) -> bool:
    decision = result.metadata.get("action_decision")
    effect = (
        str(decision.get("resolved_effect") or "").strip().lower()
        if isinstance(decision, dict)
        else ""
    )
    if effect == "read_only":
        return result.handler_executed and result.effect_outcome == "confirmed"
    operation = result.operation
    return bool(
        operation is not None
        and operation.status == "succeeded"
        and result.effect_outcome == "confirmed"
        and result.effect_source_ref
    )


def _action_for_call(snapshot: object | None, call: ToolCall) -> RequiredAction | None:
    actions = tuple(getattr(snapshot, "required_actions", ()) or ())
    if call.required_action_id:
        exact = next(
            (item for item in actions if item.action_id == call.required_action_id),
            None,
        )
        if exact is not None and exact.status == "open":
            return exact
        # id 指向不存在或已销账/阻塞的 action:回退工具匹配继续销账。真机铁证
        # (G4-001): 评估产出多个允许同工具的 action 时,模型多次调用复用同一个
        # required_action_id,精确匹配只销第一个,其余真实执行被漏销 → 收口门
        # REQUIRED_ACTION_HAS_NO_EVIDENCE 误杀已完成任务。宽容 id 偏差不放松
        # 执行证据(fail-closed 由 _result_proves_action 把关:动作没做照拦)。
    candidates = [
        item
        for item in actions
        if item.status == "open"
        and (not item.allowed_tools or call.tool_name in item.allowed_tools)
    ]
    if not candidates:
        return None
    # 多候选(评估产出多个允许同工具的 open action)按评估顺序先到先得分配:
    # 真实调用次数足够则每个 open action 都被真实执行证据销账,杜绝"调用全成功
    # 却因归属模糊整体漏销"的误杀;调用次数不足时剩余 open action 收口照拦。
    return candidates[0]


__all__ = [
    "RequiredAction",
    "required_action_assessment_failed",
    "settle_required_action",
    "tool_choice_for_required_actions",
]
