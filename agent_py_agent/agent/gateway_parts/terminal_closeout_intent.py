"""保存 worker 已得到的原终答，供原 processing 恢复器在原 T 内核实并结清。"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from functools import partial
from threading import Lock

from ..common.json_io import write_private_json_file_atomic_unlocked
from ..common.nofollow_fs import (
    _openat_file,
    ensure_private_dir,
    open_directory_beneath,
    publish_exclusive,
    read_bytes_beneath,
)
from ..io.verified_read_cache import registry_directory_key
from ..runtime_errors import DataCorruptionError
from ..user_space import kept_files
from .io import read_json_snapshot, validated_gateway_request_fingerprint


class TerminalCloseoutContentConflict(DataCorruptionError):
    """同一执行代次已有另一份终答，不能按空间或占锁问题补交。"""


def closeout_storage_deferred(error: BaseException) -> bool:
    if isinstance(error, OSError):
        return True
    if not isinstance(error, sqlite3.OperationalError):
        return False
    code = getattr(error, "sqlite_errorcode", None)  # absent: errors constructed outside SQLite have no result code
    return type(code) is int and (code & 0xFF) in {
        sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_FULL}


_SCHEMA = "gateway_terminal_closeout_intent.v1"
_ATTEMPTS_LOCK = Lock()
_ACTIVE_ATTEMPTS = set()
# 磁盘写不进的原结果先由本进程保管：恢复车道照常从 read_terminal_closeout 取到它并补交，结清后移走。
_UNWRITTEN: dict = {}


@contextmanager
def terminal_closeout_attempt(paths, request_id, attempt_id):
    """相同原执行代次的初次收尾与本进程恢复只能有一个在执行。"""
    key = (registry_directory_key(paths.root), request_id, attempt_id)
    with _ATTEMPTS_LOCK:
        acquired = key not in _ACTIVE_ATTEMPTS
        if acquired:
            _ACTIVE_ATTEMPTS.add(key)
    try:
        yield acquired
    finally:
        if acquired:
            with _ATTEMPTS_LOCK:
                _ACTIVE_ATTEMPTS.remove(key)


def _digest(value) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def _path(paths, request_id, attempt_id):
    key = _digest((request_id, attempt_id))
    return paths.root / "terminal_closeout_intents" / key[:2] / f"{key}.json"


def _identity(payload):
    return (payload.get("id"), payload.get("execution_attempt_id"), payload.get("lease_epoch"),
            payload.get("lease_owner"))


def read_closeout_processing_snapshot(paths, path, request_id):
    if path != paths.processing / f"{request_id}.json":
        raise DataCorruptionError("terminal closeout snapshot does not match the processing path")
    return _read_snapshot(paths, path)


def _read_snapshot(paths, path):
    if kept_files.active_ref(path) is not None:
        try:
            raw = kept_files.read(path)
        except FileNotFoundError:  # absent: processing record already moved or removed
            return None
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise DataCorruptionError("terminal closeout snapshot must be a JSON object")
        return value
    raw = read_bytes_beneath(
        paths.root, path.relative_to(paths.root).parts, snapshot_retries=0 if os.name == "nt" else 2,
    )
    if raw is None:
        return None
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise DataCorruptionError("terminal closeout snapshot must be a JSON object")
    return value


def _publish_once_kept(paths, request_id, attempt_id, record):
    body = json.dumps(record, ensure_ascii=False, sort_keys=True).encode("utf-8")
    # 原结果随同库终态提交同步。此前退出仍由 processing 和个人库的原回合接续。
    with kept_files.transaction(paths.root, scope="gateway", durable=False) as conn:
        row = conn.execute(
            "SELECT body FROM gateway_closeout_intents WHERE request_id = ? AND attempt_id = ?",
            (request_id, attempt_id),
        ).fetchone()
        if row is not None:
            existing = json.loads(bytes(row[0]))
            if _digest(existing) != _digest(record):
                raise TerminalCloseoutContentConflict("existing terminal closeout intent conflicts with the original result")
            return
        conn.execute(
            "INSERT INTO gateway_closeout_intents (request_id, attempt_id, body, mtime_ns) VALUES (?, ?, ?, ?)",
            (request_id, attempt_id, sqlite3.Binary(body), time.time_ns()),
        )


def _read_kept_intent(paths, request_id, attempt_id):
    with kept_files.read_connection(paths.root, scope="gateway") as conn:
        row = conn.execute(
            "SELECT body FROM gateway_closeout_intents WHERE request_id = ? AND attempt_id = ?",
            (request_id, attempt_id),
        ).fetchone()
    if row is None:
        return None
    value = json.loads(bytes(row[0]))
    if not isinstance(value, dict):
        raise DataCorruptionError("terminal closeout snapshot must be a JSON object")
    return value


def _delete_kept_intent(paths, request_id, attempt_id) -> None:
    with kept_files.transaction(paths.root, scope="gateway", durable=True) as conn:
        conn.execute(
            "DELETE FROM gateway_closeout_intents WHERE request_id = ? AND attempt_id = ?",
            (request_id, attempt_id),
        )


# LLM: 1208 按同一路径、同一 schema 读这些文件；库里的行由调用方在写完后清空。
# 函数用途: 退回旧版前把库里留存的原终答放回各自的旧文件。
def export_closeout_intents_to_files(paths) -> None:
    with kept_files.read_connection(paths.root, scope="gateway") as conn:
        rows = conn.execute("SELECT request_id, attempt_id, body FROM gateway_closeout_intents").fetchall()
    for request_id, attempt_id, body in rows:
        path = _path(paths, request_id, attempt_id)
        ensure_private_dir(path.parent)
        write_private_json_file_atomic_unlocked(path, json.loads(bytes(body)), durable=True)


def _publish_once(paths, path, record):
    if os.name == "nt":
        # Windows 的 rename 自带目标已存在拒绝语义。
        temporary = path.with_name(f".{path.name}.tmp-{secrets.token_hex(16)}")
        try:
            write_private_json_file_atomic_unlocked(temporary, record)
            try:
                os.rename(temporary, path)
            except FileExistsError:
                _require_same_record(paths, path, record)
        finally:
            temporary.unlink(missing_ok=True)
        return
    parts = path.relative_to(paths.root).parts
    _sync_intent_namespace(paths.root, parts[:-1])
    directory = open_directory_beneath(paths.root, parts[:-1], require_dir_fd=True)
    temporary = f".{path.name}.tmp-{secrets.token_hex(16)}"
    try:
        content = json.dumps(record, ensure_ascii=False, sort_keys=True).encode()
        descriptor = _openat_file(directory, temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            _write_complete_intent(descriptor, content)
        finally:
            os.close(descriptor)
        try:
            # 原子拒绝覆盖，不让严格快照读取器观察到临时双链接。
            publish_exclusive(temporary, path.name, directory=directory)
        except FileExistsError:
            _require_same_record(paths, path, record)
        os.fsync(directory)
    finally:
        try:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:  # absent: temporary file already published or removed
                pass
        finally:
            os.close(directory)


def _sync_intent_namespace(root, parts):
    for depth in range(len(parts), -1, -1):
        descriptor = open_directory_beneath(root, parts[:depth], create=depth == len(parts))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _write_complete_intent(descriptor, content):
    remaining = memoryview(content)
    while remaining:
        count = os.write(descriptor, remaining)
        if count <= 0:
            raise OSError("terminal closeout intent short write")
        remaining = remaining[count:]
    os.fsync(descriptor)


def _require_same_record(paths, path, record):
    if _digest(_read_snapshot(paths, path)) != _digest(record):
        raise TerminalCloseoutContentConflict("existing terminal closeout intent conflicts with the original result") from None


def retain_terminal_closeout(paths, request, response, *, owner_epoch=None):
    request_id, attempt_id, epoch, owner = _identity(request)
    if (not request_id or not attempt_id or type(epoch) is not int or epoch <= 0
            or not owner or response.get("id") != request_id or request.get("status") != "processing"):
        raise DataCorruptionError("terminal closeout intent requires an exact processing lease")
    if owner_epoch is not None and (type(owner_epoch) is not int or owner_epoch <= 0):
        raise DataCorruptionError("terminal closeout intent requires a positive original owner epoch")
    path = _path(paths, request_id, attempt_id)
    record = {"schema_version": _SCHEMA, "request_id": request_id, "execution_attempt_id": attempt_id,
              "lease_epoch": epoch, "lease_owner": owner,
              "request_fingerprint": validated_gateway_request_fingerprint(request, request_id),
              "response": response, "response_sha256": _digest(response)}
    if owner_epoch is not None:
        record["owner_epoch"] = owner_epoch
    try:
        if kept_files.is_enabled(paths.root, scope="gateway"):
            _publish_once_kept(paths, request_id, attempt_id, record)
        else:
            _publish_once(paths, path, record)
    except (OSError, sqlite3.Error):
        _UNWRITTEN[path] = record
        raise
    return path


# 函数用途: 这次执行的收尾已经结清（或不再需要），不再保管它没写进磁盘的原结果。
def forget_unwritten_closeout(paths, request_id, attempt_id):
    _UNWRITTEN.pop(_path(paths, request_id, attempt_id), None)


# 函数用途: 这次执行的原结果是否已经写进磁盘，而不是只由本进程暂管。
def closeout_on_disk(paths, request) -> bool:
    request_id, attempt_id, _epoch, _owner = _identity(request)
    return _path(paths, request_id, attempt_id) not in _UNWRITTEN


def validate_closeout_record(record, request_id, attempt_id, request):
    """先核持久键和原答复，再与仍在的执行租约核对。抢救时若执行行缺失，不能据此直接交付。"""
    if (not isinstance(record, dict) or record.get("schema_version") != _SCHEMA
            or (record.get("request_id"), record.get("execution_attempt_id")) != (request_id, attempt_id)
            or type(record.get("lease_epoch")) is not int or record["lease_epoch"] <= 0
            or not isinstance(record.get("lease_owner"), str) or not record["lease_owner"]
            or not isinstance(record.get("request_fingerprint"), str) or not record["request_fingerprint"]
            or not isinstance(record.get("response"), dict) or record["response"].get("id") != request_id
            or record.get("response_sha256") != _digest(record["response"])):
        raise DataCorruptionError("terminal closeout intent does not match the exact processing lease or response")
    if request is not None and (
            _identity(request) != (request_id, attempt_id, record["lease_epoch"], record["lease_owner"])
            or record["request_fingerprint"] != validated_gateway_request_fingerprint(request, request_id)):
        raise DataCorruptionError("terminal closeout intent does not match the exact processing lease or response")
    owner_epoch = record.get("owner_epoch")
    if "owner_epoch" in record and (type(owner_epoch) is not int or owner_epoch <= 0):
        raise DataCorruptionError("terminal closeout intent owner epoch is invalid")
    return owner_epoch


def read_terminal_closeout(paths, request, *, include_owner_epoch=False):
    request_id, attempt_id, epoch, owner = _identity(request)
    if not request_id or not attempt_id or type(epoch) is not int or epoch <= 0 or not owner:
        return None
    path = _path(paths, request_id, attempt_id)
    record = _UNWRITTEN.get(path)
    if record is None:
        if kept_files.is_enabled(paths.root, scope="gateway"):
            record = _read_kept_intent(paths, request_id, attempt_id)
            if record is None and path.exists():
                record = _read_snapshot(paths, path)
        elif path.exists():
            record = _read_snapshot(paths, path)
    if record is None:
        return None
    owner_epoch = validate_closeout_record(record, request_id, attempt_id, request)
    if include_owner_epoch:
        return path, dict(record["response"]), owner_epoch
    return path, dict(record["response"])


def clear_committed_terminal_closeout(paths, request, intent_path):
    request_id, attempt_id, epoch, owner = _identity(request)
    if intent_path != _path(paths, request_id, attempt_id):
        return False
    canonical = paths.terminal / f"{request_id}.json"
    terminal = read_json_snapshot(canonical, context="gateway.terminal_closeout.committed", trusted_root=paths.root)
    if (terminal.load_error is not None or terminal.payload.get("schema_version") != "gateway_terminal_request.v1"
            or _identity(terminal.payload) != (request_id, attempt_id, epoch, owner)):
        return False
    from .durable_commit import TERMINAL_COMMIT_TOKEN, terminal_confirmation_path
    from .recovery import _same_terminal_response

    token = terminal.payload.get(TERMINAL_COMMIT_TOKEN)
    confirmation = read_json_snapshot(terminal_confirmation_path(canonical), trusted_root=paths.root,
                                      context="gateway.terminal_closeout.confirmation")
    if (not token or confirmation.load_error is not None or confirmation.payload.get(TERMINAL_COMMIT_TOKEN) != token
            or validated_gateway_request_fingerprint(terminal.payload, request_id)
            != validated_gateway_request_fingerprint(request, request_id)):
        return False
    retained = read_terminal_closeout(paths, request)
    if retained is None:
        return True  # 意图已随终态同一笔提交清掉。
    if (retained[0] != intent_path
            or not _same_terminal_response(paths, request_id, terminal.payload.get("terminal_response"), retained[1])):
        return False
    if kept_files.is_enabled(paths.root, scope="gateway"):
        _delete_kept_intent(paths, request_id, attempt_id)
    kept_files.after_commit(paths.root, partial(intent_path.unlink, missing_ok=True))
    return True


def reap_terminal_closeout(paths, request):
    request_id, attempt_id, epoch, owner = _identity(request)
    if request_id and attempt_id and epoch and owner:
        intent_path = _path(paths, request_id, attempt_id)
        if kept_files.is_enabled(paths.root, scope="gateway"):
            if _read_kept_intent(paths, request_id, attempt_id) is not None or intent_path.is_file():
                clear_committed_terminal_closeout(paths, request, intent_path)
        elif intent_path.is_file():
            clear_committed_terminal_closeout(paths, request, intent_path)
