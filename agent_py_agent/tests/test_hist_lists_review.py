"""第二段复核，按两档历史实测只读、代次、单步配额和制品选择。"""
from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent.agent_core.orchestration.tools import list_owner_sessions as listing
from agent_py_agent.agent.capability.config import CapabilityConfig
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.tests.test_hist_lists import _measure


# 函数用途: 两种户根各跑一遍相同的存储合同。
@pytest.fixture(params=(OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_review")))
def identity(request):
    return request.param


# 函数用途: 用未切换的规范文件和旧版独立列表库重现升级首查。
def _legacy_home(root, size, identity):
    base = home_paths(root / "home")
    home = home_paths_with_owner(base, ensure_owner_home(base.root, identity))
    owner = home.owner_home_dir
    with kept_files.writable_process_scope(False):
        store = ConversationStore(owner / "conversations")
        template = ConversationThread("recent", "u", owner_id=home.owner_id, owner_home=str(owner), status="archived")
        store.storage.threads_dir.mkdir(exist_ok=True, parents=True)
        for i in range(size):
            row = replace(template, thread_id=f"thread-{i:05d}", updated_at=float(i + 1))
            store.storage.thread_path(row.thread_id).write_text(json.dumps(row.to_dict()))
        index = store.threads._get_read_index()
        for _ in range(size // 32 + 10):
            if index.maintain()["coverage"] == "complete":
                break
        else:
            pytest.fail("旧名单未完成")
        assert index.path.is_file()
    return SimpleNamespace(home_paths=home, conversation_store=store,
                           _capability_config_runtime_snapshot=SimpleNamespace(config=CapabilityConfig()),
                           _current_run_params=SimpleNamespace(task_attributes={}))


# 函数用途: 在可写进程直接调工具，保留旧名单原件并确认后台仍能接管。
def test_listing_does_not_adopt(tmp_path, identity):
    counts = []
    for size in (200, 2000):
        agent = _legacy_home(tmp_path / str(size), size, identity)
        store = agent.conversation_store
        index = store.threads._get_read_index()
        before = index.path.stat()
        tool = listing.ListOwnerSessionsTool(agent)
        with (kept_files.writable_process_scope(True),
              patch.object(kept_files, "transaction", wraps=kept_files.transaction) as writes,
              patch.object(index, "_adopt_older_list", wraps=index._adopt_older_list) as adoption):
            out, reads = _measure(store.threads, lambda: tool.execute({"limit": 5}))
        assert out.ok and json.loads(out.output)["sessions"][0]["thread_id"] == f"thread-{size - 1:05d}"
        counts.append((writes.call_count, adoption.call_count, reads))
        if index.path.exists():
            current = index.path.stat()
            assert (current.st_ino, current.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
        with kept_files.writable_process_scope(True):
            assert index.maintain()["coverage"] == "complete"
        assert not index.path.exists()
    print("list_write_takeover_read", counts)
    assert counts[0] == counts[1] == (0, 0, 6)
