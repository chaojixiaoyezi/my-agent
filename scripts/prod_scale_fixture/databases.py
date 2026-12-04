"""在隔离 SQLite 副本中扩增关系、FTS 与空闲页。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from .remap import Remap, identity, is_identity

_SINGLETONS = {
    "metadata", "maintenance_fts_job", "maintenance_fts_verify_witness", "tool_operation_result_blob_orphans",
}
_SHARED_IDS = {
    ("maintenance_fts_delta", "job_id"),
    ("tool_operation_result_blobs", "blob_ref"),
    ("maintenance_fts_retired_map", "job_id"),
}
_DERIVED_KEY = {"maintenance_derived_groups": {"key", "parent"}}
_PATH_KEYS = {"blob_ref", "workspace_path", "checkpoint_ref", "latest_compact_ref", "result_ref", "path"}
_ACTIVE_TARGET = {
    "agent_runs": "cancelled",
    "agent_attempts": "cancelled",
    "task_runs": "cancelled",
    "tool_operations": "UNKNOWN",
    "workspace_bindings": "REVOKED",
    "wake_queue": "cancelled",
    "outbox_entries": "DEAD_LETTER",
    "inbox_entries": "PROCESSED",
    "publish_operations": "UNKNOWN",
    "legacy_agent_runs": "cancelled",
    "agent_runs_legacy": "cancelled",
    "task_registry": "cancelled",
    "task_rollups": "cancelled",
    "runtime_gate_ledger": "unknown",
}
_LEASES = {
    "resource_locks": {"lease_expires_at", "pid"},
    "wake_queue": {"lease_until"},
    "outbox_entries": {"claimed_at", "next_retry_at"},
}
_BINDING_ROOT_LISTS = {"readable_roots_json", "writable_roots_json", "extra_write_roots_json"}
_INACTIVE_STATUS = (
    "", "active", "pending", "queued", "ready", "running", "in_progress", "processing", "created", "starting",
    "staging", "claimed", "executing", "in_flight", "waiting", "blocked", "submitted", "dispatching", "received",
)


def quote(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _columns(conn: sqlite3.Connection, table: str):
    return [item for item in conn.execute(f"PRAGMA table_xinfo({quote(table)})") if item[6] == 0]


def _table_count(conn: sqlite3.Connection, schema: str, table: str) -> int:
    return conn.execute(f"SELECT count(*) FROM {schema}.{quote(table)}").fetchone()[0]


def _pragma(conn: sqlite3.Connection, name: str) -> int:
    return conn.execute(f"PRAGMA {name}").fetchone()[0]


def _tables(conn: sqlite3.Connection):
    return {
        name: (kind, bool(without_rowid))
        for schema, name, kind, _, without_rowid, _ in conn.execute("PRAGMA main.table_list")
        if schema == "main" and kind in {"table", "virtual"} and not name.startswith("sqlite_")
    }


def _neutralize(conn: sqlite3.Connection, tables, remap: Remap):
    conn.create_function("fixture_path", 2, remap.path)
    conn.create_function("fixture_identity", 2, identity)
    conn.create_function("fixture_json", 3, lambda value, replica, historical: remap.encode(
        value, replica, historical=bool(historical),
    ))
    statuses = ", ".join("?" for _ in _INACTIVE_STATUS)
    for table, replacement in _ACTIVE_TARGET.items():
        if table in tables and "status" in {row[1] for row in _columns(conn, table)}:
            conn.execute(
                f"UPDATE {quote(table)} SET status=? WHERE lower(status) IN ({statuses})",
                (replacement, *_INACTIVE_STATUS),
            )
    for table, zeroes in _LEASES.items():
        if table in tables:
            names = {row[1] for row in _columns(conn, table)}
            resets = [col for col in zeroes if col in names]
            if resets:
                conn.execute(f"UPDATE {quote(table)} SET " + ", ".join(f"{quote(col)}=0" for col in resets))
    sources_with_paths = {
        "records", "artifact_records", "workspace_bindings", "root_claims", "legacy_agent_runs",
        "maintenance_fts_docs", "maintenance_derived_paths", "tool_operation_result_blobs",
        "tool_operation_result_blob_orphans", "runtime_gate_ledger",
    }
    for table in sources_with_paths.intersection(tables):
        for _, col, declared, *_ in _columns(conn, table):
            if declared.upper() == "TEXT" and (col.endswith(("_path", "_root")) or col in _PATH_KEYS):
                name = quote(col)
                conn.execute(f"UPDATE {quote(table)} SET {name}=fixture_path({name},0) WHERE {name} LIKE '/%'")
    for table in {"workspace_bindings"}.intersection(tables):
        for col in sorted(_BINDING_ROOT_LISTS):
            if col in {row[1] for row in _columns(conn, table)}:
                conn.execute(f"UPDATE {quote(table)} SET {quote(col)}='[]' WHERE {quote(col)}!='[]'")


def _expression(table: str, col: str, declared: str, primary: int, replica: int, stride: int):
    name = quote(col)
    if declared.upper() == "INTEGER" and (primary or col in {"rid", "fts_rid"} or (table, col) == ("maintenance_fts_delta_pending", "seq")):
        return f"{name}+{stride * replica}"
    if (table, col) in _SHARED_IDS:
        return name
    if col == "status" and table in _ACTIVE_TARGET:
        statuses = ", ".join(repr(value) for value in _INACTIVE_STATUS)
        return f"CASE WHEN lower({name}) IN ({statuses}) THEN '{_ACTIVE_TARGET[table]}' ELSE {name} END"
    if col in _LEASES.get(table, ()):
        return "0"
    if table == "workspace_bindings" and col in _BINDING_ROOT_LISTS:
        return "'[]'"
    if col.endswith("_json"):
        return f"fixture_json({name},{replica},0)"
    if col.endswith(("_path", "_root")) or col in _PATH_KEYS:
        return f"fixture_path({name},{replica})"
    if col in _DERIVED_KEY.get(table, ()) or is_identity(col) or primary and col != "owner_id":
        return f"fixture_identity({name},{replica})"
    return name


def _max_rowid(conn: sqlite3.Connection, tables) -> int:
    stride = 1
    for table, (_, without_rowid) in tables.items():
        if table in _SINGLETONS or without_rowid:
            continue
        lo, hi = conn.execute(f"SELECT min(rowid), max(rowid) FROM base.{quote(table)}").fetchone()
        if lo is not None:
            stride = max(stride, 2 * max(abs(lo), abs(hi)) + 1)
    return stride


def _extend_freelist(conn: sqlite3.Connection, target: int):
    present = _pragma(conn, "freelist_count")
    if present >= target:
        return
    # 先耗尽旧 freelist，再写入有限尺寸的真实页，最后释放。要扩的是空闲页布局。
    page = _pragma(conn, "page_size")
    conn.execute("PRAGMA secure_delete=OFF")
    conn.execute("CREATE TABLE fixture_freelist_scratch(padding BLOB)")
    try:
        remaining = target * page
        while remaining > 0:
            size = min(remaining, 16 * 1024 * 1024 - page)
            conn.execute("INSERT INTO fixture_freelist_scratch VALUES (zeroblob(?))", (size,))
            conn.commit()
            remaining -= size
    finally:
        conn.execute("DROP TABLE fixture_freelist_scratch")
        conn.commit()
    if _pragma(conn, "freelist_count") < target:
        raise ValueError("SQLite 空闲页压力未达到源库的指定倍数")


def _join_counts(conn: sqlite3.Connection, schema: str, tables, db_name: str):
    runtime = (
        ("task_runs", "task_id", "tasks", "task_id"),
        ("agent_runs", "task_run_id", "task_runs", "task_run_id"),
        ("agent_attempts", "agent_run_id", "agent_runs", "agent_run_id"),
        ("agent_runs", "current_attempt_id", "agent_attempts", "attempt_id"),
        ("tool_operations", "attempt_id", "agent_attempts", "attempt_id"),
        ("thread_stop_fences", "attempt_id", "agent_attempts", "attempt_id"),
        ("task_rollups", "task_id", "task_registry", "task_id"),
        ("events", "record_id", "records", "id"),
        ("maintenance_fts_delta", "rid", "records", "rowid"),
        ("maintenance_fts_docs", "record_id", "records", "id"),
    )
    checks = {}
    for child, key, parent, primary in runtime:
        if child not in tables or parent not in tables:
            continue
        if not any(col[1] == key for col in _columns(conn, child)):
            continue
        sql = (
            f"SELECT count(*) FROM {schema}.{quote(child)} c WHERE c.{quote(key)} IS NOT NULL "
            f"AND c.{quote(key)} != '' AND EXISTS (SELECT 1 FROM {schema}.{quote(parent)} p "
            f"WHERE p.{quote(primary)} = c.{quote(key)})"
        )
        checks[f"{child}.{key}->{parent}.{primary}"] = conn.execute(sql).fetchone()[0]
    if {"maintenance_fts_delta", "maintenance_fts_delta_pending"} <= tables.keys():
        checks["maintenance_fts_delta_pending.(rid,seq)->maintenance_fts_delta.(rid,seq)"] = conn.execute(
            f"SELECT count(*) FROM {schema}.maintenance_fts_delta_pending p "
            f"JOIN {schema}.maintenance_fts_delta d ON d.seq=p.seq AND d.rid=p.rid",
        ).fetchone()[0]
    if db_name == "local.db" and "records_fts" in tables and "records" in tables:
        checks["records_fts.id->records.id"] = conn.execute(
            f"SELECT count(*) FROM {schema}.records_fts f "
            f"WHERE EXISTS (SELECT 1 FROM {schema}.records r WHERE r.id=f.id)",
        ).fetchone()[0]
    return checks


def _copy_sqlite_rows(conn: sqlite3.Connection, table: str, without_rowid: bool, scale: int, stride: int):
    columns = _columns(conn, table)
    explicit_rowid = not without_rowid and not any(
        bool(col[5]) and col[2].upper() == "INTEGER"
        for col in columns
    )
    names = (["rowid"] if explicit_rowid else []) + [quote(col[1]) for col in columns]
    for replica in range(1, scale):
        expressions = ([f"rowid+{stride * replica}"] if explicit_rowid else []) + [
            _expression(table, col[1], col[2], col[5], replica, stride) for col in columns
        ]
        conn.execute(
            f"INSERT INTO main.{quote(table)} ({', '.join(names)}) "
            f"SELECT {', '.join(expressions)} FROM base.{quote(table)}",
        )
        conn.commit()


def checkpoint(path: Path):
    with closing(sqlite3.connect(path)) as conn:
        busy, _, _ = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if busy:
            raise ValueError(f"隔离副本无法完成 WAL checkpoint {path.name}")


def _adopt_fts_job(conn: sqlite3.Connection, path: Path, tables: dict) -> dict:
    """在隔离库保留已复制文档与增量，重新绑定物理库身份和验证边界。"""
    if "maintenance_fts_job" not in tables:
        return {"status": "absent"}
    phases = conn.execute("SELECT phase FROM maintenance_fts_job ORDER BY slot LIMIT 2").fetchall()
    if phases == [("complete",)]:
        return {"status": "complete_unchanged"}
    conn.row_factory = sqlite3.Row
    try:
        from agent_py_agent.agent.local_storage.maintenance import (
            _fts_job,
            _fts_pack,
            _read_rebuild_state,
        )

        job = _fts_job(conn)
        phase = job["phase"]
        if job["state"] != _fts_pack(_read_rebuild_state(conn)):
            raise ValueError("LOCAL_FTS_CLONE_STATE_MISMATCH：克隆库重建结构围栏未能核对")
        copied = conn.execute("SELECT count(*) FROM maintenance_fts_docs").fetchone()[0]
        shadow = conn.execute("SELECT count(*) FROM maintenance_fts_shadow").fetchone()[0]
        linked = conn.execute(
            "SELECT count(*) FROM maintenance_fts_docs d "
            "JOIN maintenance_fts_shadow s ON s.rowid=d.rid AND s.id=d.record_id",
        ).fetchone()[0]
        if copied != shadow or linked != copied:
            raise ValueError("LOCAL_FTS_CLONE_SHADOW_MISMATCH：克隆库的重建文档与影子索引不一致")
        st = path.stat()
        updates = {"identity": json.dumps([st.st_dev, st.st_ino]), "copied": copied}
        if phase == "copy":
            upper = conn.execute("SELECT max(rowid) FROM records").fetchone()[0]
            if upper is not None and (job["upper"] is None or upper > job["upper"]):
                updates["upper"] = upper
        elif phase in {"verify", "map", "map_gc"}:
            # 克隆改变正文 inode 和路径。已有影子与增量可保留，旧验证见证不能移植。
            updates |= {"phase": "delta", "verify_cursor": None, "verified_count": 0,
                        "verified_epoch": None, "directory": None}
        sql = "UPDATE maintenance_fts_job SET " + ", ".join(f"{quote(col)}=?" for col in updates) + " WHERE slot=1"
        with conn:
            conn.execute(sql, tuple(updates.values()))
        return {"status": "adopted", "source_phase": phase, "resume_phase": updates.get("phase", phase),
                "copied_documents": copied, "verification_replay_required": "phase" in updates}
    finally:
        conn.row_factory = None


def scale_database(path: Path, base: Path, scale: int, remap: Remap):
    with closing(sqlite3.connect(path, uri=True)) as conn:
        source_journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        # 输出在一次性私有目录内，出错则整棵树丢弃。源 WAL 已在 capture 副本重放。
        conn.execute("PRAGMA journal_mode=OFF")
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute("PRAGMA temp_store=FILE")
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("ATTACH DATABASE ? AS base", (base.as_uri() + "?mode=ro&immutable=1",))
        tables = _tables(conn)
        initial = {table: _table_count(conn, "base", table) for table in tables}
        before = {"auto_vacuum": _pragma(conn, "auto_vacuum"), "freelist_pages": _pragma(conn, "freelist_count")}
        relationships = _join_counts(conn, "base", tables, path.name)
        triggers = list(conn.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger'"))
        with conn:
            for name, _ in triggers:
                conn.execute(f"DROP TRIGGER {quote(name)}")
            _neutralize(conn, tables, remap)
        stride = _max_rowid(conn, tables)
        for table, (_, without_rowid) in tables.items():
            if table not in _SINGLETONS and initial[table]:
                _copy_sqlite_rows(conn, table, without_rowid, scale, stride)
        with conn:
            for _, sql in triggers:
                conn.execute(sql)
        fts_job = _adopt_fts_job(conn, path, tables)
        if before["auto_vacuum"] != 1 and before["freelist_pages"] and scale > 1:
            _extend_freelist(conn, before["freelist_pages"] * scale)
        final = {table: _table_count(conn, "main", table) for table in tables}
        for table, count in initial.items():
            expected = count if table in _SINGLETONS else count * scale
            if final[table] != expected:
                raise ValueError(f"{path.name}.{table} SQL 行数 {final[table]}，预期 {expected}")
        verified = _join_counts(conn, "main", tables, path.name)
        pending_link = "maintenance_fts_delta_pending.(rid,seq)->maintenance_fts_delta.(rid,seq)"
        if pending_link in verified and verified[pending_link] != final["maintenance_fts_delta_pending"]:
            raise ValueError(f"{path.name} FTS 待处理去重索引含悬空 (rid,seq)")
        for link, matches in relationships.items():
            if verified[link] != matches * scale:
                raise ValueError(f"{path.name} 关系 {link} 实际匹配 {verified[link]}，预期 {matches * scale}")
        source_fk = sum(1 for _ in conn.execute("PRAGMA base.foreign_key_check"))
        output_fk = sum(1 for _ in conn.execute("PRAGMA main.foreign_key_check"))
        if output_fk != source_fk * scale:
            raise ValueError(f"{path.name} SQLite 外键违规源 {source_fk}，输出 {output_fk}")
        check = conn.execute("PRAGMA main.quick_check").fetchone()[0]
        if check != "ok":
            raise ValueError(f"{path.name} SQLite quick_check 失败")
        if source_journal_mode == "wal":
            conn.execute("PRAGMA journal_mode=WAL")
        return {
            "source_rows": initial,
            "fts_job": fts_job,
            "rows": final,
            "source_relationships": relationships,
            "relationships": verified,
            "source_foreign_key_violations": source_fk,
            "foreign_key_violations": output_fk,
            "source_geometry": before,
            "geometry": {"auto_vacuum": _pragma(conn, "auto_vacuum"), "freelist_pages": _pragma(conn, "freelist_count")},
        }
