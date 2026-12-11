"""S1 监控资产：描述与历史（R2）、逻辑版本、一次需求一个监控（R1/A2）、声明 uses（B）与 /schedule 详情。

只用真实 SchedulerRepository、ConversationStore 和临时 owner 根，不触碰本机真实 home。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.assets.asset_description import apply_description
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.scheduler import monitor_state
from agent_py_agent.agent.scheduler.monitor_state import (
    MonitorAssetChange,
    RecentMonitorGuard,
    logic_changed_keys,
    monitor_description_block,
    monitor_logic_version,
    recent_monitor_candidates,
    set_monitor_description,
)
from agent_py_agent.agent.scheduler.repository import (
    SchedulerConflictError,
    SchedulerJobCreateRequest,
    SchedulerNotFoundError,
    SchedulerRecentMonitorExists,
    SchedulerRepository,
)
from agent_py_agent.agent.scheduler.tool import ScheduleTool, build_schedule_tool_model_spec
from agent_py_agent.tests.test_scheduler_tool import _Snapshot

_EVERY = {"schedule_kind": "every", "every_seconds": 1800}


# LLM: 合成 owner 只在 tmp 下；home=True 时调度根放在规范 data/scheduler 下，供资产目录与描述符读取。
# 函数用途: 构造只含调度工具所需事实的测试 Agent。
def _agent(tmp_path, *, thread="thread-1", request_id="request-1", home=False, window=None):
    root = tmp_path / "owner"
    store = ConversationStore(root / "conversation")
    for identifier in ("thread-1", "thread-2"):
        store.threads.write(ConversationThread(thread_id=identifier, canonical_user_id="user-1"))
    repository = SchedulerRepository(root / "data" / "scheduler" if home else root / "scheduler", owner_provider="feishu",
                                     owner_kind="user", owner_id="feishu/users/user-1", default_timezone="Asia/Shanghai")
    config = SimpleNamespace(timezone="Asia/Shanghai")
    if window is not None:
        config.scheduler_recent_monitor_window_seconds = window
    agent = SimpleNamespace(scheduler_repository=repository, config=config, conversation_store=store,
                            current_skill_snapshot=lambda: _Snapshot())
    if home:
        agent.home_paths = SimpleNamespace(owner_home_dir=root, owner_id="feishu/users/user-1", owner_kind="user")
    _turn(agent, thread=thread, request_id=request_id)
    return agent


def _turn(agent, *, thread="thread-1", request_id="request-1"):
    agent._current_run_params = RunParams(request_id=request_id, task_id="task-1", task_attributes={
        "conversation_thread_id": thread, "conversation_task_id": "task-1"})


def _call(agent, **params):
    result = ScheduleTool(agent).execute(params)
    return result, json.loads(result.output)


def _create(agent, call_id="c1", **extra):
    params = {"action": "create", "name": "邮箱巡检", "prompt": "检查邮箱并删除广告", "description": "每 30 分钟检查邮箱\n删除广告邮件",
              **_EVERY, "__tool_call_id": call_id, **extra}
    result, payload = _call(agent, **params)
    assert result.ok, (result.error_code, payload)
    return payload["job"]


def _rules(*, second=False, uses=None):
    rules = [{"id": "rule1", "name": "巡检", "use_llm": True, "prompt": "检查邮箱",
              "schedule": {"kind": "every", "every_seconds": 1800, "anchor_at": 1000}}]
    if uses is not None:
        rules[0]["uses"] = uses
    if second:
        rules.append({"id": "rule2", "name": "早报", "use_llm": True, "prompt": "汇报删除了多少广告",
                      "schedule": {"kind": "cron", "expression": "0 9 * * *", "timezone": "Asia/Shanghai"}})
    return rules


def _store_bytes(agent):
    path = agent.scheduler_repository.store_path
    return path.read_bytes() if path.exists() else b""


def _sidecar(agent, job_id):
    return agent.scheduler_repository.root / "descriptions" / f"{job_id}.json"


# LLM: 走真实运行账本：预留→认领→运行→结束，和生产每轮运行一样重写 store.json。
# 函数用途: 让监控完整跑一轮，返回结束后的 job 记录。
def _run_once(repository, job_id, *, rule_id=""):
    from agent_py_agent.agent.scheduler.repository import SchedulerRunFinish

    run = repository.reserve_manual_run(job_id, rule_id=rule_id)
    claimed = repository.claim_run(str(run["run_id"]), lease_seconds=60)
    repository.mark_run_running(str(claimed["run_id"]), str(claimed["claim_id"]))
    repository.finish_run(str(claimed["run_id"]), str(claimed["claim_id"]), SchedulerRunFinish(status="done", response="ok"))
    return repository.get_job(job_id)


# ---------------------------------------------------------------- R2：描述必填、逻辑改动必须更新描述


def test_create_requires_description_and_keeps_it_out_of_the_store(tmp_path):
    agent = _agent(tmp_path)
    for description, code in ((None, "ASSET_DESCRIPTION_STALE"), ("", "ASSET_DESCRIPTION_INVALID"),
                              ("长" * 4001, "ASSET_DESCRIPTION_INVALID")):
        params = {"action": "create", "name": "A", "prompt": "检查", **_EVERY}
        if description is not None:
            params["description"] = description
        result, payload = _call(agent, **params)
        assert not result.ok and result.error_code == code and result.effect_outcome == "not_started", payload
    assert _store_bytes(agent) == b""
    job = _create(agent)
    assert job["description"] == "每 30 分钟检查邮箱\n删除广告邮件" and job["description_revision"] == 1
    assert job["description_source"] == "agent" and job["description_updated_by"] == {"kind": "agent", "display": "agent"}
    assert job["logic_version"] == 1 and job["version"] == 1
    sidecar = json.loads(_sidecar(agent, job["job_id"]).read_text(encoding="utf-8"))
    assert sidecar["schema_version"] == "scheduler_monitor_description.v1" and sidecar["job_id"] == job["job_id"]
    assert sidecar["description"]["history"][0]["summary"] == "首次写入描述"
    assert "删除广告邮件" not in _store_bytes(agent).decode("utf-8")


@pytest.mark.parametrize("patch, key", [
    ({"prompt": "检查邮箱、删除广告并统计"}, "prompt"),
    ({"schedule_kind": "every", "every_seconds": 1200}, "schedule"),
    ({"precheck": {"tool_name": "read_file", "arguments": {"path": "inbox.txt"}}}, "precheck"),
    ({"postcheck": {"artifacts": [{"path": "report.md", "min_bytes": 1}]}}, "postcheck"),
    ({"skill_ids": ["reporting"]}, "skill_refs"),
    ({"uses": [{"kind": "script", "id": "mail_check"}]}, "uses"),
])
def test_single_job_logic_update_without_description_is_stale(tmp_path, patch, key):
    agent = _agent(tmp_path)
    job = _create(agent)
    before, sidecar_before = _store_bytes(agent), _sidecar(agent, job["job_id"]).read_bytes()
    result, payload = _call(agent, action="update", job_id=job["job_id"], expected_version=job["version"], **patch)
    assert not result.ok and result.error_code == "ASSET_DESCRIPTION_STALE" and result.effect_outcome == "not_started"
    assert "description" in payload["next_action"] and "不需要用户确认" in payload["next_action"]
    assert _store_bytes(agent) == before and _sidecar(agent, job["job_id"]).read_bytes() == sidecar_before
    result, payload = _call(agent, action="update", job_id=job["job_id"], expected_version=job["version"],
                            description="改过逻辑后的完整描述", **patch)
    assert result.ok, payload
    history = json.loads(_call(agent, action="get", job_id=job["job_id"])[0].output)["job"]["description_history"]
    assert payload["job"]["description_revision"] == 2 and key in history[-1]["summary"]


@pytest.mark.parametrize("change", ["prompt", "add_rule", "enabled", "rule_uses", "remove_rule"])
def test_rule_logic_update_without_description_is_stale(tmp_path, change):
    agent = _agent(tmp_path)
    job = _create(agent, rules=_rules(second=True), description="两条规则的监控")
    rules = _rules(second=True)
    if change == "prompt":
        rules[0]["prompt"] = "检查邮箱并标记"
    elif change == "add_rule":
        rules.append({**rules[1], "id": "rule3", "name": "晚报"})
    elif change == "enabled":
        rules[1]["enabled"] = False
    elif change == "rule_uses":
        rules[0]["uses"] = [{"kind": "workflow", "id": "round_flow"}]
    else:
        rules = rules[:1]
    before = _store_bytes(agent)
    result, _payload = _call(agent, action="update", job_id=job["job_id"], expected_version=job["version"], rules=rules)
    assert result.error_code == "ASSET_DESCRIPTION_STALE" and _store_bytes(agent) == before
    result, payload = _call(agent, action="update", job_id=job["job_id"], expected_version=job["version"], rules=rules,
                            description="更新后的两条规则说明")
    assert result.ok and payload["job"]["description_revision"] == 2, payload


def test_non_logic_updates_do_not_need_description(tmp_path):
    agent = _agent(tmp_path)
    job = _create(agent)
    for patch in ({"name": "邮箱巡检（改名）"}, {"delivery": {"mode": "local"}}, {"misfire_grace_seconds": 120},
                  {"policy": {"misfire": "skip"}}):
        current = agent.scheduler_repository.get_job(job["job_id"])
        result, payload = _call(agent, action="update", job_id=job["job_id"], expected_version=current["version"], **patch)
        assert result.ok, (patch, payload)
    current = agent.scheduler_repository.get_job(job["job_id"])
    result, payload = _call(agent, action="update_delivery", job_id=job["job_id"], expected_version=current["version"],
                            delivery={"mode": "none"})
    assert result.ok, payload
    assert json.loads(_call(agent, action="get", job_id=job["job_id"])[0].output)["job"]["description_revision"] == 1


def test_description_only_update_does_not_rewrite_job_and_history_is_capped(tmp_path):
    agent = _agent(tmp_path)
    job = _create(agent)
    store_before = _store_bytes(agent)
    for index in range(25):
        result, payload = _call(agent, action="update", job_id=job["job_id"], expected_version=job["version"],
                                description=f"第 {index} 次完善描述")
        assert result.ok, payload
    assert _store_bytes(agent) == store_before
    detail = json.loads(_call(agent, action="get", job_id=job["job_id"])[0].output)["job"]
    assert detail["version"] == job["version"] and detail["description_revision"] == 26
    assert [entry["revision"] for entry in detail["description_history"]] == list(range(7, 27))
    assert detail["description_history"][-1]["summary"] == "仅更新描述"
    stale, _ = _call(agent, action="update", job_id=job["job_id"], expected_version=job["version"] + 5, description="x")
    assert stale.error_code == "SCHEDULER_CONFLICT"


def test_repository_r2_check_runs_inside_the_write_lock(tmp_path):
    agent = _agent(tmp_path)
    repository = agent.scheduler_repository
    job = repository.get_job(_create(agent)["job_id"])
    target = {"kind": "script", "asset_id": "probe", "pinned_version": 1, "input_ref": {"inputs": {}}}
    from agent_py_agent.agent.assets.asset_description import AssetDescriptionError
    with pytest.raises(AssetDescriptionError) as error:
        repository.update_job(job["job_id"], patch={"execution_target": target}, expected_version=job["version"],
                              asset_change=MonitorAssetChange(require_description=True))
    assert error.value.code == "ASSET_DESCRIPTION_STALE"
    updated = repository.update_job(job["job_id"], patch={"execution_target": target}, expected_version=job["version"],
                                    asset_change=MonitorAssetChange(require_description=True, description="改由脚本执行"))
    assert updated["execution_target"]["asset_id"] == "probe"
    assert logic_changed_keys(job, updated) == ["execution_target"]
    # 不经工具的仓库更新（/schedule pause|notify、插件改通知、资产安装）不受 R2 约束。
    repository.update_job(job["job_id"], patch={"prompt": "仓库直改"}, expected_version=updated["version"])


# ---------------------------------------------------------------- 逻辑版本


def test_logic_version_ignores_runs_names_and_descriptions(tmp_path):
    agent = _agent(tmp_path)
    job = _create(agent)
    repository = agent.scheduler_repository
    current = _run_once(repository, job["job_id"])
    current = _run_once(repository, job["job_id"])
    assert current["version"] > job["version"] + 1 and monitor_logic_version(current) == 1
    result, payload = _call(agent, action="update", job_id=job["job_id"], expected_version=current["version"], name="改名")
    assert result.ok and payload["job"]["logic_version"] == 1
    result, payload = _call(agent, action="update", job_id=job["job_id"], expected_version=payload["job"]["version"],
                            prompt="新逻辑", description="新逻辑的描述")
    assert result.ok and payload["job"]["logic_version"] == 2
    composite = {"rules": [{"id": "a", "definition_generation": 3}, {"id": "b", "definition_generation": 1}],
                 "definition_generation_tombstones": {"": 9, "c": 2}}
    assert monitor_logic_version(composite) == 6 and monitor_logic_version({"rules": [{"id": "a", "definition_generation": 0}]}) == 1
    # 复合转回单任务时墓碑仍计入，逻辑版本不回落。
    assert monitor_logic_version({"definition_generation": 4, "definition_generation_tombstones": {"rule1": 3, "rule2": 2}}) == 9


# ---------------------------------------------------------------- R1 / A2：一次需求一个监控


def test_second_create_in_same_turn_is_refused_with_candidates_then_update_adds_rule(tmp_path):
    agent = _agent(tmp_path)
    first = _create(agent)
    before = _store_bytes(agent)
    result, payload = _call(agent, action="create", name="早报", prompt="每天 9 点汇报删了多少广告", description="早报",
                            schedule_kind="cron", cron="0 9 * * *", __tool_call_id="c2")
    assert not result.ok and result.error_code == "SCHEDULER_RECENT_MONITOR_EXISTS" and result.effect_outcome == "not_started"
    candidate = payload["recent_monitors"][0]
    assert candidate["job_id"] == first["job_id"] and candidate["alias"] == "job01" and candidate["name"] == "邮箱巡检"
    assert candidate["description_first_line"] == "每 30 分钟检查邮箱" and candidate["created_at"].endswith("Z")
    assert "update" in payload["next_action"] and "new_monitor_basis" in payload["next_action"]
    assert _store_bytes(agent) == before and len(agent.scheduler_repository.list_jobs()[0]) == 1
    result, payload = _call(agent, action="update", job_id=first["job_id"], expected_version=first["version"],
                            rules=_rules(second=True), description="每 30 分钟检查邮箱；每天 9 点汇报删了多少广告")
    assert result.ok, payload
    assert [rule["id"] for rule in payload["job"]["rules"]] == ["rule1", "rule2"]
    assert payload["job"]["logic_version"] > first["logic_version"] and len(agent.scheduler_repository.list_jobs()[0]) == 1


def test_new_monitor_basis_creates_and_is_stored(tmp_path):
    agent = _agent(tmp_path)
    _create(agent)
    basis = "再单独建一个监控，每天 9 点汇报"
    job = _create(agent, "c2", name="早报", new_monitor_basis=basis)
    assert job["creation_basis"] == basis
    stored = json.loads(_store_bytes(agent))["jobs"][job["job_id"]]
    assert stored["creation_basis"] == basis
    detail = json.loads(_call(agent, action="get", job_id=job["job_id"])[0].output)["job"]
    assert detail["creation_basis"] == basis
    for bad in ("", "长" * 501):
        result, _ = _call(agent, action="create", name="X", prompt="X", description="X", **_EVERY,
                          new_monitor_basis=bad, __tool_call_id="c9")
        assert result.error_code == "TOOL_INVALID_ARGUMENTS"
    result, _ = _call(agent, action="update", job_id=job["job_id"], expected_version=job["version"], new_monitor_basis=basis)
    assert result.error_code == "TOOL_INVALID_ARGUMENTS"


def test_source_request_id_replay_still_returns_original_job(tmp_path):
    agent = _agent(tmp_path)
    first = _create(agent)
    result, payload = _call(agent, action="create", name="邮箱巡检", prompt="检查邮箱并删除广告",
                            description="每 30 分钟检查邮箱\n删除广告邮件", **_EVERY, __tool_call_id="c1")
    assert result.ok and payload["deduplicated"] is True and payload["job"]["job_id"] == first["job_id"]
    assert "warnings" not in payload and len(agent.scheduler_repository.list_jobs()[0]) == 1
    # 升级前发出、不带 description 的同一工具调用重放，也照旧返回原监控。
    result, payload = _call(agent, action="create", name="邮箱巡检", prompt="检查邮箱并删除广告", **_EVERY, __tool_call_id="c1")
    assert result.ok and payload["deduplicated"] is True and payload["job"]["job_id"] == first["job_id"]


def test_other_thread_new_turn_outside_window_and_zero_window(tmp_path):
    agent = _agent(tmp_path)
    _create(agent)
    _turn(agent, thread="thread-2", request_id="request-2")
    _create(agent, "c2", name="另一会话")
    _turn(agent, thread="thread-1", request_id="request-3")
    result, _ = _call(agent, action="create", name="下一轮", prompt="p", description="d", **_EVERY, __tool_call_id="c3")
    assert result.error_code == "SCHEDULER_RECENT_MONITOR_EXISTS"
    zero = _agent(tmp_path / "zero", window=0)
    _create(zero)
    _turn(zero, request_id="request-9")
    _create(zero, "c2", name="下一轮允许")
    _turn(zero, request_id="request-9")
    result, _ = _call(zero, action="create", name="同轮拒绝", prompt="p", description="d", **_EVERY, __tool_call_id="c3")
    assert result.error_code == "SCHEDULER_RECENT_MONITOR_EXISTS"


def test_recent_candidates_match_only_same_thread_creator_and_window():
    now = 10_000.0
    guard = RecentMonitorGuard(3600, "turn-1")
    base = {"job_id": "job_a", "status": "active", "source_thread_id": "t1", "creator": {"channel": "feishu", "actor_id": "ou_a"},
            "created_at": now - 60, "source_request_id": "turn-0:call"}
    rows = [base, {**base, "job_id": "job_b", "creator": {"channel": "feishu", "actor_id": "ou_b"}},
            {**base, "job_id": "job_c", "status": "deleted"}, {**base, "job_id": "job_d", "source_thread_id": "t2"},
            {**base, "job_id": "job_e", "created_at": now - 7200},
            {**base, "job_id": "job_f", "created_at": now - 7200, "source_request_id": "turn-1:call-x"}]
    found = recent_monitor_candidates(rows, source_thread_id="t1", creator={"channel": "feishu", "actor_id": "ou_a"},
                                      guard=guard, now=now)
    assert [row["job_id"] for row in found] == ["job_a", "job_f"]
    zero = recent_monitor_candidates(rows, source_thread_id="t1", creator={"channel": "feishu", "actor_id": "ou_a"},
                                     guard=RecentMonitorGuard(0, "turn-1"), now=now)
    assert [row["job_id"] for row in zero] == ["job_f"]


def test_in_lock_guard_refuses_direct_repository_create(tmp_path):
    agent = _agent(tmp_path)
    first = _create(agent)
    repository = agent.scheduler_repository
    request = SchedulerJobCreateRequest(
        name="并发第二个", prompt="p", thread_id="thread-1", source_thread_id="thread-1", creator=first["creator"],
        schedule={"kind": "every", "every_seconds": 600, "timezone": "UTC", "anchor_at": 1000}, source_request_id="request-1:c7",
        asset_change=MonitorAssetChange(description="d", recent_guard=RecentMonitorGuard(3600, "request-1")))
    with pytest.raises(SchedulerRecentMonitorExists) as error:
        repository.create_job(request)
    assert error.value.details["recent_monitors"][0]["job_id"] == first["job_id"]
    assert len(list((repository.root / "descriptions").iterdir())) == 1


# ---------------------------------------------------------------- 声明 uses（B）与 R4 提示


def test_uses_validation_storage_shape_and_rule_merge(tmp_path):
    agent = _agent(tmp_path)
    for uses, code in (([{"kind": "monitor", "id": "x"}], "ASSET_KIND_INVALID"), ([{"kind": "script", "id": "../x"}], "TOOL_INVALID_ARGUMENTS"),
                       ([{"kind": "script", "id": f"s{index}"} for index in range(33)], "TOOL_INVALID_ARGUMENTS"),
                       ([{"kind": "script", "id": "x", "version": "1"}], "TOOL_INVALID_ARGUMENTS")):
        result, _ = _call(agent, action="create", name="A", prompt="p", description="d", **_EVERY, uses=uses)
        assert result.error_code == code
    duplicated = [{"kind": "script", "id": "b"}, {"kind": "skill", "id": "a"}, {"kind": "script", "id": "b"}]
    job = _create(agent, uses=duplicated, rules=_rules(second=True, uses=[{"kind": "workflow", "id": "round_flow"}]))
    assert job["uses"] == [{"kind": "script", "id": "b"}, {"kind": "skill", "id": "a"}]
    assert [rule["uses"] for rule in job["rules"]] == [[{"kind": "workflow", "id": "round_flow"}], []]
    stored = json.loads(_store_bytes(agent))["jobs"][job["job_id"]]
    assert stored["rule_uses"] == {"rule1": [{"kind": "workflow", "id": "round_flow"}]}
    assert all("uses" not in rule for rule in stored["rules"])
    # 规则不带 uses 保持原声明；显式空数组清空；删除规则一并删除其声明。
    rules = _rules(second=True)
    rules[1]["uses"] = [{"kind": "script", "id": "count_ads"}]
    result, payload = _call(agent, action="update", job_id=job["job_id"], expected_version=job["version"], rules=rules,
                            description="规则二也声明脚本")
    assert [rule["uses"] for rule in payload["job"]["rules"]] == [[{"kind": "workflow", "id": "round_flow"}],
                                                                  [{"kind": "script", "id": "count_ads"}]]
    result, payload = _call(agent, action="update", job_id=job["job_id"], expected_version=payload["job"]["version"],
                            rules=_rules(uses=[]), uses=[], description="只剩一条规则")
    assert result.ok and payload["job"]["uses"] == [] and payload["job"]["rules"][0]["uses"] == []
    stored = json.loads(_store_bytes(agent))["jobs"][job["job_id"]]
    assert "rule_uses" not in stored and "uses" not in stored
    assert monitor_state.monitor_declared_uses(stored) == {"uses": [], "rules": {}}


def test_uses_warnings_and_r4_with_real_owner_assets(tmp_path):
    from agent_py_agent.agent.assets.descriptor import AssetDescriptor
    from agent_py_agent.agent.assets.script_store import ScriptStore

    agent = _agent(tmp_path, home=True)
    home = agent.home_paths.owner_home_dir
    ScriptStore(home).save_script(AssetDescriptor("mail_check", "script", "邮箱巡检脚本"), "print('ok')\n")
    ScriptStore(home).save_script(AssetDescriptor("ad_counter", "script", "广告计数器"), "print('n')\n")
    result, payload = _call(agent, action="create", name="邮箱巡检", prompt="检查邮箱", **_EVERY, __tool_call_id="c1",
                            description="每 30 分钟用邮箱巡检脚本检查邮箱，再用广告计数器统计",
                            uses=[{"kind": "script", "id": "mail_check"}, {"kind": "workflow", "id": "not_yet_built"}])
    assert result.ok, payload
    codes = {(row["code"], row.get("id")) for row in payload["warnings"]}
    assert codes == {("ASSET_REF_NOT_FOUND", "not_yet_built"), ("DESCRIPTION_REF_MISSING", "ad_counter")}
    job = payload["job"]
    result, payload = _call(agent, action="update", job_id=job["job_id"], expected_version=job["version"],
                            uses=[{"kind": "script", "id": "mail_check"}, {"kind": "script", "id": "ad_counter"}],
                            description="每 30 分钟用邮箱巡检脚本检查邮箱，再用广告计数器统计")
    assert result.ok and "warnings" not in payload, payload


def test_monitor_adapter_projects_description_logic_version_and_uses(tmp_path):
    from agent_py_agent.agent.assets import monitor_adapter

    agent = _agent(tmp_path, home=True)
    home = agent.home_paths.owner_home_dir
    job = _create(agent, uses=[{"kind": "script", "id": "mail_check"}],
                  rules=_rules(second=True, uses=[{"kind": "skill", "id": "judge_rules"}]),
                  skill_ids=["reporting"], description="邮箱巡检：每 30 分钟检查\n第二行细节")
    for _ in range(3):
        _run_once(agent.scheduler_repository, job["job_id"], rule_id="rule1")
    raw = json.loads(_store_bytes(agent))["jobs"][job["job_id"]]
    assert raw["version"] > 1
    descriptor = monitor_adapter.get_monitor_descriptor(home, job["job_id"], raw)
    assert descriptor["summary"] == "邮箱巡检：每 30 分钟检查"
    assert descriptor["version"] == str(monitor_logic_version(raw)) != str(raw["version"])
    metadata = descriptor["metadata"]
    assert metadata["asset_description"]["revision"] == 1 and metadata["logic_version"] == monitor_logic_version(raw)
    assert metadata["declared_uses"] == {"uses": [{"kind": "script", "id": "mail_check"}],
                                         "rules": {"rule1": [{"kind": "skill", "id": "judge_rules"}]}}
    refs = metadata["asset_refs"]
    assert "mail_check" in refs["scripts"] and {"judge_rules", "reporting"} <= set(refs["skills"])
    assert {"kind": "script", "id": "mail_check"} in descriptor["refs"]
    listed = {row["id"]: row for row in monitor_adapter.list_monitor_descriptors(home)}
    assert listed[job["job_id"]]["summary"] == "邮箱巡检：每 30 分钟检查"
    # 提示词展示面的徽章按运行刷新，不读描述旁路文件。
    calls = []
    original = monitor_state.read_description_block
    monitor_state.read_description_block = lambda *a, **k: calls.append(a) or original(*a, **k)
    try:
        badge = monitor_adapter._monitor_badge(home, job["job_id"], raw)
    finally:
        monitor_state.read_description_block = original
    assert calls == [] and badge["summary"] == raw.get("prompt", "")
    # 绑定型监控（data/monitors）没有调度 job 时，沿用绑定 metadata 里的描述块。
    bound = monitor_adapter.save_monitor_binding(home, "bound_only", name="业务监控")
    assert bound["summary"] == ""
    path = home / "data" / "monitors" / "bound_only.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["metadata"]["asset_description"] = apply_description(None, "业务空间监控的说明", by_kind="agent")
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    assert monitor_adapter.get_monitor_descriptor(home, "bound_only")["summary"] == "业务空间监控的说明"


# ---------------------------------------------------------------- Wave 2 合同


def test_wave2_contract_functions_accept_home_repository_and_agent(tmp_path):
    agent = _agent(tmp_path, home=True)
    home = agent.home_paths.owner_home_dir
    job = _create(agent)
    result = set_monitor_description(home, job["job_id"], "回填描述", by_kind="agent", change_summary="R3 回填")
    assert result["description_revision"] == 2 and result["description_history"][-1]["summary"] == "R3 回填"
    set_monitor_description(agent, job["job_id"], "用户改写", by_kind="user", by_display="张三", expected_version=job["version"])
    block = monitor_description_block(agent.scheduler_repository, job["job_id"])
    assert block["revision"] == 3 and block["source"] == "user" and block["updated_by"]["display"] == "张三"
    assert monitor_description_block(home, job["job_id"]) == block
    with pytest.raises(SchedulerConflictError):
        set_monitor_description(agent, job["job_id"], "x", by_kind="agent", expected_version=job["version"] + 1)
    with pytest.raises(SchedulerNotFoundError):
        set_monitor_description(agent, "job_" + "0" * 32, "x", by_kind="agent")
    assert monitor_description_block(agent, "job_" + "0" * 32) is None


def test_tool_spec_documents_r1_and_examples_are_valid():
    from agent_py_agent.agent.contracts.tool_input_schema import validate_tool_input

    spec = build_schedule_tool_model_spec()
    assert "一次需求就是一个监控" in spec.description and "ASSET_DESCRIPTION_STALE" in spec.description
    properties = spec.input_schema["properties"]
    assert {"description", "uses", "new_monitor_basis"} <= set(properties)
    assert "uses" in properties["rules"]["items"]["properties"]
    for example in spec.hints.examples:
        params = json.loads(example)
        assert validate_tool_input(params, spec.input_schema).ok
        if params["action"] == "create":
            assert params["description"]


# ---------------------------------------------------------------- /schedule <ID>：TUI 与飞书同一份文本


def _simple_agent(tmp_path, identity):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    provider, kind, owner = identity
    return SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"), my_agent_owner_provider=provider,
                                   my_agent_owner_kind=kind, my_agent_owner_id=owner, enable_plugins=False), tmp_path)


def _repository_job(agent, name, *, rules=None, description=None, basis="", uses=None, now=1000.0):
    request = SchedulerJobCreateRequest(
        name=name, prompt="检查邮箱", thread_id="tui-thread", source_thread_id="tui-thread", creator={"local": True},
        schedule={"kind": "every", "every_seconds": 1800, "timezone": "UTC", "anchor_at": 1000}, rules=rules, now=now,
        precheck={"tool_name": "read_file", "arguments": {"path": "inbox.txt"}} if rules is None else None,
        asset_change=MonitorAssetChange(description=description, creation_basis=basis, uses=uses,
                                        rule_uses={"rule1": [{"kind": "script", "id": "mail_check"}]} if rules else None))
    return agent.scheduler_repository.create_job(request)[0]


def _schedule(agent, scope, text, monkeypatch):
    from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
    from agent_py_agent.agent.gateway_parts.control_service import (
        execute_gateway_conversation_control,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    monkeypatch.setattr("agent_py_agent.agent.gateway_parts.control_service._request_agent_for_scope", lambda *args: agent)
    paths = gateway_paths_from_root(Path(agent.home_paths.root) / "gateway")
    paths.root.mkdir(parents=True, exist_ok=True)
    return execute_gateway_conversation_control(agent, paths, parse_conversation_control(text), scope)


def test_schedule_detail_tui_feishu_admin_and_feishu_scoped_owner(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
    from agent_py_agent.agent.user_space.admin_channel_identity import bind_admin_channel_identity
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    local = _simple_agent(tmp_path / "local", ("local", "main", "main"))
    bind_admin_channel_identity(local.home_paths.root, "feishu", "ou_admin")
    rules = _rules(second=True)
    for rule in rules:
        rule.pop("uses", None)
    job = _repository_job(local, "邮箱巡检", rules=rules, description="每 30 分钟检查邮箱\n每天 9 点汇报", basis="再建一个")
    tui = _schedule(local, GatewayControlScope("local", "tui", "tui-1", resolved_owner=OwnerIdentity.local_main()),
                    f"/schedule {job['alias']}", monkeypatch)
    feishu_admin = _schedule(local, GatewayControlScope("ou_admin", "feishu", "oc_private", metadata={"channel_chat_type": "p2p"},
                                                        resolved_owner=OwnerIdentity.local_main()), f"/schedule {job['alias']}", monkeypatch)
    assert tui.ok and feishu_admin.ok and tui.message == feishu_admin.message
    assert "逻辑版本" not in tui.message and "第1版" not in tui.message
    lines = tui.message.splitlines()
    order = [next(index for index, line in enumerate(lines) if line.startswith(prefix)) for prefix in (
        "监控名（job01）：邮箱巡检", "描述：每 30 分钟检查邮箱", "每天 9 点汇报", "用了：", "- 脚本 mail_check",
        "创建依据：再建一个", "rule1：巡检（LLM）", "rule2：早报（LLM）", "执行目标：", "前置检查：", "通知:")]
    assert order == sorted(order)
    assert "时间：每 30 分钟" in lines[order[6]] and "引用：script:mail_check" in lines[order[6]]
    assert "时间：cron 0 9 * * *（Asia/Shanghai）" in lines[order[7]] and "引用：无" in lines[order[7]]
    assert tui.details["logic_version"] == 2 and tui.details["description_revision"] == 1
    feishu_owner = _simple_agent(tmp_path / "feishu", ("feishu", "user", "ou_x"))
    plain = _repository_job(feishu_owner, "飞书个人监控")
    scope = GatewayControlScope("ou_x", "feishu", "oc_p2p", metadata={"channel_chat_type": "p2p"},
                                resolved_owner=OwnerIdentity("feishu", "user", "ou_x"))
    view = _schedule(feishu_owner, scope, f"/schedule {plain['alias']}", monkeypatch)
    assert view.ok and "描述：暂无描述" in view.message and "用了：无" in view.message and "逻辑版本" not in view.message
    assert "rule1：飞书个人监控（LLM）  时间：每 30 分钟  引用：无" in view.message
    assert "前置检查：read_file；后置检查：无" in view.message and "执行目标：无（由模型按提示词执行）" in view.message
    listing = _schedule(feishu_owner, scope, "/schedule", monkeypatch)
    assert listing.ok and listing.message.splitlines()[1].startswith(f"监控名（{plain['alias']}）：飞书个人监控  running  创建者:")
    assert "描述" not in listing.message and "逻辑版本" not in listing.message


def test_schedule_detail_renders_4000_char_description_within_feishu_limits(tmp_path, monkeypatch):
    from agent_py_agent.agent.adapter.feishu_render import MAX_MESSAGE_CHARS, split_message
    from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    agent = _simple_agent(tmp_path, ("local", "main", "main"))
    text = "\n".join(("监控逻辑第%03d段：" % index + "检" * 60) for index in range(80))[:4000]
    job = _repository_job(agent, "长描述", description=text)
    result = _schedule(agent, GatewayControlScope("local", "tui", "tui-1", resolved_owner=OwnerIdentity.local_main()),
                       f"/schedule {job['alias']}", monkeypatch)
    assert result.ok and text in result.message
    im_result = _schedule(agent, GatewayControlScope("ou_x", "feishu", "oc_p2p", metadata={"channel_chat_type": "p2p"},
                                                     resolved_owner=OwnerIdentity.local_main()),
                          f"/schedule {job['alias']}", monkeypatch)
    assert im_result.ok and "共 4000 字，可在对话中让助手发送完整描述" in im_result.message
    assert len(im_result.message) <= MAX_MESSAGE_CHARS
    pieces = split_message(result.message)
    assert all(len(piece) <= MAX_MESSAGE_CHARS for piece in pieces) and "".join(pieces).replace("\n", "") == result.message.replace("\n", "")


# ---------------------------------------------------------------- 规模：200 个监控、每个 4000 字描述加满历史


def test_scale_200_monitors_full_descriptions_no_store_amplification(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
    from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
    from agent_py_agent.agent.gateway_parts.schedule_control import execute_schedule_control
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    agent = _agent(tmp_path)
    repository = agent.scheduler_repository
    jobs = [repository.create_job(SchedulerJobCreateRequest(
        name=f"监控{index:03d}", prompt="检" * 2000, thread_id="thread-1", creator={"local": True},
        schedule={"kind": "every", "every_seconds": 600, "timezone": "UTC", "anchor_at": 1000}, now=1000.0))[0]
        for index in range(200)]
    store_without = _store_bytes(agent)
    text = "描" * 3999
    for job in jobs:
        block = None
        for revision in range(21):
            block = apply_description(block, text + str(revision % 10), by_kind="agent", now=2000.0 + revision,
                                      change_summary="改" * 200)
        with repository._owned_store_write() as admission:
            monitor_state._write_description_block(repository, job["job_id"], block, admission)
    # 描述不进每轮重写的 store.json：写完 200 份满历史描述后 store 逐字节不变。
    assert _store_bytes(agent) == store_without
    sidecars = sorted((repository.root / "descriptions").iterdir())
    stamps = {path.name: (path.stat().st_mtime_ns, path.stat().st_size) for path in sidecars}
    assert len(sidecars) == 200 and sum(size for _mtime, size in stamps.values()) > 200 * (4000 + 20 * 200) * 3
    # 一次完整运行（预留→认领→运行→结束）只重写 store.json，不碰任何描述文件，也不把描述带进 store。
    _run_once(repository, jobs[0]["job_id"])
    after_run = _store_bytes(agent).decode("utf-8")
    assert "描" not in after_run and len(after_run.encode("utf-8")) < len(store_without) + 64 * 1024
    assert {path.name: (path.stat().st_mtime_ns, path.stat().st_size) for path in sidecars} == stamps
    monkeypatch.setattr("agent_py_agent.agent.gateway_parts.control_service._request_agent_for_scope", lambda *args: agent)
    scope = GatewayControlScope("local", "tui", "tui-1", resolved_owner=OwnerIdentity.local_main())
    started = time.perf_counter()
    listing = execute_schedule_control(agent, parse_conversation_control("/schedule"), scope)
    list_seconds = time.perf_counter() - started
    started = time.perf_counter()
    detail = execute_schedule_control(agent, parse_conversation_control(f"/schedule {jobs[150]['alias']}"), scope)
    detail_seconds = time.perf_counter() - started
    assert listing.ok and "描" not in listing.message
    assert detail.ok and "描述：" in detail.message and "第21版" not in detail.message and "逻辑版本" not in detail.message
    assert detail.message.count("描") >= 3999
    assert list_seconds < 5.0 and detail_seconds < 2.0, (list_seconds, detail_seconds)
    result, payload = _call(agent, action="list", limit=200)
    assert result.ok and len(payload["jobs"]) == 200 and all(row["description_revision"] == 21 for row in payload["jobs"])
    assert all(len(row["description"]) == 200 for row in payload["jobs"])


# ---------------------------------------------------------------- 工作流改了：结果里列出用到它的监控（本机 main 与飞书 owner）


# 工作流步骤改变后，保存、发布和回滚的回执都说明哪些监控会使用新内容。
@pytest.mark.parametrize("identity", [("local", "main", "main"), ("feishu", "user", "ou_review")])
def test_workflow_change_lists_monitors_to_review(tmp_path, monkeypatch, identity):
    from agent_py_agent.agent.agent_core.host_turn_scope import host_turn_scope
    from agent_py_agent.agent.assets.monitor_adapter import save_monitor_binding
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "home"))
    provider, kind, owner = identity
    agent = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"), enable_plugins=False,
                                    enable_tools=True, my_agent_owner_provider=provider, my_agent_owner_kind=kind,
                                    my_agent_owner_id=owner), tmp_path / "ws")
    tool = agent.tools.tools["workflows"]

    def flow(timeout_seconds):
        return {"descriptor": {"id": "round_flow", "kind": "workflow", "name": "round_flow", "access_targets": [],
                               "data_sources": [], "credential_refs": [], "io_contract": {}},
                "steps": [{"step_id": "judge", "name": "分析日志", "timeout_seconds": timeout_seconds,
                           "mode": "llm_skill_analysis"}]}

    def call(**params):
        result = tool.execute(params)
        assert result.ok, result.output
        return json.loads(result.output)

    save_basis = "把 round_flow 的步骤超时改成 180 秒"
    publish_basis = "发布步骤超时为 240 秒的 round_flow 草稿"
    rollback_basis = "把 round_flow 回滚到第 2 版"
    # 保存、发布和回滚都沿原审批门使用用户本轮原话。
    params = RunParams(run_id="review-run", request_id="review-request", attempt_id="review-attempt",
                       allowed_tools=["workflows"], save=False, source="gateway",
                       root_user_prompt=f"{save_basis}。{publish_basis}。{rollback_basis}。")
    with host_turn_scope(agent, "", params, reason="workflow_test", tool_rounds=1) as turn:
        first = call(action="save", workflow_id="round_flow", definition=flow(120), description="分析日志，最长 120 秒")
        _repository_job(agent, "日志巡检", description="每 30 分钟跑 round_flow",
                        uses=[{"kind": "workflow", "id": "round_flow"}])
        _repository_job(agent, "别的巡检", description="跑别的工作流", uses=[{"kind": "workflow", "id": "other_flow"}])
        save_monitor_binding(agent.home_paths.owner_home_dir, "pinned_watch", workflow_ids=["round_flow"],
                             upgrade_policy="pinned")
        # 有监控依赖后保存要带 expected_revision（原有的 G1）；不带时的拒绝里列了依赖方，带上以后保存成功也要提醒。
        changed = call(action="save", workflow_id="round_flow", definition=flow(180),
                       description="分析日志，最长 180 秒", expected_revision=first["descriptor"]["revision"],
                       change_basis=save_basis)
        drafted = call(action="save", workflow_id="round_flow", draft=True, definition=flow(240))
        published = call(action="publish", workflow_id="round_flow", description="分析日志，最长 240 秒",
                         expected_revision=changed["descriptor"]["revision"], change_basis=publish_basis)
        rolled = call(action="rollback", workflow_id="round_flow", to_version=2, change_basis=rollback_basis,
                      expected_revision=published["descriptor"]["revision"])
        turn.runtime_status = "ok"
    for data in (changed, published, rolled):
        note = data["monitor_usage_note"]
        assert note.startswith("用它的监控：") and note.endswith("，下一轮起使用新内容")
        assert set(note.removeprefix("用它的监控：").removesuffix("，下一轮起使用新内容").split("、")) == {
            "日志巡检", "pinned_watch",
        }
        assert "schedule get" not in note and "schedule update" not in note
    assert "monitor_usage_note" not in first and "monitor_usage_note" not in drafted


@pytest.mark.parametrize("identity,channel,user_id", [
    (("local", "main", "main"), "tui", "local-agent"),
    (("feishu", "user", "ou_view_user"), "feishu", "ou_view_user"),
])
def test_schedule_detail_shows_used_assets_workflow_steps_and_caps_long_workflows(
    tmp_path, monkeypatch, identity, channel, user_id,
):
    from agent_py_agent.agent.adapter.feishu_render import MAX_MESSAGE_CHARS
    from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
    from agent_py_agent.agent.gateway_parts.control_service import (
        GatewayControlScope,
        execute_gateway_conversation_control,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths
    from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool
    from agent_py_agent.agent.tooling.workflows_tool import WorkflowsTool
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    agent = _simple_agent(tmp_path, identity)
    home = agent.home_paths.owner_home_dir
    descriptor = {"name": "占位", "access_targets": [], "data_sources": [], "credential_refs": [],
                  "io_contract": {"inputs": [], "outputs": ["result"]}}
    secret = "sk-live-" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4"

    for sid, sname, sdesc in (
        ("fetch_alerts", "拉取告警", "拉最近 2 分钟告警\n忽略心跳"),
        ("pre_filter", "预筛脚本", "过滤重复告警指纹\n第二行"),
    ):
        res = ScriptsTool(home).execute({
            "action": "register", "effects": "read_only", "script_id": sid,
            "code": "print(1)\n", "descriptor": {**descriptor, "name": sname}, "description": sdesc,
        })
        assert res.ok, res.output

    for kdir, kname, kdesc in (
        ("judge_rules", "研判规则", "按等级研判是否需要升级"),
        ("duty_roster", "值班排班", "核对当前班次负责人"),
    ):
        sdir = home / "skills" / kdir
        sdir.mkdir(parents=True)
        (sdir / "SKILL.md").write_text(f"---\nname: {kname}\ndescription: {kdesc}\n---\n正文\n")

    sub_saved = WorkflowsTool(home).execute({
        "action": "save", "workflow_id": "notify_oncall",
        "definition": {
            "descriptor": {"name": "通知值班", "access_targets": [], "data_sources": [], "credential_refs": [], "io_contract": {}},
            "steps": [{"step_id": "send", "name": "发消息", "mode": "notification"}],
        },
        "description": "发飞书\n附告警摘要",
    })
    assert sub_saved.ok, sub_saved.output

    target_saved = WorkflowsTool(home).execute({
        "action": "save", "workflow_id": "alert_triage",
        "definition": {
            "descriptor": {"name": "告警研判流", "access_targets": [], "data_sources": [], "credential_refs": [], "io_contract": {}},
            "steps": [
                {"step_id": "fetch", "name": "取告警", "mode": "deterministic_script", "script_id": "fetch_alerts"},
                {"step_id": "judge", "name": "判等级", "mode": "llm_skill_analysis", "skill_ids": ["judge_rules"]},
                {"step_id": "notify", "name": "通知", "mode": "subworkflow", "subworkflow_ref": "notify_oncall"},
            ],
        },
        "description": "拉取告警、结合规则研判并通知值班\n详细步骤说明",
    })
    assert target_saved.ok, target_saved.output

    long_steps = [
        {"step_id": f"step{idx:02d}", "name": f"第{idx}步", "mode": "deterministic_script", "script_id": "fetch_alerts"}
        for idx in range(1, 12)
    ]
    long_saved = WorkflowsTool(home).execute({
        "action": "save", "workflow_id": "long_triage",
        "definition": {
            "descriptor": {"name": "十一长流程", "access_targets": [], "data_sources": [], "credential_refs": [], "io_contract": {}},
            "steps": long_steps,
        },
        "description": "包含十一步的合成长流程",
    })
    assert long_saved.ok, long_saved.output

    resolved = (OwnerIdentity.local_main() if identity[0] == "local"
                else OwnerIdentity(identity[0], identity[1], identity[2]))
    scope = GatewayControlScope(
        user_id, channel, "conv-synth",
        metadata={"channel_chat_type": "p2p"} if channel == "feishu" else {},
        resolved_owner=resolved,
    )
    creator = {"local": True} if channel == "tui" else {"channel": "feishu", "actor_id": user_id}
    mon_desc = (
        "每 5 分钟先跑预筛脚本，再执行告警研判流。" + ("说" * 1700)
        + f" 内部路径 /Users/synth/secret/monitor.json api_key={secret}"
    )
    job = agent.scheduler_repository.create_job(SchedulerJobCreateRequest(
        name="核心告警监控", prompt="synthetic", thread_id="thread-synth", source_thread_id="thread-synth",
        creator=creator, now=1000.0,
        schedule={"kind": "every", "every_seconds": 300, "timezone": "UTC", "anchor_at": 1000},
        execution_target={"kind": "workflow", "asset_id": "alert_triage", "pinned_version": 1},
        skill_refs=[{"stable_id": "owner:值班排班", "content_sha256": "a" * 64}],
        asset_change=MonitorAssetChange(
            description=mon_desc,
            uses=[{"kind": "script", "id": "pre_filter"}],
        ),
    ))[0]

    paths = gateway_paths(agent)
    paths.root.mkdir(parents=True, exist_ok=True)
    res = execute_gateway_conversation_control(agent, paths, parse_conversation_control(f"/schedule {job['alias']}"), scope)
    assert res.ok, res.message
    msg = res.message

    desc_pos = msg.index("描述：每 5 分钟先跑预筛脚本")
    used_pos = msg.index("用了：\n")
    steps_pos = msg.index("步骤：\n")
    target_pos = msg.index("执行目标：workflow:alert_triage（固定 v1）")
    assert desc_pos < used_pos < steps_pos < target_pos

    assert "- 工作流 告警研判流（拉取告警、结合规则研判并通知值班）" in msg
    assert "- 脚本 预筛脚本（过滤重复告警指纹）" in msg
    assert "- skill 值班排班（核对当前班次负责人）" in msg
    assert "1. fetch：脚本 拉取告警（拉最近 2 分钟告警）" in msg
    assert "2. judge：模型 + skill 研判规则（按等级研判是否需要升级）" in msg
    assert "3. notify：子工作流 通知值班（发飞书）" in msg

    assert "逻辑版本" not in msg
    assert "第1版" not in msg
    assert secret not in msg
    assert "/Users/synth" not in msg
    if channel == "feishu":
        assert "可在对话中让助手发送完整描述" in msg
        assert len(msg) <= MAX_MESSAGE_CHARS
    else:
        assert "说" * 1700 in msg

    rule_job = agent.scheduler_repository.create_job(SchedulerJobCreateRequest(
        name="复合规则长流程监控", prompt="", thread_id="thread-synth", source_thread_id="thread-synth",
        creator=creator, now=1001.0,
        schedule={"kind": "every", "every_seconds": 600, "timezone": "UTC", "anchor_at": 1000},
        rules=[{
            "id": "rule1", "name": "跑长流程", "enabled": True, "use_llm": False, "prompt": "",
            "schedule": {"kind": "every", "every_seconds": 600, "timezone": "UTC", "anchor_at": 1000},
            "execution_target": {"kind": "workflow", "asset_id": "long_triage", "pinned_version": 1},
        }],
        asset_change=MonitorAssetChange(
            description="复合规则触发十一步工作流",
            rule_uses={"rule1": [{"kind": "script", "id": "pre_filter"}]},
        ),
    ))[0]
    long_res = execute_gateway_conversation_control(
        agent, paths, parse_conversation_control(f"/schedule {rule_job['alias']}"), scope,
    )
    assert long_res.ok, long_res.message
    lmsg = long_res.message
    assert "- 工作流 十一长流程（包含十一步的合成长流程）" in lmsg
    assert "- 脚本 预筛脚本（过滤重复告警指纹）" in lmsg
    assert "1. step01：脚本 拉取告警（拉最近 2 分钟告警）" in lmsg
    assert "8. step08：脚本 拉取告警（拉最近 2 分钟告警）" in lmsg
    assert "9. step09" not in lmsg
    assert "…共 11 步" in lmsg
    assert len(lmsg) <= MAX_MESSAGE_CHARS
