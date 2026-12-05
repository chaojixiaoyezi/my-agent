# LLM: memory_search 是主模型的只读长期记忆检索工具，默认可通过工具发现找到。
#   只调记忆模块的 search_scoped_candidates_report：与自动召回同一混合检索，显式检索可额外按项目筛选，
#   不登记访问信号、不写/删/改正式条目、不进自动召回（不改 memory 注入与 memory_refs）。结果只是线索；
#   检索方式（语义/关键词）原样取自检索层的结构化事实，不由本模块推断。改动时同步 test_memory_search_tool.py
#   与 DECISION_MODEL_INTEGRATION.md 的“P5-A 缺口 2”节。
# 模块用途: 让主模型在自动召回漏掉事实时，自己按当前 owner 与范围查一次正式长期记忆，拿到有界的条目摘录。
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from ..conversation.host_actor import HostActorError, model_long_term_scope
from ..memory_store.recall import (
    MemoryRecallScope,
    formal_recall_suppressed,
    runtime_recall_predicate,
)
from ..memory_store.scope_contract import canonical_scope_key, scope_key_aliases
from ..runtime_errors import compact_error_message
from ..tooling.models import (
    BaseTool,
    ConcurrencyPolicy,
    EffectResolverPolicy,
    ToolAvailability,
    ToolHandlerOutcome,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
    os_error_outcome,
)

if TYPE_CHECKING:
    from ..core import SimpleAgent

# 不传 limit 时返回几条。
MEMORY_SEARCH_DEFAULT_COUNT = 5
# 一次最多返回几条（schema 上限与执行时截断共用）。
MEMORY_SEARCH_MAX_COUNT = 10
# 每条正文摘录最多多少字；超出标 excerpt_truncated。
MEMORY_SEARCH_EXCERPT_CHARS = 300


# LLM: schema 只开放 query/limit/kind/project 且 additionalProperties=false；写类参数由工具运行时在执行前拒绝。
#   说明里写清“只是线索、不改自动召回、要改记忆用 remember”，但这些只是给模型的软说明，机器边界在实现里。
# 函数用途: 生成 memory_search 的工具说明书（进工具目录）。
def build_memory_search_model_spec() -> ToolModelSpec:
    return ToolModelSpec(
        name="memory_search",
        description=(
            "只读检索当前用户自己的正式长期记忆（事实、事件、项目知识），按本轮适用范围过滤，"
            "返回条目编号、类型、范围、更新时间和有界正文摘录，并说明这次走的是语义检索还是关键词检索。"
            "自动召回漏掉、需要核对某个记住过的事实时用它。结果只是线索：不会改变自动召回，也不能写、删、改记忆；"
            "要修改记忆请用 remember。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1, "description": "检索文本，写要找的事实的关键词或一句话。"},
                "limit": {"type": "integer", "minimum": 1, "maximum": MEMORY_SEARCH_MAX_COUNT,
                          "description": f"最多返回几条，默认 {MEMORY_SEARCH_DEFAULT_COUNT}。"},
                "kind": {"type": "string", "description": "可选，只看某类条目，常见 fact、event、project。"},
                "project": {"type": "string", "minLength": 1,
                            "description": "可选，只查一个项目。传项目键（如 project:alpha）或项目 ID（如 alpha）。"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        hints=ToolModelHints(
            category="capability",
            use_cases=(
                "用户问起以前让你记住的事实，而上下文里的记忆没有提到",
                "回答前想核对某条长期记忆的原文、范围或更新时间",
            ),
            avoid_when=("要新增、修改或删除记忆时用 remember", "查聊天历史原话用 session_search"),
            keywords=("记忆", "长期记忆", "记住过", "memory", "recall", "查记忆"),
            examples=(
                '{"tool":"memory_search","query":"图书借阅服务端口"}',
                '{"tool":"memory_search","query":"moneywise 时区","kind":"project","limit":3}',
            ),
            default_deferred=True,
            deferred_summary="按关键词检索自己的长期记忆（自动召回漏掉时补查）",
        ),
    )


# LLM: 效果声明 read_only、可并行；availability 与自动召回同一抑制判定（formal_recall_suppressed），
#   子代理 task_local / control_plane 回合与 owner 记忆总闸关闭时不可用。
# 类用途: 主模型的只读长期记忆检索工具，轮次快照按配置和回合权限决定可用性。
class MemorySearchTool(BaseTool):
    model_spec = build_memory_search_model_spec()
    runtime_policy = ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy("read_only"),
        concurrency_policy=ConcurrencyPolicy("parallel_safe"),
    )

    # LLM: 只绑定当前 owner 的 agent；记忆仓库在执行时从 agent.memory 取，不缓存、不建备用实例。
    # 函数用途: 初始化工具，记下所属 agent。
    def __init__(self, agent: SimpleAgent):
        self.agent = agent

    # LLM: 只读结构化 context_scope 与 owner_policy；判定与 loop_support 的 recall_suppressed 同源。
    # 函数用途: 自动召回被抑制的回合里报工具不可用。
    def availability(self) -> ToolAvailability:
        current = getattr(self.agent, "_current_run_params", None)
        if formal_recall_suppressed(getattr(current, "context_scope", ""), getattr(self.agent, "owner_policy", None)):
            return ToolAvailability.unavailable("本轮不读正式长期记忆（隔离回合或 owner 已关闭记忆）")
        return ToolAvailability.ready()

    # LLM: 一次调用恰好一次检索；范围取本轮 task_id/task_attributes（宿主结构化字段），kind 只做精确过滤。
    #   无副作用：不写访问信号、不改正式条目；检索失败给结构化错误码，不逃逸。
    # 函数用途: 按查询文本在当前 owner 的适用范围内检索正式长期记忆，返回有界摘录和检索方式。
    def execute(self, params: dict[str, object]) -> ToolHandlerOutcome:
        if not self.availability().available:
            return _error("本轮的宿主记忆策略禁止读取正式长期记忆。请在有权的普通会话中检索。", "TOOL_UNAVAILABLE")
        memory = getattr(self.agent, "memory", None)
        search = getattr(memory, "search_scoped_candidates_report", None)
        if not callable(search):
            return _error("正式长期记忆不可用", "TOOL_UNAVAILABLE")
        query = str(params.get("query") or "").strip()
        if not query:
            return _error("query 不能为空", "TOOL_INVALID_ARGUMENTS")
        project = ""
        if "project" in params:
            try:
                value = params["project"]
                if not isinstance(value, str):
                    raise ValueError("project")
                project = canonical_scope_key("project", value)
            except ValueError:
                return _error("project 必须是非空项目键或项目 ID，例如 project:alpha。请修正后重新检索。",
                              "TOOL_INVALID_ARGUMENTS")
        try:
            predicate = _scope_predicate(self.agent, memory, str(params.get("kind") or "").strip(), query,
                                         project=project)
        except HostActorError as exc:
            return _error(f"{exc} 本次未读取记忆。请在原聊天核对绑定后重新发起检索。", exc.error_code)
        try:
            records, retrieval = search(query, _bounded_limit(params.get("limit")), predicate)
        except OSError as exc:
            return os_error_outcome(
                "memory_search",
                exc,
                action_label="检索长期记忆",
                effect_outcome="not_started",
                is_mutating=False,
                stage="execution",
            )
        except (ValueError, RuntimeError) as exc:
            detail = compact_error_message(exc)
            details: dict[str, object] = {"exception_type": type(exc).__name__, "stage": "execution"}
            if detail:
                details["summary"] = detail
            msg = (
                f"记忆检索失败（{type(exc).__name__}）: {detail}"
                if detail
                else f"记忆检索失败: {type(exc).__name__}"
            )
            return _error(
                msg,
                "TOOL_RUNTIME_ERROR",
                error_details=details,
                next_action="请核对检索条件与记忆库状态后重新查询，勿原样重复失败调用。",
            )
        entries = [_entry_payload(record) for record in records]
        payload = {
            "ok": True,
            "authority": "clue_only",
            "note": "只读线索：不改变自动召回，不写、删、改记忆；要修改请用 remember。",
            "retrieval": retrieval,
            "count": len(entries),
            "entries": entries,
        }
        from ..memory_store.promotion import project_memory_feedback_hints

        runtime_db = getattr(getattr(self.agent, "subagents", None), "runtime_db", None)
        if unavailable := project_memory_feedback_hints(runtime_db, entries):
            payload["feedback_status"] = unavailable
        return ToolHandlerOutcome("memory_search", True, json.dumps(payload, ensure_ascii=False))


def _scope_predicate(agent: object, memory: object, kind: str, query: str = "", *, project: str = ""):
    scope = model_long_term_scope(agent, memory, purpose="explicit_recall", frozen_only=bool(project))
    if project:
        pairs = tuple(("project", key) for key in scope_key_aliases("project", project)
                      if scope is None or scope.allows("project", key))
        scope = MemoryRecallScope(pairs)
    return runtime_recall_predicate(scope, query, kind=kind)


# LLM: schema 已限 1..MEMORY_SEARCH_MAX_COUNT；这里再收一次，保证直接调用处理函数时条数也有界。
# 函数用途: 把模型给的条数收进 1..MEMORY_SEARCH_MAX_COUNT，缺省或非法时用默认值。
def _bounded_limit(value: object) -> int:
    try:
        number = int(value) if value is not None else MEMORY_SEARCH_DEFAULT_COUNT
    except (TypeError, ValueError):
        number = MEMORY_SEARCH_DEFAULT_COUNT
    return max(1, min(MEMORY_SEARCH_MAX_COUNT, number))


# LLM: 只投影结构化字段与有界摘录，不带候选、访问时间或内部来源；updated_at 缺失时退回 created_at。
# 函数用途: 把一条正式长期记忆转成工具结果里的一项。
def _entry_payload(record: object) -> dict[str, object]:
    attributes = getattr(record, "attributes", None)
    attributes = attributes if isinstance(attributes, dict) else {}
    content = str(getattr(record, "content", "") or "")
    stamp = float(getattr(record, "updated_at", 0.0) or getattr(record, "created_at", 0.0) or 0.0)
    scope = {label: str(attributes.get(label) or "") for label in ("scope_type", "scope_key")}
    return {
        "entry_id": str(getattr(record, "entry_id", "") or ""),
        "version": int(getattr(record, "version", 1) or 1),
        "kind": str(getattr(record, "kind", "") or ""),
        "scope": scope,
        **scope,
        "subject_key": str(attributes.get("subject_key") or ""),
        "updated_at": datetime.fromtimestamp(stamp, timezone.utc).isoformat() if stamp > 0 else "",
        "excerpt": content[:MEMORY_SEARCH_EXCERPT_CHARS],
        "content_chars": len(content),
        "excerpt_truncated": len(content) > MEMORY_SEARCH_EXCERPT_CHARS,
    }


# LLM: 失败都发生在检索前或检索本身（只读），因此标 not_started，让模型可修正后重试。
# 函数用途: 统一构造 memory_search 的失败返回（带明确 error_code，未产生副作用）。
def _error(
    message: str,
    code: str,
    *,
    error_details: dict[str, object] | None = None,
    next_action: str = "",
) -> ToolHandlerOutcome:
    return ToolHandlerOutcome(
        "memory_search",
        False,
        json.dumps({"error": message}, ensure_ascii=False),
        error_code=code,
        effect_outcome="not_started",
        next_action=next_action,
        result_envelope={"error_details": dict(error_details)} if error_details else {},
    )


__all__ = ["MemorySearchTool", "build_memory_search_model_spec"]
