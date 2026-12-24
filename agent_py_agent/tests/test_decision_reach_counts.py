"""决策点到达/未触发原因计数：进程内累加、节流合并写盘、汇总与大白话诊断。"""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent_py_agent.agent.backends.decision_protocol import DecisionInputError, DecisionPrivacySkip
from agent_py_agent.agent.conversation import decision_point_limits as limits
from agent_py_agent.agent.conversation import decision_reach_counts as counts
from agent_py_agent.agent.conversation.decision_reach_counts import (
    CALLED,
    decision_point_diagnostics,
    decision_reach_summary,
    flush_decision_reach_counts,
    miss_reason_label,
    note_decision_reach,
    stage_miss_reason,
)
from agent_py_agent.agent.settings.decision_settings_schema import POINTS


@pytest.fixture(autouse=True)
def _fresh_counters(monkeypatch):
    monkeypatch.setattr(counts, "_PENDING", {})
    monkeypatch.setattr(counts, "_LAST_FLUSH", {})
    monkeypatch.setattr(counts, "_STOP_WRITES_THE_REST", threading.Event())


# 函数用途: 构造带规范计数路径与开关的最小宿主。
def _agent(tmp_path, *, enabled=True):
    home = SimpleNamespace(owner_decision_reach_counts_json=tmp_path / "decision" / "reach_counts.json")
    return SimpleNamespace(home_paths=home, config=SimpleNamespace(decision_skip_records_enabled=enabled))


def test_first_reach_writes_then_later_counts_wait_in_memory_but_still_show(tmp_path, monkeypatch):
    agent = _agent(tmp_path)
    path = agent.home_paths.owner_decision_reach_counts_json
    note_decision_reach(agent, "delivery_quality", "not_test_command")
    first = json.loads(path.read_text(encoding="utf-8"))
    note_decision_reach(agent, "delivery_quality", "not_test_command")
    note_decision_reach(agent, "delivery_quality", CALLED)
    assert json.loads(path.read_text(encoding="utf-8")) == first  # 60 秒内不再写盘
    row = decision_reach_summary(agent.home_paths, since=time.time() - 3600)["points"]["delivery_quality"]
    assert (row["reached"], row["called"]) == (3, 1)
    assert row["not_called"] == [{"reason": "not_test_command", "label": miss_reason_label("not_test_command"), "count": 2}]


def test_a_gateway_never_merges_during_the_first_question(tmp_path, monkeypatch):
    agent = _agent(tmp_path)
    path = agent.home_paths.owner_decision_reach_counts_json
    counts.stop_will_flush_decision_reach_counts()
    note_decision_reach(agent, "planning", "todo_count")
    note_decision_reach(agent, "planning", "todo_count")
    assert not path.exists(), "网关停机会补写，第一句话不必为诊断计数写盘"
    assert decision_reach_summary(agent.home_paths, since=0)["points"]["planning"]["reached"] == 2
    clock = time.monotonic() + counts._FLUSH_SECONDS + 1
    monkeypatch.setattr(counts.time, "monotonic", lambda: clock)
    note_decision_reach(agent, "planning", "todo_count")
    hours = json.loads(path.read_text(encoding="utf-8"))["hours"]
    assert sum(point["planning"]["todo_count"] for point in hours.values()) == 3
    note_decision_reach(agent, "planning", "todo_count")
    counts.flush_decision_reach_counts()
    hours = json.loads(path.read_text(encoding="utf-8"))["hours"]
    assert sum(point["planning"]["todo_count"] for point in hours.values()) == 4


def test_throttled_flush_merges_into_disk_across_processes(tmp_path, monkeypatch):
    agent = _agent(tmp_path)
    path = agent.home_paths.owner_decision_reach_counts_json
    note_decision_reach(agent, "planning", "todo_count")
    # 另一个进程已写入的计数必须被合并而不是覆盖。
    payload = json.loads(path.read_text(encoding="utf-8"))
    hour = next(iter(payload["hours"]))
    payload["hours"][hour]["planning"]["todo_count"] += 5
    path.write_text(json.dumps(payload), encoding="utf-8")
    note_decision_reach(agent, "planning", "todo_count")
    clock = time.monotonic() + counts._FLUSH_SECONDS + 1
    monkeypatch.setattr(counts.time, "monotonic", lambda: clock)
    note_decision_reach(agent, "planning", CALLED)
    stored = json.loads(path.read_text(encoding="utf-8"))["hours"][hour]["planning"]
    assert stored == {"todo_count": 7, CALLED: 1}
    assert counts._PENDING.get(str(path), {}) == {}


def test_old_hours_are_pruned_and_broken_files_count_as_empty(tmp_path):
    agent = _agent(tmp_path)
    path = agent.home_paths.owner_decision_reach_counts_json
    path.parent.mkdir(parents=True)
    old = int((time.time() - 8 * 86400) // 3600) * 3600
    path.write_text(json.dumps({"schema": counts.SCHEMA, "hours": {str(old): {"recall": {"memory_count": 3}}}}), encoding="utf-8")
    note_decision_reach(agent, "recall", "memory_count")
    hours = json.loads(path.read_text(encoding="utf-8"))["hours"]
    assert str(old) not in hours and sum(point["recall"]["memory_count"] for point in hours.values()) == 1
    path.write_text("{not json", encoding="utf-8")
    assert decision_reach_summary(agent.home_paths, since=0)["points"] == {}


def test_switch_off_or_missing_path_records_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    note_decision_reach(MagicMock(), "planning", CALLED)
    assert counts._PENDING == {} and not list(tmp_path.iterdir()), "mock 宿主的属性不是规范路径，不能在当前目录写文件"
    agent = _agent(tmp_path, enabled=False)
    note_decision_reach(agent, "planning", "todo_count")
    assert not agent.home_paths.owner_decision_reach_counts_json.exists()
    assert counts._PENDING == {}
    note_decision_reach(SimpleNamespace(home_paths=SimpleNamespace(), config=None), "planning", "todo_count")
    assert counts._PENDING == {}
    assert decision_reach_summary(SimpleNamespace(), since=0) == {"available": False, "points": {}, "coverage_since": None}


def test_write_failure_keeps_counts_for_the_next_flush(tmp_path, monkeypatch):
    agent = _agent(tmp_path)
    original = counts._merge_file

    def broken(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(counts, "_merge_file", broken)
    note_decision_reach(agent, "curator", "nothing_to_label")
    assert sum(counts._PENDING[str(agent.home_paths.owner_decision_reach_counts_json)].values()) == 1
    monkeypatch.setattr(counts, "_merge_file", original)
    flush_decision_reach_counts()
    assert counts._PENDING.get(str(agent.home_paths.owner_decision_reach_counts_json), {}) == {}
    assert decision_reach_summary(agent.home_paths, since=0)["points"]["curator"]["reached"] == 1


def test_stage_reasons_follow_structured_stage_fields():
    stage = SimpleNamespace(error_code="", enabled_points=("planning",), run_id="run-1")
    assert stage_miss_reason(stage, "planning", "run-1") == ""
    assert stage_miss_reason(stage, "recall") == "point_off"
    assert stage_miss_reason(stage, "planning", "run-2") == "run_mismatch"
    assert stage_miss_reason(SimpleNamespace(error_code="admin_disabled", enabled_points=()), "planning") == "admin_disabled"


def test_labels_are_plain_language_and_unknown_codes_pass_through():
    assert "测试" in miss_reason_label("not_test_command")
    assert miss_reason_label("brand_new_code") == "其它原因（brand_new_code）"
    assert all(label and not label.isascii() for label in counts._LABELS.values())


@pytest.mark.parametrize("reason,word", [("few_stale_focuses", "不需要"), ("already_requested", "不再重复")])
def test_write_review_skip_reasons_are_explained_without_another_ledger(tmp_path, reason, word):
    agent = _agent(tmp_path)
    note_decision_reach(agent, "delivery_quality", reason)
    row = decision_reach_summary(agent.home_paths, since=0)["points"]["delivery_quality"]
    assert row["reached"] == 1 and row["called"] == 0
    assert row["not_called"] == [{"reason": reason, "label": miss_reason_label(reason), "count": 1}]
    assert word in row["not_called"][0]["label"]


def test_diagnostics_mark_uncovered_points_and_enabled_state(tmp_path):
    agent = _agent(tmp_path)
    for reason in ("focus_count", "focus_count", "nothing_to_review", CALLED):
        note_decision_reach(agent, "delivery_quality", reason)
    reach = decision_reach_summary(agent.home_paths, since=0)
    rows = decision_point_diagnostics(("delivery_quality", "future_point", "planning", "model_selection"),
                                      {"delivery_quality": "apply", "future_point": "off"}, reach)
    assert rows["delivery_quality"]["enabled"] is True and rows["delivery_quality"]["reached"] == 4
    assert [item["reason"] for item in rows["delivery_quality"]["not_called"]] == ["focus_count", "nothing_to_review"]
    assert rows["future_point"]["covered"] is False and rows["future_point"]["enabled"] is False
    assert set(counts.COVERED_POINTS) >= set(POINTS), "现有点位都已接入到达计数"
    assert rows["model_selection"]["covered"] is True and "Gateway" in rows["model_selection"]["note"]
    assert rows["delivery_quality"]["note"] == ""
    assert rows["planning"]["covered"] is True and rows["planning"]["reached"] == 0 and rows["planning"]["mode"] == "unknown"
    unknown = decision_point_diagnostics(("planning",), None, reach)["planning"]
    assert unknown["enabled"] is False and unknown["mode"] == "unknown"


def test_diagnostics_carry_per_point_result_categories_and_tolerate_missing_data(tmp_path):
    agent = _agent(tmp_path)
    reach = decision_reach_summary(agent.home_paths, since=0)
    categories = {"delivery_quality": {"selected": 2, "dropped:sources_changed": 1}, "planning": {"unrecorded": 3}}

    rows = decision_point_diagnostics(("delivery_quality", "planning", "recall"), {"delivery_quality": "apply"}, reach,
                                      categories)

    # 结构化类别翻成大白话，按次数降序；旧记录缺字段归 unrecorded，展示为“未记录”。
    assert rows["delivery_quality"]["result_categories"] == [
        {"category": "selected", "label": "选中了某个候选", "calls": 2},
        {"category": "dropped:sources_changed", "label": "建议被宿主丢弃（sources_changed）", "calls": 1}]
    assert rows["planning"]["result_categories"] == [{"category": "unrecorded", "label": "未记录", "calls": 3}]
    # 没有这个点位的结果日志行（或整块数据缺）：空表，不能显示成 0 次或伪造类别。
    assert rows["recall"]["result_categories"] == []
    assert decision_point_diagnostics(("planning",), None, reach)["planning"]["result_categories"] == []
    # 计数表里出现非数字、未知类别：次数按整数转换、类别原样带出，不崩。
    odd = decision_point_diagnostics(("planning",), None, reach, {"planning": {"brand_new:thing": 2}})["planning"]
    assert odd["result_categories"] == [{"category": "brand_new:thing", "label": "brand_new:thing", "calls": 2}]


# LLM: 各点位测试共用的读数口；只隔离进程内计数并给替身宿主补上规范路径（真实宿主已有该字段，保持不动），不改点位行为。
# 函数用途: 让测试宿主开始计数，返回“读出某点位 ({原因: 次数}, 调用次数)”的函数。
def reach_counter(host, monkeypatch, point, tmp_path):
    monkeypatch.setattr(counts, "_PENDING", {})
    monkeypatch.setattr(counts, "_LAST_FLUSH", {})
    home = getattr(host, "home_paths", None)
    if getattr(home, "owner_decision_reach_counts_json", None) is None:
        fields = vars(home) if isinstance(home, SimpleNamespace) else {}
        monkeypatch.setattr(host, "home_paths", SimpleNamespace(
            **fields, owner_decision_reach_counts_json=tmp_path / "decision" / "reach_counts.json"), raising=False)

    def read():
        row = decision_reach_summary(host.home_paths, since=0)["points"].get(point) or {"not_called": [], "called": 0}
        return {item["reason"]: item["count"] for item in row["not_called"]}, row["called"]

    return read


def test_counted_material_counts_input_errors_but_not_privacy_skips(tmp_path):
    agent = _agent(tmp_path)

    def fail(error):
        def build():
            raise error
        return build

    with pytest.raises(DecisionInputError):
        counts.counted_material(agent, "recall", fail(DecisionInputError("too large")))
    with pytest.raises(DecisionPrivacySkip):
        counts.counted_material(agent, "recall", fail(DecisionPrivacySkip("url")))
    with pytest.raises(RuntimeError):
        counts.counted_material(agent, "recall", fail(RuntimeError("bug")))
    assert counts.counted_material(agent, "recall", lambda: "material") == "material"
    row = decision_reach_summary(agent.home_paths, since=0)["points"]["recall"]
    assert (row["reached"], [(item["reason"], item["count"]) for item in row["not_called"]]) == (1, [("bad_material", 1)])


def test_summary_counts_only_hours_inside_the_window_and_ignores_foreign_schemas(tmp_path):
    # 盘上保留 7 天，菜单只看近 24 小时：窗口外的小时桶不能混进“近24小时”；别的格式版本的文件按空处理。
    agent = _agent(tmp_path)
    path = agent.home_paths.owner_decision_reach_counts_json
    path.parent.mkdir(parents=True)
    now_hour = int(time.time() // 3600) * 3600
    hours = {str(now_hour - 48 * 3600): {"planning": {"todo_count": 7}}, str(now_hour): {"planning": {"todo_count": 2}}}
    path.write_text(json.dumps({"schema": counts.SCHEMA, "hours": hours}), encoding="utf-8")
    row = decision_reach_summary(agent.home_paths, since=time.time() - 24 * 3600)["points"]["planning"]
    assert (row["reached"], row["not_called"][0]["count"]) == (2, 2)
    path.write_text(json.dumps({"schema": "decision_reach.v0", "hours": hours}), encoding="utf-8")
    assert decision_reach_summary(agent.home_paths, since=0)["points"] == {}


def test_threshold_labels_are_built_from_the_shared_limits(monkeypatch):
    # 每个原因码 → (下限常量, 上限常量或 None)；改成互不相同的数字后，下限必须出现在“不到”后、上限必须出现在“超过”后。
    uses = {"focus_count": ("DELIVERY_FOCUSES_MIN_COUNT", "DELIVERY_FOCUSES_MAX_COUNT"), "few_candidates": ("ACTION_CANDIDATES_MIN_COUNT", None),
            "single_page": ("MATERIAL_PAGES_MIN_COUNT", None), "todo_count": ("PLANNING_TODOS_MIN_COUNT", "PLANNING_TODOS_MAX_COUNT"),
            "pending_count": ("SKILL_PROPOSALS_MIN_COUNT", "SKILL_PROPOSALS_MAX_COUNT"), "memory_count": ("RECALL_MEMORIES_MIN_COUNT", None)}
    assert not set(uses) & set(counts._LABELS), "带数量界限的说明不能写死在静态表里"
    numbers = {}
    for number, name in enumerate((name for pair in uses.values() for name in pair if name), 71):
        monkeypatch.setattr(limits, name, number)
        numbers[name] = number
    for reason, (low, high) in uses.items():
        label = miss_reason_label(reason)
        assert f"不到 {numbers[low]} " in label and (high is None or f"超过 {numbers[high]} " in label), label


def test_in_memory_reach_never_touches_disk_until_a_later_flush(tmp_path):
    agent = _agent(tmp_path)
    path = agent.home_paths.owner_decision_reach_counts_json
    note_decision_reach(agent, "model_selection", "point_off", flush=False)
    assert not path.exists(), "flush=False 的到达只进内存"
    assert decision_reach_summary(agent.home_paths, since=0)["points"]["model_selection"]["reached"] == 1
    note_decision_reach(agent, "planning", CALLED)
    stored = json.loads(path.read_text(encoding="utf-8"))["hours"]
    assert [sorted(points) for points in stored.values()] == [["model_selection", "planning"]]
