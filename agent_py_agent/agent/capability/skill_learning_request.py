# LLM: 自学习 S3 的触发与请求材料。只看结构化事实决定是否入队：do_save、context_scope、source、tool_rounds；
#   “任务已完成”由调用方（FinalizationService）按 conversation_task_completed 判定后才调用本模块。
#   材料有界且脱敏：用户输入与最终回复各截 3000 字，工具轨迹最多 80 条、参数取模型可见参数并截 300 字，
#   本轮用过的 Skill 只认成功的 skill_search action=get 调用里的 skill_id。不读回复正文做任何机器判断。
#   recalled_memories 只给"让她总结一下"用（自动总结的请求不带）：本轮实际注入的正式记忆，最多 8 条、正文各截 600 字。
#   同步检查 agent_core/_finalization_service.py 与 test_skill_learning*.py。
# 模块用途: 在主代理任务完成收口时，把本轮经历压成一份有界、脱敏的自动总结请求。
from __future__ import annotations

import hashlib
import json

from ..common.log_redaction import redact_sensitive_text, redact_sensitive_value
from .skill_learning_store import (
    REQUEST_SCHEMA_VERSION,
    lesson_candidate_version_ref,
    request_key,
    utc_now,
)

# 学习请求里用户输入/回复的截断字符数。
TEXT_LIMIT_CHARS = 3000
# 工具轨迹最多记录条数。
TRACE_COUNT = 80
# 单条轨迹参数的最大字符数。
TRACE_ARGS_CHARS = 300
# 本轮实际用到的技能 id 最多记录条数。
USED_SKILLS_COUNT = 10
# 用户要求总结时，随材料带上的本轮召回记忆最多条数。
RECALLED_MEMORY_COUNT = 8
# 每条召回记忆正文的截断字符数。
RECALLED_MEMORY_CHARS = 600
_SKILL_TOOL = "skill_search"
_EXCLUDED_SOURCES = frozenset({"background_main_agent"})


# LLM: 全部是结构化判据；子代理（task_local）、后台唤醒/定时/Goal 续跑回合、不落盘的回合和工具轮数不足的回合都不学。
# 函数用途: 判断这次收口是否值得登记学习请求。
def learning_request_eligible(ctx: object, min_tool_rounds: int, *, include_background: bool = False) -> bool:
    from ..assets.mutation_ledger import query_analysis_blocked
    evidence = getattr(ctx, 'tool_runtime_evidence', {}) or {}
    return (
        'query_failed' not in evidence.get('evidence_tags', [])
        and not any(query_analysis_blocked(row) for row in getattr(ctx, 'archive_tool_calls', ()) or ())
        and bool(getattr(ctx, "do_save", False))
        and str(getattr(ctx, "context_scope", "") or "").strip().lower() != "task_local"
        # 后台开关不是来源证明；可信完成只经task_learning_bridge复核后组装同一材料。
        and str(getattr(ctx, "source", "") or "").strip().lower() not in _EXCLUDED_SOURCES
        and int(getattr(ctx, "tool_rounds", 0) or 0) >= max(1, int(min_tool_rounds))
    )


# LLM: 仍须run/request宿主身份；幂等键另绑定task/root、完整脱敏轨迹与显式digest，不同任务不撞键。
# 函数用途: 从收口上下文构造一条学习请求。
def build_learning_request(ctx: object, min_tool_rounds: int, *, include_background: bool = False) -> dict[str, object] | None:
    if not learning_request_eligible(ctx, min_tool_rounds, include_background=include_background):
        return None
    return _learning_request_material(ctx)


def lesson_candidate_request(candidate: object) -> dict[str, object]:
    """纯组装有界脱敏的候选请求；不读取存储、配置或授予入队资格。"""
    cid = str(getattr(candidate, "candidate_id", "") or "").strip()
    content_hash = str(getattr(candidate, "content_hash", "") or "")
    completion_ref = lesson_candidate_version_ref(cid, content_hash)
    rkey = completion_ref[:16]
    scope = dict(getattr(candidate, "scope", None) or {})
    task_ids = [str(item) for item in (getattr(candidate, "source_task_ids", None) or ()) if str(item)]
    run_ids = [str(item) for item in (getattr(candidate, "source_run_ids", None) or ()) if str(item)]
    tool_refs = [ref for ref in (getattr(candidate, "source_tool_refs", None) or ()) if isinstance(ref, dict)]
    tool_parts = [str(ref.get("tool") or ref.get("operation_id") or "").strip() for ref in tool_refs]
    tool_summary = bounded_text(
        ", ".join(part for part in tool_parts if part) or "lesson_candidate", TEXT_LIMIT_CHARS
    )
    subject = str(getattr(candidate, "subject_key", "") or "").strip()
    content = str(getattr(candidate, "content", "") or "")
    prompt_seed = scope.get("applies_when") or (f"{subject}: {content}" if subject else cid)
    raw_source = getattr(candidate, "learning_source", None)
    request = {
        "schema_version": REQUEST_SCHEMA_VERSION,
        "request_key": rkey,
        "request_id": "",
        "run_id": run_ids[0] if run_ids else "",
        "task_id": task_ids[0] if task_ids else "",
        "root_task_id": task_ids[0] if task_ids else "",
        "trajectory_digest": "",
        "thread_id": "",
        "source": "subagent_lesson",
        "tool_rounds": None,
        "created_at": utc_now(),
        "attempts": 0,
        "user_prompt": bounded_text(prompt_seed, TEXT_LIMIT_CHARS),
        "final_response": bounded_text(content, TEXT_LIMIT_CHARS),
        "tool_calls_total": len(tool_refs),
        "trajectory_fingerprint": content_hash,
        "tool_trace": [{"evidence_summary": tool_summary}] if tool_refs else [],
        "used_skill_ids": [],
        "candidate_id": cid,
        "candidate_content_hash": content_hash,
        "lesson_scope": redact_sensitive_value(scope),
        "learning_source": redact_sensitive_value(dict(raw_source)) if isinstance(raw_source, dict) else {},
    }
    request["completion_ref"] = completion_ref
    return request


def _learning_request_material(ctx: object) -> dict[str, object] | None:
    """组装原有界脱敏材料；调用方须已完成普通收口或canonical完成准入，不授予来源权限。"""
    attrs = getattr(ctx, "task_attributes", None)
    attrs = attrs if isinstance(attrs, dict) else {}
    identity = str(getattr(ctx, "run_id", "") or getattr(ctx, "request_id", "") or '').strip()
    if not identity:
        return None
    records = [item for item in (getattr(ctx, "archive_tool_calls", None) or []) if isinstance(item, dict)]
    task = str(getattr(ctx, 'task_id', '') or '')
    root = str(attrs.get('root_task_id') or getattr(ctx, 'root_task_id', '') or '')
    digest = str(getattr(ctx, 'trajectory_digest', '') or attrs.get('trajectory_digest') or '')
    fingerprint = hashlib.sha256(json.dumps(redact_sensitive_value(records), sort_keys=True, default=str).encode()).hexdigest()
    req: dict[str, object] = {
        "schema_version": REQUEST_SCHEMA_VERSION,
        "request_key": request_key(json.dumps([identity, task, root, digest, fingerprint], ensure_ascii=False)),
        "request_id": str(getattr(ctx, "request_id", "") or ""),
        "run_id": str(getattr(ctx, "run_id", "") or ""),
        "task_id": task,
        "trajectory_digest": digest,
        "thread_id": str(attrs.get("conversation_thread_id") or ""),
        "source": str(getattr(ctx, "source", "") or ""),
        "tool_rounds": int(getattr(ctx, "tool_rounds", 0) or 0),
        "created_at": utc_now(),
        "attempts": 0,
        "user_prompt": bounded_text(getattr(ctx, "user_prompt", ""), TEXT_LIMIT_CHARS),
        "final_response": bounded_text(getattr(getattr(ctx, "final_response", None), "text", ""), TEXT_LIMIT_CHARS),
        "tool_calls_total": len(records),
        "root_task_id": root,
        "trajectory_fingerprint": fingerprint,
        "tool_trace": [_trace_entry(item) for item in _sample_learning_trace(records, limit=TRACE_COUNT)],
        "used_skill_ids": used_skill_ids(records),
    }
    cand = getattr(ctx, "candidate_asset", None) or attrs.get("candidate_asset")
    if isinstance(cand, dict):
        req["candidate_asset"] = redact_sensitive_value(cand)
    return req


# LLM: 只投影收尾上下文的 memories（本轮实际注入模型的正式记忆）的编号、种类和先脱敏再截断的正文，有条数与字数上限；
#   只进"让她总结一下"的材料（skill_learning 里用户要求的请求），自动总结的请求与提示词不带。纯函数。
# 函数用途: 取本轮召回的相关记忆，作为用户要求总结时的材料。
def recalled_memories(ctx: object) -> list[dict[str, str]]:
    rows = getattr(ctx, "memories", None)
    return [{"entry_id": str(getattr(row, "entry_id", "") or "")[:120], "kind": str(getattr(row, "kind", "") or "")[:40],
             "content": bounded_text(getattr(row, "content", ""), RECALLED_MEMORY_CHARS)}
            for row in (rows if isinstance(rows, list) else [])[:RECALLED_MEMORY_COUNT]]


# LLM: 先脱敏再截断，保证截断点不会把半个密钥留下；超长时保留开头并加省略标记。
# 函数用途: 把任意文本脱敏并截到上限。
def bounded_text(value: object, limit: int) -> str:
    text = redact_sensitive_text(str(value or "")).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


# LLM: 原始调用顺序不变；头20/尾30优先，中段最多30条围绕错误到成功的转折，余量有界回填；不丢尾部验收。
# 函数用途: 分段抽取长任务轨迹，避免失败前缀吃完全部材料预算。
def _sample_learning_trace(records, *, limit=TRACE_COUNT):
    if len(records) <= limit:
        return records
    head, tail = min(20, limit // 4), min(30, limit // 2)
    selected = set(range(head)) | set(range(len(records)-tail, len(records)))
    pivots = [i for i in range(1, len(records)) if records[i].get('ok') != records[i-1].get('ok')]
    windows = [j for i in reversed(pivots) for j in range(max(head, i-2), min(len(records)-tail, i+3))]
    middle = [*windows, *range(head, len(records)-tail)]
    for index in middle:
        if len(selected) >= limit:
            break
        selected.add(index)
    return [records[index] for index in sorted(selected)]


# LLM: 取模型可见参数及同条证据引用，整体脱敏后截断；引用只作来源，不自动算验证成功。
# 函数用途: 把一条工具归档记录压成轨迹项。
def _trace_entry(record: dict[str, object]) -> dict[str, object]:
    params = record.get("model_parameters")
    if not isinstance(params, dict):
        params = record.get("parameters") if isinstance(record.get("parameters"), dict) else {}
    args = json.dumps(redact_sensitive_value(params), ensure_ascii=False, default=str, sort_keys=True)
    return {
        "round": int(record.get("tool_round") or 0),
        "tool": str(record.get("tool") or "")[:80],
        "ok": record.get("ok") is True,
        "error_code": str(record.get("error_code") or "")[:80],
        "args": bounded_text(args, TRACE_ARGS_CHARS),
        "evidence_refs": redact_sensitive_value(record.get("evidence_refs", []))[:8],
    }


# LLM: 与 skill_search 的 action 默认值一致（有 skill_id 且没写 action 视为 get）；只收成功调用，保持首次出现顺序。
# 函数用途: 找出本轮成功读取过完整正文的 Skill 的 skill_id。
def used_skill_ids(records: list[dict[str, object]]) -> list[str]:
    found: list[str] = []
    for record in records:
        skill_id = _read_skill_id(record)
        if skill_id and skill_id not in found:
            found.append(skill_id)
    return found[:USED_SKILLS_COUNT]


# LLM: 只认成功get，规范回执stable_id/skill_id优于参数别名；JSON结果与字典结果同样处理，绝不读取失败正文。
# 函数用途: 从一条工具记录取出被读取的 skill_id。
def _read_skill_id(record: dict[str, object]) -> str:
    params = record.get("parameters")
    if record.get("tool") != _SKILL_TOOL or record.get("ok") is not True or not isinstance(params, dict):
        return ""
    action = str(params.get("action") or ("get" if params.get("skill_id") else "search")).strip()
    if action != "get":
        return ""
    result = record.get("result", record.get("output", {}))
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            result = {}
    result = result if isinstance(result, dict) else {}
    return str(result.get("stable_id") or result.get("skill_id") or params.get("skill_id") or "").strip()


__all__ = [
    "TEXT_LIMIT_CHARS",
    "bounded_text",
    "build_learning_request",
    "lesson_candidate_request",
    "learning_request_eligible",
    "recalled_memories",
    "used_skill_ids",
]
