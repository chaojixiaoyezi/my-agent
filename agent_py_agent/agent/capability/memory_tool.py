from __future__ import annotations

"""remember 工具的 Memory 业务适配层。"""

# LLM: Tool Runtime owns registration, schema enforcement and execution; this module owns only Memory semantics.
# 模块用途: 把 remember 参数转换为统一候选，核验当前消息或工具引用；目标版本由宿主读取并冻结，再交唯一 PromotionService 晋升。

import hashlib
import json
import re
import sqlite3
from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..conversation.host_actor import HostActorError, model_long_term_scope
from ..memory_store import recall
from ..memory_store.candidate_models import (
    _MAX_CONTENT_CHARS,
    MEMORY_VALIDITY_CONFLICT,
    CandidateObservation,
    MemoryCandidate,
    MemoryScope,
)
from ..memory_store.candidates import CandidateValidityConflictError
from ..memory_store.promotion import (
    MemoryPromotionResult,
    current_add_conflict_record,
    current_promoted_add_record,
    long_term_validity_matches,
    validity_conflict_result,
)
from ..memory_store.promotion_remove_recovery import CommittedRemoval
from ..memory_store.security import redact_memory_quote, scan_memory_content
from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred
from ..runtime_errors import compact_error_message
from ..tooling.models import (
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
from .memory_tool_recovery import prepare_removal_retry as _prepare_removal_retry

if TYPE_CHECKING:
    from ..core import SimpleAgent


_MEMORY_KINDS = frozenset({"fact", "event", "project"})
_MEMORY_ORIGINS = frozenset({"user_explicit", "tool_verified", "model_inferred"})
_MEMORY_ACTIONS = frozenset({"add", "replace", "remove"})
_CORRECTION_VERDICTS = ("wrong", "outdated", "incomplete", "confirmed")
# remember(action=list) 每页最多返回的正式长期记忆条数；条目更多时回执带 next_cursor 续页。
_MEMORY_LIST_PAGE_ENTRIES = 50
# 回查本轮用户原话时每页倒读的会话行数（同一请求的行不会被切到两页之外）。
_USER_EVIDENCE_PAGE_ROWS = 80
# 回查本轮用户原话最多倒读的会话页数；超出仍未确认唯一时按缺证据处理，不整段读取会话。
_USER_EVIDENCE_MAX_PAGES_COUNT = 8


# LLM: Memory 提供业务 schema；模型只提供精确 entry_id，目标当前版本由宿主观察并冻结供提交 CAS，说明不得要求未公开的版本输入。
# 函数用途: 描述事实候选、正式查询和精确修改流程，保持宿主版本核验、用户确认与Persona路由边界。
def build_remember_model_spec() -> ToolModelSpec:
    scope_schema = _remember_scope_schema()
    operation_schema = _remember_operation_schema(scope_schema)
    return ToolModelSpec(
        name="remember",
        description=(
            "用户明确要记住事实、事件或项目知识时，用 add 提交候选，正式保存须用户完整预览确认。"
            "画像和长期偏好用 update_persona，勿存秘密。"
            "先 list 再替换或删除。correct 反馈已展示的记忆，带原编号、版本和 verdict，待审。"
        ),
        input_schema=_remember_input_schema(scope_schema, operation_schema),
        hints=ToolModelHints(
            category="capability",
            default_deferred=True,
            deferred_summary="记录、查改长期记忆，保存须用户预览确认",
            use_cases=(
                "用户明确要求长期记住一个具体事实、事件或项目知识",
                "用户明确要求只在当前会话记住一个具体事实",
                "成功工具结果证明了适合跨会话复用的事实",
                "列出正式长期记忆，取得稳定 entry_id 后提出替换或删除",
            ),
            avoid_when=(
                "USER、SOUL 使用 update_persona；AGENTS 使用 /agents 显式预览确认",
                "教训和高频规则进入 lesson/HOT 候选链",
                "一次性任务细节、验证码、密钥和临时口令不得长期保存",
            ),
            keywords=(
                "记住", "记下来", "忘掉", "记忆", "长期记忆", "事实", "长期事实", "项目知识", "事件",
                "保存记忆", "写入记忆", "添加记忆", "修改记忆", "删除记忆", "更新记忆", "列出记忆",
                "remember", "memorize", "forget", "memory", "save memory", "write memory", "add memory",
                "edit memory", "modify memory", "delete memory", "remove memory", "update memory", "list memory",
            ),
            examples=(
                '{"tool":"remember","action":"add","content":"社区图书借阅服务使用8080端口",'
                '"kind":"fact","origin":"user_explicit","subject_key":"library.loan_service.port"}',
                '{"tool":"remember","action":"add","content":"moneywise 项目使用 UTC 保存时间",'
                '"kind":"project","origin":"user_explicit","subject_key":"project.moneywise.timezone",'
                '"scope":{"scope_type":"project","scope_key":"project:moneywise"}}',
                '{"tool":"remember","action":"list"}',
                '{"tool":"remember","action":"correct","entry_id":"memory-example","version":2,"verdict":"outdated"}',
            ),
        ),
    )


# LLM: Scope is one reusable typed object for single and batch operations. Fixed personal and
# current-session identities are host-bound, so the model supplies only scope_type for them;
# dynamic organization/project/task identities still require an exact typed scope_key.
# 函数用途: 构造 remember 的结构化范围；个人和当前会话不用模型猜内部编号，动态范围仍显式填写键。
def _remember_scope_schema() -> dict[str, object]:
    return {
        "type": "object",
        "properties": {
            "scope_type": {
                "type": "string",
                "enum": [
                    "global",
                    "personal",
                    "company",
                    "project",
                    "task_class",
                    "session",
                    "temporary",
                ],
                "description": "明确选择范围。",
            },
            "scope_key": {
                "type": "string",
                "description": (
                    "personal/session 省略。global 写 global，其余必填 <类型>:<id>，如 project:moneywise。"
                    "id 限字母、数字和 _ . - /。"
                ),
            },
            "applies_when": {
                "type": "string",
                "description": "适用条件说明。",
            },
            "excludes_when": {
                "type": "string",
                "description": "排除条件说明。",
            },
        },
        "required": ["scope_type"],
        "additionalProperties": False,
    }


# LLM: Batch items use the same domain fields as a single mutation and cannot nest batch/list
# control operations. 批量项复用同一份业务字段与 scope 字段说明源，避免顶层与 batch 漂移。
# 函数用途: 构造 remember batch 单项 Schema。
def _remember_operation_schema(scope_schema: dict[str, object]) -> dict[str, object]:
    properties = _remember_business_fields(_remember_batch_scope_schema(scope_schema))
    properties["action"] = {
        "type": "string",
        "enum": ["add", "replace", "remove"],
        "description": "单项增改删。",
    }
    return {
        "type": "object",
        "properties": properties,
        "required": ["action", "origin"],
        "additionalProperties": False,
    }


# LLM: 字段、类型、枚举、子字段说明、必填与 additionalProperties 从顶层 scope 同源继承，顶层仅简写外层说明。
# 函数用途: 生成批量项用的 scope Schema 副本，保留内部字段说明供原生嵌套 Schema 自省。
def _remember_batch_scope_schema(scope_schema: dict[str, object]) -> dict[str, object]:
    batch = deepcopy(scope_schema)
    batch["description"] = "同顶层 scope。"
    return batch


# LLM: Field construction is shared by top-level and batch schemas, preventing drift in origin,
# kind, evidence, or expiry semantics.
# 函数用途: 构造 remember 的业务字段 Schema，并从唯一说明源挂载字段描述供顶层与 batch 共用。
def _remember_business_fields(scope_schema: dict[str, object]) -> dict[str, object]:
    descriptions = _remember_parameter_descriptions()
    fields: dict[str, dict[str, object]] = {
        "entry_id": {"type": "string"},
        "content": {"type": "string"},
        "kind": {"type": "string", "enum": ["fact", "event", "project"]},
        "tags": {"type": "array", "items": {"type": "string"}},
        "origin": {
            "type": "string",
            "enum": ["user_explicit", "tool_verified", "model_inferred"],
        },
        "evidence_refs": {"type": "array", "items": {"type": "string"}},
        "subject_key": {"type": "string"},
        "scope": deepcopy(scope_schema),
        "valid_from": {"type": "string"},
        "valid_until": {"type": "string"},
    }
    for name, shape in fields.items():
        if name in descriptions and "description" not in shape:
            shape["description"] = descriptions[name]
    return fields


# LLM: Top-level action adds list/batch controls while reusing the exact single-operation
# business field definitions.
# 函数用途: 构造 remember ToolModelSpec 的顶层 input_schema。
def _remember_input_schema(
    scope_schema: dict[str, object],
    operation_schema: dict[str, object],
) -> dict[str, object]:
    fields = _remember_business_fields(scope_schema)
    fields["action"] = {
        "type": "string",
        "enum": ["add", "list", "replace", "remove", "batch", "correct"],
    }
    fields["operations"] = {"type": "array", "items": operation_schema}
    fields["cursor"] = {"type": "string"}
    fields["version"] = {"type": "integer", "minimum": 1, "description": "correct 或 replace 时所见的原版本。"}
    fields["verdict"] = {"type": "string", "enum": list(_CORRECTION_VERDICTS),
                         "description": "纠错结论。"}
    fields["note"] = {"type": "string", "maxLength": _MAX_CONTENT_CHARS,
                      "description": "纠错说明。"}
    for name, description in _remember_parameter_descriptions().items():
        fields[name]["description"] = description
    return {
        "type": "object",
        "properties": fields,
        "additionalProperties": False,
    }


# LLM: Chinese descriptions are kept beside the canonical ToolModelSpec and explain every English
# field exposed to the model/admin reader.
# 函数用途: 返回 remember 参数的中文说明。
def _remember_parameter_descriptions() -> dict[str, str]:
    return {
        "action": "默认 add，批量用 batch。",
        "entry_id": "改删用 list 编号，纠错用原编号。",
        "content": "新增或替换的独立事实。",
        "kind": "事实、事件或项目。",
        "tags": "检索标签。",
        "origin": "增改删必填，按用户明示、工具核实或模型推断选择。",
        "evidence_refs": "tool_verified 附本轮成功操作、调用或产物引用；user_explicit 不填。",
        "subject_key": "新增事实或项目必填稳定主题键，改删保持原键。",
        "scope": (
            "默认 personal/personal。session 由宿主绑定真实 thread；global 等须填 scope_key。"
        ),
        "valid_from": "带时区 ISO 生效时间，session 禁填。",
        "valid_until": (
            "带时区 ISO 失效时间，temporary 必填，session 禁填。"
        ),
        "operations": "batch 整批提交候选。",
        "cursor": "list 续页传 next_cursor。",
    }


# LLM: 记忆工具只能调用装配好的候选/晋升服务；新增只候选，正式保存须经原用户审核链，恢复不新授权。
# 类用途: 连接统一工具运行时与 Memory 候选/晋升服务。
class RememberTool(BaseTool):
    model_spec = build_remember_model_spec()
    runtime_policy = ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy(
            "mutating",
            by_parameter=((
                "action",
                (
                    ("list", "read_only"),
                    ("add", "mutating"),
                    ("replace", "mutating"),
                    ("remove", "mutating"),
                    ("batch", "mutating"),
                    ("correct", "mutating"),
                ),
            ),),
        ),
        idempotency_policy=IdempotencyPolicy("operation"),
        resource_scopes=ResourceScopePolicy(parameter_names=("entry_id", "subject_key"),
            parameter_kinds={"entry_id": "logical", "subject_key": "logical"}),
    )

    # LLM: 构造器只绑定 composition root 中已接线的 Candidate/Promotion/long-term 服务，不创建 fallback。
    # 函数用途: 初始化当前 owner 的唯一 remember 模型工具适配器。
    def __init__(self, agent: SimpleAgent):
        self.agent = agent

    # LLM: Named Audit preparation cannot mutate owner Memory; availability is a structured runtime decision.
    # 函数用途: Audit 准备轮次禁用 owner 记忆变更，其他轮次保持可用。
    def availability(self) -> ToolAvailability:
        policy = getattr(self.agent, "owner_policy", None)
        if policy is not None and not bool(getattr(policy, "memory_enabled", True)):
            return ToolAvailability.unavailable(
                "owner memory_policy is disabled (effective flag, symmetric with skill_policy)"
            )
        return ToolAvailability.ready()

    # LLM: 结构先全量验证；证据不合格操作在合并前单独拒绝，不能继承同ID候选的成功证据；只有PromotionService可正式写入。
    # 函数用途: 列出正式记忆，或原子记录候选并按保守策略尝试晋升新增事实。
    def execute(self, params: dict[str, object]) -> ToolHandlerOutcome:
        action = str(params.get("action") or "add").strip().lower()
        if action not in {"add", "list", "replace", "remove", "batch", "correct"}:
            return _memory_error("action 必须是 add/list/replace/remove/batch/correct",
                                 "TOOL_INVALID_ARGUMENTS", not_started=True)
        if action != "correct" and ({"verdict", "note"} & params.keys() or ("version" in params and action != "replace")):
            return _memory_error("version 仅用于 replace 或 correct，verdict、note 仅用于 correct。请移除不适用的字段。",
                                 "TOOL_INVALID_ARGUMENTS", not_started=True)
        memory = getattr(self.agent, "memory", None)
        if memory is None or not hasattr(memory, "all"):
            return _memory_error("正式长期记忆不可用", "TOOL_UNAVAILABLE", not_started=True)
        try:
            scope = model_long_term_scope(self.agent, memory, frozen_only=True)
        except HostActorError as exc:
            return _memory_error(str(exc), exc.error_code, hint="请在原聊天核对绑定后重新提交。",
                                 not_started=True)
        current = getattr(self.agent, "_current_run_params", None)
        isolated = recall.formal_recall_suppressed(getattr(current, "context_scope", ""), getattr(self.agent, "owner_policy", None))
        if action == "list":
            if isolated:
                return _memory_error("本轮的宿主策略禁止读取正式长期记忆。", "TOOL_UNAVAILABLE",
                                     hint="请在有权的普通会话中列出记忆。", not_started=True)
            return _memory_list_result(memory, scope, cursor=str(params.get("cursor") or ""),
                                       runtime_db=_owner_runtime_db(self.agent))
        if action == "correct":
            if isolated or not self.availability().available:
                return _memory_error("本轮无法读取已有正式记忆进行版本核对。", "TOOL_UNAVAILABLE",
                                     hint="请在有权的普通会话中核对原条目。", not_started=True)
            return _remember_correction(self.agent, memory, params, scope)
        operations = _memory_operations(params, action)
        if isolated and any(str(op.get("action") or "").strip().lower() in {"replace", "remove"} for op in operations):
            return _memory_error("本轮不能读取已有正式记忆以核对修改或删除目标。", "TOOL_UNAVAILABLE",
                                 hint="请在有权的普通会话中核对原条目。", not_started=True)
        prepared = _prepare_observations(self.agent, memory, operations, scope=scope)
        if isinstance(prepared, ToolHandlerOutcome):
            return prepared
        candidates = getattr(self.agent, "memory_candidates", None)
        promotion = getattr(self.agent, "memory_promotion", None)
        if candidates is None or not hasattr(candidates, "observe_many") or promotion is None:
            return _memory_error(
                "统一候选或晋升服务不可用，拒绝回退直接写长期记忆。",
                "MEMORY_SERVICE_UNAVAILABLE",
                not_started=True,
            )
        from .memory_tool_recovery import observe_prepared, promote_prepared

        try:
            observed = observe_prepared(candidates, promotion, prepared)
        except CandidateValidityConflictError as exc:
            return _remember_candidate_validity_conflict(
                action, exc, memory, scope, isolated=isolated, batch_incomplete=len(prepared) > 1,
            )
        except Exception as exc:  # noqa: BLE001 - map repository failures to one stable tool result
            return _memory_error(f"候选写入失败: {exc}", "MEMORY_CANDIDATE_WRITE_FAILED")
        promotion_results = [
            _remember_promote_prepared(promote_prepared, promotion, candidate, memory, scope, isolated=isolated)
            for candidate in observed
        ]
        for operation, candidate, result in zip(operations, observed, promotion_results, strict=True):
            if result.get("reason_code") in {"SUBJECT_SCOPE_CONFLICT_REQUIRES_REPLACE", "AUTO_POLICY_CONFLICT_UNRESOLVED"}:
                if not isolated and isinstance(candidate, MemoryCandidate) and candidate.proposed_action == "add":
                    _suggest_conflict_replace(result, operation, candidate, candidates, memory, scope)
                continue
            if result.get("reason_code") != MEMORY_VALIDITY_CONFLICT:
                continue
            memory_scope = result.get("memory_scope", {})
            if isolated or (scope is not None and not scope.allows(
                memory_scope.get("scope_type"), memory_scope.get("scope_key"),
            )):
                result.update(promotion_ref="")
                result.pop("target_entry_id", None)
                result.pop("target_entry_version", None)
        return _remember_write_result(action, promotion_results)


def _suggest_conflict_replace(result, operation, candidate, candidates, memory, scope):
    # 晋升后冲突编号才落盘。先核对调用方范围，再对回查的正式行执行与 list 相同的可见性检查。
    if scope is not None and not scope.allows(candidate.scope["scope_type"], candidate.scope["scope_key"]):
        return
    try:
        blocked = candidates.get(candidate.candidate_id)
        if (blocked.review_note != "SUBJECT_SCOPE_CONFLICT_REQUIRES_REPLACE"
                or blocked.subject_key != candidate.subject_key or blocked.scope != candidate.scope):
            return
        target = current_add_conflict_record(memory, blocked)
    except (KeyError, OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        result["conflict_lookup_error"] = type(exc).__name__
        result["hint"] = '冲突目标暂时无法核验，未执行替换。请调 remember {"action":"list"} 重新核对。'
        return
    if target is None or (scope is not None and not recall.long_term_record_matches_scope(target, scope)):
        return
    result["conflicting_entry"] = {
        "entry_id": target.entry_id, "version": target.version, "content": redact_memory_quote(target.content)[:80],
    }
    # 范围继承正式条目，版本必须与本次展示来自同一条记录。
    call, = _memory_operations(operation, "replace")
    call.pop("scope", None)
    call.update(entry_id=target.entry_id, version=target.version)
    result["next_call"] = call


def _visible_promoted_add_record(candidate, memory, scope, *, isolated):
    if isolated or not isinstance(candidate, MemoryCandidate):
        return None
    target = current_promoted_add_record(memory, candidate)
    if target is not None and (scope is None or recall.long_term_record_matches_scope(target, scope)):
        return target
    return None


def _remember_promote_prepared(promote_prepared, promotion, candidate, memory, scope, *, isolated):
    try:
        target = _visible_promoted_add_record(candidate, memory, scope, isolated=isolated)
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        result = MemoryPromotionResult(candidate.candidate_id, False, candidate.status, "MEMORY_AUTHORITY_UNREADABLE")
        return _promotion_result_with_scope(result.to_dict(), candidate)
    if target is not None and not long_term_validity_matches(target, candidate):
        result = validity_conflict_result(candidate.candidate_id, target)
        return _promotion_result_with_scope(result.to_dict(), candidate)
    return promote_prepared(promotion, candidate)


def _remember_candidate_validity_conflict(action, conflict, memory, scope, *, isolated, batch_incomplete):
    candidate = conflict.candidate
    try:
        target = _visible_promoted_add_record(candidate, memory, scope, isolated=isolated)
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        return _formal_read_error(exc)
    if target is not None and long_term_validity_matches(target, conflict.observation):
        result = MemoryPromotionResult(candidate.candidate_id, True, "promoted", "ALREADY_PROMOTED",
                                       candidate.promotion_ref)
    else:
        result = validity_conflict_result(candidate.candidate_id, target)
    item = _promotion_result_with_scope(result.to_dict(), candidate)
    item["not_started"] = True
    return _remember_write_result(action, [item], not_started=True, batch_incomplete=batch_incomplete)


def _owner_runtime_db(agent: object):
    return getattr(getattr(agent, "subagents", None), "runtime_db", None)


def _remember_correction(agent, memory, params, scope) -> ToolHandlerOutcome:
    from ..memory_store.promotion import (
        materialize_memory_feedback_review,
        register_memory_feedback,
    )

    entry_id, version = params.get("entry_id"), params.get("version")
    verdict, note = params.get("verdict"), params.get("note", "")
    if (params.keys() - {"action", "entry_id", "version", "verdict", "note"}
            or not isinstance(entry_id, str) or not entry_id.strip() or "\0" in entry_id
            or type(version) is not int or not 0 < version < 1 << 63
            or verdict not in _CORRECTION_VERDICTS or not isinstance(note, str)
            or len(note) > _MAX_CONTENT_CHARS):
        return _memory_error(
            "correct 需要有效的 entry_id、正整数 version 和 verdict（wrong/outdated/incomplete/confirmed）。"
            f"可选 note 最多 {_MAX_CONTENT_CHARS} 字，宿主自动登记任务。",
            "TOOL_INVALID_ARGUMENTS",
            hint='请从 remember(action=list) 取得编号和版本，再提交 {"action":"correct",'
                 '"entry_id":"memory-example","version":2,"verdict":"outdated"}。',
            not_started=True,
        )
    note = " ".join(note.split())
    if note and not scan_memory_content(note).safe:
        return _memory_error("note 命中持久记忆的凭据或指令保护。", "MEMORY_INJECTION_BLOCKED",
                             hint="请移除命中的内容后重试，也可仅提交 verdict。", not_started=True)
    if note and not classify_memory_retention(note, []).durable:
        return _memory_error("note 包含临时验证码、解锁码或一次性凭据。", "MEMORY_TRANSIENT_DATA_BLOCKED",
                             hint="请移除敏感说明后重试，也可仅提交 verdict。", not_started=True)

    current = getattr(agent, "_current_run_params", None)
    task_identity = getattr(current, "task_id", "")
    runtime_db = _owner_runtime_db(agent)
    candidates = getattr(agent, "memory_candidates", None)
    if not isinstance(task_identity, str) or not task_identity.strip() or "\0" in task_identity:
        return _memory_error("当前回合缺少宿主任务身份。", "TOOL_UNAVAILABLE",
                             hint="请在有宿主任务绑定的会话重试，工具参数无需提供任务身份。", not_started=True)
    if runtime_db is None or candidates is None:
        return _memory_error("当前 owner 的运行库或候选库不可用。", "MEMORY_SERVICE_UNAVAILABLE",
                             hint="请检查 owner 的运行库和候选库后重试。", not_started=True)

    resolved = _resolved_target(memory, params, action="correct", index=1)
    if isinstance(resolved, ToolHandlerOutcome):
        return resolved
    _, record = resolved
    if scope is not None and not recall.long_term_record_matches_scope(record, scope):
        return _unavailable_target(1)
    try:
        registration = register_memory_feedback(
            runtime_db, record=record, version=version, verdict=verdict, task_identity=task_identity, note=note,
        )
    except RuntimeDatabaseDeferred:
        return _memory_error("owner 运行库正在恢复，尚未提交纠正回执。", "RUNTIME_DB_RECOVERY_DEFERRED",
                             hint="恢复后可使用原参数重试。", not_started=True)
    except (sqlite3.Error, OSError) as exc:
        detail = compact_error_message(exc)
        details: dict[str, object] = {"exception_type": type(exc).__name__, "stage": "persistence"}
        if isinstance(exc, OSError) and exc.errno is not None:
            details["errno"] = exc.errno
        sqlite_code = getattr(exc, "sqlite_errorcode", None)
        if isinstance(sqlite_code, int):
            details["sqlite_errorcode"] = sqlite_code
        if detail:
            details["summary"] = detail
        msg = (
            f"无法确认纠正回执的提交结果（{type(exc).__name__}: {detail}）。"
            if detail
            else f"无法确认纠正回执的提交结果（{type(exc).__name__}）。"
        )
        return _memory_error(
            msg,
            "TOOL_PERSISTENCE_FAILED",
            hint="请先检查 owner 运行库并核对回执状态，再按原参数提交，宿主会按原记录去重。",
            error_details=details,
            next_action="先核对 owner 运行库中的现有回执，再按原参数提交，勿更改参数重复提交。",
        )

    if registration is None:
        return _memory_error(f"展示版本 {version} 已过时，条目当前版本为 {record.version}。",
                             "MEMORY_VERSION_CONFLICT", hint="先用 remember(action=list) 重新核对再提交。",
                             not_started=True)

    receipt, inserted, saved_note, pending, published = registration
    payload: dict[str, object] = {
        "ok": True, "action": "correct", "receipt": receipt, "active_memory_changed": False,
        "replayed": not inserted and receipt["verdict"] == verdict,
        "conflicting_repeat": not inserted and receipt["verdict"] != verdict,
    }
    try:
        if pending:
            if scope is not None:
                frozen = MemoryScope.for_new_observation(json.loads(pending))
                if not scope.allows(frozen.scope_type, frozen.scope_key):
                    return _unavailable_target(1)
            review_id, review_status = materialize_memory_feedback_review(
                runtime_db, candidates, receipt=receipt, note=saved_note, pending=pending,
            )
        elif published:
            try:
                review_status = candidates.get(published).status
            except KeyError:
                review_status = "published"
            review_id = published
        else:
            payload.update(review_status="legacy_scope_unverified",
                           hint="原回执已保留。请核对当前条目范围与版本，必要时在新任务中提交当前版本。")
            return ToolHandlerOutcome("remember", True, json.dumps(payload, ensure_ascii=False))
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        payload["review_status"] = "pending"
        payload["review_error_code"] = "MEMORY_CANDIDATE_WRITE_FAILED"
        payload["hint"] = (f"纠正回执已保存，待审候选写入未确认（{type(exc).__name__}）。"
                           "后台会重试待审登记，也可按原参数补齐。")
    else:
        payload.update(review_candidate_id=review_id, review_status=review_status)
        payload["hint"] = ("已保留原回执，采用首次登记的 verdict 待审。"
                           if payload["conflicting_repeat"] else "纠正回执已登记，未修改正式记忆。")
    return ToolHandlerOutcome("remember", True, json.dumps(payload, ensure_ascii=False))


# LLM: 纯结果投影；只认显式变更事实，PROMOTED也可能只复用引用，历史清理不计本轮正式变更。
# 函数用途: 把新增晋升和既有删除恢复的结构化结果装成统一工具回执。
def _remember_write_result(
    action: str, promotion_results: list[dict[str, object]], *,
    not_started: bool = False, batch_incomplete: bool = False,
) -> ToolHandlerOutcome:
    active_changed = any(item.get("formal_memory_changed") is True
                         for item in promotion_results)
    required_repairs = _remember_required_repairs(promotion_results)
    copy_commands = _remember_copy_commands(promotion_results)
    hint = ("没记上，本次操作尚未写入候选或正式记忆。" if not_started and not _remember_saved(promotion_results) else
            _remember_result_hint(action, active_changed, required_repairs, promotion_results))
    window_conflicts = [item for item in promotion_results if item.get("reason_code") == MEMORY_VALIDITY_CONFLICT]
    if window_conflicts:
        if any(item.get("target_entry_id") for item in window_conflicts):
            hint += " 更新有效期请对原条目用 remember(action=replace)，传入对应 target_entry_id 作为 entry_id 和新的时间区间。"
        else:
            hint += " 原候选的有效期不一致。请核对当前可见条目；已有正式条目时用 remember(action=replace) 更新有效期。"
    if any(item.get("conflicting_entry") for item in promotion_results):
        hint += " 查看冲突项的 conflicting_entry 和 next_call。用户这次说的是更正，就马上照这个再调一次；不是更正就如实告诉用户没记上。"
    if any(item.get("reason_code") in {"TARGET_ENTRY_STALE_OBSERVATION", "TARGET_ENTRY_CONCURRENT_WRITE"}
           for item in promotion_results):
        hint += " 条目期间有更新，已保留较新的值，不要重放旧更正。"
    if batch_incomplete:
        hint += " 其余操作尚未写入候选，请单独重新提交。"
    pending_bindings = [item for item in promotion_results if item.get("project_binding_status") == "pending"]
    if any(item.get("promoted") is True for item in pending_bindings):
        hint += " 有工作区绑定待补写。可重试对应的记忆操作；已提交的正式记忆会去重。"
    if any(item.get("promoted") is not True for item in pending_bindings):
        hint += " 工作区绑定暂时无法核验，对应正式记忆尚未写入。退避结束后可用原参数重试。"
    body: dict[str, object] = {
        "ok": True,
        "saved": not batch_incomplete and _remember_saved(promotion_results),
        "action": action,
        "active_memory_changed": active_changed,
        "results": promotion_results,
        "required_repairs": required_repairs,
        "hint": hint,
    }
    if not_started:
        body["not_started"] = True
    if len(copy_commands) == 1:
        body["copy_command"] = copy_commands[0]
    if copy_commands:
        body["copy_commands"] = copy_commands
    return ToolHandlerOutcome(
        "remember",
        True,
        json.dumps(body, ensure_ascii=False),
    )


# LLM: 仅投影声明字段，不推断来源/范围/主题；batch存在任何非对象元素时整批拒绝，绝不静默过滤。
# 函数用途: 把合法单操作或完整batch统一成操作数组，坏批次交由后续无副作用报错。
def _memory_operations(
    params: dict[str, object],
    action: str,
) -> list[dict[str, object]]:
    if action == "batch":
        raw = params.get("operations")
        if not isinstance(raw, list) or any(not isinstance(item, dict) for item in raw):
            return []
        return [dict(item) for item in raw]
    allowed = {
        "entry_id",
        "version",
        "content",
        "kind",
        "tags",
        "origin",
        "evidence_refs",
        "subject_key",
        "scope",
        "valid_from",
        "valid_until",
    }
    operation = {key: value for key, value in params.items() if key in allowed}
    operation["action"] = action
    return [operation]


# LLM: 整批输入在任何候选写入前完成校验；目标版本属于观察身份，坏批次不得部分落盘。
# 函数用途: 校验操作并构造统一 CandidateObservation；返回工具错误时调用方不得继续写入。
def _prepare_observations(
    agent: object,
    memory: object,
    operations: list[dict[str, object]],
    *, scope=None,
) -> list[CandidateObservation | CommittedRemoval] | ToolHandlerOutcome:
    if not operations:
        return _memory_error("operations 必须是非空数组", "TOOL_INVALID_ARGUMENTS", not_started=True)
    observations: list[CandidateObservation | CommittedRemoval] = []
    for index, operation in enumerate(operations, start=1):
        prepared = _prepare_observation(agent, memory, operation, index=index, scope=scope)
        if isinstance(prepared, ToolHandlerOutcome):
            return prepared
        observations.append(prepared)
    # CandidateService 统一按 target/type/origin/action 赋宿主权限；这里不再按“单条还是
    # batch”复制第二套策略，模型也没有 promotion_mode 输入字段。
    return observations


# LLM: 精确目标提供范围和版本；保留所有声明的工具引用与缺失标记，不能用一条用户消息洗白其它来源。
# 函数用途: 绑定真实目标与全部证据；缺失声明按条拒绝，不能被用户消息掩盖或连坐合法batch项。
def _prepare_observation(
    agent: object,
    memory: object,
    operation: dict[str, object],
    *,
    index: int,
    scope=None,
) -> CandidateObservation | CommittedRemoval | ToolHandlerOutcome:
    identity = _validated_action_origin(operation, index=index)
    if isinstance(identity, ToolHandlerOutcome):
        return identity
    action, origin = identity
    target_result = _resolved_target(memory, operation, action=action, index=index)
    if isinstance(target_result, ToolHandlerOutcome):
        return _prepare_removal_retry(agent, operation, target_result, index=index, scope=scope)
    entry_id, target = target_result
    if target is not None and scope is not None and not recall.long_term_record_matches_scope(target, scope):
        return _unavailable_target(index)
    # 先核对可见性再报告版本冲突，后续并发变化仍由晋升与正式写入的版本检查拦截。
    version = operation.get("version", target.version if target is not None else None)
    if "version" in operation:
        if action != "replace" or type(version) is not int or not 0 < version < 1 << 63:
            return _memory_error(f"第 {index} 个操作仅 replace 可带原条目的正整数 version。",
                                 "TOOL_INVALID_ARGUMENTS", not_started=True)
        if version != target.version:
            return _memory_error(f"第 {index} 个操作没记上，期间有更新，已保留较新的值。",
                                 "MEMORY_VERSION_CONFLICT", not_started=True,
                                 hint='请先调 remember {"action":"list"} 核对最新内容，不要重放旧更正。')
    body = _validated_candidate_body(operation, target, action=action, index=index)
    if isinstance(body, ToolHandlerOutcome):
        return body
    content, _tags = body
    domain = _validated_domain_fields(agent, operation, target, index=index)
    if isinstance(domain, ToolHandlerOutcome):
        return domain
    from ..memory_store.learning_source_authority import remember_source_projection

    provenance = _observation_provenance(agent, operation, origin=origin, content=content,
                                         project=domain.scope.scope_type == "project" and action != "remove")
    observation_id = _observation_id(
        provenance=provenance,
        domain=domain,
        action=action,
        entry_id=entry_id,
        content=content,
    )
    return CandidateObservation(
        candidate_type={"fact": "long_term_fact", "event": "event", "project": "project"}[
            domain.kind
        ],
        content=content,
        subject_key=domain.subject_key,
        scope=domain.scope,
        origin=origin,
        evidence_refs=provenance.evidence_refs,
        source_message_refs=provenance.message_refs,
        source_tool_refs=provenance.tool_refs,
        source_task_ids=(provenance.task_id,) if provenance.task_id else (),
        source_run_ids=(provenance.run_id,) if provenance.run_id else (),
        valid_from=str(operation.get("valid_from") or "").strip(),
        valid_until=str(operation.get("valid_until") or "").strip(),
        confidence={"user_explicit": 1.0, "tool_verified": 1.0, "model_inferred": 0.5}[origin],
        proposed_action=action,
        target_entry_id=entry_id,
        promotion_target="long_term",
        observation_id=observation_id,
        target_entry_version=version,
        learning_source=remember_source_projection(agent, provenance.message_refs, provenance.tool_refs),
    )


# LLM: Action and origin are explicit enums; no default or content inference can acquire fact
# authority.
# 函数用途: 校验一个 remember 操作的控制字段。
def _validated_action_origin(
    operation: dict[str, object],
    *,
    index: int,
) -> tuple[str, str] | ToolHandlerOutcome:
    action = str(operation.get("action") or "").strip().lower()
    if action not in _MEMORY_ACTIONS:
        return _memory_error(
            f"第 {index} 个操作的 action 必须是 add/replace/remove",
            "TOOL_INVALID_ARGUMENTS",
            not_started=True,
        )
    origin = str(operation.get("origin") or "").strip().lower()
    if origin not in _MEMORY_ORIGINS:
        return _memory_error(
            f"第 {index} 个操作缺少有效 origin",
            "TOOL_INVALID_ARGUMENTS",
            hint="必须显式使用 user_explicit/tool_verified/model_inferred。",
            not_started=True,
        )
    return action, origin


# LLM: Replace/remove resolve exactly one active entry_id and never search by subject, text, or
# timestamp.
# 函数用途: 校验目标编号并读取正式记录。
def _resolved_target(
    memory: object,
    operation: dict[str, object],
    *,
    action: str,
    index: int,
) -> tuple[str, object | None] | ToolHandlerOutcome:
    entry_id = str(operation.get("entry_id") or "").strip()
    if action not in {"replace", "remove", "correct"}:
        return entry_id, None
    if not entry_id:
        return _memory_error(
            f"第 {index} 个操作缺少 entry_id",
            "TOOL_INVALID_ARGUMENTS",
            hint="先 action=list 取得稳定 entry_id。",
            not_started=True,
        )
    try:
        target = next(iter(memory.read_ids([entry_id])), None)
    except (OSError, ValueError, RuntimeError) as exc:
        return _formal_read_error(exc)
    if target is None:
        return _unavailable_target(index)
    return entry_id, target


def _unavailable_target(index: int) -> ToolHandlerOutcome:
    # 当前范围外与不存在的编号返回同一回执，不能让调用方探测其它项目的条目。
    return _memory_error(
        f"第 {index} 个操作的 entry_id 在当前可见记忆中不存在。",
        "MEMORY_ENTRY_NOT_FOUND",
        hint="用 remember(action=list) 核对当前空间可见的 entry_id。",
        not_started=True,
    )


# LLM: Content is bounded by the shared threat and transient-credential guards before any
# CandidateService mutation occurs.
# 函数用途: 选择 add/replace/remove 正文并验证可进入候选。
def _validated_candidate_body(
    operation: dict[str, object],
    target: object | None,
    *,
    action: str,
    index: int,
) -> tuple[str, list[str]] | ToolHandlerOutcome:
    content = (
        str(getattr(target, "content", "") or "").strip()
        if action == "remove"
        else str(operation.get("content") or "").strip()
    )
    if not content:
        return _memory_error(f"第 {index} 个操作缺少 content", "TOOL_INVALID_ARGUMENTS", not_started=True)
    tags = _normalize_tags(operation.get("tags"))
    scan = scan_memory_content(content)
    if not scan.safe:
        return _memory_error(scan.reason(), "MEMORY_INJECTION_BLOCKED", not_started=True)
    if not classify_memory_retention(content, tags).durable:
        return _memory_error(
            "内容含临时验证码、解锁码或一次性凭据，不能进入长期候选。",
            "MEMORY_TRANSIENT_DATA_BLOCKED",
            not_started=True,
        )
    return content, tags


# LLM: Subject, kind, and scope are validated as one domain identity; exact targets supply their
# existing identity and additions must declare it.
# 类用途: 保存 remember 候选的主题、类型与适用范围。
@dataclass(frozen=True)
class _MemoryDomainFields:
    subject_key: str
    kind: str
    scope: MemoryScope


# LLM: 替换/删除不能改变目标范围或主题；临时范围须显式期限，会话范围寿命仅由宿主线程管理。
# carries an explicit expiry, while session scope lifetime is exclusively host/thread-owned.
# 函数用途: 校验候选的 subject_key、kind 和 scope。
def _validated_domain_fields(
    agent: object,
    operation: dict[str, object],
    target: object | None,
    *,
    index: int,
) -> _MemoryDomainFields | ToolHandlerOutcome:
    attributes = getattr(target, "attributes", {}) if target is not None else {}
    attributes = attributes if isinstance(attributes, dict) else {}
    subject_key = str(operation.get("subject_key") or "").strip()
    if target is not None:
        resolved = _target_subject(subject_key, attributes)
        if isinstance(resolved, ToolHandlerOutcome):
            return resolved
        subject_key = resolved
    kind = str(operation.get("kind") or getattr(target, "kind", "fact") or "fact").strip()
    if kind not in _MEMORY_KINDS:
        return _memory_error(
            f"第 {index} 个操作的 kind 必须是 fact/event/project；lesson 走 lesson 候选链。",
            "TOOL_INVALID_ARGUMENTS",
            not_started=True,
        )
    if not subject_key and kind != "event":
        return _memory_error(
            f"第 {index} 个操作缺少稳定 subject_key",
            "TOOL_INVALID_ARGUMENTS",
            hint='先调 remember {"action":"list"} 核对已有主题。更正用原 entry_id 和 action=replace，新增请填稳定 subject_key。',
            not_started=True,
        )
    try:
        scope = _operation_scope(
            agent,
            operation,
            target_attributes=attributes,
        )
    except ValueError as exc:
        return _memory_error(
            str(exc),
            "TOOL_INVALID_ARGUMENTS",
            hint=_remember_scope_repair_hint(),
            not_started=True,
        )
    if scope.scope_type == "temporary" and not str(operation.get("valid_until") or "").strip():
        return _memory_error("temporary scope 必须提供 valid_until。", "TOOL_INVALID_ARGUMENTS", not_started=True)
    if scope.scope_type == "session" and any(
        str(operation.get(field) or "").strip()
        for field in ("valid_from", "valid_until")
    ):
        return _memory_error(
            "session scope 的生效与失效由当前真实会话决定，不能填写 valid_from/valid_until。",
            "TOOL_INVALID_ARGUMENTS",
            hint="移除 valid_from/valid_until 后重试；需要按时间过期时使用 temporary scope。",
            not_started=True,
        )
    from .memory_tool_recovery import validate_operation_times

    time_error = validate_operation_times(operation, index=index)
    if time_error is not None:
        return time_error
    return _MemoryDomainFields(subject_key, kind, scope)


# LLM: A target lacking migrated subject identity cannot be safely replaced, and a caller cannot
# relabel it by supplying a different subject.
# 函数用途: 从正式目标解析不可变 subject_key。
def _target_subject(
    requested: str,
    attributes: dict[str, object],
) -> str | ToolHandlerOutcome:
    authoritative = str(attributes.get("subject_key") or "").strip()
    if not authoritative:
        return _memory_error(
            "旧条目缺少 subject_key，必须先运行 memory migrate。",
            "MEMORY_LEGACY_ENTRY_REQUIRES_MIGRATION",
            not_started=True,
        )
    if requested and requested != authoritative:
        return _memory_error(
            "subject_key 与 entry_id 的正式记录不一致。",
            "MEMORY_TARGET_SCOPE_MISMATCH",
            not_started=True,
        )
    return authoritative


# LLM: Provenance contains only current typed runtime IDs and canonical message/tool refs; it
# never scans prior text for a plausible source.
# 类用途: 保存一条 remember observation 的来源引用。
@dataclass(frozen=True)
class _ObservationProvenance:
    request_id: str
    task_id: str
    run_id: str
    evidence_refs: tuple[dict[str, object], ...]
    message_refs: tuple[dict[str, object], ...]
    tool_refs: tuple[dict[str, object], ...]


# LLM: 用户来源仅从当前真实消息补证；任何origin声明的工具句柄都完整解析，成功状态交准入门核验。
# 函数用途: 构造用户消息和工具来源，不因origin丢弃额外证据。
def _observation_provenance(
    agent: object,
    operation: dict[str, object],
    *,
    origin: str,
    content: str,
    project: bool = False,
) -> _ObservationProvenance:
    message_refs: tuple[dict[str, object], ...] = ()
    tool_refs: tuple[dict[str, object], ...] = ()
    if origin == "user_explicit":
        message_ref = _current_user_message_ref(agent, content)
        message_refs = (message_ref,) if message_ref else ()
    tool_refs = tuple(_current_tool_evidence_refs(agent, _normalize_refs(operation.get("evidence_refs"))))
    current = getattr(agent, "_current_run_params", None)
    request_id = str(getattr(current, "request_id", "") or "").strip()
    task_id = str(getattr(current, "task_id", "") or "").strip()
    run_id = str(getattr(current, "run_id", "") or "").strip()
    generic_refs = (({"ref_id": request_id, "kind": "request"},) if request_id else ())
    if project:
        from ..agent_core.runtime.loop_support import frozen_workspace_ref

        workspace = frozen_workspace_ref(current)
        if workspace is not None:
            generic_refs = (*generic_refs, {"kind": "workspace_binding", "ref_id": workspace.workspace_ref,
                                           "root": str(workspace.root), "root_identity": list(workspace.root_identity)})
    return _ObservationProvenance(
        request_id,
        task_id,
        run_id,
        generic_refs,
        message_refs,
        tool_refs,
    )


# LLM: Replace/remove inherit typed scope only from the exact formal target. A missing scope on
# add is host-bound to this owner's fixed personal key, matching 长期助手/通道运行时's profile-owned
# memory namespace; dynamic company/project/session keys remain explicit and strictly typed.
# 函数用途: 新增未写范围时安全落到当前用户 personal；非个人范围仍校验 typed key，替换/删除继承正式记录。
def _operation_scope(
    agent: object,
    operation: dict[str, object],
    *,
    target_attributes: dict[str, object],
) -> MemoryScope:
    requested = operation.get("scope")
    if target_attributes:
        authoritative = MemoryScope(
            str(target_attributes.get("scope_type") or ""),
            str(target_attributes.get("scope_key") or ""),
            str(target_attributes.get("applies_when") or ""),
            str(target_attributes.get("excludes_when") or ""),
        )
        authoritative = MemoryScope.from_value(authoritative)
        if requested not in (None, "") and MemoryScope.from_value(requested) != authoritative:
            raise ValueError("scope 与 entry_id 的正式记录不一致。")
        return authoritative
    if requested in (None, ""):
        return MemoryScope("personal", "personal")
    if isinstance(requested, dict):
        scope_type = str(requested.get("scope_type") or "").strip().lower()
        scope_key = str(requested.get("scope_key") or "").strip()
        applies_when = str(requested.get("applies_when") or "").strip()
        excludes_when = str(requested.get("excludes_when") or "").strip()
        if scope_type == "personal":
            if scope_key and scope_key != "personal":
                raise ValueError("personal scope_key 必须省略或等于 'personal'")
            return MemoryScope("personal", "personal", applies_when, excludes_when)
        if scope_type == "session":
            current_key = _current_session_scope_key(agent)
            if scope_key:
                from ..memory_store.scope_contract import canonical_scope_key

                if canonical_scope_key("session", scope_key) != current_key:
                    raise ValueError("session scope 只能绑定当前真实会话，不能指定其它 session")
            return MemoryScope("session", current_key, applies_when, excludes_when)
    return MemoryScope.for_new_observation(requested)


# LLM: Current-session memory authority comes only from typed run attributes established by the
# Gateway/conversation runtime. User prose and model-provided aliases such as "current" never
# select a session, and a missing runtime identity fails closed.
# 函数用途: 把当前结构化 thread/session 身份变成规范 session scope key，供同会话记忆写入与召回共用。
def _current_session_scope_key(agent: object) -> str:
    current = getattr(agent, "_current_run_params", None)
    attrs = getattr(current, "task_attributes", None)
    attrs = attrs if isinstance(attrs, dict) else {}
    session_id = str(
        attrs.get("session_id") or attrs.get("conversation_thread_id") or ""
    ).strip()
    if not session_id:
        raise ValueError("当前运行缺少可验证的 session 身份，不能写 session scope")
    from ..memory_store.scope_contract import canonical_scope_key

    return canonical_scope_key("session", session_id)


# LLM: Scope repair text is only a model-facing correction hint. The host still validates the
# structured scope and never derives owner identity or write authority from this prose.
# 函数用途: 范围参数不合法时明确告诉模型个人记忆可省略 scope，避免拿用户 ID 反复猜内部键。
def _remember_scope_repair_hint() -> str:
    return (
        "个人记忆请省略 scope；当前会话记忆只写 "
        '{"scope_type":"session"}，两者身份都由宿主绑定；'
        "session 不填写 valid_from/valid_until；其余范围须带 typed scope_key：global 写 \"global\"，"
        "项目写 \"project:<id>\"（公司/任务类型/临时范围同理）；范围按事实本身选，不要改存 personal。"
    )


# LLM: user_explicit evidence resolves the exact current Gateway request in ConversationStore, never a text search guess.
#   从会话末尾按页倒读（每页按请求分组收齐，最多 _USER_EVIDENCE_MAX_PAGES_COUNT 页），不再整段读取会话；
#   读到比命中行更早的其它行即可确认本请求的用户行已读全。读错、超出页数或命中不唯一都返回空，交原缺证据处理。
# 函数用途: 生成可由 PromotionService 回查的当前用户消息引用；缺失或不唯一时返回空。
def _current_user_message_ref(agent: object, candidate_content: str) -> dict[str, object] | None:
    current = getattr(agent, "_current_run_params", None)
    attrs = getattr(current, "task_attributes", None)
    attrs = attrs if isinstance(attrs, dict) else {}
    thread_id = str(attrs.get("conversation_thread_id") or "").strip()
    request_id = str(getattr(current, "request_id", "") or "").strip()
    store = getattr(agent, "conversation_store", None)
    reader = getattr(getattr(store, 'messages', None), 'history_page_report', None)
    if not thread_id or not request_id or not callable(reader):
        return None
    matches = _request_user_rows(reader, thread_id, request_id)
    if matches is None or len(matches) != 1:
        return None
    message = matches[0]
    content = str(getattr(message, "content", "") or "")
    if not content:
        return None
    redacted_content = redact_memory_quote(content)
    quote = (
        candidate_content
        if candidate_content and candidate_content in redacted_content
        else redacted_content[:300]
    )
    return {
        "message_id": str(getattr(message, "message_id", "") or ""),
        "thread_id": thread_id,
        "role": "user",
        "quote": quote[:300],
        "content_hash": "sha256:"
        + hashlib.sha256(content.encode("utf-8", "replace")).hexdigest(),
    }


# 函数用途: 判断一条会话行是否是当前 Gateway 请求的用户原话。
def _is_request_user_row(row: object, request_id: str) -> bool:
    metadata = getattr(row, "metadata", None)
    metadata = metadata if isinstance(metadata, dict) else {}
    return (str(getattr(row, "role", "") or "") == "user"
            and str(metadata.get("gateway_request_id") or "") == request_id)


# LLM: 只按结构化 role 与 gateway_request_id 匹配，不看正文；页读错误、异常或页数用尽仍未确认时返回 None。
# 函数用途: 从会话末尾有界倒读，收集当前请求的全部用户行。
def _request_user_rows(reader, thread_id: str, request_id: str) -> list[object] | None:
    matches: list[object] = []
    before = None
    for _page_number in range(_USER_EVIDENCE_MAX_PAGES_COUNT):
        try:
            page = reader(thread_id, before=before, limit=_USER_EVIDENCE_PAGE_ROWS)
        except Exception:
            return None
        if getattr(page, "errors", ()):
            return None
        rows = tuple(getattr(page, "rows", ()) or ())
        matches.extend(row for row in rows if _is_request_user_row(row, request_id))
        older_than_match = bool(matches and rows and not _is_request_user_row(rows[0], request_id))
        if older_than_match or int(getattr(page, "before", 0) or 0) <= 0:
            return matches
        before = int(page.before)
    return None


# LLM: 无法解析的声明只存去内容化标识，不伪造operation；准入门与晋升verifier均不能据此取得成功证据。
# 函数用途: 为缺失工具引用保留明确拒绝标记，不泄露原始句柄文字。
def _unresolved_tool_ref(handle: str) -> dict[str, object]:
    return {"kind": "unresolved_tool", "ref_id": "unresolved-tool-" + hashlib.sha256(handle.encode()).hexdigest()}


# LLM: 当前typed工具记录逐项解析；缺失声明保留无权威标记，使准入门按条拒绝但不连坐合法batch项。
# 函数用途: 生成规范工具引用和明确未解析标记，防止静默剔除后洗白。
def _current_tool_evidence_refs(
    agent: object,
    requested_refs: list[str],
) -> list[dict[str, object]]:
    if not requested_refs:
        return []
    current_loop = getattr(agent, "_current_tool_loop_params", None)
    archive = getattr(current_loop, "archive_tool_calls", None)
    if not isinstance(archive, list):
        return [_unresolved_tool_ref(ref) for ref in requested_refs]
    current = getattr(agent, "_current_run_params", None)
    default_run_id = str(getattr(current, "run_id", "") or "").strip()
    owner_id = str(getattr(getattr(agent, "home_paths", None), "owner_id", "") or "").strip()
    found: list[dict[str, object]] = []
    unresolved = set(requested_refs)
    for record in archive:
        if not isinstance(record, dict):
            continue
        operation = record.get("operation")
        operation = operation if isinstance(operation, dict) else {}
        identifiers = {
            str(value).strip()
            for value in (
                record.get("call_id"),
                record.get("scoped_call_id"),
                record.get("operation_id"),
                operation.get("operation_id"),
                record.get("artifact_ref"),
                record.get("effect_source_ref"),
            )
            if str(value or "").strip()
        }
        if not identifiers.intersection(requested_refs):
            continue
        operation_id = str(record.get("operation_id") or operation.get("operation_id") or "").strip()
        run_id = str(record.get("run_id") or default_run_id).strip()
        if not owner_id or not run_id or not operation_id:
            continue
        ref: dict[str, object] = {
            "owner_id": owner_id,
            "run_id": run_id,
            "operation_id": operation_id,
            "tool": str(record.get("tool") or record.get("name") or ""),
        }
        for key in ("call_id", "artifact_ref", "effect_source_ref"):
            value = str(record.get(key) or "").strip()
            if value:
                ref[key] = value
        found.append(ref)
        unresolved.difference_update(identifiers)
    found.extend(_unresolved_tool_ref(ref) for ref in sorted(unresolved))
    unique: dict[str, dict[str, object]] = {}
    for item in found:
        unique[json.dumps(item, ensure_ascii=False, sort_keys=True)] = item
    return list(unique.values())


# LLM: 观察身份绑定宿主规范证据，不含batch位置、引用别名或目标版本；变更提案换措辞也不是新证据。
#   缺证据时仅以请求隔离无权威的草案，正式晋升仍须验证证据；新增事实保留各自语义身份。
# 函数用途: 为 remember 生成不可借重放刷新目标版本的观察编号。
def _observation_id(
    *,
    provenance: _ObservationProvenance,
    domain: _MemoryDomainFields,
    action: str,
    entry_id: str,
    content: str,
) -> str:
    material = json.dumps(
        {
            "sources": _canonical_observation_sources(provenance),
            "subject_key": domain.subject_key if action == "add" else "",
            "scope": domain.scope.to_dict() if action == "add" else {},
            "kind": domain.kind if action == "add" else "",
            "action": action,
            "entry_id": entry_id,
            "content_hash": hashlib.sha256(content.encode("utf-8", "replace")).hexdigest() if action == "add" else "",
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return "remember-observation-" + hashlib.sha256(material.encode()).hexdigest()[:24]


# LLM: message/thread及owner/run/operation是权威身份；quote/hash和call/artifact别名变化不产生新观察。
# 函数用途: 将已由宿主解析的证据引用去重排序，供观察身份稳定绑定。
def _canonical_observation_sources(provenance: _ObservationProvenance) -> list[tuple[str, ...]]:
    sources = {("message", str(ref["thread_id"]), str(ref["message_id"]))
               for ref in provenance.message_refs}
    sources.update(("tool", str(ref["owner_id"]), str(ref["run_id"]), str(ref["operation_id"]))
                   for ref in provenance.tool_refs if ref.get("kind") != "unresolved_tool")
    sources.update(("unresolved_tool", str(ref["ref_id"])) for ref in provenance.tool_refs
                   if ref.get("kind") == "unresolved_tool")
    return sorted(sources) if sources else [("request", provenance.request_id)]


def _formal_read_error(exc: Exception) -> ToolHandlerOutcome:
    # 读库出错不能充当条目不存在的证据或启动旧删除收尾，也不暴露异常中的原私密正文。
    if isinstance(exc, ValueError) and str(exc) == "MEMORY_AUTHORITY_INCOMPLETE":
        # 有界读取没覆盖全库（读索引还在重建）同样不算条目不存在；稍后重试即可，不改走全量读取。
        return _memory_error(
            "正式记忆条目较多且读索引尚未重建完成，本次有界读取未覆盖全库，尚未核实条目或执行变更。",
            "MEMORY_AUTHORITY_UNREADABLE",
            hint="稍后重试即可，后台维护会补齐读索引。",
            not_started=True,
        )
    return _memory_error(
        f"正式记忆库读取失败（{type(exc).__name__}），尚未核实条目或执行变更。",
        "MEMORY_AUTHORITY_UNREADABLE",
        hint="请由当前用户核对长期记忆库的读取权限与完整性。恢复读取后先执行 remember(action=list)，再核对目标编号。",
        not_started=True,
    )


# LLM: Listing reads only active long_term authority; candidates, ops and daily never appear here.
#   先按当前范围过滤再分页（每页至多 _MEMORY_LIST_PAGE_ENTRIES 条，按 entry_id 排序），不读全库；
#   一页装得下时回执与旧版相同，只有还有更多时才加 next_cursor 和续页提示。
# 函数用途: 返回一页正式长期记忆及其稳定编号、版本和结构化范围。
def _memory_list_result(memory: object, scope=None, *, cursor: str = "",
                        runtime_db=None) -> ToolHandlerOutcome:
    def visible(record: object) -> bool:
        return scope is None or recall.long_term_record_matches_scope(record, scope)

    try:
        records, next_cursor = memory.list_page(after_id=cursor, limit=_MEMORY_LIST_PAGE_ENTRIES, predicate=visible)
    except (OSError, ValueError, RuntimeError) as exc:
        return _formal_read_error(exc)
    from ..memory_store.promotion import project_memory_feedback_hints

    entries = [_memory_record_payload(record) for record in records]
    payload: dict[str, object] = {"ok": True, "action": "list", "entries": entries}
    if unavailable := project_memory_feedback_hints(runtime_db, entries):
        payload["feedback_status"] = unavailable
    if next_cursor:
        payload["next_cursor"] = next_cursor
        payload["hint"] = (
            "本页之后还有正式长期记忆；需要时用 "
            f'{{"action":"list","cursor":"{next_cursor}"}} 继续翻页，不要据本页判断某条不存在。'
        )
    return ToolHandlerOutcome("remember", True, json.dumps(payload, ensure_ascii=False))


# LLM: Public list payload exposes formal content but not internal candidate/status history.
# 函数用途: 将一条正式长期记忆转换成 remember list 的业务结果。
def _memory_record_payload(record: object) -> dict[str, object]:
    attributes = getattr(record, "attributes", None)
    attributes = attributes if isinstance(attributes, dict) else {}
    return {
        "entry_id": str(getattr(record, "entry_id", "") or ""),
        "version": int(getattr(record, "version", 1) or 1),
        "content": str(getattr(record, "content", "") or ""),
        "kind": str(getattr(record, "kind", "fact") or "fact"),
        "tags": list(getattr(record, "tags", None) or []),
        "subject_key": str(attributes.get("subject_key") or ""),
        "scope": {
            "scope_type": str(attributes.get("scope_type") or "legacy"),
            "scope_key": str(attributes.get("scope_key") or "legacy"),
            "applies_when": str(attributes.get("applies_when") or ""),
            "excludes_when": str(attributes.get("excludes_when") or ""),
        },
        "created_at": float(getattr(record, "created_at", 0.0) or 0.0),
        "updated_at": float(getattr(record, "updated_at", 0.0) or 0.0),
        "expires_at": float(getattr(record, "expires_at", 0.0) or 0.0),
    }


# LLM: Tool errors carry stable codes; no caller should parse the Chinese message for control flow.
# 函数用途: 构造 remember 的统一结构化失败结果。
def _memory_error(
    message: str,
    code: str,
    *,
    hint: str = "",
    not_started: bool = False,
    error_details: dict[str, object] | None = None,
    next_action: str = "",
) -> ToolHandlerOutcome:
    payload = {"error": message}
    if hint:
        payload["hint"] = hint
    return ToolHandlerOutcome(
        "remember",
        False,
        json.dumps(payload, ensure_ascii=False),
        error_code=code,
        # not_started=已证明未触发副作用：coordinator 据此归 FAILED 而非 UNKNOWN，
        # 让模型对确定性失败可以修正重试；只有候选写入失败（可能部分写入）不标。
        effect_outcome="not_started" if not_started else "",
        next_action=next_action or hint,
        result_envelope={"error_details": dict(error_details)} if error_details else {},
    )


# LLM: Each remember result must expose the host-resolved recall boundary beside the physical
# promotion result. The canonical store name must never be interpreted as cross-session scope.
# 函数用途: 给一条晋升结果补上正式记忆的真实召回范围，避免模型把统一落库误说成跨会话长期记忆。
def _promotion_result_with_scope(
    payload: dict[str, object],
    candidate: object,
) -> dict[str, object]:
    result = dict(payload)
    raw_scope = getattr(candidate, "scope", None)
    scope = dict(raw_scope) if isinstance(raw_scope, dict) else {}
    scope_type = str(scope.get("scope_type") or "").strip().lower()
    recall_policy = {
        "session": "current_session_only",
        "personal": "same_owner_across_sessions",
        "project": "matching_project_only",
        "company": "matching_company_only",
        "global": "matching_global_scope",
        "temporary": "matching_temporary_scope",
    }.get(scope_type, "matching_typed_scope")
    result["memory_scope"] = {
        "scope_type": scope_type,
        "scope_key": str(scope.get("scope_key") or ""),
        "automatic_recall": recall_policy,
        "storage_authority": "canonical_formal_memory",
    }
    candidate_id = str(result.get("candidate_id") or getattr(candidate, "candidate_id", "") or "").strip()
    if str(result.get("reason_code") or "") == "REVIEW_REQUIRED" and candidate_id and not any(ch.isspace() for ch in candidate_id):
        result["copy_command"] = f"/memory candidates preview {candidate_id}"
    return result


def _remember_copy_commands(promotion_results: list[dict[str, object]]) -> list[str]:
    commands: list[str] = []
    seen: set[str] = set()
    for item in promotion_results:
        if not isinstance(item, dict):
            continue
        command = str(item.get("copy_command") or "").strip()
        if not command and str(item.get("reason_code") or "") == "REVIEW_REQUIRED":
            candidate_id = str(item.get("candidate_id") or "").strip()
            if candidate_id and not any(ch.isspace() for ch in candidate_id):
                command = f"/memory candidates preview {candidate_id}"
                item["copy_command"] = command
        if command and command not in seen:
            seen.add(command)
            commands.append(command)
    return commands


# 正式操作完成码包括新提交、幂等命中和已提交删除的隐私清理完成；候选写入本身不算保存。
_SAVED_REASON_CODES = frozenset({"PROMOTED", "ALREADY_PROMOTED", "REMOVE_CLEANUP_RECOVERED"})


# LLM: saved 只看每条结果的结构化 reason_code：正式操作已提交且所需清理完成才算 true。
#   "ok" 只表示这次调用跑完了（候选也算副作用），不表示记住了；learnpack 生产复测里她看到 ok 就对用户说"已记下来了"，
#   其实记忆因缺证据没生效，所以单独给一个一眼可见的字段。纯函数。
# 函数用途: 判断这次要记的内容是不是全都在正式记忆里了。
def _remember_saved(promotion_results: list[dict[str, object]]) -> bool:
    return bool(promotion_results) and all(
        str(item.get("reason_code") or "") in _SAVED_REASON_CODES for item in promotion_results
    )


# LLM: 提示只解释结构化结果和召回范围，不授予权限；未正式保存必须说明未记上，清理未知不得误报成功。
# promotion result. They are explanation only and never widen machine authority. Every branch
# where something is not in formal memory starts with "没记上" and tells the model not to claim
# it was saved (learnpack production retest: "ok": true was read as "saved").
# 函数用途: 说明正式记忆是否变化及其召回边界；没记上时直说没记上、别对用户说已记下，并要求按结构化修复项重试。
def _remember_result_hint(
    action: str,
    active_changed: bool,
    required_repairs: list[dict[str, object]],
    promotion_results: list[dict[str, object]],
) -> str:
    from .memory_tool_recovery import removal_result_hint

    removal_hint = removal_result_hint(promotion_results)
    if removal_hint:
        return removal_hint
    unsaved = sum(str(item.get("reason_code") or "") not in _SAVED_REASON_CODES for item in promotion_results)
    copy_commands = _remember_copy_commands(promotion_results)
    if active_changed and unsaved:
        suffix = f"；待本人预览确认的候选请发送：{' ； '.join(copy_commands)}" if copy_commands else ""
        repair = "按 required_repairs 补真实来源，" if required_repairs else ""
        return (
            f"部分记上了：有 {unsaved} 条没记上，不要对用户说全部记下了；"
            f"只处理未保存项，{repair}无法处理就如实告诉用户。{suffix}"
        )
    if promotion_results and not unsaved and not active_changed:
        return "这些内容早就在正式记忆里了（这次没有重复写入），可以如实告诉用户已经记着。"
    if active_changed:
        scope_types = {
            str((item.get("memory_scope") or {}).get("scope_type") or "")
            for item in promotion_results
            if isinstance(item.get("memory_scope"), dict)
        }
        if scope_types == {"session"}:
            return (
                "精确证据和安全门已通过，正式记忆已更新；"
                "这些条目只在当前会话自动召回。promoted 仅表示写入权威记忆库，"
                "不表示跨会话生效。"
            )
        if scope_types == {"personal"}:
            return "精确证据和安全门已通过，当前用户的个人正式记忆已按审核结果更新。"
        return (
            "精确证据和安全门已通过，正式记忆已按审核结果及每条 memory_scope 更新；"
            "物理存储位置不扩大自动召回范围。"
        )
    if required_repairs:
        suffix = f"；另有待本人预览确认的候选请发送：{' ； '.join(copy_commands)}" if copy_commands else ""
        return (
            f"没记上（正式记忆没变）：{action} 只记成了候选，不要对用户说“已记下”或“记住了”。"
            f"按 required_repairs 补齐真实来源后重试，不能把缺证据说成等待用户确认；补不了就如实告诉用户没记上。{suffix}"
        )
    if copy_commands:
        return (
            f"没记上（正式记忆没变）：{action} 只记成了候选，不要对用户说“已记下”或“记住了”。"
            f"需要本人确认后才会生效，请先发送 {' ； '.join(copy_commands)} 查看预览，再按预览输出中的确认命令完成提交。"
        )
    return (
        f"没记上（正式记忆没变）：{action} 只记成了候选，不要对用户说“已记下”或“记住了”。"
        + ("" if any(item.get("conflicting_entry") for item in promotion_results) else
           '可在有权的普通会话中调 remember {"action":"list"} 核对正式条目，无法确认就如实告诉用户没记上。')
    )


# LLM: 修复动作只从当前证据原因码投影，不将缺证据误报为待确认；提示和模型重试都不能授予写入权限。
# 函数用途: 为缺失或无效来源生成准确的补证据重试字段。
def _remember_required_repairs(
    promotion_results: list[dict[str, object]],
) -> list[dict[str, object]]:
    repairs: list[dict[str, object]] = []
    seen: set[str] = set()
    for result in promotion_results:
        reason_code = str(result.get("reason_code") or "").strip()
        if reason_code in seen:
            continue
        if reason_code in {"TOOL_EVIDENCE_MISSING", "TOOL_EVIDENCE_NOT_SUCCEEDED"}:
            repairs.append(
                {
                    "reason_code": reason_code,
                    "action": "retry_remember",
                    "required_fields": ["origin", "evidence_refs"],
                    "origin_rule": (
                        "用户亲口提供或明确要求保存时使用 user_explicit，并去掉 evidence_refs，"
                        "自己写的说明不算工具证据；事实来自成功工具结果时使用 tool_verified 并提交精确 evidence_refs。"
                    ),
                }
            )
            seen.add(reason_code)
        elif reason_code in {
            "USER_MESSAGE_EVIDENCE_MISSING",
            "USER_MESSAGE_EVIDENCE_INVALID",
        }:
            repairs.append(
                {
                    "reason_code": reason_code,
                    "action": "retry_remember",
                    "required_fields": ["origin"],
                    "origin_rule": "只有当前真实用户明确提供或要求保存时才能使用 user_explicit。",
                }
            )
            seen.add(reason_code)
    return repairs


# LLM: Tag normalization is display/retrieval metadata only; tags never select scope or authorization.
# 函数用途: 清理空标签并保持原顺序去重。
def _normalize_tags(raw: object) -> list[str]:
    values = raw if isinstance(raw, list) else [raw] if isinstance(raw, str) else []
    return list(dict.fromkeys(str(item).strip() for item in values if str(item).strip()))


# LLM: 工具声明是精确句柄；空白也须进入解析器形成缺失标记，不能静默缩小待核验集合。
# 函数用途: 规范化工具引用并按原顺序去重，但保留空白声明供证据门拒绝。
def _normalize_refs(raw: object) -> list[str]:
    if not isinstance(raw, list):
        return []
    return list(dict.fromkeys(str(item).strip() for item in raw))


_TRANSIENT_CODE_PATTERNS = (
    re.compile(
        r"(?:验证码|校验码|动态码|一次性(?:密码|口令|代码)|临时(?:密码|口令|码)|"
        r"解锁码|卡片密码|登录密码|访问口令|OTP|one[- ]time (?:password|code)|unlock code)"
        r"\s*(?:是|为|[:：=])?\s*[A-Za-z0-9][A-Za-z0-9._-]{3,63}",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:otp|pin|passcode|verification[_ -]?code)\s*[:=]\s*[A-Za-z0-9._-]{4,64}\b",
        re.IGNORECASE,
    ),
)
_TRANSIENT_TAGS = frozenset(
    {"otp", "password", "passcode", "verification-code", "temporary-code", "unlock-code", "secret"}
)


# LLM: Retention classification is a bounded safety guard, not semantic memory importance scoring.
# 类用途: 表示内容是否允许进入长期候选；code 供机器判断，reason 只供说明。
@dataclass(frozen=True)
class MemoryRetentionDecision:
    durable: bool
    code: str
    reason: str

    # LLM: Serialization names are stable tool/test contract fields.
    # 函数用途: 输出可记录的留存裁决。
    def to_dict(self) -> dict[str, object]:
        return {"durable": self.durable, "code": self.code, "reason": self.reason}


# LLM: This guard only rejects explicit credential tags/value patterns; it does not infer long-term value.
# 函数用途: 拒绝一次性凭据进入候选，普通“密码学”讨论不会被误伤。
def classify_memory_retention(
    content: str,
    tags: list[str] | None = None,
) -> MemoryRetentionDecision:
    normalized_tags = {str(item).strip().lower() for item in (tags or []) if str(item).strip()}
    if normalized_tags & _TRANSIENT_TAGS:
        return MemoryRetentionDecision(False, "transient_credential_tag", "标签表明内容是临时凭据")
    if any(pattern.search(str(content or "")) for pattern in _TRANSIENT_CODE_PATTERNS):
        return MemoryRetentionDecision(
            False,
            "transient_credential_pattern",
            "内容包含临时凭据标签和值",
        )
    return MemoryRetentionDecision(True, "durable_candidate", "未命中临时凭据规则")


__all__ = [
    "MemoryRetentionDecision",
    "RememberTool",
    "build_remember_model_spec",
    "classify_memory_retention",
]
