"""仅统计合成目录的路径解析次数，不依赖机器时钟或网关进程。"""

import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent import path_access_policy
from agent_py_agent.agent.gateway_parts import (
    request_history,
    request_worker,
    stop_convergence,
    terminal_closeout_due,
    terminal_closeout_intent,
)
from agent_py_agent.agent.io import verified_read_cache


def _attempt(paths):
    with terminal_closeout_intent.terminal_closeout_attempt(paths, "request", "attempt") as acquired:
        assert acquired
        with terminal_closeout_intent.terminal_closeout_attempt(paths, "request", "attempt") as other:
            assert not other


@pytest.mark.parametrize("lookup", [
    stop_convergence.next_stop_obligation_seconds,
    terminal_closeout_due.next_due_closeout_seconds,
    request_worker.gateway_conversation_scheduler,
    _attempt,
    lambda paths: request_history._thread_append_lock(SimpleNamespace(storage=paths), "thread"),
], ids=["stop", "closeout", "scheduler", "attempt", "history"])
def test_warm_gateway_keys_do_not_walk_each_component(tmp_path, monkeypatch, lookup):
    root = tmp_path / "deployment" / "state" / "gateway"
    root.mkdir(parents=True)
    if verified_read_cache._directory_location(root) is None:
        pytest.skip("平台不提供目录当前位置，保留完整解析")
    paths = SimpleNamespace(root=root)
    first = lookup(paths)
    resolve = Mock(wraps=os.path.realpath)
    monkeypatch.setattr(os.path, "realpath", resolve)
    assert lookup(paths) is first
    assert resolve.call_count == 0
    # 环境不再能证明目录位置时，必须重走原解析。
    monkeypatch.setattr(verified_read_cache, "_directory_real_path", lambda _fd: None)
    monkeypatch.setattr(path_access_policy, "NAME_ONLY", 0)
    assert lookup(paths) is first
    assert resolve.call_count > 0


def test_empty_owner_backoff_needs_no_path_resolution(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "_memory_read_index_blocked_until", {})
    resolve = Mock(wraps=os.path.realpath)
    monkeypatch.setattr(os.path, "realpath", resolve)
    owner = tmp_path / "owner"
    assert not discovery.memory_read_index_blocked(owner)
    discovery.clear_memory_read_index_blocked(owner)
    assert resolve.call_count == 0
    discovery.note_memory_read_index_blocked(owner, 60)
    assert discovery.memory_read_index_blocked(owner)
    assert not discovery.memory_read_index_blocked(tmp_path / "other")
    discovery.clear_memory_read_index_blocked(owner)
    assert not discovery.memory_read_index_blocked(owner)
