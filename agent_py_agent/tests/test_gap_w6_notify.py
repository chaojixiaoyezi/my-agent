"""调度仍可投原会话。旧渠道记录保留给回滚，不再注册外发支路或触发唤醒。"""
import pytest

from agent_py_agent.agent.agent_core.runtime_mixin import SimpleAgentRuntimeMixin
from agent_py_agent.agent.conversation.host_actor import HostActorError
from agent_py_agent.agent.scheduler import notification_binding as notify
from agent_py_agent.agent.user_space.admin_channel_identity import (
    bind_admin_channel_identity,
    find_admin_channel_identity,
    remove_admin_channel_identity,
)
from agent_py_agent.tests.test_schedule_control import _agent


def test_legacy_webhook_has_no_producer_drain_deadline_or_sender():
    assert not hasattr(SimpleAgentRuntimeMixin, "prepare_notification_outbox_repository")
    for name in ("enqueue_completed_notification", "notification_deadline", "resume_notifications",
                 "enqueue_event", "_send_webhook", "_kick", "_drain"):
        assert not hasattr(notify, name)


def test_bound_channel_still_requires_original_owner_and_live_binding(tmp_path):
    agent = _agent(tmp_path)
    home = agent.home_paths
    bind_admin_channel_identity(home.root, "feishu", "fixture")
    actor = find_admin_channel_identity(home.root, "feishu", "fixture")
    thread = agent.conversation_store.threads.get_or_create({
        "channel": "feishu", "channel_conversation_id": "private", "channel_user_id": "fixture",
        "canonical_user_id": "fixture", "owner_id": home.owner_id, "owner_home": str(home.owner_home_dir),
    })
    binding = {"schema_version": notify.SCHEMA, "version": 1, "source_thread_id": thread.thread_id,
               "owner": {"provider": "local", "kind": "main", "id": home.owner_id},
               "binding": {"channel": "feishu", "conversation_id": "private", "actor_id": "fixture"},
               "admin_bound_at": actor.bound_at, "request_id": "synthetic"}
    assert notify.normalize_notification_binding(None) is None
    assert notify.bound_notification_thread(agent, binding).thread_id == thread.thread_id
    with pytest.raises(HostActorError):
        notify.bound_notification_thread(agent, dict(binding, owner={**binding["owner"], "id": "local/other"}))
    remove_admin_channel_identity(home.root, "feishu", "fixture")
    with pytest.raises(HostActorError):
        notify.bound_notification_thread(agent, binding)
