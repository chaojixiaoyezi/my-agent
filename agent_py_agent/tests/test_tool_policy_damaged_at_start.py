"""断电后管理员的工具审批文件可能是空的或半截：服务照常启动，按最严的一档处理并告诉他；别人的坏文件不动。"""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts import request_execution
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.settings.owner_permission_config import (
    ApprovalModeError,
    DamagedToolPolicyError,
    read_owner_tool_policy,
)
from agent_py_agent.agent.user_space import approval_mode
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.cli.workspace_resolution import config_with_owner_permission_mode

CHOSEN = json.dumps({"schema_version": "tool-policy.v1", "permission_mode": "full-access", "disabled_tools": ["run_command"]}).encode()


def _home(root, identity):
    return home_paths_with_owner(home_paths(root), ensure_owner_home(home_paths(root).root, identity))


@pytest.mark.parametrize("content", [b"", CHOSEN[: len(CHOSEN) // 2], b"[]", b"\xff\x00"])
def test_a_damaged_admin_policy_becomes_the_strictest_one(tmp_path, caplog, content):
    home = _home(tmp_path, OwnerIdentity.local_main())
    path = home.owner_tool_policy_json
    path.write_bytes(CHOSEN)
    config = AgentConfig(my_agent_home=str(tmp_path))
    assert config_with_owner_permission_mode(config).access_mode == "full-access"
    path.write_bytes(content)
    with caplog.at_level(logging.WARNING, logger=approval_mode.__name__):
        started = config_with_owner_permission_mode(config)
    assert started.access_mode == "workspace-write" and approval_mode.read_approval_mode(home) == "ask"
    kept, = path.parent.glob("tool_policy.json.damaged-*")
    assert kept.read_bytes() == content and kept.stat().st_mode & 0o777 == path.stat().st_mode & 0o777 == 0o600
    assert kept.name in caplog.text
    config_with_owner_permission_mode(config)
    assert len(list(path.parent.glob("tool_policy.json.damaged-*"))) == 1


def test_the_admin_is_told_once_and_can_choose_again(tmp_path):
    home = _home(tmp_path, OwnerIdentity.local_main())
    home.owner_tool_policy_json.write_bytes(b"")
    config_with_owner_permission_mode(AgentConfig(my_agent_home=str(tmp_path)))
    store = ConversationStore(tmp_path / "conversations")
    first, second = (store.threads.create(owner_id="local/main", title=name).thread_id for name in ("a", "b"))
    agent = SimpleNamespace(home_paths=home)
    for thread in (first, second):
        request_execution._queue_tool_policy_reset_notice(agent, store, thread)
    notice, = store.threads.load(first).pending_host_notices
    assert "每次询问" in notice["text"] and "tool_policy.json.damaged-" in notice["text"]
    assert store.threads.load(second).pending_host_notices == ()
    approval_mode.execute_approval_mode_operation(home, "set", "auto")
    assert approval_mode.read_approval_mode(home) == "auto"


def test_other_peoples_damaged_policy_and_unknown_settings_still_refuse(tmp_path):
    user = _home(tmp_path, OwnerIdentity("feishu", "user", "ou_fixture"))
    user.owner_tool_policy_json.write_bytes(b"")
    with pytest.raises(DamagedToolPolicyError):
        read_owner_tool_policy(user)
    assert user.owner_tool_policy_json.read_bytes() == b""
    main = _home(tmp_path, OwnerIdentity.local_main())
    unknown = b'{"schema_version":"tool-policy.v1","permission_mode":"everything"}'
    main.owner_tool_policy_json.write_bytes(unknown)
    with pytest.raises(ApprovalModeError):
        config_with_owner_permission_mode(AgentConfig(my_agent_home=str(tmp_path)))
    assert main.owner_tool_policy_json.read_bytes() == unknown
