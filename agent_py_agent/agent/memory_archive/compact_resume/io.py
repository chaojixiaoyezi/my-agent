from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from io import DEFAULT_BUFFER_SIZE
from pathlib import Path
from typing import Any, BinaryIO

from ...common.json_io import (
    read_private_text,
    locked_json_path,
    read_json_object,
    read_json_object_report,
    shared_json_file_lock,
)
from ...io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
from ...io.sqlite_pool import open_budgeted_sqlite
from ...runtime_db.recovery_guard import RuntimeDatabaseDeferred
from ...runtime_errors import runtime_error_report
from ...user_space import kept_files
from ..compact_apply import (
    _apply_paths,
    _compact_run_scope_id,
    _decode_ledger_record,
    _open_compact_file,
    compact_apply_refs,
)


@dataclass(frozen=True)
class CompactApplyArtifactsReport:
    artifacts: dict[str, Any] = field(default_factory=dict)
    load_errors: list[dict[str, object]] = field(default_factory=list)


class CompactMetadataRefError(ValueError):
    """直接恢复引用未通过已发布身份校验。"""


@contextmanager
def validated_committed_compact_ref(
    workspace: Path, apply_result: dict[str, Any], scope: dict[str, Any], owner: tuple[str, str],
) -> Iterator[str]:
    """只有同工作区已发布、身份与本次 apply 一致的 metadata 可直接恢复。"""
    root = workspace.resolve()
    apply_id = apply_result.get("apply_id")
    if not _valid_apply_id(apply_id):
        raise CompactMetadataRefError("COMPACT_METADATA_ID_MISMATCH")
    paths = _apply_paths(workspace, apply_id, {"scope": scope})
    path = paths["metadata_json"]
    refs = apply_result.get("refs")
    if not isinstance(refs, dict) or any(refs.get(key) != ref for key, ref in compact_apply_refs(paths).items()):
        raise CompactMetadataRefError("COMPACT_METADATA_PATH_MISMATCH")
    parts = path.relative_to(workspace).parts
    try:
        with shared_json_file_lock(path):
            with _open_compact_file(root, parts) as handle:
                info = os.fstat(handle.fileno())
                if not _owner_uid_matches(info):
                    raise CompactMetadataRefError("COMPACT_METADATA_OWNER_MISMATCH")
                metadata = json.load(handle)
            if (not isinstance(metadata, dict) or metadata.get("apply_id") != apply_id
                    or metadata.get("event_id") != apply_id or metadata.get("event_type") != "memory_compact_apply"):
                raise CompactMetadataRefError("COMPACT_METADATA_ID_MISMATCH")
            if (metadata.get("workspace_root") != str(workspace) or metadata.get("scope") != scope
                    or metadata.get("run_scope_id") != _compact_run_scope_id({"scope": scope})):
                raise CompactMetadataRefError("COMPACT_METADATA_SCOPE_MISMATCH")
            if metadata.get("runtime_owner") != list(owner):
                raise CompactMetadataRefError("COMPACT_METADATA_OWNER_MISMATCH")
            if (metadata.get("ok") is not True or metadata.get("restore_ready") is not True
                    or metadata.get("compact_status") != "applied_non_destructive"):
                raise CompactMetadataRefError("COMPACT_METADATA_NOT_RESTORE_READY")
            if metadata.get("refs") != refs:
                raise CompactMetadataRefError("COMPACT_METADATA_PATH_MISMATCH")
            offset = metadata.get("scope_ledger_offset")
            if type(offset) is not int or offset < 0 or apply_result.get("scope_ledger_offset") != offset:
                raise CompactMetadataRefError("COMPACT_METADATA_COMMIT_MISMATCH")
            ledger_parts = (*parts[:-1], paths["ledger_jsonl"].name)
            with _open_compact_file(root, ledger_parts) as ledger:
                if not _owner_uid_matches(os.fstat(ledger.fileno())):
                    raise CompactMetadataRefError("COMPACT_METADATA_OWNER_MISMATCH")
                ledger.seek(offset)
                row = _decode_ledger_record(ledger.readline())
            if (not row or row.get("restore_ready") is not True or row.get("metadata_published_last") is not True
                    or any(row.get(key) != metadata.get(key) for key in (
                        "apply_id", "event_id", "event_type", "plan_id", "scope", "refs", "compact_status", "workspace_root"
                    ))):
                raise CompactMetadataRefError("COMPACT_METADATA_COMMIT_MISMATCH")
            yield str(root.joinpath(*parts))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CompactMetadataRefError("COMPACT_METADATA_UNREADABLE") from exc


def resolve_compact_metadata_path(workspace: Path, apply_ref: str) -> Path:
    candidate = Path(apply_ref).expanduser()
    if not candidate.is_absolute():
        candidate = workspace / candidate
    if candidate.exists():
        return _metadata_path_from_existing(candidate)
    indexed = _metadata_path_from_global_ledger(workspace, apply_ref)
    if indexed is not None and indexed.exists():
        return indexed
    return workspace / "memory_archive" / "compact_applies" / f"{apply_ref}.json"


def read_compact_apply_artifacts(metadata: dict[str, Any]) -> dict[str, Any]:
    return read_compact_apply_artifacts_report(metadata).artifacts


def read_compact_apply_artifacts_report(metadata: dict[str, Any]) -> CompactApplyArtifactsReport:
    refs = metadata.get("refs", {}) if isinstance(metadata.get("refs"), dict) else {}
    artifact_specs = {
        "apply_bundle": ("apply_bundle", "json"),
        "restore_refs": ("restore_refs", "json"),
        "work_state": ("work_state_snapshot", "json"),
        "compaction_state": ("compaction_state", "json"),
        "handoff_summary": ("handoff_summary", "text"),
        "self_check": ("post_compact_self_check", "json"),
        "compact_context": ("compact_context", "text"),
        "main_context_bundle": ("main_context_bundle", "json"),
    }
    artifacts: dict[str, Any] = {}
    load_errors: list[dict[str, object]] = []
    for artifact_name, (ref_name, kind) in artifact_specs.items():
        if kind == "text":
            value, error = _read_text_artifact(refs.get(ref_name), artifact_name)
        else:
            value, error = _read_json_artifact(refs.get(ref_name), artifact_name)
        artifacts[artifact_name] = value
        if error:
            load_errors.append(error)
    return CompactApplyArtifactsReport(artifacts=artifacts, load_errors=load_errors)


def _metadata_path_from_existing(path: Path) -> Path:
    name = path.name
    for suffix in (
        ".apply_bundle.json",
        ".restore_refs.json",
        ".work_state_snapshot.json",
        ".self_check.json",
        ".self_check_failed.json",
    ):
        if name.endswith(suffix):
            return path.with_name(name[: -len(suffix)] + ".json")
    return path


def _metadata_path_from_global_ledger(workspace: Path, apply_ref: str) -> Path | None:
    target = str(apply_ref or "").strip()
    if not _valid_apply_id(target):
        return None
    root = workspace.resolve()
    ledger_parts = ("memory_archive", "compact_applies", "ledger.jsonl")
    try:
        with _open_compact_file(root, ledger_parts) as handle:
            if not _owner_uid_matches(os.fstat(handle.fileno())):
                return None
            try:
                return _indexed_metadata_path(workspace, handle, target)
            except (InterruptedError, RuntimeDatabaseDeferred):
                raise
            except (OSError, sqlite3.Error):
                handle.seek(0)
                for line in handle:
                    if (path := _record_metadata_path(workspace, _decode_ledger_record(line), target)) is not None:
                        return path
    except InterruptedError:
        raise
    except OSError:
        return None
    return None


def _valid_apply_id(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value not in {".", ".."} and Path(value).name == value


def _owner_uid_matches(info: os.stat_result) -> bool:
    return not hasattr(os, "geteuid") or info.st_uid == os.geteuid()


def _record_metadata_path(workspace: Path, record: dict[str, Any] | None, target: str) -> Path | None:
    if not record or (record.get("apply_id") or record.get("event_id")) != target:
        return None
    refs = record.get("refs")
    if not isinstance(refs, dict) or not isinstance(refs.get("metadata"), str) or not refs["metadata"]:
        return None
    path = Path(refs["metadata"])
    if path.is_file() and path.resolve().is_relative_to(workspace.resolve() / "memory_archive"):
        return path
    return None


def _indexed_metadata_path(workspace: Path, handle: BinaryIO, target: str) -> Path | None:
    """裸 ID 的派生定位表按 JSONL 字节增量追赶，查中后再读取原行。"""
    index = workspace.resolve() / "memory_archive" / "compact_applies" / "ledger.index.sqlite3"
    if index.parent.resolve() != index.parent:
        raise OSError("invalid compact ledger index directory")
    with locked_json_path(index):
        info = _prepare_index_file(index)
        try:
            return _lookup_index(index, info, workspace, handle, target)
        except RuntimeDatabaseDeferred:
            raise
        except sqlite3.DatabaseError as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 0xFF not in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}:
                raise
            if not os.path.samestat(info, index.lstat()):
                raise
            index.unlink()
            info = _prepare_index_file(index)
            return _lookup_index(index, info, workspace, handle, target)


def _prepare_index_file(index: Path) -> os.stat_result:
    try:
        os.close(os.open(index, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        pass
    return _index_file_stat(index)


def _index_file_stat(index: Path) -> os.stat_result:
    info = index.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not _owner_uid_matches(info):
        raise OSError("invalid compact ledger index file")
    return info


def _lookup_index(index: Path, info: os.stat_result, workspace: Path, handle: BinaryIO, target: str) -> Path | None:
    def verify_index() -> None:
        if index.parent.resolve() != index.parent or not os.path.samestat(info, _index_file_stat(index)):
            raise OSError("compact ledger index changed before opening")

    uri = index.as_uri() + "?mode=rw"
    with closing(open_budgeted_sqlite(index, uri, uri=True, before_connect=verify_index)) as db, db:
        db.execute("PRAGMA auto_vacuum=INCREMENTAL")
        db.execute(f"PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}")
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS lookup (apply_id TEXT, offset INTEGER, PRIMARY KEY (apply_id, offset))")
        db.execute("CREATE TABLE IF NOT EXISTS cursor (id INTEGER PRIMARY KEY, identity TEXT, offset INTEGER, "
                   "anchor TEXT, revision TEXT)")
        _refresh_ledger_index(db, handle)
        for (offset,) in db.execute("SELECT offset FROM lookup WHERE apply_id = ? ORDER BY offset", (target,)):
            handle.seek(offset)
            if (path := _record_metadata_path(workspace, _decode_ledger_record(handle.readline()), target)) is not None:
                return path
    return None


def _refresh_ledger_index(db: sqlite3.Connection, handle: BinaryIO) -> None:
    info = os.fstat(handle.fileno())
    identity = f"{info.st_dev}:{info.st_ino}"
    revision = f"{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"
    cursor = db.execute("SELECT identity, offset, anchor, revision FROM cursor WHERE id = 1").fetchone()
    offset = 0
    if (cursor and cursor[0] == identity and type(cursor[1]) is int and 0 <= cursor[1] <= info.st_size
            and (cursor[1] < info.st_size or cursor[3] == revision)
            and cursor[2] == _ledger_anchor(handle, cursor[1])):
        offset = cursor[1]
        if offset == info.st_size:
            return
    else:
        db.execute("DELETE FROM lookup")
    handle.seek(offset)
    while offset < info.st_size:
        line = handle.readline(info.st_size - offset)
        if not line:
            break
        row = _decode_ledger_record(line)
        if row and _valid_apply_id(apply_id := row.get("apply_id") or row.get("event_id")):
            db.execute("INSERT OR IGNORE INTO lookup VALUES (?, ?)", (apply_id, offset))
        if not line.endswith(b"\n"):
            break
        offset += len(line)
    db.execute("INSERT OR REPLACE INTO cursor VALUES (1, ?, ?, ?, ?)",
               (identity, offset, _ledger_anchor(handle, offset), revision))


def _ledger_anchor(handle: BinaryIO, offset: int) -> str:
    start = max(0, offset - DEFAULT_BUFFER_SIZE)
    handle.seek(start)
    return hashlib.sha256(handle.read(offset - start)).hexdigest()


def _read_json_artifact(value: object, artifact_name: str) -> tuple[dict[str, Any], dict[str, object] | None]:
    if not value:
        return {}, None
    path = Path(str(value))
    if not (kept_files.exists(path) if kept_files.active_ref(path) is not None else path.exists()):
        return {}, _artifact_load_error(artifact_name, path, FileNotFoundError(str(path)))
    report = read_json_object_report(path, context=f"compact_resume.artifact.{artifact_name}")
    error = _with_artifact(artifact_name, report.load_error) if report.load_error else None
    return report.payload, error


def _read_text_artifact(value: object, artifact_name: str) -> tuple[str, dict[str, object] | None]:
    if not value:
        return "", None
    path = Path(str(value))
    if not path.exists():
        return "", _artifact_load_error(artifact_name, path, FileNotFoundError(str(path)))
    try:
        return read_private_text(path), None
    except (OSError, UnicodeDecodeError) as exc:
        return "", _artifact_load_error(artifact_name, path, exc)


def _artifact_load_error(artifact_name: str, path: Path, exc: BaseException) -> dict[str, object]:
    report = runtime_error_report(exc, context=f"compact_resume.artifact.{artifact_name}")
    report["path"] = str(path)
    return _with_artifact(artifact_name, report)


def _with_artifact(artifact_name: str, report: dict[str, object] | None) -> dict[str, object] | None:
    if not report:
        return None
    enriched = dict(report)
    enriched["artifact"] = artifact_name
    return enriched


__all__ = [
    "CompactApplyArtifactsReport",
    "read_compact_apply_artifacts",
    "read_compact_apply_artifacts_report",
    "read_json_object",
    "resolve_compact_metadata_path",
]
