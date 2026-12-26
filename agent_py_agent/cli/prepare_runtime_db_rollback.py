#!/usr/bin/env python3
"""为已停写的离线 owner 副本预览或执行旧版回退准备。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import stat
from collections.abc import Sequence
from contextlib import ExitStack, closing
from pathlib import Path
from types import SimpleNamespace

from ..agent.common.json_io import locked_json_path
from ..agent.common.nofollow_fs import (
    list_names_beneath,
    read_bytes_beneath,
    write_text_atomic_beneath,
)
from ..agent.conversation import store_io
from ..agent.gateway_parts import runtime_file_retention
from ..agent.gateway_parts.paths import _canonical_gateway_root, gateway_paths_from_root
from ..agent.gateway_parts.recovery_pending_index import (
    RecoveryPendingIndex,
    _existing_parent_lock,
    _projection_sidecar_identities,
)
from ..agent.gateway_parts.request_ready_schema import READY_INDEX_FILENAME
from ..agent.io.readonly_sqlite import _projection_directory, _regular_identity
from ..agent.io.sqlite_pool import open_budgeted_sqlite
from ..agent.io.sqlite_probe import (
    _require_no_local_database_handles,
    sqlite_connections_locked_out,
)
from ..agent.observability.task_call_retention import (
    _LEGACY,
    _PACK_INDEX,
    _PENDING_PUBLICATION,
    _ROLLBACK_PREPARED,
    _SEGMENT,
    _SEGMENTS,
    _has_pack_index,
    _has_runtime_telemetry_state,
    _pack_db,
    _runtime_owner_root,
    downgrade_task_call_pack_for_rollback,
)
from ..agent.runtime_db.recovery_guard import (
    RuntimeDatabaseDeferred,
    runtime_db_generation_guard,
    runtime_db_recovery_pending,
)
from ..agent.runtime_db.rollback_tool_results import (
    _probe_wal_shm_unlocked,
    _receipt,
    _sanitize_owner,
    _verify_owner_home,
    prepare_runtime_db_rollback,
)
from ..agent.runtime_errors import DataCorruptionError
from ..agent.user_space.runtime_paths import runtime_paths_for_agent
from .bootstrap import configure_stdio

_TASK_CALL_ARCHIVE_NAME = re.compile(r"task_calls_rollback\.[0-9a-f]{32}")
# 1208 的监控策略认得的设置。退回旧版的一条命令不看这里，由旧包自己说（cli/older_package.py）。
_MONITOR_SETTINGS_OF_1208 = frozenset(
    ("misfire", "queue_timeout_seconds", "failure_pause_after", "failure_backoff_seconds", "on_failure"))


def build_parser() -> argparse.ArgumentParser:
    """构造离线 runtime.db 回退准备命令的参数解析器。"""
    parser = argparse.ArgumentParser(
        description="离线预览或还原 runtime.db 外置工具结果、Gateway 投影和任务调用包。",
    )
    parser.add_argument(
        "--owner-home",
        type=Path,
        required=True,
        help="已停写的离线 owner 副本目录路径（必须包含 runtime.db）",
    )
    gateway = parser.add_mutually_exclusive_group()
    gateway.add_argument(
        "--gateway-root",
        type=Path,
        help="共享 Gateway 工作目录的已停写副本（默认检查 owner 副本内的规范 Gateway 工作目录）",
    )
    gateway.add_argument(
        "--skip-gateway",
        action="store_true",
        help="本次仅检查 owner。共享 Gateway 须通过另一命令单独完成回退",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="分批还原外置结果并恢复 schema_generation，再切回 Gateway 的 DELETE 日志并展开任务调用包（默认仅只读预览）",
    )
    parser.add_argument(
        "--drop-run-limits",
        action="store_true",
        help="去掉监控的“每轮最长时间”（旧版不认识，带着它的监控会被整条停用）；监控照常按时跑，清单写在回执里",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=None,
        help="本次最多处理的 runtime.db 页数（不指定则处理全部剩余页）",
    )
    parser.add_argument(
        "--page-size",
        type=int,
        default=None,
        help="runtime.db 每页处理的主键条数（默认沿用 retention_scan_slice_entries）",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=None,
        help="本次处理 runtime.db 外置结果的近似字节预算上限（可选）",
    )
    return parser


def _restore_projection_journal(path: Path, mark_checkpoint) -> bool:
    """只处理已经存在的离线投影。空库缺失时也要排除孤立侧车。"""
    with ExitStack() as stack:
        try:
            parent_fd, verify = stack.enter_context(_projection_directory(path, read_only=True, require_private_directory=False))
        except FileNotFoundError:
            # 从未创建投影目录的副本没有恢复工作。
            return False
        verify()
        identity = _regular_identity(path, require_owner=True)
        sidecars = _projection_sidecar_identities(path, require_owner=True)
        if identity is None:
            if any(sidecars):
                raise RuntimeDatabaseDeferred("orphan_projection_sidecars")
            return False
        if runtime_db_recovery_pending(path):
            raise RuntimeDatabaseDeferred("recovery_pending")
        with locked_json_path(
            path, blocking=False, birth_commit=lambda _: _existing_parent_lock(path, parent_fd, verify),
        ), runtime_db_generation_guard(path, exclusive=True, create_intent=False):
            verify()
            if _regular_identity(path, require_owner=True) != identity:
                raise RuntimeDatabaseDeferred("connection_generation_conflict")
            _projection_sidecar_identities(path, require_owner=True)
            if runtime_db_recovery_pending(path):
                raise RuntimeDatabaseDeferred("recovery_pending")
            with sqlite_connections_locked_out(path):
                pass
            _probe_wal_shm_unlocked(path)
            verify()
            # 非阻塞获取 SQLite 锁。离线 checkpoint 只追平 WAL，本次不会遍历业务表。
            with closing(open_budgeted_sqlite(
                path, path.as_uri() + "?mode=rw", uri=True, timeout=0.0, isolation_level=None,
            )) as db:
                mode, = db.execute("PRAGMA journal_mode").fetchone()
                if mode != "wal":
                    return False
                busy, frames, merged = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                if busy or frames != merged:
                    raise RuntimeDatabaseDeferred("projection_checkpoint_busy")
                mark_checkpoint()
                if db.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                    raise RuntimeDatabaseDeferred("projection_journal_mode_unchanged")
            verify()
            if _regular_identity(path, require_owner=True) != identity:
                raise RuntimeDatabaseDeferred("connection_generation_conflict")
            if any(_projection_sidecar_identities(path, require_owner=True)):
                raise RuntimeDatabaseDeferred("projection_sidecars_remain")
            if _projection_journal_profile(path) != "delete":
                raise RuntimeDatabaseDeferred("projection_journal_mode_unchanged")
            return True


def _verify_explicit_gateway_root(path: Path) -> Path:
    if ".." in path.parts:
        raise ValueError("gateway_root_parent_traversal")
    path = _canonical_gateway_root(path.absolute())
    with _projection_directory(path / READY_INDEX_FILENAME, read_only=True, require_private_directory=False) as (_, verify):
        verify()
    return path


def _default_gateway_root(owner_home: Path) -> Path:
    home = SimpleNamespace(owner_home_dir=owner_home)
    return runtime_paths_for_agent(None, owner_home, home)["gateway_workspace"].absolute()


def _gateway_channel_projection_paths(gateway_root: Path) -> tuple[Path, Path]:
    delivery = gateway_root / "channel-delivery"
    return delivery / "ingress" / "index.sqlite3", delivery / "pending.sqlite3"


def _gateway_projection_paths(gateway_root: Path) -> tuple[Path, ...]:
    return (
        gateway_root / READY_INDEX_FILENAME,
        RecoveryPendingIndex(gateway_root).path,
        *_gateway_channel_projection_paths(gateway_root),
    )


def _projection_journal_profile(path: Path) -> str | None:
    """只观察离线文件头，避免 SQLite 在热 WAL 上生成或改写 SHM。"""
    with ExitStack() as stack:
        try:
            parent_fd, verify = stack.enter_context(
                _projection_directory(path, read_only=True, require_private_directory=False),
            )
        except FileNotFoundError:
            return None
        identity = _regular_identity(path, require_owner=True)
        sidecars = _projection_sidecar_identities(path, require_owner=True)
        if runtime_db_recovery_pending(path):
            raise RuntimeDatabaseDeferred("recovery_pending")
        if identity is None:
            if any(sidecars):
                raise RuntimeDatabaseDeferred("orphan_projection_sidecars")
            return None
        if sidecars[0] is not None:
            raise RuntimeDatabaseDeferred("projection_rollback_journal_present")

        # 关闭同一 inode 的原始描述符会释放本进程 SQLite 的 POSIX 文件锁。
        _require_no_local_database_handles(path)
        options = {"dir_fd": parent_fd} if parent_fd is not None else {}
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(path.name if options else path, flags, **options)
        with os.fdopen(descriptor, "rb", buffering=0) as source:
            before = os.fstat(source.fileno())
            if (before.st_dev, before.st_ino) != identity:
                raise RuntimeDatabaseDeferred("connection_generation_conflict")
            header = source.read(100)
            verify()
            after = os.fstat(source.fileno())
            if (
                (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                or _regular_identity(path, require_owner=True) != identity
                or _projection_sidecar_identities(path, require_owner=True) != sidecars
                or runtime_db_recovery_pending(path)
            ):
                raise RuntimeDatabaseDeferred("connection_generation_conflict")

        if len(header) != 100 or header[:16] != b"SQLite format 3\x00":
            raise RuntimeDatabaseDeferred("projection_sqlite_header_invalid")
        version = header[18:20]
        if version == b"\x02\x02":
            return "wal"
        if version != b"\x01\x01" or any(sidecars):
            raise RuntimeDatabaseDeferred("projection_journal_format_unverified")
        return "delete"


def _refuse_projection(receipt, scope, entry, error, *, checkpointed=False):
    report = receipt[f"{scope}_projections"]
    entry["state"] = report["state"] = receipt["state"] = "refused"
    receipt["error_code"] = f"{scope.upper()}_PROJECTION_ROLLBACK_BLOCKED"
    if checkpointed or receipt["effect_outcome"] == "committed":
        receipt["effect_outcome"] = "partial"
    reason = getattr(error, "reason", None) or getattr(error, "sqlite_errorname", None) or type(error).__name__
    receipt["next_action"] = (
        f"无法核实 {entry['path']} 的回退就绪状态（{reason}）。请停止所有 Gateway、adapter 和外部连接，"
        "检查离线副本的权限与恢复标记，然后重新运行原命令。"
    )


def _probe_channel_projection_locks(path: Path) -> None:
    with _projection_directory(path, read_only=True, require_private_directory=False) as (parent_fd, verify), ExitStack() as locks:
        lock_path = path.with_name(path.name + ".lock")
        generation_lock = path.with_name(path.name + ".generation.lock")

        def open_existing_writer_lock(_):
            verify()
            options = {"dir_fd": parent_fd} if parent_fd is not None else {}
            flags = ((os.O_RDWR if os.name == "nt" else os.O_RDONLY)
                     | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            descriptor = os.open(lock_path.name if options else lock_path, flags, **options)
            try:
                info = os.fstat(descriptor)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or (os.name != "nt" and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
                    raise RuntimeDatabaseDeferred("projection_writer_lock_unsafe")
                return descriptor
            except BaseException:
                os.close(descriptor)
                raise

        # 写者可能尚在等待连接额度。只借已有锁，预检不创建锁文件或恢复意图。
        if _regular_identity(lock_path, require_owner=True) is not None:
            locks.enter_context(locked_json_path(path, blocking=False, birth_commit=open_existing_writer_lock))
        if _regular_identity(generation_lock, require_owner=True) is not None:
            locks.enter_context(runtime_db_generation_guard(
                path, exclusive=True, create_intent=False, readonly_existing=True, readonly_parent_fd=parent_fd,
            ))
        verify()
        with sqlite_connections_locked_out(path):
            pass
        _probe_wal_shm_unlocked(path)
        verify()


def _preflight_channel_projections(owner_home, gateway_root, owner_pending, receipt, *, apply):
    # 新接入的渠道库统一在任何转换前核对。否则后置活跃连接会在首个库已改写后才被发现。
    targets = [("owner", owner_home, owner_pending)]
    if gateway_root is not None and apply:
        targets.extend(("gateway", gateway_root, path) for path in _gateway_channel_projection_paths(gateway_root))
    for scope, root, path in targets:
        try:
            profile = _projection_journal_profile(path)
            if profile is None:
                continue
            if scope == "owner":
                receipt["owner_projections"] = {"root": str(root), "checked": [], "state": "pending"}
            if apply:
                try:
                    _probe_channel_projection_locks(path)
                except BlockingIOError as exc:
                    raise RuntimeDatabaseDeferred("projection_active_connection") from exc
        except (OSError, ValueError, sqlite3.Error) as exc:
            report = receipt.setdefault(f"{scope}_projections", {"root": str(root), "checked": [], "state": "pending"})
            entry = {"path": path.relative_to(root).as_posix(), "state": "pending", "checkpointed": False}
            report["checked"].append(entry)
            _refuse_projection(receipt, scope, entry, exc)
            return


def _prepare_projection_paths(root: Path, paths: tuple[Path, ...], receipt: dict, *, scope: str, apply: bool) -> None:
    projections = receipt[f"{scope}_projections"]
    pending = []
    checkpointed = False
    changed = False
    for path in paths:
        relative = path.relative_to(root).as_posix()
        entry = {"path": relative, "state": "ready", "checkpointed": False}
        projections["checked"].append(entry)

        def mark_checkpoint() -> None:
            nonlocal checkpointed
            entry["checkpointed"] = checkpointed = True

        try:
            if apply:
                changed |= _restore_projection_journal(path, mark_checkpoint)
            elif _projection_journal_profile(path) == "wal":
                entry["state"] = "preview"
                pending.append(relative)
        except (OSError, ValueError, sqlite3.Error) as exc:
            _refuse_projection(receipt, scope, entry, exc, checkpointed=checkpointed)
            return
    projections["state"] = "preview" if pending else "ready"
    label = "Gateway" if scope == "gateway" else "Owner"
    if pending:
        if receipt["state"] == "ready":
            receipt["next_action"] = "runtime.db 无待转换外置结果。"
        receipt["state"] = "preview"
        receipt["next_action"] += f" {label} 投影 {', '.join(pending)} 使用 WAL，传 --apply 切回 DELETE。"
    if changed:
        receipt["effect_outcome"] = "committed"
        receipt["next_action"] += f" {label} 投影已检查点并切回 DELETE 日志。"


def _task_call_pack_present(owner_home: Path, *, apply: bool) -> bool:
    """只检查当前 owner 的活动包入口；不打开 SQLite 或创建遥测目录。"""
    owner = owner_home.absolute()
    owner_root = _runtime_owner_root(owner)
    in_runtime_db = owner_root is not None and _has_runtime_telemetry_state(owner_root)
    path = owner.joinpath(*_PACK_INDEX)
    segments = owner.joinpath(*_SEGMENTS)
    with ExitStack() as stack:
        try:
            parent_fd, verify = stack.enter_context(
                _projection_directory(path, read_only=True, require_private_directory=False),
            )
        except FileNotFoundError:
            return in_runtime_db
        verify()
        identity = _regular_identity(path, require_owner=True)
        sidecars = _projection_sidecar_identities(path, require_owner=True)
        if any(sidecars):
            # 同一代主库在位才可让 SQLite 正常恢复侧车。
            reason = "task_pack_index_missing" if identity is None else "task_pack_index_sidecar_present"
            raise RuntimeDatabaseDeferred(reason)
        if runtime_db_recovery_pending(path):
            raise RuntimeDatabaseDeferred("recovery_pending")
        options = {"dir_fd": parent_fd} if parent_fd is not None else {}
        try:
            segments_info = os.stat(segments.name if options else segments, follow_symlinks=False, **options)
        except FileNotFoundError:
            segments_info = None
        if segments_info is not None and (
            not stat.S_ISDIR(segments_info.st_mode)
            or (os.name != "nt" and segments_info.st_uid != os.geteuid())
        ):
            raise RuntimeDatabaseDeferred("task_pack_segments_unsafe")
        if identity is None and not in_runtime_db and segments_info is not None and any(
            _SEGMENT.fullmatch(name) for name in list_names_beneath(owner, _SEGMENTS)
        ):
            raise RuntimeDatabaseDeferred("task_pack_index_missing")
        if apply and identity is not None:
            with sqlite_connections_locked_out(path):
                pass
        verify()
        if _regular_identity(path, require_owner=True) != identity:
            raise RuntimeDatabaseDeferred("connection_generation_conflict")
        return in_runtime_db or identity is not None or segments_info is not None


def _task_call_pack_stamp(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _loose_task_call_publications(directory: Path) -> tuple[int, int]:
    """按正式散件身份核对原子发布，包括 rename 成功后目录刷盘失败。"""
    count = checksum = 0
    with ExitStack() as stack:
        try:
            descriptor, verify = stack.enter_context(_projection_directory(
                directory / _PACK_INDEX[-1], read_only=True, require_private_directory=False,
            ))
        except FileNotFoundError:
            return count, checksum
        verify()
        with os.scandir(descriptor if descriptor is not None else directory) as entries:
            for entry in entries:
                if entry.name.startswith(".") or not entry.name.endswith((".json", ".jsonl")):
                    continue
                info = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    continue
                # 正式路径与物理代次共同参与比较。单遍扫描，无需保存旧版散件清单。
                identity = repr((entry.name, info.st_dev, info.st_ino)).encode()
                checksum ^= int.from_bytes(hashlib.sha256(identity).digest())
                count += 1
        verify()
    return count, checksum


def _task_call_pack_effect_stamp(paths) -> tuple:
    loose_directory, *others = paths
    return _loose_task_call_publications(loose_directory), *map(_task_call_pack_stamp, others)


def _task_call_pack_effect_paths(owner_home: Path) -> list[Path]:
    paths = [owner_home.joinpath(*parts) for parts in (_LEGACY, _PACK_INDEX, _SEGMENTS)]
    if not _has_pack_index(owner_home.absolute()):
        return paths
    # 已登记的恢复意图最多涉及一个在位确认的段和一个归档目录。
    # 只取这两条有界记录。读取失败交由正式展开流程报告原因。
    try:
        with _pack_db(owner_home.absolute(), timeout=0.0) as index:
            intents = {} if index is None else dict(index.execute(
                "SELECT key,substr(value,1,4096) FROM progress WHERE key IN (?,?)",
                (_PENDING_PUBLICATION, _ROLLBACK_PREPARED),
            ))
    except (OSError, ValueError, sqlite3.Error):
        return paths
    for key, raw in intents.items():
        try:
            intent = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(intent, list) or not intent or not isinstance(intent[0], str):
            continue
        leaf = intent[0]
        if key == _PENDING_PUBLICATION and _SEGMENT.fullmatch(leaf):
            paths.append(paths[2] / leaf)
        elif key == _ROLLBACK_PREPARED and _TASK_CALL_ARCHIVE_NAME.fullmatch(leaf):
            paths.append(paths[1].with_name(leaf))
    return paths


def _task_call_pack_archive_names(owner_home: Path) -> set[str]:
    # 缺索引的离线恢复没有归档意图记录。只核对遥测目录的直接子项，不读段或历史归档。
    return {name for name in list_names_beneath(owner_home, _PACK_INDEX[:-1]) if _TASK_CALL_ARCHIVE_NAME.fullmatch(name)}


def _task_call_pack_changed(before: tuple, after: tuple, *, reason: str) -> bool:
    old_loose, old_index, old_segments, *old_intents = before
    loose, index, segments, *intents = after
    # 散件在同目录重命名发表，索引在同一 inode 内提交。
    index_changed = old_index is not None and index is not None and old_index[:2] == index[:2] and old_index != index
    if loose != old_loose or index_changed or intents != old_intents:
        return True
    # 索引代次冲突可由停写副本被外部移走触发，活动路径缺失不足以证明本次归档。
    return reason != "TASK_PACK_INDEX_REPLACED" and (
        (old_index is not None and index is None) or (old_segments is not None and segments is None)
    )


def _prepare_task_call_pack(owner_home: Path, receipt: dict, *, apply: bool) -> None:
    """在 runtime.db 和 Gateway 投影就绪后展开任务调用包并归档 pack。"""
    before = None
    effect_paths = []
    previous_archives = None
    changed = False
    try:
        if not _task_call_pack_present(owner_home, apply=apply):
            return
        if not apply:
            receipt["task_call_pack"] = {"state": "preview"}
            receipt.update(state="preview")
            receipt["next_action"] += " 检测到任务调用包，确认 owner 已停写后传 --apply 完整展开并归档。"
            return
        effect_paths = _task_call_pack_effect_paths(owner_home)
        before = _task_call_pack_effect_stamp(effect_paths)
        if before[1] is None:
            previous_archives = _task_call_pack_archive_names(owner_home)
        result = downgrade_task_call_pack_for_rollback(owner_home)
        receipt["task_call_pack"] = result
        changed = bool(result["restored"] or result.get("archived_pack"))
        if result["complete"] and not _task_call_pack_present(owner_home, apply=False):
            receipt.update(effect_outcome="committed")
            receipt["next_action"] += " 任务调用包已展开并归档。"
            return
        reason = ("task_pack_active_after_downgrade" if result["complete"] else
                  result.get("deferred_reason") or "task_pack_unpack_incomplete")
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        pack_code = str(exc).partition(":")[0]
        reason = (
            getattr(exc, "reason", None) or getattr(exc, "sqlite_errorname", None)
            or (pack_code if re.fullmatch(r"TASK_PACK_[A-Z_]+", pack_code) else type(exc).__name__)
        )
    if before is not None and not changed:
        try:
            after = _task_call_pack_effect_stamp(effect_paths)
            changed = _task_call_pack_changed(before, after, reason=reason)
            if not changed and previous_archives is not None and reason != "TASK_PACK_INDEX_REPLACED":
                changed = bool(_task_call_pack_archive_names(owner_home) - previous_archives)
        except OSError:
            # 保留导致回退拒绝的原始原因。
            pass
    next_action = (
        "请保留离线副本及 SQLite 侧车，停止使用该 owner 的进程并核查包、散件和权限，再运行原命令复查。"
    )
    if reason in {"task_pack_index_sidecar_present", "TASK_PACK_ROLLBACK_INDEX_SIDECAR"}:
        next_action = (
            "确保副本已停写并备份主库、侧车和封段。用 SQLite URI mode=rw 打开现有 task_calls.sqlite3，"
            "执行 BEGIN IMMEDIATE 后 ROLLBACK 以恢复热日志。若为 WAL，执行 PRAGMA wal_checkpoint(TRUNCATE) "
            "并确认未忙，再切换 PRAGMA journal_mode=DELETE。关闭全部连接后重新离线预览。"
        )
    elif reason == "task_pack_index_missing":
        next_action = (
            "请保留当前离线副本。主库 task_calls.sqlite3 缺失，请从保留的停写原盘或一致备份恢复同一代"
            "主库、侧车和封段，再重新离线预览。"
        )
    receipt.update(
        state="refused",
        error_code="TASK_CALL_PACK_ROLLBACK_BLOCKED",
        effect_outcome="partial" if changed or receipt["effect_outcome"] in {"partial", "committed"} else "not_started",
        next_action=f"任务调用包回退受阻（{reason}）。{next_action}",
    )


def _compact_evidence_count(root: Path) -> tuple[int, bool]:
    volumes = list_names_beneath(root, ("segments",))
    has_volume = any(name == store_io._SPANS or store_io._VOLUME.fullmatch(name) for name in volumes)
    try:
        with store_io._database(root, timeout=0) as index:
            indexed, = index.execute("SELECT COUNT(*) FROM heads").fetchone()
    except FileNotFoundError:
        if has_volume:
            raise RuntimeDatabaseDeferred("compact_evidence_index_missing") from None
        return 0, False
    return indexed, bool(indexed or has_volume)


def _gateway_terminal_entries(paths) -> list[tuple[str, str, str]] | None:
    with runtime_file_retention._segment_index(paths) as index:
        if index is None:
            return None
        if (index.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gw_seg_files'").fetchone() is None
                and not runtime_file_retention._present(paths.root / "archive" / "segments")):
            return None
        return list(index.execute("SELECT directory,name,sha256 FROM gw_seg_files"))


def _gateway_terminal_count(paths) -> tuple[int, bool]:
    entries = _gateway_terminal_entries(paths)
    if entries is None:
        return 0, False
    indexed = len(entries)
    has_volume = any(runtime_file_retention._SEGMENT.fullmatch(name)
                     for name in list_names_beneath(paths.root, runtime_file_retention._SEGMENTS))
    return indexed, bool(indexed or has_volume)


def _verify_compact_evidence_loose(root: Path) -> None:
    with store_io._database(root, timeout=0) as index:
        for relative, expected in index.execute("SELECT path,sha FROM heads"):
            if not isinstance(relative, str):
                raise RuntimeDatabaseDeferred("compact_evidence_index_path_invalid")
            parts = tuple(relative.split("/"))
            store_io._relative(parts)
            raw = read_bytes_beneath(root, parts, max_bytes=store_io._MAX_RECORD_BYTES)
            if raw is None or hashlib.sha256(raw).hexdigest() != expected:
                raise RuntimeDatabaseDeferred("compact_evidence_loose_digest_mismatch")


def _verify_gateway_terminal_loose(paths) -> None:
    entries = _gateway_terminal_entries(paths)
    if entries is None:
        raise FileNotFoundError("gateway_terminal_segment_index_missing")
    for directory, name, expected in entries:
        parts = runtime_file_retention._key(directory, name)
        snapshot = runtime_file_retention._snapshot(paths, parts)
        if snapshot is None or hashlib.sha256(snapshot.content).hexdigest() != expected:
            raise RuntimeDatabaseDeferred("gateway_terminal_loose_digest_mismatch")


def _prepare_cold_pack(root, receipt: dict, *, apply: bool, key: str, name: str, count, unpack,
                       verify, exact: bool) -> None:
    report = receipt[key] = {"state": "pending", "indexed": 0}
    try:
        indexed, present = count(root)
        report["indexed"] = indexed
        if not present:
            del receipt[key]
            return
        if not apply:
            report["state"] = receipt["state"] = "preview"
            receipt["next_action"] += f" 检测到{name}，确认停写后传 --apply 展开并校验覆盖。"
            return

        result = dict(unpack(root))
        if "skipped" in result:
            result["invalid"] = result.pop("skipped")
        report.update(result)
        if result["restored"]:
            receipt["effect_outcome"] = "committed"
        accounted = result["restored"] + result["unchanged"]
        if (result["conflicts"] or result["invalid"] or accounted < indexed
                or (exact and accounted != indexed)):
            raise RuntimeDatabaseDeferred("segment_unpack_coverage_mismatch")
        verify(root)
        report["state"] = "ready"
        receipt["next_action"] += f" {name}已展开并核对覆盖。"
    except (OSError, ValueError, TypeError, sqlite3.Error, DataCorruptionError) as exc:
        reason = getattr(exc, "reason", None) or getattr(exc, "sqlite_errorname", None) or type(exc).__name__
        report["state"] = "refused"
        report["reason"] = reason
        if receipt["effect_outcome"] == "committed":
            receipt["effect_outcome"] = "partial"
        receipt.update(state="refused", error_code=f"{key.upper()}_ROLLBACK_BLOCKED",
                       next_action=f"{name}回退受阻（{reason}）。请保留原索引、封段和散件，核对完整性及权限后重新离线预览。")


def _prepare_compact_evidence_pack(owner_home: Path, receipt: dict, *, apply: bool) -> None:
    _prepare_cold_pack(owner_home / "compact", receipt, apply=apply, key="compact_evidence_pack",
                       name="Compact 证据封段", count=_compact_evidence_count,
                       unpack=store_io.unpack_segments_to_legacy, verify=_verify_compact_evidence_loose, exact=True)


def _prepare_gateway_terminal_pack(gateway_root: Path, receipt: dict, *, apply: bool) -> None:
    _prepare_cold_pack(gateway_paths_from_root(gateway_root), receipt, apply=apply, key="gateway_terminal_pack",
                       name="Gateway 终态封段", count=_gateway_terminal_count,
                       unpack=runtime_file_retention.unpack_segments_to_legacy, verify=_verify_gateway_terminal_loose, exact=False)


_ROLLBACK_SEGMENT_HANDLERS = {
    "compact_legacy_tool_result_blobs_slice": prepare_runtime_db_rollback,
    "compact_legacy_task_calls_slice": _prepare_task_call_pack,
    "compact_legacy_compact_evidence_slice": _prepare_compact_evidence_pack,
    "compact_legacy_gateway_terminal_slice": _prepare_gateway_terminal_pack,
}


_SCHEDULER_STORE = ("data", "scheduler", "store.json")


# LLM: 旧版的监控解析器遇到不认识的设置，会把整条监控停用，哪怕那个设置是空的。
#   已排好的轮次上多出来的字段旧版不看，不用动。
# 函数用途: 逐个给出一条监控里旧版不认识的设置：规则号（整条监控自己的为空）、所在的策略、不认识的设置和值。
def _foreign_settings(job: object, known: frozenset[str]) -> list[tuple[str, dict, dict]]:
    if not isinstance(job, dict):
        return []
    rules = job.get("rules")
    holders = [("", job), *((str(rule.get("id")), rule) for rule in (rules if isinstance(rules, list) else ())
                            if isinstance(rule, dict))]
    found = [(rule_id, holder["policy"], {key: value for key, value in holder["policy"].items() if key not in known})
             for rule_id, holder in holders if isinstance(holder.get("policy"), dict)]
    return [row for row in found if row[2]]


# 函数用途: 读停写后的监控账本；没有账本、或账本本来就坏得两个版本都读不了时，返回空和原因，不拦别的数据退回。
def _scheduler_store(owner_home: Path) -> tuple[dict, str]:
    raw = read_bytes_beneath(owner_home, _SCHEDULER_STORE)
    if raw is None:
        return {}, ""
    try:
        store = json.loads(raw)
    except ValueError as error:  # keep: 坏账本在新旧两版里一样读不了，写进回执让人知道，其余数据照常退回
        return {}, type(error).__name__
    jobs = store.get("jobs") if isinstance(store, dict) else None
    return (store, "") if isinstance(jobs, dict) else ({}, "jobs")


# 函数用途: 列出真的用上了这些设置的监控，给执行退版的人看；空着的设置去掉没有影响，不列。
def _monitors_losing_settings(store: dict, known: frozenset[str]) -> list[dict]:
    found = []
    for job_id, job in store.get("jobs", {}).items():
        used = [(rule_id, {key: value for key, value in foreign.items() if value})
                for rule_id, _policy, foreign in _foreign_settings(job, known)]
        if used := [row for row in used if row[1]]:
            found.append({"job_id": job_id, "name": job.get("name"),
                          "settings": [{"rule_id": rule_id, **settings} for rule_id, settings in used]})
    return found


# LLM: 放在最后做：前面哪一步没过，账本原样不动；做到一半被杀，再来一次仍列得出同一份清单。
# 函数用途: 从停写后的监控账本里去掉旧版不认识的设置，其余字段一个不动，监控照常按时跑；
#   返回真的用上了这些设置的监控，和账本读不出来的原因（读得出时为空）。
def drop_foreign_settings(owner_home: Path, known: frozenset[str]) -> tuple[list[dict], str]:
    store, problem = _scheduler_store(owner_home)
    losing = _monitors_losing_settings(store, known)
    foreign = [row for job in store.get("jobs", {}).values() for row in _foreign_settings(job, known)]
    for _rule_id, policy, settings in foreign:
        for key in settings:
            del policy[key]
    if foreign:
        write_text_atomic_beneath(owner_home, _SCHEDULER_STORE, json.dumps(store, ensure_ascii=False))
    return losing, problem


def _prepare_rollback(args, budget) -> dict:
    owner_home = args.owner_home.absolute()
    gateway_root = None if args.skip_gateway else (args.gateway_root or _default_gateway_root(owner_home)).absolute()
    gateway = {"root": str(gateway_root) if gateway_root is not None else None,
               "checked": [], "state": "skipped" if args.skip_gateway else "pending"}

    def refuse(code, next_action):
        receipt = _receipt(state="refused", owner=_sanitize_owner(owner_home), error_code=code, next_action=next_action)
        return {**receipt, "gateway_projections": gateway}

    code, action = _verify_owner_home(owner_home)
    if code:
        return refuse(code, action)
    if gateway_root is not None:
        try:
            gateway_root = _verify_explicit_gateway_root(gateway_root)
        except FileNotFoundError:
            gateway["state"] = "refused"
            if args.gateway_root is None:
                return refuse("GATEWAY_ROLLBACK_ROOT_REQUIRED",
                              "默认 Gateway 副本目录缺失。请传 --gateway-root 指向已停写的共享副本，"
                              "或传 --skip-gateway 明确只处理此 owner。")
            return refuse("GATEWAY_ROLLBACK_ROOT_INVALID",
                          "显式 Gateway 副本目录缺失。请传 --gateway-root 指向已停写且存在的真实目录。")
        except (ValueError, OSError) as exc:
            gateway["state"] = "refused"
            return refuse("GATEWAY_ROLLBACK_ROOT_INVALID",
                          f"Gateway 副本目录校验失败（{type(exc).__name__}）。请核对已停写副本的真实目录和权限。")
        gateway["root"] = str(gateway_root)

    store, store_problem = _scheduler_store(owner_home)
    losing = _monitors_losing_settings(store, _MONITOR_SETTINGS_OF_1208)
    if losing and not args.drop_run_limits:
        return {**refuse("SCHEDULER_RUN_LIMIT_UNSUPPORTED",
                         "这些监控设了每轮最长时间，旧版不认识，会把它们整条停用。加上 --drop-run-limits 再执行："
                         "去掉时限，监控照常按时跑，只是每轮不再限时。"),
                "monitors_losing_settings": losing}

    apply = args.apply
    allowed_states = {"ready"} if apply else {"ready", "preview"}
    owner_pending = owner_home / "data" / "channel-delivery" / "pending.sqlite3"
    preflight = _receipt(state="ready", owner=_sanitize_owner(owner_home))
    preflight["gateway_projections"] = gateway
    _preflight_channel_projections(owner_home, gateway_root, owner_pending, preflight, apply=apply)
    if preflight["state"] == "refused":
        return preflight

    receipt = _ROLLBACK_SEGMENT_HANDLERS["compact_legacy_tool_result_blobs_slice"](owner_home, budget=budget, apply=apply)
    receipt["gateway_projections"] = gateway
    # 记在库里的先写回旧文件、旧小库：后面几步（切回 DELETE 日志、展开封段）处理的就是写回来的这些文件。
    if receipt["state"] in allowed_states:
        from .kept_export import (
            count_gateway,
            count_person,
            export_gateway,
            export_person_files,
            forget_person_projections,
        )

        owner_rows, owner_fams = count_person(owner_home)
        gw_rows, gw_fams = (
            count_gateway(gateway_root)
            if gateway_root is not None
            else (0, 0)
        )
        if owner_rows or owner_fams or gw_rows or gw_fams:
            if apply:
                gw_written = (
                    export_gateway(gateway_root)
                    if gateway_root is not None and (gw_rows or gw_fams)
                    else []
                )
                owner_written = (
                    export_person_files(owner_home)
                    if (owner_rows or owner_fams)
                    else []
                )
                receipt["effect_outcome"] = "committed"
                receipt["kept_files"] = {
                    "owner_exported": len(owner_written),
                    "gateway_exported": len(gw_written),
                }
            else:
                if receipt["state"] == "ready":
                    receipt["state"] = "preview"
                receipt["kept_files"] = {
                    "owner_rows": owner_rows,
                    "gateway_rows": gw_rows,
                }
    if "owner_projections" in preflight:
        receipt["owner_projections"] = preflight["owner_projections"]
        if receipt["state"] in allowed_states:
            _prepare_projection_paths(owner_home, (owner_pending,), receipt, scope="owner", apply=apply)
    if receipt["state"] in allowed_states and gateway_root is not None:
        _prepare_projection_paths(gateway_root, _gateway_projection_paths(gateway_root), receipt, scope="gateway", apply=apply)

    for lane, root in (
        ("compact_legacy_compact_evidence_slice", owner_home),
        ("compact_legacy_gateway_terminal_slice", gateway_root),
        ("compact_legacy_task_calls_slice", owner_home),
    ):
        if receipt["state"] not in allowed_states:
            break
        if root is not None:
            _ROLLBACK_SEGMENT_HANDLERS[lane](root, receipt, apply=apply)
    if apply and gateway_root is not None and receipt["state"] in allowed_states:
        from .kept_export import count_gateway, export_gateway

        # 上面核对封段时查过登记表，会把刚写回的旧索引又接进库里；交出去以前再写回一次，旧版才找得到段里的记录。
        # 前面有一步没过就不写：这次不退，内容留在库里才是现行版本认的地方。
        if any(count_gateway(gateway_root)):
            export_gateway(gateway_root)
    if store_problem:
        receipt["scheduler_store_unreadable"] = store_problem
    if apply and receipt["state"] in allowed_states:
        drop_foreign_settings(owner_home, _MONITOR_SETTINGS_OF_1208)
        # 中断后再执行时，前面可能没有文件可导，但封段核对仍可能从原事件重新生成待办。
        if owner_rows or owner_fams or any(count_person(owner_home)):
            forget_person_projections(owner_home)
    if losing and receipt["state"] in allowed_states:
        if apply:
            receipt["effect_outcome"] = "committed"
        else:
            receipt["state"] = "preview"
        receipt["monitors_losing_settings"] = losing
    if args.skip_gateway and receipt["state"] in allowed_states:
        receipt["next_action"] += " 本次已明确跳过共享 Gateway，请单独核验其回退状态。"
    return receipt


def main(argv: Sequence[str] | None = None) -> int:
    """解析参数、调用离线回退处理器并输出 JSON 回执。"""
    configure_stdio()
    args = build_parser().parse_args(argv)
    budget = {key: value for key in ("max_pages", "page_size", "max_bytes")
              if (value := getattr(args, key)) is not None}
    receipt = _prepare_rollback(args, budget or None)
    print(json.dumps(receipt, ensure_ascii=False))
    return 2 if receipt.get("state") == "refused" else 0


__all__ = ["build_parser", "main", "prepare_runtime_db_rollback"]

if __name__ == "__main__":
    raise SystemExit(main())
