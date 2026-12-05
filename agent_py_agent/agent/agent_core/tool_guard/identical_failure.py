# LLM: 主代理与子代理同一回合“原样重复同一个失败调用”的硬上限只看宿主结构化事实：工具名、规范化参数摘要
#   （ToolCall.args_hash，即 tool_arguments_hash）和归一化 error_code，不读模型正文或错误文案。
#   连续段只挂在当前回合的易失参数上：任一成功、换参数、换工具或换错误码都从头计数，新回合天然清零；
#   子代理收口后 finalize 用 identical_failure_halt_facts 从本 run 归档按同一口径复算交给父级的事实。
#   阈值由调用方传入（复用 repeated_failure_halt_threshold，≤0 关闭），本模块不读配置、不写状态文件。
#   原因码唯一定义在 subagents/tool_failure_ledger（与授权阶段收口码并列）。改动时联查 _tool_loop_service 的
#   收口分支、subagent/finalize_helpers、turn_end.CONTINUABLE_REASONS（本原因不得加入）和相关测试。
# 模块用途: 计算“同一调用、同一失败”的连续次数，并给出结束当前回合所需的结构化原因、宿主说明和父级事实。
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from ...common.fast_dataclass import fast_frozen, fast_replace
from ...subagents.tool_failure_ledger import REPEATED_IDENTICAL_TOOL_FAILURE
from ...tooling.runtime_contracts import tool_arguments_hash

NON_POISONING_IDENTICAL_FAILURE_CODES = frozenset({
    "SUBAGENT_CAPACITY_EXCEEDED",
    "SUBAGENT_CAPACITY_UNAVAILABLE",
    "RUNTIME_DB_RECOVERY_DEFERRED",
    "TOOL_OPERATION_BUSY_CONFLICT",
    "TOOL_OPERATION_IN_FLIGHT",
    "RUNTIME_DATABASE_BUSY",
    "TURN_INPUT_PENDING",
    "CONTEXT_COMPACT_DEFERRED",
    "RUNTIME_TRANSITION_DEFERRED",
})


# LLM: 三个身份字段全部来自宿主 ToolCall/ToolResult；count 是当前回合内的连续次数，不跨回合持久化。
# 类用途: 表示当前回合里“同一个调用拿到同一个失败”的连续段，供硬上限判定和收口说明使用。
@fast_frozen
@dataclass(frozen=True, slots=True)
class IdenticalFailureStreak:
    tool_name: str
    args_hash: str
    error_code: str
    count: int = 1

    # LLM: 只投影结构化字段，供测试与诊断读取；不含参数值或工具输出。
    # 函数用途: 把连续段转成普通字典。
    def to_dict(self) -> dict[str, object]:
        return {"tool_name": self.tool_name, "args_hash": self.args_hash,
                "error_code": self.error_code, "count": self.count}


# LLM: 只处理失败结果（成功由调用方直接清零为 None）；三元组与上一段完全相同才累加，否则从 1 重新计数。
#   调用顺序必须是工具结果的原记录顺序，这样“中间夹了别的调用”自然打断连续段。
# 函数用途: 按一次失败的工具结果更新连续段，不修改传入对象。
def next_identical_failure_streak(
    previous: IdenticalFailureStreak | None, tool_name: str, args_hash: str, error_code: str,
) -> IdenticalFailureStreak:
    if (isinstance(previous, IdenticalFailureStreak)
            and (previous.tool_name, previous.args_hash, previous.error_code) == (tool_name, args_hash, error_code)):
        count = previous.count + 1
        if type(previous) is IdenticalFailureStreak:
            # 计数更新的字段已知，直接使用快速构造，避免通用替换的字段分派。
            return IdenticalFailureStreak(previous.tool_name, previous.args_hash, previous.error_code, count)
        return fast_replace(previous, count=count)
    return IdenticalFailureStreak(tool_name, args_hash, error_code)


# LLM: 阈值 ≤0 表示关闭；达到阈值即命中，与子代理授权阶段收口的比较口径一致。
# 函数用途: 判断连续段是否已达到硬上限。
def identical_failure_limit_reached(streak: IdenticalFailureStreak | None, threshold: int) -> bool:
    return threshold > 0 and streak is not None and streak.count >= threshold


# LLM: 按结构化错误码翻译成非技术人员可读的中文原因与下一步，同时保留错误码供排障。
# 函数用途: 消除裸露英文错误码，给出明确原因和可执行操作建议。
def describe_tool_error_code(error_code: str) -> str:
    code = str(error_code or "").strip().upper()
    if not code:
        return "执行未成功（无详细错误码），请调整参数或换用其他方法重试。"
    try:
        from ...contracts.error_taxonomy import error_contract

        contract = error_contract(code)
    except Exception:
        contract = None
    hint = str(getattr(contract, "recovery_hint", "") or "").strip() if contract else ""
    if hint:
        return f"{hint}（错误码：{code}）"
    return f"该调用因 {code} 未能成功完成，请检查输入参数、可用权限或换用替代步骤后继续。"


# LLM: 文案只由结构化字段拼出，给用户/父级和下一轮模型看；状态与续跑判定由 runtime_reason 承担，不能反向解析本文案。
#   for_child 只切换交接对象的说法（子代理交直属父级，主代理等用户），不改变任何状态。
# 函数用途: 生成当前回合被硬上限结束时的宿主说明，替代一次额外的收口模型调用。
def identical_failure_closeout_text(streak: IdenticalFailureStreak, *, for_child: bool = False) -> str:
    reason_text = describe_tool_error_code(streak.error_code)
    head = (
        f"系统已暂停当前循环：工具 {streak.tool_name} 以相同参数连续 {streak.count} 次未能成功执行。"
        f"原因说明：{reason_text} 继续原样重试不会产生新进展。"
    )
    if for_child:
        return head + "本轮已按阻塞状态交由直属父代理接管，请父代理调整方案或改派后继续。"
    return head + "已完成的进度和持续目标均已保留，请调整输入或发送新消息后继续。"


# LLM: 归档记录按工具结果原顺序排列；与工具循环逐条累加同一口径（ok 缺省视为成功，参数摘要用同一哈希），
#   只取键名不取参数值。末尾不是同调用失败段时返回空字典，不从正文补造。
# 函数用途: 从本 run 归档复算末尾的同调用同失败段，整理成交给父代理的收口事实字段。
def identical_failure_halt_facts(records: Iterable[object]) -> dict[str, object]:
    streak, last = None, None
    for record in records:
        if not isinstance(record, dict) or not str(record.get("tool") or "").strip():
            continue
        if record.get("ok") is not False:
            streak, last = None, None
            continue
        code = str(record.get("error_code") or "").strip()
        if code.upper() in NON_POISONING_IDENTICAL_FAILURE_CODES:
            continue
        parameters = record.get("parameters") if isinstance(record.get("parameters"), dict) else {}
        streak = next_identical_failure_streak(streak, str(record["tool"]).strip(),
                                               tool_arguments_hash(parameters), code)
        last = record
    if streak is None or last is None:
        return {}
    parameters = last.get("parameters") if isinstance(last.get("parameters"), dict) else {}
    return {"tool": streak.tool_name, "tools": [streak.tool_name], "error_code": streak.error_code,
            "failure_stage": str(last.get("failure_stage") or "").strip().lower(),
            "consecutive_failures": streak.count, "argument_names": sorted(str(key) for key in parameters)}


__all__ = [
    "NON_POISONING_IDENTICAL_FAILURE_CODES",
    "REPEATED_IDENTICAL_TOOL_FAILURE",
    "IdenticalFailureStreak",
    "describe_tool_error_code",
    "identical_failure_closeout_text",
    "identical_failure_halt_facts",
    "identical_failure_limit_reached",
    "next_identical_failure_streak",
]
