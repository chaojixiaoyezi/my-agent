"""补投影、对账的线程确认一条记录时：别人正好在写库就等轮到自己，但不越过这一轮的期限。

2026-12-24 压测：遇忙立刻放弃，同一条确认一轮轮重读重做，几十次才写成。
"""
import sqlite3
import threading
import time
from contextlib import closing

import pytest

from agent_py_agent.agent.gateway_parts import io
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.agent.user_space import kept_files


@pytest.fixture
def receipt(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    kept_files.enable_gateway_on_startup(paths.root)
    path = paths.root / "input_receipts" / "pending.json"
    io.write_json_file_atomic(path, {"request_id": path.stem, "state": "queued"})
    yield path
    kept_files.close_connections(paths.root)


@pytest.fixture
def busy(receipt):
    """另一个进程占着写权，直到测试放手。"""
    held, free = threading.Event(), threading.Event()

    def writer():
        with closing(sqlite3.connect(kept_files.db_path_for_root(receipt.parent.parent))) as other:
            other.execute("BEGIN IMMEDIATE")
            held.set()
            free.wait(20)
            other.rollback()

    thread = threading.Thread(target=writer)
    thread.start()
    assert held.wait(10)
    yield free
    free.set()
    thread.join(10)


def _pending(index, receipt):
    return index.versions("receipt", [receipt.stem])


def test_a_lane_that_does_not_wait_for_record_locks_still_waits_its_turn_to_write(receipt, busy):
    index, version = RecoveryPendingIndex(receipt.parent.parent, blocking=False), kept_files.stat_file(receipt).revision
    threading.Timer(0.2, busy.set).start()
    assert index.acknowledge("receipt", receipt.stem, version, "seen")
    assert _pending(index, receipt) == ((receipt.stem, version, 0),)


def test_the_round_ends_on_time_and_leaves_the_record_for_the_next_one(receipt, busy):
    version = kept_files.stat_file(receipt).revision
    began = time.monotonic()
    index = RecoveryPendingIndex(receipt.parent.parent, blocking=False, deadline=began + 0.2)
    with pytest.raises(BlockingIOError):
        index.acknowledge("receipt", receipt.stem, version, "seen")
    assert time.monotonic() - began < 5
    with pytest.raises(BlockingIOError):
        index.quarantine("receipt", receipt.stem, version, "seen")
    busy.set()
    assert _pending(RecoveryPendingIndex(receipt.parent.parent), receipt) == ((receipt.stem, version, 1),)
