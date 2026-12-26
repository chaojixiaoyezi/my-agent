"""同一次只读查询在两种老化规模上的结果、会话核验次数与执行计划。"""
from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent.agent_core.orchestration.tools import list_owner_sessions as listing
from agent_py_agent.agent.capability.config import CapabilityConfig
from agent_py_agent.agent.conversation.models import ChannelBinding, ConversationThread
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home, home_paths_with_owner


# 函数用途: 在真实的用户库写入两档已结束的会话，混入同分、内部和外户记录。
def _home(root, size, identity):
    base = home_paths(root / "home")
    home = home_paths_with_owner(base, ensure_owner_home(base.root, identity))
    owner = home.owner_home_dir
    store = ConversationStore(owner / "conversations")
    template = ConversationThread("here", "u", owner_id=home.owner_id, owner_home=str(owner), updated_at=10000.0)
    with kept_files.transaction(owner, scope="user"):
        for i in range(size):
            store.threads.write(replace(template, thread_id=f"old-{i:05d}", status="archived", updated_at=float(i + 1)))
        store.threads.write(template)
        store.threads.write(replace(template, thread_id="also", channel_bindings=(
            ChannelBinding("feishu", "chat", "u", "u", "also"),)))
        store.threads.write(replace(template, thread_id="other", owner_home=str(root / "elsewhere"), updated_at=11000.0))
        for i in range(12):
            store.threads.write(replace(template, thread_id=f"inner-{i}", metadata={"thread_kind": "agent"}, updated_at=12000.0))
    return SimpleNamespace(home_paths=home, conversation_store=store,
                           _capability_config_runtime_snapshot=SimpleNamespace(config=CapabilityConfig()),
                           _current_run_params=SimpleNamespace(task_attributes={"conversation_thread_id": "here"}))


# 函数用途: 冻结改前工具的全量选择顺序，比较完整公开字段和可发类型。
def _old_list(agent, limit):
    with kept_files.readonly_snapshot(agent.home_paths.owner_home_dir):
        threads, errors = agent.conversation_store.threads.list_report(limit=0)
    home = listing._owner_home(agent)
    rows = [listing._session_row(t, listing._caller_identity(agent), "here", agent._capability_config_runtime_snapshot.config)
            for t in threads if listing._listable(t, home)]
    rows.sort(key=lambda row: row["last_activity_at"], reverse=True)
    return dict(sessions=rows[:limit], current_thread_id="here", returned=min(len(rows), limit),
                truncated=len(rows) > limit, unreadable_records=len(errors))


# 函数用途: 直接数原记录核验，包含指纹缓存命中和损坏行。
def _measure(threads, action):
    with patch.object(threads, "_load_path_report", wraps=threads._load_path_report) as loads:
        result = action()
    return result, loads.call_count


# 函数用途: 确认过滤后补足页、同分顺序和当前会话标记，重开对象后看见别的写者。
@pytest.mark.parametrize("identity", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_lists")])
def test_list_visible_sessions(tmp_path, identity):
    counts = []
    for size in (200, 2000):
        agent = _home(tmp_path / str(size), size, identity)
        store = agent.conversation_store
        tool = listing.ListOwnerSessionsTool(agent)
        for limit in (1, 5, 20):
            expected = _old_list(agent, limit)
            with kept_files.readonly_snapshot(agent.home_paths.owner_home_dir):
                outcome, calls = _measure(store.threads, lambda: tool.execute({"limit": limit}))
            assert outcome.ok and json.loads(outcome.output) == expected
            if limit == 5:
                counts.append(calls)
        writer = ConversationStore(store.storage.root, initialize=False)
        writer.threads.write(replace(writer.threads.require("old-00001"), updated_at=15000.0))
        agent.conversation_store = ConversationStore(store.storage.root, initialize=False)
        with kept_files.readonly_snapshot(agent.home_paths.owner_home_dir):
            assert json.loads(tool.execute({"limit": 1}).output) == _old_list(agent, 1)
    print("list_owner_sessions", counts)
    assert counts[1] <= counts[0] + 2 and max(counts) <= 24
