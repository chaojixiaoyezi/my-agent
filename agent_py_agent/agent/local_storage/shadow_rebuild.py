"""显式重建 local.db；原库只在两个连接门均排空后换代。"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import threading
import time
import uuid
from contextlib import ExitStack, closing, contextmanager
from datetime import timedelta
from pathlib import Path

from ..common.json_io import (
    _sync_parent_directory,
    locked_json_path,
    write_private_json_file_atomic_unlocked,
)
from ..common.nofollow_fs import read_bytes_beneath
from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
from ..io.sqlite_pool import open_budgeted_sqlite
from ..io.sqlite_probe import require_plain_sqlite_files, sqlite_connections_locked_out
from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred, runtime_db_generation_guard
from ..runtime_db.salvage import _source_signature
from . import schema
from .maintenance import (
    _FTS_TABLES,
    STEADY_STATE_EVENTS_KEEP_LAST,
    STEADY_STATE_EVENTS_MAX_DELETE,
    _fts_capture_sql,
    _fts_directory,
    _fts_managed_path,
    _fts_retired_sql,
)
from .records import _LocalStoreRecordHelpers
from .search import LocalStoreSearchMixin

# 重建所需空间之外保留的磁盘余量。
SHADOW_REBUILD_MIN_FREE_RESERVE_BYTES = 1024 * 1024 * 1024
# 活页估算占用在空间预检中的百分比倍数（250% 即 2.5 倍）。
SHADOW_REBUILD_LIVE_DATA_PERCENT = 250
# 两个连接门以及最终切换共同使用的最长围栏时间。
SHADOW_REBUILD_DEFAULT_FENCE_WINDOW_SECONDS = 60.0
# 切换完成后保留旧库的默认天数。
SHADOW_REBUILD_BACKUP_RETENTION_DAYS = 7.0
# 核验全文查询的最大记录样本数。
SHADOW_REBUILD_FTS_SAMPLE_COUNT = 5

_JOURNAL_SCHEMA = "local_db_shadow_rebuild.v1"
_BUILD_PHASES = frozenset({"preparing", "vacuum_into", "converting", "verifying", "fenced_sync"})
_SWITCH_PHASES = frozenset({"switching", "switched"})
_SIDECARS = ("-wal", "-shm", "-journal")
_KEY_COLUMNS = (
    ("records", ("id", "content_hash")),
    ("events", ("seq", "event_id")),
    ("task_registry", ("task_id",)),
    ("tool_operations", ("owner_id", "run_id", "operation_id")),
    ("legacy_agent_runs", ("run_id",)),
    ("task_rollups", ("task_id",)),
)


# 类用途: 脱离源库连接与事件账本，复用正文读取和对齐索引写入的规范实现。
class _OfflineRecords(_LocalStoreRecordHelpers, LocalStoreSearchMixin):
    # 函数用途: 绑定真实正文目录，不建立或打开任何库。
    def __init__(self, root, files):
        self.root = root
        self.files_dir = files


# 函数用途: 派生同目录的重建状态路径。
def _journal(db):
    return db.with_name(db.name + ".shadow-rebuild.state.json")


# 函数用途: 为重建、恢复和备份维护共用独立旁锁。
def _operation_lock(db):
    return db.with_name(db.name + ".rebuild-control")


# LLM: journal 内只认协议阶段和受限 token；任何产物名均由原路径和 token 推导。
# 函数用途: 读取并验证恢复身份，坏状态交给操作者处理。
def _load(db):
    journal = _journal(db)
    try:
        raw = read_bytes_beneath(journal.parent, (journal.name,))
    except FileNotFoundError:
        return None
    if raw is None:
        return None
    state = json.loads(raw)
    if (not isinstance(state, dict) or state.get("schema") != _JOURNAL_SCHEMA
            or state.get("phase") not in _BUILD_PHASES | _SWITCH_PHASES
            or not isinstance(state.get("token"), str)
            or uuid.UUID(hex=state["token"]).hex != state["token"]):
        raise ValueError("local_db_shadow_journal_invalid")
    if state["phase"] in _SWITCH_PHASES:
        if (type(state.get("old_epoch")) is not int or state["old_epoch"] < 1
                or state.get("new_epoch") != state["old_epoch"] + 1
                or not all(isinstance(state.get(key), list) and len(state[key]) == 2
                           and all(type(part) is int and part >= 0 for part in state[key])
                           for key in ("source_identity", "shadow_identity"))
                or not isinstance(state.get("shadow_signature"), dict)
                or not math.isfinite(state["switched_at"])):
            raise ValueError("local_db_shadow_switch_identity_invalid")
    return state


# 函数用途: 在已持原操作锁时耐久提交下一阶段。
def _save(db, state, phase):
    state["phase"] = phase
    write_private_json_file_atomic_unlocked(_journal(db), state)


# 函数用途: 主库暂缺时区分首次建库与待恢复切换。
def _shadow_switch_unsettled(path):
    state = _load(Path(path))
    return state is not None and state["phase"] in _SWITCH_PHASES


# 函数用途: 仅在跨进程连接已延期后读取围栏的剩余时间。
def _active_fence_seconds(path):
    path = Path(path)
    state = _load(path)
    if state is None or state["phase"] not in {"fenced_sync", "switching"}:
        return 0.0
    remaining = float(state.get("fence_expires_at", 0)) - time.time()
    if not math.isfinite(remaining) or remaining <= 0:
        return 0.0
    try:
        with locked_json_path(_operation_lock(path), blocking=False):
            # 中断留下的日志仍阻止空建库；操作锁已释放时无需等过期时间。
            return 0.0
    except BlockingIOError:
        return min(remaining, SHADOW_REBUILD_DEFAULT_FENCE_WINDOW_SECONDS)


# 函数用途: 派生本次影子库及原库备份的封闭路径。
def _artifacts(db, state):
    token = state["token"]
    return (db.with_name(f"{db.name}.shadow-{token}"),
            db.with_name(f"{db.name}.bak-{state.get('old_epoch', '')}-{token}"))


# 函数用途: 取得文件代次而不打开原库描述符。
def _identity(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return [info.st_dev, info.st_ino]


# LLM: T8-06：经 open_budgeted_sqlite 计入统一连接额度（S3-4b），不另开直连；timeout=0 时额度不足立即拒绝
#   （RuntimeDatabaseDeferred，入口按 not_started 结算），不排队等待。
# 函数用途: 打开已经存在的普通库，调用者负责持有所需的代次门。
def _open(path, *, writable=False):
    require_plain_sqlite_files(path, beneath=path.parent)
    mode = "rw" if writable else "ro"
    return open_budgeted_sqlite(path, path.as_uri() + f"?mode={mode}", uri=True, timeout=0)


# 函数用途: 读取单值 PRAGMA。
def _scalar(conn, sql):
    return conn.execute(sql).fetchone()[0]


# 函数用途: 读取原库代号，缺失时采用建库协议的首代。
def _epoch(conn):
    value = schema._read_local_state(conn, schema.LOCAL_DB_EPOCH_KEY)
    epoch = 1 if value is None else int(value)
    if epoch < 1:
        raise ValueError("local_db_epoch_invalid")
    return epoch


# LLM: 流式访问固定关键表的稳定键序，验证复制保真；变化检测另用 watcher。
# 函数用途: 记录行数、键集合和事件自增水位。
def _fingerprint(conn):
    tables = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"metadata", "records", "events"} <= tables:
        raise ValueError("local_db_source_schema_incomplete")
    result = {}
    for table, keys in _KEY_COLUMNS:
        if table not in tables:
            result[table] = None
            continue
        columns = ",".join(keys)
        digest, count = hashlib.sha256(), 0
        for row in conn.execute(f"SELECT {columns} FROM {table} ORDER BY {columns}"):
            digest.update(json.dumps(row, ensure_ascii=True, separators=(",", ":")).encode())
            digest.update(b"\n")
            count += 1
        result[table] = count, digest.digest()
    result["events_max_seq"] = _scalar(conn, "SELECT max(seq) FROM events")
    result["events_highwater"] = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='events'").fetchone()
    result["fts"] = "records_fts" in tables
    return result


# 函数用途: 复用现有正文目录代次核验，也允许明确缺失时使用预览正文。
def _directory_facts(records):
    try:
        return _fts_directory(records)
    except FileNotFoundError:
        if os.path.lexists(records.files_dir):
            raise
        return None


# LLM: 仅在不可见的整库影子上退役旧派生索引，正文和 records 不修改。
# 函数用途: 用原 LocalStore 正文语义和 rowid 写入方法完整重建 FTS。
def _realign(conn, records, *, has_fts):
    schema._write_local_state(conn, schema.FTS_ROWID_ALIGNED_KEY, "false")
    schema._write_local_state(conn, schema._FTS_REBUILD_PENDING_KEY, "true")
    for name in (*_fts_capture_sql(), *_fts_retired_sql()):
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    for name in ("maintenance_fts_shadow", "maintenance_fts_retired", *_FTS_TABLES):
        conn.execute(f"DROP TABLE IF EXISTS {name}")
    if has_fts:
        if schema._newer_fts_version(schema._read_local_state(conn, schema._FTS_SCHEMA_VERSION_KEY)):
            raise ValueError("local_db_fts_version_unsupported")
        conn.execute(schema._FTS_DROP_SQL)
        conn.execute(schema._FTS_TABLE_SQL.format(tokenizer=schema._FTS_TOKENIZE))
        for row in conn.execute("SELECT rowid,id,title,content_path,content_preview FROM records ORDER BY rowid"):
            _fts_managed_path(records, row)
            records._replace_fts_row_at(conn, row["rowid"], row["id"], row["title"], records._read_content(row))
        schema._write_local_state(conn, schema._FTS_SCHEMA_VERSION_KEY, schema._FTS_SCHEMA_VERSION)
        schema._write_local_state(conn, schema.FTS_ROWID_ALIGNED_KEY, "true")
    schema._write_local_state(conn, schema._FTS_REBUILD_PENDING_KEY, "false")
    schema._write_local_state(conn, schema._FTS_ACTIVE_COMPLETE_KEY, "true" if has_fts else "false")


# 函数用途: 转换离线影子、重建索引并将 WAL 完整合入主文件。
def _convert(shadow, records, *, has_fts, epoch):
    with closing(_open(shadow, writable=True)) as conn:
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        conn.execute("VACUUM")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(f"PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.row_factory = sqlite3.Row
        with conn:
            _realign(conn, records, has_fts=has_fts)
            schema._write_local_state(conn, schema.LOCAL_DB_EPOCH_KEY, str(epoch))
        busy, frames, merged = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if busy or frames != merged:
            raise RuntimeDatabaseDeferred("shadow_wal_checkpoint_incomplete", effect_outcome="not_started")


# LLM: 对样本同时核对原正文、对齐 rowid 和内容列 MATCH；短文本走真实 LIKE 兜底语义。
# 函数用途: 验证索引覆盖和样本查询命中同一个记录身份。
def _verify_fts(conn, records):
    if (schema._read_local_state(conn, schema.FTS_ROWID_ALIGNED_KEY) != "true"
            or not schema._fts_active_complete(conn)
            or _scalar(conn, "SELECT count(*) FROM records_fts") != _scalar(conn, "SELECT count(*) FROM records")):
        raise ValueError("shadow_fts_coverage_mismatch")
    conn.row_factory = sqlite3.Row
    samples = conn.execute(
        "SELECT r.rowid,r.id,r.title,r.content_path,r.content_preview,f.title AS fts_title,f.content,f.id AS fts_id "
        "FROM records r LEFT JOIN records_fts f ON r.rowid=f.rowid "
        "WHERE r.content_preview<>'' OR r.title<>'' ORDER BY r.rowid LIMIT ?",
        (SHADOW_REBUILD_FTS_SAMPLE_COUNT,),
    ).fetchall()
    for row in samples:
        if (row["fts_id"] != row["id"] or row["fts_title"] != row["title"]
                or row["content"] != records._read_content(row)):
            raise ValueError("shadow_fts_row_identity_mismatch")
        text = row["content"] or row["title"]
        if len(text) < 3:
            continue
        # 引号是 FTS 字符串转义；限定样本 rowid 可避免物化常见词的全部命中。
        token = '"' + text[:3].replace('"', '""') + '"'
        match = conn.execute(
            "SELECT id FROM records_fts WHERE records_fts MATCH ? AND rowid=?", (token, row["rowid"]),
        ).fetchone()
        if match is None or match["id"] != row["id"]:
            raise ValueError("shadow_fts_sample_mismatch")


# 函数用途: 验证完整性、日志模式、关键表、代号及索引样本。
def _verify(shadow, records, expected, epoch):
    with closing(_open(shadow)) as conn:
        if (conn.execute("PRAGMA integrity_check").fetchmany(2) != [("ok",)]
                or conn.execute("PRAGMA foreign_key_check").fetchone() is not None
                or _scalar(conn, "PRAGMA auto_vacuum") != 2 or _scalar(conn, "PRAGMA journal_mode") != "wal"
                or _epoch(conn) != epoch or _fingerprint(conn) != expected):
            raise ValueError("shadow_database_copy_mismatch")
        if expected["fts"]:
            _verify_fts(conn, records)
    # 校验连接全部释放后同步候选；真实发布只消费此主文件。
    descriptor = os.open(shadow, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    _sync_parent_directory(shadow)


# 函数用途: 调用可选测试或进度观察钩子。
def _notify(hook, phase):
    if hook is not None:
        hook(phase)


# LLM: 沿用非阻塞 EX 及 SQLite 排他检查，仅在到期前重试资源忙；不创建自动抢救意图。
# 函数用途: 取得有截止时间的代次门或 SQLite 连接排空门。
@contextmanager
def _until(open_gate, deadline):
    with ExitStack() as stack:
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                stack.enter_context(open_gate())
            except BlockingIOError:
                pass
            except RuntimeDatabaseDeferred as error:
                if error.reason != "generation_busy":
                    raise
            else:
                if time.monotonic() < deadline:
                    yield
                    return
                break
            time.sleep(min(remaining, schema.SHADOW_FENCE_RETRY_SECONDS))
    raise TimeoutError("local_db_shadow_fence_deadline")


# 函数用途: 在源库切换期间只阻塞同路径新连接，任何退出均唤醒等待者。
@contextmanager
def _local_fence(db, deadline):
    released = threading.Event()
    schema._shadow_fences[db] = (released, deadline)
    try:
        yield
    finally:
        del schema._shadow_fences[db]
        released.set()


# 函数用途: 对仍存在的文件加后缀，供 SQLite 固定 sidecar 族使用。
def _side(path, suffix):
    return path.with_name(path.name + suffix)


# LLM: 仅在已证明影子无连接且 WAL 已截断后移除剩余空/共享内存文件。
# 函数用途: 确保可发布影子可独立依靠主文件。
def _trim_shadow_sidecars(shadow):
    for suffix in ("-wal", "-journal"):
        path = _side(shadow, suffix)
        if os.path.lexists(path) and path.stat().st_size:
            raise ValueError("shadow_main_file_not_self_contained")
    for suffix in _SIDECARS:
        _side(shadow, suffix).unlink(missing_ok=True)


# LLM: 无主库时只按 journal 以及 inode 匹配的原备份继续移走 sidecar；两边都有文件属于歧义。
# 函数用途: 幂等移动同一库的 WAL、SHM 和 rollback journal。
def _move_sidecars(source, target):
    for suffix in _SIDECARS:
        old, new = _side(source, suffix), _side(target, suffix)
        try:
            info = old.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("shadow_switch_sidecar_not_plain")
        if os.path.lexists(new):
            raise ValueError("shadow_switch_sidecar_conflict")
        os.replace(old, new)


# 函数用途: 主库已安全发表或恢复后删除重建阶段日志。
def _clear(db):
    _journal(db).unlink(missing_ok=True)
    _sync_parent_directory(db)


# 函数用途: 清理不再有主文件且永不复用名称的私有产物代次旁锁。
def _retire_artifact_guard(path):
    if _identity(path) is None:
        _side(path, ".generation.lock").unlink(missing_ok=True)
        _sync_parent_directory(path)


# LLM: 次序为原主文件先移出、原 sidecar 再移出、新主文件最后发表；任何失败都保留切换日志。
# 函数用途: 在双排空门内执行经过核验且耐久声明的换代。
def _publish(db, shadow, backup, state, hook):
    os.replace(db, backup)
    _sync_parent_directory(db)
    _move_sidecars(db, backup)
    _sync_parent_directory(db)
    _notify(hook, "after_backup_before_replace")
    os.utime(backup, (state["switched_at"], state["switched_at"]))
    os.replace(shadow, db)
    _sync_parent_directory(db)
    _notify(hook, "after_replace")
    _save(db, state, "switched")


# LLM: watcher 必须在最终 POSIX 排他检查前关闭，检查后只做 stat 和换名。
# 函数用途: 在截止时间内核验源库未变，持双代次门和双连接排空门发表影子。
def _switch(db, shadow, state, watcher, facts, records, deadline, now, hook):
    _, backup = _artifacts(db, state)
    with _local_fence(db, deadline):
        state["fence_expires_at"] = time.time() + max(0, deadline - time.monotonic())
        _save(db, state, "fenced_sync")
        with _until(lambda: runtime_db_generation_guard(db, exclusive=True, create_intent=False), deadline):
            version, signature, body_facts, verified_shadow = facts
            if (_scalar(watcher, "PRAGMA data_version") != version
                    or _source_signature(db) != signature or _directory_facts(records) != body_facts):
                return False
            watcher.close()
            with (
                _until(lambda: runtime_db_generation_guard(shadow, exclusive=True, create_intent=False), deadline),
                _until(lambda: sqlite_connections_locked_out(shadow), deadline),
                _until(lambda: sqlite_connections_locked_out(db), deadline),
            ):
                _notify(hook, "inside_fence_before_rename")
                if time.monotonic() >= deadline:
                    raise TimeoutError("local_db_shadow_fence_deadline")
                if _source_signature(db) != signature or _directory_facts(records) != body_facts:
                    return False
                if _source_signature(shadow) != verified_shadow:
                    raise ValueError("shadow_candidate_changed_after_verification")
                require_plain_sqlite_files(db, beneath=db.parent)
                require_plain_sqlite_files(shadow, beneath=db.parent)
                if any(os.path.lexists(_side(backup, suffix)) for suffix in ("", *_SIDECARS)):
                    raise ValueError("shadow_backup_name_conflict")
                _trim_shadow_sidecars(shadow)
                state.update(source_identity=_identity(db), shadow_identity=_identity(shadow),
                             shadow_signature=_source_signature(shadow),
                             switched_at=time.time() if now is None else now)
                _save(db, state, "switching")
                if time.monotonic() >= deadline:
                    _save(db, state, "fenced_sync")
                    raise TimeoutError("local_db_shadow_fence_deadline")
                _publish(db, shadow, backup, state, hook)
    _retire_artifact_guard(shadow)
    _clear(db)
    return True


# LLM: 仅当影子主文件存在并取得两个门才可删除；确认从未有主文件时拒绝孤立 sidecar。
# 函数用途: 清理本次尚未发表的影子数据库。
def _discard(shadow):
    if _identity(shadow) is None:
        if any(os.path.lexists(_side(shadow, suffix)) for suffix in _SIDECARS):
            raise ValueError("shadow_sidecars_without_database")
        _retire_artifact_guard(shadow)
        return
    require_plain_sqlite_files(shadow, beneath=shadow.parent)
    with (
        runtime_db_generation_guard(shadow, exclusive=True, create_intent=False),
        sqlite_connections_locked_out(shadow),
    ):
        for suffix in (*_SIDECARS, ""):
            _side(shadow, suffix).unlink(missing_ok=True)
        _sync_parent_directory(shadow)
    _retire_artifact_guard(shadow)


# LLM: 主文件身份决定唯一恢复分支；缺主库时绝不对旧 WAL 视图执行 SQLite 查询。
# 函数用途: 在原代次门内完成已决定的发布，或恢复原备份。
def _resume_switch(db, shadow, backup, state, deadline):
    original, candidate = state["source_identity"], state["shadow_identity"]
    current = _identity(db)
    if current == candidate:
        with closing(_open(db)) as conn:
            if _epoch(conn) != state["new_epoch"]:
                raise ValueError("shadow_published_epoch_changed")
        if _identity(backup) != original:
            raise ValueError("shadow_published_backup_missing")
        return "switch_completed"
    if current == original and _identity(backup) is None:
        if state["phase"] == "switched":
            raise ValueError("shadow_published_source_replaced")
        _discard(shadow)
        return "not_started_cleaned"
    if current is not None or _identity(backup) != original:
        raise ValueError("shadow_switch_source_identity_conflict")

    require_plain_sqlite_files(backup, beneath=db.parent)
    with (
        _until(lambda: runtime_db_generation_guard(backup, exclusive=True, create_intent=False), deadline),
        _until(lambda: sqlite_connections_locked_out(backup), deadline),
    ):
        present = _identity(shadow)
        if present is None:
            _move_sidecars(backup, db)
            _sync_parent_directory(db)
            os.replace(backup, db)
            _sync_parent_directory(db)
            return "backup_restored"
        if present != candidate or _source_signature(shadow) != state["shadow_signature"]:
            raise ValueError("shadow_switch_candidate_identity_conflict")
        require_plain_sqlite_files(shadow, beneath=db.parent)
        with (
            _until(lambda: runtime_db_generation_guard(shadow, exclusive=True, create_intent=False), deadline),
            _until(lambda: sqlite_connections_locked_out(shadow), deadline),
        ):
            _trim_shadow_sidecars(shadow)
            _move_sidecars(db, backup)
            os.utime(backup, (state["switched_at"], state["switched_at"]))
            _sync_parent_directory(db)
            os.replace(shadow, db)
            _sync_parent_directory(db)
    return "switch_completed"


# LLM: 切换阶段的未知不能映射为未开始；保留阶段日志后可由原入口续作。
# 函数用途: 恢复同一操作锁绑定的日志并清理已结案状态。
def _recover_locked(db):
    state = _load(db)
    if state is None:
        return {"recovered": False, "outcome": "no_pending_rebuild"}
    shadow, backup = _artifacts(db, state)
    if state["phase"] in _BUILD_PHASES:
        if state["phase"] != "preparing":
            _discard(shadow)
        outcome = "not_started_cleaned"
    else:
        deadline = time.monotonic() + SHADOW_REBUILD_DEFAULT_FENCE_WINDOW_SECONDS
        with (
            _local_fence(db, deadline),
            _until(lambda: runtime_db_generation_guard(db, exclusive=True, create_intent=False), deadline),
        ):
            outcome = _resume_switch(db, shadow, backup, state, deadline)
        _retire_artifact_guard(shadow)
        _retire_artifact_guard(backup)
    _clear(db)
    return {"recovered": True, "outcome": outcome}


# 函数用途: 按原路径重入一次中断的显式重建。
def recover_interrupted_shadow_rebuild(db_path: Path) -> dict:
    db = Path(os.path.abspath(db_path))
    try:
        with locked_json_path(_operation_lock(db), blocking=False):
            return _recover_locked(db)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as error:
        return {"recovered": False, "outcome": "recovery_pending", "error_type": type(error).__name__,
                "reason": getattr(error, "reason", str(error)),
                "next_action": "检查原库、影子与备份身份，待活动连接结束后重试恢复。"}


# 函数用途: 为未切换结果保留原因、阶段和明确的正式换代事实。
def _not_started(reason, facts=None):
    return {"status": "not_started", "performed": False, "reason": reason, **(facts or {})}


# 函数用途: 测量源库活页、日志格式和磁盘预算。
def _space_check(db, disk_free_fn):
    with (
        runtime_db_generation_guard(db),
        closing(_open(db)) as conn,
    ):
        if _scalar(conn, "PRAGMA auto_vacuum") == 2 and _scalar(conn, "PRAGMA journal_mode") == "wal":
            return {"status": "already_incremental", "performed": False}
        pages = max(0, _scalar(conn, "PRAGMA page_count") - _scalar(conn, "PRAGMA freelist_count"))
        required = SHADOW_REBUILD_LIVE_DATA_PERCENT * pages * _scalar(conn, "PRAGMA page_size") // 100
    required += SHADOW_REBUILD_MIN_FREE_RESERVE_BYTES
    free = shutil.disk_usage(db.parent).free if disk_free_fn is None else disk_free_fn(db.parent)
    if free < required:
        return _not_started("insufficient_disk", {"required_bytes": required, "free_bytes": free})
    return None


# LLM: VACUUM INTO 由源连接创建全新路径；原代次 SH 到影子校验完成为止。数据版本在同一 watcher 上二次核对。
# 函数用途: 携带源库指纹产出已验收且耐久的离线候选。
def _build(db, shadow, watcher, records, state, hook):
    version, signature = _scalar(watcher, "PRAGMA data_version"), _source_signature(db)
    body_facts = _directory_facts(records)
    expected = _fingerprint(watcher)
    state["old_epoch"] = _epoch(watcher)
    state["new_epoch"] = state["old_epoch"] + 1
    if any(os.path.lexists(_side(shadow, suffix)) for suffix in ("", *_SIDECARS)):
        raise ValueError("shadow_destination_already_exists")
    _save(db, state, "vacuum_into")
    watcher.execute("VACUUM INTO ?", (str(shadow),)).close()
    os.chmod(shadow, 0o600)
    _notify(hook, "after_vacuum_into")
    _save(db, state, "converting")
    _convert(shadow, records, has_fts=expected["fts"], epoch=state["new_epoch"])
    _notify(hook, "after_convert")
    _save(db, state, "verifying")
    _verify(shadow, records, expected, state["new_epoch"])
    verified_shadow = _source_signature(shadow)
    _notify(hook, "after_verify")
    return version, signature, body_facts, verified_shadow


# LLM: 所有可预期错误都区分换代前和换代后；后者保留原日志供继续或还原。
# 函数用途: 结算重建错误，同时明确是否需要恢复。
def _build_failure(db, shadow, state, error):
    phase = state["phase"]
    if phase in _SWITCH_PHASES:
        return {"status": "recovery_pending", "performed": _identity(db) == state.get("shadow_identity"),
                "reason": "switch_interrupted", "error_type": type(error).__name__, "phase": phase,
                "next_action": "调用 recover_interrupted_shadow_rebuild 继续原切换，保留备份和日志。"}
    try:
        if phase != "preparing":
            _discard(shadow)
        _clear(db)
    except (OSError, sqlite3.Error, ValueError) as cleanup:
        return {"status": "recovery_pending", "performed": False, "reason": "unpublished_cleanup_failed",
                "error_type": type(error).__name__, "cleanup_error_type": type(cleanup).__name__, "phase": phase,
                "next_action": "待影子连接结束后调用 recover_interrupted_shadow_rebuild 清理。"}
    reason = ("fence_window_exceeded" if phase == "fenced_sync" and isinstance(error, TimeoutError)
              else "verification_failed" if phase == "verifying"
              else getattr(error, "reason", "shadow_build_failed"))
    return _not_started(reason, {"phase": phase, "error_type": type(error).__name__, "detail": str(error)})


# LLM: 唯一源连接作为变更观察者；正式切换依赖可恢复日志。T8-02：在线裁剪改为显式选择（prune_first 默认关），
#   且排在"已是增量库"与磁盘预检之后——不切换就不动原库；只经所属 LocalStore（它的 FTS、正文与事件路径、协调写门）
#   按常态上限裁剪，没有所属库就拒绝，不再用默认参数另建 LocalStore（会给无 FTS 的库建 records_fts）。
#   owner 保留策略的否决（法律保留、按任务保留、策略损坏）由调用方算好后经 legal_hold 传入，与维护车道同一口径。
# 函数用途: 显式重建 local.db 为增量回收库并保留完整旧代备份。
def shadow_rebuild_local_store(
    db_path: Path, *, fence_window_seconds: float = SHADOW_REBUILD_DEFAULT_FENCE_WINDOW_SECONDS,
    backup_retention_days: float = SHADOW_REBUILD_BACKUP_RETENTION_DAYS, prune_first: bool = False,
    age_before: float | None = None, legal_hold: bool = False, now: float | None = None,
    disk_free_fn=None, phase_hook=None, _store=None,
) -> dict:
    db = Path(os.path.abspath(db_path))
    if not (math.isfinite(fence_window_seconds) and fence_window_seconds > 0
            and math.isfinite(backup_retention_days) and backup_retention_days >= 0
            and (now is None or math.isfinite(now))):
        raise ValueError("local_db_shadow_invalid_fence_or_retention")
    retention = timedelta(days=backup_retention_days).total_seconds()
    try:
        with locked_json_path(_operation_lock(db), blocking=False):
            try:
                _recover_locked(db)
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as error:
                return {"status": "recovery_pending", "performed": False, "reason": "prior_rebuild_unsettled",
                        "error_type": type(error).__name__, "detail": str(error),
                        "next_action": "检查原重建日志并调用 recover_interrupted_shadow_rebuild。"}
            require_plain_sqlite_files(db, beneath=db.parent)
            result = _space_check(db, disk_free_fn)
            if result is not None:
                return result
            if prune_first and not legal_hold:
                if _store is None:
                    return _not_started("prune_requires_owning_store")
                _store.prune_events_step(before=time.time() if now is None else now, age_before=age_before,
                                         keep_last=STEADY_STATE_EVENTS_KEEP_LAST,
                                         max_delete=STEADY_STATE_EVENTS_MAX_DELETE)
            records = _OfflineRecords(db.parent, _store.files_dir if _store is not None else db.parent / "files")
            state = {"schema": _JOURNAL_SCHEMA, "token": uuid.uuid4().hex}
            shadow, _ = _artifacts(db, state)
            _save(db, state, "preparing")
            try:
                before_bytes = db.stat().st_size
                with ExitStack() as watcher_lifetime:
                    with runtime_db_generation_guard(db):
                        watcher = watcher_lifetime.enter_context(closing(_open(db)))
                        facts = _build(db, shadow, watcher, records, state, phase_hook)
                    start = time.monotonic()
                    deadline = start + min(fence_window_seconds, SHADOW_REBUILD_DEFAULT_FENCE_WINDOW_SECONDS)
                    switched = _switch(db, shadow, state, watcher, facts, records, deadline, now, phase_hook)
                    fence_elapsed = time.monotonic() - start
                if not switched:
                    _discard(shadow)
                    _clear(db)
                    return _not_started("source_changed")
            except (OSError, sqlite3.Error, ValueError) as error:
                return _build_failure(db, shadow, state, error)
            _, backup = _artifacts(db, state)
            return {"status": "switched", "performed": True, "old_epoch": state["old_epoch"],
                    "new_epoch": state["new_epoch"], "backup_path": str(backup),
                    "backup_retain_until": state["switched_at"] + retention,
                    "before_bytes": before_bytes, "after_bytes": db.stat().st_size,
                    "fence_elapsed_seconds": fence_elapsed}
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as error:
        return _not_started(getattr(error, "reason", "shadow_rebuild_unavailable"),
                            {"error_type": type(error).__name__, "detail": str(error)})


# LLM: 先串行化恢复与清理，只删除索引命名合同内已过期且无活动连接的完整备份族。
# 函数用途: 显式清理超过保留期的旧库备份。
def prune_expired_shadow_backups(
    db_path: Path, *, now: float | None = None, retention_days: float = SHADOW_REBUILD_BACKUP_RETENTION_DAYS,
) -> dict:
    if not math.isfinite(retention_days) or retention_days < 0 or (now is not None and not math.isfinite(now)):
        raise ValueError("local_db_shadow_invalid_backup_retention")
    db = Path(os.path.abspath(db_path))
    expires = (time.time() if now is None else now) - timedelta(days=retention_days).total_seconds()
    pattern = re.compile(re.escape(db.name) + r"\.bak-[1-9][0-9]*-[a-f0-9]{32}\Z")
    removed = deferred = 0
    with locked_json_path(_operation_lock(db), blocking=False):
        if _load(db) is not None:
            return {"removed": removed, "deferred": deferred, "reason": "rebuild_pending"}
        with os.scandir(db.parent) as entries:
            for item in entries:
                if (not pattern.fullmatch(item.name) or not item.is_file(follow_symlinks=False)
                        or item.stat(follow_symlinks=False).st_mtime > expires):
                    continue
                try:
                    _discard(db.with_name(item.name))
                except (OSError, sqlite3.Error, ValueError):
                    deferred += 1
                else:
                    removed += 1
    return {"removed": removed, "deferred": deferred}
