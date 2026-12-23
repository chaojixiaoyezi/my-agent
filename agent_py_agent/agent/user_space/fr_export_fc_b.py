"""1208 回滚导出适配器（派工 B：协作历史索引 .history-index.sqlite3）。

将 owner_root/runtime.db 中按 root_key 隔离的 col_* 表无损还原为 1208 可直接读取的
legacy `.history-index.sqlite3` 文件。不触碰 fr_export.py 主注册表，待集成接入。
"""

from __future__ import annotations

from contextlib import closing
import os
import sqlite3
import tempfile
from pathlib import Path

from ..collaboration.history_index import CollaborationHistoryIndex
from ..io.sqlite_pool import invalidate as invalidate_sqlite_pool
from . import kept_files

DOMAIN_NAME = "fc_b_collaboration_history_index"
ADAPTER_VERSION = "1"

_COL_TABLES: tuple[tuple[str, str], ...] = (
    ("col_agents", "agents"),
    ("col_active_agents", "active_agents"),
    ("col_agent_features", "agent_features"),
    ("col_cases", "cases"),
    ("col_case_tick_checks", "case_tick_checks"),
    ("col_requests", "requests"),
    ("col_targets", "targets"),
    ("col_responses", "responses"),
    ("col_pending", "pending"),
    ("col_dirty", "dirty"),
    ("col_case_files", "case_files"),
    ("col_case_errors", "case_errors"),
    ("col_inventory", "inventory"),
    ("col_meta", "meta"),
    ("col_roster_seen", "roster_seen"),
    ("col_handoff_rows", "handoff_rows"),
    ("col_handoff_routes", "handoff_routes"),
    ("col_handoff_counts", "handoff_counts"),
    ("col_handoff_sources", "handoff_sources"),
)
COLLABORATION_TABLES = tuple(source for source, _target in _COL_TABLES)


def _resolve_root_dest(target_root: Path, root_key: str) -> Path:
    cleaned = str(root_key or "").strip().strip("/")
    if not cleaned or cleaned == ".":
        return target_root / ".history-index.sqlite3"
    parts = [p for p in cleaned.split("/") if p and p not in (".", "..")]
    return target_root.joinpath(*parts, ".history-index.sqlite3")


def export_collaboration_history_index(
    owner_root: str | Path,
    target_root: str | Path,
) -> list[Path]:
    """将 owner_root/runtime.db 中所有 col_* root_key 导出为 1208 兼容的 .history-index.sqlite3。"""
    owner_path = Path(os.path.abspath(owner_root))
    dest_root = Path(os.path.abspath(target_root))
    db_path = kept_files.db_path_for_root(owner_path, "user")
    if not os.path.exists(db_path):
        return []

    exported: list[Path] = []
    with kept_files._borrow_read_connection(owner_path, "user", writable_hint=False) as src:
        if src.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='col_meta' LIMIT 1"
        ).fetchone() is None:
            return []
        root_keys = sorted({
            str(r[0])
            for table in ("col_meta", "col_agents", "col_cases", "col_dirty", "col_handoff_rows")
            for r in src.execute(f"SELECT DISTINCT root_key FROM {table}").fetchall()
        })
        if not root_keys:
            return []

        for rk in root_keys:
            dest_file = _resolve_root_dest(dest_root, rk)
            dest_file.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".export-col-", dir=str(dest_file.parent)) as scratch:
                scratch_dir = Path(scratch)
                legacy_idx = CollaborationHistoryIndex(scratch_dir)
                try:
                    with legacy_idx.connect() as dst:
                        for src_table, dst_table in _COL_TABLES:
                            dst.execute(f"DELETE FROM {dst_table}")
                            src_cols = [row[1] for row in src.execute(f"PRAGMA table_info({src_table})").fetchall()]
                            dst_cols = [row[1] for row in dst.execute(f"PRAGMA table_info({dst_table})").fetchall()]
                            common = [c for c in dst_cols if c in src_cols]
                            if not common:
                                continue
                            col_list = ",".join(common)
                            marks = ",".join("?" for _ in common)
                            rows = [
                                tuple(r)
                                for r in src.execute(
                                    f"SELECT {col_list} FROM {src_table} WHERE root_key=?",
                                    (rk,),
                                ).fetchall()
                            ]
                            if rows:
                                dst.executemany(
                                    f"INSERT OR REPLACE INTO {dst_table}({col_list}) VALUES ({marks})",
                                    rows,
                                )
                    invalidate_sqlite_pool(legacy_idx.path)
                    with closing(sqlite3.connect(str(legacy_idx.path))) as chk:
                        chk.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                        chk.execute("PRAGMA journal_mode=DELETE")
                    os.chmod(legacy_idx.path, 0o600)
                    os.replace(legacy_idx.path, dest_file)
                    exported.append(dest_file)
                finally:
                    invalidate_sqlite_pool(legacy_idx.path)
    return exported


__all__ = [
    "ADAPTER_VERSION",
    "DOMAIN_NAME",
    "export_collaboration_history_index",
]
