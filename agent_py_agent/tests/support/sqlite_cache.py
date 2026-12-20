"""隔开各测试的真实 SQLite 缓存及与之配对的停放记录。"""

from collections import OrderedDict
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.runtime_db import recovery_guard


@contextmanager
def sqlite_cache_state():
    # 只换账本会让 LRU 淘汰前序测试的连接，却没有给本测试归还票据。
    registry, capacity = sqlite_pool._Registry(), sqlite_pool._CapacityLedger()
    with pytest.MonkeyPatch.context() as isolated:
        isolated.setattr(sqlite_pool, "_REGISTRY", registry)
        isolated.setattr(sqlite_pool, "_CAPACITY", capacity)
        isolated.setattr(recovery_guard, "_PARKED", OrderedDict())
        isolated.setattr(recovery_guard, "_PARKED_LRU", OrderedDict())
        isolated.setattr(recovery_guard, "_PARKED_BY_PATH", {})
        isolated.setattr(recovery_guard, "_PARKED_PATH_COUNTS", {})
        isolated.setattr(recovery_guard, "_PARKED_EPOCHS", {})
        isolated.setattr(recovery_guard, "_UNCLOSED_PARKED", [])
        try:
            yield
        finally:
            registry.retire_idle(float("inf"))
            for path in tuple(capacity.cached):
                recovery_guard.retire_parked_runtime_connections(path)
            assert not registry.entries and not registry.idle_lru and not capacity.by_type
            assert not recovery_guard._PARKED and not recovery_guard._PARKED_LRU
            assert not recovery_guard._PARKED_BY_PATH and not recovery_guard._PARKED_PATH_COUNTS
            assert not recovery_guard._UNCLOSED_PARKED


@pytest.fixture
def isolated_sqlite_cache():
    with sqlite_cache_state():
        yield
