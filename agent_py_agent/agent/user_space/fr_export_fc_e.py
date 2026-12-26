"""126-E（O16 会话 token 账）退回 1208 导回适配。

1208（155d6e71a）按会话读取 memory_archive/tokens/{session_id}.sqlite3（schema v1:
token_turns + token_turn_by_id + token_summary, PRAGMA user_version=1）与配套读视图
memory_archive/tokens/{session_id}.json。
本模块将 runtime.db 中 tok_turns / tok_summary 的全部真实轮次（含原 ordinal 顺序、
重复 turn_id 与任意精度十进制整数总额）无损导出为旧版每会话 .sqlite3 及配套 .json，
并在原位导回时同一步清掉 runtime.db 中的 tok_* 行与启用标记。
"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import uuid
from contextlib import closing
from pathlib import Path

from ..common.nofollow_fs import ensure_private_dir
from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
from ..memory_archive.tokens import _TOKEN_TURNS_MARK_PREFIX, _token_mark_name, _token_projection
from . import kept_files


def _sync_parent_dir(directory: Path) -> None:
    if os.name == "nt":
        return
    dir_flags = os.O_RDONLY | (os.__dict__.get("O_DIRECTORY", 0))
    fd = os.open(directory, dir_flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def count_token_ledger_state(owner_root: Path) -> tuple[int, int]:
    """只读统计该 owner 下 (tok_summary 会话数, tok_turns 轮次数)。"""
    db_path = kept_files.db_path_for_root(Path(owner_root), "user")
    if not os.path.exists(db_path):
        return 0, 0
    with kept_files._borrow_read_connection(Path(owner_root), "user", writable_hint=False) as conn:
        sessions = 0
        turns = 0
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tok_summary' LIMIT 1"
        ).fetchone() is not None:
            sessions = int(conn.execute("SELECT COUNT(*) FROM tok_summary").fetchone()[0])
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tok_turns' LIMIT 1"
        ).fetchone() is not None:
            turns = int(conn.execute("SELECT COUNT(*) FROM tok_turns").fetchone()[0])
    return sessions, turns


class TokenLedgerExportConflict(ValueError):
    def __init__(self, path: Path, reason: str, count: int = 1):
        self.path, self.reason, self.count = path, reason, count
        super().__init__(f"MODEL_USAGE_EXPORT_CONFLICT: reason={reason} count={count} path={path}")


def _install_new_export(tmp: Path, dest: Path) -> None:
    try:
        os.link(tmp, dest)
    except FileExistsError as exc:
        raise TokenLedgerExportConflict(dest, "target_appeared") from exc
    tmp.unlink()


def _existing_export(path: Path, expected) -> bool:
    sqlite = path.suffix == ".sqlite3"
    if sqlite and any(os.path.lexists(f"{path}{suffix}") for suffix in ("-wal", "-shm", "-journal")):
        raise TokenLedgerExportConflict(path, "sqlite_sidecar_present")
    try:
        info = path.lstat()
    except FileNotFoundError:  # absent: there is no target to reuse
        return False
    except OSError as exc:
        raise TokenLedgerExportConflict(path, "unreadable_target") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise TokenLedgerExportConflict(path, "not_single_regular_file")
    try:
        if sqlite and expected is not None:
            with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro&immutable=1", uri=True)) as old:
                summary, turns = expected
                same = (
                    old.execute("PRAGMA user_version").fetchone() == (1,)
                    and old.execute("SELECT turn_count,cumulative_tokens,created_at FROM token_summary").fetchall() == [summary]
                    and old.execute("SELECT ordinal,turn_id,turn_total,payload FROM token_turns ORDER BY ordinal").fetchall() == turns
                )
        elif sqlite:
            same = False
        else:
            same = path.read_bytes() == expected
    except (OSError, sqlite3.Error) as exc:
        raise TokenLedgerExportConflict(path, "unreadable_target") from exc
    if not same:
        raise TokenLedgerExportConflict(path, "different_target")
    return True


def _write_atomic_bytes(dest: Path, body: bytes, *, mtime_ns: int | None = None) -> None:
    ensure_private_dir(dest.parent)
    tmp = dest.parent / f".{dest.name}.{uuid.uuid4().hex}.tmp"
    replaced = False
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        if mtime_ns is not None:
            os.utime(tmp, ns=(int(mtime_ns), int(mtime_ns)))
        _install_new_export(tmp, dest)
        replaced = True
    finally:
        if not replaced:
            try:
                tmp.unlink()
            except FileNotFoundError:  # absent: temp export file not created or already removed
                pass


def _write_legacy_session_sqlite(
    dest_db: Path,
    summary_row: tuple[int, str, str],
    turn_rows: list[tuple[int, str, str, str]],
) -> None:
    ensure_private_dir(dest_db.parent)
    tmp_db = dest_db.parent / f".{dest_db.name}.{uuid.uuid4().hex}.tmp"
    replaced = False
    try:
        fd = os.open(tmp_db, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(tmp_db)) as db:
            db.execute(f"PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}")
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            with db:
                db.execute(
                    "CREATE TABLE token_turns ("
                    "ordinal INTEGER PRIMARY KEY, turn_id TEXT NOT NULL, "
                    "turn_total TEXT NOT NULL, payload TEXT NOT NULL)"
                )
                db.execute("CREATE INDEX token_turn_by_id ON token_turns (turn_id, ordinal)")
                db.execute(
                    "CREATE TABLE token_summary ("
                    "turn_count INTEGER NOT NULL, cumulative_tokens TEXT NOT NULL, created_at TEXT NOT NULL)"
                )
                db.executemany(
                    "INSERT INTO token_turns(ordinal, turn_id, turn_total, payload) VALUES (?, ?, ?, ?)",
                    turn_rows,
                )
                db.execute(
                    "INSERT INTO token_summary(turn_count, cumulative_tokens, created_at) VALUES (?, ?, ?)",
                    summary_row,
                )
                db.execute("PRAGMA user_version=1")
        if os.name == "posix":
            os.chmod(tmp_db, 0o600)
        _install_new_export(tmp_db, dest_db)
        replaced = True
    finally:
        if not replaced:
            for suffix in ("", "-wal", "-shm", "-journal"):
                candidate = Path(f"{tmp_db}{suffix}") if suffix else tmp_db
                try:
                    candidate.unlink()
                except FileNotFoundError:  # absent: temp sqlite file or sidecar not created
                    pass


def _token_export_snapshot(conn, has_summary, has_turns, has_kept):
    summaries = (
        conn.execute(
            "SELECT root_key, session_id, turn_count, cumulative_tokens, created_at "
            "FROM tok_summary ORDER BY root_key, session_id"
        ).fetchall()
        if has_summary
        else []
    )
    turns_by_session: dict[tuple[str, str], list[tuple[int, str, str, str]]] = {}
    if has_turns:
        for rkey, sid, ordinal, tid, tot, payload in conn.execute(
            "SELECT root_key, session_id, ordinal, turn_id, turn_total, payload "
            "FROM tok_turns ORDER BY root_key, session_id, ordinal"
        ).fetchall():
            turns_by_session.setdefault((str(rkey), str(sid)), []).append(
                (int(ordinal), str(tid), str(tot), str(payload))
            )
    kept_json_rows: dict[str, tuple[bytes, int]] = {}
    if has_kept:
        for key, body, mtime_ns in conn.execute(
            "SELECT key, body, mtime_ns FROM kept_files WHERE family='user_token_ledger' ORDER BY key"
        ).fetchall():
            kept_json_rows[str(key)] = (bytes(body), int(mtime_ns))
    turns_taken_over = kept_files._query_family_enabled_in_db(conn, _token_mark_name("memory_archive/tokens"), "user")
    return [tuple(row) for row in summaries], turns_by_session, kept_json_rows, turns_taken_over


# LLM: 没接进来的旧用量文件（还没轮到它，或者读不懂）一直原样留在原处，旧版自己会读，不用写回，也不能因为它拒绝退回。
#   升级后头几个小时，总有人的旧用量还没接完。同一个会话库里也有账、旧文件也还在，才分不清以谁为准。
# 函数用途: 写回模型用量；两边都有账的会话拒绝，并说出是哪一份文件。
def export_checked_model_usage(owner_root: Path) -> list[Path]:
    from ..conversation.store_io import safe_file_stem
    from .fr_export_state import export_model_usage

    root = Path(owner_root)
    if kept_files.db_path_for_root(root, "user").exists():
        with kept_files._borrow_read_connection(root, "user", writable_hint=False) as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='model_usage_source_issues' AND type='table'").fetchone():
                issues = conn.execute("SELECT space, stem, reason, source_count FROM model_usage_source_issues "
                                      "WHERE stem<>'' ORDER BY space, stem, reason").fetchall()
                spaces = {str(row[0]) for row in issues}
                held = {(space, safe_file_stem(str(thread_id))) for space in spaces for (thread_id,) in conn.execute(
                    "SELECT DISTINCT thread_id FROM model_usage_events WHERE space=?", (space,))}
                for space, stem, reason, count in issues:
                    if (space, stem) in held:
                        raise TokenLedgerExportConflict(root.joinpath(*space.split("/"), f"{stem}.jsonl"), str(reason), int(count))
    return export_model_usage(root)


def export_token_ledgers_to_1208(
    owner_root: Path,
    *,
    target_root: Path | None = None,
) -> list[Path]:
    """导出 runtime.db 中全部会话 token 账为 1208 兼容的 {session_id}.sqlite3 与 {session_id}.json。"""
    root = Path(owner_root)
    dest_root = root if target_root is None else Path(target_root)
    in_place = target_root is None or dest_root.resolve(strict=False) == root.resolve(strict=False)
    db_path = kept_files.db_path_for_root(root, "user")
    if not os.path.exists(db_path):
        return []

    with kept_files._borrow_read_connection(root, "user", writable_hint=False) as conn:
        has_summary = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tok_summary' LIMIT 1"
            ).fetchone()
            is not None
        )
        has_turns = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tok_turns' LIMIT 1"
            ).fetchone()
            is not None
        )
        has_kept = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_files' LIMIT 1"
            ).fetchone()
            is not None
        )
        snapshot = _token_export_snapshot(conn, has_summary, has_turns, has_kept)
    summaries, turns_by_session, kept_json_rows, turns_taken_over = snapshot
    orphan_sessions = turns_by_session.keys() - {(r[0], r[1]) for r in summaries}
    if orphan_sessions:
        raise TokenLedgerExportConflict(root, "session_summary_missing", len(orphan_sessions))

    written: list[Path] = []
    synced_dirs: set[Path] = set()
    exported_json_keys: set[str] = set()
    databases = {}
    documents = {}

    for rkey_raw, sid_raw, turn_count_raw, cumulative_raw, created_at_raw in summaries:
        rkey = str(rkey_raw)
        sid = str(sid_raw)
        turn_count = int(turn_count_raw)
        cumulative_str = str(cumulative_raw)
        created_at = str(created_at_raw)
        turn_rows = turns_by_session.get((rkey, sid), [])

        dest_dir = dest_root.joinpath(*rkey.split("/"))
        dest_db = dest_dir / f"{sid}.sqlite3"
        databases[dest_db] = ((turn_count, cumulative_str, created_at), turn_rows)

        dest_json = dest_dir / f"{sid}.json"
        json_key = f"{sid}.json"
        if rkey == "memory_archive/tokens" and json_key in kept_json_rows:
            raw_body, mtime_ns = kept_json_rows[json_key]
            documents[dest_json] = (raw_body, mtime_ns)
            exported_json_keys.add(json_key)
        else:
            latest_obj = json.loads(turn_rows[-1][3]) if turn_rows else None
            summary_dict = {
                "session_id": sid,
                "turn_count": turn_count,
                "cumulative_tokens": int(cumulative_str),
                "created_at": created_at,
            }
            proj_bytes = json.dumps(
                _token_projection(summary_dict, latest_obj),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            ).encode("utf-8")
            documents[dest_json] = (proj_bytes, None)

    for json_key, (raw_body, mtime_ns) in kept_json_rows.items():
        if json_key in exported_json_keys:
            continue
        dest_json = dest_root / "memory_archive" / "tokens" / json_key
        if turns_taken_over:  # 逐轮的账还没接过，旁边那个旧库就是原件，旧版接着用它
            databases[dest_json.with_suffix(".sqlite3")] = None
        documents[dest_json] = (raw_body, mtime_ns)

    # 两边全部比较结束再落第一份；同一会话里 JSON 有分歧时不抢先写另一半 SQLite。
    reused = {path for path, rows in databases.items() if _existing_export(path, rows)}
    reused.update(path for path, (body, _) in documents.items() if _existing_export(path, body))
    for path, rows in databases.items():
        if rows is not None:
            if path not in reused:
                _write_legacy_session_sqlite(path, *rows)
                synced_dirs.add(path.parent)
            written.append(path)
    for path, (body, mtime_ns) in documents.items():
        if path not in reused:
            _write_atomic_bytes(path, body, mtime_ns=mtime_ns)
            synced_dirs.add(path.parent)
        written.append(path)

    for directory in synced_dirs:
        _sync_parent_dir(directory)

    if in_place:
        with kept_files.transaction(root, scope="user", durable=True) as conn:
            if _token_export_snapshot(conn, has_summary, has_turns, has_kept) != snapshot:
                raise TokenLedgerExportConflict(root, "source_changed")
            if has_turns:
                conn.execute("DELETE FROM tok_turns")
            if has_summary:
                conn.execute("DELETE FROM tok_summary")
            if has_kept:
                conn.execute("DELETE FROM kept_files WHERE family='user_token_ledger'")
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_families' LIMIT 1"
            ).fetchone() is not None:
                conn.execute(
                    "DELETE FROM kept_families WHERE family='user_token_ledger' OR family LIKE ?",
                    (f"{_TOKEN_TURNS_MARK_PREFIX}%",),
                )
        kept_files.close_connections(root, scope="user")

    return written
