"""保留通知 outbox 的 owner、幂等和原始投递身份回归。"""
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime_mixin import SimpleAgentRuntimeMixin
from agent_py_agent.agent.conversation.business_access import BusinessError
from agent_py_agent.agent.scheduler import notification_binding as notify
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_policy import OwnerServiceStore
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)


class NotificationHost(SimpleAgentRuntimeMixin):
    def __init__(self, paths):
        self.home_paths = paths
        self.config = SimpleNamespace(notify_delivery_enabled=True)


@pytest.mark.parametrize("channel", ("tui", "feishu"))
def test_scheduler_notification_deduplicates_and_uses_the_canonical_owner(tmp_path, monkeypatch, channel):
    identity = (OwnerIdentity.local_main() if channel == "tui"
                else OwnerIdentity.provider_user("feishu", "ou_fixture"))
    paths = home_paths_with_owner(home_paths(tmp_path), resolve_owner_home(tmp_path, identity))
    paths.owner_home_dir.mkdir(parents=True, exist_ok=True)
    agent = NotificationHost(paths)
    channel_id = "notification-fixture"
    store = OwnerServiceStore(paths.owner_home_dir, owner_id=paths.owner_id)

    def publish_channel(records):
        records[channel_id] = {
            "owner_id": paths.owner_id, "channel_id": channel_id,
            "enabled": True, "events": ["scheduler_delivery"],
        }
        return {"channel_id": channel_id}

    store.transaction("notify_channels", publish_channel, idempotency_key="notify_channel_fixture",
                      params_digest="notify-channel-fixture")
    monkeypatch.setattr(notify, "_kick", lambda *_: None)
    event = {"event_kind": "scheduler_delivery", "event_id": "exact-delivery", "payload": {"run_id": "run"}}
    first, = notify.enqueue_event(agent, owner_id=paths.owner_id, **event)
    second, = notify.enqueue_event(agent, owner_id=paths.owner_id, **event)

    assert first["created"] and not second["created"]
    assert first["outbox_id"] == second["outbox_id"]
    stored = agent.prepare_notification_outbox_repository().outbox_entry(first["outbox_id"])
    assert stored["owner_id"] == paths.owner_id
    assert stored["payload"] == {"event": "scheduler_delivery", "event_id": "exact-delivery",
                                 "channel_id": channel_id, "payload": {"run_id": "run"}}
    with pytest.raises(BusinessError, match="RESOURCE_NOT_FOUND"):
        notify.enqueue_event(agent, owner_id="local/foreign", **event)
