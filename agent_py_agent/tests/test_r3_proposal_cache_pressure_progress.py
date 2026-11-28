"""普通 SQLite 缓存满载时，匿名排序投影可替换空闲票继续跨页暖机。"""

import json
import multiprocessing
import sqlite3
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack
from functools import partial

from agent_py_agent.agent.capability.skill_proposal_index import ProposalIndexUnavailable, index_for
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.tests.test_r3_skill_proposal_index_lifecycle import _read


def _ordinary(directory, name):
    path = directory / name
    path.touch()
    return sqlite_pool.PooledSqlite(
        path, verify_open=partial(sqlite3.connect, path, check_same_thread=False, cached_statements=0),
        ensure_schema=lambda db: None,
    )


def _verify_full_cache(root):
    capacity = sqlite_pool.sqlite_capacity_limits()["cache_per_process"]

    def cached():
        return sqlite_pool.connection_budget_snapshot()["fds"]["sqlite_cached"]

    pools = [_ordinary(root, f"ordinary-{n}.db") for n in range(capacity)]
    cold = _ordinary(root, "new-ordinary.db")
    directory = root / "proposals"
    directory.mkdir()
    for n in range(7):
        (directory / f"{n}.json").write_text(json.dumps({"proposal_id": str(n), "status": "pending", "created_at": str(n)}))
    index = index_for(directory)
    with ExitStack() as active:
        leases = [active.enter_context(pool.checkout()) for pool in pools]
        assert cached() == capacity
        with index.pool.checkout() as overflow:
            assert overflow.execute("SELECT 1").fetchone() == (1,)
        assert all(conn.execute("SELECT 1").fetchone() == (1,) for conn in leases)
        assert cached() == capacity

    with pools[0].checkout() as reader:
        with cold.checkout():
            pass
        assert len(sqlite_pool.held_connections_by_db()) == capacity
        assert str(cold.path) not in sqlite_pool.held_connections_by_db()
        for _ in range(4):
            try:
                rows, _ = index.page(directory, read=_read, scan_limit=3, status=None, before=None, inclusive=False, limit=10)
            except ProposalIndexUnavailable as exc:
                assert exc.code == "SKILL_PROPOSAL_INDEX_WARMING"
            else:
                assert {row[0] for row in rows} == {str(n) for n in range(7)}
                break
        else:
            raise AssertionError("满缓存后每次都丢失前三个叶子的扫描进度")
        assert reader.execute("SELECT 1").fetchone() == (1,)
        assert cached() == capacity
    assert sqlite_pool.retire_idle_connections(now=float("inf")) == capacity


def test_cache_full_progress_with_real_tickets(tmp_path):
    # 独立进程确保实际踩满所有票，避免改动其他测试已借出的读者或清空其全局缓存。
    with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as pool:
        pool.submit(_verify_full_cache, tmp_path).result(timeout=60)
