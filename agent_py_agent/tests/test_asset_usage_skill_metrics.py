"""S3 skill 指标：携带/主动拆分、任务结束自动记效果、小改动不清零转正计数、连续带回 N 轮未用即停止带回。"""
from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets import asset_usage, usage_store
from agent_py_agent.agent.capability import method_carry
from agent_py_agent.agent.capability import skill_learning_maintenance as maintenance
from agent_py_agent.agent.capability.config import CapabilityConfig
from agent_py_agent.agent.capability.skill_learning_store import LearnedSkill, SkillLearningStore
from agent_py_agent.agent.capability.skill_usage_ledger import (
    _ledger_rows,
    record_skill_usage_events,
)
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.tests.test_asset_usage_store import BASE, EXIT0, _job, _repository, _round


def _store(home):
    return SkillLearningStore(home.owner_home_dir / "data" / "skill_learning", home.owner_home_dir / "skills")


def _event(event, skill_id, task_id):
    return {"event": event, "skill_id": skill_id, "source": "skill_search", "kind": "skill", "task_id": task_id}


def test_carried_active_split_distinct_tasks_and_helped_hurt_at_round_end(tmp_path):
    home = ensure_my_agent_home(tmp_path / "home")
    repo = _repository(home)
    job_id = _job(repo)
    done = _round(repo, home, job_id, BASE, EXIT0)
    failed = _round(repo, home, job_id, BASE + 1200, EXIT0, status="failed")
    record_skill_usage_events(_store(home), [
        _event("manual_get", "pdf", done), _event("host_injected", "pdf", done), _event("host_injected", "docx", done),
        _event("manual_search", "pdf", failed), _event("manual_get", "pdf", failed),
        _event("manual_get", "pdf", "task-chat-1"), _event("host_injected", "pdf", "task-chat-2")])
    assert len(_ledger_rows(_store(home))) == 7
    for _ in range(2):  # 第二遍只验证幂等：同一任务的效果不会再记一次。
        usage_store.run_owner_usage_maintenance(home, now=BASE + 3000)
        with usage_store.usage_connection(home.owner_home_dir) as conn:
            conn.execute("UPDATE usage_rounds SET coverage='pending'")
    # 账本事件按真实写入时刻记 at（轮次时间是回拨的 BASE），查询窗口取到当前时刻。
    pdf = asset_usage.asset_usage(home.owner_home_dir, "skill", "pdf")
    docx = asset_usage.asset_usage(home.owner_home_dir, "skill", "docx")
    assert (pdf["carried_injections"], pdf["active_uses"], pdf["distinct_tasks"]) == (2, 4, 3)
    assert (pdf["helped"], pdf["hurt"]) == (1, 1)
    assert (docx["carried_injections"], docx["active_uses"], docx["helped"], docx["hurt"]) == (1, 0, 0, 0)
    assert pdf["lifecycle"] is None and pdf["last_active_use_at"] is not None
    refs = {(item["kind"], item["id"]) for item in asset_usage.observed_refs(home.owner_home_dir, job_id)}
    assert {("skill", "pdf"), ("skill", "docx")} <= refs
    # 高频排行只收有主动使用的 skill，按主动不同任务数排序。
    assert asset_usage.frequent_skills(home.owner_home_dir) == [
        {"id": "pdf", "distinct_tasks": 3, "active_uses": 4, "carried_injections": 2}]


def test_minor_fingerprint_definition():
    base = "---\nname: report\ndescription: 旧描述\nversion: 1\n---\n# 步骤\n1. 读取数据\n2. 生成报告\n"
    described = "---\nname: report\ndescription: |\n  新的多行描述\n  第二行\nversion: 1\n---\n# 步骤\n\n1. 读取数据   \r\n2.  生成报告\n"
    logic = base.replace("生成报告", "生成并发送报告")
    renamed = base.replace("name: report", "name: report2")
    fingerprint = maintenance.skill_minor_fingerprint
    assert fingerprint(base) == fingerprint(described)
    assert fingerprint(base) != fingerprint(logic)
    assert fingerprint(base) != fingerprint(renamed)


def _skill(store, name, text, maint):
    path = store.skill_path(name, record=LearnedSkill(name, 1, "0" * 64, "", ""))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return LearnedSkill(name, 1, sha, "2026-12-08T00:00:00+00:00", "2026-12-08T00:00:00+00:00", maintenance=maint)


def _fold(store, skill):
    registry = replace(store.load_registry(), skills={skill.name: skill})
    _registry, updated, _outcome = maintenance._fold_skill_usage(store, registry, skill, None, ts=time.time())
    return updated.maintenance


def _final_counts(monkeypatch):
    # 旧版本最终计数来自精确回执聚合：按 activation_id 返回登记的终值，未登记返回 None（读不到聚合）。
    finals = {}
    monkeypatch.setattr(maintenance, "read_usage_aggregate",
                        lambda _runtime, *, incarnation_id, activation_id, content_sha256: finals.get(activation_id))
    return finals


def test_minor_edit_keeps_promotion_counts_and_logic_edit_resets(tmp_path, monkeypatch):
    store = _store(ensure_my_agent_home(tmp_path / "home"))
    finals = _final_counts(monkeypatch)
    v1 = "---\nname: rpt\ndescription: 初版\n---\n# 步骤\n读取并汇总\n"
    trial = {"state": "trial", "quality": "trial", "incarnation_id": "inc", "activation_id": "a1",
             "uses_since_hurt": 2, "hurt_count": 0}
    maint = _fold(store, _skill(store, "rpt", v1, trial))
    assert maint["minor_edit_basis"]["activation_id"] == "a1" and maintenance.uses_to_establish(maint) == 1
    finals["a1"] = {"uses_since_hurt": 2, "hurt_count": 0, "strike_epoch": 0}
    # 只改描述与空白的新版本：发布照旧把计数清零，但小改动携带让转正计数延续。
    reset = {**maint, "activation_id": "a2", "uses_since_hurt": 0, "hurt_count": 0}
    v2 = "---\nname: rpt\ndescription: 更清楚的描述\n---\n\n# 步骤\n读取并汇总   \n"
    maint = _fold(store, _skill(store, "rpt", v2, reset))
    assert maint["minor_edit_carry"] == {"uses": 2, "hurt": 0} and maintenance.uses_to_establish(maint) == 1
    maint = _fold(store, _skill(store, "rpt", v2, {**maint, "uses_since_hurt": 1}))
    assert maint["quality"] == "established" and maint["state"] == "active"
    # 改逻辑：携带清空，按原规则从头计。
    finals["a2"] = {"uses_since_hurt": 1, "hurt_count": 0, "strike_epoch": 0}
    logic = {**maint, "quality": "trial", "state": "trial", "activation_id": "a3", "uses_since_hurt": 1}
    maint = _fold(store, _skill(store, "rpt", v2.replace("汇总", "汇总并外发"), logic))
    assert "minor_edit_carry" not in maint and maintenance.uses_to_establish(maint) == 2


def test_carry_uses_exact_final_counts_and_a_hurt_only_makes_it_stricter(tmp_path, monkeypatch):
    store = _store(ensure_my_agent_home(tmp_path / "home"))
    finals = _final_counts(monkeypatch)
    v1 = "---\nname: k\ndescription: a\n---\nbody\n"
    maint = _fold(store, _skill(store, "k", v1, {"state": "trial", "quality": "trial", "incarnation_id": "i",
                                                 "activation_id": "a", "uses_since_hurt": 2, "hurt_count": 0}))
    # basis 记下后旧版本又挨了一次负反馈（未经折叠）：携带取精确终值，而不是注册表里过时的 uses=2。
    finals["a"] = {"uses_since_hurt": 1, "hurt_count": 1, "strike_epoch": 1}
    v2 = "---\nname: k\ndescription: b\n---\nbody\n"
    fresh = {**maint, "activation_id": "b", "uses_since_hurt": 0, "hurt_count": 0, "strike_epoch": 0}
    maint = _fold(store, _skill(store, "k", v2, fresh))
    assert maint["minor_edit_carry"] == {"uses": 1, "hurt": 1}
    assert maintenance.uses_to_establish(maint) == 3  # 3 + 1(携带负反馈) - 1(携带使用)
    # 新版本自己出现负反馈：携带的使用数作废、负反馈数保留，只会更严。
    struck = {**maint, "hurt_count": 1, "strike_epoch": 1, "uses_since_hurt": 0}
    assert maintenance.uses_to_establish(struck) == 5  # 3 + 2 - 0
    # 读不到旧版本聚合时不携带（保守）。
    v3 = "---\nname: k\ndescription: c\n---\nbody\n"
    maint = _fold(store, _skill(store, "k", v3, {**maint, "activation_id": "c"}))
    assert "minor_edit_carry" not in maint and maint["minor_edit_basis"]["activation_id"] == "c"


def test_unchanged_fold_never_writes_only_for_the_basis(tmp_path, monkeypatch):
    store = _store(ensure_my_agent_home(tmp_path / "home"))
    _final_counts(monkeypatch)
    skill = _skill(store, "q", "---\nname: q\n---\nbody\n", {"state": "trial", "quality": "trial", "baseline_at": 1.0,
                                                            "incarnation_id": "i", "activation_id": "a"})
    registry = replace(store.load_registry(), skills={"q": skill})
    _registry, updated, outcome = maintenance._fold_skill_usage(store, registry, skill, None, ts=time.time())
    assert (outcome, updated) == ("unchanged", skill)


@dataclass(frozen=True)
class _Thread:
    compact_generation: int
    conversation_methods: tuple


def _carry_once(monkeypatch, thread, generation):
    from agent_py_agent.agent.agent_core import tool_ir_history

    monkeypatch.setattr(tool_ir_history, "record_runtime_facts_turn_ir", lambda *args, **kwargs: True)
    monkeypatch.setattr(method_carry, "_record_carried_usage", lambda *args, **kwargs: None)
    state = {"thread": replace(thread, compact_generation=generation)}
    store = SimpleNamespace(threads=SimpleNamespace(update_atomic=lambda _id, update: state.update(thread=update(state["thread"]))))
    rows = [row for row in method_carry.methods_from(state["thread"].conversation_methods)
            if generation > row["carried_generation"]]
    rows = method_carry._rows_still_carried(rows, CapabilityConfig())
    if rows:
        request = method_carry._MethodCarryRequest(SimpleNamespace(conversation_store=store), SimpleNamespace(), "t", generation,
                                                   None, SimpleNamespace(check=lambda: None), 1000)
        method_carry._commit_method_carry(request, [(row, "ref") for row in rows])
    return state["thread"], bool(rows)


def test_carry_stops_after_n_rounds_without_active_use_and_read_resumes(monkeypatch):
    stop = CapabilityConfig().conversation_method_carry_stop_rounds
    assert stop == 20
    row = {"kind": "skill", "stable_id": "pdf", "record_id": "r1", "first_used_at": 1.0, "last_used_at": 1.0,
           "read_generation": 0, "carried_generation": 0}
    thread = _Thread(0, (row,))
    carried = 0
    for generation in range(1, 30):
        thread, delivered = _carry_once(monkeypatch, thread, generation)
        carried += int(delivered)
    assert carried == stop
    assert method_carry.methods_from(thread.conversation_methods)[0]["carried_without_read"] == stop
    entry = SimpleNamespace(stable_id="pdf", package_id="")
    reread = method_carry._read_record(entry, method_carry.methods_from(thread.conversation_methods)[0], (2.0, 29), "")
    assert "carried_without_read" not in method_carry.methods_from([reread])[0]
    thread, delivered = _carry_once(monkeypatch, replace(thread, conversation_methods=(reread,)), 30)
    assert delivered and method_carry.methods_from(thread.conversation_methods)[0]["carried_without_read"] == 1


@pytest.mark.parametrize(("limit", "kept"), [(0, 2), (3, 1), ("x", 2)])
def test_carry_stop_parameter_zero_or_invalid_never_stops(limit, kept):
    rows = [{"stable_id": "a", "carried_without_read": 5}, {"stable_id": "b"}]
    assert len(method_carry._rows_still_carried(rows, SimpleNamespace(conversation_method_carry_stop_rounds=limit))) == kept


def test_lifecycle_and_by_version_names_come_from_learning_registry(tmp_path):
    home = ensure_my_agent_home(tmp_path / "home")
    store = _store(home)
    stable = {"version": 2, "revision": 2, "sha256": "a" * 64, "established_at": 1.0}
    skill = replace(_skill(store, "rpt", "---\nname: rpt\ndescription: x\n---\nbody\n", {
        "state": "trial", "quality": "trial", "incarnation_id": "i", "activation_id": "a", "uses_since_hurt": 1,
        "hurt_count": 0, "previous_stable": stable}), version=3, revision=3)
    with store.state_lock():
        store.save_registry(replace(store.load_registry(), skills={"rpt": skill}))
    record_skill_usage_events(store, [{**_event("manual_get", "rpt", "t1"), "content_sha256": skill.sha256},
                                      {**_event("manual_get", "rpt", "t2"), "content_sha256": "a" * 64},
                                      {**_event("manual_search", "rpt", "t2"), "content_sha256": "b" * 64}])
    with usage_store.usage_connection(home.owner_home_dir) as conn:
        assert usage_store.mirror_skill_events(home.owner_home_dir, conn) == {"copied": 3, "gaps": 0}
    usage = asset_usage.asset_usage(home.owner_home_dir, "skill", "rpt")
    assert usage["lifecycle"] == {"state": "trial", "quality": "trial", "uses_to_establish": 2}
    assert usage["by_version"] == [{"version": "2", "active_uses": 1}, {"version": "3", "active_uses": 1},
                                   {"version": "b" * 64, "active_uses": 1}]
    assert (usage["active_uses"], usage["distinct_tasks"]) == (3, 2)
