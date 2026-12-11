# LLM: 真实SimpleAgent注册的scripts/workflows工具与真实调度账本，TUI(local/main)与飞书owner同测；不调用模型。
# 模块用途: 守住12-11用户决定：固定脚本、工作流、监控都有 search，和 skill_search 同一套打分；中文查询里的少见词
#   （"周报"）不被"统计/汇总/报告"这类处处都有的词压下去（MiniMax 第 5 轮 s61：周报工作流排在 8 名外，模型重写了一遍）。
from pathlib import Path

import pytest

from agent_py_agent.agent.agent_core.host_turn_scope import host_turn_scope
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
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


def _descriptor(asset_id, name, kind="script"):
    return {"id": asset_id, "kind": kind, "name": name, "access_targets": [], "data_sources": [],
            "credential_refs": [], "io_contract": {"inputs": [], "outputs": ["ok"] if kind == "script" else []}}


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
def test_scripts_and_workflows_search_find_the_weekly_report_first(tmp_path, monkeypatch, identity):
    agent = _agent(tmp_path, monkeypatch, identity)
    seed = RunParams(run_id="seed", request_id="seed", attempt_id="seed", save=False, source="gateway",
                     root_user_prompt="建好统计脚本、工作流和周报")
    with host_turn_scope(agent, "", seed, reason="seed", tool_rounds=1) as turn:
        for asset_id, name, text in [*COMMON, WEEKLY]:
            _ok(_tool(agent, "scripts", action="register", effects="read_only", script_id=asset_id,
                      descriptor=_descriptor(asset_id, name), code=CODE_V1, description=text))
            steps = [{"step_id": "run", "name": name, "mode": "deterministic_script", "script_id": asset_id}]
            _ok(_tool(agent, "workflows", action="save", workflow_id=f"{asset_id}_flow", description=text,
                      definition={"descriptor": _descriptor(f"{asset_id}_flow", name, "workflow"), "steps": steps}))
        turn.runtime_status = "ok"
    scripts = _ok(_tool(agent, "scripts", action="search", query=QUERY, limit=3))["scripts"]
    assert scripts[0]["script_id"] == "weekly" and scripts[0]["name"] == "销售周报" and len(scripts) == 3
    workflows = _ok(_tool(agent, "workflows", action="search", query=QUERY))["workflows"]
    assert workflows[0]["workflow_id"] == "weekly_flow" and "周报" in workflows[0]["description"]
    # 一条坏记录不让搜索失败：可读的照常排，坏的单独列出。
    broken = Path(agent.tools.tools["workflows"].owner_home) / "workflows" / "broken_wf"
    broken.mkdir(parents=True)
    (broken / "workflow.json").write_text("{not json", encoding="utf-8")
    found = _ok(_tool(agent, "workflows", action="search", query=QUERY))
    assert found["workflows"][0]["workflow_id"] == "weekly_flow"
    assert [row["workflow_id"] for row in found["unreadable"]] == ["broken_wf"]
    result, payload = _tool(agent, "scripts", action="search")
    assert not result.ok and result.error_code == "TOOL_INVALID_ARGUMENTS" and payload["required"] == ["query"]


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
