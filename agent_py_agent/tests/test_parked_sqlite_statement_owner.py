"""停放的连接换线程用：后来的线程不能卡住先前的线程，关闭就是立刻关闭。"""
from __future__ import annotations

import math
import os
import re
import threading
import time
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.io.sqlite_scope import (
    connect_projection_sqlite,
    ensure_private_sqlite_birth,
    scoped_connection,
    sqlite_connection_scope,
)
from agent_py_agent.agent.runtime_db.recovery_guard import retire_parked_runtime_connections
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository


@pytest.fixture(params=["runtime_db", "projection"])
def store(request, tmp_path):
    """给出（库路径，借一条停放连接的入口）：运行库与普通投影库是两个开启处。"""
    if request.param == "runtime_db":
        repo = RuntimeRepository(tmp_path / "runtime.db")
        return repo.db_path, lambda: repo._short_parked_runtime_connection("statement-owner-test")
    path = tmp_path / "projection.sqlite3"
    ensure_private_sqlite_birth(path)

    @contextmanager
    def borrow():
        with sqlite_connection_scope(enabled=False), scoped_connection(
            path, False, lambda: connect_projection_sqlite(path), shared="statement-owner-test",
        ) as conn:
            yield conn

    return path, borrow


def _descriptors(path):
    """本进程里还开着这个文件的描述符数。"""
    target, count = os.stat(path), 0
    for descriptor in range(1024):
        try:
            info = os.fstat(descriptor)
        except OSError:
            continue
        count += (info.st_dev, info.st_ino) == (target.st_dev, target.st_ino)
    return count


def _long_c_call():
    """返回一次约两秒的 C 调用：线程在里面算是正在运行，期间不处理别的线程交还的对象。每多一个字符，时间翻倍。"""
    started = time.thread_time()
    re.match(r"(a+)+$", "a" * 18 + "!")
    text = "a" * (18 + math.ceil(math.log2(2.0 / (time.thread_time() - started)))) + "!"
    return lambda: re.match(r"(a+)+$", text)


@contextmanager
def _first_user(borrow, statements):
    """一条先前的线程：用过停放连接后还在忙自己的事。给出它已把事做完的标记。"""
    busy, done, call = threading.Event(), threading.Event(), _long_c_call()

    def work():
        with borrow() as conn:
            for number in range(statements):
                conn.execute(f"SELECT {number} FROM sqlite_master").fetchall()
        busy.set()
        call()
        sum(len(str(number)) for number in range(20000))
        done.set()

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    assert busy.wait(60)
    try:
        yield done
    finally:
        worker.join(120)
    assert not worker.is_alive()


def test_close_closes_the_database_file_while_the_first_thread_is_busy(store):
    path, borrow = store
    with _first_user(borrow, 3):
        parked = _descriptors(path)
        retire_parked_runtime_connections(path)
        still_open = _descriptors(path)
    assert parked > 0  # 归还后停放着
    assert still_open == 0


def test_a_later_borrower_does_not_block_the_busy_first_thread(store):
    _path, borrow = store
    inside, release, errors = threading.Event(), threading.Event(), []

    def later():
        try:
            with borrow() as conn:
                for number in range(1000, 1010):  # 挤掉先前线程留在语句缓存里的语句
                    conn.execute(f"SELECT {number} FROM sqlite_master").fetchall()
                conn.create_function("busy", 0, lambda: inside.set() or int(release.wait(120)))
                conn.execute("SELECT busy()").fetchall()  # 这条连接正忙：等写锁、跑慢查询都是这样
        except BaseException as exc:
            errors.append(exc)
            inside.set()

    with _first_user(borrow, 130) as done:  # 比 sqlite3 默认的 128 条语句缓存多
        borrower = threading.Thread(target=later, daemon=True)
        borrower.start()
        assert inside.wait(60)
        free = done.wait(30)
        release.set()
        borrower.join(60)
    assert not errors
    assert free, "先前的线程被卡住，直到后来的线程用完连接"
