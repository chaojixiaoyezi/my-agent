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


def _paused_workflow_monitor(
    workspace, home, provider, owner_id, *, repair_prompt="", on_error="escalate_to_agent", effects="read_only",
):
    from agent_py_agent.agent.assets.workflow_store import WorkflowStore
    from agent_py_agent.agent.tooling.runtime_contracts import ProviderToolCapability

    agent = SimpleAgent(AgentConfig(model_backend="echo", enable_plugins=False, my_agent_home=str(home),
        my_agent_owner_provider=provider, my_agent_owner_kind="main" if provider == "local" else "user",
        my_agent_owner_id=owner_id), workspace)
    agent.backend = _Backend()
    agent.backend.probe_tool_capability = lambda: ProviderToolCapability(
        provider="synthetic", endpoint="local://test", model="test", stream=False,
        native_supported=True, evidence="synthetic",
    )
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
    params = RunParams(request_id="workflow-monitor-fixture", task_attributes={"conversation_thread_id": origin.thread_id})
    if provider == "feishu":
        params.host_channel_actor = actor_from_scope(agent, SimpleNamespace(channel=provider,
            channel_conversation_id="oc_monitor_fixture", channel_user_id=owner_id), origin.thread_id, params.request_id)
    agent._current_run_params = params
    scripts = ScriptStore(agent.home_paths.owner_home_dir, workspace_root=workspace)
    script = AssetDescriptor(id="collect_probe", kind="script", name="采集探测", metadata={"effects": effects})
    scripts.save_script(script, 'raise ValueError("collect step deterministically failed")')
    workflows = WorkflowStore(agent.home_paths.owner_home_dir, workspace_root=workspace)
    workflows.save_workflow({
        "descriptor": {"id": "wf_pause", "kind": "workflow", "name": "可自愈工作流", "owner_id": agent.home_paths.owner_id},
        "steps": [{"step_id": "collect", "name": "采集步骤", "mode": "deterministic_script",
                   "script_id": script.id, "on_error": on_error}],
    })
    tool = ScheduleTool(agent)
    rule = {"id": "probe", "name": "工作流探测", "use_llm": False,
            "tool": {"name": "workflows", "arguments": {"action": "run", "workflow_id": "wf_pause"}},
            "schedule": {"kind": "every", "every_seconds": 60, "anchor_at": 1000, "timezone": "UTC"}}
    if repair_prompt:
        rule["prompt"] = repair_prompt
    with patch("agent_py_agent.agent.scheduler.tool.time.time", return_value=900):
        created = tool.execute({"action": "create", "name": "工作流断点监控", "description": "验证断点升级修复",
                                "rules": [rule], "delivery": {"mode": "origin"}})
    assert created.ok, created.output
    return SimpleNamespace(agent=agent, scripts=scripts, script=script, workflows=workflows, tool=tool,
        origin=origin, job_id=json.loads(created.output)["job"]["job_id"], scheduler=scheduler)


@pytest.mark.parametrize("repair_prompt", ["", "请结合暂停断点补齐输出并恢复工作流"])
@pytest.mark.parametrize(("provider", "owner_id"), [("local", "main"), ("feishu", "ou_monitor_fixture")])
def test_paused_workflow_monitor_runs_repair_turn_with_context_and_one_notice(
    tmp_path, provider, owner_id, repair_prompt,
):
    case = _paused_workflow_monitor(tmp_path, tmp_path / "home", provider, owner_id, repair_prompt=repair_prompt)
    try:
        row = _round(case, 1000)
        assert row["status"] == "done" and row["error_code"] == ""
        paused = row["structured_result"]
        assert paused["status"] == "paused_for_resume" and paused["needs_repair"] is True
        assert paused["failed_step_id"] == "collect" and paused["workflow_id"] == "wf_pause"
        job = json.loads(case.tool.execute({"action": "get", "job_id": case.job_id}).output)["job"]
        assert job["rules"][0]["result"]["value"]["workflow_run_id"] == paused["workflow_run_id"]

        assert len(case.agent.backend.prompts) == 1
        seen_prompt = case.agent.backend.prompts[0]
        expected_prompt = repair_prompt or "工作流断点监控"
        assert expected_prompt in seen_prompt
        assert "[paused_workflow_context]" in seen_prompt
        assert paused["workflow_run_id"] in seen_prompt
        assert '"failed_step_id": "collect"' in seen_prompt

        root = case.agent.subagents.runtime_db.agent_run_for_run_id(row["run_id"])
        assert root["current_attempt_generation"] == 2 and root["status"] == "done"

        if provider == "local":
            messages = [m for m in case.agent.conversation_store.messages.recent(case.origin.thread_id, limit=20)
                        if m.role == "assistant"]
            notices = [m for m in messages if (m.metadata or {}).get("monitor_attention_notice")]
            assert len(messages) == 1 and len(notices) == 0
        else:
            attempts = case.agent.delivery_service.attempts
            attention_attempts = [a for a in attempts if a[0].idempotency_key.startswith("monitor-attention:")]
            assert len(attempts) == 1 and len(attention_attempts) == 0
            ctx, _, receipt = attempts[0]
            assert ctx.channel == "feishu" and ctx.target == owner_id and receipt.delivery_status == "sent"

        # Guard: non-compact failed background predecessors on the same claim remain rejected.
        from agent_py_agent.agent.agent_core.runtime_mixin import (
            RunCloseoutFacts,
            _bind_main_agent_authority,
            _settle_main_agent_run_status,
        )
        from agent_py_agent.agent.conversation.background_execution import _BackgroundRunControl
        from agent_py_agent.agent.conversation.claim_execution_binding import (
            ClaimExecutionBinding,
            bind_claim_execution,
        )
        from agent_py_agent.agent.conversation.runtime import _background_thread_workspace_ref
        from agent_py_agent.agent.runtime_db.operations import RuntimeRecoveryRequiredError

        store = case.agent.conversation_store
        thread_id = case.origin.thread_id
        guard_task = f"srun_guard_{provider}_{bool(repair_prompt)}"
        guard_claim = store.claims.acquire({"thread_id": thread_id, "task_id": guard_task, "lease_seconds": 120, "now": 2000.0})
        assert guard_claim is not None
        binding = ClaimExecutionBinding(
            claims=store.claims, thread_id=thread_id, claim_id=guard_claim["claim_id"],
            claim_scope_id=thread_id, clock=lambda: 2001.0,
        )
        control = _BackgroundRunControl(
            guard_task, None, workspace_ref=_background_thread_workspace_ref(case.agent, case.origin),
        )
        guard_params = RunParams(
            request_id=guard_task, run_id=guard_task, task_id=guard_task,
            source="background_main_agent", root_user_prompt="guard check",
            task_attributes={"conversation_thread_id": thread_id},
            conversation_task_binding_callback=control,
        )
        with bind_claim_execution(binding):
            bound1 = _bind_main_agent_authority(case.agent, guard_params)
            _settle_main_agent_run_status(
                case.agent, run_id=bound1.run_id, attempt_id=bound1.attempt_id,
                facts=RunCloseoutFacts(runtime_status="failed", runtime_reason="synthetic_non_compact_failure"),
            )
            with pytest.raises(RuntimeRecoveryRequiredError):
                _bind_main_agent_authority(case.agent, guard_params)
    finally:
        case.agent.scheduler_service.monitor_pool.shutdown()


@pytest.mark.parametrize(("provider", "owner_id"), [("local", "main"), ("feishu", "ou_monitor_fixture")])
def test_paused_workflow_repair_turn_heals_monitor_without_duplicate_recovery_notice(tmp_path, provider, owner_id):
    import re
    from pathlib import Path

    from agent_py_agent.agent.backends import ModelResponse

    case = _paused_workflow_monitor(tmp_path, tmp_path / "home", provider, owner_id,
                                    repair_prompt="请核查暂停断点并补齐缺失的输入文件", on_error="fail")
    feed = Path(case.agent.tools.workspace_root) / "feed.json"
    case.scripts.save_script(
        AssetDescriptor(
            id=case.script.id, kind="script", name="采集探测",
            access_targets=({"target_id": "feed", "type": "file", "endpoint": str(feed)},),
            metadata={"effects": "read_only"},
        ),
        f"import pathlib\nprint(pathlib.Path({str(feed)!r}).read_text())\n",
        expected_revision=1,
    )
    try:
        first = _round(case, 1000)
        assert first["status"] == "failed" and not case.agent.backend.prompts

        current_wf = case.workflows.get_workflow("wf_pause")
        case.workflows.save_workflow({
            "descriptor": {"id": "wf_pause", "kind": "workflow", "name": "可自愈工作流",
                           "owner_id": case.agent.home_paths.owner_id},
            "steps": [{"step_id": "collect", "name": "采集步骤", "mode": "deterministic_script",
                       "script_id": case.script.id, "on_error": "escalate_to_agent"}],
        }, expected_revision=current_wf.descriptor.revision)

        inspected_ids: list[str] = []

        def scripted_repair(prompt, **_kwargs):
            case.agent.backend.prompts.append(prompt)
            if len(case.agent.backend.prompts) == 1:
                match = re.search(r'"workflow_run_id":\s*"([^"]+)"', prompt)
                assert match is not None, prompt
                wf_run_id = match.group(1)
                inspected_ids.append(wf_run_id)
                return ModelResponse(text="", backend=case.agent.backend.name, tool_use_blocks=[
                    {"id": "inspect-paused-wf", "name": "workflows",
                     "input": {"action": "inspect_run", "workflow_run_id": wf_run_id}},
                    {"id": "heal-feed", "name": "write_file",
                     "input": {"path": "feed.json", "content": '{"ok": true}\n'}},
                ])
            return ModelResponse(text="已核查暂停断点并补齐工作区输入文件。", backend=case.agent.backend.name)

        case.agent.backend.generate = scripted_repair

        second = _round(case, 1060)
        assert second["status"] == "done" and len(inspected_ids) == 1
        assert len(case.agent.backend.prompts) == 2

        job = json.loads(case.tool.execute({"action": "get", "job_id": case.job_id}).output)["job"]
        assert job["consecutive_failures"] == 0 and job["failure_streak"] is None

        if provider == "local":
            messages = [m for m in case.agent.conversation_store.messages.recent(case.origin.thread_id, limit=20)
                        if m.role == "assistant"]
            notices = [m for m in messages if (m.metadata or {}).get("monitor_attention_notice")]
            assert [m.metadata["monitor_attention_notice"]["event"] for m in notices] == ["first_failure"]
            assert len(messages) == 2
        else:
            attempts = case.agent.delivery_service.attempts
            attention_attempts = [a for a in attempts if a[0].idempotency_key.startswith("monitor-attention:")]
            assert len(attention_attempts) == 1 and len(attempts) == 2

        third = _round(case, 1120)
        assert third["status"] == "done" and third["structured_result"]["status"] == "succeeded"
        assert third["structured_result"]["final_output"] == {"ok": True}
        assert len(case.agent.backend.prompts) == 2
    finally:
        case.agent.scheduler_service.monitor_pool.shutdown()


@pytest.mark.parametrize(("stderr", "marker"), [
    ("load failed:\n-----BEGIN PRIVATE KEY-----\nSYNTHETIC_PEM_BODY_LINE_0123456789", "SYNTHETIC_PEM_BODY_LINE_0123456789"),
    ('config err:\napi_key="part1\nSYNTHETIC_QUOTED_VALUE_LINE2"', "SYNTHETIC_QUOTED_VALUE_LINE2"),
    ("curl err:\n--password \\\nSYNTHETIC_CLI_PASS_LINE2", "SYNTHETIC_CLI_PASS_LINE2"),
])
def test_tool_failure_detail_redacts_multiline_secrets_before_splitting(stderr, marker):
    from agent_py_agent.agent.scheduler.execution import tool_failure_detail

    closed_pem = "load failed:\n-----BEGIN PRIVATE KEY-----\nSYNTHETIC_PEM_BODY_LINE_0123456789\n-----END PRIVATE KEY-----"
    closed_msg, closed_line = tool_failure_detail({"stderr_preview": closed_pem})
    assert "SYNTHETIC_PEM_BODY_LINE_0123456789" not in closed_msg
    assert "SYNTHETIC_PEM_BODY_LINE_0123456789" not in closed_line
    for receipt in ({"stderr_preview": stderr}, {"escalation_context": {"stderr_preview": stderr}}):
        message, error_line = tool_failure_detail(receipt)
        assert marker not in message
        assert marker not in error_line


def test_internal_only_not_applicable_reply_never_suppresses_monitor_notice(tmp_path):
    from agent_py_agent.agent.backends import ModelResponse
    from agent_py_agent.agent.conversation.channels import DeliveryContext, ReplyEnvelope
    from agent_py_agent.agent.scheduler.monitor_attention import apply_attention

    agent = SimpleAgent(AgentConfig(
        model_backend="echo", enable_tools=False, enable_plugins=False,
        my_agent_home=str(tmp_path / "home"), orphan_supervision_interval_seconds=0,
    ), tmp_path)
    agent.backend = _Backend()
    agent.scheduler_service.monitor_jitter_window_seconds = 0
    try:
        # Case A1: DeliveryService._prepare returns not_applicable when projected content is empty
        # while raw response is non-empty (e.g. only internal tags); apply_attention must not lose the notice.
        raw_internal = '[natural-user-reply]\n[tool_call]\n{"name": "read_file"}\n[/tool_call]'
        receipt = agent.delivery_service.deliver(
            DeliveryContext(channel="tui", target="local", thread_id="thr_local", mode="proactive"),
            ReplyEnvelope(content=raw_internal),
        )
        assert receipt.delivery_status == "not_applicable" and receipt.content == ""
        job_state = {
            "job_id": "job_internal_tags", "alias": "job01", "name": "标签监控",
            "status": "active", "version": 1, "thread_id": "thr_local",
            "schedule": {"kind": "every", "every_seconds": 60},
        }
        failed_run = {
            "run_id": "srun_internal_1", "job_id": "job_internal_tags", "status": "failed",
            "trigger": "due", "use_llm": True, "delivery": {"mode": "origin"},
            "delivery_status": receipt.delivery_status, "delivery_reason": "scheduled_job_due",
            "response": raw_internal, "error_code": "SCHEDULER_POSTCHECK_FAILED",
            "error_message": "required output missing",
        }
        updated = apply_attention(job_state, failed_run, now=1000.0)
        assert [n["event"] for n in updated["attention"]["notices"]] == ["first_failure"]

        # Case A2: End-to-end TUI scheduler round whose LLM reply is only internal tags and fails postcheck
        # leaves zero reply in the source transcript and must still deliver one first_failure notice.
        agent.backend.generate = lambda prompt, **_kw: (
            agent.backend.prompts.append(prompt) or ModelResponse(text=raw_internal, backend=agent.backend.name)
        )
        origin = agent.conversation_store.threads.get_or_create({
            "channel": "tui", "channel_conversation_id": "local", "channel_user_id": "local",
            "canonical_user_id": "local", "owner_id": agent.home_paths.owner_id,
            "owner_home": str(agent.home_paths.owner_home_dir), "cwd": str(tmp_path), "now": 900,
        })
        agent._current_run_params = RunParams(
            request_id="create-case-a", task_attributes={"conversation_thread_id": origin.thread_id},
        )
        tool = ScheduleTool(agent)
        with patch("agent_py_agent.agent.scheduler.tool.time.time", return_value=900):
            created = tool.execute({
                "action": "create", "name": "空投影监控", "description": "验证内部标签空投影不丢提醒",
                "prompt": "检查本地指标", "schedule_kind": "every", "every_seconds": 60,
                "anchor_at": 1000, "timezone": "UTC", "delivery": {"mode": "origin"},
                "postcheck": {"artifacts": [{"path": "never_created_marker.json", "min_bytes": 1}]},
            })
        assert created.ok, created.output
        scheduler = BackgroundMainAgentScheduler({
            "runtime": BackgroundMainAgentRuntime(agent=agent, store=agent.conversation_store, channels=agent.delivery_service),
            "store": agent.conversation_store, "scheduler_service": agent.scheduler_service,
        })
        agent.scheduler_service.enqueue_ready_runs(now=1000)
        scheduler.tick(now=1001)
        history, errors = agent.scheduler_repository.history()
        assert not errors and history[0]["status"] == "failed"
        assert history[0]["error_code"] == "SCHEDULER_POSTCHECK_FAILED"
        rows = [m for m in agent.conversation_store.messages.recent(origin.thread_id, limit=20) if m.role == "assistant"]
        notices = [m for m in rows if (m.metadata or {}).get("monitor_attention_notice")]
        visible = [m for m in rows if m.content.strip()]
        assert visible == notices and len(notices) == 1
        # 普通后台回复一条都没写；提醒本身带 monitor_attention 投递原因，开着的 TUI 才能经通知页实时显示。
        assert not any((m.metadata or {}).get("background_delivery_reason") for m in rows if m not in notices)
        assert notices[0].metadata["background_delivery_reason"] == "monitor_attention"
        assert notices[0].metadata["monitor_attention_notice"]["event"] == "first_failure"
    finally:
        agent.scheduler_service.monitor_pool.shutdown()


def test_proactive_unsupported_explicit_target_never_suppresses_monitor_notice(tmp_path):
    from agent_py_agent.agent.backends import ModelResponse
    from agent_py_agent.agent.conversation.channels import DeliveryContext, ReplyEnvelope
    from agent_py_agent.agent.user_space.admin_channel_identity import bind_admin_channel_identity

    # Case B: Explicit target on a channel without proactive or transcript support returns
    # delivery_status="not_applicable" with error_code="CHANNEL_PROACTIVE_UNSUPPORTED".
    # Its reply never reaches the source conversation transcript, so first_failure notice must still arrive.
    agent = SimpleAgent(AgentConfig(
        model_backend="echo", enable_tools=False, enable_plugins=False,
        my_agent_home=str(tmp_path / "home"), orphan_supervision_interval_seconds=0,
    ), tmp_path)
    agent.backend = _Backend()
    agent.scheduler_service.monitor_jitter_window_seconds = 0
    try:
        probe = agent.delivery_service.deliver(
            DeliveryContext(channel="webhook", target="wh_room", thread_id="thr_wh", mode="proactive"),
            ReplyEnvelope(content="巡检完成但产物待核验"),
        )
        assert probe.delivery_status == "not_applicable"
        assert probe.error_code == "CHANNEL_PROACTIVE_UNSUPPORTED"

        agent.backend.generate = lambda prompt, **_kw: (
            agent.backend.prompts.append(prompt)
            or ModelResponse(text="巡检完成但产物待核验", backend=agent.backend.name)
        )
        origin = agent.conversation_store.threads.get_or_create({
            "channel": "tui", "channel_conversation_id": "local", "channel_user_id": "local",
            "canonical_user_id": "local", "owner_id": agent.home_paths.owner_id,
            "owner_home": str(agent.home_paths.owner_home_dir), "cwd": str(tmp_path), "now": 900,
        })
        bound_identity = bind_admin_channel_identity(agent.home_paths.root, "webhook", "wh_admin")
        webhook_thread = agent.conversation_store.threads.get_or_create({
            "channel": "webhook", "channel_conversation_id": "wh_room", "channel_user_id": "wh_admin",
            "canonical_user_id": "local", "owner_id": agent.home_paths.owner_id,
            "owner_home": str(agent.home_paths.owner_home_dir), "cwd": str(tmp_path), "now": 901,
        })
        agent._current_run_params = RunParams(
            request_id="create-case-b", task_attributes={"conversation_thread_id": origin.thread_id},
        )
        tool = ScheduleTool(agent)
        with patch("agent_py_agent.agent.scheduler.tool.time.time", return_value=902):
            created = tool.execute({
                "action": "create", "name": "外发不支持监控", "description": "验证非主动外发目标不吞提醒",
                "prompt": "检查产物状态", "schedule_kind": "every", "every_seconds": 60,
                "anchor_at": 1000, "timezone": "UTC", "delivery": {"mode": "origin"},
                "postcheck": {"artifacts": [{"path": "missing_postcheck_output.json", "min_bytes": 1}]},
            })
        assert created.ok, created.output
        job_id = json.loads(created.output)["job"]["job_id"]
        notification_binding = {
            "schema_version": "scheduler_notification_binding.v1",
            "version": 1,
            "owner": {
                "provider": agent.home_paths.owner_provider,
                "kind": agent.home_paths.owner_kind,
                "id": agent.home_paths.owner_id,
            },
            "source_thread_id": webhook_thread.thread_id,
            "binding": {"channel": "webhook", "conversation_id": "wh_room", "actor_id": "wh_admin"},
            "admin_bound_at": bound_identity.bound_at,
            "request_id": "bind-webhook-target",
        }
        with agent.scheduler_repository._mutation_scope() as (store, admission):
            store["jobs"][job_id] = {**store["jobs"][job_id], "notification_binding": notification_binding}
            agent.scheduler_repository._write_store_unlocked(store, admission)

        scheduler = BackgroundMainAgentScheduler({
            "runtime": BackgroundMainAgentRuntime(agent=agent, store=agent.conversation_store, channels=agent.delivery_service),
            "store": agent.conversation_store, "scheduler_service": agent.scheduler_service,
        })
        agent.scheduler_service.enqueue_ready_runs(now=1000)
        scheduler.tick(now=1001)

        history, errors = agent.scheduler_repository.history()
        assert not errors and history[0]["status"] == "failed"
        assert history[0]["delivery_status"] == "not_applicable"
        assert history[0]["response"] == "巡检完成但产物待核验"
        assert history[0].get("transcript_delivered") is not True

        origin_rows = [m for m in agent.conversation_store.messages.recent(origin.thread_id, limit=20) if m.role == "assistant"]
        notices = [m for m in origin_rows if (m.metadata or {}).get("monitor_attention_notice")]
        assert not any(m.content == "巡检完成但产物待核验" for m in origin_rows)
        assert len(notices) == 1
        assert notices[0].metadata["monitor_attention_notice"]["event"] == "first_failure"
    finally:
        agent.scheduler_service.monitor_pool.shutdown()


def test_runtime_delivery_channel_binding_isolates_nested_none_exceptions_and_314t_threads(tmp_path):
    import threading

    from agent_py_agent.agent.conversation.background_delivery import (
        bound_delivery_channels,
        flush_attention,
        resolve_delivery_channels,
    )
    from agent_py_agent.tests.test_scheduler_runtime import _RetryDelivery

    case_a = _paused_workflow_monitor(tmp_path / "ws_a", tmp_path / "home_a", "feishu", "ou_owner_a")
    case_b = _paused_workflow_monitor(tmp_path / "ws_b", tmp_path / "home_b", "feishu", "ou_owner_b")
    try:
        channels_a = _RetryDelivery()
        channels_a.status = "sent"
        channels_b = _RetryDelivery()
        channels_b.status = "sent"
        channels_override = _RetryDelivery()
        channels_override.status = "sent"
        case_a.scheduler.runtime.channels = channels_a
        case_b.agent.delivery_service = channels_b
        runtime_b = BackgroundMainAgentRuntime(agent=case_b.agent, store=case_b.agent.conversation_store)
        scheduler_b = BackgroundMainAgentScheduler({
            "runtime": runtime_b,
            "store": case_b.agent.conversation_store,
            "scheduler_service": case_b.agent.scheduler_service,
        })
        case_b.agent.scheduler_repository.update_job_attention(
            case_b.job_id,
            lambda job: {
                **job,
                "attention": {
                    "notices": [{
                        "notice_id": "n_b_thread",
                        "event": "first_failure",
                        "cause_key": "failed:ERR:",
                        "text": "owner B failure notice",
                        "status": "pending",
                        "attempts": 0,
                        "created_at": 1000.0,
                    }],
                },
            },
        )

        parent_exited = threading.Event()
        child_started = threading.Event()
        nested_checks: dict[str, object] = {}
        orig_reconcile = case_a.agent.scheduler_service.reconcile_waiting_runs

        def reconcile_with_nested_and_child(*, now, periodic):
            assert periodic is True
            nested_checks["self_bound"] = resolve_delivery_channels(case_a.agent)
            nested_checks["other_agent_inside_a"] = resolve_delivery_channels(case_b.agent)
            orig_b_reconcile = case_b.agent.scheduler_service.reconcile_waiting_runs

            def check_inside_b_default_tick(*, now, periodic):
                assert periodic is True
                nested_checks["b_inside_none_bind"] = resolve_delivery_channels(case_b.agent)
                nested_checks["a_inside_b_none_bind"] = resolve_delivery_channels(case_a.agent)
                raise RuntimeError("synthetic nested tick failure")

            case_b.agent.scheduler_service.reconcile_waiting_runs = check_inside_b_default_tick
            try:
                scheduler_b.prepare_tick(now=now)
            finally:
                case_b.agent.scheduler_service.reconcile_waiting_runs = orig_b_reconcile
            nested_checks["a_restored_after_nested_error"] = resolve_delivery_channels(case_a.agent)

            def child_worker():
                child_started.set()
                parent_exited.wait(timeout=5)
                nested_checks["child_direct_b"] = resolve_delivery_channels(case_b.agent)
                scheduler_b.prepare_tick(now=now)
                flush_attention(case_b.agent, case_b.job_id)

            worker = threading.Thread(target=child_worker)
            worker.start()
            child_started.wait(timeout=5)
            nested_checks["worker"] = worker
            return orig_reconcile(now=now, periodic=periodic)

        case_a.agent.scheduler_service.reconcile_waiting_runs = reconcile_with_nested_and_child
        try:
            case_a.scheduler.prepare_tick(now=950)
        finally:
            case_a.agent.scheduler_service.reconcile_waiting_runs = orig_reconcile
        parent_exited.set()
        worker = nested_checks.pop("worker")
        worker.join(timeout=5)

        assert nested_checks["self_bound"] is channels_a
        assert nested_checks["other_agent_inside_a"] is channels_b
        assert nested_checks["b_inside_none_bind"] is channels_b
        assert nested_checks["a_inside_b_none_bind"] is case_a.agent.delivery_service
        assert nested_checks["a_restored_after_nested_error"] is channels_a
        assert nested_checks["child_direct_b"] is channels_b
        assert len(channels_a.attempts) == 0
        assert len(channels_b.attempts) == 1

        # Direct structural bind checks: nested binds, explicit None clearing, and exception token reset.
        with bound_delivery_channels(case_a.agent, channels_a):
            assert resolve_delivery_channels(case_a.agent) is channels_a
            assert resolve_delivery_channels(case_b.agent) is channels_b
            with bound_delivery_channels(case_b.agent, channels_override):
                assert resolve_delivery_channels(case_b.agent) is channels_override
                assert resolve_delivery_channels(case_a.agent) is case_a.agent.delivery_service
            assert resolve_delivery_channels(case_a.agent) is channels_a
            with bound_delivery_channels(case_a.agent, None):
                assert resolve_delivery_channels(case_a.agent) is case_a.agent.delivery_service
            assert resolve_delivery_channels(case_a.agent) is channels_a
            with pytest.raises(ValueError, match="synthetic inner bind error"):
                with bound_delivery_channels(case_a.agent, channels_override):
                    assert resolve_delivery_channels(case_a.agent) is channels_override
                    raise ValueError("synthetic inner bind error")
            assert resolve_delivery_channels(case_a.agent) is channels_a
        assert resolve_delivery_channels(case_a.agent) is case_a.agent.delivery_service
    finally:
        case_a.agent.scheduler_service.monitor_pool.shutdown()
        case_b.agent.scheduler_service.monitor_pool.shutdown()


@pytest.mark.parametrize("failure_mode", ["engine_crash", "unresumable_pause"])
@pytest.mark.parametrize(("provider", "owner_id"), [("local", "main"), ("feishu", "ou_monitor_fixture")])
def test_failed_or_unresumable_workflow_stays_failed_without_repair_turn(
    tmp_path, provider, owner_id, failure_mode,
):
    from agent_py_agent.agent.workflows.engine import WorkflowEngine

    case = _paused_workflow_monitor(tmp_path, tmp_path / "home", provider, owner_id, repair_prompt="修复断点")
    try:
        if failure_mode == "engine_crash":
            expected_code = "WORKFLOW_EXECUTION_FAILED"
            expected_cause = "synthetic engine internal crash before start"

            def crash_before_start(self, record, definition, start, *, execution_state=None):
                raise RuntimeError(expected_cause)

            active_patch = patch.object(WorkflowEngine, "_drive_steps", crash_before_start)
        else:
            expected_code = "WORKFLOW_PAUSED"
            expected_cause = "ValueError: collect step deterministically failed"
            orig_breakpoint = WorkflowEngine._breakpoint

            def unresumable_breakpoint(self, step, index):
                return {**orig_breakpoint(self, step, index), "can_resume": False}

            active_patch = patch.object(WorkflowEngine, "_breakpoint", unresumable_breakpoint)

        with active_patch:
            row = _round(case, 1000)

        assert row["status"] == "failed"
        assert row["error_code"] == expected_code
        assert expected_cause in row["error_message"]
        assert not case.agent.backend.prompts

        root = case.agent.subagents.runtime_db.agent_run_for_run_id(row["run_id"])
        assert root["current_attempt_generation"] == 1 and root["status"] == "failed"

        job = json.loads(case.tool.execute({"action": "get", "job_id": case.job_id}).output)["job"]
        rule = job["rules"][0]
        assert job["last_run_status"] == rule["last_run_status"] == "failed"
        assert job["last_error_code"] == rule["last_error_code"] == expected_code
        assert rule["result"]["value"]["status"] == "failed"
        assert rule["result"]["value"]["error_code"] == expected_code
        assert expected_cause in rule["result"]["value"]["error_message"]

        if provider == "local":
            rows = [m for m in case.agent.conversation_store.messages.recent(case.origin.thread_id, limit=20)
                    if m.role == "assistant"]
            notices = [m for m in rows if (m.metadata or {}).get("monitor_attention_notice")]
            assert len(notices) == 1
            assert notices[0].metadata["monitor_attention_notice"]["event"] == "first_failure"
            assert expected_code in notices[0].content and expected_cause in notices[0].content
        else:
            notice_attempts = [a for a in case.agent.delivery_service.attempts
                               if a[0].idempotency_key.startswith("monitor-attention:")]
            assert len(notice_attempts) == 1
            assert expected_code in notice_attempts[0][1].content
            assert expected_cause in notice_attempts[0][1].content
    finally:
        case.agent.scheduler_service.monitor_pool.shutdown()


@pytest.mark.parametrize("interruption", ["before_notify", "during_notify", "crash_before_rule_result"])
@pytest.mark.parametrize(("provider", "owner_id"), [("local", "main"), ("feishu", "ou_monitor_fixture")])
def test_paused_workflow_retry_skips_reexecution_and_preserves_single_external_effect(
    tmp_path, provider, owner_id, interruption,
):
    from pathlib import Path

    from agent_py_agent.agent.conversation.background_shutdown import BackgroundAdmissionClosed
    from agent_py_agent.agent.conversation.runtime import BackgroundCompactPreflightDeferred
    from agent_py_agent.agent.scheduler.monitor_attention import round_workflow_run_id

    case = _paused_workflow_monitor(tmp_path, tmp_path / "home", provider, owner_id, repair_prompt="核查断点并修复")
    counter_file = Path(case.agent.tools.workspace_root) / "external_counter.txt"
    case.scripts.save_script(
        AssetDescriptor(
            id="step1_counter",
            kind="script",
            name="外部计数步骤",
            access_targets=({"target_id": "cnt", "type": "file", "endpoint": str(counter_file)},),
            metadata={"effects": "external"},
        ),
        f"import pathlib\np = pathlib.Path({str(counter_file)!r})\n"
        "n = int(p.read_text().strip()) + 1 if p.exists() else 1\n"
        "p.write_text(f'{n}\\n')\n"
        "print('{\"count\": ' + str(n) + '}')\n",
    )
    current_wf = case.workflows.get_workflow("wf_pause")
    case.workflows.save_workflow({
        "descriptor": {
            "id": "wf_pause",
            "kind": "workflow",
            "name": "可自愈工作流",
            "owner_id": case.agent.home_paths.owner_id,
        },
        "steps": [
            {"step_id": "side_effect", "name": "外部计数", "mode": "deterministic_script",
             "script_id": "step1_counter", "on_error": "fail"},
            {"step_id": "collect", "name": "采集步骤", "mode": "deterministic_script",
             "script_id": case.script.id, "on_error": "escalate_to_agent"},
        ],
    }, expected_revision=current_wf.descriptor.revision)

    calls = {"count": 0}
    if interruption == "before_notify":
        orig_run_once = case.scheduler.runtime.run_once

        def interrupt_before_notify(params):
            calls["count"] += 1
            if calls["count"] == 1:
                raise BackgroundAdmissionClosed("synthetic_gateway_restart")
            return orig_run_once(params)

        case.scheduler.runtime.run_once = interrupt_before_notify
    elif interruption == "during_notify":
        orig_generate = case.agent.backend.generate

        def defer_during_notify(prompt, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise BackgroundCompactPreflightDeferred(
                    "synthetic_compact_defer", code="COMPACT_CIRCUIT_OPEN",
                )
            return orig_generate(prompt, **kwargs)

        case.agent.backend.generate = defer_during_notify
    else:
        orig_record = case.agent.scheduler_repository.record_rule_result

        def crash_once_before_rule_result(run_id, claim_id, value, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise BackgroundAdmissionClosed("synthetic_crash_before_rule_result")
            return orig_record(run_id, claim_id, value, **kwargs)

        case.agent.scheduler_repository.record_rule_result = crash_once_before_rule_result

    try:
        case.agent.scheduler_service.enqueue_ready_runs(now=1000)
        try:
            case.scheduler.tick(now=1001)
        except BackgroundCompactPreflightDeferred:
            pass
        assert int(counter_file.read_text().strip()) == 1
        assert case.agent.scheduler_repository.history()[0] == []

        case.scheduler.tick(now=1040)
        assert int(counter_file.read_text().strip()) == 1

        history, errors = case.agent.scheduler_repository.history()
        assert not errors and len(history) == 1
        row = history[0]
        assert row["status"] == "done" and row["error_code"] == ""
        expected_wf_run_id = round_workflow_run_id(row["run_id"], 1)
        assert row["structured_result"]["workflow_run_id"] == expected_wf_run_id
        assert expected_wf_run_id in case.agent.backend.prompts[-1]

        if provider == "local":
            rows = [m for m in case.agent.conversation_store.messages.recent(case.origin.thread_id, limit=20)
                    if m.role == "assistant"]
            notices = [m for m in rows if (m.metadata or {}).get("monitor_attention_notice")]
            assert len(rows) == 1 and len(notices) == 0
        else:
            attempts = case.agent.delivery_service.attempts
            notice_attempts = [a for a in attempts if a[0].idempotency_key.startswith("monitor-attention:")]
            assert len(attempts) == 1 and len(notice_attempts) == 0
    finally:
        case.agent.scheduler_service.monitor_pool.shutdown()


@pytest.mark.parametrize("sequence", ["unsuppressed_failure_after_suppressed", "silent_done_after_suppressed"])
@pytest.mark.parametrize(("provider", "owner_id"), [("local", "main"), ("feishu", "ou_monitor_fixture")])
def test_suppressed_required_action_never_consumes_attention_episode(
    tmp_path, provider, owner_id, sequence,
):
    from agent_py_agent.agent.conversation.background_delivery import flush_attention

    case = _paused_workflow_monitor(tmp_path, tmp_path / "home", provider, owner_id)
    service = case.agent.scheduler_service
    repo = case.agent.scheduler_repository
    try:
        # Round 1: required_user_action notice explicitly suppressed by governance.
        service.enqueue_ready_runs(now=1000)
        signal_1 = case.agent.conversation_store.wakes.pending()[0]
        claim_1 = service.claim_wake(signal_1, now=1001).claim
        repo.mark_run_running(claim_1.run_id, claim_1.claim_id, now=1001)
        service.finish(
            claim_1,
            status="failed",
            response="",
            delivery_status="suppressed",
            delivery_reason="required_action_cancelled",
            error_code="SCHEDULED_TASK_ABANDONED",
            error_message="scheduled task ended as abandoned",
            now=1002,
        )
        case.agent.conversation_store.wakes.mark_handled(signal_1.wake_signal_id, now=1002)
        flush_attention(case.agent, case.job_id)

        job_after_1 = repo.get_job(case.job_id)
        assert (job_after_1.get("attention") or {}).get("episode") is None

        # Round 2: either an unsuppressed failure with the exact same cause_key or a silent done round.
        service.enqueue_ready_runs(now=1060)
        signal_2 = case.agent.conversation_store.wakes.pending()[0]
        claim_2 = service.claim_wake(signal_2, now=1061).claim
        repo.mark_run_running(claim_2.run_id, claim_2.claim_id, now=1061)
        if sequence == "unsuppressed_failure_after_suppressed":
            service.finish(
                claim_2,
                status="failed",
                response="",
                delivery_status="suppressed",
                delivery_reason="required_action_expression_failed",
                error_code="SCHEDULED_TASK_ABANDONED",
                error_message="scheduled task ended as abandoned",
                now=1062,
            )
        else:
            service.finish(
                claim_2,
                status="done",
                response="",
                delivery_status="suppressed",
                delivery_reason="scheduled_job_due",
                now=1062,
            )
        case.agent.conversation_store.wakes.mark_handled(signal_2.wake_signal_id, now=1062)
        flush_attention(case.agent, case.job_id)

        if provider == "local":
            rows = [m for m in case.agent.conversation_store.messages.recent(case.origin.thread_id, limit=20)
                    if m.role == "assistant"]
            events = [m.metadata["monitor_attention_notice"]["event"]
                      for m in rows if (m.metadata or {}).get("monitor_attention_notice")]
            if sequence == "unsuppressed_failure_after_suppressed":
                assert events == ["first_failure"]
            else:
                assert events == []
        else:
            notice_attempts = [a for a in case.agent.delivery_service.attempts
                               if a[0].idempotency_key.startswith("monitor-attention:")]
            if sequence == "unsuppressed_failure_after_suppressed":
                assert len(notice_attempts) == 1
                assert "SCHEDULED_TASK_ABANDONED" in notice_attempts[0][1].content
            else:
                assert notice_attempts == []
    finally:
        case.agent.scheduler_service.monitor_pool.shutdown()


@pytest.mark.parametrize("transition", ["resumed", "cancelled", "settled", "superseded"])
@pytest.mark.parametrize(("provider", "owner_id"), [("local", "main"), ("feishu", "ou_monitor_fixture")])
def test_retry_after_pause_transitioned_in_store_reconciles_without_stale_repair_or_paused_snapshot(
    tmp_path, provider, owner_id, transition,
):
    from agent_py_agent.agent.conversation.background_shutdown import BackgroundAdmissionClosed
    from agent_py_agent.agent.scheduler.monitor_attention import round_workflow_run_id
    from agent_py_agent.agent.workflows.engine import WorkflowEngine
    from agent_py_agent.agent.workflows.run_store import (
        WorkflowRunStore,
        close_for_next_occurrence,
        execution_receipt,
    )

    secret_token = "sk-mn3r4secret9876543210abcdef"
    cause_marker = "upstream collect failure"
    case = _paused_workflow_monitor(tmp_path / "ws", tmp_path / "home", provider, owner_id, repair_prompt="修复断点")
    case.scripts.save_script(
        AssetDescriptor(
            id=case.script.id,
            kind="script",
            name="确定性失败采集",
            metadata={"effects": "read_only"},
        ),
        f"raise ValueError('auth=Bearer {secret_token} {cause_marker}')\n",
        expected_revision=1,
    )
    try:
        orig_run_once = case.scheduler.runtime.run_once
        calls = {"n": 0}

        def defer_before_notify(params):
            calls["n"] += 1
            if calls["n"] == 1:
                raise BackgroundAdmissionClosed("synthetic_restart_before_notify")
            return orig_run_once(params)

        case.scheduler.runtime.run_once = defer_before_notify
        case.agent.scheduler_service.enqueue_ready_runs(now=1000)
        srun_id = case.agent.scheduler_repository.queued_runs(now=1000)[0]["run_id"]
        case.scheduler.tick(now=1001)
        assert case.agent.scheduler_repository.history()[0] == []

        wf_run_id = round_workflow_run_id(srun_id, 1)
        store = WorkflowRunStore(case.agent.home_paths.owner_home_dir)
        engine = WorkflowEngine(
            case.agent.home_paths.owner_home_dir,
            workspace_root=case.agent.tools.workspace_root,
            owner_id=case.agent.home_paths.owner_id,
        )
        if transition == "resumed":
            engine.resume_workflow_run(wf_run_id, patched_step_output={"ok": True})
            assert store.load_run(wf_run_id).status == "succeeded"
        elif transition == "cancelled":
            paused_rec = store.load_run(wf_run_id)
            engine.cancel_workflow_run(
                wf_run_id, expected_revision=paused_rec.revision, operation_key=f"cancel-{wf_run_id}",
            )
            assert store.load_run(wf_run_id).status == "cancelled"
        elif transition == "settled":
            paused_rec = store.load_run(wf_run_id)
            paused_rec.steps[0].escalation_result.update(
                effect_outcome="unknown", effect_state="unknown", effect_started=True,
            )
            execution_receipt(paused_rec, effect_outcome="unknown")
            store.save_run(paused_rec)
            engine.settle_workflow_run(
                wf_run_id,
                "confirm_not_done",
                actor={"actor_kind": "user", "foreground_user": True},
                reason="confirmed not applied",
            )
            assert store.load_run(wf_run_id).status == "failed"
        else:
            paused_rec = store.load_run(wf_run_id)
            closed_rec = close_for_next_occurrence(paused_rec, "wfrun_manual_supersede", now=1020.0)
            assert closed_rec is not None
            store.save_run(closed_rec)
            assert store.load_run(wf_run_id).status == "failed"

        case.scheduler.tick(now=1040)
        assert not case.agent.backend.prompts

        row = case.agent.scheduler_repository.history()[0][0]
        rule = case.agent.scheduler_repository.get_job(case.job_id)["rules"][0]
        if transition == "resumed":
            assert row["status"] == "done" and row["error_code"] == ""
            assert row["structured_result"]["status"] == "succeeded"
            assert rule["result"]["value"]["status"] == "succeeded"
        else:
            expected_status = "cancelled" if transition == "cancelled" else "failed"
            assert row["status"] == "failed"
            assert row["error_code"] != ""
            assert cause_marker in row["error_message"]
            assert secret_token not in row["error_message"]
            assert row["structured_result"]["status"] == expected_status
            assert row["structured_result"]["needs_repair"] is False
            assert secret_token not in json.dumps(row["structured_result"], ensure_ascii=False)
            assert rule.get("result") is None
            if provider == "local":
                rows = [m for m in case.agent.conversation_store.messages.recent(case.origin.thread_id, limit=20)
                        if m.role == "assistant"]
                notices = [m for m in rows if (m.metadata or {}).get("monitor_attention_notice")]
                assert len(notices) == 1
                assert secret_token not in notices[0].content
            else:
                notice_attempts = [a for a in case.agent.delivery_service.attempts
                                   if a[0].idempotency_key.startswith("monitor-attention:")]
                assert len(notice_attempts) == 1
                assert secret_token not in notice_attempts[0][1].content
    finally:
        case.agent.scheduler_service.monitor_pool.shutdown()


@pytest.mark.parametrize("scenario", ["epoch1_resumed_succeeded", "epoch2_succeeded_over_epoch1_paused"])
@pytest.mark.parametrize(("provider", "owner_id"), [("local", "main"), ("feishu", "ou_monitor_fixture")])
def test_epoch_fallback_takes_newest_existing_record_without_rerunning_step1_or_resurrecting_older_pause(
    tmp_path, provider, owner_id, scenario,
):
    from dataclasses import replace as dc_replace
    from pathlib import Path

    from agent_py_agent.agent.conversation.background_shutdown import BackgroundAdmissionClosed
    from agent_py_agent.agent.scheduler.monitor_attention import round_workflow_run_id
    from agent_py_agent.agent.workflows.engine import WorkflowEngine
    from agent_py_agent.agent.workflows.run_store import WorkflowRunStore, replace_run_record

    case = _paused_workflow_monitor(
        tmp_path / "ws", tmp_path / "home", provider, owner_id, repair_prompt="修复断点",
    )
    counter = Path(case.agent.tools.workspace_root) / "ext_count.txt"
    case.scripts.save_script(
        AssetDescriptor(
            id="step1_ext",
            kind="script",
            name="外部副作用",
            access_targets=({"target_id": "cnt", "type": "file", "endpoint": str(counter)},),
            metadata={"effects": "external"},
        ),
        f"import pathlib\np = pathlib.Path({str(counter)!r})\n"
        "n = int(p.read_text().strip()) + 1 if p.exists() else 1\n"
        "p.write_text(f'{n}\\n')\nprint('{\"count\": ' + str(n) + '}')\n",
    )
    wf = case.workflows.get_workflow("wf_pause")
    case.workflows.save_workflow({
        "descriptor": {
            "id": "wf_pause",
            "kind": "workflow",
            "name": "二步工作流",
            "owner_id": case.agent.home_paths.owner_id,
        },
        "steps": [
            {"step_id": "side_effect", "name": "外部副作用", "mode": "deterministic_script",
             "script_id": "step1_ext", "on_error": "fail"},
            {"step_id": "collect", "name": "采集步骤", "mode": "deterministic_script",
             "script_id": case.script.id, "on_error": "escalate_to_agent"},
        ],
    }, expected_revision=wf.descriptor.revision)

    orig_record = case.agent.scheduler_repository.record_rule_result
    calls = {"n": 0}

    def crash_once_before_rule_result(run_id, claim_id, value, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise BackgroundAdmissionClosed("synthetic_crash_before_rule_result")
        return orig_record(run_id, claim_id, value, **kwargs)

    case.agent.scheduler_repository.record_rule_result = crash_once_before_rule_result
    try:
        case.agent.scheduler_service.enqueue_ready_runs(now=1000)
        srun_id = case.agent.scheduler_repository.queued_runs(now=1000)[0]["run_id"]
        case.scheduler.tick(now=1001)
        assert int(counter.read_text().strip()) == 1

        store = WorkflowRunStore(case.agent.home_paths.owner_home_dir)
        wf_run_1 = round_workflow_run_id(srun_id, 1)
        if scenario == "epoch1_resumed_succeeded":
            WorkflowEngine(
                case.agent.home_paths.owner_home_dir,
                workspace_root=case.agent.tools.workspace_root,
                owner_id=case.agent.home_paths.owner_id,
            ).resume_workflow_run(wf_run_1, patched_step_output={"ok": True})
            expected_run_id = wf_run_1
        else:
            # Epoch 1 stays paused_for_resume, while epoch 2 already completed as succeeded before crash.
            wf_run_2 = round_workflow_run_id(srun_id, 2)
            rec_1 = store.load_run(wf_run_1)
            steps_2 = tuple(
                dc_replace(step, status="succeeded", needs_repair=False, error_code="", error_message="",
                           output_snapshot={"ok": True})
                for step in rec_1.steps
            )
            rec_2 = replace_run_record(
                rec_1,
                {
                    "workflow_run_id": wf_run_2,
                    "status": "succeeded",
                    "needs_repair": False,
                    "failed_step_id": "",
                    "breakpoint": None,
                    "completed_steps": len(steps_2),
                    "steps": steps_2,
                },
            )
            store.create_run(rec_2, store.load_workflow_snapshot(wf_run_1))
            # Advance claim_epoch to 2 by claiming and releasing once so the next tick runs at claim_epoch=3.
            sig = case.agent.conversation_store.wakes.pending()[0]
            claim_2 = case.agent.scheduler_service.claim_wake(sig, now=1010).claim
            assert claim_2.run["claim_epoch"] == 2
            case.agent.scheduler_service.release(claim_2, now=1011)
            expected_run_id = wf_run_2

        case.scheduler.tick(now=1040)
        assert int(counter.read_text().strip()) == 1
        assert not case.agent.backend.prompts
        row = case.agent.scheduler_repository.history()[0][0]
        rule = case.agent.scheduler_repository.get_job(case.job_id)["rules"][0]
        assert row["status"] == "done"
        assert row["structured_result"]["workflow_run_id"] == expected_run_id
        assert row["structured_result"]["status"] == "succeeded"
        assert rule["result"]["value"]["workflow_run_id"] == expected_run_id
        assert rule["result"]["value"]["status"] == "succeeded"
    finally:
        case.agent.scheduler_service.monitor_pool.shutdown()


@pytest.mark.parametrize("interruption", ["after_record_rule_result", "before_record_rule_result"])
@pytest.mark.parametrize(("provider", "owner_id"), [("local", "main"), ("feishu", "ou_monitor_fixture")])
def test_intentional_human_pause_retry_does_not_escalate_to_agent_repair(
    tmp_path, provider, owner_id, interruption,
):
    from pathlib import Path

    from agent_py_agent.agent.conversation.background_shutdown import BackgroundAdmissionClosed

    case = _paused_workflow_monitor(tmp_path / "ws", tmp_path / "home", provider, owner_id)
    counter = Path(case.agent.tools.workspace_root) / "human_pause_count.txt"
    case.scripts.save_script(
        AssetDescriptor(
            id=case.script.id,
            kind="script",
            name="人工确认步骤",
            access_targets=({"target_id": "cnt", "type": "file", "endpoint": str(counter)},),
            metadata={"effects": "read_only"},
        ),
        f"import json, pathlib\np = pathlib.Path({str(counter)!r})\n"
        "n = int(p.read_text().strip()) + 1 if p.exists() else 1\n"
        "p.write_text(f'{n}\\n')\n"
        'print(json.dumps({"_pause_for_resume": True, "proposal": "await_user"}))\n',
        expected_revision=1,
    )
    orig_record = case.agent.scheduler_repository.record_rule_result
    calls = {"n": 0}

    def interrupt_once(run_id, claim_id, value, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            if interruption == "after_record_rule_result":
                orig_record(run_id, claim_id, value, **kwargs)
            raise BackgroundAdmissionClosed(f"synthetic_restart_{interruption}")
        return orig_record(run_id, claim_id, value, **kwargs)

    case.agent.scheduler_repository.record_rule_result = interrupt_once
    try:
        case.agent.scheduler_service.enqueue_ready_runs(now=1000)
        case.scheduler.tick(now=1001)
        assert len(case.agent.backend.prompts) == 0
        assert int(counter.read_text().strip()) == 1

        case.scheduler.tick(now=1040)
        assert len(case.agent.backend.prompts) == 0
        assert int(counter.read_text().strip()) == 1

        row = case.agent.scheduler_repository.history()[0][0]
        rule = case.agent.scheduler_repository.get_job(case.job_id)["rules"][0]
        assert row["status"] == "done" and row["error_code"] == ""
        assert row["structured_result"]["status"] == "paused_for_resume"
        assert row["structured_result"]["needs_repair"] is False
        assert rule["result"]["value"]["status"] == "paused_for_resume"
        assert rule["result"]["value"]["needs_repair"] is False
    finally:
        case.agent.scheduler_service.monitor_pool.shutdown()


@pytest.mark.parametrize(("provider", "owner_id"), [("local", "main"), ("feishu", "ou_monitor_fixture")])
def test_transient_workflow_store_read_failure_defers_without_rerunning_or_settling(
    tmp_path, provider, owner_id,
):
    from pathlib import Path

    from agent_py_agent.agent.conversation.background_shutdown import BackgroundAdmissionClosed
    from agent_py_agent.agent.scheduler.monitor_attention import round_workflow_run_id
    from agent_py_agent.agent.workflows.engine import WorkflowEngine
    from agent_py_agent.agent.workflows.run_store import WorkflowRunStore

    case = _paused_workflow_monitor(
        tmp_path / "ws", tmp_path / "home", provider, owner_id, repair_prompt="修复断点",
    )
    counter = Path(case.agent.tools.workspace_root) / "transient_count.txt"
    case.scripts.save_script(
        AssetDescriptor(
            id="step1_transient_ext",
            kind="script",
            name="外部计数",
            access_targets=({"target_id": "cnt", "type": "file", "endpoint": str(counter)},),
            metadata={"effects": "external"},
        ),
        f"import pathlib\np = pathlib.Path({str(counter)!r})\n"
        "n = int(p.read_text().strip()) + 1 if p.exists() else 1\n"
        "p.write_text(f'{n}\\n')\nprint('{\"count\": ' + str(n) + '}')\n",
    )
    wf = case.workflows.get_workflow("wf_pause")
    case.workflows.save_workflow({
        "descriptor": {
            "id": "wf_pause",
            "kind": "workflow",
            "name": "瞬态存储恢复工作流",
            "owner_id": case.agent.home_paths.owner_id,
        },
        "steps": [
            {"step_id": "side_effect", "name": "外部计数", "mode": "deterministic_script",
             "script_id": "step1_transient_ext", "on_error": "fail"},
            {"step_id": "collect", "name": "采集步骤", "mode": "deterministic_script",
             "script_id": case.script.id, "on_error": "escalate_to_agent"},
        ],
    }, expected_revision=wf.descriptor.revision)

    orig_record = case.agent.scheduler_repository.record_rule_result
    calls = {"n": 0}

    def crash_once_before_rule_result(run_id, claim_id, value, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise BackgroundAdmissionClosed("synthetic_crash_before_rule_result")
        return orig_record(run_id, claim_id, value, **kwargs)

    case.agent.scheduler_repository.record_rule_result = crash_once_before_rule_result
    try:
        case.agent.scheduler_service.enqueue_ready_runs(now=1000)
        srun_id = case.agent.scheduler_repository.queued_runs(now=1000)[0]["run_id"]
        case.scheduler.tick(now=1001)
        assert int(counter.read_text().strip()) == 1

        wf_run_1 = round_workflow_run_id(srun_id, 1)
        WorkflowEngine(
            case.agent.home_paths.owner_home_dir,
            workspace_root=case.agent.tools.workspace_root,
            owner_id=case.agent.home_paths.owner_id,
        ).resume_workflow_run(wf_run_1, patched_step_output={"ok": True})

        def transient_unreadable_load(self, workflow_run_id):
            raise OSError("temporary workflow run store read failure")

        with patch.object(WorkflowRunStore, "load_run", transient_unreadable_load):
            case.scheduler.tick(now=1040)

        # MN3R5: an unreadable prior record after one read settles unknown immediately (no deferral, no re-run).
        assert int(counter.read_text().strip()) == 1
        assert not case.agent.backend.prompts
        assert case.agent.scheduler_repository.queued_runs(now=1041) == []
        row = case.agent.scheduler_repository.history()[0][0]
        assert row["run_id"] == srun_id
        assert row["status"] == "unknown"
        assert row["error_code"] == "SCHEDULER_RUN_OUTCOME_UNKNOWN"
        assert "本轮工作流的上一次执行已启动，其执行结果无法确认" in row["error_message"]
        _assert_single_unknown_notice(case, provider, wf_run_1)
    finally:
        case.agent.scheduler_service.monitor_pool.shutdown()


def _assert_single_unknown_notice(case, provider: str, expected_wf_run_id: str) -> None:
    expected_cause = "本轮工作流的上一次执行已启动，其执行结果无法确认"
    if provider == "local":
        rows = [
            m for m in case.agent.conversation_store.messages.recent(case.origin.thread_id, limit=20)
            if m.role == "assistant"
        ]
        notices = [m for m in rows if (m.metadata or {}).get("monitor_attention_notice")]
        assert len(notices) == 1
        assert notices[0].metadata["monitor_attention_notice"]["event"] == "uncertain"
        assert "SCHEDULER_RUN_OUTCOME_UNKNOWN" in notices[0].content
        assert expected_cause in notices[0].content
        assert expected_wf_run_id in notices[0].content
    else:
        notice_attempts = [
            a for a in case.agent.delivery_service.attempts
            if a[0].idempotency_key.startswith("monitor-attention:")
        ]
        assert len(notice_attempts) == 1
        assert "SCHEDULER_RUN_OUTCOME_UNKNOWN" in notice_attempts[0][1].content
        assert expected_cause in notice_attempts[0][1].content
        assert expected_wf_run_id in notice_attempts[0][1].content


@pytest.mark.parametrize("prior_status", ["running", "waiting_for_agent", "cancelling"])
@pytest.mark.parametrize(("provider", "owner_id"), [("local", "main"), ("feishu", "ou_monitor_fixture")])
def test_unsettled_or_dead_holder_prior_record_settles_unknown_immediately_and_unblocks_later_rounds(
    tmp_path, provider, owner_id, prior_status,
):
    import dataclasses

    from agent_py_agent.agent.conversation.background_shutdown import BackgroundAdmissionClosed
    from agent_py_agent.agent.scheduler.monitor_attention import round_workflow_run_id
    from agent_py_agent.agent.workflows.engine import WorkflowEngine
    from agent_py_agent.agent.workflows.run_store import WorkflowRunStore

    case = _paused_workflow_monitor(
        tmp_path / "ws", tmp_path / "home", provider, owner_id, on_error="fail",
    )
    try:
        case.scripts.save_script(
            AssetDescriptor(
                id=case.script.id, kind="script", name="成功采集步骤", metadata={"effects": "read_only"},
            ),
            'import json\nprint(json.dumps({"ok": True}))\n',
            expected_revision=1,
        )
        template = WorkflowEngine(
            case.agent.home_paths.owner_home_dir,
            workspace_root=case.agent.tools.workspace_root,
            owner_id=case.agent.home_paths.owner_id,
        ).run_workflow("wf_pause")
        case.agent.scheduler_service.enqueue_ready_runs(now=1000)
        srun_1 = case.agent.scheduler_repository.queued_runs(now=1000)[0]["run_id"]
        wf_id1 = round_workflow_run_id(srun_1, 1)
        wstore = WorkflowRunStore(case.agent.home_paths.owner_home_dir)

        def crash_leaving_unsettled_record(*_args, **_kwargs):
            wstore.create_run(
                dataclasses.replace(template, workflow_run_id=wf_id1, status=prior_status, ended_at="")
            )
            raise BackgroundAdmissionClosed(f"worker_interrupted_at_{prior_status}")

        with patch(
            "agent_py_agent.agent.agent_core.tool_only_execution.execute_tool_work",
            side_effect=crash_leaving_unsettled_record,
        ):
            case.scheduler.tick(now=1001)

        # First retry settles unknown immediately with zero deferral and exactly one uncertain notice.
        case.scheduler.tick(now=1040)
        assert case.agent.scheduler_repository.queued_runs(now=1041) == []
        rows_1 = case.agent.scheduler_repository.history(job_id=case.job_id)[0]
        assert len(rows_1) == 1
        assert rows_1[0]["run_id"] == srun_1
        assert rows_1[0]["status"] == "unknown"
        assert rows_1[0]["error_code"] == "SCHEDULER_RUN_OUTCOME_UNKNOWN"
        assert "本轮工作流的上一次执行已启动，其执行结果无法确认" in rows_1[0]["error_message"]
        _assert_single_unknown_notice(case, provider, wf_id1)

        # Later scheduled rounds are not blocked and execute normally.
        case.agent.scheduler_service.enqueue_ready_runs(now=1120)
        queued_2 = case.agent.scheduler_repository.queued_runs(now=1120)
        assert len(queued_2) == 1 and queued_2[0]["run_id"] != srun_1
        srun_2 = queued_2[0]["run_id"]
        case.scheduler.tick(now=1121)
        rows_2 = case.agent.scheduler_repository.history(job_id=case.job_id)[0]
        row_2 = next(r for r in rows_2 if r["run_id"] == srun_2)
        assert row_2["status"] == "done"
    finally:
        case.agent.scheduler_service.monitor_pool.shutdown()


@pytest.mark.parametrize("mode", ["inspect_run_retry", "epoch1_foreign_hint"])
@pytest.mark.parametrize(("provider", "owner_id"), [("local", "main"), ("feishu", "ou_monitor_fixture")])
def test_non_run_workflow_actions_and_epoch1_foreign_hints_execute_normally(
    tmp_path, provider, owner_id, mode,
):
    from pathlib import Path

    from agent_py_agent.agent.conversation.background_shutdown import BackgroundAdmissionClosed
    from agent_py_agent.agent.scheduler.monitor_attention import round_workflow_run_id
    from agent_py_agent.agent.workflows.engine import WorkflowEngine

    case = _paused_workflow_monitor(
        tmp_path / "ws", tmp_path / "home", provider, owner_id, repair_prompt="只读或首轮提示词",
    )
    try:
        foreign_paused = WorkflowEngine(
            case.agent.home_paths.owner_home_dir,
            workspace_root=case.agent.tools.workspace_root,
            owner_id=case.agent.home_paths.owner_id,
        ).run_workflow("wf_pause")
        assert foreign_paused.status == "paused_for_resume"
        store_path = Path(case.agent.home_paths.owner_home_dir) / "data" / "scheduler" / "store.json"

        if mode == "inspect_run_retry":
            inspect_tool = {
                "name": "workflows",
                "arguments": {"action": "inspect_run", "workflow_run_id": foreign_paused.workflow_run_id},
            }
            raw = json.loads(store_path.read_text())
            raw["jobs"][case.job_id]["rules"][0]["tool"] = inspect_tool
            if raw["jobs"][case.job_id].get("tool"):
                raw["jobs"][case.job_id]["tool"] = inspect_tool
            store_path.write_text(json.dumps(raw))
            case.agent.scheduler_repository._cache = None

            orig_record = case.agent.scheduler_repository.record_rule_result
            calls = {"n": 0}

            def interrupt_after_record(run_id, claim_id, value, **kwargs):
                res = orig_record(run_id, claim_id, value, **kwargs)
                calls["n"] += 1
                if calls["n"] == 1:
                    raise BackgroundAdmissionClosed("synthetic_restart_after_inspect_record")
                return res

            case.agent.scheduler_repository.record_rule_result = interrupt_after_record
            case.agent.scheduler_service.enqueue_ready_runs(now=1000)
            case.scheduler.tick(now=1001)
            assert not case.agent.backend.prompts

            case.scheduler.tick(now=1040)
            assert not case.agent.backend.prompts
            row = case.agent.scheduler_repository.history()[0][0]
            assert row["status"] == "done" and row["error_code"] == ""
            assert row["structured_result"]["workflow_run_id"] == foreign_paused.workflow_run_id
        else:
            counter = Path(case.agent.tools.workspace_root) / "epoch1_run_count.txt"
            case.scripts.save_script(
                AssetDescriptor(
                    id=case.script.id,
                    kind="script",
                    name="首轮正常执行步骤",
                    access_targets=({"target_id": "cnt", "type": "file", "endpoint": str(counter)},),
                    metadata={"effects": "read_only"},
                ),
                f"import json, pathlib\np = pathlib.Path({str(counter)!r})\n"
                "n = int(p.read_text().strip()) + 1 if p.exists() else 1\n"
                "p.write_text(f'{n}\\n')\nprint(json.dumps({'ok': True, 'count': n}))\n",
                expected_revision=1,
            )
            case.agent.scheduler_service.enqueue_ready_runs(now=1000)
            srun_id = case.agent.scheduler_repository.queued_runs(now=1000)[0]["run_id"]
            raw = json.loads(store_path.read_text())
            raw["runs"][srun_id]["structured_result"] = {
                "workflow_id": "wf_pause",
                "workflow_run_id": foreign_paused.workflow_run_id,
                "status": "paused_for_resume",
                "needs_repair": True,
            }
            store_path.write_text(json.dumps(raw))
            case.agent.scheduler_repository._cache = None

            case.scheduler.tick(now=1001)
            assert not case.agent.backend.prompts
            assert counter.exists() and int(counter.read_text().strip()) == 1
            row = case.agent.scheduler_repository.history()[0][0]
            assert row["status"] == "done"
            assert row["structured_result"]["workflow_run_id"] == round_workflow_run_id(srun_id, 1)
    finally:
        case.agent.scheduler_service.monitor_pool.shutdown()


@pytest.mark.parametrize("orphan_shape", ["running_dead_holder_reserved_step", "persisted_interrupted_orphan"])
@pytest.mark.parametrize(("provider", "owner_id"), [("local", "main"), ("feishu", "ou_monitor_fixture")])
def test_interrupted_orphan_workflow_record_settles_unknown(
    tmp_path, provider, owner_id, orphan_shape,
):
    import dataclasses

    from agent_py_agent.agent.conversation.background_shutdown import BackgroundAdmissionClosed
    from agent_py_agent.agent.scheduler.monitor_attention import round_workflow_run_id
    from agent_py_agent.agent.workflows import concurrency_policy as cp_mod
    from agent_py_agent.agent.workflows.engine import WorkflowEngine
    from agent_py_agent.agent.workflows.run_store import WorkflowRunStore, interrupted_orphan_record

    case = _paused_workflow_monitor(
        tmp_path / "ws", tmp_path / "home", provider, owner_id,
        on_error="fail", effects="external", repair_prompt="修复断点",
    )
    try:
        case.scripts.save_script(
            AssetDescriptor(
                id=case.script.id, kind="script", name="外部成功脚本", metadata={"effects": "external"},
            ),
            'import json\nprint(json.dumps({"ok": True}))\n',
            expected_revision=1,
        )
        template = WorkflowEngine(
            case.agent.home_paths.owner_home_dir,
            workspace_root=case.agent.tools.workspace_root,
            owner_id=case.agent.home_paths.owner_id,
        ).run_workflow("wf_pause")
        dead_ident = {**cp_mod._self_identity(), "pid": 99999999}
        case.agent.scheduler_service.enqueue_ready_runs(now=1000)
        srun_id = case.agent.scheduler_repository.queued_runs(now=1000)[0]["run_id"]
        wf_id1 = round_workflow_run_id(srun_id, 1)
        wstore = WorkflowRunStore(case.agent.home_paths.owner_home_dir)

        def crash_leaving_orphan(*_args, **_kwargs):
            step0 = dataclasses.replace(
                template.steps[0],
                status="running",
                ended_at="",
                escalation_result={
                    "effects": "external",
                    "attempt_id": "att_1",
                    "effect_state": "reserved",
                    "effect_reservation_id": "res_1",
                },
            )
            running_rec = dataclasses.replace(
                template, workflow_run_id=wf_id1, status="running", ended_at="", steps=(step0,),
            )
            wstore.create_run(running_rec)
            if orphan_shape == "running_dead_holder_reserved_step":
                with wstore._lock(wf_id1):
                    data = wstore._read(wf_id1, "run.json")
                    data["concurrency_claim"] = {"phase": "executing", "callback_identity": dead_ident}
                    wstore._commit_run_data(wf_id1, data)
            else:
                persisted = interrupted_orphan_record(wstore.load_run(wf_id1), now=1001.0)
                wstore.save_run(persisted)
            raise BackgroundAdmissionClosed("worker_died_leaving_orphan")

        with patch(
            "agent_py_agent.agent.agent_core.tool_only_execution.execute_tool_work",
            side_effect=crash_leaving_orphan,
        ):
            case.scheduler.tick(now=1001)

        case.scheduler.tick(now=1040)
        assert not case.agent.backend.prompts
        row = case.agent.scheduler_repository.history(job_id=case.job_id)[0][0]
        assert row["status"] == "unknown"
        assert row["error_code"] == "SCHEDULER_RUN_OUTCOME_UNKNOWN"
        assert "本轮工作流的上一次执行已启动，其执行结果无法确认" in row["error_message"]
        _assert_single_unknown_notice(case, provider, wf_id1)
    finally:
        case.agent.scheduler_service.monitor_pool.shutdown()


@pytest.mark.parametrize(("provider", "owner_id"), [("local", "main"), ("feishu", "ou_monitor_fixture")])
def test_skipped_workflow_retry_uses_admission_receipt_and_stays_silent(
    tmp_path, provider, owner_id,
):
    import threading
    import time
    from pathlib import Path

    from agent_py_agent.agent.agent_core import tool_only_execution as toe_mod
    from agent_py_agent.agent.conversation.background_shutdown import BackgroundAdmissionClosed
    from agent_py_agent.agent.workflows.engine import WorkflowEngine

    case = _paused_workflow_monitor(
        tmp_path / "ws", tmp_path / "home", provider, owner_id, on_error="fail",
    )
    try:
        case.scripts.save_script(
            AssetDescriptor(
                id=case.script.id, kind="script", name="慢速持有人步骤", metadata={"effects": "read_only"},
            ),
            "import time, json\ntime.sleep(1.5)\nprint(json.dumps({'ok': True}))\n",
            expected_revision=1,
        )
        store_path = Path(case.agent.home_paths.owner_home_dir) / "data" / "scheduler" / "store.json"
        raw = json.loads(store_path.read_text())
        raw["jobs"][case.job_id]["rules"][0]["tool"]["arguments"]["concurrency_policy"] = "skip_if_running"
        if raw["jobs"][case.job_id].get("tool"):
            raw["jobs"][case.job_id]["tool"]["arguments"]["concurrency_policy"] = "skip_if_running"
        store_path.write_text(json.dumps(raw))
        case.agent.scheduler_repository._cache = None

        eng = WorkflowEngine(
            case.agent.home_paths.owner_home_dir,
            workspace_root=case.agent.tools.workspace_root,
            owner_id=case.agent.home_paths.owner_id,
        )
        holder = threading.Thread(
            target=lambda: eng.run_workflow("wf_pause", concurrency_policy="skip_if_running"),
            daemon=True,
        )
        holder.start()
        time.sleep(0.25)
        try:
            orig_etw = toe_mod.execute_tool_work
            calls = {"n": 0}

            def crash_after_skipped_store_write(*args, **kwargs):
                res = orig_etw(*args, **kwargs)
                calls["n"] += 1
                if calls["n"] == 1:
                    raise BackgroundAdmissionClosed("synthetic_crash_after_skipped_store_write")
                return res

            with patch(
                "agent_py_agent.agent.agent_core.tool_only_execution.execute_tool_work",
                side_effect=crash_after_skipped_store_write,
            ):
                case.agent.scheduler_service.enqueue_ready_runs(now=1000)
                case.scheduler.tick(now=1001)
                case.scheduler.tick(now=1040)

            assert calls["n"] == 1
            row = case.agent.scheduler_repository.history(job_id=case.job_id)[0][0]
            assert row["status"] == "skipped"
            assert row["error_code"] == "WORKFLOW_RUN_SKIPPED_ALREADY_RUNNING"
            if provider == "local":
                notices = [
                    m for m in case.agent.conversation_store.messages.recent(case.origin.thread_id, limit=20)
                    if (m.metadata or {}).get("monitor_attention_notice")
                ]
                assert notices == []
            else:
                notice_attempts = [
                    a for a in case.agent.delivery_service.attempts
                    if a[0].idempotency_key.startswith("monitor-attention:")
                ]
                assert notice_attempts == []
        finally:
            holder.join(timeout=3.0)
    finally:
        case.agent.scheduler_service.monitor_pool.shutdown()
