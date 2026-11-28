# LLM: 只注册给本机管理员主代理（owner_type=main_agent）且 enable_gateway_restart_tool 开启；子代理运行里不可用。
# 工具只写一份重启请求就返回，真正的排空与换进程由 Gateway 服务主循环执行（gateway_parts/restart_service）。
# 发起方身份只取结构化事实：owner 三元组、会话 thread_id、会话存储根；不接受模型传入的进程号或路径。
# 本树effect无none枚举，使用read_only绕过工具排空计数/操作账；这只安排请求，handler仍硬核local/main主代理权限。
# 排空、冷却和循环保护仍由 restart_service 执行；普通用户、群 owner 及子代理不能借此获得宿主操作权。
# 模块用途: 让管理员的 my-agent 在排查中发现需要重启时，自己安排一次不会切断回合的 Gateway 安全重启。
from __future__ import annotations

import json
from typing import Any

from ..conversation.authority import current_conversation_task_attributes
from ..gateway_parts.paths import gateway_paths
from ..gateway_parts.restart_service import (
    hosting_gateway_pid,
    render_restart_receipt,
    submit_restart_request,
)
from ..runtime_context import current_subagent_run_id
from .delegated_scope import is_delegated_read_only
from .models import (
    ApprovalPolicy,
    BaseTool,
    EffectResolverPolicy,
    IdempotencyPolicy,
    ResourceScopePolicy,
    ToolAvailability,
    ToolHandlerOutcome,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
)

TOOL_NAME = "restart_gateway"
_REFUSAL_CODES = {"cooldown": "GATEWAY_RESTART_COOLDOWN", "loop_guard": "GATEWAY_RESTART_LOOP_GUARD"}
_HINT = (
    "已安排安全重启。Gateway 会按回执中的模式排空再换新进程，TUI 和 IM 会自动重连，停在半路的回合会自动续跑。"
    "请现在用一句话告诉用户正在重启并结束本轮；重启完成后你会收到观测通知，届时不要再次调用 restart_gateway。"
)


# LLM: 工具说明面向模型：强调“只写请求、立刻返回”“不要用 shell 自停”“完成后不要再次重启”，避免重启循环。
# 类用途: 管理员主代理安排 Gateway 安全重启的唯一入口。
class RestartGatewayTool(BaseTool):
    model_spec = ToolModelSpec(
        name=TOOL_NAME,
        description=(
            "安排当前 Gateway 按生效模式安全重启。回执会显示排空预算。Gateway 停领新请求并关闭新副作用工具的准入，"
            "具备接班条件后换进程。可续跑的回合会恢复，TUI 和 IM 自动重连。"
            "只在确实需要时调用，例如用户要求重启、改了只在启动时读取的配置、部署了新版本。"
            "用 /model 或 manage_models 改的模型配置下一次请求直接生效，不需要重启。"
            "调用后立刻返回 scheduled；不要再用 shell 执行 my-agent gateway restart/stop 或 kill 进程。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "description": "为什么需要重启，一句话；会写进 Gateway 日志并展示给用户。",
                },
            },
            "required": ["reason"],
            "additionalProperties": False,
        },
        hints=ToolModelHints(
            category="system",
            use_cases=(
                "用户明确要求重启 Gateway",
                "排查中确认必须重启才能生效（启动时读取的配置、新部署的版本）",
            ),
            avoid_when=(
                "只改了模型配置：下一次请求直接生效，不需要重启",
                "刚收到“重启已完成”的观测：不要再次重启或为了验证而重启",
                "不要用 shell 的 my-agent gateway restart/stop 或 kill 代替本工具",
            ),
            keywords=("restart gateway", "gateway restart", "重启 gateway", "重启网关", "安全重启"),
            examples=('{"tool":"restart_gateway","reason":"用户要求重启以加载新的通道配置"}',),
            default_deferred=True,
            deferred_summary="安排 Gateway 安全重启（不要用 shell 重启或 kill 进程）",
        ),
    )
    runtime_policy = ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy("read_only"),
        approval_policy=ApprovalPolicy("never"),
        idempotency_policy=IdempotencyPolicy("operation"),
        resource_scopes=ResourceScopePolicy(mode="declared", static_scopes=("gateway:current",)),
        promotes_task=False,
        mutates_workspace=False,
        allow_delegated_read_only=False,
    )

    # LLM: agent 是路径与身份的唯一来源；测试可传最小兼容对象，生产不接受模型给出的路径。
    # 函数用途: 绑定当前主代理，用它定位 Gateway 目录和发起会话。
    def __init__(self, agent: object) -> None:
        self.agent = agent

    # LLM: 重核可信 local/main 与 runner/registry 主代理身份，注册存在不代替当前授权事实。
    # 函数用途: 非管理员和子代理查询时明确隐藏宿主重启能力。
    def availability(self) -> ToolAvailability:
        from ..user_space.approval_mode import is_permission_admin

        if is_delegated_read_only():
            return ToolAvailability.unavailable("受托只读会话不能安排重启，请由管理员在主会话发起。",
                                                error_code="DELEGATED_SCOPE_DENIED")
        if (not is_permission_admin(getattr(self.agent, "home_paths", None)) or current_subagent_run_id(self.agent)
                or getattr(getattr(self.agent, "tools", None), "owner_type", "main_agent") != "main_agent"):
            return ToolAvailability.unavailable("gateway restart is scheduled only by the main conversation agent")
        return ToolAvailability.ready()

    # LLM: 副作用：写 Gateway 根目录下的 gateway_restart.request 与冷却记录；不启动/停止任何进程。
    #   拒绝（不在 Gateway 内、冷却中、防循环）都在写入前返回并标记 not_started。
    # 函数用途: 校验托管身份与发起会话，提交一份安全重启请求并返回 scheduled/coalesced 回执。
    def execute(self, params: dict[str, Any]) -> ToolHandlerOutcome:
        from ..user_space.approval_mode import is_permission_admin

        if is_delegated_read_only():
            return _refuse("受托只读会话不能安排重启，请由管理员在主会话发起。", "DELEGATED_SCOPE_DENIED")
        if (not is_permission_admin(getattr(self.agent, "home_paths", None)) or current_subagent_run_id(self.agent)
                or getattr(getattr(self.agent, "tools", None), "owner_type", "main_agent") != "main_agent"):
            return _refuse("只有本机管理员主会话能安排 Gateway 重启。", "TOOL_PERMISSION_DENIED")
        target_pid = hosting_gateway_pid()
        if target_pid <= 0:
            return _refuse("当前会话不在 Gateway 进程内运行，无法安排安全重启。", "GATEWAY_RESTART_NOT_HOSTED")
        reason = str(params.get("reason") or "").strip()
        if not reason:
            return _refuse("reason 必填：用一句话说明为什么需要重启。", "TOOL_INVALID_ARGUMENTS")
        config = getattr(self.agent, "config", None)
        result = submit_restart_request(
            gateway_paths(self.agent),
            target_pid=target_pid,
            requester=_requester(self.agent),
            reason=reason,
            cooldown_seconds=float(getattr(config, "gateway_restart_cooldown_seconds", 30) or 0),
            config=config,
        )
        status = str(result.get("status") or "")
        if status in _REFUSAL_CODES or status == "conflict":
            # 冲突回执只带在位操作的身份与下一步，不带在位请求全文；同样是写入前的 not_started 拒绝。
            body = {key: value for key, value in result.items() if key != "request"}
            code = str(result.get("error_code") or "") if status == "conflict" else _REFUSAL_CODES[status]
            return _refuse(json.dumps(body, ensure_ascii=False), code, raw=True)
        request = result.get("request") or {}
        receipt = result["restart_receipt"]
        body = {
            "status": status,
            "request_id": request.get("request_id"),
            "target_pid": target_pid,
            "turn_wait_seconds": receipt["budgets"]["turn_wait_seconds"],
            "restart_receipt": receipt,
            "hint": render_restart_receipt(receipt) + _HINT,
        }
        return ToolHandlerOutcome(TOOL_NAME, True, json.dumps(body, ensure_ascii=False))


# LLM: 仅从当前代理的权威会话属性与存储根提取身份，不接受工具参数覆盖。
# 函数用途: 组装重启请求中的发起会话结构化身份。
def _requester(agent: object) -> dict[str, object]:
    home = getattr(agent, "home_paths", None)
    store = getattr(agent, "conversation_store", None)
    storage_root = getattr(getattr(store, "storage", None), "root", "")
    return {
        "kind": "agent_tool",
        "owner_provider": str(getattr(home, "owner_provider", "") or ""),
        "owner_kind": str(getattr(home, "owner_kind", "") or ""),
        "owner_id": str(getattr(home, "owner_id", "") or ""),
        "thread_id": str(current_conversation_task_attributes(agent).get("conversation_thread_id") or ""),
        "conversation_store_root": str(storage_root or ""),
    }


# LLM: 统一把校验阶段拒绝包装为 not_started 工具结果，不产生操作账或副作用。
# 函数用途: 构造带结构化错误码的重启拒绝响应。
def _refuse(message: str, code: str, *, raw: bool = False) -> ToolHandlerOutcome:
    return ToolHandlerOutcome(
        TOOL_NAME,
        False,
        message if raw else json.dumps({"error": message}, ensure_ascii=False),
        error_code=code,
        effect_outcome="not_started",
        failure_stage="validation",
    )


__all__ = ["RestartGatewayTool", "TOOL_NAME"]
