# LLM: 真实SimpleAgent注册的scripts工具与真实调度账本，TUI(local/main)与飞书owner同测；不调用模型。
# 模块用途: 守住12-11用户决定：固定脚本、监控都能按大白话找，和 skill_search 同一套打分；中文查询里的少见词
#   （"周报"）不被"统计/汇总/报告"这类处处都有的词压下去（MiniMax 第 5 轮 s61：周报排在 8 名外，模型重写了一遍）。

import pytest

from agent_py_agent.agent.agent_core.host_turn_scope import host_turn_scope
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.workflow_store import (
    WorkflowDefinition,
    WorkflowStepSpec,
    WorkflowStore,
)
from agent_py_agent.agent.capability.router import CapabilityCard, rank_cards
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.scheduler.monitor_state import MonitorAssetChange
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests.test_fixed_asset_change_approval import (
    CODE_V1,
    SCHEDULE_OWNERS,
    _ok,
    _schedule,
    _schedule_host,
    _tool,
)

IDENTITIES = [("local", "main", "main"), ("feishu", "user", "ou_searchprobe")]
QUERY = "周报 数据汇总 报告"
# 与第 5 轮现场同形：一堆名字带"统计"的资产（同义词组 归纳/汇总/统计 会让它们每个查询词都命中），外加一个周报。
COMMON = [(f"cnt{i}", f"统计 sales{i}.csv 行数", f"统计 data/sales{i}.csv 的行数，汇总成一句报告") for i in range(8)]
WEEKLY = ("weekly", "销售周报", "汇总本周 sales 数据，生成销售周报")


def _agent(tmp_path, monkeypatch, identity):
    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "home"))
    provider, kind, owner = identity
    return SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"), enable_plugins=False,
                                   enable_tools=True, my_agent_owner_provider=provider, my_agent_owner_kind=kind,
                                   my_agent_owner_id=owner), tmp_path / "ws")


def test_rare_query_word_outranks_words_every_asset_has():
    cards = [CapabilityCard(id=asset_id, kind="workflow", name=name, description=text)
             for asset_id, name, text in [*COMMON, WEEKLY]]
    assert [hit.card.id for hit in rank_cards(QUERY, cards)][0] == "weekly"


@pytest.mark.parametrize("identity", IDENTITIES)
def test_scripts_search_finds_the_weekly_report_first(tmp_path, monkeypatch, identity):
    agent = _agent(tmp_path, monkeypatch, identity)
    seed = RunParams(run_id="seed", request_id="seed", attempt_id="seed", save=False, source="gateway",
                     root_user_prompt="建好统计脚本和周报")
    with host_turn_scope(agent, "", seed, reason="seed", tool_rounds=1) as turn:
        for asset_id, name, text in [*COMMON, WEEKLY]:
            _ok(_tool(agent, "scripts", action="save", effects="read_only", script_id=asset_id, code=CODE_V1, description=f"{name}：{text}"))
        turn.runtime_status = "ok"
    scripts = _ok(_tool(agent, "scripts", action="find", query=QUERY))["scripts"]
    assert scripts[0]["script_id"] == "weekly" and "周报" in scripts[0]["description"]
    result, payload = _tool(agent, "scripts", action="find")
    assert not result.ok and result.error_code == "TOOL_INVALID_ARGUMENTS" and payload["required"] == ["query"]


@pytest.mark.parametrize("identity", IDENTITIES)
def test_scripts_find_removed_workflow_by_name_or_id(tmp_path, monkeypatch, identity):
    agent = _agent(tmp_path, monkeypatch, identity)
    home = agent.home_paths.owner_home_dir
    definition = WorkflowDefinition(
        AssetDescriptor("weekly-flow", "workflow", "销售周报"),
        (WorkflowStepSpec("read", "取数", "script", script_id="weekly"),
         WorkflowStepSpec("report", "汇总", "agent_task", depends_on=("read",), description="列出本周异常")),
    )
    store = WorkflowStore(home, workspace_root=agent.effective_workspace_root)
    store.save_workflow(definition)
    store.save_workflow(WorkflowDefinition(
        AssetDescriptor("project-flow", "workflow", "项目周报"), definition.steps,
    ), target_scope="workspace")
    WorkflowStore.for_global_admin(tmp_path / "home").save_workflow(WorkflowDefinition(
        AssetDescriptor("global-flow", "workflow", "全局周报"), definition.steps,
    ))
    path = home / "workflows" / "weekly-flow" / "workflow.json"
    before = path.read_bytes()

    def find(query):
        return _ok(_tool(agent, "scripts", action="find", query=query))["legacy_workflow"]

    expected = {
        query: ("found", row.descriptor.id)
        for row in store.list_workflows()
        for query in (row.descriptor.id, row.descriptor.name, f"workflow:{row.descriptor.id}")
    }
    assert {asset_id for _, asset_id in expected.values()} == {"weekly-flow", "project-flow", "global-flow"}
    results = {query: find(query) for query in expected}
    assert {query: (row["status"], row.get("workflow_id")) for query, row in results.items()} == expected
    hit = results["销售周报"]
    assert hit == results["weekly-flow"]
    assert hit["read_only"] is True and hit["workflow_id"] == "weekly-flow"
    assert "已去掉的工作流" in hit["note"] and "pre_script" in hit["note"]
    for row in results.values():
        assert row["read_only"] is True and row["steps"] == [step.to_dict() for step in definition.steps]
    missing = find("weekly-flow-old")
    assert missing["status"] == "not_found" and "没有这个工作流" in missing["note"]
    assert "工作流已去掉" in missing["note"] and "固定脚本" in missing["note"] and "监控" in missing["note"]
    assert path.read_bytes() == before
    spec = agent.tools.tools["scripts"].model_spec
    assert "工作流已去掉" in spec.hints.deferred_summary and "find" in spec.hints.deferred_summary


@pytest.mark.parametrize("identity", IDENTITIES)
def test_workflow_search_loads_scripts_for_next_call(tmp_path, monkeypatch, identity):
    agent = _agent(tmp_path, monkeypatch, identity)
    loaded = {}
    for query in ("工作流", "workflow", "workflows"):
        result, payload = _tool(agent, "tool_search", query=query)
        assert result.ok, payload
        loaded[query] = result.result_envelope["tool_search"]["loaded_tool_names"]
        assert loaded[query] == payload["loaded_for_next_model_call"]
    assert all("scripts" in names for names in loaded.values()), loaded


@pytest.mark.parametrize("owner", SCHEDULE_OWNERS)
def test_schedule_search_finds_the_monitor_by_plain_words(tmp_path, owner):
    host = _schedule_host(tmp_path, owner)
    # 宿主侧直接建（代表用户早先在不同会话里建好的监控；同一会话连建会被"一次需求一个监控"拦下）。
    for index, (_asset_id, name, text) in enumerate([*COMMON, WEEKLY]):
        host.scheduler_repository.create_job(SchedulerJobCreateRequest(
            name=name, prompt=text, thread_id="thread-1", source_thread_id=f"thread-{index}", creator={"local": True},
            schedule={"kind": "every", "every_seconds": 3600, "timezone": "UTC", "anchor_at": 1000}, now=1000.0,
            asset_change=MonitorAssetChange(description=text)))
    jobs = _ok(_schedule(host, "gateway", "那个周报监控", action="search", query=QUERY))["jobs"]
    assert jobs[0]["name"] == "销售周报" and jobs[0]["status"] == "active" and jobs[0]["job_id"].startswith("job_")
    # 漏了 query：明确说缺什么、怎么填，不是"调度不可用、结果未知"。
    result, payload = _schedule(host, "gateway", "那个周报监控", action="search")
    assert not result.ok and result.error_code == "TOOL_INVALID_ARGUMENTS" and "query" in payload["error"], payload
    assert result.effect_outcome == "not_started"
