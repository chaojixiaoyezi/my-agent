"""S4-1b：本地成本账本的写者常驻复用，进程关停时写完已排队的记录即退出。

S3 macOS 门（60 会话、3.14t）里，写者每写完一批、队列一空就退出，下一条记录再新建，约每秒 2 个线程。

锁定：
- 间隔到达的记录复用同一个写者线程。
- 空闲超过 _WRITER_IDLE_SECONDS 的写者退出；之后的新记录照常起新写者并落盘。
- 关停信号（解释器关停时、等待非守护线程之前触发）让常驻写者写完已排队的记录后立即退出。
- 真实进程退出不被常驻写者拖住，退出前排队的记录已落盘。
"""
from __future__ import annotations

import subprocess
import sys
import threading
import time
from datetime import date

import pytest

from agent_py_agent.agent.common.home_paths import home_paths
from agent_py_agent.agent.io.readonly_sqlite import readonly_sqlite_connection
from agent_py_agent.agent.llm_scale import cost_ledger
from agent_py_agent.agent.llm_scale.cost_ledger import CostLedger
from agent_py_agent.agent.user_space.owner_resolver import (
    home_paths_with_owner,
    owner_identity_from_owner_id,
    resolve_owner_home,
)


def _count_writer_starts(monkeypatch):
    started = []
    original = threading.Thread.start

    def counting(self):
        if self.name == "local-cost-ledger":
            started.append(self)
        return original(self)

    monkeypatch.setattr(threading.Thread, "start", counting)
    return started


def _wait(predicate, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


# (b1) 每条记录之间都等上一批写完，30 条记录只用一个写者线程。
def test_spaced_records_reuse_one_writer(tmp_path, monkeypatch):
    started = _count_writer_starts(monkeypatch)
    ledger = CostLedger(database=tmp_path / "cost.sqlite3")
    for _ in range(30):
        ledger.record(0.5, tenant="owner-a")
        assert ledger.flush(timeout=5)
    assert len(started) == 1
    assert ledger.total_cost() == 15.0
    assert ledger.coverage()["process_persistence_errors"] == 0


# (b2) 空闲超时的写者退出；之后的记录起新写者并落盘。
def test_idle_writer_retires_and_a_new_record_restarts_it(tmp_path, monkeypatch):
    monkeypatch.setattr(cost_ledger, "_WRITER_IDLE_SECONDS", 0.2)
    started = _count_writer_starts(monkeypatch)
    ledger = CostLedger(database=tmp_path / "cost.sqlite3")
    ledger.record(1.0, tenant="owner-a")
    assert ledger.flush(timeout=5)
    assert _wait(lambda: ledger._writer is None)
    assert _wait(lambda: not started[0].is_alive())
    ledger.record(2.0, tenant="owner-a")
    assert ledger.flush(timeout=5)
    assert len(started) == 2 and ledger.total_cost() == 3.0


# (b3) 关停信号：空等的常驻写者立即退出；信号之后到达的记录仍由新写者写完再退出。
def test_stop_signal_releases_resident_writers(tmp_path, monkeypatch):
    monkeypatch.setattr(cost_ledger, "_WRITERS_STOP", threading.Event())
    started = _count_writer_starts(monkeypatch)
    ledger = CostLedger(database=tmp_path / "cost.sqlite3")
    ledger.record(1.0, tenant="owner-a")
    assert ledger.flush(timeout=5)
    assert started[0].is_alive()  # 常驻空等
    cost_ledger._stop_writers_at_exit()
    started[0].join(2)
    assert not started[0].is_alive() and ledger._writer is None
    ledger.record(2.0, tenant="owner-a")
    assert len(started) == 2
    started[1].join(2)
    assert not started[1].is_alive()
    assert ledger.coverage()["pending_records"] == 0 and ledger.total_cost() == 3.0


# (b4) 真实进程：记一条后直接正常退出，不被常驻写者拖住；退出前排队的记录已落盘。
def test_process_exit_is_not_held_by_the_resident_writer(tmp_path):
    database = tmp_path / "cost.sqlite3"
    options = ["-X", "gil=0"] if hasattr(sys, "_is_gil_enabled") and not sys._is_gil_enabled() else []
    record = ("import sys; from pathlib import Path; from agent_py_agent.agent.llm_scale.cost_ledger import CostLedger;"
              "CostLedger(database=Path(sys.argv[1])).record(1.25, tenant='owner-a')")
    started = time.monotonic()
    subprocess.run([sys.executable, *options, "-c", record, str(database)], check=True, timeout=60)
    assert time.monotonic() - started < cost_ledger._WRITER_IDLE_SECONDS / 2
    read = ("import sys; from pathlib import Path; from agent_py_agent.agent.llm_scale.cost_ledger import CostLedger;"
            "print(CostLedger(database=Path(sys.argv[1])).total_cost())")
    output = subprocess.check_output([sys.executable, *options, "-c", read, str(database)], text=True, timeout=60)
    assert float(output.strip()) == 1.25


def _record_and_exit(metrics_dir, tenant):
    # 在父进程解析 owner，让冷子进程不因导入整套运行时而提前加载 SQLite 的依赖。
    record = """
import atexit
import sys
from pathlib import Path
from agent_py_agent.agent.llm_scale import cost_ledger

ledger = cost_ledger.local_cost_ledger(Path(sys.argv[1]))
def report():
    result = ledger.coverage()
    print(result["pending_records"], result["process_persistence_errors"], result["last_persistence_error_code"])

atexit.register(report)
# 避免靠 15ms 内恰好退出碰运气；最后一批只能由真实关停唤醒，不显式 flush。
cost_ledger._BATCH_DELAY_SECONDS = 60
ledger.record(2.25, tenant=sys.argv[2])
"""
    options = ["-X", "gil=0"] if hasattr(sys, "_is_gil_enabled") and not sys._is_gil_enabled() else []
    return subprocess.check_output([sys.executable, *options, "-c", record, str(metrics_dir), tenant],
                                   text=True, timeout=15).strip()


@pytest.mark.parametrize("owner_id", ["local/main", "providers/feishu/users/ou_fixture"])
def test_cold_exit_persists_owner_day_and_total_once(tmp_path, owner_id):
    owner = resolve_owner_home(tmp_path, owner_identity_from_owner_id(owner_id))
    paths = home_paths_with_owner(home_paths(tmp_path), owner)
    paths.owner_home_dir.mkdir(parents=True)
    assert _record_and_exit(paths.system_metrics_dir, paths.owner_id) == "0 0 None"
    with readonly_sqlite_connection(paths.system_metrics_dir / "local-model-cost.sqlite3") as connection:
        rows = connection.execute("SELECT tenant, day, usd FROM cost_totals ORDER BY tenant, day").fetchall()
    assert len(rows) == 3
    day = date.fromisoformat(rows[2][1])
    assert rows == [("", "", 2.25), (owner_id, "", 2.25), (owner_id, day.isoformat(), 2.25)]


def test_cold_exit_still_rejects_invalid_sidefile(tmp_path):
    database = tmp_path / "local-model-cost.sqlite3"
    database.with_name(database.name + "-wal").mkdir()
    assert _record_and_exit(tmp_path, "local/main") == "0 1 ValueError"
    assert not database.exists()
