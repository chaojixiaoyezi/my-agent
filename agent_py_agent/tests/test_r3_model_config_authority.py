"""子代理跨模型授权由人工签发，工具只能在已有层内缩减。"""
import json
from uuid import uuid4

import pytest

from agent_py_agent.agent.runtime_context import (
    restore_current_subagent_context,
    set_current_subagent_context,
)
from agent_py_agent.agent.settings.decision_settings_schema import CHILD_MODEL_CANDIDATES_KEY
from agent_py_agent.agent.tooling.user_config_tool import UserConfigTool
from agent_py_agent.tests.test_decision_settings import host_at, patch


@pytest.mark.parametrize("scope", ["owner", "thread"])
def test_model_can_only_narrow_already_granted_child_profiles(tmp_path, scope):
    host = host_at(tmp_path)
    thread = host.conversation_store.threads.get_or_create(
        {"canonical_user_id": "alice", "owner_id": "alice", "channel_conversation_id": "parent"})
    previous = set_current_subagent_context(host, run_id="runner",
                                            task_attributes={"agent_thread_id": thread.thread_id})
    field = CHILD_MODEL_CANDIDATES_KEY
    first, second = str(uuid4()), str(uuid4())
    tool = UserConfigTool(host)

    def read():
        result = tool.execute({"action": "decision_read", "scope": scope})
        assert result.ok, result.output
        return json.loads(result.output)

    def update(action, **arguments):
        return tool.execute({"action": action, "scope": scope, "expected_revision": read()["revision"], **arguments})

    try:
        # 另一层已获授权也不能成为模型在本层签发长期权限的来源。
        patch(host, {field: [first, second]}, thread_id=thread.thread_id,
              scope="thread" if scope == "owner" else "owner")
        before = read()
        first_grant = update("decision_patch", changes={field: [first], "enabled": True})
        assert (first_grant.error_code, first_grant.effect_outcome) == ("TOOL_PERMISSION_DENIED", "not_started")
        assert read()["revision"] == before["revision"]
        assert read()["overrides"][scope] == before["overrides"][scope]

        patch(host, {field: [first, second]}, thread_id=thread.thread_id, scope=scope)
        smaller = update("decision_patch", changes={field: [first], "enabled": True})
        assert smaller.ok, smaller.output
        before = read()
        assert before["overrides"][scope] == {field: [first], "enabled": True}
        for denied in (update("decision_patch", changes={field: [first, second]}),
                       update("decision_patch", changes={field: []}),
                       update("decision_reset", fields=[field, "enabled"])):
            assert (denied.error_code, denied.effect_outcome) == ("TOOL_PERMISSION_DENIED", "not_started")
        assert read()["revision"] == before["revision"]
        assert read()["overrides"][scope] == before["overrides"][scope]
        restored = patch(host, {field: [second]}, thread_id=thread.thread_id, scope=scope)
        assert restored["overrides"][scope][field] == [second]
    finally:
        restore_current_subagent_context(host, previous)
