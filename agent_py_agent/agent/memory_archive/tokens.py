# LLM: 本模块拥有唯一估算口径及用量账；有界小对象直接编码，其余流式统计，不改变UTF8/字符上界、结构开销或异常回退，联测容量调用方。
#   2026-10-05 estcache：容器估算加"内容指纹 → 单条长度"进程内 LRU 缓存与序列/映射合成——只在
#   能证明"逐元素独立编码与整段编码逐位一致"时走合成；指纹不可用（非 str 键、未知对象）或元素
#   编码抛 TypeError/ValueError 时整体回退原口径；缓存不落盘、不跨进程，估算值不因缓存状态改变。
# 模块用途: 为记忆及模型输入提供保守估算和账本记录；估算不是供应商实耗，读取估算本身不写账。

from __future__ import annotations

"""conservative token estimation helpers for memory budgeting.

新手说明:
这里不是精确 tokenizer，也不假装精确。
它只给压缩前 hook、状态面板和预算提示一个偏保守的估算，避免中文、英文和工具大结果被严重低估。
"""

import json
import math
import os
import stat
import threading
from collections import OrderedDict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..common.hot_json import json_value_type
from ..common.json_io import locked_json_path, write_private_text_file_if_changed_unlocked


@dataclass(frozen=True)
class TurnTokenUsage:
    """Bundle for append_session_token_usage keyword parameters."""

    session_id: str
    turn_id: str
    input_tokens: int
    output_tokens: int
    tool_tokens: int
    created_at: str


# 小对象复用公开直接编码入口，避免高频窗口试算积累流式编码器闭包；大对象仍不复制整份JSON。
_SMALL_JSON_MAX_BYTES = 512 * 1024
# 小 JSON 判定允许的最大嵌套深度；超过视为大对象，按大对象路径处理（无物理单位）。
_SMALL_JSON_MAX_DEPTH = 64
# 单条长度缓存的条目上限：一个模型回合的活跃消息为千条量级，4096 条覆盖整批历史加少量抖动。
_ITEM_LENGTH_CACHE_MAX_ENTRY_COUNT = 4096
# 进程内单条长度缓存：指纹(int) → 打包长度(int)；有界 LRU，满了淘汰最久未用条目。
# 上界：4096 条 × 每条（两个 int + 字典槽）约 200 字节 ≈ 800KB；实测 1200 条 2KB 消息约 0.2MB。
_ITEM_LENGTH_CACHE: OrderedDict[int, int] = OrderedDict()
# 叶子锁只保护 LRU 的复合操作；编码、指纹计算和 I/O 都不得持有它。
_ITEM_LENGTH_CACHE_LOCK = threading.Lock()
_TOKEN_CARRY_TURN_ID = "__sqlite_carry__"
_TOKEN_TURNS_MARK_PREFIX = "user_token_turns:"
_ENABLED_TOKEN_ROOTS: set[str] = set()
_CLEANED_LEGACY_TOKEN_ROOTS: set[str] = set()
_TOKEN_CLOSE_HOOK_REGISTERED = False


def _ensure_token_close_hook(kept) -> None:
    global _TOKEN_CLOSE_HOOK_REGISTERED
    if not _TOKEN_CLOSE_HOOK_REGISTERED:
        _TOKEN_CLOSE_HOOK_REGISTERED = True
        kept.register_close_hook(_on_token_kept_close)


def _on_token_kept_close(root: Path | None) -> None:
    if root is None:
        _ENABLED_TOKEN_ROOTS.clear()
        _CLEANED_LEGACY_TOKEN_ROOTS.clear()
        return
    prefix = f"{Path(os.path.abspath(root))}:"
    for key in [k for k in _ENABLED_TOKEN_ROOTS if k.startswith(prefix)]:
        _ENABLED_TOKEN_ROOTS.discard(key)
    for key in [k for k in _CLEANED_LEGACY_TOKEN_ROOTS if k.startswith(prefix)]:
        _CLEANED_LEGACY_TOKEN_ROOTS.discard(key)


def _token_runtime_target(path: Path) -> tuple[Path, str] | None:
    from ..user_space.kept_file_families import extract_user_owner_root

    split = extract_user_owner_root(Path(os.path.abspath(path)).parts)
    if split is None or len(split[1]) < 2:
        return None
    owner_root, remainder = split
    return owner_root, "/".join(remainder[:-1])


def _token_mark_name(root_key: str) -> str:
    return f"{_TOKEN_TURNS_MARK_PREFIX}{root_key}"


def _token_cache_key(owner_root: Path, root_key: str) -> str:
    return f"{Path(os.path.abspath(owner_root))}:{root_key}"


def _is_token_turns_marked(owner_root: Path, root_key: str) -> bool:
    from ..user_space import kept_files

    _ensure_token_close_hook(kept_files)
    cache_key = _token_cache_key(owner_root, root_key)
    if cache_key in _ENABLED_TOKEN_ROOTS:
        return True
    db_path = kept_files.db_path_for_root(owner_root, "user")
    if not os.path.exists(db_path):
        return False
    mark_name = _token_mark_name(root_key)
    with kept_files._borrow_read_connection(owner_root, "user", writable_hint=False) as conn:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_families' LIMIT 1"
        ).fetchone()
        if has_table is None:
            return False
        row = conn.execute(
            "SELECT enabled FROM kept_families WHERE family=?",
            (mark_name,),
        ).fetchone()
    if row is not None and int(row[0]) == 1:
        _ENABLED_TOKEN_ROOTS.add(cache_key)
        return True
    return False


# LLM: 同一sort/default JSON序列按结构上界选择有界直接编码或流式累计；估算数值及异常回退不变，最大单值/字典排序仍需内存。
# 函数用途: 有界估算输入，避免大历史副本和高频小请求的编码器积累，保持既有预算口径，不发请求或写账。
def estimate_tokens(payload: Any) -> int:
    composed = _composed_lengths(payload)
    if composed is None:
        composed = _payload_lengths(payload)
    chars, utf8_bytes = composed
    return _tokens_from_lengths(chars, utf8_bytes, payload)


# LLM: 已序列化片段必须来自原JSON格式；structure只保留原顶层形状供同一开销公式，不承担内容权威或错误修复。
# 函数用途: 对可重放大数组的JSON字符流使用原token估算，避免先物化整份数组；不发请求或写账。
def estimate_tokens_from_json_parts(parts, *, structure: Any) -> int:
    chars = utf8_bytes = 0
    iterator = iter(parts)
    try:
        for part in iterator:
            chars += len(part)
            utf8_bytes += sum(len(part[offset:offset + 8192].encode('utf-8')) for offset in range(0, len(part), 8192))
    finally:
        close = getattr(iterator, 'close', None)
        if close is not None:
            close()
    return _tokens_from_lengths(chars, utf8_bytes, structure)


# LLM: 普通值与显式JSON流共享唯一舍入和结构开销口径，不新增tokenizer或供应商usage推断。
# 函数用途: 根据完整字符/UTF8计数计算原保守token上界。
def _tokens_from_lengths(chars: int, utf8_bytes: int, structure: Any) -> int:
    if not chars:
        return 1
    return max(1, math.ceil(utf8_bytes / 3), math.ceil(chars / 3)) + _structured_overhead(structure)


def token_ledger_dir(root: str | Path) -> Path:

    return Path(root) / "memory_archive" / "tokens"


def _token_ledger_path(root: str | Path, session_id: str) -> Path:
    if any(separator in session_id for separator in ("/", "\\")):
        raise ValueError("会话 token 账本只接受单个会话标识")
    return token_ledger_dir(root) / f"{session_id}.json"


def _unlink_legacy_token_sqlite(db_file: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = Path(f"{db_file}{suffix}") if suffix else db_file
        try:
            candidate.unlink()
        except FileNotFoundError:  # absent: legacy session token sqlite or sidecar not present
            pass


def _first_runtime_token_total(conn, root_key: str, session_id: str, turn_id: str):
    return conn.execute(
        "SELECT turn_total FROM tok_turns "
        "WHERE root_key = ? AND session_id = ? AND turn_id = ? ORDER BY ordinal LIMIT 1",
        (root_key, session_id, turn_id),
    ).fetchone()


def _missing_runtime_token_turns(conn, root_key: str, session_id: str, ledger: dict[str, Any]):
    seen: set[str] = set()
    for turn in ledger.get("turns", []):
        if _is_token_carry(turn):
            continue
        turn_id = str(turn.get("turn_id", ""))
        if turn_id not in seen and _first_runtime_token_total(conn, root_key, session_id, turn_id) is None:
            seen.add(turn_id)
            yield turn


def _insert_runtime_token_turn(
    conn, root_key: str, session_id: str, summary: dict[str, Any], turn: dict[str, Any],
) -> None:
    _add_to_token_summary(summary, turn)
    ordinal, turn_id, turn_total_str, payload_str = _token_turn_row(summary["turn_count"], turn)
    conn.execute(
        "INSERT INTO tok_turns(root_key, session_id, ordinal, turn_id, turn_total, payload) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (root_key, session_id, ordinal, turn_id, turn_total_str, payload_str),
    )


def _read_runtime_token_summary(conn, root_key: str, session_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT turn_count, cumulative_tokens, created_at FROM tok_summary "
        "WHERE root_key = ? AND session_id = ?",
        (root_key, session_id),
    ).fetchone()
    if row is None:
        return None
    return {
        "session_id": session_id,
        "turn_count": int(row[0]),
        "cumulative_tokens": int(row[1]),
        "created_at": str(row[2]),
    }


def _upsert_runtime_token_summary(conn, root_key: str, session_id: str, summary: dict[str, Any]) -> None:
    conn.execute(
        """INSERT INTO tok_summary(root_key, session_id, turn_count, cumulative_tokens, created_at)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(root_key, session_id) DO UPDATE SET
               turn_count = excluded.turn_count,
               cumulative_tokens = excluded.cumulative_tokens,
               created_at = excluded.created_at""",
        (root_key, session_id, summary["turn_count"], str(summary["cumulative_tokens"]), summary["created_at"]),
    )


def _import_one_legacy_session_in_tx(
    conn,
    owner_root: Path,
    root_key: str,
    tok_dir: Path,
    session_id: str,
) -> Path | None:
    from ..io.sqlite_pool import open_budgeted_sqlite
    from ..user_space import kept_files

    json_path = tok_dir / f"{session_id}.json"
    db_file = tok_dir / f"{session_id}.sqlite3"
    legacy = _read_token_ledger_json(json_path, session_id, prefer_newer_disk=True)
    has_db = False
    if os.path.isfile(db_file):
        uri = db_file.absolute().as_uri() + "?mode=ro"
        with closing(open_budgeted_sqlite(db_file, uri, uri=True)) as old_db, old_db:
            old_db.execute("BEGIN")
            if old_db.execute("PRAGMA user_version").fetchone()[0]:
                has_db = True
                old_summary = _read_token_summary(old_db, session_id)
                old_rows = old_db.execute(
                    "SELECT ordinal, turn_id, turn_total, payload FROM token_turns ORDER BY ordinal"
                ).fetchall()
    existing_summary = _read_runtime_token_summary(conn, root_key, session_id)
    if existing_summary is not None:
        if has_db:
            for _ord, _tid, _tot, raw_payload in old_rows:
                turn_obj = json.loads(raw_payload)
                tid = str(turn_obj.get("turn_id", ""))
                if _first_runtime_token_total(conn, root_key, session_id, tid) is None:
                    _insert_runtime_token_turn(conn, root_key, session_id, existing_summary, turn_obj)
            _upsert_runtime_token_summary(conn, root_key, session_id, existing_summary)
        return db_file if os.path.lexists(db_file) else None

    if has_db:
        conn.executemany(
            "INSERT INTO tok_turns(root_key, session_id, ordinal, turn_id, turn_total, payload) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ((root_key, session_id, int(r[0]), str(r[1]), str(r[2]), str(r[3])) for r in old_rows),
        )
        summary = dict(old_summary)
        latest = json.loads(old_rows[-1][3]) if old_rows else None
        if legacy and legacy != _token_projection(summary, latest):
            for missing in _missing_runtime_token_turns(conn, root_key, session_id, legacy):
                _insert_runtime_token_turn(conn, root_key, session_id, summary, missing)
                latest = missing
        _upsert_runtime_token_summary(conn, root_key, session_id, summary)
        if kept_files.active_ref(json_path) is not None and not legacy:
            proj_text = json.dumps(
                _token_projection(summary, latest), ensure_ascii=False, indent=2, sort_keys=True
            )
            kept_files.write(json_path, proj_text.encode("utf-8"))
        return db_file

    if legacy:
        full = _full_legacy_token_ledger(legacy, session_id)
        for ordinal, turn in enumerate(full["turns"], start=1):
            ord_num, tid, tot_str, payload_str = _token_turn_row(ordinal, turn)
            conn.execute(
                "INSERT INTO tok_turns(root_key, session_id, ordinal, turn_id, turn_total, payload) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (root_key, session_id, ord_num, tid, tot_str, payload_str),
            )
        summary = {
            "session_id": session_id,
            "turn_count": full["turn_count"],
            "cumulative_tokens": full["cumulative_tokens"],
            "created_at": full["created_at"],
        }
        _upsert_runtime_token_summary(conn, root_key, session_id, summary)
    return db_file if os.path.lexists(db_file) else None


def _ensure_token_turns_active(owner_root: Path, root_key: str, tok_dir: Path) -> None:
    from ..user_space import kept_files

    _ensure_token_close_hook(kept_files)
    cache_key = _token_cache_key(owner_root, root_key)
    if cache_key in _ENABLED_TOKEN_ROOTS or _is_token_turns_marked(owner_root, root_key):
        if kept_files.is_writable_process() and cache_key not in _CLEANED_LEGACY_TOKEN_ROOTS:
            _CLEANED_LEGACY_TOKEN_ROOTS.add(cache_key)
            if os.path.isdir(tok_dir):
                sqlite_files = [
                    Path(entry.path)
                    for entry in os.scandir(tok_dir)
                    if not entry.name.startswith(".")
                    and entry.name.endswith(".sqlite3")
                    and entry.is_file(follow_symlinks=False)
                ]
                if sqlite_files:
                    with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
                        for db_file in sorted(sqlite_files):
                            _import_one_legacy_session_in_tx(conn, owner_root, root_key, tok_dir, db_file.stem)
                    for db_file in sqlite_files:
                        _unlink_legacy_token_sqlite(db_file)
        return

    kept_files.active_dir(tok_dir)
    mark_name = _token_mark_name(root_key)
    to_unlink: list[Path] = []
    with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
        row = conn.execute(
            "SELECT enabled FROM kept_families WHERE family=?",
            (mark_name,),
        ).fetchone()
        if row is None or int(row[0]) != 1:
            session_ids: set[str] = set()
            if root_key == "memory_archive/tokens":
                for (key,) in conn.execute(
                    "SELECT key FROM kept_files WHERE family='user_token_ledger'"
                ).fetchall():
                    key_str = str(key)
                    if key_str.endswith(".json") and "/" not in key_str:
                        session_ids.add(key_str[:-5])
            if os.path.isdir(tok_dir):
                with os.scandir(tok_dir) as entries:
                    for entry in entries:
                        if entry.name.startswith(".") or not entry.is_file(follow_symlinks=False):
                            continue
                        if entry.name.endswith(".sqlite3"):
                            session_ids.add(entry.name[:-8])
                        elif entry.name.endswith(".json"):
                            session_ids.add(entry.name[:-5])
            for sid in sorted(session_ids):
                db_file = _import_one_legacy_session_in_tx(conn, owner_root, root_key, tok_dir, sid)
                if db_file is not None:
                    to_unlink.append(db_file)
            conn.execute(
                """INSERT INTO kept_families(family, enabled, changes)
                   VALUES (?, 1, ?)
                   ON CONFLICT(family) DO UPDATE SET
                       enabled = 1,
                       changes = kept_families.changes + excluded.changes""",
                (mark_name, len(session_ids)),
            )
    _ENABLED_TOKEN_ROOTS.add(cache_key)
    _CLEANED_LEGACY_TOKEN_ROOTS.add(cache_key)
    for db_file in to_unlink:
        _unlink_legacy_token_sqlite(db_file)


def append_session_token_usage(
    root: str | Path,
    *,
    usage: TurnTokenUsage,
) -> dict[str, Any]:
    from ..user_space import kept_files

    session_id = str(usage.session_id)
    path = _token_ledger_path(root, session_id)
    turn = {
        "turn_id": str(usage.turn_id),
        "created_at": str(usage.created_at),
        "input_tokens": max(0, int(usage.input_tokens)),
        "output_tokens": max(0, int(usage.output_tokens)),
        "tool_tokens": max(0, int(usage.tool_tokens)),
    }
    turn["turn_total"] = turn["input_tokens"] + turn["output_tokens"] + turn["tool_tokens"]
    # 事务是轮次权威。保持原路径锁直到旧读者投影发布，防止迟到的发布覆盖更新的累计值。
    with locked_json_path(path):
        ref = kept_files.active_ref(path)
        target = _token_runtime_target(path) if ref is not None else None
        if ref is not None and target is not None:
            owner_root, root_key = target
            _ensure_token_turns_active(owner_root, root_key, path.parent)
            proj_error: OSError | None = None
            with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
                turn_total, summary = _commit_runtime_token_turn(conn, owner_root, root_key, path, session_id, turn)
                conn.execute("SAVEPOINT tok_projection")
                try:
                    write_private_text_file_if_changed_unlocked(
                        path, json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True)
                    )
                except OSError as exc:
                    conn.execute("ROLLBACK TO SAVEPOINT tok_projection")
                    conn.execute("RELEASE SAVEPOINT tok_projection")
                    proj_error = exc
                else:
                    conn.execute("RELEASE SAVEPOINT tok_projection")
                    if os.path.isfile(path):
                        try:
                            path.unlink()
                        except FileNotFoundError:  # absent: disk legacy json file already removed concurrently
                            pass
            if proj_error is not None:
                raise OSError(
                    "TOKEN_LEDGER_PROJECTION_FAILED：轮次已提交，使用原 turn_id 重试以修复 JSON 读视图"
                ) from proj_error
        else:
            turn_total, summary = _commit_token_turn(path, session_id, turn)
            try:
                write_private_text_file_if_changed_unlocked(
                    path, json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True)
                )
            except OSError as exc:
                raise OSError(
                    "TOKEN_LEDGER_PROJECTION_FAILED：轮次已提交，使用原 turn_id 重试以修复 JSON 读视图"
                ) from exc
    return {
        "path": str(path),
        "session_id": session_id,
        "turn_id": turn["turn_id"],
        "turn_total": turn_total,
        "cumulative_tokens": summary["cumulative_tokens"],
        "turn_count": summary["turn_count"],
    }


def materialize_session_token_ledger_json(root: str | Path, session_id: str) -> dict[str, Any]:
    """展开完整 JSON 账本，包含尚未导入的降级写入，保留原持久化数据。"""
    from ..common.nofollow_fs import stat_regular_file_beneath
    from ..io.sqlite_pool import open_budgeted_sqlite
    from ..user_space import kept_files

    session_id = str(session_id)
    path = _token_ledger_path(root, session_id)
    target = _token_runtime_target(path)
    if target is not None and (kept_files.is_writable_process() or _is_token_turns_marked(*target)):
        owner_root, root_key = target
        if kept_files.is_writable_process():
            _ensure_token_turns_active(owner_root, root_key, path.parent)
        with locked_json_path(path):
            legacy = _read_token_ledger_json(path, session_id, prefer_newer_disk=True)
            with kept_files._borrow_read_connection(owner_root, "user") as conn:
                summary = _read_runtime_token_summary(conn, root_key, session_id)
                if summary is None:
                    return _full_legacy_token_ledger(legacy, session_id)
                turns = [
                    json.loads(payload)
                    for (payload,) in conn.execute(
                        "SELECT payload FROM tok_turns WHERE root_key = ? AND session_id = ? ORDER BY ordinal",
                        (root_key, session_id),
                    )
                ]
                if legacy != _token_projection(summary, turns[-1] if turns else None):
                    for turn in _missing_runtime_token_turns(conn, root_key, session_id, legacy):
                        _add_to_token_summary(summary, turn)
                        turns.append(turn)
                return {**summary, "turns": turns}

    database = path.with_suffix(".sqlite3")
    with locked_json_path(path):
        legacy = _read_token_ledger_json(path, session_id)
        try:
            stat_regular_file_beneath(database.parent, (database.name,))
        except FileNotFoundError:
            return _full_legacy_token_ledger(legacy, session_id)
        uri = database.absolute().as_uri() + "?mode=ro"
        with closing(open_budgeted_sqlite(database, uri, uri=True)) as db, db:
            db.execute("BEGIN")
            if not db.execute("PRAGMA user_version").fetchone()[0]:
                return _full_legacy_token_ledger(legacy, session_id)
            summary = _read_token_summary(db, session_id)
            turns = [json.loads(payload) for (payload,) in db.execute(
                "SELECT payload FROM token_turns ORDER BY ordinal"
            )]
            if legacy != _token_projection(summary, turns[-1] if turns else None):
                for turn in _missing_token_turns(db, legacy):
                    _add_to_token_summary(summary, turn)
                    turns.append(turn)
            return {**summary, "turns": turns}


def _commit_runtime_token_turn(
    conn,
    owner_root: Path,
    root_key: str,
    path: Path,
    session_id: str,
    turn: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    legacy = _read_token_ledger_json(path, session_id, prefer_newer_disk=True)
    summary = _read_runtime_token_summary(conn, root_key, session_id)
    ready = summary is not None
    if summary is None:
        full = _full_legacy_token_ledger(legacy, session_id)
        for ordinal, old_turn in enumerate(full["turns"], start=1):
            ord_num, tid, tot_str, payload_str = _token_turn_row(ordinal, old_turn)
            conn.execute(
                "INSERT INTO tok_turns(root_key, session_id, ordinal, turn_id, turn_total, payload) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (root_key, session_id, ord_num, tid, tot_str, payload_str),
            )
        summary = {
            "session_id": session_id,
            "turn_count": full["turn_count"],
            "cumulative_tokens": full["cumulative_tokens"],
            "created_at": full["created_at"],
        }
        _upsert_runtime_token_summary(conn, root_key, session_id, summary)
    original_count = summary["turn_count"]
    row = conn.execute(
        "SELECT payload FROM tok_turns WHERE root_key = ? AND session_id = ? ORDER BY ordinal DESC LIMIT 1",
        (root_key, session_id),
    ).fetchone()
    latest = json.loads(row[0]) if row is not None else None
    if ready and legacy != _token_projection(summary, latest):
        for missing in _missing_runtime_token_turns(conn, root_key, session_id, legacy):
            _insert_runtime_token_turn(conn, root_key, session_id, summary, missing)
            latest = missing
    previous = _first_runtime_token_total(conn, root_key, session_id, turn["turn_id"])
    if previous is None:
        _insert_runtime_token_turn(conn, root_key, session_id, summary, turn)
        latest = turn
        turn_total = turn["turn_total"]
    else:
        turn_total = int(previous[0])
    if summary["turn_count"] != original_count:
        _upsert_runtime_token_summary(conn, root_key, session_id, summary)
    return turn_total, _token_projection(summary, latest)


def _commit_token_turn(path: Path, session_id: str, turn: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
    from ..io.sqlite_pool import open_budgeted_sqlite
    from ..io.sqlite_scope import ensure_private_sqlite_beneath

    database = path.with_suffix(".sqlite3")
    database.parent.mkdir(parents=True, exist_ok=True)  # 原来由旁边的锁文件带出；投影进库后没有人再建它。
    info = ensure_private_sqlite_beneath(database.parent, (database.name,))
    if os.name != "nt" and stat.S_IMODE(info.st_mode) & 0o077:
        os.chmod(database, 0o600, follow_symlinks=False)
    uri = database.absolute().as_uri() + "?mode=rw"
    with closing(open_budgeted_sqlite(database, uri, uri=True)) as db, db:
        db.execute(f"PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}")
        db.execute("PRAGMA synchronous=FULL")
        ready = db.execute("PRAGMA user_version").fetchone()[0]
        if not ready:
            db.execute("PRAGMA auto_vacuum=INCREMENTAL")
        db.execute("BEGIN IMMEDIATE")
        legacy = _read_token_ledger_json(path, session_id)
        if not ready:
            _migrate_token_ledger(db, _full_legacy_token_ledger(legacy, session_id))
        summary = _read_token_summary(db, session_id)
        original_count = summary["turn_count"]
        row = db.execute("SELECT payload FROM token_turns ORDER BY ordinal DESC LIMIT 1").fetchone()
        latest = json.loads(row[0]) if row is not None else None
        # 正常追加只核对两行读视图。1203 追加后才按原 turn_id 补录真实轮次。
        if ready and legacy != _token_projection(summary, latest):
            for missing in _missing_token_turns(db, legacy):
                _insert_token_turn(db, summary, missing)
                latest = missing
        # 旧账若已含重复 ID，原样保留历史和累计值，幂等重试固定命中第一条。
        previous = _first_token_total(db, turn["turn_id"])
        if previous is None:
            _insert_token_turn(db, summary, turn)
            latest = turn
            turn_total = turn["turn_total"]
        else:
            turn_total = int(previous[0])
        if summary["turn_count"] != original_count:
            db.execute("UPDATE token_summary SET turn_count = ?, cumulative_tokens = ?, created_at = ?",
                       (summary["turn_count"], str(summary["cumulative_tokens"]), summary["created_at"]))

    return turn_total, _token_projection(summary, latest)


def _read_token_summary(db, session_id: str) -> dict[str, Any]:
    count, cumulative, created_at = db.execute(
        "SELECT turn_count, cumulative_tokens, created_at FROM token_summary"
    ).fetchone()
    return {
        "session_id": session_id,
        "turn_count": count,
        "cumulative_tokens": int(cumulative),
        "created_at": created_at,
    }


def _token_projection(summary: dict[str, Any], latest: dict[str, Any] | None) -> dict[str, Any]:
    if latest is None:
        if summary["turn_count"]:
            raise ValueError("TOKEN_LEDGER_SQLITE_TURNS：SQLite 账本缺少历史轮次，请从备份恢复后重试")
        return {**summary, "turns": []}
    turns = [latest]
    if summary["turn_count"] > 1:
        # 1203 在追加时直接对 turns 求和。进位行仅承载已折叠的历史总额。
        turns.insert(0, {
            "turn_id": _TOKEN_CARRY_TURN_ID,
            "synthetic_carry": True,
            "turn_total": summary["cumulative_tokens"] - _turn_total(latest),
        })
    return {**summary, "turns": turns}


def _turn_total(turn: dict[str, Any]) -> int:
    return int(turn.get("turn_total", 0) or 0)


def _is_token_carry(turn: dict[str, Any]) -> bool:
    return turn.get("turn_id") == _TOKEN_CARRY_TURN_ID and turn.get("synthetic_carry") is True


def _first_token_total(db, turn_id: str):
    return db.execute(
        "SELECT turn_total FROM token_turns WHERE turn_id = ? ORDER BY ordinal LIMIT 1", (turn_id,),
    ).fetchone()


def _missing_token_turns(db, ledger: dict[str, Any]):
    seen = set()
    for turn in ledger.get("turns", []):
        if _is_token_carry(turn):
            continue
        turn_id = str(turn.get("turn_id", ""))
        if turn_id not in seen and _first_token_total(db, turn_id) is None:
            seen.add(turn_id)
            yield turn


def _add_to_token_summary(summary: dict[str, Any], turn: dict[str, Any]) -> None:
    summary["turn_count"] += 1
    summary["cumulative_tokens"] += _turn_total(turn)
    summary["created_at"] = max(summary["created_at"], str(turn.get("created_at") or ""))


def _insert_token_turn(db, summary: dict[str, Any], turn: dict[str, Any]) -> None:
    _add_to_token_summary(summary, turn)
    db.execute("INSERT INTO token_turns VALUES (?, ?, ?, ?)", _token_turn_row(summary["turn_count"], turn))


def _token_turn_row(ordinal: int, turn: dict[str, Any]) -> tuple[int, str, str, str]:
    return (ordinal, str(turn.get("turn_id", "")), str(_turn_total(turn)),
            json.dumps(turn, ensure_ascii=True))


def _read_token_ledger_json(
    path: Path, session_id: str, *, prefer_newer_disk: bool = False,
) -> dict[str, Any]:
    from ..common.nofollow_fs import read_text_beneath
    from ..user_space import kept_files

    try:
        if kept_files.active_ref(path) is not None:
            content: str | None = None
            kept_mtime = -1
            found = kept_files.read_with_stat(path)
            if found is not None:
                content = found[0].decode("utf-8")
                kept_mtime = found[1].st_mtime_ns
            if prefer_newer_disk and os.path.isfile(path):
                try:
                    disk_mtime = path.lstat().st_mtime_ns
                except FileNotFoundError:  # absent: disk json file removed concurrently during check
                    disk_mtime = -1
                if found is None or disk_mtime >= kept_mtime:
                    disk_text = read_text_beneath(path.parent, (path.name,))
                    if disk_text is not None:
                        content = disk_text
        else:
            content = read_text_beneath(path.parent, (path.name,))
        legacy = json.loads(content) if content is not None else {}
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("TOKEN_LEDGER_LEGACY_JSON：本轮未写入，请先恢复可读的原 JSON 再重试") from exc
    if not isinstance(legacy, dict) or legacy.get("session_id", session_id) != session_id:
        raise ValueError("TOKEN_LEDGER_LEGACY_SCOPE：核对原 JSON 对象及会话标识后重试")
    turns = legacy.get("turns", [])
    if not isinstance(turns, list) or any(not isinstance(turn, dict) for turn in turns):
        raise ValueError("TOKEN_LEDGER_LEGACY_TURNS：核对原 JSON 的 turns 记录后重试")
    return legacy


def _full_legacy_token_ledger(legacy: dict[str, Any], session_id: str) -> dict[str, Any]:
    turns = legacy.get("turns", [])
    if any(_is_token_carry(turn) for turn in turns):
        raise ValueError("TOKEN_LEDGER_SQLITE_REQUIRED：精简 JSON 需要原 SQLite 账本，请恢复原文件后重试")
    cumulative = sum(map(_turn_total, turns))
    if (legacy.get("turn_count", len(turns)) != len(turns) or legacy.get("cumulative_tokens", cumulative) != cumulative):
        raise ValueError("TOKEN_LEDGER_LEGACY_TOTALS：核对原 JSON 的轮次数和累计用量后重试")
    return {
        "session_id": session_id,
        "turn_count": len(turns),
        "cumulative_tokens": cumulative,
        "created_at": max((str(turn.get("created_at") or "") for turn in turns), default=""),
        "turns": turns,
    }


def _migrate_token_ledger(db, ledger: dict[str, Any]) -> None:
    # token 数用十进制文本保存，兼容原账的 Python 整数范围。序号保留原 JSON 的顺序。
    db.execute("CREATE TABLE token_turns (ordinal INTEGER PRIMARY KEY, turn_id TEXT NOT NULL, "
               "turn_total TEXT NOT NULL, payload TEXT NOT NULL)")
    db.execute("CREATE INDEX token_turn_by_id ON token_turns (turn_id, ordinal)")
    db.execute("CREATE TABLE token_summary (turn_count INTEGER NOT NULL, cumulative_tokens TEXT NOT NULL, "
               "created_at TEXT NOT NULL)")
    db.executemany("INSERT INTO token_turns VALUES (?, ?, ?, ?)",
                   (_token_turn_row(ordinal, turn) for ordinal, turn in enumerate(ledger["turns"], start=1)))
    db.execute("INSERT INTO token_summary VALUES (?, ?, ?)",
               (ledger["turn_count"], str(ledger["cumulative_tokens"]), ledger["created_at"]))
    db.execute("PRAGMA user_version=1")


# LLM: 仅可证明有界的内置结构使用公开dumps；其它仍流式。先完成JSON再裁决UTF8错误，后续JSON失败必须保留旧str回退优先级。
# 函数用途: 统计字符及UTF8字节；小请求避免反复创建流式编码器，大来源不另复制全文，不调用额外对象转换或写账。
def _payload_lengths(payload: Any) -> tuple[int, int]:
    if isinstance(payload, str):
        return len(payload), sum(len(payload[offset:offset + 8192].encode("utf-8")) for offset in range(0, len(payload), 8192))
    if _bounded_json_size(payload, _SMALL_JSON_MAX_BYTES) is not None:
        try:
            text = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
        except (TypeError, ValueError):
            text = str(payload)
        return len(text), len(text.encode("utf-8"))
    chars = utf8_bytes = 0
    encoding_error = None
    parts = json.JSONEncoder(ensure_ascii=False, sort_keys=True, default=str).iterencode(payload)
    while True:
        try:
            part = next(parts)
        except StopIteration:
            if encoding_error is not None:
                raise encoding_error from None
            return chars, utf8_bytes
        except (TypeError, ValueError):
            text = str(payload)
            return len(text), len(text.encode("utf-8"))
        chars += len(part)
        if encoding_error is None:
            try:
                utf8_bytes += sum(len(part[offset:offset + 8192].encode("utf-8")) for offset in range(0, len(part), 8192))
            except UnicodeEncodeError as exc:
                encoding_error = exc.with_traceback(None)


# LLM: 只读精确内置类型及等价 JSON 容器，不调用自定义转换或比较；返回JSON UTF8保守上界，未知/环/深树/超限仅退回原流式口径，不拒绝输入。
# 函数用途: 证明一次直接编码的副本有界；按最坏转义、分隔符和数字长度计量，不序列化正文或修改容器。
def _bounded_json_size(
    payload: Any, remaining: int, active: set[int] | None = None, depth: int = 0,
) -> int | None:
    if remaining < 0 or depth >= _SMALL_JSON_MAX_DEPTH:
        return None
    kind = json_value_type(payload)
    if kind is str:
        size = 6 * len(payload) + 2
        return size if size <= remaining else None
    if payload is None or kind is bool:
        return 5 if remaining >= 5 else None
    if kind is int:
        size = payload.bit_length() + 2
        return size if size <= remaining else None
    if kind is float:
        return 32 if remaining >= 32 else None
    if kind is list or kind is tuple or kind is dict:
        return _bounded_json_container_size(payload, remaining, active, depth)
    return None


# LLM: 调用方已验证精确内置容器；只跟踪当前祖先防环，共享子对象按每次出现计量，所有返回路径都释放本层身份。
# 函数用途: 累计容器标点、键与值的上界，超限或不能证明时立即停止，不复制整份容器或修改来源。
def _bounded_json_container_size(
    payload: list | tuple | dict, remaining: int, active: set[int] | None, depth: int,
) -> int | None:
    active = set() if active is None else active
    identity = id(payload)
    is_dict = json_value_type(payload) is dict
    size = 2 + (6 if is_dict else 2) * len(payload)
    if identity in active or size > remaining:
        return None
    active.add(identity)
    try:
        parts = (item for pair in payload.items() for item in pair) if is_dict else payload
        for part in parts:
            item_size = _bounded_json_size(part, remaining - size, active, depth + 1)
            if item_size is None:
                return None
            size += item_size
        return size
    finally:
        active.remove(identity)


def _structured_overhead(payload: Any) -> int:

    if isinstance(payload, dict):
        return max(1, len(payload) // 2)
    if isinstance(payload, list | tuple | set):
        return max(1, len(payload) // 4)
    return 0


# LLM: 缓存正确性边界：指纹相同 ⟹ JSON 编码相同才允许命中。str 用内置 hash，标量与 float 用值/repr
#   本身（避开 int/float/bool 的相等陷阱与 -0.0），容器边遍历边把子摘要折进滚动摘要；非 str 键与
#   未知对象一律返回 None——该值不缓存、dict 值遇到它放弃合成，回退原口径。缓存不落盘、不跨进程。
#   estcache2（17l 撤回修复）：指纹是单个 64 位整数，不再保留与消息同量级的嵌套 tuple/frozenset——
#   旧结构 1200 条消息要 1.6MB，把压缩链的内存峰值顶穿。碰撞口径：两条内容不同的条目摘要碰撞概率
#   约 2^-64/对（1200 条约 4e-14）；碰撞后果是那一条统计取错、估算数值偏差（估算本身是启发式，
#   不影响任何状态机）。字典按插入顺序折入：内容同序必同摘要，键序不同只是多算一次，方向安全。
# 函数用途: 计算一个 JSON 值的内容摘要（64 位整数）；不能证明与编码一一对应时返回 None（宁慢勿错）。
def _item_length_fingerprint(value: Any) -> int | None:
    kind = json_value_type(value)
    if kind is str:
        return hash(value)
    if kind is bool or value is None:
        return hash(("b", value))
    if kind is int:
        return hash(("i", value))
    if kind is float:
        return hash(("f", repr(value)))
    if kind is dict:
        return _mapping_fingerprint(value)
    if kind is list or kind is tuple:
        return _sequence_fingerprint(value)
    return None


# 函数用途: 字典摘要：键必须是 str（否则 None），值递归折入滚动摘要；不保留中间集合。
def _mapping_fingerprint(value: dict) -> int | None:
    digest = len(value)
    for key, item in value.items():
        if type(key) is not str:
            return None
        item_fingerprint = _item_length_fingerprint(item)
        if item_fingerprint is None:
            return None
        digest = hash((digest, key, item_fingerprint))
    return hash(("d", digest))


# 函数用途: 序列摘要：逐元素递归折入滚动摘要；任一元素不能取摘要就整体返回 None。
def _sequence_fingerprint(value: list | tuple) -> int | None:
    digest = len(value)
    for item in value:
        item_fingerprint = _item_length_fingerprint(item)
        if item_fingerprint is None:
            return None
        digest = hash((digest, item_fingerprint))
    return hash(("l", digest))


# LLM: 命中判断只做"取表 + 刷新 LRU 位置"，绝不改动统计值；未命中先纯计算再记账。记账范围是顶层容器的
#   直接子项，以及顶层字典里列表值的元素（如 payload["messages"] 里的每条消息、schema 列表）；更深的子结构
#   纯算不记账——避免每层节点挤爆上限引发反复淘汰。叶子锁保护命中刷新及发布/逐出，
#   未命中的纯计算在锁外执行；并发重复计算允许，但绝不暴露半次 LRU 操作。
# 函数用途: 取一个列表元素/字典值的（字符数、UTF8字节数）；指纹不可用或不能合成时返回 None。
def _cached_element_lengths(item: Any) -> tuple[int, int] | None:
    fingerprint = _item_length_fingerprint(item)
    if fingerprint is None:
        return None
    with _ITEM_LENGTH_CACHE_LOCK:
        cached = _ITEM_LENGTH_CACHE.pop(fingerprint, None)
        if cached is not None:
            _ITEM_LENGTH_CACHE[fingerprint] = cached
            return _unpack_lengths(cached)
    # 有指纹即已证明是精确内置类型：超过直接编码上界的单条只流式计量这一条，不让整个请求每次都重走流式编码器。
    lengths = _encode_element_lengths(item) or _payload_lengths(item)
    with _ITEM_LENGTH_CACHE_LOCK:
        _ITEM_LENGTH_CACHE[fingerprint] = _pack_lengths(lengths)
        while len(_ITEM_LENGTH_CACHE) > _ITEM_LENGTH_CACHE_MAX_ENTRY_COUNT:
            _ITEM_LENGTH_CACHE.popitem(last=False)
    return lengths


# LLM: 缓存值打包成单个整数（字符数左移 63 位 | UTF8 字节数）：比 tuple + 两个 int 省约六成内存。
#   两个计数都远小于 2^63（受内存约束），不存在溢出；解码见 _unpack_lengths。
# 函数用途: 把（字符数、UTF8字节数）打包成缓存值。
def _pack_lengths(lengths: tuple[int, int]) -> int:
    return (lengths[0] << 63) | lengths[1]


# 函数用途: 还原打包的（字符数、UTF8字节数）。
def _unpack_lengths(packed: int) -> tuple[int, int]:
    return packed >> 63, packed & ((1 << 63) - 1)


# 函数用途: 纯计算（不记账）的单值编码：str 按 JSON 值编码（含引号转义），容器递归，标量直接编码。
def _encode_element_lengths(item: Any) -> tuple[int, int] | None:
    if type(item) is str:
        return _json_string_lengths(item)
    if _bounded_json_size(item, _SMALL_JSON_MAX_BYTES) is None:
        # 超大或不能证明有界的元素不逐元素物化编码，放弃合成交原逻辑流式处理。
        return None
    kind = json_value_type(item)
    if kind is list or kind is tuple:
        return _composed_sequence_lengths(item, False)
    if kind is dict:
        return _composed_mapping_lengths(item, False)
    if kind is bool or kind is int or kind is float or item is None:
        return _payload_lengths(item)
    return None


# LLM: ensure_ascii=False 时转义逐字符独立，分段编码的长度之和与整串一致；每段只物化 8192 个字符。
# 函数用途: 一个"作为 JSON 值"的字符串的编码长度（含引号与转义）；顶层裸文本不走这里。
def _json_string_lengths(value: str) -> tuple[int, int]:
    chars = utf8_bytes = 2
    for offset in range(0, len(value), 8192):
        text = json.dumps(value[offset:offset + 8192], ensure_ascii=False)
        chars += len(text) - 2
        utf8_bytes += len(text.encode("utf-8")) - 2
    return chars, utf8_bytes


# LLM: 合成只覆盖可证明与整段编码逐位一致的容器：JSON 数组元素独立编码、", " 连接；元素/值不能
#   证明或出现异常（环、编码失败、自定义转换）时放弃合成，最终回退/抛出都由原逻辑决定。
#   use_cache=True 表示"本层直接子项记账"；容器值直接下钻一层，由下一层子项记账。
# 函数用途: 顶层合成分派；返回 (字符数, UTF8字节数)，不能安全合成时返回 None。
def _composed_lengths(payload: Any) -> tuple[int, int] | None:
    kind = json_value_type(payload)
    if kind is list or kind is tuple:
        return _composed_sequence_lengths(payload, True)
    if kind is dict:
        return _composed_mapping_lengths(payload, True)
    return None


# LLM: 合成内部信号：某元素/值无法证明与整段编码一致（不可缓存形状、超界、非 str 键）时抛出，
#   由合成顶层统一吞成"回退原口径"，绝不让它离开本模块。
# 类用途: 标记"这一层容器不能安全合成"，不是用户可见错误。
class _CompositionUnsupported(Exception):
    pass


# 函数用途: 合成序列的（字符数、UTF8字节数）="[" + 各元素编码 + ", " 连接 + "]"；元素按 use_cache 取。
def _composed_sequence_lengths(items: list | tuple, use_cache: bool) -> tuple[int, int] | None:
    chars = utf8_bytes = 0
    try:
        for item in items:
            item_chars, item_bytes = _required_element_lengths(item, use_cache)
            chars += item_chars + 2
            utf8_bytes += item_bytes + 2
    except Exception:  # noqa: BLE001 - 环/编码失败/自定义转换异常都放弃合成，最终行为由原逻辑决定
        return None
    return max(chars, 2), max(utf8_bytes, 2)


# 函数用途: 取一个序列元素的长度；不能安全合成时抛内部信号让容器层整体回退。
def _required_element_lengths(item: Any, use_cache: bool) -> tuple[int, int]:
    if use_cache:
        lengths = _cached_element_lengths(item)
    else:
        lengths = _encode_element_lengths(item)
    if lengths is None:
        raise _CompositionUnsupported()
    return lengths


# 函数用途: 合成 sort_keys 字典的（字符数、UTF8字节数）；只处理全 str 键，值下钻容器或独立编码。
def _composed_mapping_lengths(mapping: dict, use_cache: bool) -> tuple[int, int] | None:
    chars = utf8_bytes = 0
    try:
        for key in sorted(mapping):
            entry_chars, entry_bytes = _required_mapping_entry_lengths(mapping, key, use_cache)
            chars += entry_chars + 2
            utf8_bytes += entry_bytes + 2
    except Exception:  # noqa: BLE001 - 环/编码失败/自定义转换异常都放弃合成，最终行为由原逻辑决定
        return None
    return max(chars, 2), max(utf8_bytes, 2)


# 函数用途: 取一个字典条目 "键: 值" 的编码长度；不能安全合成时抛内部信号。
def _required_mapping_entry_lengths(mapping: dict, key: object, use_cache: bool) -> tuple[int, int]:
    if type(key) is not str:
        raise _CompositionUnsupported()
    value_lengths = _composed_value_lengths(mapping[key], use_cache)
    if value_lengths is None:
        raise _CompositionUnsupported()
    key_text = json.dumps(key, ensure_ascii=False)
    return len(key_text) + 2 + value_lengths[0], len(key_text.encode("utf-8")) + 2 + value_lengths[1]


# 函数用途: 一个字典值的编码长度：序列/字典继续合成，str 与标量独立编码，超大/未知对象放弃合成。
def _composed_value_lengths(value: Any, use_cache: bool) -> tuple[int, int] | None:
    kind = json_value_type(value)
    if kind is list or kind is tuple:
        return _composed_sequence_lengths(value, use_cache)
    if kind is dict:
        return _composed_mapping_lengths(value, use_cache)
    if kind is str:
        return _json_string_lengths(value)
    if kind is bool or kind is int or kind is float or value is None:
        return _payload_lengths(value)
    return None
