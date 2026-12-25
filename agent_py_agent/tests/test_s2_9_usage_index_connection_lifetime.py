"""S2-9：每线程 usage 派生库的连接不常驻。

锁定：
- 不在请求连接作用域里时，追加与汇总用完即归还：S3-11a 起声明了可停放的 usage 连接停放给别的线程复用，同时打开的库数
  不超过全进程停放上限；闲置超过 SQLITE_POOL_IDLE_TIMEOUT_SECONDS 后，Gateway 退役段的 retire_idle_connections
  把它们全部关闭，进程里不留任何 `-usage.sqlite3` 句柄。
- 在请求作用域里，同时打开的库数不超过作用域上限加停放上限；作用域结束后只剩停放的连接，闲置到期后全部关闭。
跨请求常驻（停放）必须同时带上闲置淘汰与上限，这两条由本文件锁定。

清点前先等本进程的来源投影排空者退役：它在后台线程里按块打开 usage 库、用完即关，
不等它会在 3.14t 上偶发数到一个正在用的句柄。
"""
from __future__ import annotations

import os
import time

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation.owner_usage_index import OWNER_USAGE_DB_NAME
from agent_py_agent.agent.io import sqlite_pool, sqlite_scope
from agent_py_agent.agent.runtime_db import recovery_guard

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


def _open_usage_databases(store, owner_root):
    assert store.model_usage.wait_window_sources()
    directory = "/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd"
    # 只数本用例临时目录里的库；同进程别的用例留下的连接不归这里管
    mine = os.path.realpath(owner_root) + os.sep
    paths = set()
    for name in os.listdir(directory):
        path = sqlite_pool._fd_path(int(name))
        if not os.path.realpath(path).startswith(mine):
            continue
        for suffix in (OWNER_USAGE_DB_NAME, "-usage.sqlite3", "runtime.db"):
            if suffix in path:
                paths.add(path.split(suffix, 1)[0] + suffix)
                break
    return paths


# LLM: 模拟 Gateway 退役段在闲置期限之后的一次调用（单调钟拨过期限），只关闲置与停放的连接，不碰借出中的。
# 函数用途: 让闲置期限到期的连接（含停放的）全部关闭。
def _retire_after_idle_period(owner_root):
    from agent_py_agent.agent.user_space import kept_files

    kept_files.close_connections(owner_root, scope="user")
    sqlite_pool.retire_idle_connections(now=time.monotonic() + sqlite_pool.SQLITE_POOL_IDLE_TIMEOUT_SECONDS + 1)


@pytest.fixture
def threads(tmp_path):
    owner_root = tmp_path / "owners" / "local" / "main"
    store = ConversationStore(owner_root / "conversations")
    # get_or_create 按通道绑定取同一线程；这里要 12 个互不相同的线程。
    ids = [store.threads.create(canonical_user_id=f"user-{n}").thread_id for n in range(12)]
    assert len(set(ids)) == len(ids)
    try:
        yield owner_root, store, ids
    finally:
        _retire_after_idle_period(owner_root)


# 函数用途: 验证请求外的共享用量连接数量有界且退役后不留句柄。
def test_usage_connections_close_after_each_call(threads):
    owner_root, store, ids = threads
    for number, thread_id in enumerate(ids):
        store.model_usage.append_once(_request(thread_id, number))
        assert store.model_usage.summary(thread_id)["event_count"] == 1
        assert len(_open_usage_databases(store, owner_root)) <= recovery_guard.parked_process_capacity()
    assert (owner_root / "runtime.db").is_file()
    _retire_after_idle_period(owner_root)
    assert _open_usage_databases(store, owner_root) == set()


def test_request_scope_bounds_open_usage_connections_and_closes_them(threads):
    owner_root, store, ids = threads
    widest = 0
    with sqlite_scope.sqlite_connection_scope(True):
        for number, thread_id in enumerate(ids):
            store.model_usage.append_once(_request(thread_id, number))
            assert store.model_usage.summary(thread_id)["event_count"] == 1
            widest = max(widest, len(_open_usage_databases(store, owner_root)))
        assert 0 < widest <= sqlite_scope._SQLITE_SCOPE_MAX_CONNECTIONS_COUNT + recovery_guard.parked_process_capacity()
    assert len(_open_usage_databases(store, owner_root)) <= recovery_guard.parked_process_capacity()
    _retire_after_idle_period(owner_root)
    assert _open_usage_databases(store, owner_root) == set()
