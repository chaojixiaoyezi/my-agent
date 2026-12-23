"""1208 回滚导出适配器（派工 C：子代理运行索引 .run-index.sqlite3 与 owner 容量账本）。

将 owner_root/runtime.db 中的 run_* 表无损还原为 1208 可直接读取的
`<target_root>/<root_key>/.run-index.sqlite3`，并将 cap_* 表与 cap_ledger 还原为
`<target_root>/workspace/runtime/services/subagent_capacity/capacity.sqlite3` 与 `ledger.json`。
不触碰 fr_export.py 主注册表，待集成接入。
"""

from __future__ import annotations

from contextlib import closing
import json
import os
import sqlite3
import tempfile
from pathlib import Path

from ..io.sqlite_pool import invalidate as invalidate_sqlite_pool
from ..subagents.services.persistence.owner_capacity import (
    OWNER_CAPACITY_DATABASE_NAME,
    _LEDGER_NAME,
    install_legacy_cap_schema,
)
from ..subagents.services.persistence.run_index import (
    LEGACY_RUN_INDEX_FILENAME,
    install_legacy_run_schema,
)
from . import kept_files

DOMAIN_RUN_INDEX = "fc_c_subagent_run_index"
DOMAIN_OWNER_CAPACITY = "fc_c_owner_capacity"
ADAPTER_VERSION = "1"

_RUN_TABLES: tuple[tuple[str, str], ...] = (
    ("run_runs", "runs"),
    ("run_membership", "membership"),
    ("run_lookup", "run_lookup"),
    ("run_system_names", "system_names"),
    ("run_reusable", "reusable"),
    ("run_inventory", "inventory"),
    ("run_pending_commits", "pending_commits"),
    ("run_skill_reference_fingerprints", "skill_reference_fingerprints"),
    ("run_stop_obligations", "stop_obligations"),
    ("run_capacity_outbox", "capacity_outbox"),
    ("run_owner_capacity_binding", "owner_capacity_binding"),
    ("run_creation_root_retirement", "creation_root_retirement"),
)

_CAP_TABLES: tuple[tuple[str, str], ...] = (
    ("cap_meta", "meta"),
    ("cap_coverage", "coverage"),
    ("cap_projects", "projects"),
    ("cap_occupancy", "occupancy"),
    ("cap_maintenance_progress", "maintenance_progress"),
)
RUN_TABLES = (
    *(source for source, _target in _RUN_TABLES),
    "run_meta", "run_stop_index_backfill", "run_stop_dirty_runs",
)
CAPACITY_TABLES = (*(source for source, _target in _CAP_TABLES), "cap_active_total", "cap_residual_total", "cap_ledger")


def _resolve_run_dest(target_root: Path, root_key: str) -> Path:
    cleaned = str(root_key or "").strip().strip("/")
    if not cleaned or cleaned == ".":
        return target_root / ".run-index.sqlite3"
    parts = [p for p in cleaned.split("/") if p and p not in (".", "..")]
    return target_root.joinpath(*parts, ".run-index.sqlite3")


def export_subagent_run_index(
    owner_root: str | Path,
    target_root: str | Path,
) -> list[Path]:
    """将 owner_root/runtime.db 中所有 run_* root_key 导出为 1208 兼容的 .run-index.sqlite3。"""
    owner_path = Path(os.path.abspath(owner_root))
    dest_root = Path(os.path.abspath(target_root))
    db_path = kept_files.db_path_for_root(owner_path, "user")
    if not os.path.exists(db_path):
        return []

    exported: list[Path] = []
    with kept_files._borrow_read_connection(owner_path, "user", writable_hint=False) as src:
        if src.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='run_meta' LIMIT 1"
        ).fetchone() is None:
            return []
        root_keys = sorted({
            str(r[0])
            for table in ("run_meta", "run_runs", "run_inventory", "run_pending_commits")
            for r in src.execute(f"SELECT DISTINCT root_key FROM {table}").fetchall()
        })
        if not root_keys:
            return []

        for rk in root_keys:
            dest_file = _resolve_run_dest(dest_root, rk)
            dest_file.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".export-run-", dir=str(dest_file.parent)) as scratch:
                scratch_dir = Path(scratch)
                tmp_db = scratch_dir / LEGACY_RUN_INDEX_FILENAME
                with closing(sqlite3.connect(str(tmp_db))) as dst:
                    install_legacy_run_schema(dst)
                    with dst:
                        for src_table, dst_table in _RUN_TABLES:
                            if dst.execute(
                                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
                                (dst_table,),
                            ).fetchone() is None:
                                continue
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
                        # 精确还原触发器后的 stop_dirty_runs / stop_index_backfill / meta
                        dst.execute("DELETE FROM stop_dirty_runs")
                        dirty_rows = [
                            tuple(r)
                            for r in src.execute(
                                "SELECT run_id, dirty_rev FROM run_stop_dirty_runs WHERE root_key=?",
                                (rk,),
                            ).fetchall()
                        ]
                        if dirty_rows:
                            dst.executemany(
                                "INSERT OR REPLACE INTO stop_dirty_runs(run_id, dirty_rev) VALUES (?, ?)",
                                dirty_rows,
                            )
                        dst.execute("DELETE FROM stop_index_backfill")
                        bf_row = src.execute(
                            "SELECT after_run_id, had_errors FROM run_stop_index_backfill WHERE root_key=?",
                            (rk,),
                        ).fetchone()
                        if bf_row is not None:
                            dst.execute(
                                "INSERT OR REPLACE INTO stop_index_backfill(id, after_run_id, had_errors) VALUES (1, ?, ?)",
                                (bf_row[0], bf_row[1]),
                            )
                        meta_rows = [
                            tuple(r)
                            for r in src.execute(
                                "SELECT key, value FROM run_meta WHERE root_key=?",
                                (rk,),
                            ).fetchall()
                        ]
                        if meta_rows:
                            dst.executemany(
                                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                                meta_rows,
                            )
                os.chmod(tmp_db, 0o600)
                os.replace(tmp_db, dest_file)
                exported.append(dest_file)
    return exported


def export_owner_capacity(
    owner_root: str | Path,
    target_root: str | Path,
) -> list[Path]:
    """将 owner_root/runtime.db 中的 cap_* 与 cap_ledger 导出为 1208 兼容的 capacity.sqlite3 和 ledger.json。"""
    owner_path = Path(os.path.abspath(owner_root))
    dest_root = Path(os.path.abspath(target_root))
    db_path = kept_files.db_path_for_root(owner_path, "user")
    if not os.path.exists(db_path):
        return []

    exported: list[Path] = []
    with kept_files._borrow_read_connection(owner_path, "user", writable_hint=False) as src:
        if src.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cap_meta' LIMIT 1"
        ).fetchone() is None:
            return []
        has_cap = any(
            src.execute(f"SELECT 1 FROM {tbl} LIMIT 1").fetchone() is not None
            for tbl in ("cap_meta", "cap_coverage", "cap_projects", "cap_occupancy", "cap_ledger")
        )
        if not has_cap:
            return []

        cap_dir = dest_root / "workspace" / "runtime" / "services" / "subagent_capacity"
        cap_dir.mkdir(parents=True, exist_ok=True)

        # 1. capacity.sqlite3
        with tempfile.TemporaryDirectory(prefix=".export-cap-", dir=str(cap_dir)) as scratch:
            scratch_dir = Path(scratch)
            tmp_cap = scratch_dir / OWNER_CAPACITY_DATABASE_NAME
            with closing(sqlite3.connect(str(tmp_cap))) as dst:
                install_legacy_cap_schema(dst)
                with dst:
                    for src_table, dst_table in _CAP_TABLES:
                        if dst.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
                            (dst_table,),
                        ).fetchone() is None:
                            continue
                        dst.execute(f"DELETE FROM {dst_table}")
                        src_cols = [row[1] for row in src.execute(f"PRAGMA table_info({src_table})").fetchall()]
                        dst_cols = [row[1] for row in dst.execute(f"PRAGMA table_info({dst_table})").fetchall()]
                        common = [c for c in dst_cols if c in src_cols]
                        if not common:
                            continue
                        col_list = ",".join(common)
                        marks = ",".join("?" for _ in common)
                        rows = [tuple(r) for r in src.execute(f"SELECT {col_list} FROM {src_table}").fetchall()]
                        if rows:
                            dst.executemany(
                                f"INSERT OR REPLACE INTO {dst_table}({col_list}) VALUES ({marks})",
                                rows,
                            )
                    dst.execute("INSERT OR IGNORE INTO active_total(only_row, value) VALUES (1, 0)")
                    dst.execute("INSERT OR IGNORE INTO residual_total(only_row, value) VALUES (1, 0)")
                    act = src.execute("SELECT value FROM cap_active_total WHERE only_row=1").fetchone()
                    if act is not None:
                        dst.execute("UPDATE active_total SET value=?", (int(act[0]),))
                    res = src.execute("SELECT value FROM cap_residual_total WHERE only_row=1").fetchone()
                    if res is not None:
                        dst.execute("UPDATE residual_total SET value=?", (int(res[0]),))
            dest_db = cap_dir / OWNER_CAPACITY_DATABASE_NAME
            os.chmod(tmp_cap, 0o600)
            os.replace(tmp_cap, dest_db)
            exported.append(dest_db)

        # 2. ledger.json
        ledger_row = src.execute("SELECT payload FROM cap_ledger WHERE only_row=1").fetchone()
        if ledger_row is not None and ledger_row[0]:
            payload_text = str(ledger_row[0])
            json.loads(payload_text)
            dest_ledger = cap_dir / _LEDGER_NAME
            fd2, tmp_l_name = tempfile.mkstemp(prefix=".export-ledger-", suffix=".json", dir=str(cap_dir))
            try:
                with os.fdopen(fd2, "w", encoding="utf-8") as fh:
                    fh.write(payload_text)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.chmod(tmp_l_name, 0o600)
                os.replace(tmp_l_name, dest_ledger)
                exported.append(dest_ledger)
            except BaseException:
                try:
                    os.unlink(tmp_l_name)
                except OSError:  # absent: 临时导出文件在异常清理前可能尚未落盘或已被移除。
                    pass
                raise

    return exported


__all__ = [
    "ADAPTER_VERSION",
    "DOMAIN_OWNER_CAPACITY",
    "DOMAIN_RUN_INDEX",
    "export_owner_capacity",
    "export_subagent_run_index",
]
