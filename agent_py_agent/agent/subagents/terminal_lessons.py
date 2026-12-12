"""自然收口、取消与补投共用的直属经验交接，不递归加载下级正文。"""
from __future__ import annotations

import hashlib

from ..contracts.subagent_completion import COMPLETION_LESSON_COUNT, completion_lesson_facts
from .direct_parent_lifecycle import direct_child_scope_matches
from .models import SubAgentTask, task_has_ended_status


def _lesson_key(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()


def terminal_lessons(task: SubAgentTask, lessons: list, children: dict[str, SubAgentTask]) -> dict:
    """只计已知经验条数；未结束、读不到的来源另计，留给点名补读。"""
    own = list(dict.fromkeys(text for value in lessons if isinstance(value, str) and (text := value.strip())))
    merged = own.copy()
    keys = [_lesson_key(text) for text in own]
    seen = set(keys)
    sources = []
    omitted = pending = 0
    truncated = False
    for child_id in dict.fromkeys(task.child_ids):
        child = children.get(child_id)
        if child is not None and not direct_child_scope_matches(task, child):
            continue
        if child is None or not task_has_ended_status(child):
            pending += 1
            sources.append(child_id)
            continue
        source = child.attributes.get("completion_lessons")
        facts = completion_lesson_facts(source)
        if not facts:
            continue
        sources.append(child.id)
        pending += facts.get("lesson_sources_pending", 0)
        omitted += facts.get("lessons_omitted", 0)
        truncated |= facts.get("lessons_truncated") is True
        fingerprints = source.get("lesson_keys")
        for index, text in enumerate(facts["lessons"]):
            key = (fingerprints[index] if isinstance(fingerprints, list) and index < len(fingerprints)
                   and isinstance(fingerprints[index], str) else _lesson_key(text))
            if key in seen:
                continue
            seen.add(key)
            if len(merged) < COMPLETION_LESSON_COUNT:
                merged.append(text)
                keys.append(key)
            else:
                omitted += 1
    if not merged and not pending and not truncated:
        return {}
    payload = {"lessons": merged, "lesson_keys": keys[:COMPLETION_LESSON_COUNT]}
    if sources:
        payload.update(lessons_own_count=len(own), lesson_child_ids=sources)
    if pending:
        payload["lesson_sources_pending"] = pending
    if pending or omitted or truncated:
        payload.update(lessons_total=len(merged) + omitted, lessons_truncated=True)
    return payload


def terminal_snapshot(payload: dict) -> dict:
    """摘要仅用于跨级按完整正文去重，不属于模型可见字段。"""
    preview = completion_lesson_facts(payload)
    if preview:
        preview["lesson_keys"] = payload.get("lesson_keys", [])
    return preview
