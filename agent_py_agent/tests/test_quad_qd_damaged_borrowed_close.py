"""Q-09：借出方判库已损坏、退役停放连接时，本进程其它线程借出中的同库连接（恢复意图还没写下）关闭也不做 checkpoint。"""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from agent_py_agent.agent.io.sqlite_scope import connect_projection_sqlite, scoped_connection
from agent_py_agent.agent.runtime_db import recovery_guard
from agent_py_agent.agent.runtime_db.recovery_guard import (
    close_runtime_connection,
    guarded_runtime_connect,
    retire_parked_runtime_connections,
)
from agent_py_agent.tests.test_s8_review_projection_recovery import (
    _parked_count,
    _wal_projection,
    needs_setconfig,
)

# 等工作线程借到连接、或归还完的上限（秒）；正常几十毫秒内完成。
WAIT_SECONDS = 20.0


# 函数用途: 在工作线程里借一条同库连接，主线程退役（标损坏）之后再由工作线程按指定路线归还或关闭。
def _borrow_then_return_after_damage(db: Path, route: str) -> None:
    borrowed, retired, errors = threading.Event(), threading.Event(), []

    # 函数用途: 借出连接、读一行、等主线程标损坏后归还或关闭。
    def borrower() -> None:
        try:
            if route == "close":
                conn = guarded_runtime_connect(db, lambda: sqlite3.connect(db))
                assert conn.execute("SELECT id FROM rows").fetchall() == [("known",)]
                borrowed.set()
                retired.wait(WAIT_SECONDS)
                close_runtime_connection(conn)
            else:
                with scoped_connection(db, False, lambda: connect_projection_sqlite(db, reusable=True),
                                       shared=("q-09", "borrowed")) as conn:
                    assert conn.execute("SELECT id FROM rows").fetchall() == [("known",)]
                    borrowed.set()
                    retired.wait(WAIT_SECONDS)
        except BaseException as error:
            errors.append(error)
            borrowed.set()

    worker = threading.Thread(target=borrower)
    worker.start()
    assert borrowed.wait(WAIT_SECONDS) and not errors, errors
    retire_parked_runtime_connections(recovery_guard._path(db), damaged=True)
    retired.set()
    worker.join(WAIT_SECONDS)
    assert not worker.is_alive() and not errors, errors


# 函数用途: 直接关闭与归还（代次已换、归还即关闭）两条路线：该库最后一条连接关闭都不 checkpoint，WAL 与主文件原样留给恢复。
@needs_setconfig
@pytest.mark.parametrize("route", ["close", "park"])
def test_borrowed_connection_closed_after_damage_skips_the_checkpoint(tmp_path, route):
    db = _wal_projection(tmp_path)
    before, wal = db.read_bytes(), Path(f"{db}-wal").read_bytes()
    _borrow_then_return_after_damage(db, route)
    assert _parked_count(db) == 0
    assert db.read_bytes() == before
    assert Path(f"{db}-wal").read_bytes() == wal
