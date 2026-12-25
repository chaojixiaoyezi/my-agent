"""所有人的消息、投递、收尾都写同一个网关库：人多的时候要轮着来，谁都不能一直排不上，更不能等满时限就失败。

2026-12-24 压测：五十个新用户同时进来，六个人的第一句话因为 database is locked 直接失败；那几秒里写锁其实只占了三分之一。
"""
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.runtime_db.recovery_guard import begin_immediate
from agent_py_agent.agent.user_space import kept_files

_HELD_SECONDS = 0.001
_SOURCE_ROOT = Path(kept_files.__file__).resolve().parents[3]


@pytest.fixture
def gateway(tmp_path):
    root = tmp_path / "gateway"
    root.mkdir(mode=0o700)
    kept_files.enable_gateway_on_startup(root)
    yield root
    kept_files.close_connections(root, scope="gateway")


def _write_once(root, name, **options):
    with kept_files.transaction(root, scope="gateway", durable=False, **options) as conn:
        conn.execute("INSERT OR REPLACE INTO kept_families(family, enabled, changes) VALUES (?, 1, 0)", (name,))
        time.sleep(_HELD_SECONDS)


def test_writers_of_one_process_go_in_the_order_they_came(gateway):
    order, start = [], threading.Barrier(12)

    def write_often(name):
        start.wait(10)
        for _ in range(30):
            with kept_files.transaction(gateway, scope="gateway", durable=False):
                order.append(name)
                time.sleep(_HELD_SECONDS)

    writers = [threading.Thread(target=write_often, args=(f"writer-{number}",)) for number in range(12)]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join(60)

    assert len(order) == 12 * 30
    for name in set(order):
        turns = [place for place, who in enumerate(order) if who == name]
        between = max(later - earlier for earlier, later in zip(turns, turns[1:], strict=False))
        # 十二个人轮流，隔十一个人就又轮到；原来刚写完的马上又抢到，有人要等别人写上百笔
        assert between <= 36, f"{name} had to let {between} others go first"


def test_a_second_process_gets_its_turn_while_this_one_never_stops_writing(gateway):
    # 飞书是另一个进程，写的是同一个库
    script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from agent_py_agent.agent.user_space import kept_files\n"
        "kept_files.declare_writable_process()\n"
        "root, longest = Path(sys.argv[1]), 0.0\n"
        "for number in range(40):\n"
        "    asked = time.monotonic()\n"
        "    with kept_files.transaction(root, scope='gateway', durable=False) as conn:\n"
        "        longest = max(longest, time.monotonic() - asked)\n"
        "        conn.execute(\"INSERT OR REPLACE INTO kept_families(family, enabled, changes) VALUES ('second', 1, ?)\", (number,))\n"
        "print(longest)\n"
    )
    done, written = threading.Event(), []

    def write_on(name):
        while not done.is_set():
            _write_once(gateway, name)
            written.append(name)

    writers = [threading.Thread(target=write_on, args=(f"writer-{number}",)) for number in range(6)]
    for writer in writers:
        writer.start()
    try:
        second = subprocess.run(
            [sys.executable, "-c", script, str(gateway)], capture_output=True, text=True, timeout=100, check=False,
            env={**os.environ, "PYTHONPATH": str(_SOURCE_ROOT)},
        )
    finally:
        done.set()
        for writer in writers:
            writer.join(60)

    assert second.returncode == 0, second.stderr[-1500:]
    # 写库的耐心是 30 秒，等满就失败。平时最多零点几秒；八组测试挤在四核上的机器量到过 7.4 秒，还是轮到了。
    assert float(second.stdout) < 15
    assert len(written) > 40


def test_what_is_done_after_the_commit_does_not_hold_up_the_next_writer(gateway):
    finished = []

    def let_somebody_else_write():
        other = threading.Thread(target=_write_once, args=(gateway, "somebody-else"))
        other.start()
        other.join(10)
        finished.append(not other.is_alive())

    with kept_files.transaction(gateway, scope="gateway"):
        kept_files.after_commit(gateway, let_somebody_else_write)

    assert finished == [True]


def test_whoever_cannot_wait_is_told_so_at_once(gateway):
    writing, stop = threading.Event(), threading.Event()

    def write_long():
        with kept_files.transaction(gateway, scope="gateway"):
            writing.set()
            stop.wait(30)

    holder = threading.Thread(target=write_long)
    holder.start()
    try:
        assert writing.wait(10)
        for limit in (0, 50):
            asked = time.monotonic()
            with pytest.raises(BlockingIOError):
                _write_once(gateway, "hurried", wait_ms=limit)
            assert time.monotonic() - asked < 5
    finally:
        stop.set()
        holder.join(10)
    _write_once(gateway, "hurried", wait_ms=0)


def test_the_connection_keeps_its_own_patience(tmp_path):
    path = tmp_path / "one.db"
    holder, waiter = (sqlite3.connect(path, isolation_level=None) for _ in range(2))
    try:
        holder.execute("CREATE TABLE facts(value)")
        waiter.execute("PRAGMA busy_timeout=120")
        holder.execute("BEGIN IMMEDIATE")
        asked = time.monotonic()
        with pytest.raises(sqlite3.OperationalError) as busy:
            begin_immediate(waiter)
        assert busy.value.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY
        assert 0.1 <= time.monotonic() - asked < 5
        holder.execute("COMMIT")
        begin_immediate(waiter)
        waiter.execute("ROLLBACK")
        assert waiter.execute("PRAGMA busy_timeout").fetchone()[0] == 120
    finally:
        holder.close()
        waiter.close()
