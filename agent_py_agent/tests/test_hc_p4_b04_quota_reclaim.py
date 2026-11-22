"""验证维护持状态锁时让过真实 owner quota 竞争，原缓存可在下一片安全续作。"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.memory_store.jsonl import MemoryRecord
from agent_py_agent.agent.retrieval.text_vector_cache import (
    TextVectorCache,
    index_text,
    text_content_hash,
)
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_maintenance import _reclaim_text_vector_cache_orphans
from agent_py_agent.agent.user_space.owner_quota import owner_quota_enforcer_from_policy


def _make_owner(root):
    home = ensure_my_agent_home(root)
    home.owner_quota_json.write_text(json.dumps({"max_disk_mb": 1}))
    memory = home.owner_memory_long_term_jsonl
    memory.write_text(MemoryRecord("user", "retained fact").to_json() + "\n")
    live = "test:" + text_content_hash(index_text("retained fact", None))
    orphan = "test:" + "0" * 64
    cache = TextVectorCache(memory.parent / "memory_text_vectors.json")
    cache.put({live: [1.0], orphan: [2.0]})
    return home, memory, cache, live, orphan


@pytest.mark.parametrize("coordinator", [False, True])
def test_checked_owner_reclaim_leaves_busy_cache_unchanged_then_retries(tmp_path, coordinator):
    home, memory, cache, live, orphan = _make_owner(tmp_path / "a")
    other_home, _, other_cache, other_live, _ = _make_owner(tmp_path / "b")
    quota = owner_quota_enforcer_from_policy(home.owner_home_dir)
    assert quota.max_bytes == 1024 * 1024
    data = memory.read_bytes()
    cache_path = memory.parent / "memory_text_vectors.json"
    before = cache_path.stat()
    cache_bytes = cache_path.read_bytes()
    entered, release = Event(), Event()
    commits = []

    def hold():
        with quota.admission():
            entered.set()
            assert release.wait(20)

    def commit(operation):
        commits.append(True)
        return operation()

    def reclaim(target):
        options = {"commit_transition": commit} if coordinator else {}
        with locked_json_path(target.owner_data_dir / "maintenance.json"):
            return _reclaim_text_vector_cache_orphans(target, **options)

    with ThreadPoolExecutor(max_workers=3) as executor:
        holder = executor.submit(hold)
        try:
            assert entered.wait(10)
            blocked = executor.submit(reclaim, home)
            count, error = blocked.result(10)
            assert count == 0 and error.startswith("OwnerQuotaLockContention:"), (count, error)
            assert set(cache.keys()) == {live, orphan} and memory.read_bytes() == data
            after = cache_path.stat()
            assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
            assert cache_path.read_bytes() == cache_bytes
            assert len(commits) == (1 if coordinator else 0)
            assert executor.submit(reclaim, other_home).result(10) == (1, "")
            assert set(other_cache.keys()) == {other_live}
        finally:
            release.set()
        holder.result(10)
    assert reclaim(home) == (1, "")
    assert set(cache.keys()) == {live} and memory.read_bytes() == data
    assert bool(commits) == coordinator
