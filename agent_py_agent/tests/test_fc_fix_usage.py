"""普通合成历史：迁移、个人会话汇总及回退导出。"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.conversation.store_usage import ModelUsageStore
from agent_py_agent.agent.user_space import kept_files


@pytest.fixture
def usage(tmp_path):
    owner = tmp_path / "home" / "owners" / "local" / "sample"
    directory = owner / "conversations" / "model_usage"
    directory.mkdir(parents=True)
    with kept_files.writable_process_scope(True):
        try:
            yield ModelUsageStore(directory, require_thread=lambda tid: tid, update_thread_atomic=None), owner
        finally:
            kept_files.close_connections(owner, scope="user")


def request(thread, ordinal):
    return {
        "thread_id": thread, "event_id": f"e{ordinal}", "request_id": "r",
        "source": "main", "now": float(ordinal + 1), "model_calls": {"schema": "model_call_summary.v1", "physical_model_attempt_count": 1},
    }


def test_thread_summaries_are_independent(usage):
    store, _ = usage
    store.append_once(request("first", 1))
    store.append_once(request("second", 1))
    store.append_once(request("second", 2))
    assert [store.summary(tid)["event_count"] for tid in ("first", "second")] == [1, 2]


def test_source_plan_notices_changes_before_and_after_iteration(usage):
    store, _ = usage
    store.append_once(request("first", 1))
    plan = store.window_source_plan()
    store.append_once(request("second", 2))
    with pytest.raises(ValueError, match="usage source index changed"):
        list(plan.rows())
    rows = store.window_source_plan().rows()
    assert next(rows)[0] == "first"
    store.append_once(request("third", 3))
    with pytest.raises(ValueError, match="usage source index changed"):
        list(rows)
