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
    # 升级前建好的旧规则监控：新工具拒绝新建规则，先按正常监控建好，再由仓库写入旧规则形状，只验旧规则照常运行。
    with patch("agent_py_agent.agent.scheduler.tool.time.time", return_value=900):
        created = tool.execute({"action": "create", "name": "脚本监控", "description": "每分钟探测一次",
                                "prompt": "每分钟探测", "schedule_kind": "every", "every_seconds": 60,
                                "anchor_at": 1000, "delivery": {"mode": "origin"}})
    assert created.ok, created.output
    job_id = json.loads(created.output)["job"]["job_id"]
    repo = agent.scheduler_repository
    repo.update_job(job_id, patch={"rules": [rule]}, expected_version=repo.get_job(job_id)["version"], now=900)
    return SimpleNamespace(agent=agent, scripts=scripts, script=script, tool=tool, origin=origin,
        job_id=job_id, scheduler=scheduler)



def _legacy_postcheck(agent, created, postcheck):
    repo = agent.scheduler_repository
    job_id = json.loads(created.output)["job"]["job_id"]
    repo.update_job(job_id, patch={"postcheck": postcheck}, expected_version=repo.get_job(job_id)["version"], now=900)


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
            })
        assert created.ok, created.output
        # 升级前的后置检查监控：新工具不再接受 postcheck，由仓库写入旧形状，只验旧检查照常生效。
        _legacy_postcheck(agent, created, {"artifacts": [{"path": "never_created_marker.json", "min_bytes": 1}]})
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
            })
        assert created.ok, created.output
        _legacy_postcheck(agent, created, {"artifacts": [{"path": "missing_postcheck_output.json", "min_bytes": 1}]})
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


