"""外置、还原与清扫工具操作结果。段写入和结算使用段锁，旧散文件维护使用分片锁。"""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import sqlite3
import stat
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack, closing, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..common import step_looks
from ..common.bounded_walk import directory_page
from ..common.directory_lock import fcntl, locked_private_directory, msvcrt
from ..common.nofollow_fs import (
    file_identity_snapshot,
    open_directory_beneath,
    open_private_lock_beneath,
    open_readonly_file_beneath,
    read_bytes_beneath,
    write_bytes_atomic_beneath,
)
from ..contracts.storage_lane_budget import cold_segment_bucket
from ..io.readonly_sqlite import (
    _portable_read_directory,
    _projection_directory,
    _regular_identity,
    _verify_sidefiles,
)
from ..io.sqlite_connection import (
    SQLITE_JOURNAL_SIZE_LIMIT_BYTES,
    TrackedSQLiteConnection,
    main_table_exists,
)
from ..io.sqlite_pool import open_budgeted_sqlite
from ..io.sqlite_scope import ensure_private_sqlite_birth, step_budgeted_read
from ..local_storage.cold_segment_engine import (
    IdleStorageScan,
    encode_json_frame,
    file_stamp,
    restore_missing_copy,
    scan_segments,
    segment_name,
    sha256_hex,
    sync_directory,
    unlink_permission,
    unlink_verified_leaf,
    write_frame_chunks,
)
from ..settings.defaults import default_config_int
from .recovery_guard import classify_sqlite_operational_error
from .schema import ensure_tool_result_blob_schema_generation
from .tool_result_segments import (
    _DIGEST,
    _SEGMENT,
    MAX_BYTES,
    ROOT,
    SEGMENTS,
    DamagedFrame,
    _header,
    _read_header,
    _segment_parts,
    legacy_parts,
)

TOOL_RESULT_BLOB_SCHEMA = "tool_result_blob.v1"
# 回执里保留的 output 开头字符数：只给 blob 读不到时的占位和排障用，不参与还原。
TOOL_RESULT_PREVIEW_CHARS = 1_000
# 写入或复用 blob 之后这么久内，没有引用也不清扫：覆盖“blob 已写、结算尚未提交”的窗口与时钟抖动。
TOOL_RESULT_BLOB_GRACE_SECONDS = 24 * 60 * 60
_FIELDS = ("output", "result_envelope", "redacted_input")


# 类用途: 一份待写入的外置正文（规范 JSON 字节与其 sha256）。
@dataclass(frozen=True)
class ToolResultBlob:
    digest: str
    data: bytes

    @property
    def ref(self) -> str:
        return "sha256:" + self.digest


def tool_result_blob_root(owner_home: str | Path) -> Path:
    """runtime.db 在 owner home 根；blob 放在同一 owner home 的 data/ 下（宿主状态，模型工具不能写）。"""
    return Path(owner_home).joinpath(*ROOT)


def _parts(digest: str) -> tuple[str, ...]:
    return legacy_parts(digest)


def _blob_shard_lock(owner_home: Path, shard: str):
    """同一分片（256 桶）共用一把跨进程文件锁；与写事务共用时严格遵守 分片锁 -> SQLite 写锁，绝不反向。"""
    return legacy_lock(owner_home, shard)


def _placeholder(key: str) -> Any:
    return "" if key == "output" else {}


# LLM: B2 rtdb：runtime.db 行内只留预览大小的结果正文，与工具输出归档同一口径：超过 tool_output_preview_chars
#   （正文移到引用后面时就地保留的预览字符数）的正文移进 blob。原先借用的 tool_output_externalize_min_chars（32000）
#   是模型上下文外置门槛，高于生产几乎全部结果（均值约 8.9 KB、最大约 80 KB），外置几乎从不触发，正文一直内联。
#   约 4000 字符也让一行基本落在一个 4 KiB 页内，扫描终态历史不再沿溢出页链读整段正文。
# 函数用途: 返回 runtime.db 工具结果行内正文（三项大字段合计）的字符上限。
def tool_result_inline_max_chars() -> int:
    return default_config_int("tool_output_preview_chars")


# LLM: 只看三项大字段合起来的规范 JSON 长度（字符）；不到阈值原样返回，已外置的结果不会二次外置。
# 函数用途: 把超过阈值的结果拆成“带回执的小结果 + 待写 blob”。
def externalize_tool_result(result: Any, *, min_chars: int | None = None) -> tuple[Any, ToolResultBlob | None]:
    if not isinstance(result, dict) or "externalized" in result:
        return result, None
    fields = [key for key in _FIELDS if key in result]
    if not fields:
        return result, None
    limit = tool_result_inline_max_chars() if min_chars is None else int(min_chars)
    text = json.dumps({key: result[key] for key in fields}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if limit <= 0 or len(text) < limit:
        return result, None
    data = text.encode("utf-8")
    blob = ToolResultBlob(sha256_hex(data), data)
    output = result.get("output")
    slim = {**result, **{key: _placeholder(key) for key in fields}}
    # 工作流正文可以外置，但等待判定要能只读这一行，沿实际动作找到同一 Owner 的运行头。
    if result.get("tool") == "workflows":
        args, envelope = result.get("redacted_input"), result.get("result_envelope")
        action = args.get("action") if isinstance(args, dict) else None
        run_id = envelope.get("workflow_run_id") if isinstance(envelope, dict) else None
        if action in ("run", "workflows.run") and isinstance(run_id, str) and 0 < len(run_id) <= TOOL_RESULT_PREVIEW_CHARS:
            slim["redacted_input"] = {"action": action}
            slim["result_envelope"] = {"workflow_run_id": run_id}
    slim["externalized"] = {
        "schema": TOOL_RESULT_BLOB_SCHEMA, "ref": blob.ref, "bytes": len(data), "fields": fields,
        "preview": output[:TOOL_RESULT_PREVIEW_CHARS] if isinstance(output, str) else "",
    }
    return slim, blob


def write_tool_result_blob(owner_home: str | Path, blob: ToolResultBlob, *, period: str = "day",
                           max_bytes: int = MAX_BYTES) -> None:
    home = Path(owner_home)
    with segment_lock(home):
        store_under_segment_lock(home, blob.digest, blob.data, period=period, max_bytes=max_bytes)


@contextmanager
def locked_tool_result_blob_commit(owner_home: str | Path, blob: ToolResultBlob, *, period: str = "day",
                                  max_bytes: int = MAX_BYTES):
    home = Path(owner_home)
    with segment_lock(home):
        store_under_segment_lock(home, blob.digest, blob.data, period=period, max_bytes=max_bytes)
        yield


def commit_tool_result_blob(
    conn,
    owner_home: str | Path,
    operation_id: str,
    blob: ToolResultBlob,
    *,
    shard_locked: bool = False,
) -> None:
    if not shard_locked:
        if conn.in_transaction:
            pin_prepared(Path(owner_home), blob.digest)
        else:
            with locked_tool_result_blob_commit(owner_home, blob):
                commit_tool_result_blob(conn, owner_home, operation_id, blob, shard_locked=True)
            return
    ensure_tool_result_blob_schema_generation(conn)
    conn.execute(
        "INSERT INTO tool_operation_result_blobs(operation_id, blob_ref, bytes) VALUES (?, ?, ?) "
        "ON CONFLICT(operation_id) DO UPDATE SET blob_ref=excluded.blob_ref, bytes=excluded.bytes",
        (operation_id, blob.ref, len(blob.data)),
    )


class ToolResultBodyCorrupt(OSError):
    """已申请的正文有存储证据，但完整性校验失败。"""


def read_tool_result_body(owner_home: Path, digest: str) -> bytes | None:
    """段或索引故障时仍尝试旧副本；两处均不可用时保留真实错误供归档重试。"""
    packed_error = None
    try:
        data = read_packed(owner_home, digest)
        if data is not None:
            return data
    except (OSError, ValueError, sqlite3.Error) as exc:
        packed_error = exc
    data = read_bytes_beneath(owner_home, _parts(digest))
    if data is not None and sha256_hex(data) != digest:
        raise ToolResultBodyCorrupt("工具结果老副本摘要不一致")
    if data is None and isinstance(packed_error, DamagedFrame):
        raise ToolResultBodyCorrupt(str(packed_error)) from packed_error
    if data is None and packed_error is not None:
        raise OSError("工具结果段不可读且缺少老副本") from packed_error
    return data


def tool_result_body_present(owner_home: Path, digest: str) -> bool:
    # 缺失补封的预检仅查索引/文件元数据；实际归档仍需验证段头、正文和摘要。
    if indexed_or_uncertain(owner_home, digest):
        return True
    try:
        return stat.S_ISREG(owner_home.joinpath(*_parts(digest)).lstat().st_mode)
    except OSError:
        return False


def _restore(result: dict, receipt: dict, owner_home: Path) -> str:
    ref = receipt.get("ref")
    digest = ref[7:] if isinstance(ref, str) and ref.startswith("sha256:") else ""
    fields = receipt.get("fields")
    if (not _DIGEST.fullmatch(digest) or type(receipt.get("bytes")) is not int
            or not isinstance(fields, list) or not fields or any(key not in _FIELDS for key in fields)):
        return "invalid_receipt"
    try:
        data = read_tool_result_body(owner_home, digest)
    except ToolResultBodyCorrupt:
        return "corrupt"
    except OSError:
        return "unreadable"
    if data is None:
        return "missing"
    if len(data) != receipt["bytes"]:
        return "corrupt"
    try:
        body = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        return "corrupt"
    if not isinstance(body, dict) or sorted(body) != sorted(fields):
        return "corrupt"
    result.update(body)
    return ""


# LLM: 还原成功时与外置前的结果逐字段相同（回执键去掉）；失败时 output 是带摘录的占位说明、result_envelope 只含
#   externalized_unavailable，回执保留，ok/effect_outcome/handler_executed 等原样——重放得到“成功但正文不可用”，不会重做。
# 函数用途: 按回执还原外置字段；没有回执的结果原样返回。
def rehydrate_tool_result(result: Any, owner_home: str | Path) -> Any:
    receipt = result.get("externalized") if isinstance(result, dict) else None
    if not isinstance(receipt, dict):
        return result
    restored = dict(result)
    reason = _restore(restored, receipt, Path(owner_home))
    if not reason:
        restored.pop("externalized", None)
        return restored
    preview = receipt.get("preview") if isinstance(receipt.get("preview"), str) else ""
    restored["output"] = (
        f"[工具原输出已外置保存，但现在无法读取（{reason}，{receipt.get('ref')}，{receipt.get('bytes')} 字节）；"
        "这次操作的成败与副作用事实不变，不要据此重复执行。下面是开头摘录]\n" + preview
    )
    restored["result_envelope"] = {"externalized_unavailable": {
        "reason": reason, "ref": receipt.get("ref"), "bytes": receipt.get("bytes")}}
    if "redacted_input" in (receipt.get("fields") or ()):
        restored["redacted_input"] = {}
    return restored


# LLM: runtime.db 位于 owner home 根；没有库路径的替身仓库（测试或旧调用方）不还原，结果原样返回。
# 函数用途: 按仓库所在 owner home 还原结果里的外置字段。
def rehydrate_repository_result(repo: Any, result: Any) -> Any:
    db_path = getattr(repo, "db_path", None)
    return rehydrate_tool_result(result, Path(db_path).parent) if db_path else result


def _ref_table_present(conn) -> bool:
    return main_table_exists(conn, "tool_operation_result_blobs")


def _chunks(values: tuple, size: int = 500):
    for start in range(0, len(values), size):
        yield values[start:start + size]


# LLM: 与改写或删除结果的语句同事务调用：引用移进待回收队列（记下成为孤儿的时刻）再删掉，清扫按队列回收，量与新增孤儿
#   成正比，不必每次扫全目录。引用表还没建（存量库尚未经普通仓库升级）时没有可删的引用。
# 函数用途: 结果被瘦身、删除或替换后，撤掉这些操作的 blob 引用并把 blob 记为待回收。
def forget_tool_result_blobs(conn, operation_ids, *, now: float | None = None) -> None:
    ids = tuple(dict.fromkeys(str(value) for value in operation_ids))
    if not ids or not _ref_table_present(conn):
        return
    current = time.time() if now is None else float(now)
    for chunk in _chunks(ids):
        slots = ",".join("?" for _ in chunk)
        conn.execute(
            "INSERT INTO tool_operation_result_blob_orphans(blob_ref, orphaned_at) "
            f"SELECT blob_ref, ? FROM tool_operation_result_blobs WHERE operation_id IN ({slots}) "
            "ON CONFLICT(blob_ref) DO UPDATE SET orphaned_at=MAX(orphaned_at, excluded.orphaned_at)",
            (current, *chunk))
        conn.execute(f"DELETE FROM tool_operation_result_blobs WHERE operation_id IN ({slots})", chunk)


def _referenced(conn, refs) -> set[str]:
    found = set()
    for chunk in _chunks(tuple(refs)):
        found.update(row[0] for row in conn.execute(
            f"SELECT DISTINCT blob_ref FROM tool_operation_result_blobs WHERE blob_ref IN ({','.join('?' for _ in chunk)})",
            chunk).fetchall())
    return found


def _unlink_stale(home: Path, digest: str, cutoff: float, *,
                  unlink_grace_seconds: float | None = None, unlink_guard=None) -> tuple[bool, int, float | None]:
    """返回 (是否删掉, 释放字节, 宽限期内的 mtime)：mtime 仍在宽限期内（刚写入或刚被复用）时不删并带回该 mtime，
    已不在返回 (False, 0, None)，删掉返回 (True, 字节数, None)。"""
    return unlink_expired_legacy(home, digest, cutoff, cutoff + TOOL_RESULT_BLOB_GRACE_SECONDS,
                                 unlink_grace_seconds=unlink_grace_seconds, unlink_guard=unlink_guard)


# LLM: 候选查询、分片目录枚举、分片跨进程锁下的引用复查与 lstat/unlink 均在 BEGIN IMMEDIATE 写锁之外执行；
#   分片锁内绝不发起 BEGIN IMMEDIATE（只做只读 SELECT 复查，维持单一锁序），释放分片锁后再开亚毫秒级写事务更新
#   或出队孤儿行（若调用方已在外部开启写事务，则保持原事务边界）。引用表缺失时一个都不删。游标=轮次*256+分片。
# 函数用途: 回收一批无引用的过期 blob，返回 (游标, 待回收队列是否已清空, 检查数, 删除数, 释放字节)。
def sweep_tool_result_blobs(
    conn, owner_home: str | Path, *, cursor: int, max_files: int, now: float,
    unlink_grace_seconds: float | None = None,
    unlink_guard: Callable[[float], AbstractContextManager[bool]] | None = None,
) -> tuple[int, bool, int, int, int]:
    validate_unlink_grace(unlink_grace_seconds)
    if not _ref_table_present(conn):
        return cursor, True, 0, 0, 0
    if conn.in_transaction:
        return cursor, False, 0, 0, 0
    home, cutoff = Path(owner_home), now - TOOL_RESULT_BLOB_GRACE_SECONDS
    queue = [row[0] for row in conn.execute(
        "SELECT blob_ref FROM tool_operation_result_blob_orphans WHERE orphaned_at < ? "
        "ORDER BY orphaned_at, blob_ref LIMIT ?", (cutoff, max_files)).fetchall()]
    complete, items, deleted, released = len(queue) < max_files, 0, 0, 0
    referenced = _referenced(conn, queue)
    refreshed_updates: list[tuple[float, str]] = []
    queue_deletes: list[tuple[str]] = []
    root_exists = tool_result_blob_root(home).is_dir()
    queued_by_shard: dict[str, list[tuple[str, str]]] = {}
    for ref in queue:
        items += 1
        digest = ref[7:] if ref.startswith("sha256:") else ""
        if ref in referenced or not _DIGEST.fullmatch(digest) or not root_exists:
            queue_deletes.append((ref,))
        else:
            queued_by_shard.setdefault(digest[:2], []).append((ref, digest))
    for shard_hex, entries in queued_by_shard.items():
        if not (tool_result_blob_root(home) / shard_hex).is_dir():
            queue_deletes.extend((ref,) for ref, _ in entries)
            continue
        with _blob_shard_lock(home, shard_hex):
            live_refs = _referenced(conn, [ref for ref, _ in entries])
            for ref, digest in entries:
                if ref in live_refs:
                    queue_deletes.append((ref,))
                    continue
                removed, size, refreshed = _unlink_stale(home, digest, cutoff,
                                                         unlink_grace_seconds=unlink_grace_seconds,
                                                         unlink_guard=unlink_guard)
                if refreshed is not None:
                    # 双轨审查 D-P1-4：宽限期内被复用刷新了 mtime（复用方可能还没提交引用）。入队时刻顺延到该 mtime，
                    #   让它离开队首，宽限期满后再判；不顺延就一直排在队首，占满每片额度，后面的孤儿与分片清扫都轮不到。
                    refreshed_updates.append((min(refreshed, now), ref))
                    continue
                deleted, released = deleted + removed, released + size
                queue_deletes.append((ref,))
    budget = max_files - items
    if budget > 0:
        shard = cursor % 256
        names = legacy_sweep_page(home, shard, budget)
        items += len(names)
        if names:
            referenced = _referenced(conn, ["sha256:" + name[:-5] for name in names])
            candidates = [name[:-5] for name in names if "sha256:" + name[:-5] not in referenced]
            if candidates:
                with _blob_shard_lock(home, f"{shard:02x}"):
                    live_refs = _referenced(conn, ["sha256:" + digest for digest in candidates])
                    for digest in candidates:
                        if "sha256:" + digest in live_refs:
                            continue
                        removed, size, _refreshed = _unlink_stale(home, digest, cutoff,
                                                                 unlink_grace_seconds=unlink_grace_seconds,
                                                                 unlink_guard=unlink_guard)
                        deleted, released = deleted + removed, released + size
        cursor += 1
    if refreshed_updates or queue_deletes:
        owns_tx = not getattr(conn, "in_transaction", False)
        if owns_tx:
            conn.execute("BEGIN IMMEDIATE")
        try:
            if refreshed_updates:
                conn.executemany(
                    "UPDATE tool_operation_result_blob_orphans SET orphaned_at=MAX(orphaned_at, ?) "
                    "WHERE blob_ref=?",
                    refreshed_updates,
                )
            if queue_deletes:
                conn.executemany(
                    "DELETE FROM tool_operation_result_blob_orphans WHERE blob_ref=?",
                    queue_deletes,
                )
            if owns_tx:
                conn.commit()
        except BaseException:
            if owns_tx and getattr(conn, "in_transaction", False):
                conn.rollback()
            raise
    checked, removed, size = sweep_segment(conn, home, cutoff, now, max_files - items)
    return cursor, complete and not checked, items + checked, deleted + removed, released + size


_SCHEMA = """
CREATE TABLE segments(segment TEXT PRIMARY KEY, bucket TEXT NOT NULL, end_pos INTEGER NOT NULL,
                      last_use REAL NOT NULL, scan_offset INTEGER NOT NULL DEFAULT -1, retiring INTEGER NOT NULL DEFAULT 0);
CREATE INDEX segment_bucket ON segments(bucket);
CREATE INDEX segment_expiry ON segments(last_use);
CREATE TABLE blobs(sha256 TEXT PRIMARY KEY, original_relpath TEXT NOT NULL, segment TEXT NOT NULL,
                   frame_start INTEGER NOT NULL, offset INTEGER NOT NULL, length INTEGER NOT NULL,
                   packed_at REAL NOT NULL, legacy_at REAL);
CREATE INDEX blob_location ON blobs(segment,offset);
CREATE INDEX legacy_due ON blobs(legacy_at,sha256) WHERE legacy_at IS NOT NULL;
CREATE TABLE sweep(shard INTEGER PRIMARY KEY, cursor TEXT NOT NULL);
CREATE TABLE migration(id INTEGER PRIMARY KEY CHECK(id=1), shard INTEGER NOT NULL, cursor TEXT NOT NULL,
                       grace REAL NOT NULL);
PRAGMA user_version=1;
"""
_ERRORS = (OSError, ValueError, sqlite3.Error)


def segment_lock(home, wait_check=None):
    return locked_private_directory(home, relative_parts=SEGMENTS, lock_name="writer.lock", wait_check=wait_check)


def legacy_lock(home, shard, wait_check=None):
    return locked_private_directory(home, relative_parts=(*ROOT, ".locks"), lock_name=shard + ".lock",
                                    wait_check=wait_check)


def _index_wait_seconds(deadline):
    return 1.0 if deadline is None else min(1.0, max(0.0, deadline - time.monotonic()))


def _check_slice_deadline(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("工具结果合包切片额度已用完")


def _refresh_index_busy_timeout(db, deadline):
    if deadline is not None:
        db.execute(f"PRAGMA busy_timeout={int(_index_wait_seconds(deadline) * 1000)}")


@contextmanager
def archive_result_reads(home):
    """只在本户这一片内持有只读目录和连接。让步、异常和正常交卷都在片末归还。"""
    with step_looks.one_step(), step_looks.managed_once(ExitStack) as held:
        step_looks.remember_record(archive_result_reads, home.absolute(), held)
        yield


@contextmanager
def _index(home, *, write=False, deadline=None):
    _check_slice_deadline(deadline)
    path = home.absolute().joinpath(*SEGMENTS, "index.sqlite3")
    held = None if write else step_looks.known_record(archive_result_reads, home.absolute())
    with (ExitStack() if held is None else nullcontext(held)) as resources:
        def directory():
            return resources.enter_context(_projection_directory(path, read_only=True))

        parent, verify = directory() if held is None else step_looks.once((_index, path), directory)
        if held is not None:
            verify()
        _verify_sidefiles(path, transient_unlinked=True)
        if _regular_identity(path, require_owner=True) is None:
            with os.scandir(path.parent if parent is None else parent) as entries:
                if any(_SEGMENT.fullmatch(entry.name) for entry in entries):
                    raise DamagedFrame("工具结果索引缺失，请从段展开并恢复索引")
            if write:
                _check_slice_deadline(deadline)
                ensure_private_sqlite_birth(path, parent_fd=parent)
        identity = _regular_identity(path, require_owner=True)
        if identity is None:
            raise FileNotFoundError(path)
        mode = "rw" if write else "ro"

        def verify_identity():
            verify()
            if _regular_identity(path, require_owner=True) != identity:
                raise OSError("工具结果索引已被替换")

        def before_connect():
            # 容量等待期间目录或辅助文件可能变化，实际打开前按原身份再核验。
            verify_identity()
            _verify_sidefiles(path, transient_unlinked=True)
            _check_slice_deadline(deadline)

        def connect():
            return open_budgeted_sqlite(
                path, path.as_uri() + "?mode=" + mode, uri=True, timeout=_index_wait_seconds(deadline),
                before_connect=before_connect, isolation_level="" if held is None else None,
                factory=sqlite3.Connection if held is None else TrackedSQLiteConnection,
            )

        def check_readable():
            if not os.access(path, os.R_OK):
                raise PermissionError(f"工具结果索引不可读：{path}")

        lease = closing(connect()) if held is None else step_budgeted_read(path, connect, verify=check_readable)
        with lease as db:
            verify_identity()
            _check_slice_deadline(deadline)
            _refresh_index_busy_timeout(db, deadline)
            db.row_factory = sqlite3.Row
            if write:
                db.execute(f"PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    with os.scandir(path.parent if parent is None else parent) as entries:
                        if any(_SEGMENT.fullmatch(entry.name) for entry in entries):
                            raise DamagedFrame("工具结果段已有正文但索引未初始化，请从段展开")
                    _check_slice_deadline(deadline)
                    _refresh_index_busy_timeout(db, deadline)
                    db.execute("PRAGMA auto_vacuum=INCREMENTAL")
                    db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + "COMMIT;")
                elif version != 1:
                    raise ValueError("工具结果段索引版本不受支持")
            _check_slice_deadline(deadline)
            yield db


def _open_read(home, parts):
    if os.name != "nt":
        return open_readonly_file_beneath(home, parts)
    path = home.absolute().joinpath(*parts)
    with _portable_read_directory(path) as (_, verify):
        identity = _regular_identity(path)
        if identity is None:
            raise FileNotFoundError(path)
        fd = os.open(path, os.O_RDONLY | os.O_BINARY)
        try:
            info = os.fstat(fd)
            verify()
            if info.st_nlink != 1 or identity != (info.st_dev, info.st_ino) or _regular_identity(path) != identity:
                raise OSError("工具结果正文在打开期间被更改")
            return fd
        except BaseException:
            os.close(fd)
            raise


def _unlink_checked(home, parts, stamp):
    if os.name == "nt":
        path = home.absolute().joinpath(*parts)
        with _portable_read_directory(path) as (_, verify):
            if file_stamp(file_identity_snapshot(path)[0]) != stamp:
                raise OSError("工具结果在删除前被更改")
            verify()
            path.unlink()
        return
    parent = open_directory_beneath(home, parts[:-1])
    try:
        unlink_verified_leaf(parent, parts[-1], stamp, changed=OSError("工具结果在删除前被更改"))
    finally:
        os.close(parent)


def _read_row(home, row):
    with os.fdopen(_open_read(home, _segment_parts(row["segment"])), "rb") as stream:
        stream.seek(row["frame_start"])
        hdr = _read_header(stream)
        if (hdr != _header(row["sha256"], row["length"], row["packed_at"]) or stream.tell() != row["offset"]
                or hdr["original_relpath"] != row["original_relpath"]):
            raise DamagedFrame("工具结果索引与段头不一致")
        data = stream.read(row["length"])
        if len(data) != row["length"] or sha256_hex(data) != row["sha256"]:
            raise DamagedFrame("工具结果段正文摘要不一致")
        return data


def read_packed(home, digest):
    try:
        with _index(home) as db:
            row = db.execute("SELECT * FROM blobs WHERE sha256=?", (digest,)).fetchone()
    except FileNotFoundError:
        return None
    if row is None:
        return None
    try:
        return _read_row(home, row)
    except FileNotFoundError as exc:
        raise DamagedFrame("工具结果索引指向缺失的段") from exc


def indexed_or_uncertain(home, digest):
    """已接管的老副本只由迁移器复核后删除；索引异常时保留。"""
    try:
        with _index(home) as db:
            return db.execute("SELECT 1 FROM blobs WHERE sha256=?", (digest,)).fetchone() is not None
    except FileNotFoundError:
        return False
    except _ERRORS:
        return True


def _append(home, db, digest, data, now, bucket, max_bytes, legacy, *, deadline=None):
    hdr = _header(digest, len(data), now)
    prefix = encode_json_frame(hdr)
    size = len(prefix) + len(data)
    last = db.execute("SELECT segment,end_pos FROM segments WHERE bucket=? AND retiring=0 ORDER BY rowid DESC LIMIT 1",
                      (bucket,)).fetchone()
    # 单条大于上限时独占一段，保持原始正文连续可独立展开。
    # 崩溃可能留下未发表的完整帧或半帧。保留原段供离线恢复，后续写入从独立新段开始。
    fd = None
    if last and last["end_pos"] + size <= max_bytes:
        name = last["segment"]
        parts = _segment_parts(name)
        try:
            read_fd = _open_read(home, parts)
        except FileNotFoundError:
            pass
        else:
            os.close(read_fd)
            fd = open_private_lock_beneath(home, parts)
            if os.fstat(fd).st_size != last["end_pos"]:
                os.close(fd)
                fd = None
    new = fd is None
    if new:
        name = segment_name(bucket, ".pack")
        fd = open_private_lock_beneath(home, _segment_parts(name), exclusive=True)
    with os.fdopen(fd, "r+b") as stream:
        start = stream.seek(0, os.SEEK_END)
        write_frame_chunks(stream, (prefix, data))
    if new and os.name != "nt":
        sync_directory(home, SEGMENTS)
    _refresh_index_busy_timeout(db, deadline)
    with db:
        if new:
            db.execute("INSERT INTO segments(segment,bucket,end_pos,last_use) VALUES(?,?,?,?)",
                       (name, bucket, size, now))
        else:
            db.execute("UPDATE segments SET end_pos=?,last_use=MAX(last_use,?),scan_offset=-1 WHERE segment=?",
                       (start + size, now, name))
        db.execute("INSERT OR REPLACE INTO blobs VALUES(?,?,?,?,?,?,?,?)",
                   (digest, hdr["original_relpath"], name, start, start + len(prefix), len(data), now,
                    now if legacy else None))
        _refresh_index_busy_timeout(db, deadline)


def _store(home, db, digest, data, now, bucket, max_bytes, *, legacy, deadline=None, scan=None):
    if sha256_hex(data) != digest:
        raise ValueError("工具结果源文件摘要不一致")
    _refresh_index_busy_timeout(db, deadline)
    row = db.execute("SELECT b.* FROM blobs b JOIN segments s USING(segment) WHERE b.sha256=? AND s.retiring=0",
                     (digest,)).fetchone()
    if row is not None:
        try:
            if scan is not None:
                scan.watch(home.joinpath(*_segment_parts(row["segment"])))
            _read_row(home, row)
        except (FileNotFoundError, DamagedFrame):
            pass
        else:
            _refresh_index_busy_timeout(db, deadline)
            with db:
                if legacy:
                    if row["legacy_at"] is None:
                        db.execute("UPDATE blobs SET legacy_at=? WHERE sha256=?", (now, digest))
                        db.execute("UPDATE segments SET last_use=MAX(last_use,?),scan_offset=-1 WHERE segment=?",
                                   (now, row["segment"]))
                        _refresh_index_busy_timeout(db, deadline)
                    return False
                db.execute("UPDATE segments SET last_use=MAX(last_use,?),scan_offset=-1 WHERE segment=?",
                           (now, row["segment"]))
            return False
    _refresh_index_busy_timeout(db, deadline)
    _append(home, db, digest, data, now, bucket, max_bytes, legacy, deadline=deadline)
    return True


def store_under_segment_lock(home, digest, data, *, period, max_bytes):
    now = time.time()
    bucket = cold_segment_bucket(period, now)
    if max_bytes <= 0:
        raise ValueError("段大小应为正数")
    with _index(home, write=True) as db:
        _store(home, db, digest, data, now, bucket, max_bytes, legacy=False)


def pin_prepared(home, digest):
    """已持 runtime 写事务的旧直调方仅续期已发表位置，不反向获取文件锁。"""
    with _index(home, write=True) as db, db:
        changed = db.execute("UPDATE segments SET last_use=MAX(last_use,?),scan_offset=-1 WHERE retiring=0 AND segment="
                             "(SELECT segment FROM blobs WHERE sha256=?)", (time.time(), digest)).rowcount
        if not changed:
            raise ValueError("请先在 runtime 写事务外写入工具结果正文，再登记引用")


class _WriterBusy(TimeoutError):
    """让出前台段写，保留本条游标供下一片继续。"""


@contextmanager
def _try_file_lock(home, parts, busy=BlockingIOError):
    # 和前台/旧版使用同一个永久锁 inode。只把内核实际报告的争用当作忙，
    # 避免线程被抢占或打开锁文件耗时导致把本可处理的条目误报为活跃。
    fd = open_private_lock_beneath(home, parts)
    try:
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            raise busy("工具结果文件锁忙碌") from exc
        yield
    finally:
        os.close(fd)


@contextmanager
def _locked_source(home, digest):
    with (_try_file_lock(home, (*ROOT, ".locks", digest[:2] + ".lock")),
          os.fdopen(_open_read(home, legacy_parts(digest)), "rb") as source):
        if fcntl is not None:
            fcntl.flock(source, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield source


def _discover(home, db, shard, cursor, now, bucket, max_bytes, facts, *, deadline, scan):
    label = f"{shard:02x}"
    scan.watch(home.joinpath(*ROOT, label), parent_tracked=True)
    try:
        names, cursor, done = directory_page(home, (*ROOT, label), cursor, 1, require_dir_fd=False)
    except OSError:
        facts["skipped"] += 1
        return shard + 1, {}
    for name in names:
        facts["scanned"] += 1
        digest = name.removesuffix(".json")
        if name != digest + ".json" or not digest.startswith(label) or not _DIGEST.fullmatch(digest):
            continue
        try:
            with _locked_source(home, digest) as source:
                data = source.read()
                with _try_file_lock(home, (*SEGMENTS, "writer.lock"), _WriterBusy):
                    fresh = _store(home, db, digest, data, now, bucket, max_bytes, legacy=True, deadline=deadline, scan=scan)
                # 已逐帧核实的同摘要副本不再逐件占用跨页证明。新名字看分片，段仍逐个监视，到期删除仍重读两份。
                if fresh or scan.sweep is None:
                    scan.watch(home.joinpath(*legacy_parts(digest)))
            facts["packed"] += fresh
        except _WriterBusy:
            raise
        except _ERRORS as exc:
            if classify_sqlite_operational_error(exc) == "bounded_backoff":
                raise
            facts["skipped"] += 1
    return (shard + 1, {}) if done else (shard, cursor)


def _unlink_verified_copy(home, row, source, unlink_guard=None):
    digest = row["sha256"]
    before = file_stamp(os.fstat(source.fileno()))
    if hashlib.file_digest(source, "sha256").hexdigest() != digest:
        raise DamagedFrame("老正文摘要不符，保留原件")
    _read_row(home, row)
    # 已有原生段时，旧文件后来才进入迁移；它仍须获得完整冷静期。
    sealed_at = max(row["packed_at"], row["legacy_at"])
    with unlink_permission(unlink_guard, sealed_at) as allowed:
        if not allowed:
            return None
        if os.name == "nt":
            source.close()
        _unlink_checked(home, legacy_parts(digest), before)
    return before[2]


def _remove_due(home, db, row, unlink_guard, *, deadline):
    with _locked_source(home, row["sha256"]) as source, _try_file_lock(home, (*SEGMENTS, "writer.lock"), _WriterBusy):
        _refresh_index_busy_timeout(db, deadline)
        current = db.execute(
            "SELECT b.* FROM blobs b JOIN segments s USING(segment) WHERE b.sha256=? AND s.retiring=0",
            (row["sha256"],),
        ).fetchone()
        if current != row:
            return False
        if _unlink_verified_copy(home, row, source, unlink_guard) is None:
            return False
        _refresh_index_busy_timeout(db, deadline)
        with db:
            db.execute("UPDATE blobs SET legacy_at=NULL WHERE sha256=?", (row["sha256"],))
            _refresh_index_busy_timeout(db, deadline)
        return True


def _expire(home, db, cursor, cutoff, facts, unlink_guard, *, deadline, active_shard):
    _refresh_index_busy_timeout(db, deadline)
    row = db.execute("SELECT * FROM blobs WHERE legacy_at<=? AND packed_at<=? AND (legacy_at,sha256)>(?,?) "
                     "ORDER BY legacy_at,sha256 LIMIT 1",
                     (cutoff, cutoff, cursor.get("at", -1e100), cursor.get("digest", ""))).fetchone()
    # 删除会移动目录枚举偏移。遇到正在枚举的分片就暂停本页，不能把游标推进到它之后。
    if row is None or row["sha256"][:2] == active_shard:
        return None
    facts["scanned"] += 1
    successor = {"at": row["legacy_at"], "digest": row["sha256"]}
    try:
        if _remove_due(home, db, row, unlink_guard, deadline=deadline):
            facts["unlinked"] += 1
        else:
            facts["skipped"] += 1
    except _WriterBusy:
        raise
    except FileNotFoundError:
        # unlink 成功后、清除索引标记前断电，下一轮确认原件已消失即可收尾。
        if os.path.lexists(home.joinpath(*legacy_parts(row["sha256"]))):
            facts["skipped"] += 1
            return successor
        _refresh_index_busy_timeout(db, deadline)
        with db:
            db.execute("UPDATE blobs SET legacy_at=NULL WHERE sha256=? AND segment=? AND legacy_at=?",
                       (row["sha256"], row["segment"], row["legacy_at"]))
            _refresh_index_busy_timeout(db, deadline)
    except _ERRORS as exc:
        if classify_sqlite_operational_error(exc) == "bounded_backoff":
            raise
        facts["skipped"] += 1
    return successor


def _confirm_shard_root(scan, home, deadline, scanned, *, resumed):
    # 首件合包可能在续页才创建 .locks。先核对页间的根代次，再核对从第 0 片至今
    # 访问过的每个分片（含不存在的）。来源变更、前缀缺失或预算不足都不前移根代次。
    root = os.fspath(home.joinpath(*ROOT))
    before = scan.stamps.get(root)
    prefix = scan.sweep.sources if resumed else {}
    if resumed and (not scan.sweep.valid or prefix.get(root) != before):
        return
    try:
        current = scan._stamp(root)
        if not before or not current or current == before or before[:2] != current[:2]:
            return
        if not stat.S_ISDIR(home.joinpath(*ROOT, ".locks").lstat().st_mode):
            return
        for shard in range(scanned):
            path = os.path.join(root, f"{shard:02x}")
            if time.monotonic() >= deadline or scan.stamps.get(path, prefix.get(path)) != scan._stamp(path):
                return
        if resumed:
            prefix[root] = current
        scan.stamps[root] = current
    except OSError:
        scan.overflow = True


def compact_legacy_tool_result_blobs_slice(owner_home: Path, *, max_entries: int = 128, max_ms: int = 75,
                                          period: str = "day", max_bytes: int = MAX_BYTES,
                                          unlink_grace_seconds: float = 7 * 86400, now: float | None = None,
                                          allow_unlink: bool = True, idle_sweep=None,
                                          unlink_guard: Callable[[float], AbstractContextManager[bool]] | None = None) -> dict:
    home = Path(owner_home)
    now = time.time() if now is None else float(now)
    bucket = cold_segment_bucket(period, now)
    if max_bytes <= 0 or not math.isfinite(unlink_grace_seconds) or unlink_grace_seconds < 0:
        raise ValueError("请指定正段大小和有限非负冷静期")
    facts = dict(scanned=0, packed=0, unlinked=0, skipped=0, complete=False)
    deadline = time.monotonic() + max_ms / 1000

    def check():
        _check_slice_deadline(deadline)

    if not home.joinpath(*ROOT).is_dir():
        return {**facts, "complete": True}
    if max_entries <= 0 or max_ms <= 0:
        return facts
    scan = IdleStorageScan(home.joinpath(*SEGMENTS, "index.sqlite3"), (unlink_grace_seconds, allow_unlink),
                           sweep=idle_sweep)
    if scan.unchanged(now):
        return {**facts, "complete": True}
    try:
        with locked_private_directory(home, relative_parts=SEGMENTS, lock_name="migration.lock", wait_check=check):
            with segment_lock(home, check), _index(home, write=True, deadline=deadline) as db:
                _refresh_index_busy_timeout(db, deadline)
                row = db.execute("SELECT shard,cursor,grace FROM migration WHERE id=1").fetchone()
                if row is None or row["grace"] != unlink_grace_seconds:
                    _refresh_index_busy_timeout(db, deadline)
                    with db:
                        db.execute("INSERT INTO migration VALUES(1,0,'{}',?) ON CONFLICT(id) DO UPDATE "
                                   "SET grace=excluded.grace", (unlink_grace_seconds,))
                        _refresh_index_busy_timeout(db, deadline)
            scan.watch(home.joinpath(*ROOT))
            # 已观察根目录的代次。只在一页确实列完时合并缺席分片，未读完仍逐个核对。
            names, _, listed = directory_page(home, ROOT, {}, min(max_entries, 256),
                                              require_dir_fd=False, deadline=deadline)
            present = {name.casefold() for name in names} if listed else None
            # 只接受本页首次打开分片锁带来的目录变化，不为已有锁目录的普通写入放宽判定。
            try:
                first_lock = idle_sweep is not None and scan._stamp(home.joinpath(*ROOT, ".locks")) is None
            except OSError:
                first_lock = False
            start = (row[0], row[1]) if row else (0, "{}")
            shard, cursor = start[0], json.loads(start[1])
            scan.valid &= start == (0, "{}")
            with _index(home, write=True, deadline=deadline) as db:
                # 沿用旧版两种游标的字段。目录分页只读自己的续点，到期页与末尾清理共用同一索引位置。
                due = {key: cursor.pop(key) for key in ("at", "digest") if key in cursor}
                due_limit = max_entries // 2 if allow_unlink else 0
                due_until = (time.monotonic() + deadline) / 2
                while facts["scanned"] < max_entries and time.monotonic() < deadline:
                    try:
                        # 发现期间每片最多用前半预算回收，剩余预算始终留给目录推进。
                        if shard < 256 and (facts["scanned"] >= due_limit or time.monotonic() >= due_until):
                            if present is not None and not cursor and f"{shard:02x}" not in present:
                                shard += 1
                                continue
                            shard, cursor = _discover(home, db, shard, cursor, now, bucket, max_bytes, facts,
                                                      deadline=deadline, scan=scan)
                            continue
                        successor = (_expire(home, db, due, now - unlink_grace_seconds, facts, unlink_guard,
                                             deadline=deadline, active_shard=f"{shard:02x}" if cursor else "")
                                     if allow_unlink else None)
                        if successor is not None:
                            due = successor
                        elif shard < 256:
                            due_limit = 0
                        else:
                            shard, cursor, due = 0, {}, {}
                            facts["complete"] = True
                            break
                    except _WriterBusy:
                        facts["deferred_reason"] = "busy"
                        break
                    except sqlite3.Error as exc:
                        if classify_sqlite_operational_error(exc) != "bounded_backoff":
                            raise
                        facts["deferred_reason"] = "busy"
                        break
                # 切片到期也尝试发表已完成的游标，超预算时无等待。
                saved = shard, json.dumps(cursor | due)
                if saved != start:
                    _refresh_index_busy_timeout(db, deadline)
                    with db:
                        db.execute("UPDATE migration SET shard=?,cursor=? WHERE id=1", saved)
                        _refresh_index_busy_timeout(db, deadline)
                settled = not (facts["skipped"] or facts["unlinked"] or facts.get("deferred_reason"))
                reusable = scan.valid and saved == start and not facts["packed"]
                due_at = None
                if facts["complete"] and settled and (idle_sweep is not None or reusable):
                    # legacy_at 不晚于有效删除基准，提前复查也不能越过删除门。
                    _refresh_index_busy_timeout(db, deadline)
                    first = db.execute("SELECT legacy_at FROM blobs WHERE legacy_at IS NOT NULL "
                                       "ORDER BY legacy_at,sha256 LIMIT 1").fetchone()
                    due_at = first[0] + unlink_grace_seconds if first and allow_unlink else None
                    if reusable:
                        scan.remember(due_at if due_at is not None else math.inf)
                if idle_sweep is not None and settled:
                    if facts["packed"] and first_lock:
                        scanned = 256 if facts["complete"] else min(256, shard + bool(cursor))
                        _confirm_shard_root(scan, home, deadline, scanned, resumed=start != (0, "{}"))
                    idle_sweep.page(scan, None if start == (0, "{}") else start,
                                    None if facts["complete"] else saved, due_at)
    except TimeoutError:
        facts.update(complete=False, deferred_reason="budget_exhausted")
    except _ERRORS as exc:
        if classify_sqlite_operational_error(exc) == "bounded_backoff":
            facts.update(complete=False, deferred_reason="busy")
        else:
            facts["error"] = {"code": "TOOL_RESULT_PACK_INDEX_UNAVAILABLE", "reason": str(exc),
                              "next_action": "检查段索引及目录权限后重试；需要恢复旧布局时从段展开正文"}
    return facts


def unpack_segments_to_legacy(owner_home: Path, *, since_ts: float | None = None) -> dict:
    home = Path(owner_home)
    if since_ts is not None and not math.isfinite(since_ts):
        raise ValueError("展开起点应为有限时间戳")
    facts = dict(restored=0, existing=0, skipped=0, conflicts=0)
    try:
        directory = (home.joinpath(*SEGMENTS) if os.name == "nt" else open_directory_beneath(home, SEGMENTS))
        if os.name == "nt" and not directory.is_dir():
            return facts
    except FileNotFoundError:
        return facts

    def restore_segment(name: str) -> None:
        with os.fdopen(_open_read(home, _segment_parts(name)), "rb") as stream:
            while (hdr := _read_header(stream)) is not None:
                if since_ts is not None and hdr["packed_at"] < since_ts:
                    stream.seek(hdr["length"], os.SEEK_CUR)
                    continue
                data = stream.read(hdr["length"])
                digest = hdr["sha256"]
                if sha256_hex(data) != digest:
                    facts["skipped"] += 1
                    continue
                parts = tuple(hdr["original_relpath"].split("/"))
                try:
                    with legacy_lock(home, digest[:2]):
                        outcome = restore_missing_copy(
                            read_bytes_beneath(home, parts),
                            data,
                            lambda: write_bytes_atomic_beneath(home, parts, data),
                            unchanged="existing",
                        )
                        facts[outcome] += 1
                except OSError:
                    facts["skipped"] += 1

    def skip_damaged_segment(_name: str, _exc: Exception) -> None:
        facts["skipped"] += 1

    try:
        scan_segments(
            directory,
            lambda name: _SEGMENT.fullmatch(name) is not None,
            restore_segment,
            on_error=skip_damaged_segment,
            errors=(OSError, DamagedFrame),
        )
    finally:
        if isinstance(directory, int):
            os.close(directory)
    return facts


def legacy_sweep_page(home, shard, budget):
    parts = (*ROOT, f"{shard:02x}")
    if not home.joinpath(*parts).is_dir():
        return []
    with segment_lock(home), _index(home, write=True) as db:
        row = db.execute("SELECT cursor FROM sweep WHERE shard=?", (shard,)).fetchone()
        names, cursor, done = directory_page(home, parts, json.loads(row[0]) if row else {}, budget,
                                             require_dir_fd=False)
        with db:
            if done:
                db.execute("DELETE FROM sweep WHERE shard=?", (shard,))
            else:
                db.execute("INSERT OR REPLACE INTO sweep VALUES(?,?)", (shard, json.dumps(cursor)))
    return [name for name in names if name.startswith(parts[-1]) and name.endswith(".json")
            and _DIGEST.fullmatch(name[:-5])]


def validate_unlink_grace(seconds: float | None) -> None:
    if seconds is not None and (not math.isfinite(seconds) or seconds < 0):
        raise ValueError("工具结果冷静期须为有限非负秒数")


def unlink_expired_legacy(home, digest, cutoff, now, *, unlink_grace_seconds: float | None = None, unlink_guard=None):
    validate_unlink_grace(unlink_grace_seconds)
    # 保留通道也必须遵守迁移冷静期。即使 runtime.db 无引用，尚未合包的旧正文仍可回滚。
    try:
        with os.fdopen(_open_read(home, legacy_parts(digest)), "rb") as stream:
            info = os.fstat(stream.fileno())
            if info.st_mtime >= cutoff:
                return False, 0, info.st_mtime
            if fcntl is not None:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with _try_file_lock(home, (*SEGMENTS, "writer.lock")), _index(home, write=True) as db:
                grace = unlink_grace_seconds
                if grace is None:
                    policy = db.execute("SELECT grace FROM migration WHERE id=1").fetchone()
                    if policy is None:
                        return False, 0, None
                    grace = policy["grace"]
                row = db.execute("SELECT b.* FROM blobs b JOIN segments s USING(segment) "
                                 "WHERE b.sha256=? AND s.retiring=0 AND ? - MAX(b.packed_at,b.legacy_at) >= ?",
                                 (digest, now, grace)).fetchone()
                if row is None:
                    return False, 0, None
                size = _unlink_verified_copy(home, row, stream, unlink_guard)
                if size is None:
                    return False, 0, None
                with db:
                    db.execute("UPDATE blobs SET legacy_at=NULL WHERE sha256=?", (digest,))
                return True, size, None
    except _ERRORS:
        return False, 0, None


def sweep_segment(runtime, home, cutoff, now, budget):
    """按段内偏移分片复核。写入、复用和引用登记会使正在扫描的段从头复查。"""
    if budget <= 0 or runtime.in_transaction or not home.joinpath(*SEGMENTS, "index.sqlite3").is_file():
        return 0, 0, 0
    with segment_lock(home), _index(home, write=True) as db:
        candidate = db.execute("SELECT * FROM segments WHERE last_use<? ORDER BY last_use LIMIT 1",
                               (cutoff,)).fetchone()
        if not candidate:
            return 0, 0, 0
        name = candidate["segment"]
        if candidate["retiring"]:
            return _retire_segment(home, db, candidate, now, budget)
        rows = db.execute("SELECT sha256,offset,legacy_at FROM blobs WHERE segment=? AND offset>? "
                          "ORDER BY offset LIMIT ?", (name, candidate["scan_offset"], min(400, budget))).fetchall()
        if rows:
            refs = tuple("sha256:" + row["sha256"] for row in rows)
            slots = ",".join("?" for _ in refs)
            live = (any(row["legacy_at"] is not None and os.path.lexists(home.joinpath(*legacy_parts(row["sha256"])))
                        for row in rows)
                    or runtime.execute(f"SELECT 1 FROM tool_operation_result_blobs WHERE blob_ref IN ({slots}) LIMIT 1",
                                       refs).fetchone()
                    or runtime.execute(f"SELECT 1 FROM tool_operation_result_blob_orphans WHERE blob_ref IN ({slots}) "
                                       "AND orphaned_at>=? LIMIT 1", (*refs, cutoff)).fetchone())
            with db:
                # 兼容旧事务里的 pin_prepared。复用若先提交，此处条件失败，不能覆盖其续期。
                db.execute("UPDATE segments SET last_use=?,scan_offset=? WHERE segment=? AND last_use=? "
                           "AND scan_offset=?", (now if live else candidate["last_use"], -1 if live else rows[-1]["offset"],
                                                name, candidate["last_use"], candidate["scan_offset"]))
            return len(rows), 0, 0
        return _retire_segment(home, db, candidate, now, budget)


def _retire_segment(home, db, candidate, now, budget):
    name = candidate["segment"]
    parts = _segment_parts(name)
    if not candidate["retiring"]:
        with db:
            claimed = db.execute("UPDATE segments SET retiring=1 WHERE segment=? AND last_use=? AND scan_offset=?",
                                 (name, candidate["last_use"], candidate["scan_offset"])).rowcount
            if not claimed:
                return 0, 0, 0
    # 退役意图先提交；前台复用会写新段。文件 I/O 在事务外，异常退出可从意图重试。
    try:
        with os.fdopen(_open_read(home, parts), "rb") as stream:
            info = os.fstat(stream.fileno())
        if info.st_size != candidate["end_pos"]:
            with db:
                db.execute("UPDATE segments SET retiring=0,scan_offset=-1,last_use=? WHERE segment=?",
                           (now, name))
            return 1, 0, 0
        _unlink_checked(home, parts, file_stamp(info))
        size = info.st_size
    except FileNotFoundError:
        size = 0
    with db:
        count = db.execute("DELETE FROM blobs WHERE rowid IN (SELECT rowid FROM blobs WHERE segment=? LIMIT ?)",
                           (name, budget)).rowcount
        if not db.execute("SELECT 1 FROM blobs WHERE segment=? LIMIT 1", (name,)).fetchone():
            db.execute("DELETE FROM segments WHERE segment=?", (name,))
    db.execute("PRAGMA incremental_vacuum(8)")
    return max(1, count), int(size > 0), size
