"""离线副本的 1117 正文路径准备。原快照与已登记正文留在独立来源目录。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from contextlib import closing
from pathlib import Path
from types import EllipsisType

from ..common.nofollow_fs import (
    ensure_private_dir,
    open_directory_beneath,
    read_bytes_beneath,
    unlink_file_beneath,
    write_chunks_atomic_beneath,
)
from ..contracts.storage_lane_budget import (
    STORAGE_LANE_SLICE_BYTES,
    STORAGE_LANE_SLICE_ENTRIES,
    STORAGE_LANE_SLICE_MS,
)
from ..io.sqlite_pool import SQLITE_READ_CAPACITY_REASONS, open_budgeted_sqlite
from ..io.sqlite_probe import require_plain_sqlite_files
from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred
from .maintenance import (
    _FTS_SYNC_SINGLE_MAX_BYTES,
    _fts_downgrade_gate,
    _fts_downgrade_receipt,
    _fts_downgrade_step,
    _fts_job,
    _fts_transaction,
    _rebuild_db_identity,
    _rebuild_stat_generation,
)

_STATE_KEY = "fts_prepare_1117_flat"
_STATE_SCHEMA = "local_store_fts_flat_downgrade.v1"
_FIELDS = "rowid,id,content_path,content_hash"
_RESERVATIONS = ("files", ".fts-1117-name-claims")


class _FlatPreparationBlocked(ValueError):
    def __init__(
        self,
        code: str,
        next_action: str,
        *,
        required_bytes: int | EllipsisType = ...,
        limit_bytes: int | EllipsisType = ...,
    ) -> None:
        self.code = code
        self.next_action = next_action
        self.required_bytes = required_bytes
        self.limit_bytes = limit_bytes
        super().__init__(code)


def roots_overlap(left: Path, right: Path) -> bool:
    def identity(path):
        facts = path.stat()
        return facts.st_dev, facts.st_ino

    left, right = left.resolve(strict=True), right.resolve(strict=True)
    left_id, right_id = identity(left), identity(right)
    # 目录大小写别名或挂载别名不能把同一套正文误认成独立备份。
    return (any(identity(path) == left_id for path in (right, *right.parents))
            or any(identity(path) == right_id for path in (left, *left.parents)))


def _source_stamp(source: Path) -> list[int]:
    require_plain_sqlite_files(source, beneath=source.parent)
    for suffix in ("-wal", "-journal"):
        sidecar = source.with_name(source.name + suffix)
        if sidecar.exists() and sidecar.stat().st_size:
            raise ValueError("FTS_FLAT_SOURCE_NOT_CHECKPOINTED: close source writers and checkpoint the offline copy")
    return list(_rebuild_stat_generation(source.stat()))


def _flat_parts(identifier: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    if not isinstance(identifier, str) or identifier in ("", ".", "..") or any(
        char in identifier for char in ("/", "\\", "\x00")
    ):
        raise ValueError("FTS_FLAT_RECORD_ID_INVALID: require a canonical single-component record ID")
    leaf = identifier + ".txt"
    bucket = hashlib.sha256(identifier.encode()).hexdigest()[:2]
    return ("files", leaf), ("files", bucket, leaf)


def _read(root, parts, limit):
    return read_bytes_beneath(root, parts, max_bytes=limit, require_dir_fd=True)


def _save(conn, state):
    conn.execute("INSERT INTO metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (_STATE_KEY, json.dumps(state, sort_keys=True)))


def _job_stamp(job):
    return [job["generation"], job["epoch"], job["ack"], job["phase"]] if job is not None else None


def _valid_leaf_receipt(receipt):
    return receipt is None or (
        isinstance(receipt, list) and len(receipt) == 3 and type(receipt[0]) is int
        and isinstance(receipt[1], str) and isinstance(receipt[2], str)
        and re.fullmatch(r"[0-9a-f]{64}", receipt[2]) is not None
    )


def _read_state(conn, fixed):
    row = conn.execute("SELECT CASE WHEN length(CAST(value AS BLOB))<=? THEN value END "
                       "FROM metadata WHERE key=?", (STORAGE_LANE_SLICE_BYTES, _STATE_KEY)).fetchone()
    if row is None:
        return None
    state = json.loads(row[0])
    if (not isinstance(state, dict) or state.get("schema") != _STATE_SCHEMA or state.get("fixed") != fixed
            or state.get("phase") not in {"copying", "release", "inverse", "ready"}
            or not isinstance(state.get("job_id"), str)
            or not isinstance(state.get("stamp"), list)
            or state.get("cursor") is not None and type(state["cursor"]) is not int
            or not _valid_leaf_receipt(state.get("pending"))
            or not _valid_leaf_receipt(state.get("staged"))
            or not _valid_leaf_receipt(state.get("claim"))
            or state.get("release_cursor") is not None and type(state["release_cursor"]) is not int):
        raise ValueError("FTS_FLAT_STATE_CHANGED: use the same independent source, target and target interpreter")
    return state


def _check_job(conn, state):
    job = _fts_job(conn)
    if job is None or job["job_id"] != state["job_id"] or _job_stamp(job) != state["stamp"]:
        raise BlockingIOError("FTS_FLAT_JOB_CHANGED: source snapshot or destination writers changed; recreate offline target")
    return job


def _next_row(conn, cursor):
    sql = f"SELECT {_FIELDS} FROM records"
    if cursor is None:
        return conn.execute(sql + " ORDER BY rowid LIMIT 1").fetchone()
    return conn.execute(sql + " WHERE rowid>? ORDER BY rowid LIMIT 1", (cursor,)).fetchone()


def _initialize(conn, source_conn, fixed, expected_job_id):
    existing = _read_state(conn, fixed)
    if existing is not None:
        _check_job(conn, existing)
        if expected_job_id is not None and existing["job_id"] != expected_job_id:
            raise ValueError("FTS_FLAT_JOB_MISMATCH: use the receipt job_id for this copy")
        return existing
    job, source_job = _fts_job(conn), _fts_job(source_conn)
    if (job is None or job["phase"] == "complete" or job != source_job
            or expected_job_id is not None and job["job_id"] != expected_job_id):
        raise ValueError("FTS_FLAT_ACTIVE_CLONE_REQUIRED: use an exact offline copy of the same pending FTS job")
    # SQLite 的备份副本有新 inode；只在两库的持久任务原像完全相同时登记目标副本身份。
    conn.execute("UPDATE maintenance_fts_job SET identity=?,generation=generation+1 WHERE slot=1",
                 (json.dumps(fixed["target_identity"]),))
    state = {"schema": _STATE_SCHEMA, "fixed": fixed, "phase": "copying",
             "cursor": None, "pending": None, "staged": None, "claim": None, "release_cursor": None,
             "job_id": job["job_id"], "stamp": _job_stamp(_fts_job(conn))}
    _save(conn, state)
    return state


def _leaf_claim(row):
    rid, identifier = row[0], row[1]
    flat, _hashed = _flat_parts(identifier)
    digest = hashlib.sha256(identifier.encode("utf-8")).hexdigest()
    return (*_RESERVATIONS, flat[-1]), [rid, identifier, digest]


def _reserve_name(store, state, row):
    parts, claim = _leaf_claim(row)
    digest = claim[2].encode("ascii")
    current = read_bytes_beneath(store.root, parts, max_bytes=len(digest), require_dir_fd=True)
    complete = current == digest
    if not complete:
        if current is not None and (state["claim"] != claim or not digest.startswith(current)):
            raise _FlatPreparationBlocked(
                "FTS_FLAT_NAME_COLLISION", "保留两个原记录。目标文件系统把不同 ID 映射到同名正文，不能启动 1117。",
            )
        if state["claim"] is None:
            state = {**state, "claim": claim}
            _fts_transaction(store, lambda conn: _save(conn, state))
        elif state["claim"] != claim:
            raise ValueError("FTS_FLAT_CLAIM_CHANGED: verify the original staged record before continuing")
    ensure_private_dir(store.root.joinpath(*_RESERVATIONS), canonical_root=store.root)
    parent = open_directory_beneath(store.root, _RESERVATIONS[:-1], require_dir_fd=True)
    try:
        # 先保证占位目录在 files 下耐久，再承认其内的叶子。
        os.fsync(parent)
        directory = open_directory_beneath(store.root, _RESERVATIONS, require_dir_fd=True)
        try:
            if os.fstat(directory).st_dev != os.fstat(parent).st_dev:
                raise ValueError("FTS_FLAT_CLAIM_VOLUME: reservation directory is not on the target files volume")
            mode = os.O_CREAT | os.O_EXCL if current is None else 0
            descriptor = os.open(parts[-1], os.O_RDWR | os.O_NOFOLLOW | mode, 0o600, dir_fd=directory)
            with os.fdopen(descriptor, "r+b") as claim_file:
                info = os.fstat(claim_file.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or claim_file.read(len(digest) + 1) != (current or b"")):
                    raise BlockingIOError("FTS_FLAT_CLAIM_LEAF_CHANGED: preserve the original native claim")
                if not complete:
                    claim_file.seek(0)
                    claim_file.write(digest)
                    claim_file.truncate()
                    claim_file.flush()
                # 重开时读到完整正文并不证明上次的 fsync 已返回。
                os.fsync(claim_file.fileno())
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        os.close(parent)
    return state


def _release_names(store, state, max_rows, deadline):
    for _ in range(max_rows):
        with store._connection() as conn:
            _check_job(conn, state)
            row = _next_row(conn, state["release_cursor"])
        if row is None:
            break
        parts, claim = _leaf_claim(row)
        digest = claim[2].encode("ascii")
        existing = read_bytes_beneath(store.root, parts, max_bytes=len(digest), require_dir_fd=True)
        if existing not in (None, digest):
            raise ValueError("FTS_FLAT_CLAIM_RELEASE_MISMATCH: preserve and verify the name registry")
        if existing is not None:
            unlink_file_beneath(store.root, parts)
        state = {**state, "release_cursor": row[0]}
        _fts_transaction(store, lambda conn: _save(conn, state))
        if time.monotonic() >= deadline:
            return state
    else:
        return state
    parent = open_directory_beneath(store.root, _RESERVATIONS[:-1], require_dir_fd=True)
    try:
        try:
            os.rmdir(_RESERVATIONS[-1], dir_fd=parent)
        except FileNotFoundError:
            pass
        else:
            os.fsync(parent)
    finally:
        os.close(parent)
    state = {**state, "phase": "inverse"}
    _fts_transaction(store, lambda conn: _save(conn, state))
    return state


def _source_body_size(source, row):
    flat, hashed = _flat_parts(row[1])
    if row[2] not in {"/".join(flat), "/".join(hashed)}:
        raise ValueError("FTS_FLAT_UNMANAGED_BODY: preserve original path and verify before retry")
    path = source.parent / row[2]
    try:
        info = path.lstat()
    except FileNotFoundError:
        return 0
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("FTS_FLAT_BODY_NOT_PLAIN: verify the preserved source body")
    if info.st_size > _FTS_SYNC_SINGLE_MAX_BYTES:
        raise _FlatPreparationBlocked(
            "FTS_FLAT_BODY_TOO_LARGE", "保留原正文，避免原样重试。请在离线副本使用可核验的大正文迁移方案。",
            required_bytes=info.st_size, limit_bytes=_FTS_SYNC_SINGLE_MAX_BYTES,
        )
    return info.st_size


def _cleanup_target(store, source, conn, state, limit):
    _check_job(conn, state)
    rid, identifier, digest = state["pending"]
    flat, hashed = _flat_parts(identifier)
    row = conn.execute("SELECT id,content_path FROM records WHERE rowid=?", (rid,)).fetchone()
    payload = _read(store.root, flat, limit)
    if row is None or tuple(row) != (identifier, "/".join(flat)) or payload is None or (
        hashlib.sha256(payload).hexdigest() != digest
    ):
        raise ValueError("FTS_FLAT_CLEANUP_UNVERIFIED: verify the committed flat leaf before retry")
    if _read(source.parent, hashed, limit) != payload:
        raise ValueError("FTS_FLAT_BACKUP_BODY_CHANGED: retain the target hashed leaf until source is safe")
    original = _read(store.root, hashed, limit)
    if original is not None:
        if original != payload:
            raise ValueError("FTS_FLAT_CLEANUP_SOURCE_CHANGED: preserve the target hashed leaf for inspection")
        unlink_file_beneath(store.root, hashed)
    return len(payload)


def _commit_flat(conn, state, row, flat, digest):
    _check_job(conn, state)
    rid, identifier, stored, digest_in_db = row
    path = "/".join(flat)
    if stored != path:
        changed = conn.execute("UPDATE records SET content_path=? WHERE rowid=? AND id=? AND content_path=? AND content_hash=?",
                               (path, rid, identifier, stored, digest_in_db)).rowcount
        if changed != 1:
            raise BlockingIOError("FTS_FLAT_ROW_CHANGED: rerun against an exact isolated copy")
    pending = [rid, identifier, digest] if stored != path and digest is not None else None
    result = {**state, "cursor": rid, "pending": pending, "staged": None,
              "claim": None, "stamp": _job_stamp(_fts_job(conn))}
    _save(conn, result)
    return result


def _inspect_row(store, source, row, byte_limit):
    _rid, identifier, stored, expected_digest = row
    flat, hashed = _flat_parts(identifier)
    if stored not in {"/".join(flat), "/".join(hashed)}:
        raise ValueError("FTS_FLAT_UNMANAGED_BODY: preserve original path and verify before retry")
    parts = tuple(stored.split("/"))
    original = _read(source.parent, parts, byte_limit)
    if _read(store.root, parts, byte_limit) != original:
        raise ValueError("FTS_FLAT_COPY_MISMATCH: destination body differs from the preserved source")
    present = _read(store.root, flat, byte_limit) if parts != flat else original
    if original is None:
        if present is not None:
            raise ValueError("FTS_FLAT_UNEXPECTED_BODY: preserve the preview fallback, inspect the stale flat leaf")
        return flat, None, None, present
    digest = hashlib.sha256(original).hexdigest()
    if expected_digest != digest and expected_digest != hashlib.sha256(original.replace(b"\r\n", b"\n")).hexdigest():
        raise ValueError("FTS_FLAT_BODY_DIGEST_MISMATCH: preserve and inspect the original body")
    return flat, original, digest, present


def _materialize_flat(store, state, here, flat, payload, digest, present):
    receipt = [here[0], here[1], digest]
    if state["staged"] is None:
        # 即使正文相同也不可把可能属于不同大小写 ID 的平铺文件归为当前记录。
        if present is not None:
            raise ValueError("FTS_FLAT_LEAF_CONFLICT: an existing flat body has no staged identity")
        state = {**state, "staged": receipt}
        _fts_transaction(store, lambda conn: _save(conn, state))
    if state["staged"] != receipt or (present is not None and present != payload):
        raise ValueError("FTS_FLAT_STAGED_CONFLICT: verify the staged identity and compare both bodies")
    if present is None:
        def absent_before_replace():
            if _read(store.root, flat, STORAGE_LANE_SLICE_BYTES) is not None:
                raise BlockingIOError("FTS_FLAT_TARGET_APPEARED: no flat body was replaced")
        write_chunks_atomic_beneath(store.root, flat, (payload,), before_replace=absent_before_replace)
    return state


def _finish(store, conn, state, fingerprint, rows):
    _check_job(conn, state)
    result = _fts_downgrade_step(store, conn, fingerprint, state["job_id"], rows, target="1117")
    if result["ready"]:
        _save(conn, {**state, "phase": "ready", "stamp": _job_stamp(_fts_job(conn))})
    return result


def prepare_fts_1117_flat_step(store, source_db, fingerprint, *, expected_job_id=None, max_rows=STORAGE_LANE_SLICE_ENTRIES):
    """在独立副本逐片迁移。保持两边离线，origin 永远只读。"""
    changed = False
    processed = 0
    try:
        if not isinstance(fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
            raise ValueError("FTS_FLAT_TARGET_UNVERIFIED: use the exact 1117 target interpreter and source")
        if type(max_rows) is not int or not 1 <= max_rows <= STORAGE_LANE_SLICE_ENTRIES:
            raise ValueError("FTS_FLAT_ROW_LIMIT_INVALID: set a positive slice size within the configured cap")
        source = Path(source_db).absolute()
        target = store.db_path.absolute()
        if roots_overlap(source.parent, target.parent) or store.files_dir.absolute() != target.parent / "files":
            raise ValueError("FTS_FLAT_TARGET_OVERLAP: use disjoint source and target with the native files layout")
        os.close(open_directory_beneath(store.root, (), require_dir_fd=True))
        pin = _source_stamp(source)
        fixed = {"source": str(source), "signature": pin,
                 "target_identity": list(_rebuild_db_identity(target)), "fingerprint": fingerprint}
        if pin[:2] == fixed["target_identity"]:
            raise ValueError("FTS_FLAT_TARGET_IDENTITY: source and target must be distinct files")
        limit = STORAGE_LANE_SLICE_BYTES
        deadline = time.monotonic() + STORAGE_LANE_SLICE_MS / 1000
        with _fts_downgrade_gate(store), closing(open_budgeted_sqlite(
            source, source.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=0,
        )) as original:
            original.row_factory = sqlite3.Row
            with store._connection() as conn:
                state = _read_state(conn, fixed)
            if state is None:
                state = _fts_transaction(store, lambda conn: _initialize(conn, original, fixed, expected_job_id))
                changed = True
            elif expected_job_id is not None and state["job_id"] != expected_job_id:
                raise ValueError("FTS_FLAT_JOB_MISMATCH: use the receipt job_id for this copy")
            if state["phase"] == "ready":
                with store._connection() as conn:
                    _check_job(conn, state)
                return _fts_downgrade_receipt("ready", "FTS_DOWNGRADE_1117_PREPARED",
                    "保持所有写端停止。用已核验的 1117 解释器验收副本。", job_id=state["job_id"])
            if state["phase"] == "release":
                changed = True
                state = _release_names(store, state, max_rows, deadline)
                if state["phase"] == "release":
                    return _fts_downgrade_receipt("retry", "FTS_DOWNGRADE_1117_RELEASING_NAMES",
                        "保持原像和目标离线，使用同一 job_id 继续回收已核验的文件名占位。",
                        changed=True, job_id=state["job_id"], cursor=state["release_cursor"])
            if state["phase"] == "inverse":
                result = _fts_transaction(store, lambda conn: _finish(store, conn, state, fingerprint, max_rows))
                if changed:
                    result["effect_outcome"] = "committed"
                return result
            for _ in range(max_rows):
                if processed and (time.monotonic() >= deadline or limit <= 0):
                    break
                if state["pending"] is not None:
                    with store._connection() as conn:
                        reclaimed_size = _cleanup_target(store, source, conn, state, _FTS_SYNC_SINGLE_MAX_BYTES)
                    changed = True
                    state = {**state, "pending": None}
                    _fts_transaction(store, lambda conn: _save(conn, state))
                    limit -= reclaimed_size
                    if limit <= 0 or time.monotonic() >= deadline:
                        break
                other = _next_row(original, state["cursor"])
                with store._connection() as conn:
                    _check_job(conn, state)
                    here = _next_row(conn, state["cursor"])
                if (tuple(other) if other is not None else None) != (tuple(here) if here is not None else None):
                    raise ValueError("FTS_FLAT_ROW_MISMATCH: destination records differ from preserved source")
                if here is None:
                    if _source_stamp(source) != pin:
                        raise BlockingIOError("FTS_FLAT_SOURCE_CHANGED: preserve the destination and reverify source")
                    state = {**state, "phase": "release"}
                    _fts_transaction(store, lambda conn: _save(conn, state))
                    return _fts_downgrade_receipt("retry", "FTS_DOWNGRADE_1117_RELEASING_NAMES",
                        "保持原像和目标离线，使用同一 job_id 继续回收已核验的文件名占位。",
                        changed=True, job_id=state["job_id"], cursor=state["cursor"], processed=processed)
                size = _source_body_size(source, here)
                if (processed or limit < STORAGE_LANE_SLICE_BYTES) and size > limit:
                    break
                body_limit = max(size, limit) if not processed else limit
                flat, payload, digest, present = _inspect_row(store, source, tuple(here), body_limit)
                if payload is not None and len(payload) > max(size, limit):
                    raise ValueError("FTS_FLAT_SOURCE_SIZE_CHANGED: verify the preserved source body")
                changed = True
                state = _reserve_name(store, state, here)
                if here[2] != "/".join(flat) and payload is not None:
                    if state["staged"] is not None or present is None:
                        changed = True
                    state = _materialize_flat(store, state, here, flat, payload, digest, present)
                changed = True
                if _source_stamp(source) != pin:
                    raise BlockingIOError("FTS_FLAT_SOURCE_CHANGED: preserve the pending file and reverify source")
                state = _fts_transaction(store, lambda conn: _commit_flat(conn, state, tuple(here), flat, digest))
                processed += 1
                limit -= size
        return _fts_downgrade_receipt("retry", "FTS_DOWNGRADE_1117_MORE_ROWS",
            "保持两个库离线，使用同一来源和 job_id 继续。", changed=changed,
            job_id=state["job_id"], cursor=state["cursor"], processed=processed)
    except _FlatPreparationBlocked as exc:
        return _fts_downgrade_receipt(
            "blocked", exc.code, exc.next_action, changed=changed, processed=processed,
            required_bytes=exc.required_bytes, limit_bytes=exc.limit_bytes,
        )
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
        if isinstance(exc, RuntimeDatabaseDeferred) and exc.reason in SQLITE_READ_CAPACITY_REASONS:
            return _fts_downgrade_receipt(
                "retry", exc.error_code, "保持来源和目标离线，待 SQLite 连接额度释放后用同一参数重试。",
                changed=changed, detail=exc.reason, processed=processed,
            )
        return _fts_downgrade_receipt("blocked", "FTS_DOWNGRADE_1117_PROOF_FAILED",
            "保留来源与目标副本，核对错误和最后回执。修复证据前勿启动旧版或原样重试。",
            changed=changed, error_type=type(exc).__name__, detail=str(exc), processed=processed)
