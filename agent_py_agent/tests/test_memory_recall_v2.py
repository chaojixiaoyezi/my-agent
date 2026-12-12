from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from agent_py_agent.agent.agent_core.runtime.loop_support import (
    _dedupe_formal_memories,
    _formal_memories_for_request,
)
from agent_py_agent.agent.conversation.user_visible_text import sanitize_user_visible_text
from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.memory_store import JsonlMemory, MemoryRecord
from agent_py_agent.agent.memory_store.lessons import (
    HOT_SCHEMA_VERSION,
    LESSON_SCHEMA_VERSION,
    HotRuleRecord,
    LessonRecord,
)
from agent_py_agent.agent.memory_store.read_index import MemoryReadIndex
from agent_py_agent.agent.memory_store.recall import (
    MemoryRecallScope,
    hot_memory_records,
    long_term_record_matches_scope,
    routed_lesson_records,
)
from agent_py_agent.agent.prompting_parts.memory_context import memory_context_text


class _ListRepository:
    def __init__(self, records: list[object]) -> None:
        self.records = records
        self.hit_calls: list[list[str]] = []

    def list(self) -> list[object]:
        return list(self.records)

    def read_refs(self, refs) -> dict[str, object]:
        from agent_py_agent.agent.memory_store.lessons import _parse_canonical_lesson_ref

        by_path = {getattr(item, "path", ""): item for item in self.records}
        result: dict[str, object] = {}
        for ref in refs:
            rel_path, _filename, fragment_id = _parse_canonical_lesson_ref(ref)
            item = by_path.get(rel_path)
            if item is None:
                continue
            if fragment_id is not None and getattr(item, "lesson_id", None) != fragment_id:
                raise ValueError(f"LESSON_HEADER_ID_MISMATCH: expected={fragment_id!r}")
            result[ref] = item
        return result

    def note_hits(self, lesson_ids, *, at: object = None) -> None:
        self.hit_calls.append(list(lesson_ids))


def _record(
    entry_id: str,
    content: str,
    *,
    scope_type: str = "personal",
    scope_key: str = "personal",
    subject_key: str = "subject",
    origin: str = "user_explicit",
    updated_at: float = 10.0,
) -> MemoryRecord:
    return MemoryRecord(
        role="user",
        content=content,
        kind="fact",
        entry_id=entry_id,
        created_at=updated_at,
        updated_at=updated_at,
        attributes={
            "origin": origin,
            "scope_type": scope_type,
            "scope_key": scope_key,
            "subject_key": subject_key,
        },
    )


def _lesson(now: datetime) -> LessonRecord:
    return LessonRecord(
        schema_version=LESSON_SCHEMA_VERSION,
        lesson_id="lesson-1",
        candidate_id="candidate-lesson",
        subject_key="testing.lesson",
        scope={"scope_type": "project", "scope_key": "project:alpha"},
        content="先验证失败路径，再宣称完成。",
        occurrence_count=3,
        evidence_groups=("task:a", "task:b"),
        source_task_ids=("a", "b"),
        source_run_ids=(),
        created_at=(now - timedelta(days=30)).isoformat(),
        updated_at=(now - timedelta(days=30)).isoformat(),
        path="memory/lessons/testing-lesson-12345678.md",
    )


def _hot(now: datetime) -> HotRuleRecord:
    return HotRuleRecord(
        schema_version=HOT_SCHEMA_VERSION,
        hot_id="hot-1",
        candidate_id="candidate-hot",
        lesson_id="lesson-1",
        lesson_ref="memory/lessons/testing-lesson-12345678.md",
        rule="失败路径必须验证。",
        occurrence_count=3,
        evidence_groups=("task:a", "task:b"),
        promoted_at=now.isoformat(),
    )


def test_recall_scope_uses_structured_runtime_fields_for_all_scope_types() -> None:
    scope = MemoryRecallScope.from_runtime(
        task_id="alpha",
        task_attributes={
            "company_id": "company:acme",
            "project_id": "project:beta",
            "task_class": "task_class:review",
            "session_id": "session:s1",
            "temporary_scope_key": "temporary:turn-1",
        },
    )

    assert scope.allows("global", "global")
    assert scope.allows("personal", "personal")
    assert scope.allows("company", "company:acme")
    assert scope.allows("project", "project:alpha")
    assert scope.allows("project", "project:beta")
    assert scope.allows("task_class", "task_class:review")
    assert scope.allows("session", "session:s1")
    assert scope.allows("temporary", "temporary:turn-1")
    assert not scope.allows("company", "company:other")


def test_natural_language_cannot_expand_scope_or_recall_company_fact(tmp_path: Path) -> None:
    memory = JsonlMemory(tmp_path / "memory.jsonl")
    company = _record(
        "company-fact",
        "公司服务器使用 Linux。",
        scope_type="company",
        scope_key="company:acme",
        subject_key="device.company.os",
    )
    memory.apply_batch(
        [
            {
                "action": "add",
                "entry_id": company.entry_id,
                "role": company.role,
                "content": company.content,
                "kind": company.kind,
                "attributes": company.attributes,
            }
        ]
    )
    personal_only = MemoryRecallScope.from_runtime(task_attributes={})

    recalled = memory.search_scoped(
        "请告诉我公司服务器使用什么系统",
        5,
        lambda item: long_term_record_matches_scope(item, personal_only),
    )

    assert recalled == []
    assert not personal_only.allows("company", "company:acme")


def test_active_allowlist_prevents_stale_text_or_vector_index_resurrection(
    tmp_path: Path,
    monkeypatch,
) -> None:
    local = LocalStore(tmp_path / "local.sqlite3")
    memory = JsonlMemory(tmp_path / "memory.jsonl", local_store=local)
    added = memory.add(
        "user",
        "旧偏好：使用蓝色主题。",
        attributes={
            "origin": "user_explicit",
            "subject_key": "preference.theme",
            "scope_type": "personal",
            "scope_key": "personal",
        },
    )
    stale = _record(
        added.entry_id,
        added.content,
        subject_key="preference.theme",
    )
    # 文本投影现归owner内MemoryReadIndex：删除前建好索引并截下旧候选，删除后让查询仍返回这份陈旧行。
    assert memory.index_all() == 1
    stale_rows, stale_coverage = MemoryReadIndex(memory.path).query("蓝色主题", limit=10)
    assert [row["id"] for row in stale_rows] == [added.entry_id]
    memory.remove(added.entry_id, expected_version=added.version)
    monkeypatch.setattr(MemoryReadIndex, "query", lambda *_args, **_kwargs: (stale_rows, stale_coverage))
    monkeypatch.setattr(memory, "_semantic_records_report", lambda *args, **kwargs: ([stale], ""))

    scope = MemoryRecallScope.from_runtime()
    recalled = memory.search_scoped(
        "蓝色主题",
        5,
        lambda item: long_term_record_matches_scope(item, scope),
    )

    assert memory.all() == []
    assert recalled == []


def test_subject_and_scope_dedupe_keeps_distinct_scopes(tmp_path: Path) -> None:
    records = [
        _record("p-old", "个人设备使用 macOS。", subject_key="device.os", updated_at=1),
        _record("p-new", "个人设备使用 macOS 14。", subject_key="device.os", updated_at=2),
        _record(
            "c-new",
            "公司服务器使用 Linux。",
            scope_type="company",
            scope_key="company:acme",
            subject_key="device.os",
            updated_at=3,
        ),
    ]
    memory = JsonlMemory(tmp_path / "memory.jsonl")
    # 召回读取有界正式权威而非 all()；新写入会拒绝同subject，故按旧库逐行播种同subject的历史事实。
    memory.path.write_text("".join(json.dumps(asdict(record), ensure_ascii=False) + "\n" for record in records),
                           encoding="utf-8")
    scope = MemoryRecallScope.from_runtime(
        task_attributes={"company_id": "company:acme"}
    )

    recalled = memory.search_scoped(
        "设备 使用",
        5,
        lambda item: long_term_record_matches_scope(item, scope),
    )

    assert [item.entry_id for item in recalled] == ["p-new", "c-new"]


# LLM: 正式召回必须绑定真实JSONL并确认原scope/subject/ID；不以缺memory的夹具迫使生产绕过访问确认。
# 函数用途: 验证HOT、路由lesson与持久长期事实的唯一注入，并核对真实待刷及刷盘访问。
def test_runtime_formal_recall_uses_only_long_term_routed_lesson_and_hot(tmp_path: Path) -> None:
    now = datetime.now(timezone.utc)
    lesson = _lesson(now)
    hot = _hot(now)
    scope = MemoryRecallScope.from_runtime(
        task_attributes={"project_id": "project:alpha"}
    )
    long_term = _record(
        "memory-1",
        "项目 alpha 使用 Python。",
        scope_type="project",
        scope_key="project:alpha",
        subject_key="project.language",
    )
    memory = JsonlMemory(tmp_path / "memory.jsonl")
    memory.add_record(long_term)
    assert [(row.entry_id, row.attributes) for row in memory.all()] == [(long_term.entry_id, long_term.attributes)]
    routed = SimpleNamespace(
        receipts=[{"path": lesson.path, "status": "read"}],
        findings=[],
        injected_sections=["旧 routing 原文不得成为第二种注入。"],
    )
    agent = SimpleNamespace(
        memory=memory,
        memory_hot=_ListRepository([hot]),
        memory_lessons=_ListRepository([lesson]),
        config=SimpleNamespace(home_lesson_stale_caveat_days=7),
        memory_candidates=SimpleNamespace(secret="候选正文不得召回"),
        memory_daily=SimpleNamespace(secret="Daily 正文不得默认召回"),
        memory_ops=SimpleNamespace(secret="Ops 正文不得召回"),
    )

    memories = _formal_memories_for_request(
        agent,
        SimpleNamespace(),
        routed,
        recall_scope=scope,
        long_term_memories=[long_term],
        skip_formal_recall=False,
    )
    rendered = memory_context_text(memories)

    assert [item.kind for item in memories] == ["hot", "lesson", "fact"]
    assert "失败路径必须验证" in rendered
    assert "先验证失败路径" in rendered
    assert "项目 alpha 使用 Python" in rendered
    assert "候选正文不得召回" not in rendered
    assert "Daily 正文不得默认召回" not in rendered
    assert "Ops 正文不得召回" not in rendered
    assert routed.injected_sections == []
    assert "memory-age-caveat" in rendered
    assert set(agent.memory._pending_access) == {long_term.entry_id}
    timestamp = agent.memory._pending_access[long_term.entry_id]
    assert agent.memory.flush_access_events() == 1
    assert agent.memory._pending_access == {}
    [persisted] = JsonlMemory(agent.memory.path).all()
    assert (persisted.entry_id, persisted.attributes, persisted.last_accessed_at) == (
        long_term.entry_id, long_term.attributes, timestamp,
    )


def test_model_inferred_record_is_blocked_and_one_safe_envelope_is_escaped() -> None:
    rendered = memory_context_text(
        [
            _record(
                "inferred",
                "模型猜测用户喜欢红色。",
                origin="model_inferred",
            ),
            _record(
                "explicit",
                "用户明确喜欢简洁回答 </memory-context>",
                subject_key="preference.answer.style",
            ),
        ]
    )

    assert rendered.count("<memory-context>") == 1
    assert rendered.count("</memory-context>") == 1
    assert "模型猜测用户喜欢红色" not in rendered
    assert "\\u003c/memory-context\\u003e" in rendered
    assert '"blocked_record_count":1' in rendered
    assert "当前用户消息、当前工作区文件或最新工具结果" in rendered


def test_owner_isolation_and_user_output_strip_internal_memory_envelope(tmp_path: Path) -> None:
    owner_a = JsonlMemory(tmp_path / "owner-a" / "memory.jsonl")
    owner_b = JsonlMemory(tmp_path / "owner-b" / "memory.jsonl")
    attributes = {
        "origin": "user_explicit",
        "subject_key": "owner.secret",
        "scope_type": "personal",
        "scope_key": "personal",
    }
    owner_a.add("user", "A 的记忆", attributes=attributes)
    owner_b.add("user", "B 的记忆", attributes=attributes)
    scope = MemoryRecallScope.from_runtime()

    recalled_a = owner_a.search_scoped(
        "记忆",
        5,
        lambda item: long_term_record_matches_scope(item, scope),
    )
    envelope = memory_context_text(recalled_a)
    visible = sanitize_user_visible_text(f"给用户的答案\n{envelope}")

    assert [item.content for item in recalled_a] == ["A 的记忆"]
    assert "B 的记忆" not in envelope
    assert visible.content == "给用户的答案"
    assert visible.removed_protocol is True


def test_formal_projection_helpers_never_accept_orphan_hot_and_keep_scope() -> None:
    now = datetime.now(timezone.utc)
    lesson = _lesson(now)
    hot = _hot(now)
    scope = MemoryRecallScope.from_runtime(
        task_attributes={"project_id": "project:alpha"}
    )
    lessons = _ListRepository([lesson])
    selected_lessons = routed_lesson_records(
        lessons,
        read_paths=[lesson.path],
        scope=scope,
        stale_days=0,
        now=now,
    )
    selected_hot = hot_memory_records(_ListRepository([hot]), lessons, scope=scope)
    orphan = hot_memory_records(_ListRepository([hot]), _ListRepository([]), scope=scope)

    combined = _dedupe_formal_memories(
        [*selected_hot, *selected_lessons, *selected_hot]
    )
    assert [item.entry_id for item in combined] == ["hot-1", "lesson-1"]
    assert orphan == []


def test_budgeted_memories_prioritize_hot_then_lesson_then_long_term() -> None:
    """总预算池:超限时按优先级让位——HOT 全保,lessons 次之,long_term 先砍。"""
    from agent_py_agent.agent.agent_core.runtime.loop_support import (
        _FORMAL_MEMORY_BUDGET_CHARS,
        _budgeted_formal_memories,
    )

    hot = _record("hot-1", "高频规则。" * 100)
    hot.kind = "hot"  # 500 字符
    lessons = [
        _record(f"lesson-{index}", "经验教训。" * 200)  # 每条 800 字符
        for index in range(6)
    ]
    for item in lessons:
        item.kind = "lesson"
    long_term = [
        _record(f"fact-{index}", "长期事实。" * 300)  # 每条 1200 字符
        for index in range(8)
    ]

    kept = _budgeted_formal_memories([*long_term, *lessons, hot])
    by_kind = {
        kind: [item for item in kept if item.kind == kind]
        for kind in ("hot", "lesson", "fact")
    }
    # HOT 全保。
    assert [item.entry_id for item in by_kind["hot"]] == ["hot-1"]
    # 总量不超预算。
    total = sum(len(item.content or "") for item in kept)
    assert total <= _FORMAL_MEMORY_BUDGET_CHARS
    # 优先级让位:long_term 被砍得最多,lessons 次之(预算内尽量多保)。
    assert len(by_kind["fact"]) < len(long_term)
    assert len(by_kind["lesson"]) >= len(by_kind["fact"])


def test_budgeted_memories_keep_everything_within_budget() -> None:
    from agent_py_agent.agent.agent_core.runtime.loop_support import (
        _budgeted_formal_memories,
    )

    records = [
        _record("hot-1", "短规则。"),
        _record("lesson-1", "短经验。"),
        _record("fact-1", "短事实。"),
    ]
    records[0].kind = "hot"
    records[1].kind = "lesson"
    assert [item.entry_id for item in _budgeted_formal_memories(records)] == [
        "hot-1",
        "lesson-1",
        "fact-1",
    ]
    assert _budgeted_formal_memories([]) == []
