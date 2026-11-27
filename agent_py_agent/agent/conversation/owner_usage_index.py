"""所有者用量账的可丢弃 SQLite 投影及旧库退役。"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager, nullcontext
from itertools import zip_longest
from pathlib import Path

from ..common.json_io import locked_json_path
from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
from ..io.sqlite_pool import open_budgeted_sqlite
from ..io.sqlite_probe import require_plain_sqlite_files, sqlite_connections_locked_out
from ..path_access_policy import SQLITE_SIDECAR_SUFFIXES
from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred, runtime_db_generation_guard
from ..runtime_errors import DataCorruptionError
from ..user_space.directory_paging import directory_page
from .observation_index import _reader
from .session_list_index import _projection_ddl_current, _remember_projection_ddl
from .store_io import safe_file_stem
from .thread_ledger_segments import archive_dir_for, file_stamp, read_manifest

# 旧库退役每片最多检查的物理目录条目。
LEGACY_USAGE_RETIREMENT_SLICE_COUNT = 32
# 每条用量投影连接的 SQLite 页缓存预算。
OWNER_USAGE_CACHE_BYTES = 2048 * 1024

OWNER_USAGE_DB_NAME = ".owner-usage-index.sqlite3"
_LEGACY_SUFFIX = "-usage.sqlite3"
_TOTAL_TABLES = ("totals", "active_totals", "carried_totals")
_DIAGNOSTIC_TABLES = ("diagnostics", "active_diagnostics", "carried_diagnostics")
THREAD_PROJECTION_TABLES = ("thread_meta", "events", "archives", *_TOTAL_TABLES, *_DIAGNOSTIC_TABLES)


# 函数用途: 将活动账本或用量目录映射到唯一的所有者投影。
def owner_usage_db_path(source_or_dir: Path) -> Path:
    path = Path(source_or_dir)
    directory = path.parent if path.suffix == ".jsonl" else path
    return directory / OWNER_USAGE_DB_NAME


# 函数用途: 解析历史每线程投影的原路径。
def legacy_thread_usage_db_path(source: Path) -> Path:
    return source.parent / f".{source.stem}{_LEGACY_SUFFIX}"


# 函数用途: 在同一个短写事务内提交数字、去重位置及覆盖游标。
@contextmanager
def usage_write_transaction(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


# LLM: 新文件先设置增量回收再建表；只缓存已经提交、inode 和 schema_version 都相符的 DDL。
# 函数用途: 初始化所有者库并设置各连接自己的 SQLite 参数。
def ensure_owner_usage_schema(conn: sqlite3.Connection) -> None:
    path = Path(conn.execute("PRAGMA database_list").fetchone()[2])
    info = path.lstat() if path.name else None
    key = (str(path), info.st_dev, info.st_ino, "owner_usage") if info is not None else None
    version = conn.execute("PRAGMA schema_version").fetchone()[0]
    if not _projection_ddl_current(key, version):
        if version == 0:
            conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        with usage_write_transaction(conn):
            conn.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS thread_meta(thread_id TEXT NOT NULL,key TEXT NOT NULL,"
                         "value TEXT NOT NULL,PRIMARY KEY(thread_id,key))")
            conn.execute("CREATE TABLE IF NOT EXISTS events(thread_id TEXT NOT NULL,id TEXT NOT NULL,offset INTEGER,"
                         "length INTEGER,digest TEXT,file TEXT NOT NULL DEFAULT '',created_at REAL,PRIMARY KEY(thread_id,id))")
            conn.execute("CREATE INDEX IF NOT EXISTS events_thread_source ON events(thread_id,file)")
            conn.execute("CREATE INDEX IF NOT EXISTS events_thread_time ON events(thread_id,created_at,id)")
            conn.execute("CREATE INDEX IF NOT EXISTS events_thread_time_missing ON events(thread_id,id) WHERE created_at IS NULL")
            for table in _TOTAL_TABLES:
                conn.execute(f"CREATE TABLE IF NOT EXISTS {table}(thread_id TEXT NOT NULL,scope TEXT NOT NULL,"
                             "calls TEXT,count INTEGER,known INTEGER,PRIMARY KEY(thread_id,scope))")
            for table in _DIAGNOSTIC_TABLES:
                conn.execute(f"CREATE TABLE IF NOT EXISTS {table}(thread_id TEXT NOT NULL,key TEXT NOT NULL,"
                             "count INTEGER,PRIMARY KEY(thread_id,key))")
            conn.execute("CREATE TABLE IF NOT EXISTS archives(thread_id TEXT NOT NULL,file TEXT NOT NULL,"
                         "offset INTEGER,size INTEGER,complete INTEGER,sha256 TEXT,PRIMARY KEY(thread_id,file))")
            # Q-07：旧库补封存段摘要列；已有映射没有摘要，冷播种时按未核验处理。
            if "sha256" not in {row[1] for row in conn.execute("PRAGMA table_info(archives)")}:
                conn.execute("ALTER TABLE archives ADD COLUMN sha256 TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS archives_thread_work ON archives(thread_id,complete,file)")
            conn.execute("CREATE TABLE IF NOT EXISTS legacy_retirements(thread_id TEXT PRIMARY KEY,legacy_name TEXT NOT NULL,"
                         "status TEXT NOT NULL,event_count INTEGER NOT NULL,verified_at REAL NOT NULL,files TEXT NOT NULL)")
            conn.execute("INSERT OR IGNORE INTO meta VALUES ('schema_version','owner_usage.v1')")
            conn.execute("INSERT OR IGNORE INTO meta VALUES ('owner_db_id',?)", (uuid.uuid4().hex,))
            version = conn.execute("PRAGMA schema_version").fetchone()[0]
        _remember_projection_ddl(key, version)
    if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
        if conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise sqlite3.OperationalError("owner usage projection could not enable WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute(f"PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}")
    conn.execute(f"PRAGMA cache_size=-{OWNER_USAGE_CACHE_BYTES // 1024}")


# LLM: 持原账本锁，逐条验证磁盘事实和所有者库的位置。封存段还必须匹配清单校验和。
# 函数用途: 独立验证规范账本的完整覆盖，返回实际事件数。
def _canonical_event_count(conn, index):
    directory = archive_dir_for(index.source)
    manifest = read_manifest(directory)
    if manifest["coverage"] != "complete" or manifest.get("pending"):
        raise DataCorruptionError("usage archive coverage is incomplete")
    active = file_stamp(index.source)
    sources = [(directory / entry["file"], entry) for entry in manifest["segments"]]
    if active is not None:
        sources.append((index.source, None))
    if not sources:
        raise DataCorruptionError("canonical usage source is missing")
    count = 0
    for path, entry in sources:
        digest = hashlib.sha256()
        before = file_stamp(path)
        with _reader(path) as handle:
            offset = 0
            while raw := handle.readline(1048577):
                if len(raw) > 1048576:
                    raise DataCorruptionError("model usage row exceeds bounded read limit")
                digest.update(raw)
                if raw.strip():
                    event = index._decode_event(raw)
                    row = conn.execute("SELECT offset,length,digest,file,created_at FROM events "
                                       "WHERE thread_id=? AND id=?", (index.thread_id, event.event_id)).fetchone()
                    expected = (offset, len(raw), index._digest(event), entry["file"] if entry else "", event.created_at)
                    if row is None or tuple(row) != expected:
                        raise DataCorruptionError("owner usage event does not match the canonical ledger")
                    count += 1
                offset += len(raw)
        if before != file_stamp(path) or (entry and (entry["bytes"] != offset or entry["sha256"] != digest.hexdigest())):
            raise DataCorruptionError("usage segment changed or disagrees with its sealed digest")
    return count


# LLM: 行数相等不能证明内容相等；逐键核对摘要，累计数字按解析后的值比较。
# 函数用途: 逐键比较两份投影的累计数字和事件身份。
def _legacy_covers(conn, old, index, count):
    actual = conn.execute("SELECT count(*) FROM events WHERE thread_id=?", (index.thread_id,)).fetchone()[0]
    if actual != count or old.execute("SELECT count(*) FROM events").fetchone()[0] != count:
        return False
    for event_id, digest in old.execute("SELECT id,digest FROM events"):
        row = conn.execute("SELECT digest FROM events WHERE thread_id=? AND id=?", (index.thread_id, event_id)).fetchone()
        if row is None or row[0] != digest:
            return False
    totals = "SELECT scope,calls,count,known FROM totals"
    old_rows = old.execute(f"{totals} ORDER BY scope")
    new_rows = conn.execute(f"{totals} WHERE thread_id=? ORDER BY scope", (index.thread_id,))
    return all(left is not None and right is not None
               and (left[0], json.loads(left[1]), *left[2:]) == (right[0], json.loads(right[1]), *right[2:])
               for left, right in zip_longest(old_rows, new_rows))


# 函数用途: 读取旧库主文件及已知 SQLite 侧车的身份，拒绝链接。
def _legacy_facts(legacy):
    return {suffix: stamp for suffix in ("", *SQLITE_SIDECAR_SUFFIXES)
            if (stamp := file_stamp(Path(str(legacy) + suffix))) is not None}


# 函数用途: 保存绑定到同一旧库身份的持久退役阶段。
def _record_retirement(conn, thread_id, legacy, status, count, verified_at, facts):
    with usage_write_transaction(conn):
        conn.execute("INSERT OR REPLACE INTO legacy_retirements VALUES (?,?,?,?,?,?)",
                     (thread_id, legacy.name, status, count, verified_at, json.dumps(facts)))


# LLM: 先写可信阶段，再移除主库，最后清理已记录的侧车；已移除的文件可安全重试。
# 函数用途: 在旧库排他代次门下完成或续跑原退役意图。
def _finish_retirement(conn, thread_id, legacy, count, verified_at, facts, *, starting=False):
    present = _legacy_facts(legacy)
    if ((starting or "" in present) and present != facts
            or any(facts.get(suffix) != stamp for suffix, stamp in present.items())):
        return {"status": "disputed", "reason": "legacy_identity_changed", "side_effects": "not_started"}
    lockout = sqlite_connections_locked_out(legacy) if "" in present else nullcontext()
    with lockout:
        if _legacy_facts(legacy) != present:
            return {"status": "deferred", "reason": "legacy_identity_changed", "side_effects": "not_started"}
        if starting:
            _record_retirement(conn, thread_id, legacy, "retiring", count, verified_at, facts)
        for suffix in present:
            Path(str(legacy) + suffix).unlink()
        # 刷新目录后才确认退役；进程中断仍能从数据库里的已核阶段继续。
        if os.name != "nt":
            descriptor = os.open(legacy.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    _record_retirement(conn, thread_id, legacy, "retired", count, verified_at, facts)
    return {"status": "retired", "event_count": count}


# LLM: 锁住规范账本，核对两份投影与磁盘事实；旧库验证连接关闭后才允许排他摘除。
# 函数用途: 显式推进一个线程的旧投影退役，受保护线程不读写旧库。
def migrate_and_retire_legacy_thread_usage_db(
    source_jsonl_path, thread_id, owner_index, *, legal_hold=False, disputed_thread_ids=(),
    unsettled_checker=None, now=None,
):
    if legal_hold:
        return {"status": "skipped", "reason": "legal_hold"}
    if thread_id in disputed_thread_ids:
        return {"status": "skipped", "reason": "disputed"}
    if callable(unsettled_checker) and unsettled_checker(thread_id):
        return {"status": "skipped", "reason": "unsettled"}
    source = Path(source_jsonl_path)
    if source != owner_index.source or thread_id != owner_index.thread_id:
        raise ValueError("usage migration source does not match the requested thread")
    legacy = legacy_thread_usage_db_path(source)
    if legacy.parent.is_symlink():
        return {"status": "disputed", "reason": "legacy_parent_redirected"}
    if not legacy.parent.is_dir():
        return {"status": "missing"}
    phase = "verification"
    try:
        with (locked_json_path(source, blocking=False), locked_json_path(legacy, blocking=False),
              runtime_db_generation_guard(legacy, exclusive=True, create_intent=False),
              owner_index._connection() as conn):
            receipt = conn.execute("SELECT status,event_count,verified_at,files FROM legacy_retirements "
                                   "WHERE thread_id=? AND legacy_name=?", (thread_id, legacy.name)).fetchone()
            if receipt is not None and receipt["status"] == "retiring":
                phase = "retirement"
                facts = {suffix: tuple(stamp) for suffix, stamp in json.loads(receipt["files"]).items()}
                return _finish_retirement(conn, thread_id, legacy, receipt["event_count"], receipt["verified_at"], facts)
            before = _legacy_facts(legacy)
            if "" not in before:
                return {"status": "already_retired" if receipt is not None else "missing"}
            require_plain_sqlite_files(legacy, beneath=legacy.parent)
            # Q-08：只认本线程自己的原账；本线程没有原账时在改写投影之前就延期。
            proof = owner_index._thread_canonical_proof()
            if (proof is None or not owner_index.prepare(conn) or owner_index._get(conn, "coverage") != "complete"
                    or int(owner_index._get(conn, "offset")) != (proof["active"][2] if proof["active"] else 0)):
                return {"status": "deferred", "reason": "coverage_incomplete"}
            count = _canonical_event_count(conn, owner_index)
            # T8-06：旧库只读核对也经统一连接额度（S3-4b），不另开直连。
            with closing(open_budgeted_sqlite(legacy, legacy.absolute().as_uri() + "?mode=ro", uri=True)) as old:
                old.execute("BEGIN")
                matches = _legacy_covers(conn, old, owner_index, count)
            after = _legacy_facts(legacy)
            # 只读检查可能新建自己的 -shm 与空 -wal（file_stamp 第三项是字节数）；主文件与原有侧车必须保持原代次。
            #   核对期间新出现的非空 -wal 或 -journal 装着并发旧连接写入的未核数据，同样算来源变化（T8-14），
            #   不能随主库当成已证明数据删掉。
            appeared = {suffix: stamp for suffix, stamp in after.items() if suffix not in before and suffix != "-shm"}
            if (not matches
                    or any(after.get(suffix) != stamp for suffix, stamp in before.items() if suffix != "-shm")
                    or any(suffix != "-wal" or stamp[2] for suffix, stamp in appeared.items())
                    or owner_index._thread_canonical_proof() != proof):
                return {"status": "disputed", "reason": "coverage_mismatch_or_source_changed"}
            phase = "retirement"
            return _finish_retirement(conn, thread_id, legacy, count, time.time() if now is None else now,
                                      after, starting=True)
    except (OSError, sqlite3.Error, DataCorruptionError, RuntimeDatabaseDeferred, ValueError, TypeError, KeyError) as error:
        return {"status": "deferred", "reason": "coverage_incomplete" if phase == "verification" else "retirement_pending",
                "error_type": type(error).__name__, "error": str(error),
                "side_effects": "not_started" if phase == "verification" else "recovery_may_be_pending"}


# LLM: 以原生目录续点推进，旧库侧车或代次锁仍可定位主文件已删、阶段未确认的线程。
# 函数用途: 按调用者提供的物理条目上限退役一片旧用量库。
def retire_legacy_usage_dbs_slice(
    usage_dir, *, max_dbs=LEGACY_USAGE_RETIREMENT_SLICE_COUNT, legal_hold=False, disputed_thread_ids=(),
    unsettled_checker=None, cursor=None,
):
    from .usage_index import UsageIndex

    if legal_hold:
        return {"status": "skipped", "reason": "legal_hold", "results": [], "complete": False, "cursor": cursor}
    if type(max_dbs) is not int or max_dbs <= 0:
        raise ValueError("legacy usage retirement max_dbs must be a positive integer")
    root = Path(usage_dir).absolute()
    try:
        names, following, complete = directory_page(root.parent, (root.name,), cursor or {}, max_dbs)
    except FileNotFoundError:
        return {"status": "complete", "results": [], "complete": True, "cursor": None}
    threads = {}
    for name in names:
        stem, marker, suffix = name.rpartition(_LEGACY_SUFFIX)
        if marker and suffix in ("", ".generation.lock", *SQLITE_SIDECAR_SUFFIXES) and stem.startswith("."):
            thread_id = stem[1:]
            if thread_id and thread_id not in (".", "..") and safe_file_stem(thread_id) == thread_id:
                threads[thread_id] = None
    results = []
    for thread_id in threads:
        source = root / f"{thread_id}.jsonl"
        results.append({"thread_id": thread_id, **migrate_and_retire_legacy_thread_usage_db(
            source, thread_id, UsageIndex(source, thread_id), legal_hold=legal_hold,
            disputed_thread_ids=disputed_thread_ids, unsettled_checker=unsettled_checker,
        )})
    return {"status": "complete" if complete else "partial", "results": results, "complete": complete,
            "cursor": None if complete else following}
