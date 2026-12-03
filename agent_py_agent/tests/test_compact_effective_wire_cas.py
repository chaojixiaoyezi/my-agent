from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.compact_guard import CompactSurfaceSupersededError
from agent_py_agent.agent.conversation.compact_headroom import CompactSurfaceCAS, exposure_revision
from agent_py_agent.agent.conversation.live_tool_compact import (
    LiveToolCompactBinding,
    record_live_tool_compact_failure,
)
from agent_py_agent.agent.conversation.models import ConversationCompactCommit
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.tool_discovery import record_session_discovered_tools


def _commit(store, thread, surface):
    return store.threads.update_compact_state(
        thread.thread_id, expected_generation=thread.compact_generation,
        commit=ConversationCompactCommit("summary", {}, "checkpoint", "message", 0, 1, 0),
        admitted_surface=surface,
    )


@pytest.mark.parametrize("mutation", ["expose", "tail_rediscovered", "pin", "revoke", "activity"])
def test_effective_surface_rejects_concurrent_change_without_advancing_checkpoint(tmp_path, mutation):
    store = ConversationStore(tmp_path)
    agent = SimpleNamespace(conversation_store=store)
    thread = store.threads.create()
    params = SimpleNamespace(task_attributes={"conversation_thread_id": thread.thread_id})
    record_session_discovered_tools(agent, ("first", "last"), params=params)
    thread = store.threads.require(thread.thread_id)
    prepared, concurrent = Event(), Event()
    authorized = True
    surface = CompactSurfaceCAS(thread.compact_generation, ("first", "last"), ("last",),
                                exposure_revision(thread), "scope", "wire", lambda: authorized)

    def attempt():
        prepared.set()
        assert concurrent.wait(3)
        return _commit(store, thread, surface)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(attempt)
        assert prepared.wait(3)
        if mutation in ("expose", "tail_rediscovered"):
            record_session_discovered_tools(agent, ("third" if mutation == "expose" else "last",), params=params)
        elif mutation == "pin":
            store.threads.update_atomic(thread.thread_id, lambda current: replace(
                current, metadata={**current.metadata, "pinned_tool_names": ["first"]},
            ))
        elif mutation == "revoke":
            authorized = False
        else:
            store.threads.update_atomic(thread.thread_id, lambda current: replace(
                current, metadata={**current.metadata, "user_activity_generation": 1},
            ))
        winner = store.threads.require(thread.thread_id)
        concurrent.set()
        with pytest.raises(CompactSurfaceSupersededError, match="工具展示或线程活动已更新") as superseded:
            future.result(3)
    record_live_tool_compact_failure(LiveToolCompactBinding(store, thread), superseded.value)
    assert store.threads.require(thread.thread_id) == winner
    assert winner.compact_generation == thread.compact_generation


def test_winner_may_remove_last_suffix_without_making_it_pending(tmp_path):
    store = ConversationStore(tmp_path)
    agent = SimpleNamespace(conversation_store=store)
    thread = store.threads.create()
    params = SimpleNamespace(task_attributes={"conversation_thread_id": thread.thread_id})
    record_session_discovered_tools(agent, ("cold",), params=params)
    record_session_discovered_tools(agent, ("pending",), params=params, native=False)
    thread = store.threads.require(thread.thread_id)
    surface = CompactSurfaceCAS(thread.compact_generation, ("cold",), (), exposure_revision(thread), "scope", "wire")
    committed = _commit(store, thread, surface)
    assert committed.compact_generation == thread.compact_generation + 1
    assert committed.loaded_tool_names == ()
    assert committed.metadata["pending_discovered_tools"] == ["pending"]
    assert committed.metadata["discovered_tool_history"] == ["cold", "pending"]
    with pytest.raises(RuntimeError, match="generation changed"):
        _commit(store, thread, surface)
