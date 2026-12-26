# LLM: 按结构化响应决定工具/续跑/结束；本 run 取消优先于交付、核验及截断返工，保留其它 typed 原因。
# 统一取消响应在本层构造，装配层只保留兼容委托；不回导顶层循环或创建新的取消状态。
# 模块用途: 统一模型轮裁决和修复预算，保存真实响应原因与无工具续跑历史，不从正文推断完成。
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import ClassVar

from ...backends import ModelResponse
from ...backends.response_completion import has_reasoning_content
from ...backends.tool_protocol_adapter import (
    ProviderToolCallRequest,
    ProviderToolCallResult,
    ToolProtocolViolation,
    canonical_tool_calls_from_response,
)
from ...common import hot_json
from ...common.fast_dataclass import fast_frozen, fast_replace
from ...tooling.content_recovery_mode import (
    LongContentRecoveryRequest,
    long_content_recovery_context,
)
from ...tooling.runtime_contracts import ToolCall, ToolChoice
from ...turn_end import infer_turn_end_reason
from .._runtime_params import ToolLoopExecuteParams
from ..runtime.guidance import (
    active_turn_user_reply_required,
    satisfy_active_turn_user_reply,
)
from ..tool_guard.unresolved_runtime_issue import (
    has_unresolved_runtime_issues,
    unresolved_runtime_issue_context,
)
from ..tool_ir_history import record_unexecuted_response_ir
from .deliverable_closeout import (
    declared_deliverables,
    deliverable_closeout_block,
    deliverable_report,
    record_undeclared_delivery,
)

_LOGGER = logging.getLogger(__name__)

_PROTECTED_TOOL_MARKERS = (
    "[tool-record",
    "[tool-output-record",
    "[/tool-call]",
    "[tool-result;",
)

# 空正文 nudge 的有界次数:执行过工具或生成有效思考后，模型空正文无工具调用时,
# 塞一条提示要求继续;超限后诚实失败(USER_REPLY_UNAVAILABLE),不让坏输出无限烧 token。
_MAX_EMPTY_TEXT_REPAIR_COUNT = 2
_EMPTY_TEXT_NUDGE = (
    "[tool-system]\n"
    "上一轮模型响应没有可展示的正文或工具调用。请结合当前请求、已保存思考和已有工具结果继续推进："
    "任务未完成就调用下一步工具，任务已完成才给最终回答。不要重复读取同一批材料，"
    "也不要只复述计划。"
)
_ACTIVE_TURN_EMPTY_REPLY_NUDGE = (
    "[tool-system]\n"
    "本次模型调用已经接收了一条真实用户补充消息，但尚未生成可展示的助手正文。"
    "请先用简短自然语言直接回应这条补充，再继续原任务；不要只在思考中提到它，"
    "也不要把内部状态或这段系统提示复述给用户。"
)


# 仅属于真实安全边界或工具权限拒止的协议违例，禁止自动续跑，需人工处理或切回工具集。
_BLOCKING_PROTOCOL_VIOLATION_CODES = frozenset({
    "TOOL_PROTOCOL_RUN_MISMATCH",
    "TOOL_CHOICE_VIOLATION",
    "TOOL_UNAVAILABLE",
    "TOOL_CALL_IN_BODY",
})


def _configured_decision_int(raw: object, default: int) -> int:
    if isinstance(raw, bool) or type(raw) is not int or raw < 0:
        return default
    return raw


# 单回合累计纠偏总次数上限
_MAX_CUMULATIVE_TURN_REPAIR_COUNT = 10


# LLM: 各类修复预算只在当前工具循环累计；字段不代表工具执行记录或同目标连续失败，不得混用。
# 类用途: 保存互相独立的纠偏次数，让每次裁决保留已用预算而不创建第二份失败账。
# LLM: 本工具循环各类修复预算分别累计，不能从计数推断同一文件连续失败；修改须同步裁决与原生恢复测试。
# 类用途: 保存本轮已经使用的纠偏次数，让不同恢复原因各守上限，不增加持久任务状态。
@fast_frozen
@dataclass(frozen=True, slots=True)
class ToolLoopRepairCounters:
    __test__: ClassVar[bool] = False

    protected_marker_repairs: int = 0
    unresolved_runtime_issue_redirects: int = 0
    protocol_repairs: int = 0
    empty_text_repairs: int = 0
    # 本工具循环累计的长度截断写纠偏次数，独立于协议修复；不是同一目标的连续失败次数。
    truncated_write_repairs: int = 0
    # R248: 最终答复被输出上限截断后的轮内续跑次数（不重启整轮，见 _truncated_final_resume）。
    truncated_output_repairs: int = 0
    # 「只思考截断」续跑实际降一档思考强度的次数（至多 1 次；与截断续跑预算分开，任何一方不吃另一方额度）。
    truncation_thinking_downgrades: int = 0
    # 门槛5 续跑探针: 本轮模型调用被供应商超时打断且重试救回、**且本轮确实执行过工具**，模型
    # 零工具调用只回一句承诺时放行的轮内探针次数（至多 1 次，与截断续跑分开计数、互不吃预算）。
    # 探针那一枪零工具调用 → 在「探针之前那一枪」与该枪之间原样交付更长的一条（无损 tie-break），
    # 探针本身不再 +1；探针带工具调用则一切按既有工具轮语义走。
    provider_timeout_resume_repairs: int = 0
    # 09-30：连续收到“工具参数不是合法 JSON 对象”的响应次数；成功执行一轮工具后清零（与累计型的协议修复分开）。
    invalid_arguments_repairs: int = 0
    # 空正文预算的进展水位：上次空正文 nudge 时「本次实际执行成功、非重放」的工具数
    # （fresh_successful_tools 长度）。空正文裁决前对照它判断“自上次空正文以来是否有真实进展”，
    # 有进展就把 empty_text_repairs 归 0；旧成功回执重放（ok=True 但 handler_executed=False、
    # operation.replayed=True）不算新进展（review36 R36-1）。
    empty_text_progress_marker: int = 0
    # 本轮累计纠偏次数上限（protocol + truncated_write + truncated_output），交替纠偏达 10 次强制收敛停止
    cumulative_turn_repairs: int = field(default=0, compare=False)
    # 背靠背「只思考截断」（零可见正文、零工具输出就顶到输出上限）的连续次数；任何别的响应都清零。
    #   不是累计预算，只用来识别同一轮里连续的无进展失控生成（见 _CONSECUTIVE_THINKING_ONLY_TRUNCATION_STOP_COUNT）。
    thinking_only_truncation_streak: int = 0
    task_progress_auto_continuations: int = 0


# LLM: 截断续跑与"分块写纠偏"是两件事：前者针对最终答复被输出上限截断，后者针对工具参数被截断。
#   分开计数，避免互相吃掉预算。
# 函数用途: 增加一次截断续跑计数，同时保留其他修复计数。
def _inc_truncated_output(counters: ToolLoopRepairCounters) -> ToolLoopRepairCounters:
    updates = {"truncated_output_repairs": counters.truncated_output_repairs + 1}
    if hasattr(counters, "cumulative_turn_repairs"):
        updates["cumulative_turn_repairs"] = counters.cumulative_turn_repairs + 1
    return fast_replace(counters, **updates)


# LLM: 超时续跑同样是有界的一次性修复，计数与截断续跑、协议修复、空正文 nudge 全部独立。
# 函数用途: 增加一次"供应商超时重试后模型只承诺不动作"的轮内续跑计数。
def _inc_provider_timeout_resume(counters: ToolLoopRepairCounters) -> ToolLoopRepairCounters:
    return fast_replace(counters, provider_timeout_resume_repairs=counters.provider_timeout_resume_repairs + 1)


# LLM: 输出上限截断后的续跑指令照抄成熟 harness 的做法（终端交互 query.ts 的
#   "Resume directly — no apology, no recap … break remaining work into smaller pieces"）：
#   明确禁止道歉/复述，要求接着断点写，并把剩余工作拆小；不引入任何"关键词判合格"的机器验收。
# 常量用途: 截断续跑回灌给模型的宿主指令。
_TRUNCATED_OUTPUT_RESUME_COUNT = 2
_TRUNCATED_OUTPUT_RESUME = (
    "[output-limit-resume]\n"
    "上一条回复被供应商输出上限截断了，不能当作完成。请直接从被截断处接着写："
    "不要道歉、不要复述已经写过的内容、不要总结。"
    "把剩余工作拆成更小的块（较长的工具参数也请拆成小块给出），每块做完立刻落盘或执行，再继续下一块；"
    "需要调用工具就直接调用。本条指令不指定任何具体工具，也不假定上一轮调用了哪个工具。"
    "如果上一轮还没有产出正文或工具调用（只有推理先顶到了上限），不要再展开长推理，直接产出第一块。"
)

# LLM: 「只思考被输出上限截断」（零可见正文、零工具调用，推理先顶到上限）的续跑指令：原来的"接着写"
#   会把模型引回继续展开推理；这里明确要求先用一个工具动作或简短答复把断点推过去，再继续剩余工作。
#   与正文截断共用同一个 [output-limit-resume] 续跑族与同一份有界预算；判断只看结构化事实。
# 常量用途: 只思考截断的续跑回灌给模型的宿主指令。
_THINKING_ONLY_TRUNCATION_RESUME = (
    "[output-limit-resume]\n"
    "上一条回复被供应商输出上限截断了，不能当作完成。上一轮没有产出可见正文或工具调用，是推理先顶到了上限。"
    "不要再展开长推理：先用一个工具动作或简短答复推进，再继续。"
    "不要道歉、不要复述已经写过的内容、不要总结；需要调用工具就直接调用。"
    "本条指令不指定任何具体工具，也不假定上一轮调用了哪个工具。"
)

# LLM: 2026-11-27 60 路压测：w23/w11 回合末尾连续 3 次只思考截断（每次约 50k token、25–32 分钟），最后仍以
#   MODEL_RESPONSE_TRUNCATED 收口。降档只管紧邻的下一次调用，第 3 次恢复用户档位后照样失控。背靠背第 2 次只思考
#   截断说明续跑提示和（可用时的）降档都没让模型产出任何正文或工具，再发一次只会再烧满一次输出上限。
#   只认结构化事实（长度三件套 + 零可见正文 + 零半截工具），不读思考内容；开关沿用 model_truncation_thinking_downgrade。
# 常量用途: 连续只思考截断达到这个次数就不再续跑，按既有截断终态收口。
_CONSECUTIVE_THINKING_ONLY_TRUNCATION_STOP_COUNT = 2

# LLM: 供应商超时续跑与输出截断续跑是两件事：前者针对「本轮模型调用被供应商超时打断、
#   门槛5 重试救回来了，但模型只回一句承诺就停」，且**本轮确实已执行过工具**（纯问答轮
#   被救回的那一枪就是终答，不得再追问一次把正文顶掉）；后者针对「最终答复被输出上限截断」。
#   各自独立计数，任何一方的预算都不能吃掉另一方；门槛5 的重试资格一行都不放宽——
#   这里只处理「重试已经结束之后」，而且只重发模型调用 + 一条宿主指令，绝不重放工具。
# 续跑那一枪(R1 残留边界)只作**探针**：它只回答「还有没有真实工具工作要继续」。
#   放行前把「被重试救回的那一枪」寄存在生成层(arm_provider_timeout_resume_probe, 连同它自己
#   的来源 turn_id/序号)；探针零工具调用 = 没有工具工作要继续 -> 走**无损交付**（见
#   _provider_timeout_probe_delivery）：两枪的合法正文按到达顺序合成同一次交付，任何一段都
#   不被丢弃、不被长度比较、不被语义判定；交付对象只从当前轮响应派生，所以
#   prompt/response/usage 三者的 request/turn 来源结构性同一。
#   探针带工具调用 = 真实工作继续 -> 走既有工具执行路径，登记被消费但不参与交付投影。
# 常量用途: 超时探针/续跑回灌给模型的宿主指令（至多一次）。
_PROVIDER_TIMEOUT_RESUME_COUNT = 1
# 交付段落事实（结构性编码，不是正文匹配）：一段正文的来源，以及阻止它进入终答正文的客观原因。
# 只有这两种原因会排除一段——两者都是该段自己的结构字段（供应商截断标志 / 空正文），
# 与另一段写了什么、写了多长完全无关；宿主不得再引入任何"哪一段更像终答"的判断。
_PRIOR_SEGMENT_ORIGIN = "provider_timeout_probe_prior"
_OUTPUT_LIMIT_SEGMENT_ORIGIN = "output_limit_resume_prefix"
_FINISHED_SEGMENT_ORIGIN = "answer_before_new_input"
_TERMINAL_SEGMENT_ORIGIN = "terminal_response"
_SEGMENT_TRUNCATED = "output_limit_truncated"
_SEGMENT_EMPTY_TEXT = "empty_text"
# 段间分隔符：会话运行时 用两个独立 assistant item 交付两段，本仓库的交付通道是单条正文，
# 因此用空行作为段落边界投影（只加边界，不改写任何一段的字符）。
_DELIVERY_SEGMENT_SEPARATOR = "\n\n"
_PROVIDER_TIMEOUT_RESUME = (
    "[provider-timeout-resume]\n"
    "上一条回复之前，本轮模型调用已经被供应商超时打断过一次并重试过。"
    "如果本轮工作还没做完，请直接从断点继续把剩余工作做完："
    "不要道歉、不要复述已经做过的步骤、不要承诺「我重新来」。"
    "需要调用工具就直接调用。本条指令不指定任何具体工具，"
    "也不假定上一轮调用了哪个工具；宿主没有重放任何已执行的工具。"
)

# LLM: repair counters 只记录真实协议修复次数，不再承载任何工作风格或检查点提醒状态。
# 函数用途: 增加一次内部工具标记修复计数，同时保留其他错误修复计数。
def _inc_protected_marker(counters: ToolLoopRepairCounters) -> ToolLoopRepairCounters:
    return fast_replace(counters, protected_marker_repairs=counters.protected_marker_repairs + 1)


# LLM: unresolved issue 只允许一次结构化重定向，计数必须与 protected marker 相互独立。
# 函数用途: 增加一次未解决运行错误的修复计数。
def _inc_unresolved_runtime_issue(counters: ToolLoopRepairCounters) -> ToolLoopRepairCounters:
    return fast_replace(counters, unresolved_runtime_issue_redirects=counters.unresolved_runtime_issue_redirects + 1)


def _inc_protocol(counters: ToolLoopRepairCounters) -> ToolLoopRepairCounters:
    updates = {"protocol_repairs": counters.protocol_repairs + 1}
    if hasattr(counters, "cumulative_turn_repairs"):
        updates["cumulative_turn_repairs"] = counters.cumulative_turn_repairs + 1
    return fast_replace(counters, **updates)


# LLM: 截断分块纠偏与协议修复分开计数：两者预算不能互相吞掉，也不能共用一个上限解释。
# 函数用途: 增加一次"截断长内容写"的分块纠偏计数。
def _inc_truncated_write(counters: ToolLoopRepairCounters) -> ToolLoopRepairCounters:
    updates = {"truncated_write_repairs": counters.truncated_write_repairs + 1}
    if hasattr(counters, "cumulative_turn_repairs"):
        updates["cumulative_turn_repairs"] = counters.cumulative_turn_repairs + 1
    return fast_replace(counters, **updates)


# LLM: 空正文 nudge 有界(默认 2 次连续无进展):工具执行后模型必须产出终态正文或继续调工具,
# 静默空收口只会让用户收不到回复。计数与协议修复相互独立；有真实进展时由
# _empty_text_budget_after_progress 恢复预算（连续无进展才守这个上限）。
# 函数用途: 增加一次"执行过工具但空正文"的修复计数。
def _inc_empty_text(counters: ToolLoopRepairCounters) -> ToolLoopRepairCounters:
    return fast_replace(counters, empty_text_repairs=counters.empty_text_repairs + 1)


# LLM: 空正文预算按真实进展恢复（长回合不再"前期偶发空几次、后期一空就死"）：
#   判据只用结构化事实——上次空正文 nudge 之后至少一次工具调用「本次实际执行成功、且不是重放」
#   （fresh_successful_tools 只在 result.ok 且 handler_executed 且 operation 非 replayed 时追加；
#   旧成功回执重放不算新完成的工作，review36 R36-1）。连续无进展的空正文仍守原硬上限，
#   不会变成死循环；不读正文或思考内容。
# 函数用途: 空正文裁决前，若有新进展则把空正文预算计 0 并前移进展标记。
def _empty_text_budget_after_progress(
    params: object, counters: ToolLoopRepairCounters
) -> ToolLoopRepairCounters:
    progressed = len(list(getattr(params, "fresh_successful_tools", None) or []))
    if progressed <= counters.empty_text_progress_marker:
        return counters
    return fast_replace(counters, empty_text_repairs=0, empty_text_progress_marker=progressed)


@dataclass(frozen=True)
class ToolLoopResponseDecisionRequest:
    __test__: ClassVar[bool] = False

    agent: object
    params: ToolLoopExecuteParams
    response: object
    counters: ToolLoopRepairCounters
    turn_id: str = ""


@fast_frozen
@dataclass(frozen=True, slots=True)
class ToolLoopResponseDecision:
    __test__: ClassVar[bool] = False

    action: str
    response: object
    calls: list[ToolCall]
    counters: ToolLoopRepairCounters


@fast_frozen
@dataclass(frozen=True, slots=True)
class UnresolvedRuntimeIssueDecision:
    __test__: ClassVar[bool] = False

    action: str
    response: object
    calls: list[ToolCall]
    counters: ToolLoopRepairCounters


@fast_frozen
@dataclass(frozen=True, slots=True)
class UnresolvedRuntimeIssueDecisionRequest:
    __test__: ClassVar[bool] = False

    agent: object
    params: object
    response: object
    counters: ToolLoopRepairCounters


@fast_frozen
@dataclass(frozen=True, slots=True)
class _NoToolCallsRequest:
    agent: object
    params: ToolLoopExecuteParams
    response: object
    counters: ToolLoopRepairCounters
    has_protected_marker: bool
    # 门槛5 探针的前导段落: 由入口 tool_loop_response_decision 在本次裁决里一次性取出
    # （生成层按「登记序号紧邻当前 model turn」判定），是「已产生但还没交付」的上一枪正文
    # 及其来源轮次（生成层 ProviderTimeoutProbeRollback: response + turn_id + sequence）；
    # 只有「本次响应零工具调用、且走到终答交付」这一支才会把它按顺序投影进交付正文。
    # 工具调用/协议修复/生命周期终态等分支只消费不使用，工具照既有路径执行。
    probe_rollback: object | None = None


# LLM: continue 不执行工具；先把本轮真实内容追加到唯一 IR，再由既有恢复提示引导下一轮。
#   普通break的有界合成候选交最外层收口确认，不在中间decision把它清掉或登记为成功。
# 函数用途: 作出本轮裁决并保留续跑上下文；工具轮及最终回复仍由各自原入口保存，避免重复。
def tool_loop_response_decision(
    request: ToolLoopResponseDecisionRequest,
) -> ToolLoopResponseDecision:
    # 门槛5 探针: 任何一次裁决都消费掉上一枪留下的前导段落登记——登记的生命周期恰好是
    # 「探针那一枪」这一个 model turn。这里不读 response.text 做任何判定。
    probe_rollback = _take_provider_timeout_probe_rollback(request.params)
    request = _with_thinking_only_streak_reset(request)
    decision = _decided_response(request, probe_rollback)
    if decision.action == "continue" and _native_tool_use_active(request.params):
        record_unexecuted_response_ir(
            request.params,
            response_text=str(getattr(request.response, "text", "") or ""),
            response_content_blocks=list(getattr(request.response, "assistant_content_blocks", None) or []),
        )
    if decision.action == "break" and not request.params.live_archive_state.get("_pending_assistant_delivery_segments"):
        _discard_output_limit_segments(request.params, decision.response)
    return _carry_provider_timeout_probe_segment(request.params, probe_rollback, decision)


# LLM: 裁决本体(与入口分开只为让"消费登记 -> 裁决 -> 未交付则续挂前导段落"这条生命周期
#   只有一个出口); 本函数不碰 live_archive_state 上的探针登记。
# 函数用途: 按工具调用/协议/终答三类结构事实给出本轮裁决；工具数投影读取同一解析结果，不影响执行。
def _decided_response(
    request: ToolLoopResponseDecisionRequest,
    probe_rollback: object | None,
) -> ToolLoopResponseDecision:
    has_protected_marker = contains_protected_tool_marker(request.response.text)
    if has_protected_marker:
        request.params.tool_context.append(
            protected_tool_marker_repair_context(native=_native_tool_use_active(request.params))
        )

    if not request.agent.config.enable_tools:
        from .background_public_receipt import explicit_public_receipt_active

        if not has_protected_marker and (explicit_public_receipt_active(request.params)
                                         or declared_deliverables(request.params, agent=request.agent)):
            return _no_tool_calls_decision(_NoToolCallsRequest(
                request.agent, request.params, request.response, request.counters, False, probe_rollback,
            ))
        final = _disabled_tools_response(request.response, has_protected_marker)
        if not has_protected_marker and not _is_runtime_status_response(final):
            record_undeclared_delivery(request.params)
            # 关掉工具的人也走同一个交付出口：后一句赶上时已经写完的前一段答复要一起发出去。
            final = _provider_timeout_probe_delivery(_NoToolCallsRequest(
                request.agent, request.params, request.response, request.counters, False, probe_rollback,
            ), final)
        return ToolLoopResponseDecision("break", final, [], request.counters)

    adapted = _tool_calls_from_response(request)
    from ...conversation.model_metrics import publish_model_metrics

    publish_model_metrics(request.agent, request.params, pending=False, tool_count=None if adapted.violations else len(adapted.calls))
    # R232: 未完成响应仍然整轮零执行，但被丢弃的工具名是供应商事实，先给有界恢复一次机会。
    # 没有它，截断的 write_file 只会退化成通用格式纠偏，现场问题回到"反复重生成又截断"的死循环。
    truncated_write = _truncated_tool_recovery_decision(
        request, _truncated_tool_names_from_response(request.response)
    )
    if truncated_write is not None:
        return truncated_write
    invalid_arguments = _invalid_tool_arguments_decision(request)
    if invalid_arguments is not None:
        return invalid_arguments
    # G5(2026-08-10 用户裁决):adapter 恒不返回 calls+violations 并存——任何
    # 协议错误(未闭合/截断/JSON 损坏/fence/超限)即「不完整响应」,整轮零执行
    # (calls==()),违规反馈走 _protocol_violation_decision;全好块才执行。
    if adapted.violations:
        return _protocol_violation_decision(request, adapted.violations)
    if adapted.calls:
        return _tool_calls_decision(request, list(adapted.calls))

    return _no_tool_calls_decision(
        _NoToolCallsRequest(
            request.agent,
            request.params,
            request.response,
            request.counters,
            has_protected_marker,
            probe_rollback,
        )
    )


# LLM: 「已产生但还没交付」的段落不允许被中间态吞掉: 本次裁决只是 continue(截断续跑/协议修复/
#   空正文 nudge/交付合同回灌等, 本轮还没交付任何东西)时, 按**原来源**把它重新挂到当前序号上,
#   交给下一次真正的交付; 这样"无损"不依赖于"下一次一定立刻收口"。
#   工具调用(run_tools)不续挂: 真实工作继续, 该段落已作为流式正文到达用户, 终答由后续轮给出
#   —— 这是既有契约, 与"两枪语义不串"一致。
#   不新增任何模型采样、不改任何修复计数、不改门槛5 的四个闸门。
# 函数用途: 裁决为 continue 时把前导段落按原来源重新登记, 其余情况原样返回裁决。
def _carry_provider_timeout_probe_segment(
    params: object,
    probe_rollback: object | None,
    decision: ToolLoopResponseDecision,
) -> ToolLoopResponseDecision:
    if probe_rollback is None or decision.action != "continue":
        return decision
    from ..tool_model_generation import arm_provider_timeout_resume_probe

    arm_provider_timeout_resume_probe(
        params,
        getattr(probe_rollback, "response", None),
        source=probe_rollback,
    )
    return decision


# LLM: 惰性导入(与 _provider_timeout_resume_decision 同一写法)避免模块级循环依赖；判定与
#   清除都在生成层(序号来源唯一)，裁决层只是消费者，不自己解析 live_archive_state 的字段。
#   返回的是「响应对象 + 它自己的来源轮次」的结构化记录——来源必须随段落一起流转，否则交付
#   账本会把上一枪的正文记到当前轮名下。
# 函数用途: 取出并清空「探针之前那一枪的响应对象与来源」，供终答交付按顺序合成。
def _take_provider_timeout_probe_rollback(params: object) -> object | None:
    from ..tool_model_generation import take_provider_timeout_resume_probe

    return take_provider_timeout_resume_probe(params)


# LLM: 判据沿用正式收口：宿主状态、截断、空正文、受保护标记、来源不符、工具调用或协议错误都不算写完。
#   文本工具协议没有助手轮历史，仍按原样整稿重写。只读，不登记、不改计数。
#   后台回合按约定只交一个完整 JSON，公开内容在字段里：那一稿不能当正文拼接，由模型连同后一句重新写成一个。
# 函数用途: 判断后到消息赶上的这一稿是不是可以直接发给用户的完整答复。
def answer_is_finished(request: ToolLoopResponseDecisionRequest) -> bool:
    from ..model.response_provenance import response_provenance_error
    from .background_public_receipt import explicit_public_receipt_active

    response = request.response
    if not _native_tool_use_active(request.params) or _is_runtime_status_response(response) or response.truncated:
        return False
    if explicit_public_receipt_active(request.params):
        return False
    if not response.text.strip() or contains_protected_tool_marker(response.text):
        return False
    if response_provenance_error(request.params, response):
        return False
    adapted = _tool_calls_from_response(request)
    return not adapted.calls and not adapted.violations


def _tool_calls_from_response(
    request: ToolLoopResponseDecisionRequest,
) -> ProviderToolCallResult:
    """Adapt only the protocol fixed before this run; prose never gains authority."""

    params = request.params
    run_id = str(params.run_id or "").strip()
    turn_id = str(request.turn_id or "").strip() or f"{run_id}:model-turn"
    return canonical_tool_calls_from_response(
        ProviderToolCallRequest(
            response=request.response,
            protocol=params.tool_protocol_snapshot,
            runtime_snapshot=params.tool_runtime_snapshot,
            turn_id=turn_id,
            attempt_id=str(params.attempt_id or params.request_id or run_id or "attempt"),
            required_actions=tuple(
                getattr(
                    getattr(params, "effective_contract_snapshot", None), "required_actions", ()
                )
                or ()
            ),
            tool_choice=_current_model_turn_tool_choice(params),
        )
    )


def _current_model_turn_tool_choice(params: object) -> ToolChoice | None:
    state = getattr(params, "live_archive_state", None)
    candidate = state.get("_current_model_turn_tool_choice") if isinstance(state, dict) else None
    return candidate if isinstance(candidate, ToolChoice) else None


def _native_tool_use_active(params: object) -> bool:
    from ..native_tool_protocol import native_tool_use_active

    return native_tool_use_active(params)


def _protocol_violation_decision(
    request: ToolLoopResponseDecisionRequest,
    violations: tuple[ToolProtocolViolation, ...],
) -> ToolLoopResponseDecision:
    model_output = str(getattr(request.response, "text", "") or "")
    _LOGGER.warning(
        "protocol violation: turn=%s violations=%s model_output_head=%r",
        str(request.turn_id or ""),
        [item.to_dict() for item in violations],
        model_output[:400],
    )
    payload = [item.to_dict() for item in violations]
    state = getattr(request.params, "live_archive_state", None)
    if isinstance(state, dict):
        trace = state.setdefault("protocol_violation_trace", [])
        if isinstance(trace, list):
            trace.append(
                {
                    "turn_id": str(request.turn_id or ""),
                    "violations": payload,
                }
            )
    # 2026-08-14 双CLI复刻(bs4 run-r2): 协议违规只进内存 trace + warning 日志
    # (CLI 路径 warning 不进输出文件), 磁盘上无结构化记录——审计断链。此处把
    # provider 原始响应头/解析阶段/repair 计数/模型/协议/副作用事实落 runtime_events,
    # 与 append-only 权威事件同库 (A.3/A.8: 每事件追到具体 attempt)。fail-silent,
    # 审计附加保证绝不反噬执行路径。
    _persist_protocol_violation_event(request, payload, model_output)
    unavailable = _unavailable_tool_guidance(request.params, violations)
    # 修复轮的结构化回执已带改名指引，耗尽预算后的终态也要保留它。
    redirects = list(dict.fromkeys(row["detail"] for row in payload
                                  if row.get("reported_error_code") == "TOOL_RETIRED_REDIRECT"))[:3]
    format_hint = not (unavailable or redirects) or any(str(item.code or "") != "TOOL_UNAVAILABLE" for item in violations)
    request.params.tool_context.append(
        "[tool-protocol-violation]\n"
        + hot_json.dumps(payload, ensure_ascii=False, sort_keys=True)
        + "\n"
        + ("上一轮没有形成可执行工具调用（工具协议格式无效；文本 [TOOL_CALL] 块已随"
           "EXEC-31b 移除，只接受结构化工具调用 tool_use）。请改用结构化工具调用"
           "（tool_use）重新发起，使用 Tool Catalog 里该工具自己的参数名，参数直接平铺；"
           "不要用 args/arguments/param_name 包裹参数，不要写 => 或 <invoke> 风格，"
           "不要把工具调用写进正文、代码块或解释文字。" if format_hint else "上一轮没有执行任何工具。")
        + unavailable
    )
    max_repairs = max(1, int(getattr(request.params, "max_protocol_repairs", 2) or 2))
    if exhausted := _cumulative_repair_limit(
        request.response,
        request.counters,
        runtime_status="unfinished",
        agent=request.agent,
    ):
        return exhausted
    if request.counters.protocol_repairs < max_repairs:
        return ToolLoopResponseDecision(
            "continue",
            None,
            [],
            _inc_protocol(request.counters),
        )
    has_blocking_violation = any(
        str(getattr(v, "code", "") or "").strip().upper() in _BLOCKING_PROTOCOL_VIOLATION_CODES
        for v in violations
    )
    if violations and not has_blocking_violation:
        # 无论 text 还是 native 协议，纯格式/未闭合流边界错误均归为可续跑 unfinished，避免长任务被意外终止。
        is_unclosed = all(
            str(v.code or "").strip().upper() == "TOOL_CALL_UNCLOSED"
            or (
                str(v.code or "").strip().upper() == "PROTOCOL_VIOLATION"
                and str(getattr(v, "source_protocol", "") or "") in {"text", ""}
            )
            for v in violations
        )
        return ToolLoopResponseDecision(
            "break",
            ModelResponse(
                text=(
                    "本轮工具协议连续不符合运行约定(未闭合或格式异常)，系统没有执行"
                    "任何正文或伪工具块。请改用结构化工具调用(tool_use)重新发起请求。"
                ),
                backend=str(getattr(request.response, "backend", "") or ""),
                runtime_status="unfinished",
                runtime_reason="TOOL_CALL_UNCLOSED" if is_unclosed else "PROTOCOL_VIOLATION",
                runtime_source="tool_protocol_adapter",
            ),
            [],
            request.counters,
        )
    return ToolLoopResponseDecision(
        "break",
        ModelResponse(
            text=(
                "本轮工具协议连续不符合运行约定，系统没有执行任何正文或伪工具块。"
                + ("请重新发起请求，或改用当前模型真实支持的工具协议。" if format_hint else "")
                + unavailable
                + "".join(redirects)
            ),
            backend=str(getattr(request.response, "backend", "") or ""),
            runtime_status="blocked",
            runtime_reason="PROTOCOL_VIOLATION",
            runtime_source="tool_protocol_adapter",
        ),
        [],
        request.counters,
    )


# LLM: TOOL_UNAVAILABLE 是“名字不在本轮快照”的授权事实，不是格式错误。只点名模型自己用过的名字
#   （adapter 已截到 160 字符，这里再去重、JSON 转义并最多取 3 个），出路只列本轮快照真有的入口，
#   不枚举、不泄露快照外工具；修复预算与 blocked/PROTOCOL_VIOLATION 收口保持不变。
# 函数用途: 生成纠偏提示与最终阻塞回执共用的“工具不在快照”说明；没有该类违规时返回空串。
def _unavailable_tool_guidance(params: object, violations: tuple[ToolProtocolViolation, ...]) -> str:
    names: list[str] = []
    for item in violations:
        if str(item.code or "") != "TOOL_UNAVAILABLE" or item.reported_error_code == "TOOL_RETIRED_REDIRECT":
            continue
        label = hot_json.dumps(str(getattr(item, "evidence_preview", "") or "").strip(), ensure_ascii=False)
        if label not in names:
            names.append(label)
    if not names:
        return ""
    lookup = getattr(getattr(params, "tool_runtime_snapshot", None), "runtime", None)
    routes = ["改用本次请求工具列表里已有的工具"]
    if callable(lookup) and lookup("capability_request") is not None:
        routes.append("调用 capability_request 向父级申请所缺能力")
    routes.append("不调用工具，直接回复或报告当前结果和缺口")
    return (
        f"调用的工具 {'、'.join(names[:3])} 不在本轮运行的工具快照里，这不是格式问题，换写法重试也不会执行。"
        f"下一步只能：{'；或'.join(routes)}。"
    )


# LLM: 协议失败审计必须同时携带不可变工具快照身份与有界工具名集合；只做附加落账，任何异常都不得反噬主链。
# 函数用途: 保存模型原始违规、修复次数和本轮真实工具表，便于区分模型越界与底座能力装配错误。
def _persist_protocol_violation_event(
    request: ToolLoopResponseDecisionRequest,
    violations: list[dict[str, str]],
    model_output: str,
) -> None:
    """协议违规落 runtime_events 权威账本（fail-silent，审计附加保证）。

    2026-08-14 双CLI复刻(bs4 run-r2): 协议违规只进内存 trace + warning 日志
    (CLI 路径 warning 不进输出文件), 磁盘上无结构化记录——provider 原始响应、
    解析阶段、repair 次数、终态全部不可审计。此处落 append-only 事件:
    - provider 原始响应头(前 500 字, 含模型实际输出的工具协议风格, 如 XML
      <tool_calls> vs [TOOL_CALL], 不截断关键证据);
    - 结构化 violations(code/detail/source_protocol/evidence_preview);
    - 解析阶段(text/native adapter)、模型、协议、repair 计数、是否将 break；
    - 本轮冻结工具快照的 hash、allowed/available 名称，区分模型越界与能力装配漂移。
    """
    try:
        params = request.params
        # R1 接线模式: agent.subagents.runtime_db 是 owner 权威库
        # (_tool_loop_service.py:652 同款); LOCAL_UNMANAGED 无权威库 → noop
        subagents = getattr(request, "agent", None)
        subagents = getattr(subagents, "subagents", None)
        repo = getattr(subagents, "runtime_db", None)
        if repo is None or not callable(getattr(repo, "append_event", None)):
            return
        run_id = str(getattr(params, "run_id", "") or "")
        attempt_id = str(getattr(params, "attempt_id", "") or "")
        if not run_id or not attempt_id:
            return
        row = repo.agent_run_for_run_id(run_id)
        if row is None:
            return
        max_repairs = max(1, int(getattr(params, "max_protocol_repairs", 2) or 2))
        will_break = request.counters.protocol_repairs >= max_repairs
        protocol = getattr(request, "protocol", None)
        protocol_snapshot = getattr(protocol, "runtime_snapshot", None)
        if protocol_snapshot is None:
            protocol_snapshot = getattr(request, "protocol_snapshot", None)
        source_protocol = str(
            getattr(protocol_snapshot, "source_protocol", "") or ""
        )
        capability = getattr(protocol_snapshot, "capability", None)
        tool_runtime_snapshot = getattr(params, "tool_runtime_snapshot", None)
        repo.append_event(
            event_type="protocol_violation",
            attempt_id=attempt_id,
            agent_run_id=str(row["agent_run_id"]),
            task_run_id=str(row["task_run_id"] or ""),
            payload={
                "turn_id": str(request.turn_id or ""),
                "violations": violations,
                "model_output_head": model_output[:500],
                "source_protocol": source_protocol,
                "model": str(getattr(capability, "model", "") or "")
                if capability is not None
                else "",
                "provider": str(getattr(capability, "provider", "") or "")
                if capability is not None
                else "",
                "tool_runtime_snapshot_hash": str(
                    getattr(tool_runtime_snapshot, "snapshot_hash", "") or ""
                ),
                "allowed_tools": sorted(
                    str(item)
                    for item in tuple(
                        getattr(tool_runtime_snapshot, "allowed_tools", ()) or ()
                    )
                    if str(item).strip()
                ),
                "available_tools": sorted(
                    str(item)
                    for item in tuple(
                        getattr(tool_runtime_snapshot, "available_tool_names", ()) or ()
                    )
                    if str(item).strip()
                ),
                "protocol_repairs": request.counters.protocol_repairs,
                "will_break": will_break,
                "stage": "tool_protocol_adapter",
            },
        )
    except Exception:  # noqa: BLE001 审计落账失败绝不反噬执行路径
        pass


def contains_protected_tool_marker(text: str) -> bool:
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in _PROTECTED_TOOL_MARKERS)


def sanitize_protected_tool_marker_response(
    response: ModelResponse, *, native: bool = False
) -> ModelResponse:
    if not contains_protected_tool_marker(response.text):
        return response
    # native 下系统执行的是结构化 tool_use，不是文本 [TOOL_CALL] 块；说成「只执行真实
    # [TOOL_CALL] 块」会把 native 模型往回引到已废弃的文本协议（弱模型有训练惯性）。
    execution_note = (
        "系统只会执行结构化工具调用（tool_use）。"
        if native
        else "系统只会执行真实 [TOOL_CALL] 块。"
    )
    return ModelResponse(
        text=(
            "[assistant-response-omitted]\n"
            "模型回复包含系统内部的 tool-record/tool-output-record 标记，"
            f"该回复正文不进入后续 live prompt；{execution_note}"
        ),
        backend=response.backend,
    )


def protected_tool_marker_repair_context(*, native: bool = False) -> str:
    # native 下纠偏措辞要指向结构化工具调用，不能教模型再写文本 [TOOL_CALL]（治根护栏：
    # 原生协议禁止退回文本协议，纠错提示更不能反向把它带回去）。
    reissue = (
        "请改用结构化工具调用（tool_use）请求工具，或只基于已经存在的真实工具回执总结。"
        if native
        else "请改用真实 `[TOOL_CALL]...[/TOOL_CALL]` 请求工具，或只基于已经存在的真实工具回执总结。"
    )
    return (
        "[tool-system]\n"
        "上一轮模型回复包含系统内部的 `[tool-record]` / `[tool-output-record]` 标记。"
        "这些标记只能由工具循环在真实工具执行后写入，模型不能自行书写、复制或假装工具成功。"
        f"{reissue}"
    )


def protected_tool_marker_block_response(backend: str) -> ModelResponse:
    return ModelResponse(
        text=(
            "系统已阻止本轮结果：模型输出了系统内部的工具记录标记，"
            "但没有提供可执行的真实工具调用或可信的真实工具回执。"
            "当前不能把这次回复视为完成；请重新发起真实工具调用，"
            "或读取现有 task/subagent 状态后再汇报。"
        ),
        backend=backend,
        runtime_status="blocked",
        runtime_reason="PROTECTED_TOOL_MARKER",
    )


def _disabled_tools_response(response, has_protected_marker: bool):
    if not has_protected_marker:
        return response
    return protected_tool_marker_block_response(response.backend)


# LLM: 有工具调用时只处理协议截断、长内容恢复和内部标记清理；不得按读取轮数注入额外工作。
# 函数用途: 决定本轮真实工具调用是执行、纠偏后重试，还是因客观错误停止。
# 连续这么多次都给不出合法工具参数，就按原错误结束本轮（成功执行一轮工具后重新计数）。
_INVALID_ARGUMENT_REPAIR_COUNT = 3
# 回灌给模型的宿主纠正：只带结构化工具名，不复述模型正文或残缺参数。
_INVALID_ARGUMENTS_REPAIR = (
    "[tool-arguments-invalid]\n"
    "上一条回复里的工具调用{names}参数不是完整、合法的 JSON 对象，宿主没有执行其中任何一个调用。"
    "请重新发出需要的工具调用：参数必须是完整的 JSON 对象，字段名用 Tool Catalog 里该工具自己的参数名；"
    "内容很长时（例如写大文件）请拆成几次调用分块完成。不要道歉、不要复述。"
)


# LLM: 后端已把参数不是合法 JSON 对象的整组工具调用隔离为零执行（runtime_status=error、runtime_reason=
#   MODEL_TOOL_ARGUMENTS_INVALID、runtime_source=model_provider）。参照 Codex（解析失败回给模型而不是结束本轮）：
#   连续未满 _INVALID_ARGUMENT_REPAIR_COUNT 次时回灌一条宿主纠正并续跑同一轮，零执行、不修复或执行残缺参数、不读正文；
#   形成可执行调用后计数清零（见 _tool_calls_decision）。达到上限返回 None，沿原无工具分支按原错误结束本轮。
#   断流、过滤等其它 MODEL_* 错误不在此列。改动同步 test_native_truncated_write_recovery 与 MODEL_TERMINAL_DIAGNOSTICS.md。
# 函数用途: 模型偶发给出坏工具参数时让它改了重发，而不是让长任务整轮失败。
def _invalid_tool_arguments_decision(
    request: ToolLoopResponseDecisionRequest,
) -> ToolLoopResponseDecision | None:
    response = request.response
    if not _is_invalid_tool_arguments(response):
        return None
    config = getattr(request.agent, "config", None)
    limit = _configured_decision_int(
        getattr(config, "tool_loop_invalid_argument_repair_limit", _INVALID_ARGUMENT_REPAIR_COUNT)
        if config is not None else _INVALID_ARGUMENT_REPAIR_COUNT,
        _INVALID_ARGUMENT_REPAIR_COUNT,
    )
    if request.counters.invalid_arguments_repairs >= limit:
        if list(getattr(request.params, "executed_tools", None) or ()):
            return ToolLoopResponseDecision(
                "break",
                ModelResponse(
                    text=(
                        "本轮工具参数多次未形成合法 JSON 对象，系统保留已完成工具进度；"
                        "发送「继续」或自动续跑即可接着处理。"
                    ),
                    backend=str(getattr(response, "backend", "") or "tool_loop"),
                    runtime_status="unfinished",
                    runtime_reason="MODEL_TOOL_ARGUMENTS_INVALID",
                    runtime_source="tool_loop",
                ),
                [],
                request.counters,
            )
        return None
    names = _truncated_tool_names_from_response(response)
    shown = "（" + "、".join(names) + "）" if names else ""
    request.params.tool_context.append(_INVALID_ARGUMENTS_REPAIR.format(names=shown))
    _persist_protocol_violation_event(
        request, [{"code": "MODEL_TOOL_ARGUMENTS_INVALID", "detail": ",".join(names), "source_protocol": "native"}],
        str(getattr(response, "text", "") or ""),
    )
    counters = fast_replace(request.counters, invalid_arguments_repairs=request.counters.invalid_arguments_repairs + 1)
    return ToolLoopResponseDecision("continue", None, [], counters)


# 函数用途: 判断一次响应是否是后端归一的“工具参数无效、整组零执行”终态。
def _is_invalid_tool_arguments(response: object) -> bool:
    return (
        getattr(response, "runtime_status", "") == "error"
        and getattr(response, "runtime_reason", "") == "MODEL_TOOL_ARGUMENTS_INVALID"
        and getattr(response, "runtime_source", "") == "model_provider"
        and not (getattr(response, "tool_use_blocks", None) or [])
    )


def _tool_calls_decision(
    request: ToolLoopResponseDecisionRequest,
    calls: list[ToolCall],
) -> ToolLoopResponseDecision:
    native_truncated_write = _native_truncated_write_decision(request, calls)
    if native_truncated_write is not None:
        return native_truncated_write
    clean_response = sanitize_protected_tool_marker_response(
        request.response, native=_native_tool_use_active(request.params)
    )
    # 形成了可执行调用：连续“参数无效”计数清零，下一次坏参数重新获得纠正机会。
    counters = fast_replace(request.counters, invalid_arguments_repairs=0)
    return ToolLoopResponseDecision("run_tools", clean_response, calls, counters)


# 同一工具循环累计收到第 3 次已确认的长度截断写响应时停止，最多给 2 次分块纠偏。
# 坏 JSON、断流或过滤不是长度证据，不能消耗此预算或被改写为长度错误。
_NATIVE_TRUNCATED_WRITE_LOOP_COUNT = 3
# 长内容工具：被截断后需要"分块写"这类有界恢复，而不是通用格式纠偏。
_TRUNCATED_LONG_CONTENT_TOOLS = frozenset({"write_file", "apply_patch"})


# LLM: 未完成响应整轮零执行；恢复只消费 backend 已归一的长度终态与真实工具名，不执行探针。
# 函数用途: 把已确认的长度截断接回有界写恢复，其它 typed 错误沿原终止路径返回。
def _truncated_tool_recovery_decision(
    request: ToolLoopResponseDecisionRequest,
    names: list[str],
) -> ToolLoopResponseDecision | None:
    if not _native_tool_use_active(request.params):
        return None
    if not _is_provider_length_truncated(request.response):
        return None
    if not any(name in _TRUNCATED_LONG_CONTENT_TOOLS for name in names):
        return None
    return _native_truncated_write_decision(request, _truncated_probe_calls(request, names))


# LLM: response_completion 是 provider 原因的唯一归一层；不能将裸 truncated、正文或猜测 cap 当作长度事实。
# 函数用途: 校验写恢复需要的既有 typed 终态，不重新解释各 provider 的 stop_reason 别名。
def _is_provider_length_truncated(response: object) -> bool:
    return (
        getattr(response, "truncated", False) is True
        and getattr(response, "runtime_status", "") == "unfinished"
        and getattr(response, "runtime_reason", "") == "MODEL_RESPONSE_TRUNCATED"
        and getattr(response, "runtime_source", "") == "model_provider"
    )


def _is_length_truncated_response(response: object) -> bool:
    if _is_provider_length_truncated(response):
        return True
    runtime_status = str(getattr(response, "runtime_status", "") or "").strip().lower()
    runtime_reason = str(getattr(response, "runtime_reason", "") or "").strip().upper()
    if runtime_status and runtime_status not in {"ok", "unfinished"}:
        return False
    if runtime_reason and runtime_reason != "MODEL_RESPONSE_TRUNCATED":
        return False
    if bool(getattr(response, "truncated", False)):
        return True
    stop_reason = str(
        getattr(response, "stop_reason", "") or getattr(response, "finish_reason", "") or ""
    ).strip().lower()
    return stop_reason in {"length", "max_tokens", "max_output_tokens"}


def _truncated_tool_names_from_response(response: object) -> list[str]:
    raw = getattr(response, "truncated_tool_names", None) or ()
    if not isinstance(raw, (list, tuple)):
        return []
    names: list[str] = []
    for item in raw:
        name = str(item or "").strip()
        if name and name not in names:
            names.append(name)
    return names


def _truncated_probe_calls(
    request: ToolLoopResponseDecisionRequest,
    names: list[str],
) -> list[ToolCall]:
    """只为给恢复上下文提供真实工具名，不是可执行调用：不进入执行列表，参数只带截断标记。

    身份字段沿用本轮 run/turn/attempt，便于审计把恢复指令追到具体尝试；
    参数门、授权与执行路径都不会看到这些对象（本轮整轮零执行）。
    """
    params = request.params
    snapshot = getattr(params, "tool_runtime_snapshot", None)
    run_id = str(getattr(params, "run_id", "") or "") or "truncated-probe"
    turn_id = str(getattr(request, "turn_id", "") or "") or f"{run_id}:truncated-probe"
    attempt_id = str(getattr(params, "attempt_id", "") or getattr(params, "request_id", "") or "") or run_id
    probes: list[ToolCall] = []
    for index, name in enumerate(names, start=1):
        if name not in _TRUNCATED_LONG_CONTENT_TOOLS:
            continue
        # schema_hash 必须取本轮运行快照的真实值：它只是身份字段，不代表该调用被授权执行。
        runtime = snapshot.runtime(name) if snapshot is not None and hasattr(snapshot, "runtime") else None
        schema_hash = str(getattr(getattr(runtime, "model_spec", None), "schema_hash", "") or "")
        if not schema_hash.startswith("sha256:"):
            continue
        probes.append(
            ToolCall(
                call_id=f"truncated-probe-{index}",
                tool_name=name,
                arguments={"truncated": True},
                source_protocol="native",
                schema_hash=schema_hash,
                run_id=run_id,
                turn_id=turn_id,
                attempt_id=attempt_id,
            )
        )
    return probes


def _cumulative_repair_limit(
    response: object,
    counters: ToolLoopRepairCounters,
    *,
    runtime_status: str = "unfinished",
    agent: object | None = None,
) -> ToolLoopResponseDecision | None:
    config = getattr(agent, "config", None)
    limit = _configured_decision_int(
        getattr(config, "tool_loop_cumulative_repair_limit", _MAX_CUMULATIVE_TURN_REPAIR_COUNT)
        if config is not None else _MAX_CUMULATIVE_TURN_REPAIR_COUNT,
        _MAX_CUMULATIVE_TURN_REPAIR_COUNT,
    )
    if limit <= 0:
        return None
    exhausted = getattr(counters, "cumulative_turn_repairs", 0) >= limit
    if not exhausted:
        return None
    text = str(getattr(response, "text", "") or "").strip()
    return ToolLoopResponseDecision(
        "break",
        ModelResponse(
            text=text or "本轮连续纠偏达到单回合上限，已完成工作与记录均已保留；发送「继续」即可接着推进。",
            backend=str(getattr(response, "backend", "") or "tool_loop"),
            runtime_status=runtime_status,
            runtime_reason="cumulative_turn_repairs_exceeded",
            runtime_source="tool_loop",
        ),
        [],
        counters,
    )


# LLM: native 写恢复只接受 backend 长度终态；探针永不执行，最多追加两次恢复上下文，不改变任务状态。
# 函数用途: 按本工具循环累计预算决定分块纠偏或停止，保留正常调用、text 协议和非长度错误原路径。
def _native_truncated_write_decision(
    request: ToolLoopResponseDecisionRequest,
    calls: list[ToolCall],
) -> ToolLoopResponseDecision | None:
    if not _native_tool_use_active(request.params):
        return None
    if not _is_provider_length_truncated(request.response):
        return None
    if not _has_truncated_empty_write(calls):
        return None
    if exhausted := _cumulative_repair_limit(
        request.response,
        request.counters,
        runtime_status="unfinished",
        agent=request.agent,
    ):
        return exhausted
    # 未完成响应整轮零执行，不会生成工具失败记录；预算只按本工具循环已追加的纠偏次数累计。
    attempts = int(request.counters.truncated_write_repairs) + 1
    if attempts >= _NATIVE_TRUNCATED_WRITE_LOOP_COUNT:
        return ToolLoopResponseDecision(
            "break",
            _native_truncated_write_loop_break_response(request.response, attempts),
            [],
            request.counters,
        )
    request.params.tool_context.append(_native_truncated_write_recovery_context(calls))
    return ToolLoopResponseDecision("continue", None, [], _inc_truncated_write(request.counters))


def _has_truncated_empty_write(calls: list[ToolCall]) -> bool:
    for call in calls:
        if _call_tool(call) != "write_file":
            continue
        has_path = bool(str(call.arguments.get("path") or "").strip())
        has_content = (
            call.arguments.get("content") is not None
            or call.arguments.get("data_base64") is not None
        )
        if not has_path or not has_content:
            return True
    return False


# LLM: 仅为已确认的长度截断追加分块软指导；本轮工具零执行，不能声称存在真实空参工具回执。
# 函数用途: 复用既有长内容恢复指引，不猜输出 cap、不执行工具或写任务账。
def _native_truncated_write_recovery_context(calls: list[ToolCall]) -> str:
    payload = next(
        (_tool_call_payload(call) for call in calls if _call_tool(call) == "write_file"),
        {"tool": "write_file"},
    )
    base = long_content_recovery_context(
        LongContentRecoveryRequest(
            payload=payload,
            result_tool="write_file",
            result_ok=False,
            output="",
            result_error_code="TOOL_PARAMETER_REQUIRED",
            truncated=True,
        )
    )
    header = (
        "[tool-system]\n"
        "供应商已确认上一轮 write_file 响应因达到输出长度上限而截断，本轮工具调用均未执行。"
        "请把待写正文拆成更小的块分多次写入，"
        '第一块用 mode="overwrite" 重写目标文件，后续块用 mode="append"。'
    )
    return f"{header}\n{base}" if base else header


# LLM: guard 只标记宿主恢复预算用尽，必须保留原 provider stop_reason、turn_end_reason、用量和未完成事实。
# 函数用途: 在原响应上投影循环停止说明，不丢失长度原因、不制造同一目标连续失败或任务完成事实。
def _native_truncated_write_loop_break_response(response: ModelResponse, attempts: int) -> ModelResponse:
    return fast_replace(
        response,
        text=(
            f"系统已停止本次写入循环：本工具循环累计收到 {attempts} 次达到供应商输出长度上限的 "
            f"write_file 响应，已用完 {attempts - 1} 次分块纠偏预算。\n"
            "后续续写请用显著更小的分块"
            "（每块正文更短，第一块 overwrite、后续 append），或先 task_progress 记录已写进度再续写。"
        ),
        runtime_status="unfinished",
        runtime_reason="NATIVE_TRUNCATED_WRITE_LOOP",
        runtime_source="tool_loop",
    )


def _call_tool(call: ToolCall) -> str:
    return call.tool_name


def _tool_call_payload(call: ToolCall) -> dict[str, object]:
    return {"tool": call.tool_name, "call_id": call.call_id, **call.arguments}


# LLM: 「只思考截断」的结构化判据：provider 长度三件套由调用方先验，这里看零可见正文；
#   零工具调用由本裁决路径保证，但供应商已输出半截工具（后端保留 truncated_tool_names）时
#   不算"只思考"——"未执行工具"不等于"模型没输出工具"。不解析思考内容、不看模型自述。
# 函数用途: 判断一次长度截断响应是不是"只有思考、没有可见正文也没有已输出的工具"。
def _is_thinking_only_truncation(response: object) -> bool:
    if getattr(response, "truncated_tool_names", None):
        return False
    return not str(getattr(response, "text", "") or "").strip()


# LLM: 开关是用户可见配置（默认开）；读不到配置时按开（与 AgentConfig 默认值一致），
#   关 = 完全按原提示与原档位续跑（连提示都不变），保证"行为和现在完全一样"。
# 函数用途: 读取「只思考截断续跑降档」开关。
def _thinking_downgrade_enabled(agent: object) -> bool:
    return bool(
        getattr(getattr(agent, "config", None), "model_truncation_thinking_downgrade", True)
    )


# LLM: trace 只写结构化字段（原档位/新档位/结果），不读正文、不写模型可见上下文；容器不可用时静默跳过。
# 函数用途: 往运行诊断 trace 追加一条降档决策记录。
def _record_thinking_downgrade(params: object, *, from_level: str, to_level: str, outcome: str) -> None:
    state = getattr(params, "live_archive_state", None)
    if not isinstance(state, dict):
        return
    trace = state.setdefault("truncation_thinking_downgrade_trace", [])
    if isinstance(trace, list):
        trace.append({"from_level": from_level, "to_level": to_level, "outcome": outcome})


# 函数用途: 判断一次响应是不是"供应商长度截断 + 只思考"（连续失控计数只认这一种）。
def _is_thinking_only_length_truncation(response: object) -> bool:
    return _is_provider_length_truncated(response) and _is_thinking_only_truncation(response)


# LLM: 连续计数只认背靠背：本次响应不是只思考的长度截断（有正文、有工具、正常结束或其它错误）就清零，
#   所以中间隔着真实工具轮或正常答复的两次只思考截断各自照常续跑，不会提前收口。只改这一个计数。
# 函数用途: 本次响应打断了连续只思考截断时把计数清零，其余计数原样保留。
def _with_thinking_only_streak_reset(request: ToolLoopResponseDecisionRequest) -> ToolLoopResponseDecisionRequest:
    counters = request.counters
    if not getattr(counters, "thinking_only_truncation_streak", 0) or _is_thinking_only_length_truncation(request.response):
        return request
    return fast_replace(request, counters=fast_replace(counters, thinking_only_truncation_streak=0))


# LLM: 收口复用预算耗尽的同一终态（unfinished / MODEL_RESPONSE_TRUNCATED / tool_loop），网关提示、技术续跑与
#   turn_end 合同都不变；这里只写一条独立的结构化诊断（不混进降档 trace，那里只记降档决策），让运行诊断能区分
#   "连续失控提前收口"和"续跑预算用完"。容器不可用时静默跳过。
# 函数用途: 记录一次"连续只思考截断、停止续跑"的诊断事实。
def _record_consecutive_thinking_only_stop(request: _NoToolCallsRequest, streak: int) -> None:
    from ...settings.reasoning_effort import run_reasoning_level

    state = getattr(request.params, "live_archive_state", None)
    if isinstance(state, dict):
        state["consecutive_thinking_only_truncation_stop"] = {
            "streak": streak, "reasoning_level": run_reasoning_level(request.agent, request.params),
            "truncated_output_repairs": int(getattr(request.counters, "truncated_output_repairs", 0) or 0),
        }


# LLM: 降档比较的输出上限必须与真实出站载荷同源：真实后端把工厂算好的上限（按窗口裁剪、
#   0 取默认值，见 backends/factory.py 的 effective_max_output_tokens）冻结在实例上，
#   Anthropic 组包读的就是 backend.max_tokens；决策层不能再用配置原始 max_tokens 重算，
#   否则窗口小于 4×上限时会高估、配置为 0 时会把上限当成 0 而误判"无变化"。伪后端缺该
#   字段时回落同一个工厂函数，不另写换算；只读、不发网络。
# 函数用途: 返回降档比较用的有效输出上限（优先真实后端冻结值，缺失时按工厂同款规则）。
def _effective_output_cap(agent: object, *, token_budget=None) -> int:
    if token_budget is not None:
        return token_budget.output_tokens
    cap = getattr(getattr(agent, "backend", None), "max_tokens", None)
    if type(cap) is int and cap > 0:
        return cap
    from ...settings.defaults import effective_max_output_tokens

    return int(effective_max_output_tokens(getattr(agent, "config", None)))


# LLM: 降档必须以有效出站参数变化为准：按协议、模型档位声明与真实出站输出上限算出前后字段，
#   相同就不算成功降档（调用方记 no_effective_change 并照常续跑，不消耗唯一一次机会）。上限取
#   后端冻结值（见 _effective_output_cap），不在决策层重算配置值。协议未知（伪 agent/旧后端）
#   时按旧行为处理；判定只读结构化配置，不发网络。
# 函数用途: 判断从当前档位降到目标档位是否会改变真实出站思考控制字段。
def _effective_wire_change(agent: object, control: str, current: str, target: str, *, token_budget=None) -> bool:
    from ...backends.reasoning_control import (
        ReasoningPayloadLimits,
        effective_reasoning_wire_fields,
        protocol_for_backend,
    )

    config = getattr(agent, "config", None)
    backend = getattr(agent, "backend", None)
    protocol = protocol_for_backend(getattr(config, "model_backend", ""))
    if not protocol:
        return True
    limits = ReasoningPayloadLimits(
        max_tokens=_effective_output_cap(agent, token_budget=token_budget),
        levels=tuple(getattr(backend, "reasoning_levels", ()) or ()),
    )
    before = effective_reasoning_wire_fields(control, current, protocol, limits)
    after = effective_reasoning_wire_fields(control, target, protocol, limits)
    return before != after


# LLM: 降档决策只写结构化事实：counters 记实际降档次数（至多 1 次），live_archive_state 记每次决策的
#   trace（原档位/新档位/结果），供运行诊断读取；供应商不支持强度参数记 unsupported、没有更低档位
#   记 already_lowest、本轮已降过记 already_downgraded、降档不改变有效出站参数记
#   no_effective_change，都照常续跑。永不抛异常、永不阻断续跑：读不到档位或写不进覆盖时按未降档处理。
# 函数用途: 为「只思考截断续跑」的紧邻下一次调用尝试降一档，返回更新后的修复计数。
def _downgrade_next_call_reasoning(request: _NoToolCallsRequest) -> ToolLoopRepairCounters:
    from ...backends.reasoning_control import downgraded_reasoning_level
    from ...settings.reasoning_effort import run_reasoning_level, set_next_call_reasoning_level

    current = run_reasoning_level(request.agent, request.params)
    control = str(getattr(getattr(request.agent, "backend", None), "reasoning_control", "none") or "none")
    if control not in {"effort", "budget", "chat_template"}:
        _record_thinking_downgrade(request.params, from_level=current, to_level="", outcome="unsupported")
        return request.counters
    if request.counters.truncation_thinking_downgrades >= 1:
        _record_thinking_downgrade(request.params, from_level=current, to_level="", outcome="already_downgraded")
        return request.counters
    # 聊天模板开关只能整体开/关思考：降一档只能落到关闭思考（仍只影响紧邻下一次调用）。
    target = "off" if control == "chat_template" else downgraded_reasoning_level(current)
    if not target:
        _record_thinking_downgrade(request.params, from_level=current, to_level="", outcome="already_lowest")
        return request.counters
    if not _effective_wire_change(request.agent, control, current, target,
                                  token_budget=getattr(request.response, "request_token_budget", None)):
        _record_thinking_downgrade(
            request.params, from_level=current, to_level=target, outcome="no_effective_change",
        )
        return request.counters
    if not set_next_call_reasoning_level(request.params, target):
        return request.counters
    _record_thinking_downgrade(request.params, from_level=current, to_level=target, outcome="downgraded")
    return fast_replace(
        request.counters,
        truncation_thinking_downgrades=request.counters.truncation_thinking_downgrades + 1,
    )


# LLM: 供应商长度截断的真实响应一定带 runtime 字段（unfinished/MODEL_RESPONSE_TRUNCATED/model_provider），
#   会在下面的通用 runtime-status break 之前被拦下；R248 的轮内续跑若只挂在"无 runtime 字段"分支上，
#   对真实截断永远不可达（真机 NOV02-ds-t2 2026-10-05：16 次调用、末次纯思考顶满 65536 后整轮失败，
#   续跑 0 次、约 400 秒白花）。这里按既有结构化三件套识别长度截断，先消费同一条有界续跑预算；
#   其它 runtime 状态（断流、过滤、坏参数等）原样直接 break，不给续跑。
#   只思考截断（零可见正文）走专门提示并给紧邻下一次调用降一档（开关开时）；正文截断保持原提示。
#   开关开时背靠背第 _CONSECUTIVE_THINKING_ONLY_TRUNCATION_STOP_COUNT 次只思考截断不再续跑（与预算耗尽同一终态），
#   免得降档失效或已恢复原档位的下一次调用再烧满一次输出上限。
# 函数用途: 给"最终答复或仅思考被输出上限截断"的零工具响应补一次轮内续跑；超限、连续失控或非长度截断返回 None。
def _truncated_output_resume_decision(request: _NoToolCallsRequest) -> ToolLoopResponseDecision | None:
    if not _is_provider_length_truncated(request.response):
        return None
    if exhausted := _cumulative_repair_limit(
        request.response,
        request.counters,
        runtime_status="unfinished",
        agent=request.agent,
    ):
        return exhausted
    if request.counters.truncated_output_repairs >= _TRUNCATED_OUTPUT_RESUME_COUNT:
        return None
    thinking_only = _thinking_downgrade_enabled(request.agent) and _is_thinking_only_truncation(request.response)
    streak = int(getattr(request.counters, "thinking_only_truncation_streak", 0) or 0) + 1 if thinking_only else 0
    if streak >= _CONSECUTIVE_THINKING_ONLY_TRUNCATION_STOP_COUNT:
        _record_consecutive_thinking_only_stop(request, streak)
        return None
    from ..tool_model_generation import arm_output_limit_resume_segment

    arm_output_limit_resume_segment(request.params, request.response)
    if thinking_only:
        request.params.tool_context.append(_THINKING_ONLY_TRUNCATION_RESUME)
        counters = fast_replace(_downgrade_next_call_reasoning(request), thinking_only_truncation_streak=streak)
        return ToolLoopResponseDecision("continue", None, [], _inc_truncated_output(counters))
    request.params.tool_context.append(_TRUNCATED_OUTPUT_RESUME)
    return ToolLoopResponseDecision("continue", None, [], _inc_truncated_output(request.counters))


# LLM: 取消前后都复查本 run 令牌；核验取消后不得被交付或截断修复复活。仅思考仍沿原空正文预算，不解析思考内容。
# 函数用途: 裁决零工具响应，取消时写核验事实并沿原取消终态收口，其余保留既有有界续跑。
def _no_tool_calls_decision(request: _NoToolCallsRequest) -> ToolLoopResponseDecision:
    if _pack_closeout_cancelled(request):
        _pack_verification_closeout(request)
        return _cancelled_closeout_decision(request)
    if _is_runtime_status_response(request.response):
        truncated_resume = _truncated_output_resume_decision(request)
        if truncated_resume is not None:
            return truncated_resume
        final_status_response = request.response
        if _is_provider_length_truncated(final_status_response):
            final_status_response = fast_replace(final_status_response, runtime_source="tool_loop")
        return ToolLoopResponseDecision("break", final_status_response, [], request.counters)
    unresolved_issue_decision = unresolved_runtime_issue_no_tool_call_decision(
        _unresolved_runtime_issue_request(request)
    )
    if unresolved_issue_decision is not None:
        return _unresolved_runtime_issue_decision(unresolved_issue_decision)
    if not request.has_protected_marker:
        response_text = str(getattr(request.response, "text", "") or "").strip()
        # 门槛5 续跑(真机: 超时后模型只回「我重新来」)：本轮结构化地发生过被重试救回的
        # 供应商超时，而模型这一轮零工具调用、只给了正文 —— 只承诺不动作。旧行为直接
        # break 把承诺当收口，用户看到一句承诺 + 空提示符。这里至多续跑一次。
        timeout_resume = _provider_timeout_resume_decision(request, response_text)
        if timeout_resume is not None:
            return timeout_resume
        # 空正文预算先按"自上次空正文以来是否有真实进展"恢复；下面两处 nudge 消费同一份计数。
        length_truncated = _is_length_truncated_response(request.response)
        counters = _empty_text_budget_after_progress(request.params, request.counters)
        reply_required = active_turn_user_reply_required(request.params)
        from .background_public_receipt import (
            explicit_public_receipt_active,
            prepare_background_public_receipt,
        )

        if reply_required and response_text and not explicit_public_receipt_active(request.params):
            satisfy_active_turn_user_reply(request.params)
        elif (
            reply_required
            and not response_text
            and not length_truncated
            and counters.empty_text_repairs < _MAX_EMPTY_TEXT_REPAIR_COUNT
        ):
            # This branch is controlled by exact consumed guidance ids. Thinking
            # is intentionally insufficient: users need one ordinary assistant
            # segment before a waiting parent yields again.
            request.params.tool_context.append(_ACTIVE_TURN_EMPTY_REPLY_NUDGE)
            return ToolLoopResponseDecision(
                "continue", None, [], _inc_empty_text(counters)
            )
        # 长期助手 式空响应 nudge(参考 长期助手 conversation_loop 6511-6547:
        # "You just executed tool calls but returned an empty response... continue")。
        # 执行过工具后模型空正文无工具调用 = 静默收口:直接 break 会让用户收不到
        # 任何回复(USER_REPLY_UNAVAILABLE)。有界重试(默认 2 次)后仍空 → 诚实失败。
        # 例外(结构性): 上一枪的合法正文还在手上(probe_rollback) 时交付正文必然非空
        # ——交付会把那一段按顺序投影进来(见 _provider_timeout_probe_delivery)，
        # 所以这里不需要再买两枪 nudge；这不读正文内容，只看登记是否存在。
        if (
            not response_text
            and not length_truncated
            and request.probe_rollback is None
            and (list(getattr(request.params, "executed_tools", None) or [])
                 or has_reasoning_content(list(getattr(request.response, "assistant_content_blocks", None) or [])))
            and counters.empty_text_repairs < _MAX_EMPTY_TEXT_REPAIR_COUNT
        ):
            request.params.tool_context.append(_EMPTY_TEXT_NUDGE)
            return ToolLoopResponseDecision(
                "continue", None, [], _inc_empty_text(counters)
            )
        final_response = request.response
        if _pack_closeout_cancelled(request):
            return _cancelled_closeout_decision(request)
        deliverable_block = deliverable_closeout_block(request.params, agent=request.agent) or _pack_verification_closeout(request)
        if _pack_closeout_cancelled(request):
            return _cancelled_closeout_decision(request)
        if deliverable_block:
            request.params.tool_context.append(deliverable_block)
            return ToolLoopResponseDecision("continue", None, [], request.counters)
        delivery = deliverable_report(request.params)
        if delivery and delivery.get("acceptance_state") == "missing" and not length_truncated:
            outcomes = delivery.get("file_outcomes") or {}
            # 每项附带具体核验结果（missing/mismatch/unresolved/digest_conflict 等），不只给路径。
            preview = "、".join(f"{path}（{outcomes[path]}）" if path in outcomes else path
                               for path in delivery["missing"][:5])
            final_response = fast_replace(
                final_response, text=f"声明的交付文件未通过落盘核验（{len(delivery['missing'])} 项）。\n{preview}",
                runtime_status="unfinished", runtime_reason="DECLARED_DELIVERABLE_MISSING",
                runtime_source="tool_loop",
                turn_end_reason=infer_turn_end_reason(
                    explicit=getattr(final_response, "turn_end_reason", ""),
                    runtime_status=getattr(final_response, "runtime_status", ""),
                    runtime_reason=getattr(final_response, "runtime_reason", ""),
                    stop_reason=getattr(final_response, "stop_reason", ""),
                ),
            )
            return ToolLoopResponseDecision("break", final_response, [], request.counters)
        if length_truncated:
            # EXEC-05 长任务真机: 最终答复被供应商输出上限截断(max_tokens/length)不能当作完成交付。
            # R248(2026-09-11 真机): 原来只标记 unfinished 就收口，恢复靠**管理器重启整个 runner 轮次**，
            #   于是同一策略原地打转——两个子代理各被截断 3/4 次、重启 4/5 个 attempt、耗掉 35 分钟才
            #   碰巧跑完。这里改成轮内续跑：先把断点续写指令回灌，同一个 run 再走一轮；超限才按
            #   unfinished 收口，让上游按既有恢复路径处理。
            if exhausted := _cumulative_repair_limit(
                final_response,
                request.counters,
                runtime_status="unfinished",
                agent=request.agent,
            ):
                return exhausted
            if request.counters.truncated_output_repairs < _TRUNCATED_OUTPUT_RESUME_COUNT:
                from ..tool_model_generation import arm_output_limit_resume_segment

                arm_output_limit_resume_segment(request.params, request.response)
                request.params.tool_context.append(_TRUNCATED_OUTPUT_RESUME)
                return ToolLoopResponseDecision(
                    "continue", None, [], _inc_truncated_output(request.counters)
                )
            final_response = fast_replace(
                final_response,
                runtime_status="unfinished",
                runtime_reason="MODEL_RESPONSE_TRUNCATED",
                runtime_source="tool_loop",
            )
        # 完成协议必须在原副作用/产物/截断守卫之后消费，不能借内部成功声明绕过原安全事实。
        receipt_action, receipt_response = prepare_background_public_receipt(request.params, final_response, agent=request.agent)
        if receipt_action != "normal":
            return ToolLoopResponseDecision(
                "continue" if receipt_action == "repair" else "break",
                None if receipt_action == "repair" else receipt_response, [], request.counters,
            )
        if response_text and not length_truncated and _continue_open_task_progress(request):
            if _pack_closeout_cancelled(request):
                return _cancelled_closeout_decision(request)
            count = request.counters.task_progress_auto_continuations + 1
            request.params.tool_context.append(
                f"[task-progress-continue {count}]\n"
                "本轮 task_progress 仍有待办或进行中项目。请从清单接着执行下一项，"
                "用原 id 更新实际进度；工作完成或确实需要等待用户时再回复。"
                "刚才那段回复还没有作为答复发给用户：收尾时请把给用户的完整答复写全，不要只说已经完成。"
            )
            return ToolLoopResponseDecision(
                "continue", None, [], fast_replace(request.counters, task_progress_auto_continuations=count)
            )
        # 交付出口（唯一）：若上一枪还有"已产生但没交付"的合法正文，按到达顺序无损并进这次交付；
        # 交付对象仍取自本轮，因此 final_prompt/final_response/usage 的来源同一。没有前导段落时
        # 原样返回 final_response（对象同一，零开销）。
        is_truncated = _is_length_truncated_response(final_response) or _is_provider_length_truncated(final_response)
        if not is_truncated:
            counters = request.counters
            reset_fields = {}
            if hasattr(counters, "protocol_repairs"):
                reset_fields["protocol_repairs"] = 0
            if hasattr(counters, "truncated_write_repairs"):
                reset_fields["truncated_write_repairs"] = 0
            if hasattr(counters, "truncated_output_repairs"):
                reset_fields["truncated_output_repairs"] = 0
            if hasattr(counters, "cumulative_turn_repairs"):
                reset_fields["cumulative_turn_repairs"] = 0
            clean_counters = fast_replace(counters, **reset_fields) if reset_fields else counters
        else:
            clean_counters = request.counters
        return ToolLoopResponseDecision(
            "break",
            _provider_timeout_probe_delivery(request, final_response),
            [],
            clean_counters,
        )
    if request.counters.protected_marker_repairs < 1:
        return ToolLoopResponseDecision(
            "continue", None, [], _inc_protected_marker(request.counters)
        )
    final = protected_tool_marker_block_response(request.response.backend)
    return ToolLoopResponseDecision("break", final, [], request.counters)


def _continue_open_task_progress(request: _NoToolCallsRequest) -> bool:
    """只采纳本轮 Todo 代次，沿现有后台交接检查是否已经安排唤醒。"""
    agent, params = request.agent, request.params
    if (
        not agent.config.enable_tools
        or getattr(params, "context_scope", "default") not in {"default", "conversation"}
        or getattr(request.response, "stop_reason", "") not in {"stop", "end_turn", "stop_sequence", "completed"}
        or request.counters.task_progress_auto_continuations
        >= getattr(agent.config, "task_progress_auto_continue_max_retries", 0)
    ):
        return False

    from ...subagents.manager import creation_run_index
    from ...subagents.services.persistence.run_index import SubagentRunIndexUnavailable
    from ...task_progress import read_task_progress_report, task_progress_open_for_generation
    from ..orchestration.dispatch_progress_seed import (
        reconcile_completed_child_covers,
        reconcile_completed_child_items,
    )
    from ..runtime.owner_roots import runtime_owner_root
    from ..runtime.task_identity import progress_display_generation_id, progress_ledger_id
    from .completion import _delegated_work_task_id

    active = getattr(agent, "_current_run_params", None) or params
    generation = progress_display_generation_id(agent, active)
    ledger_id = progress_ledger_id(agent, active)
    if not generation or not ledger_id:
        return False
    root = runtime_owner_root(agent)
    progress, error = read_task_progress_report(root, ledger_id)
    if error or not task_progress_open_for_generation(progress, generation):
        return False
    # 派出去的子代理早就办完、只是清单里那几条还没勾时，宿主自己勾掉，不为这个把模型叫回去：
    #   叫回去以后它常常只回一句“都完成了”，刚写好的结果用户就看不到了。
    closed = reconcile_completed_child_covers(agent, root, ledger_id)
    if reconcile_completed_child_items(agent, root, ledger_id) or closed:
        progress, error = read_task_progress_report(root, ledger_id)
        if error or not task_progress_open_for_generation(progress, generation):
            return False
    task_id = _delegated_work_task_id(active)
    try:
        index = creation_run_index(getattr(agent, "subagents", None), repair_under_creation_guard=False)
        if index is not None:
            scopes = {task_id, str(getattr(active, "run_id", "") or ""), generation} - {""}
            if index.active_counts(scopes, generation)[1]:
                return False
        return not _task_progress_has_process_wake(agent, active, task_id)
    except SubagentRunIndexUnavailable:
        # 后台权威暂不可读时沿原收口，避免与可能已排队的生命周期事件竞争。
        return False


def _task_progress_has_process_wake(agent: object, params: object, task_id: str) -> bool:
    from ...conversation.process_events import (
        _agent_process_root,
        _record_owned_elsewhere,
        process_completion_target,
    )
    from ...tooling.process_session_store import ProcessSessionStore

    target = process_completion_target(agent, params)
    if not target or not task_id or target["task_id"] != task_id:
        return False
    root = _agent_process_root(agent)
    if root is None:
        return False
    report = ProcessSessionStore(root).list_pending_completion_records_report(task_id=task_id)
    for record in report.records:
        stored = record["completion_target"]
        if (not record.get("stop_requested") and record.get("status") != "unknown"
                and all(stored.get(key) == target[key] for key in ("store_root", "thread_id", "task_id"))):
            return True
    return any(not _record_owned_elsewhere(error, task_id, target["store_root"]) for error in report.load_errors)


# LLM: 能力包 v2 块 3 的收尾核验：只在子代理交付闸没拦时运行，复用同一个返工通道（追加宿主提示后 continue）；
#   返工次数由核验账本计（上限 1），开关关着或没有钉住包时返回空串，行为与原来逐字节相同。局部导入避免工具循环依赖能力包子系统。
# 函数用途: 收尾前用钉住的原版检查程序核验本回合改过的交付物，必要时给出一次返工提示。
def _pack_verification_closeout(request: _NoToolCallsRequest) -> str:
    from ...capability.pack_verification_hooks import closeout_rework_block

    return closeout_rework_block(request.agent, request.params)


# LLM: executor 外只读 params 本 run 令牌，直接调用没有参数令牌时读已绑定上下文；不查询全局 stop 或其它 run。
# 函数用途: 在收尾修复边界复查本回合是否已被取消。
def _pack_closeout_cancelled(request: _NoToolCallsRequest) -> bool:
    from ...common.cancellation import (
        bind_cancellation_token,
        cancellation_requested,
        current_cancellation_token,
    )

    with bind_cancellation_token(getattr(request.params, "cancellation_token", None) or current_cancellation_token()):
        return cancellation_requested()


# LLM: 原取消ModelResponse构造的唯一实现；只取原backend名称，不读全局取消、不添公开正文、工具或模型调用。
# 函数用途: 返回原cancelled/user_stop/conversation_control结构化结果，供循环和低层收口共同使用。
def interrupted_conversation_response(agent: object) -> ModelResponse:
    backend = str(getattr(getattr(agent, "backend", None), "name", "") or "tool_loop")
    return ModelResponse(
        text="",
        backend=backend,
        runtime_status="cancelled",
        runtime_reason="user_stop",
        runtime_source="conversation_control",
    )


# LLM: 在本层复用同一取消响应，不能回交模型“完成了”的正文或追加修复；不回导工具循环装配层。
# 函数用途: 把收尾期间的取消交回既有 conversation_control 终态。
def _cancelled_closeout_decision(request: _NoToolCallsRequest) -> ToolLoopResponseDecision:
    return ToolLoopResponseDecision("break", interrupted_conversation_response(request.agent), [], request.counters)


# LLM: 触发完全结构化，两条判据都在 provider_timeout_resume_eligible 里：
#   ①「产出这条响应的那次物理模型调用所属的 model turn 序号被生成层登记为『本轮发生过被
#   重试救回的供应商超时』」（live_archive_state 上的结构化字段，与账本同源）；
#   ②「本轮确实做过工作——run 级工具账本 executed_tools 非空（收窄 R1：纯问答轮零工具执行，
#   被救回的那一枪就是完整终答，再追问一次会把用户本该看到的正文顶掉）」。
#   两条都不读模型正文——把承诺换成任意其它文本，行为完全一致。
#   门槛5 的重试资格判定一行未动：本函数只处理「重试已经结束之后」；能走到这里说明
#   重试那一枪已经打出去了、供应商也真的答了（否则这里拿到的是异常而不是响应）。
#   有界: 每次裁决最多一次，计数与截断续跑互不吃预算；只追加一条宿主指令，不重放工具。
#   探针(R1 残留边界): 放行之前先把这一枪的响应对象寄存在生成层；探针那一枪零工具调用时
#   （= 没有任何工具工作要继续）走**无损交付 tie-break**：在探针之前那一枪与该枪之间原样交付
#   正文更长的那一条（对象同一、逐字不变、runtime_status 不伪造，另一条不交付）。
#   探针带工具调用则登记已在入口被消费掉，工具照既有路径执行，tie-break 不介入。
# 函数用途: 本轮「可恢复供应商失败 + 确实做过工具工作 + 模型零工具调用只承诺」时给出
# 至多一次轮内续跑；前导段落还在手上时本轮就是交付裁决，不再买新枪。
def _provider_timeout_resume_decision(
    request: _NoToolCallsRequest,
    response_text: str,
) -> ToolLoopResponseDecision | None:
    if request.probe_rollback is not None:
        # 上一枪的合法正文还没交付: 本轮是**交付裁决**, 由 plain final 路径按顺序合成交付
        # （不在这里二选一），因此不买新枪、计数也不 +1——探针在放行时已经计过一次，LIMIT=1 不变。
        return None
    if not response_text:
        # 空正文属于既有 empty-text nudge 的预算，两条路径不互相记账。
        return None
    if request.counters.provider_timeout_resume_repairs >= _PROVIDER_TIMEOUT_RESUME_COUNT:
        # 续跑/探针预算用尽：按原语义收口（承诺当普通 plain final 返回），不进入无限续跑。
        return None
    from ..tool_model_generation import (
        arm_provider_timeout_resume_probe,
        provider_timeout_resume_eligible,
    )

    if not provider_timeout_resume_eligible(request.params):
        return None
    if not arm_provider_timeout_resume_probe(request.params, request.response):
        # 寄存不了回退原文就不买这一枪：否则探针正文会顶掉用户本该看到的终答(fail-safe)。
        return None
    request.params.tool_context.append(_PROVIDER_TIMEOUT_RESUME)
    return ToolLoopResponseDecision(
        "continue", None, [], _inc_provider_timeout_resume(request.counters)
    )


# LLM: 交付层**无损合成**（取代旧的"按正文长度二选一"）：
#   ① 把「探针之前那一枪」(probe_rollback, 已产生但还没交付) 与「这一枪」(terminal) 各自
#      按自己的结构字段判定是否可投影: 被输出上限截断的段、空正文段不投影进终答正文
#      （截断段本就不属于合法终答, 是仓库既有截断契约; 空段没有字符可投影），
#      其余情况一律投影——**不做任何长度比较，不读正文做语义判定，不因内容丢弃任何一段**。
#   ② 两段都投影时按**到达顺序**（先发生的在前）用空行作为段落边界拼成同一次交付；
#      每段逐字不改（只加段间分隔符，不改写任何一段的字符）。
#   ③ 交付对象只从 terminal 派生（replace 只换 text）：runtime_status/runtime_reason/
#      usage/backend/stop_reason 全部是**本轮那次 request** 的，因此主循环返回的
#      final_prompt（本轮出站 prompt）、final_response、usage 的 request/turn 来源结构性同一，
#      不可能再出现"prompt 属探针那一枪、response 属上一枪"的跨枪混配。
#   ④ 工具循环内只产生有界候选；最外层生命周期路由结束且确认返回同一候选后，才登记成功交付账本。
#      没有外层循环的独立调用以本函数返回为交付边界，保持原入口的同步记账契约。
#      改道、异常、取消会登记排除事实；账本不参与正文裁决。
#   ⑤ 只有 terminal 一段可投影时原样返回 terminal（对象同一），不制造无意义的副本。
# 已知边界（必须知情，不是语义判定）：生命周期终态响应(runtime_status != ok)与宿主自己写的
#   阻断文案不是"已产生的合法答复"，它们走各自分支，不参与本合成；那些分支里前导段落已作为
#   流式正文到达用户。
# 函数用途: 把「探针之前那一枪」的合法正文按顺序并进本轮的终答交付。
def _provider_timeout_probe_delivery(request: _NoToolCallsRequest, terminal: object) -> object:
    rollback = request.probe_rollback
    from ..tool_model_generation import (
        current_model_turn_source,
        take_output_limit_resume_segments,
    )

    prefixes = take_output_limit_resume_segments(request.params)
    if rollback is None and not prefixes:
        return terminal
    current = current_model_turn_source(request.params)
    rows = _delivery_segment_rows(rollback, terminal, current, prefixes=prefixes)
    delivered = [row for row in rows if row["delivered"]]
    response = terminal
    if delivered and not (len(delivered) == 1 and delivered[0]["origin"] == _TERMINAL_SEGMENT_ORIGIN):
        response = fast_replace(terminal, text=_DELIVERY_SEGMENT_SEPARATOR.join(str(row["text"]) for row in delivered))
    _finalize_assistant_delivery(request.params)
    request.params.live_archive_state["_pending_assistant_delivery_segments"] = {
        "response": response, "owner_turn_id": str(current.get("turn_id") or ""), "segments": rows,
    }
    if not request.params.live_archive_state.get("_defer_assistant_delivery_confirmation"):
        _finalize_assistant_delivery(request.params, response)
    return response


# LLM: 只有最外层实际返回同一候选对象才确认；重路由或未返回时排除全部候选，单槽pop避免二次登记。
# 函数用途: 在最终出口把候选段落转为真实交付或明确排除的审计事实。
def _finalize_assistant_delivery(params: object, response: object = None) -> None:
    from ..tool_model_generation import record_assistant_delivery_segments

    state = getattr(params, "live_archive_state", None)
    pending = state.pop("_pending_assistant_delivery_segments", None) if isinstance(state, dict) else None
    if pending is None:
        return
    rows = pending["segments"]
    if response is None or response is not pending["response"]:
        rows = [{**row, "delivered": False, "excluded_reason": "terminal_not_deliverable"} for row in rows]
    record_assistant_delivery_segments(params, owner_turn_id=pending["owner_turn_id"], segments=rows)


# LLM: 非最终交付的 break 不得把旧正文升级为成功；零候选时不写交付账。
# 函数用途: 清理取消、失败、过滤、预算耗尽或宿主阻断时剩下的长度候选。
def _discard_output_limit_segments(params: object, terminal: object) -> None:
    from ..tool_model_generation import (
        current_model_turn_source,
        record_assistant_delivery_segments,
        take_output_limit_resume_segments,
    )

    _finalize_assistant_delivery(params)
    prefixes = take_output_limit_resume_segments(params)
    if not prefixes:
        return
    current = current_model_turn_source(params)
    rows = _delivery_segment_rows(None, terminal, current, prefixes=prefixes, allow_prefixes=False)
    record_assistant_delivery_segments(params, owner_turn_id=str(current.get("turn_id") or ""), segments=rows)


# LLM: 仅明确的长度续写来源且已有成功终答时允许截断前缀，其余截断仍拒绝。
#   任何"哪一段更好/更长/更像终答"的判断都被禁止——缺结构化证据时宿主不得声称能区分完成度，
#   也不得据此丢掉任何一条已产生的合法答复。空正文判定沿用既有 empty-text nudge 的 strip 口径。
# 函数用途: 给出一个响应段的结构化排除原因（可投影时返回空串）。
def _segment_exclusion_reason(response: object, *, origin: str = "", completed: bool = False) -> str:
    if bool(getattr(response, "truncated", False)) and not (
        origin == _OUTPUT_LIMIT_SEGMENT_ORIGIN and completed
    ):
        return _SEGMENT_TRUNCATED
    if not str(getattr(response, "text", "") or "").strip():
        return _SEGMENT_EMPTY_TEXT
    return ""


# LLM: 段落行只取叶子字段（正文、用量、结构标志），不序列化活对象、不递归枚举；交付账本与
#   终答正文用的是同一份逐字文本，因此"保留了什么、排除了什么"可逐条核对。
# 函数用途: 把两段候选整理成有序（到达顺序）的交付段落行。
def _delivery_segment_rows(
    rollback: object,
    terminal: object,
    current: dict,
    *, prefixes: tuple = (), allow_prefixes: bool = True,
) -> list[dict[str, object]]:
    completed = allow_prefixes and not _is_runtime_status_response(terminal) and not bool(getattr(terminal, "truncated", False))
    sources = [(part, _FINISHED_SEGMENT_ORIGIN if part.finished else _OUTPUT_LIMIT_SEGMENT_ORIGIN) for part in prefixes]
    if rollback is not None:
        sources.append((rollback, _PRIOR_SEGMENT_ORIGIN))
    sources.sort(key=lambda item: int(getattr(item[0], "sequence", 0) or 0))
    rows = [_delivery_segment_row(
        order=index, origin=origin, response=part.response, turn_id=part.turn_id, sequence=part.sequence,
        completed=completed,
    ) for index, (part, origin) in enumerate(sources)]
    rows.append(_delivery_segment_row(
            order=len(rows),
            origin=_TERMINAL_SEGMENT_ORIGIN,
            response=terminal,
            turn_id=str(current.get("turn_id") or ""),
            sequence=int(current.get("sequence") or 0),
        ))
    if prefixes and not completed:
        for row in rows:
            row.update(delivered=False, excluded_reason="terminal_not_deliverable")
    return rows


# LLM: 单段行 = 一次交付里"这一段是谁产生的、排第几、有没有被投影进正文"的最小结构化事实；
#   usage 只复制叶子字典（供应商用量是普通数据，不是活对象）。
# 函数用途: 构造一条交付段落行。
def _delivery_segment_row(
    *,
    order: int,
    origin: str,
    response: object,
    turn_id: str,
    sequence: int,
    completed: bool = False,
) -> dict[str, object]:
    reason = _segment_exclusion_reason(response, origin=origin, completed=completed)
    usage = getattr(response, "usage", None)
    return {
        "order": order,
        "origin": origin,
        "turn_id": turn_id,
        "sequence": sequence,
        "delivered": not reason,
        "excluded_reason": reason,
        "text": str(getattr(response, "text", "") or ""),
        "usage": dict(usage) if isinstance(usage, dict) else {},
    }


def _is_runtime_status_response(response: object) -> bool:
    status = str(getattr(response, "runtime_status", "") or "").strip()
    if status and status != "ok":
        return True
    return bool(
        str(getattr(response, "runtime_reason", "") or "").strip()
        or str(getattr(response, "runtime_source", "") or "").strip()
    )


def unresolved_runtime_issue_no_tool_call_decision(
    request: UnresolvedRuntimeIssueDecisionRequest,
) -> UnresolvedRuntimeIssueDecision | None:
    if not has_unresolved_runtime_issues(request.params):
        return None
    if request.counters.unresolved_runtime_issue_redirects >= 1:
        return UnresolvedRuntimeIssueDecision("break", request.response, [], request.counters)
    repair_context = unresolved_runtime_issue_context(
        request.params,
        request.counters.unresolved_runtime_issue_redirects,
    )
    if repair_context:
        request.params.tool_context.append(repair_context)
        return UnresolvedRuntimeIssueDecision(
            "continue",
            None,
            [],
            _inc_unresolved_runtime_issue(request.counters),
        )
    return UnresolvedRuntimeIssueDecision("break", request.response, [], request.counters)


def _unresolved_runtime_issue_decision(
    decision: UnresolvedRuntimeIssueDecision,
) -> ToolLoopResponseDecision:
    return ToolLoopResponseDecision(
        decision.action, decision.response, decision.calls, decision.counters
    )


def _unresolved_runtime_issue_request(
    request: _NoToolCallsRequest,
) -> UnresolvedRuntimeIssueDecisionRequest:
    return UnresolvedRuntimeIssueDecisionRequest(
        request.agent, request.params, request.response, request.counters
    )
