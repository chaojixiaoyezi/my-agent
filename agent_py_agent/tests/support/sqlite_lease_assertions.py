"""仅供测试观察物理连接身份；生产调用方不得解包租期层。"""

import math

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.io.sqlite_lease import SQLiteConnectionLease


@pytest.fixture
def sqlite_cache_room():
    """复用计数用例只退役现有闲置连接，保留实际容量与在用连接。"""
    sqlite_pool.retire_idle_connections(now=math.inf)


def physical_connection(conn):
    return conn._target if isinstance(conn, SQLiteConnectionLease) else conn


def assert_reused_lease(current, previous):
    assert isinstance(current, SQLiteConnectionLease)
    assert current is not previous
    assert physical_connection(current) is physical_connection(previous)
