"""126-D（O10 唤醒责任定位与唤醒信号/回执）退回 1208 导回适配。

唤醒信号与发布回执（urgent / normal / handled / dedupe）按原相对路径、原字节、原 mtime_ns 写回磁盘；
唤醒责任定位属于可重建投影（1208 只认 wake-task-locators.v1，不能把 v2 元数据拷成 v1 库），
原位导回时一并清理 runtime.db 中的 wake_locators / wake_root_locators / wake_meta 及启用标记，
交由 1208 的 store_wake_publication 从导回的原信号和去重回执重建 v1 索引。
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path

from ..common.nofollow_fs import ensure_private_dir
from . import kept_files
from .kept_file_families import FAMILIES

WAKE_KEPT_FAMILY_NAMES: tuple[str, ...] = (
    "user_wake_dedupe",
    "user_wake_handled",
    "user_wake_normal",
    "user_wake_urgent",
    "user_ws_wake_dedupe",
    "user_ws_wake_handled",
    "user_ws_wake_normal",
    "user_ws_wake_urgent",
)
WAKE_LOCATOR_FAMILY_PREFIX = "wake_task_responsibility:"


def _sync_parent_dir(directory: Path) -> None:
    if os.name == "nt":
        return
    dir_flags = os.O_RDONLY | (os.__dict__.get("O_DIRECTORY", 0))
    fd = os.open(directory, dir_flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def count_wake_locator_state(owner_root: Path) -> tuple[int, int]:
    """只读统计该 owner 下 (唤醒 kept_files 行数, wake_locators + wake_root_locators 行数)。"""
    db_path = kept_files.db_path_for_root(Path(owner_root), "user")
    if not os.path.exists(db_path):
        return 0, 0
    with kept_files._borrow_read_connection(Path(owner_root), "user", writable_hint=False) as conn:
        placeholders = ",".join("?" for _ in WAKE_KEPT_FAMILY_NAMES)
        file_rows = 0
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_files' LIMIT 1"
        ).fetchone() is not None:
            file_rows = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM kept_files WHERE family IN ({placeholders})",
                    WAKE_KEPT_FAMILY_NAMES,
                ).fetchone()[0]
            )
        locator_rows = 0
        for table in ("wake_locators", "wake_root_locators"):
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
                (table,),
            ).fetchone() is not None:
                locator_rows += int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    return file_rows, locator_rows


def export_wake_state_to_1208(
    owner_root: Path,
    *,
    target_root: Path | None = None,
) -> list[Path]:
    """将唤醒信号与去重/已处理回执按原路径与原字节写回，并在原位导出时清理 runtime.db 唤醒定位表。"""
    root = Path(owner_root)
    dest_root = root if target_root is None else Path(target_root)
    in_place = target_root is None or dest_root.resolve(strict=False) == root.resolve(strict=False)
    db_path = kept_files.db_path_for_root(root, "user")
    if not os.path.exists(db_path):
        return []

    placeholders = ",".join("?" for _ in WAKE_KEPT_FAMILY_NAMES)
    with kept_files._borrow_read_connection(root, "user", writable_hint=False) as conn:
        has_kept = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_files' LIMIT 1"
            ).fetchone()
            is not None
        )
        rows = (
            conn.execute(
                f"SELECT family, key, body, mtime_ns FROM kept_files "
                f"WHERE family IN ({placeholders}) ORDER BY family, key",
                WAKE_KEPT_FAMILY_NAMES,
            ).fetchall()
            if has_kept
            else []
        )
        root_keys: list[str] = []
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wake_meta' LIMIT 1"
        ).fetchone() is not None:
            root_keys = [
                str(r[0])
                for r in conn.execute("SELECT DISTINCT root_key FROM wake_meta ORDER BY root_key").fetchall()
            ]

    written: list[Path] = []
    synced_dirs: set[Path] = set()
    for family_name, key, body, mtime_ns in rows:
        family = FAMILIES[str(family_name)]
        rel_parts = family.materialize_relative_path(str(key))
        dest = dest_root.joinpath(*rel_parts)
        ensure_private_dir(dest.parent)
        tmp = dest.parent / f".{dest.name}.{uuid.uuid4().hex}.tmp"
        replaced = False
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(bytes(body))
                handle.flush()
                os.fsync(handle.fileno())
            os.utime(tmp, ns=(int(mtime_ns), int(mtime_ns)))
            tmp.replace(dest)
            replaced = True
            synced_dirs.add(dest.parent)
            written.append(dest)
        finally:
            if not replaced:
                try:
                    tmp.unlink()
                except FileNotFoundError:  # absent: temp file not created or already cleaned up
                    pass

    # 确保目标会话根下不留 v2 的 task_responsibility.sqlite3，让 1208 按原源重建 v1。
    for rkey in root_keys:
        idx_file = dest_root.joinpath(*rkey.split("/"), "wake_queue", "task_responsibility.sqlite3")
        for suffix in ("", "-wal", "-shm", "-journal"):
            candidate = Path(f"{idx_file}{suffix}") if suffix else idx_file
            try:
                candidate.unlink()
            except FileNotFoundError:  # absent: legacy locator sqlite file or sidecar not present on disk
                pass

    for directory in synced_dirs:
        _sync_parent_dir(directory)

    if in_place:
        with kept_files.transaction(root, scope="user", durable=True) as conn:
            if has_kept:
                conn.execute(
                    f"DELETE FROM kept_files WHERE family IN ({placeholders})",
                    WAKE_KEPT_FAMILY_NAMES,
                )
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_families' LIMIT 1"
            ).fetchone() is not None:
                conn.execute(
                    f"DELETE FROM kept_families WHERE family IN ({placeholders}) OR family LIKE ?",
                    (*WAKE_KEPT_FAMILY_NAMES, f"{WAKE_LOCATOR_FAMILY_PREFIX}%"),
                )
            for table in ("wake_locators", "wake_root_locators", "wake_meta"):
                if conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
                    (table,),
                ).fetchone() is not None:
                    conn.execute(f"DELETE FROM {table}")
        from ..conversation.store_wake_publication import _on_kept_close

        _on_kept_close(root)
        kept_files.close_connections(root, scope="user")

    return written
