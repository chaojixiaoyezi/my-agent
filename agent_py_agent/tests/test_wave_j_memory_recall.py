"""双渠道正式记忆有效期、逐条容错和实际提示预算回归。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agent_py_agent.agent.agent_core.runtime import loop_support
from agent_py_agent.agent.agent_core.runtime.loop_models import RuntimeContextRequest
from agent_py_agent.agent.agent_core.runtime.loop_support import (
    _formal_memories_for_request,
    _routed_memory_context_for_request,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.request_worker import _resolve_request_agent
from agent_py_agent.agent.memory_store import lessons
from agent_py_agent.agent.memory_store.candidate_models import (
    CANDIDATE_SCHEMA_VERSION,
    CandidateObservation,
    MemoryCandidate,
)
from agent_py_agent.agent.memory_store.lessons import HOT_MAX_INJECT_CHARS
from agent_py_agent.agent.memory_store.recall import (
    MemoryRecallScope,
    hot_memory_records,
    routed_lesson_records,
)
from agent_py_agent.agent.prompting_parts.memory_context import memory_context_text
from agent_py_agent.agent.settings.config import AgentConfig

_NOW = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
_DAY = timedelta(days=1)
_SCOPE = {"scope_type": "personal", "scope_key": "personal"}
_RECALL_SCOPE = MemoryRecallScope.from_runtime()


@pytest.fixture(params=["local/main", "feishu/user"])
def owner_agent(tmp_path, request):
    home = tmp_path / "home"
    base = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            my_agent_home=str(home),
            gateway_per_user_owner_scoping=True,
            memory_rule_routing_mode="soft",
            memory_rule_auto_read_limit=5,
        ),
        tmp_path,
    )
    channel, kind = request.param.split("/")
    user_id = "local-agent" if channel == "local" else "ou_wave_j_recall"
    scoped = _resolve_request_agent(base, {"user_id": user_id, "metadata": {"user_id": user_id, "channel": channel}})
    paths = scoped.home_paths
    assert (paths.owner_provider, paths.owner_kind) == (channel, kind)
    assert scoped.memory_hot.path.is_relative_to(paths.owner_home_dir)
    assert scoped.memory_lessons.lessons_dir.is_relative_to(paths.owner_home_dir)
    if channel == "feishu":
        assert paths.owner_home_dir != base.home_paths.owner_home_dir
    return scoped


def _candidate(key, content, *, lesson=None, valid_from="", valid_until=""):
    return MemoryCandidate(
        schema_version=CANDIDATE_SCHEMA_VERSION,
        candidate_id=f"candidate-{key}",
        candidate_type="lesson" if lesson is None else "hot_rule",
        content=content,
        subject_key=f"checkpoint.{key}",
        scope=dict(_SCOPE),
        origin="reviewed",
        evidence_refs=[],
        source_message_refs=[],
        source_tool_refs=[],
        source_artifact_refs=[],
        source_task_ids=["verify-a", "verify-b"],
        source_run_ids=[],
        observed_at=(_NOW - 2 * _DAY).isoformat(),
        last_observed_at=(_NOW - 2 * _DAY).isoformat(),
        valid_from=valid_from,
        valid_until=valid_until,
        occurrence_count=3,
        confidence=0.9,
        proposed_action="add",
        target_entry_id="" if lesson is None else lesson.lesson_id,
        conflicts_with=[],
        promotion_target="lesson" if lesson is None else "hot",
        status="approved",
        reviewer="admin",
        review_note="",
        created_at=(_NOW - 2 * _DAY).isoformat(),
        updated_at=(_NOW - 2 * _DAY).isoformat(),
        promoted_at="",
        promotion_ref="",
    )


def _legacy_lesson(agent, *, key="legacy", serial="11001100110011001100", candidate_id="candidate-checkpoint-legacy",
                   content="旧版检查点要求核对持久化结果。"):
    # 固定使用 1203 的 v1 Markdown 头部，不借用现版序列化器。
    lesson_id = f"lesson-{serial}"
    name = f"checkpoint.{key}-{serial[-8:]}.md"
    relative_path = f"memory/lessons/{name}"
    payload = {
        "schema_version": "my-agent.lesson.v1",
        "lesson_id": lesson_id,
        "candidate_id": candidate_id,
        "subject_key": f"checkpoint.{key}",
        "scope": dict(_SCOPE),
        "occurrence_count": 3,
        "evidence_groups": ["task:verify-a", "task:verify-b"],
        "source_task_ids": ["verify-a", "verify-b"],
        "source_run_ids": [],
        "created_at": (_NOW - _DAY).isoformat(),
        "updated_at": (_NOW - _DAY).isoformat(),
        "path": relative_path,
        "status": "active",
        "asset_refs": [],
    }
    lesson_file = agent.memory_lessons.lessons_dir / name
    lesson_file.write_text(
        f"<!-- my-agent-lesson-meta:{json.dumps(payload)} -->\n"
        f"# checkpoint.{key}\n\n{content}\n",
        encoding="utf-8",
    )
    agent.memory_lessons.rebuild_routing_index()
    return agent.memory_lessons.read_refs([relative_path])[relative_path]


def _legacy_hot(lesson, index, size):
    content = f"旧版规则 {index:02d} "
    return {
        "schema_version": "my-agent.hot-rule.v1",
        "hot_id": f"hot-{index:020x}",
        "candidate_id": f"candidate-legacy-hot-{index}",
        "lesson_id": lesson.lesson_id,
        "lesson_ref": lesson.path,
        "rule": content + "序" * (size - len(content)),
        "occurrence_count": 3,
        "evidence_groups": ["task:verify-a", "task:verify-b"],
        "promoted_at": (_NOW - _DAY - timedelta(seconds=index)).isoformat(),
    }


def _hot_text(payload):
    return (
        f"<!-- my-agent-hot-meta:{json.dumps(payload, ensure_ascii=False)} -->\n"
        f"- {payload['rule']}（详见 `{payload['lesson_ref']}`）\n"
    )


def _prompt(agent, query="checkpoint"):
    request = RuntimeContextRequest(query, inject=None, resume_context=None)
    routed = _routed_memory_context_for_request(agent, request, skip_formal_recall=False, recall_scope=_RECALL_SCOPE)
    memories = _formal_memories_for_request(
        agent, request, routed, recall_scope=_RECALL_SCOPE, long_term_memories=[], skip_formal_recall=False,
    )
    assert not routed.injected_sections
    return routed, memories, memory_context_text(memories)


def test_recall_applies_validity_before_hot_budget_and_keeps_legacy_rows(owner_agent, monkeypatch):
    agent = owner_agent
    monkeypatch.setattr(lessons, "utc_now_iso", lambda: _NOW.isoformat())
    last_window = {"valid_from": (_NOW - _DAY).isoformat(), "valid_until": _NOW.isoformat()}
    lesson = agent.memory_lessons.promote(_candidate("ending", "截止时间到达后停止检查点流程。", **last_window))
    legacy = _legacy_lesson(agent)
    lesson_hot = agent.memory_hot.promote(
        _candidate("lessonhot", "到期来源规则" + "界" * 294, lesson=lesson), lesson=lesson,
    )
    ending_hot = agent.memory_hot.promote(
        _candidate("endinghot", "即将到期规则" + "期" * 294, lesson=legacy, **last_window), lesson=legacy,
    )
    future_hot = agent.memory_hot.promote(
        _candidate("futurehot", "未来开始规则" + "后" * 294, lesson=legacy, valid_from=(_NOW + _DAY).isoformat()),
        lesson=legacy,
    )
    future_lesson = agent.memory_lessons.promote(
        _candidate("futurelesson", "下一日才生效的检查点流程。", valid_from=(_NOW + _DAY).isoformat()),
    )
    hot_path = agent.memory_hot.path
    new_hot = hot_path.read_text(encoding="utf-8")
    legacy_rows = [_legacy_hot(legacy, i, 300) for i in range(16)]
    legacy_rows += [_legacy_hot(legacy, 16, 200), _legacy_hot(legacy, 17, 200)]
    hot_path.write_text(new_hot + "".join(map(_hot_text, legacy_rows)), encoding="utf-8")
    lesson_path = agent.home_paths.owner_home_dir / lesson.path
    lesson_bytes = lesson_path.read_bytes()
    start_window = _NOW - _DAY
    before_expiry = _NOW - timedelta(microseconds=1)
    for instant in (start_window, before_expiry):
        records = hot_memory_records(agent.memory_hot, agent.memory_lessons, scope=_RECALL_SCOPE, now=instant)
        assert {lesson_hot.hot_id, ending_hot.hot_id} <= {row.entry_id for row in records}
        assert future_hot.hot_id not in {row.entry_id for row in records}
    refs = [lesson.path, legacy.path, future_lesson.path]
    before = routed_lesson_records(agent.memory_lessons, read_paths=refs, scope=_RECALL_SCOPE, now=before_expiry)
    assert {row.entry_id for row in before} == {lesson.lesson_id, legacy.lesson_id}
    at_boundary = routed_lesson_records(agent.memory_lessons, read_paths=refs, scope=_RECALL_SCOPE, now=_NOW)
    assert {row.entry_id for row in at_boundary} == {legacy.lesson_id}

    _set_prompt_clock(monkeypatch, _NOW)
    routed, memories, prompt = _prompt(agent)
    routed_paths = {item["path"] for item in routed.receipts if item["status"] == "read"}
    assert {legacy.path, lesson.path, future_lesson.path} <= routed_paths
    hot_records = [row for row in memories if row.kind == "hot"]
    assert [row.entry_id for row in hot_records] == [row["hot_id"] for row in legacy_rows[:-1]]
    assert sum(len(row.content) for row in hot_records) == HOT_MAX_INJECT_CHARS
    assert legacy.content in prompt
    for text in (lesson.content, future_lesson.content, ending_hot.rule, lesson_hot.rule, future_hot.rule):
        assert text not in prompt
    assert lesson_path.read_bytes() == lesson_bytes
    assert hot_path.read_text(encoding="utf-8").startswith(new_hot)


def test_bad_hot_and_bad_lesson_are_local_to_their_rows(owner_agent, caplog):
    agent = owner_agent
    good = agent.memory_lessons.promote(_candidate("healthy", "健康检查点保留主记录。"))
    broken_candidate = _candidate("broken", "损坏检查点正文不得进入上下文。")
    broken = agent.memory_lessons.promote(broken_candidate)
    good_hot = agent.memory_hot.promote(_candidate("goodhot", "健康短规则保留校验。", lesson=good), lesson=good)
    broken_hot = agent.memory_hot.promote(_candidate("brokenhot", "损坏来源短规则不得进入上下文。", lesson=broken), lesson=broken)

    hot_path = agent.memory_hot.path
    valid_hot_text = hot_path.read_text(encoding="utf-8")
    damaged_hot_text = "<!-- my-agent-hot-meta:{broken-hot-payload -->\n" + valid_hot_text
    hot_path.write_text(damaged_hot_text, encoding="utf-8")
    broken_path = agent.home_paths.owner_home_dir / broken.path
    _, body = broken_path.read_text(encoding="utf-8").split("\n", 1)
    damaged_lesson = "<!-- my-agent-lesson-meta:{broken-lesson-payload -->\n" + body
    broken_path.write_text(damaged_lesson, encoding="utf-8")

    routed, records, prompt = _prompt(agent)
    assert {item["path"] for item in routed.receipts if item["status"] == "read"} == {good.path, broken.path}
    assert {row.entry_id for row in records} == {good.lesson_id, good_hot.hot_id}
    assert good.content in prompt and good_hot.rule in prompt
    assert broken.content not in prompt and broken_hot.rule not in prompt
    warnings = [item.getMessage() for item in caplog.records if item.levelname == "WARNING"]
    assert any("HOT_RECALL_RECORD_SKIPPED" in warning and hot_path.name in warning for warning in warnings)
    assert any(
        "LESSON_RECALL_RECORD_SKIPPED" in warning and Path(broken.path).name in warning for warning in warnings
    )
    assert "broken-hot-payload" not in caplog.text

    new_hot = _candidate("strictwrite", "持久化路径继续校验短规则。", lesson=good)
    with pytest.raises(ValueError):
        agent.memory_hot.promote(new_hot, lesson=good)
    with pytest.raises(ValueError):
        agent.memory_hot.demote_cold_rules()
    assert hot_path.read_text(encoding="utf-8") == damaged_hot_text
    with pytest.raises(ValueError, match="invalid lesson metadata"):
        agent.memory_lessons.read_refs([good.path, broken.path])
    with pytest.raises(ValueError, match="invalid lesson metadata"):
        agent.memory_lessons.promote(broken_candidate)
    assert broken_path.read_text(encoding="utf-8") == damaged_lesson



def _set_prompt_clock(monkeypatch, instant):
    class RecallClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    monkeypatch.setattr(loop_support, "datetime", RecallClock, raising=False)


def _index_legacy_source(agent, *, key, content, promotion_ref, lesson_id=""):
    store = agent.memory_candidates
    for source in ("verify-a", "verify-b", "verify-c"):
        candidate = store.observe(CandidateObservation(
            candidate_type="hot_rule" if lesson_id else "lesson",
            content=content,
            subject_key=f"checkpoint.{key}",
            scope=dict(_SCOPE),
            origin="reviewed",
            source_task_ids=(source,),
            observation_id=f"{key}-{source}",
            observed_at=(_NOW - 2 * _DAY).isoformat(),
            valid_from=(_NOW - _DAY).isoformat(),
            valid_until=_NOW.isoformat(),
            confidence=0.9,
            proposed_action="add",
            promotion_target="hot" if lesson_id else "lesson",
            target_entry_id=lesson_id,
        ))
    approved = store.transition(candidate.candidate_id, "approved", reviewer="admin")
    committed = store.mark_promoted(approved.candidate_id, reviewer="admin", promotion_ref=promotion_ref)
    indexed = store.readonly_get(committed.candidate_id)
    assert (indexed.status, indexed.promotion_ref, indexed.target_entry_id) == ("promoted", promotion_ref, lesson_id)
    assert datetime.fromisoformat(indexed.valid_until) == _NOW
    return committed.candidate_id


def test_legacy_validity_uses_only_exact_indexed_source(owner_agent, monkeypatch):
    agent = owner_agent
    lesson_ids = ("lesson-11001100110011001100", "lesson-22002200220022002200")
    lesson_bodies = ("精确来源的旧检查点按原期限停用。", "引用不符的旧检查点保留既有召回资格。")
    lesson_paths = ("memory/lessons/checkpoint.bound-11001100.md", "memory/lessons/checkpoint.unbound-22002200.md")

    bound = _legacy_lesson(
        agent,
        key="bound",
        serial=lesson_ids[0].removeprefix("lesson-"),
        candidate_id=_index_legacy_source(
            agent, key="bound", content=lesson_bodies[0], promotion_ref=f"{lesson_paths[0]}#{lesson_ids[0]}",
        ),
        content=lesson_bodies[0],
    )
    unbound = _legacy_lesson(
        agent,
        key="unbound",
        serial=lesson_ids[1].removeprefix("lesson-"),
        candidate_id=_index_legacy_source(
            agent, key="unbound", content=lesson_bodies[1], promotion_ref=f"{lesson_paths[0]}#{lesson_ids[0]}",
        ),
        content=lesson_bodies[1],
    )
    bound_hot = _legacy_hot(unbound, 1, 60)
    unbound_hot = _legacy_hot(unbound, 2, 60)
    bound_hot["candidate_id"] = _index_legacy_source(
        agent,
        key="boundhot",
        content=bound_hot["rule"],
        promotion_ref=f"memory-hot.md#{bound_hot['hot_id']}",
        lesson_id=unbound.lesson_id,
    )
    unbound_hot["candidate_id"] = _index_legacy_source(
        agent,
        key="unboundhot",
        content=unbound_hot["rule"],
        promotion_ref=f"memory-hot.md#{bound_hot['hot_id']}",
        lesson_id=unbound.lesson_id,
    )
    agent.memory_hot.path.write_text(_hot_text(bound_hot) + _hot_text(unbound_hot), encoding="utf-8")

    _set_prompt_clock(monkeypatch, _NOW - timedelta(microseconds=1))
    _, before, _ = _prompt(agent)
    assert {row.entry_id for row in before} == {bound.lesson_id, unbound.lesson_id, bound_hot["hot_id"], unbound_hot["hot_id"]}

    _set_prompt_clock(monkeypatch, _NOW)
    routed, after, prompt = _prompt(agent)
    assert {item["path"] for item in routed.receipts if item["status"] == "read"} == set(lesson_paths)
    assert {row.entry_id for row in after} == {unbound.lesson_id, unbound_hot["hot_id"]}
    assert unbound.content in prompt and unbound_hot["rule"] in prompt
    assert bound.content not in prompt and bound_hot["rule"] not in prompt
