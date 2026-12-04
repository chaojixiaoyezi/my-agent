#!/usr/bin/env python3
"""为已停写的离线 owner 副本预览或执行旧版回退准备。"""

from __future__ import annotations

import argparse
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
from ..agent.common.nofollow_fs import list_names_beneath
from ..agent.gateway_parts.paths import _canonical_gateway_root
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
    _pack_db,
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
    prepare_runtime_db_rollback,
)
from ..agent.user_space.runtime_paths import runtime_paths_for_agent
from .bootstrap import configure_stdio

_TASK_CALL_ARCHIVE_NAME = re.compile(r"task_calls_rollback\.[0-9a-f]{32}")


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
    parser.add_argument(
        "--gateway-root",
        type=Path,
        help="自定义 Gateway 工作目录的已停写副本（默认检查 owner 副本内的规范 Gateway 工作目录）",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="分批还原外置结果并恢复 schema_generation，再切回 Gateway 的 DELETE 日志并展开任务调用包（默认仅只读预览）",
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
            if any(_projection_sidecar_identities(path, require_owner=True)[1:]):
                raise RuntimeDatabaseDeferred("projection_wal_sidecars_remain")
            return True


def _verify_explicit_gateway_root(path: Path) -> Path:
    if ".." in path.parts:
        raise ValueError("gateway_root_parent_traversal")
    path = _canonical_gateway_root(path.absolute())
    with _projection_directory(path / READY_INDEX_FILENAME, read_only=True, require_private_directory=False) as (_, verify):
        verify()
    return path


def _gateway_projection_paths(owner_home: Path, gateway_root: Path | None) -> tuple[Path, Path]:
    if gateway_root is None:
        home = SimpleNamespace(owner_home_dir=owner_home)
        gateway_root = runtime_paths_for_agent(None, owner_home, home)["gateway_workspace"]
    gateway_root = gateway_root.absolute()
    return gateway_root / READY_INDEX_FILENAME, RecoveryPendingIndex(gateway_root).path


def _projection_needs_wal_rollback(path: Path) -> bool:
    """只观察离线文件头，避免 SQLite 在热 WAL 上生成或改写 SHM。"""
    with ExitStack() as stack:
        try:
            parent_fd, verify = stack.enter_context(
                _projection_directory(path, read_only=True, require_private_directory=False),
            )
        except FileNotFoundError:
            return False
        identity = _regular_identity(path, require_owner=True)
        sidecars = _projection_sidecar_identities(path, require_owner=True)
        if runtime_db_recovery_pending(path):
            raise RuntimeDatabaseDeferred("recovery_pending")
        if identity is None:
            if any(sidecars):
                raise RuntimeDatabaseDeferred("orphan_projection_sidecars")
            return False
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
            return True
        if version != b"\x01\x01" or any(sidecars):
            raise RuntimeDatabaseDeferred("projection_journal_format_unverified")
        return False


def _preview_gateway_projections(owner_home: Path, gateway_root: Path | None, receipt: dict) -> None:
    pending = []
    for path in _gateway_projection_paths(owner_home, gateway_root):
        try:
            if _projection_needs_wal_rollback(_canonical_gateway_root(path)):
                pending.append(path.name)
        except (OSError, ValueError, sqlite3.Error) as exc:
            reason = getattr(exc, "reason", None) or getattr(exc, "sqlite_errorname", None) or type(exc).__name__
            receipt.update(
                state="refused",
                error_code="GATEWAY_PROJECTION_ROLLBACK_BLOCKED",
                next_action=(f"无法核实 {path.name} 的回退就绪状态（{reason}）。请停止所有 Gateway、adapter 和外部连接，"
                             "检查离线副本的权限与恢复标记，然后重新预览。"),
            )
            return
    if pending:
        action = f" Gateway 投影 {', '.join(pending)} 使用 WAL，传 --apply 切回 DELETE。"
        if receipt["state"] == "ready":
            receipt["next_action"] = "runtime.db 无待转换外置结果。"
        receipt.update(state="preview", next_action=receipt["next_action"] + action)


def _prepare_gateway_projections(owner_home: Path, gateway_root: Path | None, receipt: dict) -> None:
    changed = False
    checkpointed = False

    def mark_checkpoint() -> None:
        nonlocal checkpointed
        checkpointed = True

    for path in _gateway_projection_paths(owner_home, gateway_root):
        try:
            changed |= _restore_projection_journal(_canonical_gateway_root(path), mark_checkpoint)
        except (OSError, ValueError, sqlite3.Error) as exc:
            reason = getattr(exc, "reason", None) or getattr(exc, "sqlite_errorname", None) or type(exc).__name__
            receipt.update(
                state="refused",
                error_code="GATEWAY_PROJECTION_ROLLBACK_BLOCKED",
                effect_outcome="partial" if checkpointed or receipt["effect_outcome"] == "committed" else "not_started",
                next_action=(f"{path.name} 回退准备受阻（{reason}）。请停止所有 Gateway、adapter 和外部连接，"
                             "检查离线副本的权限与恢复标记，然后重新运行 --apply。"),
            )
            return
    if changed:
        receipt["effect_outcome"] = "committed"
        receipt["next_action"] += " Gateway 投影已检查点并切回 DELETE 日志。"


def _task_call_pack_present(owner_home: Path, *, apply: bool) -> bool:
    """只检查当前 owner 的活动包入口；不打开 SQLite 或创建遥测目录。"""
    path = owner_home.absolute().joinpath(*_PACK_INDEX)
    segments = owner_home.absolute().joinpath(*_SEGMENTS)
    with ExitStack() as stack:
        try:
            parent_fd, verify = stack.enter_context(
                _projection_directory(path, read_only=True, require_private_directory=False),
            )
        except FileNotFoundError:
            return False
        verify()
        identity = _regular_identity(path, require_owner=True)
        if any(_projection_sidecar_identities(path, require_owner=True)):
            # pack 索引归档只移动主库，必须先保全并清退 SQLite 侧车。
            raise RuntimeDatabaseDeferred("task_pack_index_sidecar_present")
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
        if apply and identity is not None:
            with sqlite_connections_locked_out(path):
                pass
        verify()
        if _regular_identity(path, require_owner=True) != identity:
            raise RuntimeDatabaseDeferred("connection_generation_conflict")
        return identity is not None or segments_info is not None


def _task_call_pack_stamp(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _task_call_pack_effect_paths(owner_home: Path) -> list[Path]:
    paths = [owner_home.joinpath(*parts) for parts in (_LEGACY, _PACK_INDEX, _SEGMENTS)]
    if not os.path.lexists(paths[1]):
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
        before = tuple(map(_task_call_pack_stamp, effect_paths))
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
            after = tuple(map(_task_call_pack_stamp, effect_paths))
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
            "请保留离线副本及 SQLite 侧车。用该副本启动 1204 Gateway，让 SQLite 恢复该 owner 的任务调用索引，"
            "然后正常停止 Gateway。确认所有相关进程退出后，离线重新执行回退准备。"
        )
    receipt.update(
        state="refused",
        error_code="TASK_CALL_PACK_ROLLBACK_BLOCKED",
        effect_outcome="partial" if changed or receipt["effect_outcome"] in {"partial", "committed"} else "not_started",
        next_action=f"任务调用包回退受阻（{reason}）。{next_action}",
    )


def main(argv: Sequence[str] | None = None) -> int:
    """解析参数、调用 prepare_runtime_db_rollback 并输出 JSON 回执。"""
    configure_stdio()
    args = build_parser().parse_args(argv)

    budget: dict[str, int] = {}
    if args.max_pages is not None:
        budget["max_pages"] = args.max_pages
    if args.page_size is not None:
        budget["page_size"] = args.page_size
    if args.max_bytes is not None:
        budget["max_bytes"] = args.max_bytes

    gateway_root = args.gateway_root
    if gateway_root is not None:
        try:
            gateway_root = _verify_explicit_gateway_root(gateway_root)
        except (ValueError, OSError) as exc:
            reason = ("路径含父目录跳转" if isinstance(exc, ValueError) else type(exc).__name__)
            receipt = _receipt(
                state="refused",
                owner=_sanitize_owner(args.owner_home),
                error_code="GATEWAY_ROLLBACK_ROOT_INVALID",
                next_action=f"Gateway 副本目录校验失败（{reason}）。请传入已停写且存在的真实目录。",
            )
            print(json.dumps(receipt, ensure_ascii=False))
            return 2

    receipt = prepare_runtime_db_rollback(args.owner_home, budget=budget or None, apply=bool(args.apply))
    if args.apply and receipt["state"] == "ready":
        _prepare_gateway_projections(args.owner_home, gateway_root, receipt)
        if receipt["state"] == "ready":
            _prepare_task_call_pack(args.owner_home, receipt, apply=True)
    elif not args.apply and receipt["state"] in {"ready", "preview"}:
        _preview_gateway_projections(args.owner_home, gateway_root, receipt)
        if receipt["state"] in {"ready", "preview"}:
            _prepare_task_call_pack(args.owner_home, receipt, apply=False)
    print(json.dumps(receipt, ensure_ascii=False))
    return 2 if receipt.get("state") == "refused" else 0


__all__ = ["build_parser", "main", "prepare_runtime_db_rollback"]

if __name__ == "__main__":
    raise SystemExit(main())
