# LLM: B2 wave 2：旧版本建的 runtime.db 是 auto_vacuum=0（NONE），保留期删掉的行只进空闲页表、文件永不变小；超过
#   LOCAL_STORE_VACUUM_CONVERT_MAX_BYTES 的库也不能原地 VACUUM（整库写锁）。本模块在空闲窗口里做一次物理重建：从读快照
#   VACUUM INTO 同目录的 runtime.db.compact-<token>（不挡写者），副本带上 INCREMENTAL、完整性与行号核验，然后沿 salvage
#   发布同一道门（代次锁 EX + SQLite 连接排空）复核源库在复制期间没有提交，再原子换名。任何一步不满足都丢弃副本、记下原因。
# 模块用途: runtime.db 旧 NONE 库到 INCREMENTAL 的空闲窗口重建（VACUUM INTO + 围栏换名）及其可见事实。
from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from ..common import json_io
from ..io.sqlite_pool import open_budgeted_sqlite

# 重建副本的文件名前缀（runtime.db.compact-<token>）；只有本模块按这个精确形状创建和清理。
_COPY_NAME = re.compile(r"runtime\.db\.compact-[0-9a-f]{32}(?:-wal|-shm|-journal)?")
_SIDECARS = ("-wal", "-shm", "-journal")


# 函数用途: 返回副本的路径（与 runtime.db 同目录，换名不跨文件系统）。
def _copy_path(db_path: Path, token: str) -> Path:
    return db_path.with_name(f"{db_path.name}.compact-{token}")


# 函数用途: 删除一个副本及其 SQLite 侧车文件；不存在时忽略。
def _discard(copy: Path) -> None:
    for suffix in ("", *_SIDECARS):
        Path(f"{copy}{suffix}").unlink(missing_ok=True)


# LLM: 行号连续性的证据：(rowid, operation_id) 的与顺序无关的集合摘要，加行数。走主键覆盖索引，只读索引页不读结果正文。
# 函数用途: 计算 tool_operations 行号与主键的集合摘要，返回 (行数, 摘要)。
def _rowid_digest(conn) -> tuple[int, int]:
    count, digest = 0, 0
    for rowid, operation_id in conn.execute("SELECT rowid,operation_id FROM tool_operations"):
        count += 1
        digest = (digest + int(hashlib.sha256(f"{rowid}\0{operation_id}".encode()).hexdigest()[:16], 16)) % (1 << 64)
    return count, digest


# 函数用途: 读出 runtime.db 的页回收事实（模式、页数、空闲页、页大小与文件字节）。
def legacy_rebuild_facts(db_path: Path, state: tuple[int, int, int, int]) -> dict:
    mode, free, pages, page_size = state
    return {"mode": mode, "bytes": os.stat(db_path).st_size, "page_count": pages, "freelist": free,
            "page_size": page_size}


# LLM: 上次中断（崩溃、杀进程）留下的副本与连续性记录只在这里清：先删记录再删副本，保证副本的 inode 被复用之前记录已不在。
#   只删精确命名的副本；连续性记录只有在它指向的不是当前物理库时才是残留。
# 函数用途: 清理上次重建中断留下的副本和失效的连续性记录。
def _clear_interrupted(db_path: Path) -> None:
    from .runtime_archive import clear_stale_runtime_archive_continuity

    clear_stale_runtime_archive_continuity(db_path.parent)
    with os.scandir(db_path.parent) as entries:
        leftovers = sorted(entry.name for entry in entries
                           if _COPY_NAME.fullmatch(entry.name) and entry.is_file(follow_symlinks=False))
    for name in leftovers:
        db_path.with_name(name).unlink(missing_ok=True)


# LLM: 磁盘余量沿用 LOCAL_STORE_VACUUM_MIN_FREE_DISK_BYTES 的规则：剩余 ≥ 1 GiB + 2 × 活数据（非空闲页加未回填 WAL）。
#   触发沿用 NONE 库的既有转换阈值：空闲页占比达到 LOCAL_STORE_VACUUM_FREE_PERCENT（保留期删完积压之后才会达到，副本也最小）。
# 函数用途: 判断重建的触发与磁盘条件，返回拒绝原因或 None。
def _rebuild_refusal(db_path: Path, facts: dict) -> str | None:
    from ..local_storage.maintenance import (
        LOCAL_STORE_VACUUM_FREE_PERCENT,
        LOCAL_STORE_VACUUM_MIN_FREE_DISK_BYTES,
    )

    if facts["mode"] != 0:
        return "not_legacy"
    if facts["freelist"] * 100 < LOCAL_STORE_VACUUM_FREE_PERCENT * max(1, facts["page_count"]):
        return "below_trigger"
    wal = Path(f"{db_path}-wal")
    live = (facts["page_count"] - facts["freelist"]) * facts["page_size"] + (wal.stat().st_size if wal.exists() else 0)
    if shutil.disk_usage(db_path.parent).free < LOCAL_STORE_VACUUM_MIN_FREE_DISK_BYTES + 2 * live:
        return "insufficient_disk"
    return None


# LLM: 副本只在本模块经 open_budgeted_sqlite 预约额度的连接里打开（不登记代次门），校验完即关闭；VACUUM INTO 不带
#   auto_vacuum 时只重建副本、从不碰活库。副本按源库一样用 WAL，旧版本与当前版本打开它都是普通的增量回收库。
# 函数用途: 校验并定型副本，返回副本的 (行数, 摘要)；不合格时返回原因串。
def _verify_copy(copy: Path, expected: tuple[int, int], generation: str | None) -> str | None:
    conn = open_budgeted_sqlite(copy, isolation_level=None, timeout=0)
    try:
        if conn.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
            conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
            conn.execute("VACUUM")
            if conn.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
                return "copy_auto_vacuum"
        if conn.execute("PRAGMA integrity_check(1)").fetchall() != [("ok",)]:
            return "copy_integrity"
        row = conn.execute("SELECT value FROM metadata WHERE key='schema_generation'").fetchone()
        if (row[0] if row else None) != generation:
            return "copy_schema_generation"
        if _rowid_digest(conn) != expected:
            return "rowid_mismatch"
        conn.execute("PRAGMA journal_mode=WAL").fetchall()
    finally:
        conn.close()
    descriptor = os.open(copy, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    json_io._sync_parent_directory(copy)
    return None


# LLM: 调用方保证空闲窗口（本通道无待办、无前台、无恢复意图/抢救标记）。源库连接 watch 经 open_budgeted_sqlite 预约
#   连接额度、但不登记代次门：从复制前一直开到围栏内，靠 PRAGMA data_version 判断期间有没有任何连接（含其他进程）
#   提交；它开着也让别的连接关闭时不做“最后一个连接”的 checkpoint 与删 WAL。围栏复用 salvage 发布的两道门：代次锁 EX
#   （不建恢复意图，拿不到即拒绝，不留下让所有连接延期的意图文件）证明托管连接全已排空，sqlite_connections_locked_out
#   再证明任何进程都没有 SQLite 连接；watch 在两道门之间关闭。连续性记录（新物理代沿用旧代的封存覆盖）在换名之前落盘，
#   失败时先删记录再丢副本。
# 函数用途: 空闲窗口内把旧 NONE 库重建为 INCREMENTAL 并换名，返回事实（reason=converted 或拒绝原因）。
def rebuild_legacy_runtime_db(db_path: Path, *, now: float, deferral: Callable[[], str | None] | None = None) -> dict:
    from ..io import sqlite_probe
    from ..local_storage.maintenance import _local_store_vacuum_state
    from .recovery_guard import RuntimeDatabaseDeferred, _intent_path, runtime_db_generation_guard
    from .runtime_archive import runtime_archive_generation, write_runtime_archive_continuity
    from .schema import runtime_db_identity

    db_path = Path(db_path)
    _clear_interrupted(db_path)
    watch, copy, record_written = None, None, False
    try:
        watch = open_budgeted_sqlite(db_path, isolation_level=None, timeout=0)
        facts = legacy_rebuild_facts(db_path, _local_store_vacuum_state(watch))
        facts["last_attempt_at"] = now
        refusal = _rebuild_refusal(db_path, facts)
        if refusal is not None:
            return {**facts, "reason": refusal}
        identity = runtime_db_identity(db_path)
        previous = runtime_archive_generation(db_path.parent)
        baseline = watch.execute("PRAGMA data_version").fetchone()[0]
        generation = watch.execute("SELECT value FROM metadata WHERE key='schema_generation'").fetchone()
        expected = _rowid_digest(watch)
        copy = _copy_path(db_path, uuid.uuid4().hex)
        started = time.monotonic()
        # 对已有表的库，这条 PRAGMA 只登记下一次 VACUUM 的模式，不改源库；VACUUM INTO 据此生成增量回收副本。
        watch.execute("PRAGMA auto_vacuum=INCREMENTAL")
        watch.execute("VACUUM INTO ?", (str(copy),))
        facts["copy_ms"] = round((time.monotonic() - started) * 1000, 1)
        if watch.execute("PRAGMA data_version").fetchone()[0] != baseline:
            return {**facts, "reason": "source_changed"}
        failure = _verify_copy(copy, expected, generation[0] if generation else None)
        if failure is not None:
            return {**facts, "reason": failure}
        deferred = _publication_deferral(db_path, deferral)
        if deferred is not None:
            return {**facts, "reason": deferred}
        current = runtime_archive_generation_of(copy)
        fenced = time.monotonic()
        try:
            with runtime_db_generation_guard(db_path, exclusive=True, create_intent=False):
                if watch.execute("PRAGMA data_version").fetchone()[0] != baseline:
                    return {**facts, "reason": "source_changed"}
                # 摘除旧 WAL 之前先把它完整回填并截空：换名万一失败，活库也不丢已提交的帧。有读者挡住即拒绝。
                busy, frames, merged = watch.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                wal = Path(f"{db_path}-wal")
                if busy or frames != merged or (wal.exists() and wal.stat().st_size):
                    return {**facts, "reason": "busy"}
                watch.close()
                with sqlite_probe.sqlite_connections_locked_out(db_path):
                    if runtime_db_identity(db_path) != identity:
                        return {**facts, "reason": "source_changed"}
                    write_runtime_archive_continuity(db_path.parent, previous=previous, current=current,
                                                     rows=expected[0], digest=expected[1], now=now)
                    record_written = True
                    # 换名前最后一刻（持代次锁 EX 与 SQLite 连接排除）复核空闲条件；让路时 finally 先删记录再丢副本。
                    # Astra-1 P1：恢复意图的签发方只持意图自己的锁、不进代次门。复核、摘侧车与换名都持同一把意图锁
                    #   （非阻塞；签发方正持锁即抛 BlockingIOError，按忙让路）：签发要么落在复核之前（本次让路），要么在
                    #   锁内被拒为可重试的 recovery_intent_busy、重试时落在换名之后，作用于恢复会检查的新库。锁内只有
                    #   存在性检查、三次 unlink 与一次换名，独占区间不变长。
                    with json_io.locked_json_path(_intent_path(db_path), blocking=False):
                        deferred = _publication_deferral(db_path, deferral)
                        if deferred is not None:
                            return {**facts, "reason": deferred}
                        for suffix in _SIDECARS:
                            Path(f"{db_path}{suffix}").unlink(missing_ok=True)
                        os.replace(copy, db_path)
                        copy = None
                    json_io._sync_parent_directory(db_path)
        except (RuntimeDatabaseDeferred, BlockingIOError):
            return {**facts, "reason": "busy"}
        facts["fence_ms"] = round((time.monotonic() - fenced) * 1000, 1)
        # 换名已完成：换名后的页事实读不出时也如实报 converted，只少几项事实。
        return {**facts, **legacy_rebuild_facts_safe(db_path), "bytes_before": facts["bytes"], "reason": "converted"}
    except RuntimeDatabaseDeferred:
        # 连接额度准入不等（timeout=0）：与围栏拿不到时一样按忙拒绝，下一个空闲窗口再试。
        return {**legacy_rebuild_facts_safe(db_path), "last_attempt_at": now, "reason": "busy"}
    except (sqlite3.Error, OSError) as error:
        return {**legacy_rebuild_facts_safe(db_path), "last_attempt_at": now,
                "reason": f"rebuild_failed:{type(error).__name__}"}
    finally:
        if watch is not None:
            watch.close()
        if copy is not None:
            if record_written:
                from .runtime_archive import clear_stale_runtime_archive_continuity

                clear_stale_runtime_archive_continuity(db_path.parent)
            _discard(copy)


# LLM: Astra-1 P1：复制前判定的空闲条件在复制期间可能失效（恢复意图、抢救请求、前台准入、余量吃紧），data_version 与物理
#   身份都看不到。恢复意图与抢救请求是库路径上的待办，这里总会查；前台与余量由调用方的 deferral 给出。成立时保留原代次与它
#   的待办，丢弃未发布的副本。
# 函数用途: 返回换名前需要让路的原因（recovery_pending 或调用方给的原因），没有则返回 None。
def _publication_deferral(db_path: Path, deferral: Callable[[], str | None] | None) -> str | None:
    from .recovery_guard import runtime_db_recovery_pending
    from .schema import SALVAGE_REQUEST_SUFFIX

    if runtime_db_recovery_pending(db_path) or os.path.lexists(f"{db_path}{SALVAGE_REQUEST_SUFFIX}"):
        return "recovery_pending"
    return deferral() if deferral is not None else None


# 函数用途: 按副本文件身份算出它换名后的物理代（换名保留 inode）。
def runtime_archive_generation_of(copy: Path) -> str:
    info = os.stat(copy)
    return f"runtime.db:{info.st_dev}:{info.st_ino}"


# 函数用途: 出错路径上尽力读取页事实；读不出时只给文件字节。
def legacy_rebuild_facts_safe(db_path: Path) -> dict:
    from ..local_storage.maintenance import _local_store_vacuum_state

    try:
        conn = open_budgeted_sqlite(db_path, isolation_level=None, timeout=0)
        try:
            return legacy_rebuild_facts(db_path, _local_store_vacuum_state(conn))
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        try:
            return {"bytes": os.stat(db_path).st_size}
        except OSError:
            return {}
