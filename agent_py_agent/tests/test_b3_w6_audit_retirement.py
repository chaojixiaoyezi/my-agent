"""验证升级后的旧审计记录可读，并且不会再次触发模型运行。"""

from pathlib import Path

import pytest

from agent_py_agent.agent.command_catalog import unavailable_command_message
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
    ConversationStore,
)
from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.conversation.workspace_paths import (
    canonical_task_root,
    validated_durable_work_path,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig

_AUDIT_ID = "audit-retired"


@pytest.fixture
def old_audit_home(tmp_path, monkeypatch):
    agent = SimpleAgent(
        AgentConfig(enable_tools=False, model_backend="echo", my_agent_home=str(tmp_path / "home")),
        tmp_path / "workspace",
    )
    store = agent.conversation_store
    owner = Path(agent.home_paths.owner_home_dir)
    path = owner / "audits" / _AUDIT_ID
    path.mkdir(parents=True)
    thread = store.threads.get_or_create({"channel": "internal", "canonical_user_id": "main", "now": 10})
    store.tasks.bind({
        "thread_id": thread.thread_id,
        "task_id": _AUDIT_ID,
        "goal": "旧版数据",
        "status": "active",
        "work_kind": "audit",
        "work_name": "旧检查",
        "task_path": str(path),
        "cancellation_scope": "detached",
        "effective_source_bindings": [{"source_id": "retired", "profile_ref": "old-profile"}],
        "pending_prepare_request_id": "old-request",
        "now": 11,
    })
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=agent.delivery_service)

    def unexpected_model_run(_params):
        pytest.fail("旧版审计记录触发了后台模型执行")

    monkeypatch.setattr(runtime, "run_once", unexpected_model_run)
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store})
    return store, owner, thread, scheduler


@pytest.mark.parametrize("command", [
    "/audit 旧检查 prepare 检查记录",
    "/audit 1h 旧检查 检查记录",
    "/audit 旧检查 status",
    "/audit 旧检查 resume",
    "/audit 旧检查 clear",
])
def test_retired_commands_are_unsupported_controls(command):
    parsed = parse_conversation_control(command, reject_unknown_slash=True)
    assert parsed is not None
    assert parsed.kind == "unsupported" and not parsed.valid
    assert parsed.usage == unavailable_command_message("audit")


@pytest.mark.parametrize(("reason", "metadata"), [
    ("audit_finding", {}),
    ("audit_capacity_alert", {"schema_version": "audit-capacity-event.v2"}),
    ("subagent_runner_finished", {"audit_source_worker": True}),
])
def test_old_wakes_are_handled_without_model(old_audit_home, reason, metadata):
    store, _owner, thread, scheduler = old_audit_home
    wake = store.wakes.raise_signal({
        "thread_id": thread.thread_id,
        "reason": reason,
        "root_task_id": _AUDIT_ID,
        "metadata": metadata,
        "now": 12,
    })
    assert store.wakes.pending_one(wake.wake_signal_id) == wake

    assert scheduler.ready_thread_ids(now=100) == (thread.thread_id,)
    assert scheduler.tick(now=100) == []
    assert store.wakes.pending_one(wake.wake_signal_id) is None
    assert scheduler.tick(now=101) == []


@pytest.mark.parametrize("event_type", ["audit_finding", "audit_capacity_alert"])
def test_old_observations_without_wakes_are_handled_without_model(old_audit_home, event_type):
    store, _owner, thread, scheduler = old_audit_home
    event = store.observations.append({
        "thread_id": thread.thread_id,
        "root_task_id": _AUDIT_ID,
        "event_type": event_type,
        "summary": "旧版未收口记录",
        "requires_main_agent": True,
        "requires_llm_report": True,
        "now": 12,
    })
    assert [row.observation_id for row in store.observations.unhandled_requiring_main(thread_id=thread.thread_id)] == [
        event.observation_id
    ]
    assert store.wakes.pending() == []

    assert scheduler.ready_thread_ids(now=100) == (thread.thread_id,)
    assert scheduler.tick(now=100) == []
    assert store.observations.unhandled_requiring_main(thread_id=thread.thread_id) == []


def test_generic_policy_on_old_audit_link_is_disabled(old_audit_home):
    store, _owner, thread, scheduler = old_audit_home
    policy = store.progress.create({
        "thread_id": thread.thread_id,
        "task_id": _AUDIT_ID,
        "interval_seconds": 60,
        "route_channel": "internal",
        "route_target": thread.thread_id,
        "now": 12,
    })

    assert scheduler.ready_thread_ids(now=100) == (thread.thread_id,)
    assert scheduler.tick(now=100) == []
    updated = store.progress.load(policy.policy_id)
    assert updated is not None and not updated.enabled
    assert scheduler.tick(now=101) == []


def test_old_task_link_reopens_with_a_validated_audit_path(old_audit_home):
    store, owner, thread, _scheduler = old_audit_home
    reopened = ConversationStore(store.storage.root)
    link = reopened.tasks.load(_AUDIT_ID)
    assert link is not None and link.thread_id == thread.thread_id and link.work_kind == "audit"
    assert link.pending_prepare_request_id == "old-request"
    assert list(link.effective_source_bindings) == [{"source_id": "retired", "profile_ref": "old-profile"}]
    expected = owner / "audits" / _AUDIT_ID
    assert validated_durable_work_path(owner, link.task_path, link.work_kind, require_directory=True) == expected
    assert canonical_task_root(owner, expected) == (expected.parent, expected)
