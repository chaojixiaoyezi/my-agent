"""工具规则经真实后台车道运行脚本，失败与恢复均回到布置监控的会话。"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.conversation.host_actor import actor_from_scope
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests.test_scheduler_runtime import _Backend, _RetryDelivery


def _script_monitor(workspace, home, provider, owner_id, *, effects="read_only", repair_prompt=""):
    agent = SimpleAgent(AgentConfig(model_backend="echo", enable_plugins=False, my_agent_home=str(home),
        my_agent_owner_provider=provider, my_agent_owner_kind="main" if provider == "local" else "user",
        my_agent_owner_id=owner_id), workspace)
    agent.backend = _Backend()
    agent.scheduler_service.monitor_jitter_window_seconds = 0
    channels = _RetryDelivery()
    channels.status = "not_applicable" if provider == "local" else "sent"
    agent.delivery_service = channels
    store = agent.conversation_store
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=channels)
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store, "scheduler_service": agent.scheduler_service})
    origin = store.threads.get_or_create({
        "channel": provider, "channel_conversation_id": "oc_monitor_fixture", "channel_user_id": owner_id,
        "canonical_user_id": owner_id, "owner_id": agent.home_paths.owner_id,
        "owner_home": str(agent.home_paths.owner_home_dir), "cwd": str(workspace),
    })
    params = RunParams(request_id="script-monitor-fixture", task_attributes={"conversation_thread_id": origin.thread_id})
    if provider == "feishu":
        params.host_channel_actor = actor_from_scope(agent, SimpleNamespace(channel=provider,
            channel_conversation_id="oc_monitor_fixture", channel_user_id=owner_id), origin.thread_id, params.request_id)
    agent._current_run_params = params
    scripts = ScriptStore(agent.home_paths.owner_home_dir, workspace_root=workspace)
    script = AssetDescriptor(id="monitor_probe", kind="script", name="合成探测", metadata={"effects": effects})
    scripts.save_script(script, 'raise ValueError("zzlt-l5b boom")')
    tool = ScheduleTool(agent)
    rule = {"id": "probe", "name": "每分钟探测", "use_llm": False,
            "tool": {"name": "scripts", "arguments": {"action": "run", "script_id": script.id}},
            "schedule": {"kind": "every", "every_seconds": 60, "anchor_at": 1000, "timezone": "UTC"}}
    if repair_prompt:
        rule["prompt"] = repair_prompt
    with patch("agent_py_agent.agent.scheduler.tool.time.time", return_value=900):
        created = tool.execute({"action": "create", "name": "脚本监控", "description": "每分钟探测一次",
                                "rules": [rule], "delivery": {"mode": "origin"}})
    assert created.ok, created.output
    return SimpleNamespace(agent=agent, scripts=scripts, script=script, tool=tool, origin=origin,
        job_id=json.loads(created.output)["job"]["job_id"], scheduler=scheduler)


def _round(case, due):
    case.agent.scheduler_service.enqueue_ready_runs(now=due)
    repo = case.agent.scheduler_repository
    run, = [r for r in repo.queued_runs(now=due) if r["job_id"] == case.job_id]
    case.scheduler.tick_thread(run["thread_id"], now=due + 1)
    rows, errors = repo.history(job_id=case.job_id)
    assert not errors
    return next(row for row in rows if row["run_id"] == run["run_id"])


def _episode(case):
    rounds = []
    for count, due in enumerate((1000, 1060, 1120, 1180)):
        if count == 2:
            case.scripts.save_script(case.script, "import json\nprint(json.dumps({'ok': True}))")
        row = _round(case, due)
        result = case.tool.execute({"action": "get", "job_id": case.job_id})
        assert result.ok, result.output
        job = json.loads(result.output)["job"]
        messages = case.agent.conversation_store.messages.recent(case.origin.thread_id, limit=20)
        notices = [r for r in messages if (r.metadata or {}).get("monitor_attention_notice")]
        attempts = [r for r in case.agent.delivery_service.attempts
                    if r[0].idempotency_key.startswith("monitor-attention:")]
        rounds.append(SimpleNamespace(run=row, job=job, notices=notices, attempts=attempts))
    return rounds


@pytest.fixture(scope="module", params=[("local", "main"), ("feishu", "ou_monitor_fixture")])
def episode(request, tmp_path_factory):
    provider, owner_id = request.param
    workspace = tmp_path_factory.mktemp(provider)
    case = _script_monitor(workspace, workspace / "home", provider, owner_id)
    try:
        yield case, _episode(case)
    finally:
        case.agent.scheduler_service.monitor_pool.shutdown()


def test_script_tool_records_each_real_exit_without_a_model_turn(episode):
    case, rounds = episode
    assert [r.run["status"] for r in rounds] == ["failed", "failed", "done", "done"]
    assert len({r.run["run_id"] for r in rounds}) == 4
    for r in rounds[:2]:
        assert r.run["error_code"] == "SCRIPT_EXIT_NONZERO"
        assert r.run["error_message"] == "ValueError: zzlt-l5b boom"
        assert r.run["structured_result"]["exit_code"] == 1
        assert r.run["structured_result"]["needs_repair"] is True
        assert r.job["rules"][0]["result"]["value"]["needs_repair"] is True
    repo = case.agent.subagents.runtime_db
    for r in rounds:
        root = repo.agent_run_for_run_id(r.run["run_id"])
        assert root["current_attempt_generation"] == 1
    assert not case.agent.backend.prompts


@pytest.mark.parametrize(("provider", "owner_id"), [("local", "main"), ("feishu", "ou_monitor_fixture")])
def test_explicit_repair_prompt_cannot_remount_a_terminal_script(tmp_path, provider, owner_id):
    case = _script_monitor(tmp_path, tmp_path / "home", provider, owner_id, repair_prompt="继续处理已暂停的步骤")
    try:
        row = _round(case, 1000)
        assert row["status"] == "failed" and row["error_code"] == "SCRIPT_EXIT_NONZERO"
        assert row["structured_result"]["needs_repair"] is True
        assert not case.agent.backend.prompts
    finally:
        case.agent.scheduler_service.monitor_pool.shutdown()


@pytest.mark.parametrize(("provider", "owner_id"), [("local", "main"), ("feishu", "ou_monitor_fixture")])
def test_unknown_effect_keeps_the_original_cause_and_settlement(tmp_path, provider, owner_id):
    case = _script_monitor(tmp_path, tmp_path / "home", provider, owner_id, effects="external")
    try:
        row = _round(case, 1000)
        assert row["error_code"] == "TOOL_OPERATION_OUTCOME_UNKNOWN"
        assert row["error_message"] == "ValueError: zzlt-l5b boom"
        job = case.agent.scheduler_repository.get_job(case.job_id)
        item, = job["attention"]["uncertain"]
        assert item["scheduler_run_id"] == row["run_id"] and item["decision"] is None
        attempt, = case.agent.delivery_service.attempts
        assert "SCRIPT_EXIT_NONZERO：ValueError: zzlt-l5b boom" in attempt[1].content
        assert '重做一次' in attempt[1].content and '/schedule' not in attempt[1].content
        assert not case.agent.backend.prompts
    finally:
        case.agent.scheduler_service.monitor_pool.shutdown()


def test_each_transition_reaches_its_origin_once(episode):
    case, rounds = episode
    if case.agent.home_paths.owner_provider == "local":
        assert [len(r.notices) for r in rounds] == [1, 1, 2, 2]
        notices = rounds[-1].notices
        assert [r.metadata["monitor_attention_notice"]["event"] for r in notices] == ["first_failure", "recovered"]
        delivered = [r.content for r in notices]
    else:
        assert [len(r.attempts) for r in rounds] == [1, 1, 2, 2]
        attempts = rounds[-1].attempts
        assert all(ctx.channel == "feishu" and ctx.target == case.origin.canonical_user_id
                   and receipt.delivery_status == "sent" for ctx, _, receipt in attempts)
        assert len({ctx.idempotency_key for ctx, _, _ in attempts}) == 2
        delivered = [envelope.content for _, envelope, _ in attempts]
    first, recovered = delivered
    assert "SCRIPT_EXIT_NONZERO：ValueError: zzlt-l5b boom" in first
    assert "已恢复正常" in recovered and "失败 2 次" in recovered


def test_single_rule_monitor_projects_its_current_failure_streak(episode):
    _, rounds = episode
    for r, count in zip(rounds, (1, 2, 0, 0), strict=True):
        job = r.job
        rule, = job["rules"]
        assert job["last_run_status"] == rule["last_run_status"] == r.run["status"]
        assert job["last_error_code"] == rule["last_error_code"] == r.run["error_code"]
        assert job["consecutive_failures"] == rule["consecutive_failures"] == count
        assert job["failure_streak"] == rule["failure_streak"]
        if count:
            assert job["failure_streak"]["count"] == count
        else:
            assert job["failure_streak"] is None


def test_error_closeout_sends_attention_even_when_the_lane_raises(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core import tool_only_execution
    from agent_py_agent.agent.runtime_db.operations import RuntimeRecoveryRequiredError

    case = _script_monitor(tmp_path, tmp_path / "home", "local", "main")
    def unavailable(*args, **kwargs):
        raise RuntimeRecoveryRequiredError("执行账需要核实")

    monkeypatch.setattr(tool_only_execution, "execute_tool_work", unavailable)
    try:
        with pytest.raises(RuntimeRecoveryRequiredError):
            _round(case, 1000)
        row, = case.agent.scheduler_repository.history(job_id=case.job_id)[0]
        assert row["error_code"] == "RUN_RECOVERY_REQUIRED"
        messages = case.agent.conversation_store.messages.recent(case.origin.thread_id, limit=10)
        assert [r.metadata["monitor_attention_notice"]["event"] for r in messages
                if (r.metadata or {}).get("monitor_attention_notice")] == ["first_failure"]
    finally:
        case.agent.scheduler_service.monitor_pool.shutdown()
