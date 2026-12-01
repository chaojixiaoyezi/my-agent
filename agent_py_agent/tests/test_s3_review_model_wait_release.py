"""S3 复审 D-P1-5：墙钟守卫下的同步模型调用，在本线程（作用域的属主）交出等待之前归还闲置的作用域连接。

旧实现只在 _generate_and_remember 里归还；墙钟守卫（timeout > 0，子代理、压缩、不停泊的网关轮次都走这里）把
它派到 MODEL_CALL_POOL 的工作线程上运行，那里不是作用域的属主，归还什么也不做；本线程则带着闲置连接
阻塞等满整个模型调用（10–300 s）。

锁定：模型请求发出时，调用方作用域里已没有闲置缓存连接；在用的项不动。
"""
from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import tool_model_generation as generation
from agent_py_agent.agent.contracts.model_call_ledger import ModelCallLedger, ModelCallStartedParams
from agent_py_agent.agent.io import sqlite_pool, sqlite_scope
from agent_py_agent.agent.io.sqlite_scope import (
    scoped_connection,
    sqlite_connection_factory,
    sqlite_connection_scope,
)
from agent_py_agent.agent.settings import AgentConfig


# 函数用途: 用例前后清理同进程别的测试留下的闲置与停放连接，避免占满进程级 SQLite 缓存名额。
@pytest.fixture(autouse=True)
def _retire_leftover_idle_connections():
    sqlite_pool.retire_idle_connections(now=sqlite_pool._now() + sqlite_pool.SQLITE_POOL_IDLE_TIMEOUT_SECONDS)
    yield
    sqlite_pool.retire_idle_connections(now=sqlite_pool._now() + sqlite_pool.SQLITE_POOL_IDLE_TIMEOUT_SECONDS)


def _lease(path):
    return scoped_connection(path, False, lambda: sqlite3.connect(path, factory=sqlite_connection_factory()))


def _ledger(call_id):
    ledger = ModelCallLedger()
    ledger.started(ModelCallStartedParams(call_id=call_id, backend="controlled", model="fixture", input_tokens=1,
                                          output_tokens_estimate=1, run_id="s3r-run", metadata={"attempt_id": "s3r"}))
    return ledger


def test_wall_guarded_model_call_releases_the_callers_idle_connections(tmp_path, monkeypatch):
    observed = []
    request = SimpleNamespace(agent=SimpleNamespace(config=AgentConfig(), backend=SimpleNamespace()), prompt="fixture")
    state = SimpleNamespace(ledger=_ledger("s3r-guard"), call_id="s3r-guard",
                            liveness=SimpleNamespace(abandon=lambda: None))
    monkeypatch.setattr(generation, "_effective_model_request_timeout_seconds", lambda *_args, **_kwargs: 5.0)
    with sqlite_connection_scope(True):
        with _lease(tmp_path / "idle.db") as conn:
            conn.execute("SELECT 1").fetchone()
        scope = sqlite_scope._SQLITE_ACTIVE_SCOPE.get()
        with _lease(tmp_path / "busy.db") as busy:

            def backend(*_args):
                observed.append(sorted((entry.in_use, key[2].name) for key, entry in scope.entries.items()))
                return SimpleNamespace(text="ok")

            monkeypatch.setattr(generation, "_generate_backend_response", backend)
            result = generation._generate_through_wall_guard(request, state)
            assert busy.execute("SELECT 1").fetchone() == (1,)
    assert result.text == "ok"
    assert observed == [[(True, "busy.db")]]  # 闲置项已归还，在用项不动
