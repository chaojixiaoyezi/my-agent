from __future__ import annotations

"""正式 Memory 的结构化 scope 过滤与统一 Prompt 投影记录。"""

# LLM: Recall 只能消费 active long-term、正式 lesson 和正式 HOT；Candidate/Daily/Ops 不得从这里进入 Prompt。
# 模块用途: 从运行时结构化字段解析适用范围，并把三个正式来源投影成同一种 MemoryRecord。

import logging
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from .candidate_models import MemoryCandidate
from .candidate_page_index import CandidateIndexUnavailableError
from .candidates import CandidateStoreCorruptError
from .jsonl import MemoryRecord
from .lessons import (
    HotRuleRecord,
    HotRuleRepository,
    LessonRecord,
    LessonRepository,
    _parse_canonical_lesson_ref,
    hot_records_within_budget,
    lesson_heat_rows,
)
from .operations import memory_content_hash
from .project_bindings import resolve as resolve_project_bindings
from .scope_contract import canonical_scope_key

logger = logging.getLogger(__name__)


# LLM: 活跃范围来自宿主范围和精确项目身份，词面相似度只用于范围内的排序。
# 类用途: 保存本轮允许召回的 scope_type/scope_key 精确集合。
@dataclass(frozen=True)
class MemoryRecallScope:
    keys: tuple[tuple[str, str], ...]
    # 普通对话为兼容召回并入的其它 project 范围（keys 的子集，不是本轮上下文自身范围）；不参与相等比较。
    compat_keys: tuple[tuple[str, str], ...] = field(default=(), compare=False)

    # LLM: personal/global 是 owner 内固定范围；其余范围必须由 task/runtime 的结构化字段显式提供。
    # 函数用途: 从 task_id 和 task_attributes 构造本轮精确适用范围。
    @classmethod
    def from_runtime(
        cls,
        *,
        task_id: str = "",
        task_attributes: Mapping[str, object] | None = None,
    ) -> MemoryRecallScope:
        pairs: list[tuple[str, str]] = [("global", "global"), ("personal", "personal")]
        attrs = task_attributes if isinstance(task_attributes, Mapping) else {}
        _append_runtime_identity(pairs, "project", task_id)
        direct_fields = {
            "company": "company_id",
            "project": "project_id",
            "task_class": "task_class",
            "session": "session_id",
            "temporary": "temporary_scope_key",
        }
        for scope_type, field in direct_fields.items():
            _append_runtime_identity(pairs, scope_type, attrs.get(field))
        _append_declared_scopes(pairs, attrs.get("memory_scope"))
        _append_declared_scopes(pairs, attrs.get("memory_scopes"))
        return cls(tuple(dict.fromkeys(pairs)))

    # LLM: Scope 匹配是精确 typed-key 比较；时间较新、文字相似或模型猜测都不能扩大范围。
    # 函数用途: 判断一个正式记录的 scope 是否适用于本轮。
    def allows(self, scope_type: object, scope_key: object) -> bool:
        pair = (str(scope_type or "").strip().lower(), str(scope_key or "").strip())
        return bool(pair[0] and pair[1] and pair in self.keys)


def dream_relocation_attributes(record: MemoryRecord) -> dict:
    """旧 Dream 记录沿原 USER.md 迁移出处恢复 personal 范围。"""
    attributes = record.attributes if isinstance(record.attributes, dict) else {}
    source = attributes.get("relocated_from")
    if (isinstance(source, str) and source.startswith("USER.md#") and source.removeprefix("USER.md#")
            and attributes.get("scope_type") in (None, "") and attributes.get("scope_key") in (None, "")
            and getattr(record, "source", "") == "user-profile-dream" and getattr(record, "action", "") != "remove"):
        return {**attributes, "scope_type": "personal", "scope_key": "personal"}
    return attributes


def normalize_dream_relocation(record: MemoryRecord) -> MemoryRecord:
    attributes = dream_relocation_attributes(record)
    if attributes is not record.attributes and attributes:
        return replace(record, attributes=attributes)
    return record


def long_term_record_matches_scope(record: MemoryRecord, scope: MemoryRecallScope) -> bool:
    attributes = dream_relocation_attributes(record)
    return scope.allows(attributes.get("scope_type"), attributes.get("scope_key"))


# 这两类回合不读正式长期记忆：子代理 task_local 回合与宿主 control_plane 控制回合（与自动召回原规则相同）。
FORMAL_RECALL_ISOLATED_CONTEXTS = frozenset({"task_local", "control_plane"})


# LLM: 只看结构化 context_scope；自动召回（loop_support）与只读检索工具共用这一判定，改这里两边一起变。
# 函数用途: 判断本轮上下文是不是不读正式长期记忆的隔离回合（子代理 task_local 或 control_plane）。
def is_isolated_recall_context(context_scope: object) -> bool:
    return str(context_scope or "").strip().lower() in FORMAL_RECALL_ISOLATED_CONTEXTS


# LLM: 抑制条件只来自结构化 context_scope 与 owner 记忆总闸 owner_policy.memory_enabled，不解析自然语言；
#   自动召回与 memory_search 工具共用，保证“自动召回不读的回合，模型也查不到”。
# 函数用途: 判断本轮是否必须跳过正式长期记忆读取（隔离回合或 owner 关闭了记忆）。
def formal_recall_suppressed(context_scope: object, owner_policy: object | None) -> bool:
    if is_isolated_recall_context(context_scope):
        return True
    return owner_policy is not None and not bool(getattr(owner_policy, "memory_enabled", True))


# LLM: 自动召回冻结精确范围，显式检索保留项目兼容行为。
def runtime_long_term_scope(
    memory: object,
    *,
    task_id: str = "",
    task_attributes: Mapping[str, object] | None = None,
    business_context: object | None = None,
    memory_recall_scope: MemoryRecallScope | None = None,
    purpose: str = "explicit_recall",
    workspace_root: Path | None = None,
    query: str = "",
) -> MemoryRecallScope:
    from ..conversation.business_contracts import BusinessExecutionContext

    if isinstance(business_context, BusinessExecutionContext):
        # 冻结业务范围不继承普通聊天的全项目兼容召回，也不信模型传来的 scope 列表。
        pairs = [("global", "global"), ("personal", "personal")]
        _append_runtime_identity(pairs, "project", business_context.task_id)
        _append_runtime_identity(pairs, "project", business_context.project_ref)
        return MemoryRecallScope(tuple(dict.fromkeys(pairs)))
    if memory_recall_scope is not None:
        if type(memory_recall_scope) is not MemoryRecallScope:
            raise TypeError('memory_recall_scope 必须是宿主 MemoryRecallScope')
        if purpose != "auto_inject":
            return memory_recall_scope
        compat = set(memory_recall_scope.compat_keys)
        pairs = list(MemoryRecallScope.from_runtime(task_id=task_id).keys)
        pairs.extend(pair for pair in memory_recall_scope.keys if pair not in compat)
        return MemoryRecallScope(tuple(dict.fromkeys(pairs)))
    scope = MemoryRecallScope.from_runtime(task_id=task_id, task_attributes=task_attributes)
    if purpose == "auto_inject":
        if isinstance(task_attributes, Mapping):
            thread_project: list[tuple[str, str]] = []
            _append_runtime_identity(thread_project, "project", task_attributes.get("project_id"))
            if thread_project:
                return scope
        pairs = (*scope.keys, *_automatic_project_pairs(memory, workspace_root, query))
        return MemoryRecallScope(tuple(dict.fromkeys(pairs)))
    try:
        project_pairs = _existing_project_pairs(memory)
    except Exception:
        return scope
    if not project_pairs:
        return scope
    compat = tuple(pair for pair in dict.fromkeys(project_pairs) if pair not in scope.keys)
    return MemoryRecallScope(tuple(dict.fromkeys([*scope.keys, *project_pairs])), compat_keys=compat)


def _automatic_project_pairs(
    memory: object, workspace_root: Path | None, query: str,
) -> tuple[tuple[str, str], ...]:
    # 保留 typed key 与别名的连接符，避免项目键前缀被当成完整词元。
    tokens = set(re.findall(r"\w+(?:[./:-]+\w+)*", query))
    path = getattr(memory, "path", None)
    bound, aliases = "", ()
    if isinstance(path, Path) and path.parts[-3:] == ("memory", "long_term", "memory.jsonl"):
        bound, aliases = resolve_project_bindings(path.parents[2], workspace_root, aliases=tokens)
    pairs: list[tuple[str, str]] = []
    for key in (bound,) if bound else aliases:
        _append_runtime_identity(pairs, "project", key)
    if not bound and any(token.startswith("project:") for token in tokens):
        try:
            for _, key in _existing_project_pairs(memory):
                if key in tokens:
                    _append_runtime_identity(pairs, "project", key)
        except (AttributeError, OSError, RuntimeError, ValueError):
            pass
    return tuple(pairs)


# LLM: 只收窄、不扩大范围：本轮自身范围照常按 typed key 匹配；普通对话兼容并入的其它项目范围，
#   只在查询与条目正文/英文关键词至少共享一个非停用词元（与 BM25 同一分词，停用词沿工具检索既有词表）时入选，
#   免得与查询无关的项目记忆挤进结果。这条兼容规则只用于显式检索；kind 非空时只留 kind 完全相同的条目。
# 函数用途: 生成本轮长期记忆检索的范围判定，兼容并入的项目范围需要查询词面证据。
def runtime_recall_predicate(scope: MemoryRecallScope, query: str, *,
                             kind: str = "") -> Callable[[MemoryRecord], bool]:
    compat = set(scope.compat_keys)
    query_tokens: set[str] = set()
    if compat:
        from ..retrieval.lexical import tokenize
        from ..retrieval.text_vector_cache import index_text
        from ..tooling.models import CHINESE_LOW_SIGNAL_TOKENS, _english_stopwords

        query_tokens = {token for token in tokenize(str(query or ""))
                        if token not in _english_stopwords and token not in CHINESE_LOW_SIGNAL_TOKENS}

    # 函数用途: 判断一条正式长期记录是否进入本次检索候选。
    def matches(record: MemoryRecord) -> bool:
        if not long_term_record_matches_scope(record, scope) or (kind and record.kind != kind):
            return False
        if not compat:
            return True
        attributes = record.attributes if isinstance(record.attributes, dict) else {}
        pair = (str(attributes.get("scope_type") or "").strip().lower(), str(attributes.get("scope_key") or "").strip())
        if pair not in compat:
            return True
        return not query_tokens.isdisjoint(tokenize(index_text(str(getattr(record, "content", "") or ""),
                                                                record.attributes)))

    # The SQL index canonicalizes legacy typed aliases. The predicate still checks the record itself.
    index_scopes = set()
    for raw_kind, key in scope.keys:
        scope_type = str(raw_kind).strip().lower()
        if not scope_type or not key:
            continue
        try:
            index_scopes.add((scope_type, canonical_scope_key(scope_type, key)))
        except ValueError:
            continue
    matches.index_scopes = frozenset(index_scopes)
    return matches


# LLM: 只通过 JsonlMemory 有界 generation-aware scope_pairs 读取项目作用域，禁止退回全库扫描。
# 函数用途: 列出记忆库里实际出现过的 project 范围键。
def _existing_project_pairs(memory: object) -> list[tuple[str, str]]:
    return list(memory.scope_pairs("project"))


# LLM: Routing 的文件读取票据只决定“哪些 lesson 被读过”；仅通过规范 ref 批量直读且保持活跃、同 scope 与稳定顺序。
# 函数用途: 将本轮已成功路由读取且 scope 匹配的活跃 lesson 转成 Prompt MemoryRecord。
def routed_lesson_records(
    repository: LessonRepository,
    *,
    read_paths: Iterable[str],
    scope: MemoryRecallScope,
    stale_days: float = 7.0,
    now: datetime | None = None,
    read_source_candidate: Callable[[str], MemoryCandidate | None] | None = None,
) -> list[MemoryRecord]:
    canonical_paths: list[str] = []
    seen_paths: set[str] = set()
    for raw_path in read_paths:
        text = str(raw_path or "").strip()
        if not text:
            continue
        try:
            _parse_canonical_lesson_ref(text)
        except ValueError:
            continue
        if text not in seen_paths:
            seen_paths.add(text)
            canonical_paths.append(text)
    if not canonical_paths:
        return []
    loaded = _read_lesson_recall_refs(repository, canonical_paths)
    current = now or datetime.now(timezone.utc)
    seen_lessons: set[str] = set()
    selected_lessons: list[LessonRecord] = []
    for lesson in loaded.values():
        if lesson.lesson_id in seen_lessons:
            continue
        if not _lesson_recall_allowed(lesson, scope, current, read_source_candidate):
            continue
        seen_lessons.add(lesson.lesson_id)
        selected_lessons.append(lesson)
    selected_lessons.sort(key=lambda item: (item.subject_key, item.lesson_id))
    records: list[MemoryRecord] = []
    for lesson in selected_lessons:
        content = lesson.content.strip() + _lesson_age_caveat(lesson, current, stale_days)
        records.append(_lesson_memory_record(lesson, content))
    return records


# LLM: HOT 规则及其依赖 lesson 必须先通过有效期、身份、状态和 scope 校验，再按热度分配注入预算。
# 函数用途: 将适用的正式 HOT 短规则转成 Prompt MemoryRecord。
def hot_memory_records(
    hot: HotRuleRepository,
    lessons: LessonRepository,
    *,
    scope: MemoryRecallScope,
    now: datetime | None = None,
    read_source_candidate: Callable[[str], MemoryCandidate | None] | None = None,
) -> list[MemoryRecord]:
    current = now or datetime.now(timezone.utc)
    load_rules = getattr(hot, "list_for_recall", hot.list)
    candidate_rules: list[HotRuleRecord] = []
    refs_to_read: dict[str, None] = {}
    for rule in load_rules():
        try:
            _rel_path, _filename, fragment_id = _parse_canonical_lesson_ref(rule.lesson_ref)
        except ValueError:
            continue
        if fragment_id is not None and fragment_id != rule.lesson_id:
            continue
        if not _formal_record_is_current(rule, current, read_source_candidate):
            continue
        candidate_rules.append(rule)
        refs_to_read[rule.lesson_ref] = None
    if not refs_to_read:
        return []
    lessons_by_ref = _read_lesson_recall_refs(lessons, refs_to_read)
    eligible: list[HotRuleRecord] = []
    for rule in candidate_rules:
        lesson = lessons_by_ref.get(rule.lesson_ref)
        if lesson is None:
            continue
        if lesson.lesson_id != rule.lesson_id:
            logger.warning(
                "LESSON_RECALL_RECORD_SKIPPED ref=%s error=LESSON_HEADER_ID_MISMATCH",
                rule.lesson_ref.partition("#")[0],
            )
            continue
        if _lesson_recall_allowed(lesson, scope, current, read_source_candidate):
            eligible.append(rule)
    if not eligible:
        return []
    selected_rules = hot_records_within_budget(
        eligible, heat_rows=lesson_heat_rows(lessons, [rule.lesson_id for rule in eligible]),
    )
    records: list[MemoryRecord] = []
    for rule in selected_rules:
        lesson = lessons_by_ref[rule.lesson_ref]
        records.append(
            MemoryRecord(
                role="system",
                content=rule.rule,
                kind="hot",
                created_at=_iso_epoch(rule.promoted_at),
                updated_at=_iso_epoch(rule.promoted_at),
                entry_id=rule.hot_id,
                source=f"lesson:{lesson.lesson_id}",
                attributes={
                    "origin": "reviewed",
                    "subject_key": lesson.subject_key,
                    "scope_type": lesson.scope.get("scope_type", ""),
                    "scope_key": lesson.scope.get("scope_key", ""),
                    "authority_ref": rule.lesson_ref,
                },
            )
        )
    return records


def _read_lesson_recall_refs(
    repository: LessonRepository, refs: Iterable[str],
) -> dict[str, LessonRecord]:
    read_refs = getattr(repository, "read_refs_for_recall", repository.read_refs)
    return read_refs(refs)


def _formal_record_is_current(
    record: LessonRecord | HotRuleRecord,
    now: datetime,
    read_source_candidate: Callable[[str], MemoryCandidate | None] | None,
) -> bool:
    valid_from, valid_until = record.valid_from, record.valid_until
    if valid_from is None and valid_until is None and read_source_candidate is not None:
        valid_from, valid_until = _legacy_validity_window(record, read_source_candidate)
    start = _iso_datetime(valid_from)
    end = _iso_datetime(valid_until)
    return ((not valid_from or (start is not None and start <= now))
            and (not valid_until or (end is not None and now < end)))


def _legacy_validity_window(
    record: LessonRecord | HotRuleRecord, read_candidate: Callable[[str], MemoryCandidate | None],
) -> tuple[str, str]:
    if isinstance(record, HotRuleRecord):
        ref, target, content = "memory-hot.md#" + record.hot_id, "hot", record.rule
    else:
        ref, target, content = f"{record.path}#{record.lesson_id}", "lesson", record.content
    if not record.candidate_id:
        return "", ""
    try:
        source = read_candidate(record.candidate_id)
    except KeyError:
        return "", ""
    except InterruptedError:
        raise
    except (OSError, ValueError, CandidateStoreCorruptError, CandidateIndexUnavailableError) as exc:
        logger.debug("LEGACY_MEMORY_VALIDITY_SOURCE_UNAVAILABLE target=%s error=%s", target, type(exc).__name__)
        return "", ""
    if (source is None or source.candidate_id != record.candidate_id
            or source.status != "promoted" or source.promotion_ref != ref
            or source.promotion_target != target or source.content_hash != memory_content_hash(content)):
        return "", ""
    if isinstance(record, HotRuleRecord) and source.target_entry_id != record.lesson_id:
        return "", ""
    return source.valid_from, source.valid_until


def _lesson_recall_allowed(
    lesson: LessonRecord, scope: MemoryRecallScope, now: datetime,
    read_source_candidate: Callable[[str], MemoryCandidate | None] | None,
) -> bool:
    return (
        lesson.status == "active" and _lesson_scope_allowed(lesson, scope)
        and _formal_record_is_current(lesson, now, read_source_candidate)
    )


# LLM: 只接收显式 {scope_type, scope_key} 对象或对象数组，不从任意字符串推断 scope。
# 显式声明与运行时身份共用同一 canonical 合同（raw 归一、task 别名归一到 project、
# 嵌套/空 remainder/固定键错值 fail-closed），不再走弱校验放行坏值。
# 函数用途: 合并调用方声明的附加 Memory 范围。
def _append_declared_scopes(
    pairs: list[tuple[str, str]],
    value: object,
) -> None:
    if isinstance(value, Mapping):
        if "scope_type" in value or "scope_key" in value:
            _append_declared_scope(pairs, value.get("scope_type"), value.get("scope_key"))
            return
        for scope_type, keys in value.items():
            values = keys if isinstance(keys, (list, tuple, set)) else (keys,)
            for scope_key in values:
                _append_declared_scope(pairs, scope_type, scope_key)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _append_declared_scopes(pairs, item)


# LLM: 与写入侧共用 canonical 合同；坏值不扩大召回范围（fail-closed 静默跳过）。
# 函数用途: 将一条显式声明 scope 归一为合法 keys 后追加。
def _append_declared_scope(
    pairs: list[tuple[str, str]],
    scope_type: object,
    scope_key: object,
) -> None:
    from .scope_contract import canonical_scope_key, scope_key_aliases

    kind = str(scope_type or "").strip().lower()
    key = str(scope_key or "").strip()
    if not key:
        return
    try:
        canonical = canonical_scope_key(kind, key)
    except ValueError:
        return  # 嵌套/空 remainder/固定键错值 → fail-closed 不追加
    for alias in scope_key_aliases(kind, canonical):
        _append_scope_pair(pairs, kind, alias)


# LLM: 与写入侧共用 scope-key canonical 合同：raw 与 typed 落到同一键，
# 不再对 typed 值重复加前缀（双前缀身份分裂债务），project 经别名补出 task:<id> 兼容。
# 函数用途: 添加一个运行时身份对应的合法 scope keys。
def _append_runtime_identity(
    pairs: list[tuple[str, str]],
    scope_type: str,
    value: object,
) -> None:
    from .scope_contract import canonical_scope_key, scope_key_aliases

    key = str(value or "").strip()
    if not key:
        return
    try:
        canonical = canonical_scope_key(scope_type, key)
    except ValueError:
        return  # 坏值不扩大召回范围（fail-closed 静默跳过）
    for alias in scope_key_aliases(scope_type, canonical):
        _append_scope_pair(pairs, scope_type, alias)


# LLM: 只接受 Candidate schema 定义的 scope 类型和有限稳定 key；坏值不能扩大成 global。
# 函数用途: 校验并追加一个 scope pair。
def _append_scope_pair(
    pairs: list[tuple[str, str]],
    scope_type: object,
    scope_key: object,
) -> None:
    kind = str(scope_type or "").strip().lower()
    key = str(scope_key or "").strip()
    if kind not in {"global", "personal", "company", "project", "task_class", "session", "temporary"}:
        return
    if not key or len(key) > 160 or any(char.isspace() for char in key):
        return
    if kind == "global" and key != "global":
        return
    pairs.append((kind, key))


# LLM: lesson scope 与 long-term 使用完全相同的 typed matcher，不读取正文里的适用条件。
# 函数用途: 判断正式 lesson 是否适用于本轮。
def _lesson_scope_allowed(lesson: LessonRecord, scope: MemoryRecallScope) -> bool:
    return scope.allows(lesson.scope.get("scope_type"), lesson.scope.get("scope_key"))


# LLM: stale caveat 是非权威提示；它不修改 lesson 文件，也不以文件名猜时间。
# 函数用途: 为陈旧 lesson 增加与当前事实冲突时的优先级说明。
def _lesson_age_caveat(lesson: LessonRecord, now: datetime, stale_days: float) -> str:
    if stale_days <= 0:
        return ""
    updated = _iso_datetime(lesson.updated_at)
    if updated is None:
        return "\n[memory-age-caveat] 该 lesson 更新时间不可验证；与当前事实冲突时以当前事实为准。"
    age_days = max(0, int((now - updated).total_seconds() // 86_400))
    if age_days < stale_days:
        return ""
    return (
        f"\n[memory-age-caveat] 该 lesson 约 {age_days} 天未更新，是历史经验；"
        "与当前代码、文件或工具事实冲突时以当前事实为准。"
    )


# LLM: lesson 的 Prompt 记录只保存短 authority_ref 和 typed scope，不复制候选证据或内部审核字段。
# 函数用途: 构造正式 lesson 的统一 MemoryRecord 投影。
def _lesson_memory_record(lesson: LessonRecord, content: str) -> MemoryRecord:
    return MemoryRecord(
        role="system",
        content=content,
        kind="lesson",
        created_at=_iso_epoch(lesson.created_at),
        updated_at=_iso_epoch(lesson.updated_at),
        entry_id=lesson.lesson_id,
        source=f"candidate:{lesson.candidate_id}",
        attributes={
            "origin": "reviewed",
            "subject_key": lesson.subject_key,
            "scope_type": lesson.scope.get("scope_type", ""),
            "scope_key": lesson.scope.get("scope_key", ""),
            "authority_ref": lesson.path,
        },
    )


# LLM: 持久时间必须带 timezone；坏时间只降为 0，不参与“较新即真实”的判断。
# 函数用途: 解析 ISO 时间供确定性排序和陈旧提示使用。
def _iso_datetime(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or ""))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


# LLM: epoch 仅是排序投影，不能改变正式记录里的原始 ISO 时间。
# 函数用途: 将合法 ISO 时间转换为 Unix 时间戳。
def _iso_epoch(value: object) -> float:
    parsed = _iso_datetime(value)
    return parsed.timestamp() if parsed is not None else 0.0


__all__ = [
    "MemoryRecallScope",
    "hot_memory_records",
    "long_term_record_matches_scope",
    "routed_lesson_records",
    "runtime_recall_predicate",
]
