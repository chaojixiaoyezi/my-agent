"""S2-9：每线程 usage 派生库的连接不常驻。

锁定：
- 不在请求连接作用域里时，追加与汇总用完即关，进程里不留任何 `-usage.sqlite3` 句柄。
- 在请求作用域里，同时打开的库数不超过作用域上限；作用域结束后全部关闭。
  现状更严：投影连接是普通 sqlite3.Connection，作用域在每次归还时就关闭它，作用域内也是 0。
以后若有改动让这些连接跨请求常驻，必须同时带上闲置淘汰。

清点前先等本进程的来源投影排空者退役：它在后台线程里按块打开 usage 库、用完即关，
不等它会在 3.14t 上偶发数到一个正在用的句柄。
"""
from __future__ import annotations

import os

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.io import sqlite_pool, sqlite_scope

pytestmark = pytest.mark.skipif(os.name == "nt", reason="按 /dev/fd 或 /proc/self/fd 清点本进程句柄")


def _request(thread_id, number):
    bucket = {"logical_model_turn_count": 1, "physical_model_attempt_count": 1,
              "accounted_input_tokens": 7, "output_tokens": 2, "total_tokens": 9,
              "status_counts": {"finished": 1}, "backends": ["test"], "models": ["test"],
              "backend_attempt_counts": {"test": 1}, "model_attempt_counts": {"test": 1}}
    return {"thread_id": thread_id, "event_id": f"usage-{number}", "request_id": "request",
            "run_id": "run", "task_id": "task", "source": "main", "now": number + 2,
            "model_calls": {"schema": "model_call_summary.v1", **bucket,
                            "purpose_breakdown": {"schema": "model_call_purpose_breakdown.v1", "main": bucket}}}


def _open_usage_databases(store):
    assert store.model_usage.wait_window_sources()
    directory = "/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd"
    paths = set()
    for name in os.listdir(directory):
        path = sqlite_pool._fd_path(int(name))
        if "-usage.sqlite3" in path:
            paths.add(path.split("-usage.sqlite3", 1)[0])
    return paths


@pytest.fixture
def threads(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    # get_or_create 按通道绑定取同一线程；这里要 12 个互不相同的线程。
    ids = [store.threads.create(canonical_user_id=f"user-{n}").thread_id for n in range(12)]
    assert len(set(ids)) == len(ids)
    return store, ids


def test_usage_connections_close_after_each_call(threads):
    store, ids = threads
    for number, thread_id in enumerate(ids):
        store.model_usage.append_once(_request(thread_id, number))
        assert store.model_usage.summary(thread_id)["event_count"] == 1
        assert _open_usage_databases(store) == set()


def test_request_scope_bounds_open_usage_connections_and_closes_them(threads):
    store, ids = threads
    widest = 0
    with sqlite_scope.sqlite_connection_scope(True):
        for number, thread_id in enumerate(ids):
            store.model_usage.append_once(_request(thread_id, number))
            assert store.model_usage.summary(thread_id)["event_count"] == 1
            widest = max(widest, len(_open_usage_databases(store)))
        assert widest <= sqlite_scope._SQLITE_SCOPE_MAX_CONNECTIONS_COUNT
    assert _open_usage_databases(store) == set()
