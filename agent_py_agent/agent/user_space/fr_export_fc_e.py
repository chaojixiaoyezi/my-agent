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
import logging
import os
import sqlite3
import stat
import time
import uuid
from contextlib import closing
from pathlib import Path

from ..common.nofollow_fs import ensure_private_dir
from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
from ..memory_archive.tokens import _TOKEN_TURNS_MARK_PREFIX, _token_projection
from ..path_access_policy import SQLITE_SIDECAR_SUFFIXES
from . import kept_files

_LOGGER = logging.getLogger(__name__)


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


# LLM: 写回的位置上本来就有一份：刚升级完就退回、原件还没收走的，或者当年读不懂、一直没接的。库里这一份才是后来一直在用的。
#   一样的留用；原件里的轮次库里都有，让它走开；别的连同它旁边的附属文件改名留着。坏一份只影响它自己，不能挡着所有人退回。
# 函数用途: 这个会话的旧库还要不要写；位置上有别的内容，先让它让出来。
def _database_is_there(path: Path, summary: tuple[int, str, str], turns: list[tuple[int, str, str, str]]) -> bool:
    if not any(os.path.lexists(f"{path}{suffix}") for suffix in ("", *SQLITE_SIDECAR_SUFFIXES)):
        return False
    older = None
    if not any(os.path.lexists(f"{path}{suffix}") for suffix in SQLITE_SIDECAR_SUFFIXES) and stat.S_ISREG(path.lstat().st_mode):
        try:
            with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro&immutable=1", uri=True)) as old:
                if old.execute("PRAGMA user_version").fetchone() == (1,):
                    older = old.execute("SELECT ordinal,turn_id,turn_total,payload FROM token_turns ORDER BY ordinal").fetchall()
                    if older == turns and old.execute(
                            "SELECT turn_count,cumulative_tokens,created_at FROM token_summary").fetchall() == [summary]:
                        return True
        except sqlite3.Error as exc:  # keep: 读不懂的原件不能挡着退回，和内容不同的一样改名留在旁边
            _LOGGER.warning("OLDER_SOURCE_UNREADABLE source=%s reason=%s", path, type(exc).__name__)
    if older is not None and older == turns[:len(older)]:
        path.unlink()
    else:
        kept_files.set_aside(path, beside=SQLITE_SIDECAR_SUFFIXES)
    return False


def _is_there(path: Path, body: bytes) -> bool:
    try:
        return path.read_bytes() == body
    except OSError:  # absent: 没有这一份；或者读不了，写回那一步会先把它改名留在旁边
        return False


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
    return [tuple(row) for row in summaries], turns_by_session, kept_json_rows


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
    summaries, turns_by_session, kept_json_rows = snapshot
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
            documents[dest_json] = (proj_bytes, time.time_ns())

    for json_key, (raw_body, mtime_ns) in kept_json_rows.items():
        if json_key in exported_json_keys:
            continue
        # 库里只有汇总、没有逐轮的账：旁边要是有旧库，那就是还没接、或者没接成的原件，旧版接着用它。
        documents[dest_root / "memory_archive" / "tokens" / json_key] = (raw_body, mtime_ns)

    for path, rows in databases.items():
        if not _database_is_there(path, *rows):
            _write_legacy_session_sqlite(path, *rows)
            synced_dirs.add(path.parent)
        written.append(path)
    # 读视图跟着库走：一样的不动，不一样的换上库里这一份。
    kept_files.write_back((path, body, mtime_ns) for path, (body, mtime_ns) in documents.items() if not _is_there(path, body))
    written.extend(documents)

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
