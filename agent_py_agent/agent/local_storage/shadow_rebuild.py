"""显式重建 local.db；原库只在两个连接门均排空后换代，并要求排除绕过代次锁的外部可写 SQLite 客户端。"""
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
from collections.abc import Callable
from contextlib import ExitStack, closing, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from ..common.json_io import (
    _sync_parent_directory,
    locked_json_path,
    write_private_json_file_atomic_unlocked,
)
from ..common.nofollow_fs import open_directory_beneath, read_bytes_beneath
from ..contracts.storage_lane_budget import STORAGE_LANE_SLICE_BYTES, STORAGE_LANE_SLICE_ENTRIES
from ..io.sqlite_header import opened_sqlite_writer_version
from ..io.sqlite_pool import open_budgeted_sqlite
from ..io.sqlite_probe import require_plain_sqlite_files, sqlite_connections_locked_out
from ..runtime_db.recovery_guard import (
    RuntimeDatabaseDeferred,
    runtime_db_generation_guard,
    suppress_close_checkpoint,
)
from ..runtime_db.salvage import _source_signature
from ..settings.defaults import (
    DEFAULT_LOCAL_STORE_SHADOW_REBUILD_BACKOFF_INITIAL_SECONDS,
    DEFAULT_LOCAL_STORE_SHADOW_REBUILD_BACKOFF_MAX_SECONDS,
    DEFAULT_LOCAL_STORE_SHADOW_REBUILD_OWNER_QUIET_SECONDS,
)
from . import schema
from .body_chunks import (
    BodyReadError,
    body_read_issue,
    has_body_evidence,
    offline_body_tables_allowed,
    read_stored_body,
)
from .body_legacy import keep_verified_shadow_writer_hint, verified_pre_body_writer
from .cold_segment_engine import file_stamp
from .maintenance import (
    _FTS_TABLES,
    STEADY_STATE_EVENTS_KEEP_LAST,
    STEADY_STATE_EVENTS_MAX_DELETE,
    _fts_capture_sql,
    _fts_directory,
    _fts_directory_parts,
    _fts_managed_path,
    _fts_retired_sql,
)
from .records import SHORT_BODY_CURSOR, _LocalStoreRecordHelpers, complete_preview, managed_body
from .search import LocalStoreSearchMixin, _fts_index_text

if TYPE_CHECKING:
    from ..user_space.storage_lanes import StorageLaneBudget

# 重建所需空间之外保留的磁盘余量。
SHADOW_REBUILD_MIN_FREE_RESERVE_BYTES = 1024 * 1024 * 1024
# 活页估算占用在空间预检中的百分比倍数（250% 即 2.5 倍）。
SHADOW_REBUILD_LIVE_DATA_PERCENT = 250
# 两个连接门以及最终切换共同使用的最长围栏时间。
SHADOW_REBUILD_DEFAULT_FENCE_WINDOW_SECONDS = 60.0
# 自动切换与后台恢复独立于扫描片配额，允许短暂的 SQLite 排空及持久发表。
SHADOW_REBUILD_AUTO_SWITCH_WINDOW_SECONDS = 5.0
# 切换完成后保留旧库的默认天数。
SHADOW_REBUILD_BACKUP_RETENTION_DAYS = 7.0
# 核验全文查询的最大记录样本数。
SHADOW_REBUILD_FTS_SAMPLE_COUNT = 5
# 只在后台为体积超过此下限、且有实质碎片的旧库建影子。
SHADOW_REBUILD_AUTO_MIN_FILE_BYTES = 512 * 1024 * 1024
# SQL 进度回调的协作让步频率，以 SQLite 虚拟机指令计。
SHADOW_REBUILD_SQL_PROGRESS_OP_COUNT = 16_384
# 自动重建状态最多保存三个文件的代次证明及退避计数。
SHADOW_REBUILD_AUTOMATIC_STATE_MAX_BYTES = 4096

# 影子 SQLite 主库和临时库各自的页缓存上限（字节）。
SHADOW_REBUILD_CACHE_BYTES = 8 * 1024 * 1024
# 每次 FTS5 合并的目标输出页数。
SHADOW_REBUILD_FTS_MERGE_PAGE_COUNT = 256
# 禁止常规批次触发整级合并，由有界合并持续消化待合并段。
SHADOW_REBUILD_FTS_CRISIS_SEGMENT_COUNT = 1024

_CONVERT_STATE_KEY = "shadow_conversion_cursor"
_JOURNAL_SCHEMA = "local_db_shadow_rebuild.v1"
_BACKUP_RETENTION_SCHEMA = "local_db_shadow_backup_retention.v1"
_BACKUP_RETENTION_SUFFIX = ".retention.json"
_OFFLINE_PRECONDITION = "unmanaged_external_sqlite_writers_excluded"
_BUILD_PHASES = frozenset({"preparing", "vacuum_into", "converting", "verifying", "verified_ready", "fenced_sync"})
_SWITCH_PHASES = frozenset({"switching", "switched"})
_SIDECARS = ("-wal", "-shm", "-journal")
_RESUME_SUFFIXES = ("", "-wal", "-journal")
# FTS 样本：正文或标题中第一段至少三个字符且不含 NUL 的连续文本（NUL 会截断 FTS5 查询串）。
_NON_NUL_RUN_RE = re.compile(r"[^\x00]{3,}")
_KEY_COLUMNS = (
    ("records", ("id", "content_hash")),
    ("events", ("seq", "event_id")),
    ("task_registry", ("task_id",)),
    ("tool_operations", ("owner_id", "run_id", "operation_id")),
    ("legacy_agent_runs", ("run_id",)),
    ("task_rollups", ("task_id",)),
)


@dataclass(frozen=True, slots=True)
class _AutomaticWindow:
    deadline: float
    is_idle: Callable[[], bool]
    db: Path
    parents: tuple[tuple[int, int], ...]
    files_dir: Path
    files_parents: tuple[tuple[int, int], ...] | None
    backoff_initial_seconds: float
    backoff_max_seconds: float
    owner_quiet_seconds: float

    def check(self):
        if time.monotonic() >= self.deadline:
            raise RuntimeDatabaseDeferred("shadow_background_budget_exhausted", effect_outcome="not_started")
        if self.is_idle() is not True:
            raise RuntimeDatabaseDeferred("shadow_foreground_active", effect_outcome="not_started")

    def verify_parents(self):
        descriptor = open_directory_beneath(
            Path(self.db.anchor), self.db.parent.parts[1:], expected_identities=self.parents, require_dir_fd=True,
        )
        os.close(descriptor)
        if self.files_parents is not None:
            descriptor = open_directory_beneath(
                Path(self.files_dir.anchor), self.files_dir.parts[1:],
                expected_identities=self.files_parents, require_dir_fd=True,
            )
            os.close(descriptor)

    @contextmanager
    def interruptible(self, connection):
        interrupted = None

        def progress():
            nonlocal interrupted
            try:
                self.check()
            except RuntimeDatabaseDeferred as error:
                interrupted = error
                return 1
            return 0

        self.check()
        connection.set_progress_handler(progress, SHADOW_REBUILD_SQL_PROGRESS_OP_COUNT)
        try:
            yield
        except sqlite3.OperationalError as error:
            if interrupted is not None:
                raise interrupted from error
            raise
        finally:
            connection.set_progress_handler(None, 0)


# 类用途: 脱离源库连接与事件账本，复用正文读取和对齐索引写入的规范实现。
class _OfflineRecords(_LocalStoreRecordHelpers, LocalStoreSearchMixin):
    # 函数用途: 绑定真实正文目录，不建立或打开任何库。
    def __init__(self, root, files):
        self.root = root
        self.files_dir = files
        self.writer_hint = None


# 函数用途: 派生同目录的重建状态路径。
def _journal(db):
    return db.with_name(db.name + ".shadow-rebuild.state.json")


# 函数用途: 为重建、恢复和备份维护共用独立旁锁。
def _operation_lock(db):
    return db.with_name(db.name + ".rebuild-control")


# LLM: 拒绝 bool、NaN 与无穷大，避免布尔参数或坏时间戳污染截止计算。
# 函数用途: 判断值是否为有限实数。
def _is_finite_number(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _automatic_state_path(db):
    return db.with_name(db.name + ".shadow-rebuild.automatic.json")


def _validate_automatic_state(state):
    if (not isinstance(state, dict) or state.keys() != {"failures", "next_attempt_at", "quiet_stamp", "quiet_since"}
            or type(state["failures"]) is not int or state["failures"] < 0
            or not _is_finite_number(state["next_attempt_at"]) or not _is_finite_number(state["quiet_since"])):
        raise ValueError("local_db_shadow_automatic_state_invalid")
    stamp = state["quiet_stamp"]
    if stamp is not None and (
        not isinstance(stamp, dict) or stamp.keys() != set(_RESUME_SUFFIXES) or stamp[""] is None
        or not all(part is None or (isinstance(part, list) and len(part) == 5
                                   and all(type(value) is int for value in part)
                                   and all(value >= 0 for value in part[:3])) for part in stamp.values())
    ):
        raise ValueError("local_db_shadow_automatic_stamp_invalid")


def _load_automatic_state(db):
    path = _automatic_state_path(db)
    raw = read_bytes_beneath(path.parent, (path.name,), max_bytes=SHADOW_REBUILD_AUTOMATIC_STATE_MAX_BYTES)
    if raw is None:
        return {"failures": 0, "next_attempt_at": 0, "quiet_stamp": None, "quiet_since": 0}
    state = json.loads(raw)
    _validate_automatic_state(state)
    return state


def _clear_automatic_state(db):
    try:
        _automatic_state_path(db).unlink()
    except FileNotFoundError:
        return
    _sync_parent_directory(db)


def _automatic_start_gate(db, window):
    window.check()
    window.verify_parents()
    state = _load_automatic_state(db)
    now = time.time()
    if now < state["next_attempt_at"]:
        return _not_started("shadow_background_backoff")
    if window.owner_quiet_seconds == 0:
        return None
    stamp = _resume_file_stamp(db)
    if stamp[""] is None:
        return _not_started("shadow_background_path_unavailable")
    if not _same_resume_stamp(db, stamp, state["quiet_stamp"]) or now < state["quiet_since"]:
        state.update(quiet_stamp=stamp, quiet_since=now)
        write_private_json_file_atomic_unlocked(_automatic_state_path(db), state)
    if now - state["quiet_since"] < window.owner_quiet_seconds:
        return _not_started("shadow_owner_recently_active")
    return None


def _prepare_automatic_discard(db, state):
    if "automatic_backoff" not in state or "automatic_failure" in state:
        return
    initial, maximum = state["automatic_backoff"]
    recorded = _load_automatic_state(db)
    failures = recorded["failures"] + 1
    try:
        delay = min(maximum, math.ldexp(initial, failures - 1))
    except OverflowError:
        delay = maximum
    recorded.update(failures=failures, next_attempt_at=time.time() + delay)
    # 先撤销续跑证明，让旧版恢复也不会接管仅剩部分文件的候选。
    prepared = {**state, "automatic_failure": recorded}
    prepared.pop("conversion_proof", None)
    prepared.pop("resume_proof", None)
    _save(db, prepared, state["phase"])
    state.clear()
    state.update(prepared)


def _publish_automatic_discard(db, state):
    # 清理或回写中断后重放同一计数和时间，避免将一次丢弃计入两次。
    if "automatic_failure" in state:
        write_private_json_file_atomic_unlocked(_automatic_state_path(db), state["automatic_failure"])


# LLM: 侧车路径随备份代次固定命名，便于崩溃恢复、回滚清理与过期清理共认同一事实。
# 函数用途: 派生备份旁的保留期限元数据文件路径。
def _backup_retention_path(backup: Path) -> Path:
    return _side(backup, _BACKUP_RETENTION_SUFFIX)


# LLM: 调用方已持 _operation_lock 且在原库换名为备份之前落盘；写入采用 0600 原子替换并刷盘与父目录。
# 函数用途: 在备份旁持久化绝对保留截止时刻。
def _write_backup_retention(backup: Path, state: dict) -> None:
    payload = {
        "schema": _BACKUP_RETENTION_SCHEMA,
        "backup_name": backup.name,
        "old_epoch": state["old_epoch"],
        "new_epoch": state["new_epoch"],
        "token": state["token"],
        "switched_at": state["switched_at"],
        "retention_days": state["backup_retention_days"],
        "retain_until": state["backup_retain_until"],
    }
    write_private_json_file_atomic_unlocked(_backup_retention_path(backup), payload)


# LLM: 仅在切换日志记录了截止时刻时补齐或核对侧车，兼容升级前未写该字段的在途日志。
# 函数用途: 恢复切换完成路径时确保备份保留期限元数据存在。
def _ensure_backup_retention(backup: Path, state: dict) -> None:
    if "backup_retain_until" not in state:
        return
    try:
        recorded = _read_backup_retention(backup)
    except (OSError, ValueError):
        recorded = None
    if recorded == state["backup_retain_until"]:
        return
    _write_backup_retention(backup, state)


# LLM: 只在主备份已移回原位、已删除或尚未生成时清理侧车，并同步父目录消除孤儿元数据。
# 函数用途: 删除指定备份的保留期限元数据侧车。
def _unlink_backup_retention(backup: Path) -> None:
    _backup_retention_path(backup).unlink(missing_ok=True)
    _sync_parent_directory(backup)


# LLM: 仅当元数据文件明确不存在时返回 None（兼容历史无元数据旧备份）；存在但损坏、超限、链接或字段失配时失败关闭。
# 函数用途: 以 no-follow 单链接规则读取备份旁持久化的保留截止时刻。
def _read_backup_retention(backup: Path) -> float | None:
    meta = _backup_retention_path(backup)
    try:
        raw = read_bytes_beneath(meta.parent, (meta.name,), max_bytes=16384)
    except FileNotFoundError:
        raw = None
    if raw is None:
        if os.path.lexists(meta):
            raise ValueError("shadow_backup_retention_unreadable")
        return None
    payload = json.loads(raw)
    if not isinstance(payload, dict) or payload.get("schema") != _BACKUP_RETENTION_SCHEMA:
        raise ValueError("shadow_backup_retention_invalid")
    if payload.get("backup_name") != backup.name:
        raise ValueError("shadow_backup_retention_mismatch")
    switched_at = payload.get("switched_at")
    retention_days = payload.get("retention_days")
    retain_until = payload.get("retain_until")
    if (not _is_finite_number(switched_at)
            or not _is_finite_number(retention_days) or retention_days < 0
            or not _is_finite_number(retain_until) or retain_until < switched_at):
        raise ValueError("shadow_backup_retention_invalid")
    return float(retain_until)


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
    if "automatic_backoff" in state:
        policy = state["automatic_backoff"]
        if (not isinstance(policy, list) or len(policy) != 2
                or not all(_is_finite_number(seconds) and seconds > 0 for seconds in policy)):
            raise ValueError("local_db_shadow_automatic_backoff_invalid")
    if "automatic_failure" in state:
        if "automatic_backoff" not in state:
            raise ValueError("local_db_shadow_automatic_backoff_invalid")
        _validate_automatic_state(state["automatic_failure"])
    if state["phase"] in _SWITCH_PHASES:
        if (type(state.get("old_epoch")) is not int or state["old_epoch"] < 1
                or state.get("new_epoch") != state["old_epoch"] + 1
                or not all(isinstance(state.get(key), list) and len(state[key]) == 2
                           and all(type(part) is int and part >= 0 for part in state[key])
                           for key in ("source_identity", "shadow_identity"))
                or not isinstance(state.get("shadow_signature"), dict)
                or not _is_finite_number(state.get("switched_at"))):
            raise ValueError("local_db_shadow_switch_identity_invalid")
        if "backup_retain_until" in state or "backup_retention_days" in state:
            if (not _is_finite_number(state.get("backup_retention_days"))
                    or state["backup_retention_days"] < 0
                    or not _is_finite_number(state.get("backup_retain_until"))
                    or state["backup_retain_until"] < state["switched_at"]):
                raise ValueError("local_db_shadow_switch_identity_invalid")
    return state


# 函数用途: 在已持原操作锁时耐久提交下一阶段。
def _save(db, state, phase):
    state["phase"] = phase
    write_private_json_file_atomic_unlocked(_journal(db), state)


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


def _same_saved_device(path, current, saved):
    if type(saved) is not int or saved < 0:
        return False
    if current == saved:
        return True
    parent = path.parent.lstat()
    return stat.S_ISDIR(parent.st_mode) and parent.st_dev == current


def _same_saved_identity(path, saved):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return (
        isinstance(saved, list) and len(saved) == 2
        and stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        and info.st_ino == saved[1]
        and _same_saved_device(path, info.st_dev, saved[0])
    )


def _same_file_stamp(path, current, saved):
    if current is None or saved is None:
        return current is None and saved is None
    return (isinstance(saved, list) and len(current) == len(saved) and current[1:] == saved[1:]
            and _same_saved_device(path, current[0], saved[0]))


def _same_resume_stamp(path, current, saved):
    return (
        isinstance(saved, dict) and current.keys() == saved.keys()
        and all(_same_file_stamp(_side(path, suffix), stamp, saved[suffix]) for suffix, stamp in current.items())
    )


def _same_body_facts(records, current, saved):
    if current is None or saved is None:
        return current is None and saved is None
    if list(current) == saved:
        return True
    if (not isinstance(saved, list) or len(current) != len(saved) or current[1] == saved[1]
            or current[2:] != tuple(saved[2:]) or not _same_saved_device(records.files_dir, current[1], saved[1])):
        return False
    parts = _fts_directory_parts(records)
    if any(generation[0] != current[1] for _, generation in parts):
        return False
    normalized = [(name, (saved[1], *generation[1:])) for name, generation in parts]
    return list(_fts_directory(records, normalized)) == saved


# LLM: T8-06：经 open_budgeted_sqlite 计入统一连接额度（S3-4b），不另开直连；timeout=0 时额度不足立即拒绝
#   （RuntimeDatabaseDeferred，入口按 not_started 结算），不排队等待。
# 函数用途: 打开已经存在的普通库，调用者负责持有所需的代次门。
def _open(path, *, writable=False):
    require_plain_sqlite_files(path, beneath=path.parent)
    mode = "rw" if writable else "ro"
    return open_budgeted_sqlite(path, path.as_uri() + f"?mode={mode}", uri=True, timeout=0)


# 函数用途: 读取单值 PRAGMA。
def _scalar(conn, sql):
    with closing(conn.execute(sql)) as rows:
        return rows.fetchone()[0]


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
        result[table] = [count, digest.hexdigest()]
    result["events_max_seq"] = _scalar(conn, "SELECT max(seq) FROM events")
    highwater = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='events'").fetchone()
    result["events_highwater"] = None if highwater is None else highwater[0]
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


class _ShadowBodyMissing(RuntimeDatabaseDeferred):
    def __init__(self, record_id, content_path, body_stamp, *, issue=None, catalog_only=False):
        super().__init__(issue or "shadow_background_fts_body_missing", effect_outcome="not_started")
        self.issue = issue
        self.catalog_only = catalog_only
        self.record_id = record_id
        self.content_path = content_path
        self.body_stamp = body_stamp
        self.source_stamp = None


def _body_block_stamp(db):
    return db.with_name(db.name + ".rebuild-body-blocked.json")


def _save_body_block(db, epoch, missing):
    if missing.source_stamp is not None and missing.source_stamp[""] is not None:
        write_private_json_file_atomic_unlocked(_body_block_stamp(db), {
            "identity": missing.source_stamp[""][:2],
            "epoch": epoch,
            "id": missing.record_id,
            "content_path": missing.content_path,
            "body_stamp": missing.body_stamp,
            "source_stamp": missing.source_stamp,
            **({"body_issue": missing.issue, "catalog_only": missing.catalog_only} if missing.issue else {}),
        })


def _body_block_reason(db, conn, files_dir):
    marker = _body_block_stamp(db)
    try:
        raw = read_bytes_beneath(db.parent, (marker.name,), max_bytes=16384)
        previous = None if raw is None else json.loads(raw)
    # absent: 已存阻塞标记读不了或不是 JSON 就没有可复用的旧原因，与下面各种不符同样答 None，后台照常重新尝试并自己核正文
    except (OSError, ValueError):
        return None
    if (not isinstance(previous, dict) or not _same_saved_identity(db, previous.get("identity"))
            or previous.get("epoch") != _epoch(conn)
            or not _same_resume_stamp(db, _resume_file_stamp(db), previous.get("source_stamp"))
            or type(previous.get("id")) is not str
            or type(previous.get("content_path")) is not str):
        return None
    stored = previous["content_path"]
    fields = ("id", "content_path", "content_hash", "created_at", "updated_at")
    values = conn.execute("SELECT id,content_path,content_hash,created_at,updated_at FROM records WHERE id=?",
                          (previous["id"],)).fetchone()
    if values is None or values[1] != stored:
        return None
    row = dict(zip(fields, values, strict=True))
    issue = previous.get("body_issue")
    if issue is not None:
        if not body_read_issue(issue) or type(previous.get("catalog_only")) is not bool:
            return None
        if not offline_body_tables_allowed(db.parent):
            return None
        # 这个失败只读库，原库/WAL 没变就不必复制后再核一遍。可用文件能改变选择时，继续核原路径。
        if previous["catalog_only"] or not stored:
            return issue
    reason = "shadow_background_fts_body_missing"

    def absent_leaf():
        if issue:
            return issue
        missing = not offline_body_tables_allowed(db.parent) or read_stored_body(conn, row, text=False) is None
        return reason if missing else None

    if not stored:
        return absent_leaf()
    records = _OfflineRecords(db.parent, files_dir)
    path = _fts_managed_path(records, row)
    try:
        with records._open_content(stored) as handle:
            same = _same_file_stamp(path, _shadow_body_stamp(handle), previous.get("body_stamp"))
            return reason if same and not issue else None
    except FileNotFoundError:
        return absent_leaf()


_ABSENT_BODY = object()


def _shadow_body_stamp(handle):
    info = os.fstat(handle.fileno())
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _shadow_fts_body(records, row, window):
    if window is not None:
        window.check()
    if row["content_path"] == "":
        return None, _ABSENT_BODY
    try:
        _fts_managed_path(records, row)
        with records._open_content(row["content_path"]) as handle:
            stamp = _shadow_body_stamp(handle)
            if window is None:
                encoded = handle.buffer.read()
            else:
                encoded = bytearray()
                while chunk := handle.buffer.read(STORAGE_LANE_SLICE_BYTES):
                    window.check()
                    encoded.extend(chunk)
            if _shadow_body_stamp(handle) != stamp:
                return None, None
    except FileNotFoundError:
        return None, _ABSENT_BODY
    except OSError as error:
        raise RuntimeDatabaseDeferred("shadow_background_fts_body_unreadable",
                                      effect_outcome="not_started") from error

    return _decode_shadow_source(encoded, row["content_hash"], stamp)


def _decode_shadow_source(encoded, expected, stamp):
    # 受管写入按 UTF-8 原文本记摘要，文件可能把 LF 写成宿主换行。仅以权威摘要接管正文。
    if hashlib.sha256(encoded).hexdigest() != expected:
        canonical = encoded.replace(b"\r\n", b"\n")
        if hashlib.sha256(canonical).hexdigest() != expected:
            return None, stamp
        encoded = canonical
    try:
        return encoded.decode("utf-8"), stamp
    except UnicodeDecodeError:
        return None, stamp


def _shadow_source_body(conn, records, row, window):
    # 先查库内短正文（同一候选连接），无库正文时再回退读磁盘 txt，避免陈旧磁盘文件遮挡新正文。
    if offline_body_tables_allowed(records.root):
        try:
            body = read_stored_body(conn, row, raw=True, text=False, writer_hint=records.writer_hint,
                                    check=window.check if window is not None else None)
        except BodyReadError as exc:
            # 库里的正文缺一块时，原文件还在、指纹又和这一行对得上，就用原文件；对不上才算缺正文。
            content, stamp = _shadow_fts_body(records, row, window)
            if content is not None:
                return content, stamp
            raise _ShadowBodyMissing(row["id"], row["content_path"], None, issue=exc.reason) from exc
        if body is not None:
            original, _ = _decode_shadow_source(body.raw, row["content_hash"], None)
            if original is None:
                original = body.raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
            return original, None
    content, stamp = _shadow_fts_body(records, row, window)
    if stamp is not _ABSENT_BODY:
        return content, stamp
    return None, None


def _record_page(conn, projection, table, after):
    # NULL 游标表示第一页，保留显式负 rowid 及 SQLite 最小 rowid。
    if after is None:
        return conn.execute(f"SELECT {projection} FROM {table} ORDER BY rowid LIMIT ?",
                            (STORAGE_LANE_SLICE_ENTRIES,))
    return conn.execute(f"SELECT {projection} FROM {table} WHERE rowid>? ORDER BY rowid LIMIT ?",
                        (after, STORAGE_LANE_SLICE_ENTRIES))


def _legacy_fts_text(conn, row, body_stamp, aligned):
    if aligned:
        original = conn.execute("SELECT id,content FROM shadow_source_records_fts WHERE rowid=?",
                                (row["rowid"],)).fetchone()
        if original is not None and original[0] == row["id"]:
            return _exact_legacy_text(row, body_stamp, original[1])
    matches = conn.execute(
        "SELECT rid FROM shadow_source_fts_rows WHERE id=? ORDER BY rid LIMIT 2", (row["id"],)
    ).fetchall()
    prior = None
    if len(matches) == 1:
        prior = conn.execute("SELECT content FROM shadow_source_records_fts WHERE rowid=?",
                             (matches[0][0],)).fetchone()[0]
    return _exact_legacy_text(row, body_stamp, prior)


def _exact_legacy_text(row, body_stamp, prior):
    if type(prior) is str and prior:
        return prior
    preview = row["content_preview"]
    if type(preview) is str and hashlib.sha256(preview.encode("utf-8")).hexdigest() == row["content_hash"]:
        return _fts_index_text(preview)
    raise _ShadowBodyMissing(row["id"], row["content_path"], body_stamp)


def _save_conversion_cursor(conn, phase, after=None):
    schema._write_local_state(conn, _CONVERT_STATE_KEY, json.dumps([phase, after]))


def _prepare_realign(conn, has_fts):
    if has_fts and schema._newer_fts_version(schema._read_local_state(conn, schema._FTS_SCHEMA_VERSION_KEY)):
        raise ValueError("local_db_fts_version_unsupported")
    with conn:
        schema._write_local_state(conn, schema._FTS_REBUILD_PENDING_KEY, "true")
        for name in (*_fts_capture_sql(), *_fts_retired_sql()):
            conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        for name in ("maintenance_fts_shadow", "maintenance_fts_retired", "maintenance_fts_delta_pending",
                     "maintenance_fts_verify_witness", *_FTS_TABLES):
            conn.execute(f"DROP TABLE IF EXISTS {name}")
        if has_fts:
            conn.execute("ALTER TABLE records_fts RENAME TO shadow_source_records_fts")
            conn.execute(schema._FTS_TABLE_SQL.format(tokenizer=schema._FTS_TOKENIZE))
            conn.execute("INSERT INTO records_fts(records_fts, rank) VALUES('automerge', 0)")
            conn.execute("INSERT INTO records_fts(records_fts, rank) VALUES('crisismerge', ?)",
                         (SHADOW_REBUILD_FTS_CRISIS_SEGMENT_COUNT,))
            conn.execute("CREATE TABLE shadow_source_fts_rows (id TEXT NOT NULL, rid INTEGER NOT NULL,"
                         " PRIMARY KEY(id,rid)) WITHOUT ROWID")
        _save_conversion_cursor(conn, "map" if has_fts else "compact")


def _map_legacy_fts_page(conn, after, check):
    previous, indexed_bytes = after, 0
    with conn, closing(_record_page(conn, "rowid,id", "shadow_source_records_fts", after)) as rows:
        for rid, record_id in rows:
            check()
            if type(record_id) is str:
                size = len(record_id.encode("utf-8"))
                if indexed_bytes and indexed_bytes + size > STORAGE_LANE_SLICE_BYTES:
                    break
                conn.execute("INSERT INTO shadow_source_fts_rows VALUES(?,?)", (record_id, rid))
                indexed_bytes += size
            after = rid
        if previous == after:
            _save_conversion_cursor(conn, "index")
            return
        _save_conversion_cursor(conn, "map", after)


def _shadow_body_evidence(conn, row, writer_hint):
    try:
        return has_body_evidence(conn, row["id"], writer_hint=writer_hint)
    except BodyReadError as exc:
        raise _ShadowBodyMissing(row["id"], row["content_path"], None, issue=exc.reason, catalog_only=True) from exc


def _index_fts_page(conn, records, after, window):
    previous, indexed_bytes = after, 0
    aligned = schema._read_local_state(conn, schema.FTS_ROWID_ALIGNED_KEY) == "true"
    # 影子只由仍在 records 的行驱动。已启用域的完整预览优先于旧 FTS 文本；
    # 事务外的擦除由原库 watcher 阻断该快照发布。
    inline = schema._read_local_state(conn, SHORT_BODY_CURSOR) is not None
    projection = "rowid,id,title,content_path,content_preview,content_hash,created_at,updated_at"
    with conn, closing(_record_page(conn, projection, "records", after)) as rows:
        for row in rows:
            if (inline and managed_body(records, row) is not None and complete_preview(row) is not None
                    and (not offline_body_tables_allowed(records.root) or not _shadow_body_evidence(conn, row, records.writer_hint))):
                content, body_stamp = row["content_preview"], None
            else:
                content, body_stamp = _shadow_source_body(conn, records, row, window)
            title = _fts_index_text(row["title"])
            text = _legacy_fts_text(conn, row, body_stamp, aligned) if content is None else _fts_index_text(content)
            # FTS5 接受整篇正文；按条数和字节切片，允许单篇完整文本独占一批。
            size = len(title.encode("utf-8")) + len(text.encode("utf-8")) + len(row["id"].encode("utf-8"))
            if indexed_bytes and indexed_bytes + size > STORAGE_LANE_SLICE_BYTES:
                break
            conn.execute("INSERT INTO records_fts(rowid,id,title,content) VALUES(?,?,?,?)",
                         (row["rowid"], row["id"], title, text))
            if content is None:
                written = conn.execute("SELECT id,content FROM records_fts WHERE rowid=?", (row["rowid"],)).fetchone()
                if tuple(written) != (row["id"], text):
                    raise ValueError("shadow_fts_legacy_text_mismatch")
            indexed_bytes += size
            after = row["rowid"]
            if indexed_bytes >= STORAGE_LANE_SLICE_BYTES:
                break
        _save_conversion_cursor(conn, "retire" if previous == after else "merge", after)


def _merge_fts_page(conn, after):
    with conn:
        before = conn.total_changes
        conn.execute("INSERT INTO records_fts(records_fts, rank) VALUES('merge', ?)",
                     (SHADOW_REBUILD_FTS_MERGE_PAGE_COUNT,))
        if conn.total_changes - before < 2:
            _save_conversion_cursor(conn, "index", after)


def _retire_legacy_fts(conn):
    with conn:
        _save_conversion_cursor(conn, "compact")
        conn.execute("DROP TABLE shadow_source_records_fts")
        conn.execute("DROP TABLE shadow_source_fts_rows")
        conn.execute("INSERT INTO records_fts(records_fts, rank) VALUES('automerge', 4)")
        conn.execute("INSERT INTO records_fts(records_fts, rank) VALUES('crisismerge', 16)")


def _realign(conn, records, *, has_fts, epoch, window):
    check = window.check if window is not None else lambda: None
    while True:
        check()
        value = schema._read_local_state(conn, _CONVERT_STATE_KEY)
        if value is None:
            _prepare_realign(conn, has_fts)
            continue
        phase, after = json.loads(value)
        if phase == "map":
            _map_legacy_fts_page(conn, after, check)
        elif phase == "index":
            _index_fts_page(conn, records, after, window)
        elif phase == "merge":
            _merge_fts_page(conn, after)
        elif phase == "retire":
            _retire_legacy_fts(conn)
        elif phase == "compact":
            if _scalar(conn, "PRAGMA freelist_count"):
                # 逐片回收旧 FTS 留在影子的页。命令会返回多行，必须消费到结束。
                with closing(conn.execute(f"PRAGMA incremental_vacuum({STORAGE_LANE_SLICE_ENTRIES})")) as pages:
                    for _ in pages:
                        pass
                continue
            with conn:
                if has_fts:
                    schema._write_local_state(conn, schema._FTS_SCHEMA_VERSION_KEY, schema._FTS_SCHEMA_VERSION)
                schema._write_local_state(conn, schema.FTS_ROWID_ALIGNED_KEY, "true" if has_fts else "false")
                schema._write_local_state(conn, schema._FTS_REBUILD_PENDING_KEY, "false")
                schema._write_local_state(conn, schema._FTS_ACTIVE_COMPLETE_KEY, "true" if has_fts else "false")
                keep_verified_shadow_writer_hint(conn, records.writer_hint)
                schema._write_local_state(conn, schema.LOCAL_DB_EPOCH_KEY, str(epoch))
                conn.execute("DELETE FROM metadata WHERE key=?", (_CONVERT_STATE_KEY,))
            return
        else:
            raise ValueError("shadow_conversion_cursor_invalid")


def _bound_sqlite_cache(conn):
    cache_kib = SHADOW_REBUILD_CACHE_BYTES // 1024
    conn.execute(f"PRAGMA cache_size={-cache_kib}")
    conn.execute("PRAGMA temp_store=FILE")
    conn.execute(f"PRAGMA temp.cache_size={-cache_kib}")
    conn.execute("PRAGMA threads=0").close()


@contextmanager
def _candidate_connection(path, window, *, writable=False):
    with closing(_open(path, writable=writable)) as conn, (
        window.interruptible(conn) if window is not None else nullcontext()
    ):
        _bound_sqlite_cache(conn)
        yield conn


# 回滚日志只供私有候选使用；发布态仍采用 WAL。
def _convert(shadow, records, *, has_fts, epoch, window=None):
    with _candidate_connection(shadow, window, writable=True) as conn:
        if _scalar(conn, "PRAGMA auto_vacuum") != 2:
            raise ValueError("shadow_incremental_vacuum_required")
        if _epoch(conn) != epoch:
            if _scalar(conn, "PRAGMA journal_mode=DELETE") != "delete":
                raise ValueError("shadow_offline_journal_mode_required")
            conn.execute("PRAGMA secure_delete=OFF")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.row_factory = sqlite3.Row
            _realign(conn, records, has_fts=has_fts, epoch=epoch, window=window)
        if _scalar(conn, "PRAGMA journal_mode=WAL") != "wal":
            raise ValueError("shadow_publish_journal_mode_required")
        schema._configure_local_wal_connection(conn)
        with closing(conn.execute("PRAGMA main.wal_checkpoint(TRUNCATE)")) as rows:
            busy, frames, merged = rows.fetchone()
        if busy or frames != merged:
            raise RuntimeDatabaseDeferred("shadow_wal_checkpoint_incomplete", effect_outcome="not_started")


# LLM: 三元组索引已按统一正文投影写入，可核对 NUL 后的词，不受 SQLite 版本截断行为影响。
# 函数用途: 验证索引覆盖和样本查询命中同一个记录身份。
def _verify_fts(conn, records, *, window=None):
    if (schema._read_local_state(conn, schema.FTS_ROWID_ALIGNED_KEY) != "true"
            or not schema._fts_active_complete(conn)
            or _scalar(conn, "SELECT count(*) FROM records_fts") != _scalar(conn, "SELECT count(*) FROM records")):
        raise ValueError("shadow_fts_coverage_mismatch")
    conn.row_factory = sqlite3.Row
    with closing(conn.execute(
            "SELECT r.rowid,r.id,r.title,r.content_path,r.content_preview,r.content_hash,r.created_at,r.updated_at,"
            "f.title AS fts_title,f.content,f.id AS fts_id "
            "FROM records r LEFT JOIN records_fts f ON r.rowid=f.rowid "
            "WHERE r.content_preview<>'' OR r.title<>'' ORDER BY r.rowid LIMIT ?",
            (SHADOW_REBUILD_FTS_SAMPLE_COUNT,),
    )) as samples:
        for row in samples:
            content, _ = _shadow_source_body(conn, records, row, window)
            # 缺失外部正文已在转换事务内逐行回读比较；这里再核行身份及原文本仍可检索。
            indexed = row["content"] if content is None else _fts_index_text(content)
            if (row["fts_id"] != row["id"] or row["fts_title"] != _fts_index_text(row["title"])
                    or type(indexed) is not str or row["content"] != indexed):
                raise ValueError("shadow_fts_row_identity_mismatch")
            sample = _NON_NUL_RUN_RE.search(indexed) or _NON_NUL_RUN_RE.search(row["title"])
            if sample is None:
                continue
            # 引号是 FTS 字符串转义；限定样本 rowid 可避免物化常见词的全部命中。
            token = '"' + sample.group(0)[:3].replace('"', '""') + '"'
            match = conn.execute(
                "SELECT id FROM records_fts WHERE records_fts MATCH ? AND rowid=?", (token, row["rowid"]),
            ).fetchone()
            if match is None or match["id"] != row["id"]:
                raise ValueError("shadow_fts_sample_mismatch")


# 函数用途: 验证完整性、日志模式、关键表、代号及索引样本。
def _verify(shadow, records, expected, epoch, *, window=None):
    with _candidate_connection(shadow, window) as conn:
        if (conn.execute("PRAGMA integrity_check").fetchmany(2) != [("ok",)]
                or conn.execute("PRAGMA foreign_key_check").fetchone() is not None
                or _scalar(conn, "PRAGMA auto_vacuum") != 2 or _scalar(conn, "PRAGMA journal_mode") != "wal"
                or _epoch(conn) != epoch or _fingerprint(conn) != expected):
            raise ValueError("shadow_database_copy_mismatch")
        if expected["fts"]:
            _verify_fts(conn, records, window=window)
    # 发布只消费已验证且刷盘的候选主文件。
    _sync_candidate(shadow)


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


# LLM: 先写备份保留期限元数据侧车，再保持原主文件移出、原 sidecar 移出、新主文件发表的既定顺序；任何失败都保留切换日志。
# 函数用途: 在双排空门内执行经过核验且耐久声明的换代。
def _publish(db, shadow, backup, state, hook):
    _write_backup_retention(backup, state)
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
def _switch(db, shadow, state, watcher, facts, records, deadline, now, hook, *, window=None):
    if window is not None:
        window.check()
        window.verify_parents()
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
                if window is not None:
                    window.check()
                    window.verify_parents()
                if time.monotonic() >= deadline:
                    raise TimeoutError("local_db_shadow_fence_deadline")
                if _source_signature(db) != signature or _directory_facts(records) != body_facts:
                    return False
                if _source_signature(shadow) != verified_shadow:
                    raise ValueError("shadow_candidate_changed_after_verification")
                if "resume_proof" in state:
                    proof = state["resume_proof"]
                    if _resume_file_stamp(db) != proof["source_stamp"]:
                        return False
                    if _resume_file_stamp(shadow) != proof["shadow_stamp"]:
                        raise ValueError("shadow_candidate_changed_after_verification")
                require_plain_sqlite_files(db, beneath=db.parent)
                require_plain_sqlite_files(shadow, beneath=db.parent)
                if any(os.path.lexists(_side(backup, suffix))
                       for suffix in ("", *_SIDECARS, _BACKUP_RETENTION_SUFFIX)):
                    raise ValueError("shadow_backup_name_conflict")
                _trim_shadow_sidecars(shadow)
                if "resume_proof" in state:
                    state["resume_proof"]["shadow_stamp"] = _resume_file_stamp(shadow)
                switched_at = time.time() if now is None else float(now)
                retention = timedelta(days=state["backup_retention_days"]).total_seconds()
                state.update(
                    source_identity=_identity(db),
                    shadow_identity=_identity(shadow),
                    shadow_signature=_source_signature(shadow),
                    switched_at=switched_at,
                    backup_retain_until=switched_at + retention,
                )
                _save(db, state, "switching")
                try:
                    if window is not None:
                        window.check()
                    if time.monotonic() >= deadline:
                        raise TimeoutError("local_db_shadow_fence_deadline")
                except (RuntimeDatabaseDeferred, TimeoutError):
                    _save(db, state, "fenced_sync")
                    raise
                _publish(db, shadow, backup, state, hook)
    _retire_artifact_guard(shadow)
    _clear_automatic_state(db)
    _clear(db)
    return True


# LLM: 仅当目标主文件存在并取得两个门才可删除；确认从未有主文件时拒绝孤立 sidecar。清理备份时在主库删除后一并删保留期限侧车。
# 函数用途: 清理尚未发表的影子数据库或已过期的备份数据库。
def _discard(shadow, *, remove_retention=False, before_unlink=None):
    if _identity(shadow) is None:
        if any(os.path.lexists(_side(shadow, suffix)) for suffix in _SIDECARS):
            raise ValueError("shadow_sidecars_without_database")
        if remove_retention:
            if before_unlink is not None:
                before_unlink()
            _unlink_backup_retention(shadow)
        _retire_artifact_guard(shadow)
        return
    require_plain_sqlite_files(shadow, beneath=shadow.parent)
    with (
        runtime_db_generation_guard(shadow, exclusive=True, create_intent=False),
        sqlite_connections_locked_out(shadow),
    ):
        if before_unlink is not None:
            before_unlink()
        for suffix in (*_SIDECARS, ""):
            _side(shadow, suffix).unlink(missing_ok=True)
        if remove_retention:
            _backup_retention_path(shadow).unlink(missing_ok=True)
        _sync_parent_directory(shadow)
    _retire_artifact_guard(shadow)


def _discard_rebuild(db, shadow, state):
    _prepare_automatic_discard(db, state)
    _discard(shadow)
    _publish_automatic_discard(db, state)


# LLM: 主文件身份决定唯一恢复分支；缺主库时绝不对旧 WAL 视图执行 SQLite 查询。
# 函数用途: 在原代次门内完成已决定的发布，或恢复原备份。
def _resume_switch(db, shadow, backup, state, deadline):
    original, candidate = state["source_identity"], state["shadow_identity"]
    current = _identity(db)
    if _same_saved_identity(db, candidate):
        with closing(_open(db)) as conn:
            if _epoch(conn) != state["new_epoch"]:
                raise ValueError("shadow_published_epoch_changed")
        if not _same_saved_identity(backup, original):
            raise ValueError("shadow_published_backup_missing")
        _ensure_backup_retention(backup, state)
        return "switch_completed"
    if _same_saved_identity(db, original) and _identity(backup) is None:
        if state["phase"] == "switched":
            raise ValueError("shadow_published_source_replaced")
        _discard(shadow)
        _unlink_backup_retention(backup)
        return "not_started_cleaned"
    if current is not None or not _same_saved_identity(backup, original):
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
            _unlink_backup_retention(backup)
            return "backup_restored"
        if (not _same_saved_identity(shadow, candidate)
                or not _same_resume_stamp(shadow, _source_signature(shadow), state["shadow_signature"])):
            raise ValueError("shadow_switch_candidate_identity_conflict")
        require_plain_sqlite_files(shadow, beneath=db.parent)
        with (
            _until(lambda: runtime_db_generation_guard(shadow, exclusive=True, create_intent=False), deadline),
            _until(lambda: sqlite_connections_locked_out(shadow), deadline),
        ):
            _trim_shadow_sidecars(shadow)
            _move_sidecars(db, backup)
            _ensure_backup_retention(backup, state)
            os.utime(backup, (state["switched_at"], state["switched_at"]))
            _sync_parent_directory(db)
            os.replace(shadow, db)
            _sync_parent_directory(db)
    return "switch_completed"


# LLM: 切换阶段的未知不能映射为未开始；保留阶段日志后可由原入口续作。
# 函数用途: 恢复同一操作锁绑定的日志并清理已结案状态。
def _recover_locked(db, deadline=None, *, switch_only=False, preserve_verified=False):
    state = _load(db)
    if state is None:
        return {"recovered": False, "outcome": "no_pending_rebuild"}
    shadow, backup = _artifacts(db, state)
    if state["phase"] in _BUILD_PHASES:
        if switch_only:
            return {"recovered": False, "outcome": "recovery_pending", "reason": "shadow_build_not_switching",
                    "next_action": "由后台维护核验并清理未发表的候选代次。"}
        if preserve_verified and _has_verified_candidate(state):
            return {"recovered": False, "outcome": "verified_candidate_pending"}
        if preserve_verified and _has_conversion_candidate(state):
            return {"recovered": False, "outcome": "conversion_candidate_pending"}
        if state["phase"] != "preparing":
            _discard_rebuild(db, shadow, state)
        outcome = "not_started_cleaned"
    else:
        fence_deadline = time.monotonic() + SHADOW_REBUILD_DEFAULT_FENCE_WINDOW_SECONDS
        deadline = fence_deadline if deadline is None else min(deadline, fence_deadline)
        with (
            _local_fence(db, deadline),
            _until(lambda: runtime_db_generation_guard(db, exclusive=True, create_intent=False), deadline),
        ):
            outcome = _resume_switch(db, shadow, backup, state, deadline)
        _retire_artifact_guard(shadow)
        _retire_artifact_guard(backup)
        if outcome == "switch_completed":
            _clear_automatic_state(db)
        else:
            # 切换阶段由库身份恢复，退避旁路必须等原库复位后再读写。
            _prepare_automatic_discard(db, state)
            _publish_automatic_discard(db, state)
    _clear(db)
    return {"recovered": True, "outcome": outcome}


# 函数用途: 按原路径重入一次中断的显式重建。
def recover_interrupted_shadow_rebuild(
    db_path: Path, *, deadline: float | None = None, switch_only: bool = False,
) -> dict:
    db = Path(os.path.abspath(db_path))
    try:
        if switch_only:
            try:
                _journal(db).lstat()
            except FileNotFoundError:
                return {"recovered": False, "outcome": "no_pending_rebuild"}
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("local_db_shadow_fence_deadline")
        with locked_json_path(_operation_lock(db), blocking=False):
            return _recover_locked(db, deadline, switch_only=switch_only, preserve_verified=True)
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


def _resume_file_stamp(path):
    stamp = {}
    for suffix in _RESUME_SUFFIXES:
        try:
            info = _side(path, suffix).lstat()
        except FileNotFoundError:
            stamp[suffix] = None
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("shadow_resume_file_unverified")
            stamp[suffix] = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    return stamp


def _has_verified_candidate(state):
    return (state is not None and state["phase"] in {"verified_ready", "fenced_sync"}
            and "automatic_failure" not in state
            and isinstance(state.get("resume_proof"), dict))


def _resumed_candidate_facts(db, shadow, watcher, records, state, window):
    window.check()
    window.verify_parents()
    proof = state["resume_proof"]
    if (type(state.get("old_epoch")) is not int or state["old_epoch"] < 1
            or state.get("new_epoch") != state["old_epoch"] + 1
            or not _is_finite_number(state.get("backup_retention_days"))
            or state["backup_retention_days"] < 0
            or set(proof) != {"source_stamp", "shadow_stamp", "body_facts"}):
        raise ValueError("shadow_resume_proof_invalid")
    source_stamp = _resume_file_stamp(db)
    version = _scalar(watcher, "PRAGMA data_version")
    signature = _source_signature(db)
    body = _directory_facts(records)
    shadow_stamp = _resume_file_stamp(shadow)
    if (not _same_resume_stamp(db, source_stamp, proof["source_stamp"])
            or not _same_resume_stamp(shadow, shadow_stamp, proof["shadow_stamp"])
            or source_stamp[""] is None or proof["shadow_stamp"][""] is None
            or not _same_body_facts(records, body, proof["body_facts"])
            or _epoch(watcher) != state["old_epoch"] or _scalar(watcher, "PRAGMA auto_vacuum") != 0
            or _scalar(watcher, "PRAGMA journal_mode") != "wal"
            or _resume_file_stamp(db) != source_stamp):
        return None
    # 后续围栏严格比较同一次进程实际观察到的设备号。
    proof.update(source_stamp=source_stamp, shadow_stamp=shadow_stamp, body_facts=body)
    shadow_signature = {suffix: None if stamp is None else stamp[:4] for suffix, stamp in shadow_stamp.items()}
    return version, signature, body, shadow_signature


def _has_conversion_candidate(state):
    return (state is not None and state["phase"] in {"converting", "verifying"}
            and "automatic_failure" not in state
            and isinstance(state.get("conversion_proof"), dict))


def _sync_candidate(shadow):
    descriptor = os.open(shadow, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    _sync_parent_directory(shadow)


def _finish_build(db, shadow, watcher, records, state, facts, expected, hook, window):
    version, signature, source_stamp, body_facts = facts
    try:
        if state["phase"] == "converting":
            _convert(shadow, records, has_fts=expected["fts"], epoch=state["new_epoch"], window=window)
            _notify(hook, "after_convert")
            _save(db, state, "verifying")
        _verify(shadow, records, expected, state["new_epoch"], window=window)
    except _ShadowBodyMissing as error:
        error.source_stamp = source_stamp
        raise
    verified_shadow = _source_signature(shadow)
    if (window is not None and _scalar(watcher, "PRAGMA data_version") == version
            and _source_signature(db) == signature and _resume_file_stamp(db) == source_stamp
            and _directory_facts(records) == body_facts):
        state["resume_proof"] = {"source_stamp": source_stamp, "shadow_stamp": _resume_file_stamp(shadow),
                                 "body_facts": body_facts}
        state.pop("conversion_proof", None)
        _save(db, state, "verified_ready")
    _notify(hook, "after_verify")
    return version, signature, body_facts, verified_shadow


def _resume_conversion(db, shadow, watcher, records, state, hook, window):
    window.check()
    window.verify_parents()
    proof = state["conversion_proof"]
    required = {"source_stamp", "shadow_identity", "body_facts", "expected"}
    if (not required <= proof.keys() <= required | {"shadow_stamp"}
            or type(state.get("old_epoch")) is not int or state["old_epoch"] < 1
            or state.get("new_epoch") != state["old_epoch"] + 1
            or not _is_finite_number(state.get("backup_retention_days"))
            or state["backup_retention_days"] < 0
            or not isinstance(proof.get("expected"), dict)
            or type(proof["expected"].get("fts")) is not bool):
        raise ValueError("shadow_conversion_proof_invalid")
    source_stamp = _resume_file_stamp(db)
    shadow_stamp = _resume_file_stamp(shadow)
    version, signature = _scalar(watcher, "PRAGMA data_version"), _source_signature(db)
    body_facts = _directory_facts(records)
    if (not _same_resume_stamp(db, source_stamp, proof["source_stamp"])
            or not _same_body_facts(records, body_facts, proof["body_facts"])
            or not _same_saved_identity(shadow, proof["shadow_identity"])
            or ("shadow_stamp" in proof and not _same_resume_stamp(shadow, shadow_stamp, proof["shadow_stamp"]))
            or _epoch(watcher) != state["old_epoch"] or _scalar(watcher, "PRAGMA auto_vacuum") != 0
            or _scalar(watcher, "PRAGMA journal_mode") != "wal"
            or _resume_file_stamp(db) != source_stamp):
        return None
    if "shadow_stamp" in proof:
        # 常规让步时复核完整候选代次；工作中硬中断由同一 inode 的 SQLite 原子批次恢复。
        del proof["shadow_stamp"]
        _save(db, state, state["phase"])
    facts = version, signature, source_stamp, body_facts
    return _finish_build(db, shadow, watcher, records, state, facts, proof["expected"], hook, window)


# 源连接保留到切换。VACUUM INTO 直接生成增量库，完成后才记录可继续的候选。
def _build(db, shadow, watcher, records, state, hook, *, window=None):
    with window.interruptible(watcher) if window is not None else nullcontext():
        _bound_sqlite_cache(watcher)
        if window is not None and (
            _scalar(watcher, "PRAGMA auto_vacuum") != 0 or _scalar(watcher, "PRAGMA journal_mode") != "wal"
        ):
            raise RuntimeDatabaseDeferred("shadow_background_source_mode_changed", effect_outcome="not_started")
        version, signature = _scalar(watcher, "PRAGMA data_version"), _source_signature(db)
        source_stamp = _resume_file_stamp(db) if window is not None else None
        body_facts = _directory_facts(records)
        expected = _fingerprint(watcher)
        state["old_epoch"] = _epoch(watcher)
        state["new_epoch"] = state["old_epoch"] + 1
        if any(os.path.lexists(_side(shadow, suffix)) for suffix in ("", *_SIDECARS)):
            raise ValueError("shadow_destination_already_exists")
        if window is not None:
            gate = _automatic_start_gate(db, window)
            if gate is not None:
                raise RuntimeDatabaseDeferred(gate["reason"], effect_outcome="not_started")
            _body_block_stamp(db).unlink(missing_ok=True)
        # mode=ro 设置只作用于 VACUUM INTO 的输出。
        watcher.execute("PRAGMA auto_vacuum=INCREMENTAL")
        _save(db, state, "vacuum_into")
        watcher.execute("VACUUM INTO ?", (str(shadow),)).close()
    os.chmod(shadow, 0o600)
    _notify(hook, "after_vacuum_into")
    if window is not None:
        if (_scalar(watcher, "PRAGMA data_version") != version or _source_signature(db) != signature
                or _resume_file_stamp(db) != source_stamp or _directory_facts(records) != body_facts):
            return None
        _sync_candidate(shadow)
        state["conversion_proof"] = {
            "source_stamp": source_stamp, "shadow_identity": _identity(shadow),
            "body_facts": body_facts, "expected": expected,
        }
    _save(db, state, "converting")
    facts = version, signature, source_stamp, body_facts
    return _finish_build(db, shadow, watcher, records, state, facts, expected, hook, window)


# LLM: 所有可预期错误都区分换代前和换代后；后者保留原日志供继续或还原。
# 函数用途: 结算重建错误，同时明确是否需要恢复。
def _build_failure(db, shadow, state, error):
    phase = state["phase"]
    if phase in _SWITCH_PHASES:
        return {"status": "recovery_pending", "performed": _identity(db) == state.get("shadow_identity"),
                "reason": "switch_interrupted", "error_type": type(error).__name__, "phase": phase,
                "next_action": "调用 recover_interrupted_shadow_rebuild 继续原切换，保留备份和日志。"}
    try:
        if (_has_conversion_candidate(state) and isinstance(error, RuntimeDatabaseDeferred)
                and error.reason in {"shadow_foreground_active", "shadow_background_budget_exhausted"}):
            proof = state["conversion_proof"]
            if "shadow_stamp" not in proof:
                proof["shadow_stamp"] = _resume_file_stamp(shadow)
                _save(db, state, phase)
            return _not_started(error.reason, {
                "phase": phase, "candidate_retained": True,
                "next_action": "下一空闲窗复核源库与影子后，从最后一次提交继续重建。",
            })
        if _has_verified_candidate(state) and (
            isinstance(error, TimeoutError) or (isinstance(error, RuntimeDatabaseDeferred) and error.reason in {
                "shadow_foreground_active", "shadow_background_budget_exhausted",
            })
        ):
            _save(db, state, "verified_ready")
            return _not_started("shadow_verified_candidate_deferred", {
                "phase": phase, "candidate_retained": True, "deferred_reason": getattr(error, "reason", str(error)),
                "next_action": "下一空闲窗复核同一源库与正文代次后继续切换。",
            })
        if phase != "preparing":
            _discard_rebuild(db, shadow, state)
        if isinstance(error, _ShadowBodyMissing):
            _save_body_block(db, state["old_epoch"], error)
        _clear(db)
    except (OSError, sqlite3.Error, ValueError) as cleanup:
        return {"status": "recovery_pending", "performed": False, "reason": "unpublished_cleanup_failed",
                "error_type": type(error).__name__, "cleanup_error_type": type(cleanup).__name__, "phase": phase,
                "next_action": "待影子连接结束后调用 recover_interrupted_shadow_rebuild 清理。"}
    reason = ("fence_window_exceeded" if phase == "fenced_sync" and isinstance(error, TimeoutError)
              else "verification_failed" if phase == "verifying" and not isinstance(error, RuntimeDatabaseDeferred)
              else getattr(error, "reason", "shadow_build_failed"))
    facts = {"phase": phase, "error_type": type(error).__name__, "detail": str(error)}
    if reason in {"shadow_background_fts_body_missing", "shadow_background_fts_body_unreadable"}:
        facts["next_action"] = "核对原记录的正文目录和文件是否可读，修复后再由后台尝试切换。"
    if body_read_issue(reason):
        facts["detail"] = str(BodyReadError(reason))
        facts["next_action"] = "核对原记录的正文或备份；来源有变化后后台会重新检查。"
    return _not_started(reason, facts)


# LLM: 唯一源连接作为变更观察者；正式切换依赖可恢复日志。T8-02：在线裁剪改为显式选择（prune_first 默认关），
#   且排在"已是增量库"与磁盘预检之后——不切换就不动原库；只经所属 LocalStore（它的 FTS、正文与事件路径、协调写门）
#   按常态上限裁剪，没有所属库就拒绝，不再用默认参数另建 LocalStore（会给无 FTS 的库建 records_fts）。
#   owner 保留策略的否决（法律保留、按任务保留、策略损坏）由调用方算好后经 legal_hold 传入，与维护车道同一口径。
#   Q-13 离线前提：本入口为显式维护 API，受双代次门与连接排空门约束，但两次换名窗口不隔离绕过本产品代次锁的
#   外部独立可写 SQLite 客户端；接入任何生产自动入口前需先补齐平台原子交换与 sidecar 切换方案。
# 函数用途: 显式重建 local.db 为增量回收库并持久化保留完整旧代备份及其截止期限。
def shadow_rebuild_local_store(
    db_path: Path, *, fence_window_seconds: float = SHADOW_REBUILD_DEFAULT_FENCE_WINDOW_SECONDS,
    backup_retention_days: float = SHADOW_REBUILD_BACKUP_RETENTION_DAYS, prune_first: bool = False,
    age_before: float | None = None, legal_hold: bool = False, now: float | None = None,
    disk_free_fn=None, phase_hook=None, _store=None, _window=None, _min_free_page_ratio=None,
) -> dict:
    """显式离线维护入口：将 local.db 重建为 auto_vacuum=INCREMENTAL 并持久化旧代备份保留截止时刻。

    离线前提：调用方需确保无绕过本产品代次锁的外部可写 SQLite 客户端在切换期间操作该路径。
    """
    db = Path(os.path.abspath(db_path))
    if not (_is_finite_number(fence_window_seconds) and fence_window_seconds > 0
            and _is_finite_number(backup_retention_days) and backup_retention_days >= 0
            and (now is None or _is_finite_number(now))):
        raise ValueError("local_db_shadow_invalid_fence_or_retention")
    try:
        timedelta(days=backup_retention_days).total_seconds()
    except OverflowError as error:
        raise ValueError("local_db_shadow_invalid_fence_or_retention") from error
    try:
        with locked_json_path(_operation_lock(db), blocking=False):
            pending = None
            try:
                if _window is None:
                    _recover_locked(db)
                else:
                    _window.verify_parents()
                    saved = _load(db)
                    if _has_verified_candidate(saved) or _has_conversion_candidate(saved):
                        pending = saved
                    elif saved is not None:
                        return {"status": "recovery_pending", "performed": False,
                                "reason": "shadow_background_recovery_pending",
                                "next_action": "在维护车道恢复原切换日志后重新评估旧库。"}
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as error:
                return {"status": "recovery_pending", "performed": False, "reason": "prior_rebuild_unsettled",
                        "error_type": type(error).__name__, "detail": str(error),
                        "next_action": "检查原重建日志并调用 recover_interrupted_shadow_rebuild。"}
            require_plain_sqlite_files(db, beneath=db.parent)
            if pending is None:
                if _window is not None:
                    result = _automatic_start_gate(db, _window)
                    if result is not None:
                        return result
                result = (_space_check(db, disk_free_fn) if _window is None
                          else _automatic_space_check(db, disk_free_fn, _window, _min_free_page_ratio))
                if result is not None:
                    return result
            if prune_first and not legal_hold:
                if _store is None:
                    return _not_started("prune_requires_owning_store")
                _store.prune_events_step(before=time.time() if now is None else now, age_before=age_before,
                                         keep_last=STEADY_STATE_EVENTS_KEEP_LAST,
                                         max_delete=STEADY_STATE_EVENTS_MAX_DELETE)
            files_dir = (_store.files_dir if _store is not None else
                         _window.files_dir if _window is not None else db.parent / "files")
            records = _OfflineRecords(db.parent, files_dir)
            state = pending or {
                "schema": _JOURNAL_SCHEMA,
                "token": uuid.uuid4().hex,
                "backup_retention_days": float(backup_retention_days),
            }
            shadow, _ = _artifacts(db, state)
            if _window is not None and "automatic_backoff" not in state:
                state["automatic_backoff"] = [_window.backoff_initial_seconds, _window.backoff_max_seconds]
                if pending is not None:
                    _save(db, state, state["phase"])
            if pending is None:
                _save(db, state, "preparing")
            try:
                before_bytes = db.stat().st_size
                with ExitStack() as watcher_lifetime:
                    with runtime_db_generation_guard(db):
                        watcher = watcher_lifetime.enter_context(closing(_open(db)))
                        if _window is not None:
                            suppress_close_checkpoint(watcher)
                        # VACUUM INTO 会把候选库头改为本构建。原库 FD 只给出指纹计算的版本参数，
                        # 从不替代候选自身的完整结构、源戳、正文核验或切换时的源代次复查。
                        records.writer_hint = verified_pre_body_writer(watcher, opened_sqlite_writer_version(db))
                        if _has_verified_candidate(pending):
                            facts = _resumed_candidate_facts(db, shadow, watcher, records, state, _window)
                        elif _has_conversion_candidate(pending):
                            facts = _resume_conversion(db, shadow, watcher, records, state, phase_hook, _window)
                        else:
                            facts = _build(db, shadow, watcher, records, state, phase_hook, window=_window)
                    start = time.monotonic()
                    deadline = start + min(fence_window_seconds, SHADOW_REBUILD_DEFAULT_FENCE_WINDOW_SECONDS)
                    if _window is not None:
                        deadline = min(deadline, _window.deadline)
                    switched = facts is not None and _switch(
                        db, shadow, state, watcher, facts, records, deadline, now, phase_hook, window=_window,
                    )
                    fence_elapsed = time.monotonic() - start
                if not switched:
                    _discard_rebuild(db, shadow, state)
                    _clear(db)
                    return _not_started("source_changed")
            except (OSError, sqlite3.Error, ValueError) as error:
                return _build_failure(db, shadow, state, error)
            _, backup = _artifacts(db, state)
            return {"status": "switched", "performed": True, "old_epoch": state["old_epoch"],
                    "new_epoch": state["new_epoch"], "backup_path": str(backup),
                    "backup_retain_until": state["backup_retain_until"],
                    "offline_precondition": _OFFLINE_PRECONDITION,
                    "before_bytes": before_bytes, "after_bytes": db.stat().st_size,
                    "fence_elapsed_seconds": fence_elapsed}
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as error:
        return _not_started(getattr(error, "reason", "shadow_rebuild_unavailable"),
                            {"error_type": type(error).__name__, "detail": str(error)})


def _automatic_space_check(db, disk_free_fn, window, min_free_page_ratio):
    window.check()
    window.verify_parents()
    with runtime_db_generation_guard(db), closing(_open(db)) as conn, window.interruptible(conn):
        suppress_close_checkpoint(conn)
        conn.execute("BEGIN")
        if _scalar(conn, "PRAGMA auto_vacuum") != 0:
            return _not_started("shadow_background_not_legacy")
        if _scalar(conn, "PRAGMA journal_mode") != "wal":
            return _not_started("shadow_background_requires_wal")
        conn.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
        pages = _scalar(conn, "PRAGMA page_count")
        freed = _scalar(conn, "PRAGMA freelist_count")
        page_size = _scalar(conn, "PRAGMA page_size")
        size = db.lstat().st_size
        wal_size = _shadow_wal_bytes(db)
        if not pages or not freed or freed / pages < min_free_page_ratio:
            return _not_started("shadow_background_below_free_page_ratio")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='records_fts'").fetchone():
            if reason := _body_block_reason(db, conn, window.files_dir):
                return _not_started(reason, {
                    "body_block_reused": True,
                    "next_action": (str(BodyReadError(reason)) if body_read_issue(reason)
                                    else "恢复该代次缺失的原记录正文后再由后台尝试切换。"),
                })
    if max(size + wal_size, pages * page_size) <= SHADOW_REBUILD_AUTO_MIN_FILE_BYTES:
        return _not_started("shadow_background_below_size", {"before_bytes": size})
    # WAL 中的新活页可能尚未反映在主文件 lstat。额外保留同一预算的既有余量。
    live_bytes = max(0, pages - freed) * page_size
    reserved_source = max(size, live_bytes) + wal_size
    required = (reserved_source * SHADOW_REBUILD_LIVE_DATA_PERCENT + 99) // 100
    required += SHADOW_REBUILD_MIN_FREE_RESERVE_BYTES
    free = shutil.disk_usage(db.parent).free if disk_free_fn is None else disk_free_fn(db.parent)
    if free < required:
        return _not_started("insufficient_disk", {"required_bytes": required, "free_bytes": free,
                                                  "snapshot_live_bytes": live_bytes, "wal_bytes": wal_size})
    return None


def _shadow_wal_bytes(db: Path) -> int:
    wal = _side(db, "-wal")
    try:
        info = wal.lstat()
    except FileNotFoundError:
        return 0
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("shadow_background_wal_path_unverified")
    return info.st_size


def automatic_shadow_rebuild_step(
    db_path: Path, *, min_free_page_ratio: float, deadline: float, is_idle: Callable[[], bool],
    fence_window_seconds: float = SHADOW_REBUILD_AUTO_SWITCH_WINDOW_SECONDS, files_dir: Path | None = None,
    owner_root: Path | None = None,
    shadow_backoff_initial_seconds: float = DEFAULT_LOCAL_STORE_SHADOW_REBUILD_BACKOFF_INITIAL_SECONDS,
    shadow_backoff_max_seconds: float = DEFAULT_LOCAL_STORE_SHADOW_REBUILD_BACKOFF_MAX_SECONDS,
    shadow_owner_quiet_seconds: float = DEFAULT_LOCAL_STORE_SHADOW_REBUILD_OWNER_QUIET_SECONDS,
    disk_free_fn=None,
) -> dict:
    """后台专用入口。调用方须提供受管原路径及非阻塞空闲检查，禁止外部 SQLite 写端绕过产品代次门。"""
    db = Path(os.path.abspath(db_path))
    canonical_files = db.parent / "files"
    files_dir = canonical_files if files_dir is None else Path(os.path.abspath(files_dir))
    if not (_is_finite_number(min_free_page_ratio) and 0 <= min_free_page_ratio <= 1
            and _is_finite_number(deadline) and callable(is_idle)
            and _is_finite_number(fence_window_seconds) and fence_window_seconds > 0
            and _is_finite_number(shadow_backoff_initial_seconds) and shadow_backoff_initial_seconds > 0
            and _is_finite_number(shadow_backoff_max_seconds) and shadow_backoff_max_seconds > 0
            and _is_finite_number(shadow_owner_quiet_seconds) and shadow_owner_quiet_seconds >= 0):
        raise ValueError("local_db_shadow_background_invalid_window")
    try:
        if time.monotonic() >= deadline:
            return _not_started("shadow_background_budget_exhausted")
        if is_idle() is not True:
            return _not_started("shadow_foreground_active")
        if owner_root is not None:
            root = Path(os.path.abspath(owner_root))
            if not db.is_relative_to(root) or not files_dir.is_relative_to(root):
                return _not_started("shadow_background_files_scope_unverified")
        elif files_dir != canonical_files:
            return _not_started("shadow_background_files_scope_unverified")
        parent_info = db.parent.lstat()
        if not stat.S_ISDIR(parent_info.st_mode):
            raise ValueError("local_db_shadow_parent_not_dir")
        info = db.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("local_db_shadow_db_not_regular")
        size = info.st_size
        if size + _shadow_wal_bytes(db) <= SHADOW_REBUILD_AUTO_MIN_FILE_BYTES:
            return _not_started("shadow_background_below_size", {"before_bytes": size})
        parents = []
        descriptor = open_directory_beneath(Path(db.anchor), db.parent.parts[1:], observations=parents,
                                            require_dir_fd=True)
        os.close(descriptor)
        require_plain_sqlite_files(db, beneath=db.parent)
        files_parents = None
        if files_dir != canonical_files:
            observed = []
            descriptor = open_directory_beneath(
                Path(files_dir.anchor), files_dir.parts[1:], observations=observed, require_dir_fd=True,
            )
            os.close(descriptor)
            files_parents = tuple(observed)
    except (OSError, ValueError) as error:
        return _not_started("shadow_background_path_unavailable", {"error_type": type(error).__name__})
    return shadow_rebuild_local_store(
        db, fence_window_seconds=fence_window_seconds, disk_free_fn=disk_free_fn,
        _window=_AutomaticWindow(
            deadline, is_idle, db, tuple(parents), files_dir, files_parents,
            shadow_backoff_initial_seconds, shadow_backoff_max_seconds, shadow_owner_quiet_seconds,
        ),
        _min_free_page_ratio=min_free_page_ratio,
    )


def _prune_shadow_backup(backup, current_time, retention_seconds, check):
    try:
        info = backup.lstat()
    except FileNotFoundError:
        return 0, 0, None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return 0, 0, None
    try:
        recorded = _read_backup_retention(backup)
        deadline = info.st_mtime + retention_seconds
        if recorded is not None:
            deadline = max(deadline, recorded)
        if current_time < deadline:
            return 0, 0, (deadline, list(file_stamp(info)))

        def check_generation():
            if check is not None:
                check()
            if not os.path.samestat(info, backup.lstat()):
                raise BlockingIOError("shadow_backup_generation_changed")

        _discard(backup, remove_retention=True, before_unlink=check_generation)
    except (OSError, sqlite3.Error, ValueError):
        return 0, 1, None
    return 1, 0, None


def _prune_shadow_orphan(meta, check):
    backup = meta.with_name(meta.name.removesuffix(_BACKUP_RETENTION_SUFFIX))
    if any(os.path.lexists(_side(backup, suffix)) for suffix in ("", *_SIDECARS)):
        return
    try:
        info = meta.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
        if check is not None:
            check()
        meta.unlink(missing_ok=True)
        _sync_parent_directory(backup)


def _shadow_backup_names(db, cursor, budget, available, directory_page):
    if budget is None:
        with os.scandir(db.parent) as entries:
            for entry in entries:
                yield entry.name, {}, 1, False
        yield None, {}, 0, True
        return
    items = 0
    while available(items):
        names, cursor, complete = directory_page(db.parent, (), cursor, 1)
        scanned = cursor.get("last_scanned", 0)
        items += scanned
        yield names[0] if names else None, cursor, scanned, complete
        if complete or not scanned:
            return


# LLM: 恢复和备份清理共用同一操作锁；活动连接、恢复日志、坏代次或未过保留期限均保留。
def prune_expired_shadow_backups(
    db_path: Path, *, now: float | None = None, retention_days: float = SHADOW_REBUILD_BACKUP_RETENTION_DAYS,
    budget: StorageLaneBudget | None = None, cursor: dict | None = None,
    is_idle: Callable[[], bool] | None = None,
    directory_page: Callable | None = None,
    may_delete: Callable[[], bool] | None = None,
) -> dict:
    if not _is_finite_number(retention_days) or retention_days < 0 or (now is not None and not _is_finite_number(now)):
        raise ValueError("local_db_shadow_invalid_backup_retention")
    if budget is not None and (
        type(budget.max_items) is not int or budget.max_items <= 0 or not callable(directory_page)
    ):
        raise ValueError("local_db_shadow_backup_prune_requires_entry_budget_and_directory_pager")
    db = Path(os.path.abspath(db_path))
    current_time = time.time() if now is None else float(now)
    retention_seconds = timedelta(days=retention_days).total_seconds()
    base_pattern = re.escape(db.name) + r"\.bak-[1-9][0-9]*-[a-f0-9]{32}"
    backup_pattern = re.compile(base_pattern + r"\Z")
    retention_pattern = re.compile(base_pattern + re.escape(_BACKUP_RETENTION_SUFFIX) + r"\Z")
    removed = deferred = items = 0
    complete = False
    resume = cursor or {}
    next_expiry = directory_stamp = None
    retained = {}

    def receipt(reason=None):
        result = {"removed": removed, "deferred": deferred}
        if budget is not None:
            result.update(items=items, complete=complete, cursor=resume if not complete else {},
                          next_expiry=next_expiry, directory_stamp=directory_stamp, retained=retained)
        if reason is not None:
            result["reason"] = reason
        return result

    def available(scanned):
        return (budget is None or not budget.exhausted(scanned)) and (is_idle is None or is_idle() is True)

    # 函数用途: 只在真要删到期备份的那一刻再问一次保留策略；没有东西可删的页不为它多读一次文件。
    def check():
        if not available(0):
            raise BlockingIOError("shadow_backup_prune_window_ended")
        if may_delete is not None and may_delete() is not True:
            raise BlockingIOError("shadow_backup_prune_retained_by_policy")

    if not available(0):
        return receipt("shadow_backup_prune_window_ended")
    lock_path = _operation_lock(db)
    lock_file = lock_path.with_name(lock_path.name + ".lock")
    journal_name = _journal(db).name
    lock_name = lock_file.name
    needs_lock = bool(resume) and (os.path.lexists(lock_file) or os.path.lexists(_journal(db)))
    if not needs_lock:
        # 无锁文件、无在途重建且目录内无任何备份/保留侧车时只读跳过，不空建 .rebuild-control.lock。
        scan_resume = resume
        scan_items = 0
        scan_complete = False
        if budget is None:
            with os.scandir(db.parent) as entries:
                for entry in entries:
                    if (
                        entry.name == lock_name
                        or entry.name == journal_name
                        or backup_pattern.fullmatch(entry.name)
                        or retention_pattern.fullmatch(entry.name)
                    ):
                        needs_lock = True
                        break
                    scan_items += 1
            scan_complete = not needs_lock
        else:
            directory_stamp = list(file_stamp(db.parent.lstat()))
            while not budget.exhausted(scan_items):
                page_limit = max(1, min(budget.max_items - scan_items, 64))
                names, scan_resume, scan_complete = directory_page(db.parent, (), scan_resume, page_limit)
                scanned = scan_resume.get("last_scanned", 0)
                if any(
                    n in (lock_name, journal_name) or backup_pattern.fullmatch(n) or retention_pattern.fullmatch(n)
                    for n in names
                ):
                    needs_lock = True
                    break
                scan_items += scanned
                if scan_complete or not scanned:
                    break
                if is_idle is not None and is_idle() is not True:
                    break
        if not needs_lock:
            items = scan_items
            resume, complete = scan_resume, scan_complete
            return receipt()
    try:
        with locked_json_path(lock_path, blocking=False):
            if _load(db) is not None:
                complete = True
                return receipt("rebuild_pending")
            if budget is not None:
                directory_stamp = list(file_stamp(db.parent.lstat()))
            for name, position, scanned, finished in _shadow_backup_names(db, resume, budget, available, directory_page):
                if not available(0):
                    break
                if name is not None:
                    path = db.with_name(name)
                    if backup_pattern.fullmatch(name):
                        adjusted, skipped, due = _prune_shadow_backup(path, current_time, retention_seconds, check)
                        if due is not None and budget is not None:
                            deadline, retained[name] = due
                            if next_expiry is None or deadline < next_expiry:
                                next_expiry = deadline
                        removed += adjusted
                        deferred += skipped
                    elif retention_pattern.fullmatch(name):
                        _prune_shadow_orphan(path, check)
                items += scanned
                resume, complete = position, finished
    except BlockingIOError:
        if budget is None:
            raise
        if available(0):
            complete = True
            return receipt("shadow_backup_rebuild_busy")
        return receipt("shadow_backup_prune_window_ended")
    return receipt()
