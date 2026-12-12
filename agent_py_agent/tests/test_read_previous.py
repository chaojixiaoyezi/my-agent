"""冻结旧格式样本，验证本版读口，不依赖外部仓库、历史分支或真实收件箱。"""
import json

import pytest

from agent_py_agent.agent.gateway_parts.managed_portal import managed_ingress_owner
from agent_py_agent.agent.gateway_parts.request_owner_binding import frozen_request_owner
from agent_py_agent.agent.gateway_parts.request_space import read_legacy_request_space
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity


@pytest.mark.parametrize("source", ["business:sessions.submit", "http:local"])
def test_previous_personal_queue_formats_are_read_without_rewriting(source):
    binding = {"user_id": "fixture", "conversation_id": "fixture-chat", "thread_id": "fixture-thread"}
    item = {
        "source": source, "user_id": "fixture",
        "host_request_owner.v1": {"provider": "local", "owner_kind": "user", "owner_id": "fixture"},
        "host_managed_business_ingress.v1": binding,
        "metadata": {"channel": "local", "user_id": "fixture"},
        "conversation": {"channel": "local", "channel_user_id": "fixture", "canonical_user_id": "fixture",
                         "channel_conversation_id": "fixture-chat", "thread_id": "fixture-thread"},
    }
    original = json.dumps(item)
    assert managed_ingress_owner(item) == OwnerIdentity.local_user("fixture")
    assert json.dumps(item) == original


@pytest.mark.parametrize("provider,kind,actor,owner_id", [
    ("local", "main", "main", "local/main"),
    ("feishu", "user", "ou_fixture", "providers/feishu/users/ou_fixture"),
])
def test_previous_ordinary_history_keeps_frozen_owner(provider, kind, actor, owner_id):
    snapshot = {"owner_id": owner_id, "actor_id": actor, "thread_id": "fixture-thread",
                "space_id": "fixture-space", "revision": 2, "source": "thread"}
    item = {"host_request_owner.v1": {"provider": provider, "owner_kind": kind, "owner_id": actor},
            "host_session_space.v1": snapshot}
    original = json.dumps(item)
    assert frozen_request_owner(item) == OwnerIdentity(provider, kind, actor)
    assert managed_ingress_owner(item) is None
    history = read_legacy_request_space(item, owner_id=owner_id, actor_id=actor, thread_id="fixture-thread")
    assert history == snapshot and history is not snapshot
    assert json.dumps(item) == original
