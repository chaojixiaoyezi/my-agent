"""特权工具动作审计接线(审计 #13):shell/写删/外发 URL 等特权动作落审计,审计接口不再零调用。

原状:AuditLogger 写齐了脱敏白名单/UUID/双层锁,但生产执行路径零调用——特权工具动作全程无审计。
本模块在工具分发 seam(execute_traced_tool_call)对特权工具落一条审计:谁(agent owner)对什么
(target)做了什么(工具)、成败。actor 取 config owner 身份;接 gateway 端"哪个用户触发"是更细的
请求级身份穿透(seam 处够不到),留专项。target_id 记命令/路径/URL——属审计价值(脱敏白名单刻意
不脱它们,见审计 #13 bfdb19e4),超长截断。

铁律:审计失败只吞不冒泡,绝不影响工具执行本身(热路径稳定性第一)。
"""

from __future__ import annotations

# 特权工具 → 取作审计 target 的候选参数键(按序取第一个存在的)
_PRIVILEGED_TARGETS = {
    "run_command": ("command",),
    "write_file": ("path",),
    "edit_file": ("path",),
    "apply_patch": ("path", "patch"),
    "web_fetch": ("url", "urls"),
}

def audit_privileged_tool_call(agent: object, payload: dict, result: object) -> None:
    """特权工具调用后落一条审计。非特权工具 / 缺 config / 异常一律静默跳过,绝不影响工具执行。"""
    try:
        tool = str(getattr(result, "tool", "") or payload.get("tool") or "")
        config = getattr(agent, "config", None)
        if tool not in _PRIVILEGED_TARGETS or config is None:
            return
        _write_tool_audit(config, tool, payload, result)
    except Exception:
        pass  # 审计绝不影响工具执行(审计 #13)


def _write_tool_audit(config: object, tool: str, payload: dict, result: object) -> None:
    logger = _logger_for(config)
    if logger is None:
        return
    from ..audit.records import AuditStatus, LogParams
    from ..settings.defaults import config_value_or_default

    ok = bool(getattr(result, "ok", False))
    from ..tooling.input_facts import tool_input_facts

    params = payload.get("params")
    safe_input = params if isinstance(params, dict) else {
        key: value for key, value in payload.items() if key not in {"tool", "kind"}
    }
    details: dict[str, object] = {
        "ok": ok,
        "input_facts": tool_input_facts(safe_input),
        "handler_executed": bool(getattr(result, "handler_executed", False)),
        "duration_ms": max(0, int(getattr(result, "duration_ms", 0) or 0)),
    }
    if not ok:
        details.update(
            {
                "error_code": str(getattr(result, "error_code", "") or "UNKNOWN_ERROR"),
                "reported_error_code": str(
                    getattr(result, "reported_error_code", "") or "UNKNOWN_ERROR"
                ),
                "failure_stage": str(
                    getattr(result, "failure_stage", "") or "unclassified"
                ),
            }
        )
    logger.log(LogParams(
        action="TOOL_EXECUTE",
        user_id=str(config_value_or_default(config, "my_agent_owner_id") or "main"),
        channel=str(config_value_or_default(config, "my_agent_owner_kind") or "main"),
        target_type=tool,
        target_id=_tool_target(tool, payload),
        status=AuditStatus.SUCCESS if ok else AuditStatus.ERROR,
        details=details,
    ))


# LLM: 实现在 audit 包（gateway_parts 等不能依赖 agent_core 的层也可直接调用）；这里沿本模块 _logger_for，
#   使既有测试替身与按路径共享的记录器保持同一入口。
# 函数用途: 为一次管理员操作写一条 ADMIN_ACCESS 审计，返回是否已入账。
def audit_admin_action(config: object, *, user_id: str, channel: str, target_type: str, target_id: str,
                       ok: bool, details: dict) -> bool:
    from ..audit.logger import audit_admin_action as _audit_admin_action

    return _audit_admin_action(config, user_id=user_id, channel=channel, target_type=target_type,
                               target_id=target_id, ok=ok, details=details, logger_for=_logger_for)


def _tool_target(tool: str, payload: dict) -> str:
    params = payload.get("params")
    source = params if isinstance(params, dict) else payload
    for key in _PRIVILEGED_TARGETS.get(tool, ()):
        value = source.get(key)
        if value:
            return str(value)[:200]
    return ""


# 函数用途: 取按审计路径共享的进程内 AuditLogger（缓存在 audit 包，管理员入口共用同一实例）。
def _logger_for(config: object) -> object | None:
    from ..audit.logger import shared_audit_logger

    return shared_audit_logger(config)


def reset_for_test() -> None:
    """测试钩子:清掉缓存的 AuditLogger(换 tmp 审计路径时用)。"""
    from ..audit.logger import reset_shared_audit_loggers

    reset_shared_audit_loggers()
