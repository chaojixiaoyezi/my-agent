"""B2 wave 2 rtdb：旧 auto_vacuum=0 的 runtime.db 在空闲窗口重建为 INCREMENTAL（VACUUM INTO + 围栏换名）。

锁定：
- 只在空闲窗口重建（通道无待办、无前台）；做不了时通道游标留下可见事实，通道不因此保持未完成。
- 复制期间有前台写入即放弃换名；磁盘余量不足、行号摘要不符、别的进程开着库都拒绝，且不留下恢复意图。
- 换名后归档覆盖连续、不重封已封存的行；重建后的库照常按片回收空闲页。
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.runtime_db import history_retention as retention
from agent_py_agent.agent.runtime_db import legacy_rebuild
from agent_py_agent.agent.runtime_db.recovery_guard import (
    RuntimeDatabaseDeferred,
    request_runtime_db_recovery,
    runtime_db_recovery_pending,
)
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.runtime_archive import (
    advance_runtime_archive_slice,
    reclaim_runtime_pages_slice,
    runtime_archive_generation,
    runtime_archive_sealed_coverage,
)
from agent_py_agent.agent.user_space import storage_lanes, storage_migration
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget, StorageLaneRequest

NOW = 400 * 86400


def _legacy_home(tmp_path, *, rows=240, body=6000):
    """NONE 模式的 runtime.db：一条终态链下 rows 条大结果操作，删掉约七成后空闲页过触发阈值。"""
    home = home_paths(tmp_path / "isolated")
    home.owner_home_dir.mkdir(parents=True)
    # 不开任务树窗口：通道一拍内各步完成，空闲窗口只取决于前台与恢复标记。
    policy = replace(MemoryRetentionPolicy(), completed_task_days=0)
    home.owner_retention_json.write_text(json.dumps(policy.to_dict()), encoding="utf-8")
    repo = RuntimeRepository(home.owner_home_dir / "runtime.db")
    conn = sqlite3.connect(repo.db_path)
    conn.execute("INSERT INTO tasks(task_id,owner_id,created_at,updated_at) VALUES('t','local/main',1,1)")
    conn.execute("INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at) VALUES('tr','t','done',1,1)")
    conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,run_id,status,created_at,updated_at) "
                 "VALUES('r','tr','r','done',1,1)")
    for index in range(rows):
        conn.execute("INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
                     "tool_operation_generation,operation_type,status,settled_at,outcome_json,created_at,updated_at) "
                     "VALUES(?,?,?,1,?,'write_file','SUCCEEDED',?,?,?,?)",
                     (f"op-{index:05d}", "r", "r-a1", index + 1, NOW - 10, json.dumps({"out": "x" * body}),
                      NOW - 10, NOW - 10))
    conn.commit()
    conn.execute("PRAGMA auto_vacuum=NONE")
    conn.execute("VACUUM")
    conn.execute("DELETE FROM tool_operations WHERE rowid % 10 < 7 AND rowid < (SELECT max(rowid) FROM tool_operations)")
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
    assert conn.execute("PRAGMA freelist_count").fetchone()[0] * 4 >= conn.execute("PRAGMA page_count").fetchone()[0]
    conn.close()
    return home, repo.db_path


def _rows(db):
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT rowid,operation_id,outcome_json FROM tool_operations ORDER BY rowid").fetchall()
    finally:
        conn.close()


def _pragma(db, name):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(f"PRAGMA {name}").fetchone()[0]
    finally:
        conn.close()


def _leftovers(db):
    return sorted(name for name in os.listdir(db.parent) if ".compact-" in name)


def _manifest(home, db, *, pending=()):
    """主控清单的最小形状：runtime 域按当前物理代覆盖到表尾。"""
    conn = sqlite3.connect(db)
    highwater = conn.execute("SELECT max(rowid) FROM tool_operations").fetchone()[0]
    conn.close()
    path = home.owner_home_dir / "data" / "storage-migration" / "manifest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    domain = {"state": "verified", "source_generation": runtime_archive_generation(home.owner_home_dir),
              "snapshot_end": highwater, "source_highwater": highwater, "sealed_segments": [],
              "domain_state": {"pending_rowids": list(pending)}}
    path.write_text(json.dumps({"schema": "storage_migration.v1", "domains": {"runtime": domain}}), encoding="utf-8")
    return path, highwater


def test_idle_rebuild_converts_to_incremental_and_keeps_every_row(tmp_path):
    _, db = _legacy_home(tmp_path)
    before_rows, before_size = _rows(db), db.stat().st_size

    facts = legacy_rebuild.rebuild_legacy_runtime_db(db, now=NOW)

    assert facts["reason"] == "converted", facts
    assert facts["mode"] == 2 and facts["freelist"] == 0 and facts["bytes_before"] == before_size
    assert _pragma(db, "auto_vacuum") == 2 and _pragma(db, "journal_mode") == "wal"
    assert _rows(db) == before_rows
    assert db.stat().st_size < before_size
    assert _leftovers(db) == []


def test_lane_rebuilds_only_in_an_idle_window_and_records_why_not(tmp_path, monkeypatch):
    from agent_py_agent.agent.local_storage import maintenance

    home, db = _legacy_home(tmp_path)
    # 小库也走“超过原地转换上限”的分支：原地 VACUUM 被拒，只能空闲窗口重建。
    monkeypatch.setattr(maintenance, "LOCAL_STORE_VACUUM_CONVERT_MAX_BYTES", 1024)
    # 时间片不设限：繁忙机器上逻辑批次本身的耗时不提前耗尽 25ms 片、让页回收片（重建入口）这一拍不进来。
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_MS", 600_000)

    def call(cursor):
        request = StorageLaneRequest("runtime_history", home, NOW, cursor, StorageLaneBudget(None, None, None),
                                     False, False, None, None)
        return retention.maintain_runtime_history_lane(request)

    storage_migration.note_foreground_start()
    try:
        busy = call({})
    finally:
        storage_migration.note_foreground_end()
    facts = busy["cursor"]["legacy_rebuild"]
    assert facts["reason"] == "foreground_active" and facts["mode"] == 0
    assert {"bytes", "page_count", "freelist", "last_attempt_at"} <= facts.keys()
    # 是事实不是待办：通道照常报完成，不让 owner 维护一直续作。
    assert busy["complete"] and _pragma(db, "auto_vacuum") == 0

    idle = call(busy["cursor"])
    assert idle["cursor"]["legacy_rebuild"]["reason"] == "converted", idle
    assert idle["complete"] and idle.get("freed_bytes", 0) > 0
    assert _pragma(db, "auto_vacuum") == 2
    # 换成增量库之后不再评估；记录随游标保留下来。
    again = call(idle["cursor"])
    assert again["cursor"]["legacy_rebuild"]["reason"] == "converted" and again["complete"]


def test_foreground_write_during_the_copy_aborts_the_swap(tmp_path, monkeypatch):
    _, db = _legacy_home(tmp_path)
    verify = legacy_rebuild._verify_copy

    def write_then_verify(copy, expected, generation):
        conn = sqlite3.connect(db, timeout=5)
        conn.execute("INSERT INTO metadata(key,value) VALUES('foreground_write','1')")
        conn.commit()
        conn.close()
        return verify(copy, expected, generation)

    monkeypatch.setattr(legacy_rebuild, "_verify_copy", write_then_verify)
    facts = legacy_rebuild.rebuild_legacy_runtime_db(db, now=NOW)

    assert facts["reason"] == "source_changed" and facts["mode"] == 0
    assert _pragma(db, "auto_vacuum") == 0 and _leftovers(db) == []
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT value FROM metadata WHERE key='foreground_write'").fetchone() == ("1",)
    conn.close()


def test_insufficient_disk_or_rowid_mismatch_refuses_without_a_copy(tmp_path, monkeypatch):
    _, db = _legacy_home(tmp_path)
    usage = legacy_rebuild.shutil.disk_usage
    monkeypatch.setattr(legacy_rebuild.shutil, "disk_usage",
                        lambda path: usage(path)._replace(free=1024))
    assert legacy_rebuild.rebuild_legacy_runtime_db(db, now=NOW)["reason"] == "insufficient_disk"
    assert _leftovers(db) == [] and _pragma(db, "auto_vacuum") == 0
    monkeypatch.setattr(legacy_rebuild.shutil, "disk_usage", usage)

    digest = legacy_rebuild._rowid_digest
    calls = []

    def shifted(conn):
        calls.append(1)
        count, value = digest(conn)
        return (count, value + 1) if len(calls) > 1 else (count, value)

    monkeypatch.setattr(legacy_rebuild, "_rowid_digest", shifted)
    assert legacy_rebuild.rebuild_legacy_runtime_db(db, now=NOW)["reason"] == "rowid_mismatch"
    assert _leftovers(db) == [] and _pragma(db, "auto_vacuum") == 0


def test_generation_continuity_keeps_coverage_and_never_reseals(tmp_path):
    home, db = _legacy_home(tmp_path)
    manifest, highwater = _manifest(home, db)
    old_generation = runtime_archive_generation(home.owner_home_dir)
    assert runtime_archive_sealed_coverage(home.owner_home_dir) == (highwater, frozenset())

    assert legacy_rebuild.rebuild_legacy_runtime_db(db, now=NOW)["reason"] == "converted"
    new_generation = runtime_archive_generation(home.owner_home_dir)
    assert new_generation != old_generation
    # 换名之后、主控还没再走一片之前，删除门的覆盖不归零。
    assert runtime_archive_sealed_coverage(home.owner_home_dir) == (highwater, frozenset())

    state = json.loads(manifest.read_text())["domains"]["runtime"]
    step = advance_runtime_archive_slice(home.owner_home_dir, state=state, max_rows=128, max_bytes=8 << 20,
                                         deadline=time.monotonic() + 30, should_yield=lambda: False)
    assert step["error"] is None
    assert (step["source_generation"], step["source_highwater"], step["rows"], step["new_segments"]) == (
        new_generation, highwater, 0, [])
    # 主控按回执重记代次之后照常连续；记录不会再把别的代接上。
    data = json.loads(manifest.read_text())
    data["domains"]["runtime"].update(source_generation=step["source_generation"],
                                      source_highwater=step["source_highwater"], snapshot_end=step["snapshot_end"])
    manifest.write_text(json.dumps(data), encoding="utf-8")
    assert runtime_archive_sealed_coverage(home.owner_home_dir) == (highwater, frozenset())

    # 不经核验的换库（例如抢救发布）仍是新代：覆盖归零，删除门关闭。
    other = db.with_name("other.db")
    conn = sqlite3.connect(db)
    conn.execute("VACUUM INTO ?", (str(other),))
    conn.close()
    os.replace(other, db)
    assert runtime_archive_sealed_coverage(home.owner_home_dir) == (0, frozenset())


def _hold_in_another_process(db):
    """另一个进程经托管入口开着 runtime.db（持代次锁 SH 与 SQLite 连接），直到 _release。"""
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import sys, time\n"
         "from agent_py_agent.agent.runtime_db.repository import RuntimeRepository\n"
         "repo = RuntimeRepository(sys.argv[1], existing_only=True)\n"
         "with repo._runtime_connection() as conn:\n"
         "    conn.execute('SELECT count(*) FROM tool_operations').fetchone()\n"
         "    print('held', flush=True)\n"
         "    sys.stdin.readline()\n",
         str(db)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
    assert holder.stdout.readline().strip() == "held"
    return holder


def _release(holder):
    holder.communicate("\n", timeout=30)
    assert holder.returncode == 0


def test_fence_refuses_while_another_process_holds_the_database_and_leaves_no_intent(tmp_path):
    _, db = _legacy_home(tmp_path)
    holder = _hold_in_another_process(db)
    try:
        facts = legacy_rebuild.rebuild_legacy_runtime_db(db, now=NOW)
        assert facts["reason"] == "busy", facts
        assert _pragma(db, "auto_vacuum") == 0 and _leftovers(db) == []
        # 拿不到 EX 不留下恢复意图：其余连接照常打开。
        assert not runtime_db_recovery_pending(db)
    finally:
        _release(holder)
    assert legacy_rebuild.rebuild_legacy_runtime_db(db, now=NOW)["reason"] == "converted"


def test_receipt_carries_the_cursor_record_on_every_return_path(tmp_path, monkeypatch):
    from agent_py_agent.agent.local_storage import maintenance

    home, db = _legacy_home(tmp_path)
    monkeypatch.setattr(maintenance, "LOCAL_STORE_VACUUM_CONVERT_MAX_BYTES", 1024)
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_MS", 600_000)

    def call(cursor, *, items=None, legal_hold=False):
        request = StorageLaneRequest("runtime_history", home, NOW, cursor, StorageLaneBudget(items, None, None),
                                     legal_hold, False, None, None)
        receipt = retention.maintain_runtime_history_lane(request)
        # owner 维护发布的是回执顶层这一份：每条返回路径上都等于游标里的记录。
        assert receipt["legacy_rebuild"] == receipt["cursor"]["legacy_rebuild"], receipt
        return receipt

    # 有待办的一拍（每批一行，追赶轮数用完删除合同仍没走完）：记下 lane_pending，通道报未完成。
    pending = call({}, items=1)
    assert not pending["complete"] and pending["legacy_rebuild"]["reason"] == "lane_pending", pending
    assert {"mode", "bytes", "page_count", "freelist", "last_attempt_at"} <= pending["legacy_rebuild"].keys()
    # 沿用的一拍：整体 hold 在打开库之前就返回，记录原样带回。
    held = call(pending["cursor"], legal_hold=True)
    assert held["legacy_rebuild"] == pending["legacy_rebuild"]
    # 空闲但库被别的进程开着的一拍：重建在围栏处按忙拒绝；是事实不是待办，通道报完成。
    holder = _hold_in_another_process(db)
    try:
        busy = call(pending["cursor"])
    finally:
        _release(holder)
    assert busy["complete"] and busy["legacy_rebuild"]["reason"] == "busy", busy
    assert _pragma(db, "auto_vacuum") == 0 and _leftovers(db) == []
    converted = call(busy["cursor"])
    assert converted["legacy_rebuild"]["reason"] == "converted" and _pragma(db, "auto_vacuum") == 2
    # 换成增量库之后页回收片不再评估：记录随游标沿用，顶层照抄。
    assert call(converted["cursor"])["legacy_rebuild"] == converted["legacy_rebuild"]


# 到达时刻：复制后校验副本时（换名前第一次复核拦下），或已过第一次复核、进围栏之前（围栏内换名前的复核拦下）。
@pytest.mark.parametrize("stage", ["_verify_copy", "runtime_archive_generation_of"])
@pytest.mark.parametrize("arrival", ["recovery_intent", "salvage_request", "foreground", None])
def test_conditions_arriving_during_the_copy_keep_the_original_generation(tmp_path, monkeypatch, arrival, stage):
    from agent_py_agent.agent.local_storage import maintenance
    from agent_py_agent.agent.runtime_db.schema import SALVAGE_REQUEST_SUFFIX

    home, db = _legacy_home(tmp_path)
    monkeypatch.setattr(maintenance, "LOCAL_STORE_VACUUM_CONVERT_MAX_BYTES", 1024)
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_MS", 600_000)
    inode, original, started = os.stat(db).st_ino, getattr(legacy_rebuild, stage), []

    def arrive_during_the_copy(*args):
        # 复制前判定是空闲的；复制完成、换名之前，恢复意图、抢救请求或前台准入到达。
        if arrival == "recovery_intent":
            request_runtime_db_recovery(db, reason="sqlite_structural_error")
        elif arrival == "salvage_request":
            Path(f"{db}{SALVAGE_REQUEST_SUFFIX}").write_text("{}", encoding="utf-8")
        elif arrival == "foreground":
            storage_migration.note_foreground_start()
            started.append(True)
        return original(*args)

    monkeypatch.setattr(legacy_rebuild, stage, arrive_during_the_copy)
    rebuild, left = legacy_rebuild.rebuild_legacy_runtime_db, {}

    def rebuild_and_look(*args, **options):
        facts = rebuild(*args, **options)
        # 车道随后还要用这个库，下一次打开就会处理待办；这里看的是重建让路的那一刻。
        left.update(intent=runtime_db_recovery_pending(db), salvage=os.path.lexists(f"{db}{SALVAGE_REQUEST_SUFFIX}"))
        return facts

    monkeypatch.setattr(legacy_rebuild, "rebuild_legacy_runtime_db", rebuild_and_look)
    request = StorageLaneRequest("runtime_history", home, NOW, {}, StorageLaneBudget(None, None, None),
                                 False, False, None, None)
    try:
        receipt = retention.maintain_runtime_history_lane(request)
    finally:
        if started:
            storage_migration.note_foreground_end()
    facts = receipt["legacy_rebuild"]
    if arrival is None:
        assert facts["reason"] == "converted" and _pragma(db, "auto_vacuum") == 2
        assert os.stat(db).st_ino != inode
        return
    assert facts["reason"] == ("foreground_active" if arrival == "foreground" else "recovery_pending"), facts
    assert "copy_ms" in facts
    # 原代次与它的待办原样保留（同一个 inode、仍是 NONE、意图或请求仍在原路径上）；未发布的副本已删除。
    assert os.stat(db).st_ino == inode and _pragma(db, "auto_vacuum") == 0 and _leftovers(db) == []
    assert not (db.parent / "runtime.db.archive-continuity.json").exists()
    assert left == {"intent": arrival == "recovery_intent", "salvage": arrival == "salvage_request"}


def test_salvage_request_or_recovery_intent_blocks_the_lane_rebuild(tmp_path, monkeypatch):
    from agent_py_agent.agent.local_storage import maintenance
    from agent_py_agent.agent.runtime_db.schema import SALVAGE_REQUEST_SUFFIX

    home, db = _legacy_home(tmp_path)
    monkeypatch.setattr(maintenance, "LOCAL_STORE_VACUUM_CONVERT_MAX_BYTES", 1024)
    marker = Path(f"{db}{SALVAGE_REQUEST_SUFFIX}")
    marker.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_MS", 600_000)
    request = StorageLaneRequest("runtime_history", home, NOW, {}, StorageLaneBudget(None, None, None),
                                 False, False, None, None)
    receipt = retention.maintain_runtime_history_lane(request)
    assert receipt["cursor"]["legacy_rebuild"]["reason"] == "recovery_pending"
    assert _pragma(db, "auto_vacuum") == 0 and _leftovers(db) == []


def test_reclaim_slice_releases_pages_only_after_conversion(tmp_path):
    home, db = _legacy_home(tmp_path)
    legacy = reclaim_runtime_pages_slice(home.owner_home_dir)
    assert not legacy.get("pages_released")
    assert legacy_rebuild.rebuild_legacy_runtime_db(db, now=NOW)["reason"] == "converted"
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM tool_operations WHERE rowid % 2 = 0 AND rowid < (SELECT max(rowid) FROM tool_operations)")
    conn.commit()
    free = conn.execute("PRAGMA freelist_count").fetchone()[0]
    conn.close()
    assert free > 0
    facts = reclaim_runtime_pages_slice(home.owner_home_dir)
    assert facts["pages_released"] > 0, facts
    assert _pragma(db, "freelist_count") < free


def test_a_publisher_holding_the_intent_lock_makes_the_swap_answer_busy(tmp_path):
    from agent_py_agent.agent.common import json_io
    from agent_py_agent.agent.runtime_db.recovery_guard import _intent_path

    _, db = _legacy_home(tmp_path)
    inode, held, release, errors = os.stat(db).st_ino, threading.Event(), threading.Event(), []

    def publisher():
        # 签发方正在落盘恢复意图：持着意图自己的锁，直到测试放行（事件闸门，不靠睡眠）。
        try:
            with json_io.locked_json_path(_intent_path(db), blocking=False):
                held.set()
                release.wait(30)
        except Exception as error:  # noqa: BLE001 — 带回主线程断言
            errors.append(error)
            held.set()

    thread = threading.Thread(target=publisher)
    thread.start()
    try:
        assert held.wait(30) and not errors, errors
        facts = legacy_rebuild.rebuild_legacy_runtime_db(db, now=NOW)
    finally:
        release.set()
        thread.join(30)
    # 意图锁被占即按忙让路：原代次与原 inode 原样保留，未发布的副本与连续性记录都已删除。
    assert facts["reason"] == "busy", facts
    assert os.stat(db).st_ino == inode and _pragma(db, "auto_vacuum") == 0 and _leftovers(db) == []
    assert not (db.parent / "runtime.db.archive-continuity.json").exists()
    assert legacy_rebuild.rebuild_legacy_runtime_db(db, now=NOW)["reason"] == "converted"


def test_an_intent_published_after_the_last_check_is_refused_until_the_rename(tmp_path, monkeypatch):
    _, db = _legacy_home(tmp_path)
    rename, outcome, pending_at_rename = os.replace, [], []

    def publish():
        try:
            request_runtime_db_recovery(db, reason="sqlite_structural_error")
            outcome.append("published")
        except RuntimeDatabaseDeferred as error:
            outcome.append(error)

    def publish_then_rename(src, dst, *args, **kwargs):
        if str(dst) == str(db) and not outcome:
            # 最后一次复核之后、换名之前：另一个线程签发恢复意图（只走意图自己的锁），等它返回再换名。
            thread = threading.Thread(target=publish)
            thread.start()
            thread.join(30)
            pending_at_rename.append(runtime_db_recovery_pending(db))
        return rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", publish_then_rename)
    facts = legacy_rebuild.rebuild_legacy_runtime_db(db, now=NOW)
    monkeypatch.setattr(os, "replace", rename)
    # 换名区间里的签发被拒为可重试的忙，不会落在随即被换掉的旧库上；换名照常完成。
    assert facts["reason"] == "converted" and pending_at_rename == [False], (facts, outcome)
    assert len(outcome) == 1 and isinstance(outcome[0], RuntimeDatabaseDeferred), outcome
    assert outcome[0].reason == "recovery_intent_busy" and outcome[0].retryable
    # 重试落在换名之后：意图作用于恢复会检查的新库。
    request_runtime_db_recovery(db, reason="sqlite_structural_error")
    assert runtime_db_recovery_pending(db) and _pragma(db, "auto_vacuum") == 2
