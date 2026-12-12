# LLM: redo 是同一 Store 的短期安装日志，不是第二套进程状态；调用方必须持目录锁，恢复不启动或终止进程。
# 模块用途: 原版本安装一批 v2/v3/v4 记录，中断后补齐原批次，明确已提交但未安装完的结果，不迁移旧 session。
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
import time
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..common.json_io import write_json_file_atomic_unlocked
from .process_session_records import (
    MANAGED_PROCESS_SESSION_SCHEMAS,
    PROCESS_TERMINAL_STATUSES,
    merge_process_record,
    validate_process_record,
    validate_session_id,
)

_REDO_SCHEMA = "managed_process_commit.v1"
_REDO_FILE = ".process-sessions.redo.json"


# LLM: 回执冻结本次 session 集合；recovery_required 不代表提交失败，调用方不能重新扫描或重复启动。
# 类用途: 返回一次文件事务的身份、完整有效记录和是否仍需安装恢复。
@dataclass(frozen=True)
class ProcessSessionCommitReceipt:
    transaction_id: str
    records: tuple[dict[str, object], ...]
    recovery_required: bool = False
    committed: bool = True


# LLM: 仅在 redo 已发布后抛出，receipt 保留原批次；不得转换成“未发生”或无条件重试业务副作用。
# 类用途: 告诉调用方事务已经提交，但磁盘安装或日志清除失败，需要恢复这一次事务。
class ProcessSessionCommitPendingError(RuntimeError):
    # LLM: 不把命令或记录正文放入异常文案；调用方从具名回执读取已提交事实。
    # 函数用途: 封装待恢复回执，让停止控制能够保留冻结的资源清单。
    def __init__(self, receipt: ProcessSessionCommitReceipt) -> None:
        super().__init__("managed process commit requires recovery")
        self.receipt = receipt


# LLM: 读取后验证文件名与正文身份；空对象和截断文件都不是缺失，不得被新记录覆盖。
# 函数用途: 在已持锁的目录里读一条完整进程记录，仅文件不存在时返回 None。
def read_process_record(root: Path, session_id: str) -> dict[str, object] | None:
    path = root / f"{validate_session_id(session_id)}.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    record = validate_process_record(payload)
    if record["session_id"] != session_id:
        raise ValueError("managed process filename and record identity differ")
    return record


# LLM: 摘要只比较完整结构化记录，不从命令文本推导生命周期；拒绝非 JSON 值和非有限浮点。
# 函数用途: 生成记录内容指纹，用来识别原版本、已经安装的版本和冲突版本。
def _record_digest(record: dict[str, object]) -> str:
    content = json.dumps(
        record, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


# LLM: 批量事务显式接纳 v2/v3/v4 原版本；先校验全批再发布，路径和记录身份不能由 redo 任意指定。
# 函数用途: 检查暂存日志格式、重复句柄和记录版本，返回可恢复的固定条目。
def _validate_redo(payload: object) -> dict[str, object]:
    if not isinstance(payload, dict) or set(payload) != {"schema", "transaction_id", "entries"}:
        raise ValueError("invalid managed process redo")
    if payload["schema"] != _REDO_SCHEMA or not isinstance(payload["transaction_id"], str):
        raise ValueError("unsupported managed process redo schema")
    if not re.fullmatch(r"[0-9a-f]{32}", payload["transaction_id"]):
        raise ValueError("invalid managed process transaction id")
    entries = payload["entries"]
    if not isinstance(entries, list) or not entries:
        raise ValueError("managed process redo entries are required")
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"before_digest", "record"}:
            raise ValueError("invalid managed process redo entry")
        before = entry["before_digest"]
        if before is not None and (
            not isinstance(before, str) or not re.fullmatch(r"[0-9a-f]{64}", before)
        ):
            raise ValueError("invalid managed process prior digest")
        record = validate_process_record(entry["record"])
        if record["schema"] not in MANAGED_PROCESS_SESSION_SCHEMAS or record["revision"] < 1:
            raise ValueError("managed process redo requires versioned managed records")
        if record["session_id"] in seen:
            raise ValueError("duplicate managed process redo identity")
        seen.add(record["session_id"])
        _record_digest(record)
        entry["record"] = record
    return payload


# LLM: 整批检查原/目标摘要并保持 v2/v3/v4 原 schema；后续版本、丢失或损坏记录拒绝，旧 redo 不能迁移身份。
# 函数用途: 确认当前磁盘仍是提交前版本或已经安装的同一版本，防止部分恢复先覆盖健康记录。
def _check_installation(root: Path, redo: dict[str, object]) -> None:
    for entry in redo["entries"]:
        record = entry["record"]
        current = read_process_record(root, record["session_id"])
        current_digest = _record_digest(current) if current is not None else None
        if current_digest not in {entry["before_digest"], _record_digest(record)}:
            raise ValueError("managed process redo conflicts with current record")
        if current_digest == entry["before_digest"]:
            if current is not None and current["schema"] not in MANAGED_PROCESS_SESSION_SCHEMAS:
                raise ValueError("managed process redo cannot migrate legacy records")
            expected_revision = current["revision"] + 1 if current is not None else 1
            if record["revision"] != expected_revision:
                raise ValueError("managed process redo revision is not the next version")
            if current is not None:
                merged = {**merge_process_record(current, record), "revision": expected_revision}
                if merged != record:
                    raise ValueError("managed process redo would erase monotonic facts")


# LLM: 发布日志后写入/权限/删除失败均属于已提交待恢复；只安装给定条目，不访问进程或通知。
# 函数用途: 在预检成功后逐条原子替换记录，全部完成后才移除暂存日志。
def _install_redo(root: Path, redo: dict[str, object]) -> ProcessSessionCommitReceipt:
    records = tuple(entry["record"] for entry in redo["entries"])
    try:
        _check_installation(root, redo)
        for record in records:
            path = root / f"{record['session_id']}.json"
            write_json_file_atomic_unlocked(path, record)
            path.chmod(0o600)
        (root / _REDO_FILE).unlink()
    except Exception as exc:
        receipt = ProcessSessionCommitReceipt(
            redo["transaction_id"], records, recovery_required=True
        )
        raise ProcessSessionCommitPendingError(receipt) from exc
    return ProcessSessionCommitReceipt(redo["transaction_id"], records)


# LLM: 只在同一目录锁内调用；恢复损坏日志直接报错，调用方不得继续返回健康子集或覆盖日志。
# 函数用途: 在任何读写和裁剪前完成上次固定批次的文件安装，没有日志时不修改记录。
def recover_process_commit(root: Path) -> ProcessSessionCommitReceipt | None:
    try:
        content = (root / _REDO_FILE).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    redo = _validate_redo(json.loads(content))
    return _install_redo(root, redo)


# LLM: transitions 由同锁内读取和 CAS 合并产生；redo 的原子替换为提交点，非掉电耐久承诺。
# 函数用途: 发布固定记录批次并安装，返回有效版本；提交前失败不会改变 session 文件。
def commit_process_records(
    root: Path,
    transitions: list[tuple[dict[str, object] | None, dict[str, object]]],
) -> ProcessSessionCommitReceipt:
    if (root / _REDO_FILE).exists():
        raise RuntimeError("pending managed process commit must be recovered first")
    entries = [
        {"before_digest": _record_digest(before) if before is not None else None, "record": after}
        for before, after in transitions
    ]
    redo = _validate_redo(
        {"schema": _REDO_SCHEMA, "transaction_id": uuid.uuid4().hex, "entries": entries}
    )
    _check_installation(root, redo)
    path = root / _REDO_FILE
    write_json_file_atomic_unlocked(path, redo)
    try:
        path.chmod(0o600)
    except OSError as exc:
        receipt = ProcessSessionCommitReceipt(
            redo["transaction_id"], tuple(entry["record"] for entry in entries), True
        )
        raise ProcessSessionCommitPendingError(receipt) from exc
    return _install_redo(root, redo)


# 摘要只保存索引顺序及摘要签名，正文、出生身份和退出证明继续由原记录负责。
_PROCESS_LIST_DIR = "finished/.list-projection"
_PROCESS_LIST_DB = "sessions-v1.sqlite3"
_PROCESS_LIST_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS publication (generation TEXT NOT NULL, stamp TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS sessions (
       session_id TEXT PRIMARY KEY, scope TEXT NOT NULL, terminal INTEGER NOT NULL,
       started_desc REAL NOT NULL, digest TEXT NOT NULL
    )""",
    "CREATE TABLE IF NOT EXISTS completion_tasks(session_id TEXT PRIMARY KEY,task_id TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS completion_tasks_by_task ON completion_tasks(task_id,session_id)",
    "CREATE TABLE IF NOT EXISTS completion_coverage(generation TEXT PRIMARY KEY)",
    """CREATE INDEX IF NOT EXISTS sessions_page
       ON sessions (scope, terminal, started_desc, session_id)""",
)


def process_list_scope_key(access_scope: dict[str, object]) -> str:
    return hashlib.sha256(json.dumps([
        access_scope.get(key, "") for key in ("owner_id", "conversation_id", "owner_home")
    ], ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _process_list_path(root: Path) -> Path:
    return root / _PROCESS_LIST_DIR / _PROCESS_LIST_DB


def _checked_process_list_path(root: Path) -> tuple[Path, tuple[int, int]]:
    path = _process_list_path(root)
    info = path.lstat()
    if (not stat.S_ISDIR(path.parent.parent.lstat().st_mode)
            or not stat.S_ISDIR(path.parent.lstat().st_mode)
            or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        raise OSError("process list projection is not a private regular file")
    return path, (info.st_dev, info.st_ino)


@contextmanager
def _read_process_list_db(root: Path):
    # rollback journal 的只读连接不能创建 WAL、SHM 或修复待安装事务。
    from ..io.sqlite_pool import open_budgeted_sqlite
    path, _identity = _checked_process_list_path(root)
    with closing(open_budgeted_sqlite(path, f"{path.as_uri()}?mode=ro", uri=True, timeout=0)) as connection:
        connection.execute("PRAGMA query_only=ON")
        yield connection


def process_list_publication(root: Path) -> tuple[str, str] | None:
    try:
        with _read_process_list_db(root) as connection:
            if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='completion_coverage'").fetchone():
                return None
            return connection.execute("SELECT generation,stamp FROM publication JOIN completion_coverage "
                                      "USING(generation) LIMIT 1").fetchone()
    except FileNotFoundError:
        return None


def process_completion_task(record):
    target = record.get('completion_target') or {}
    return str(target.get('task_id') or '') if not record.get('completion_notice_id') else ''


def read_completion_task(root, stamp, task_id, limit):
    with _read_process_list_db(root) as conn:
        conn.execute('BEGIN')
        if not conn.execute('SELECT 1 FROM publication JOIN completion_coverage USING(generation) WHERE stamp=?',
                            (stamp,)).fetchone():
            raise ProcessListProjectionUnavailable('completion_coverage_unavailable')
        return conn.execute('SELECT s.session_id,s.digest FROM completion_tasks c JOIN sessions s USING(session_id) '
                            'WHERE c.task_id=? LIMIT ?', (task_id, limit + 1)).fetchall()


def read_pending_completions(root: Path, stamp: str, task_id: str, limit: int):
    """只认写者标记覆盖的代次；保留缺失的正文索引行，让读者回退整次查询。"""
    with _read_process_list_db(root) as conn:
        conn.execute("BEGIN")
        if not conn.execute(
            "SELECT 1 FROM publication JOIN completion_coverage USING(generation) WHERE stamp=?", (stamp,)
        ).fetchone():
            raise ProcessListProjectionUnavailable("completion_coverage_unavailable")
        query = ("SELECT c.session_id, s.digest, c.task_id FROM completion_tasks c "
                 "LEFT JOIN sessions s USING(session_id) ")
        if task_id:
            query += "WHERE c.task_id=? "
        return conn.execute(query + "LIMIT ?", (task_id, limit + 1) if task_id else (limit + 1,)).fetchall()


def read_process_list_page(
    root: Path, scope_key: str, stamp: str, cursor: str, limit: int, *, include_generation: bool = False,
) -> tuple[list[tuple[str, str]], str] | tuple[list[tuple[str, str]], str, str]:
    with _read_process_list_db(root) as connection:
        connection.execute("BEGIN")
        published = connection.execute("SELECT generation, stamp FROM publication LIMIT 1").fetchone()
        if published is None or published[1] != stamp:
            raise ProcessListProjectionUnavailable("projection_stale")
        generation = published[0]
        if cursor:
            cursor_generation, separator, anchor = cursor.partition(":")
            if not separator or generation != cursor_generation:
                raise ProcessListProjectionUnavailable("cursor_generation_changed")
            boundary = connection.execute(
                "SELECT terminal, started_desc, session_id FROM sessions WHERE session_id=? AND scope=?",
                (validate_session_id(anchor), scope_key),
            ).fetchone()
            if boundary is None:
                raise ProcessListProjectionUnavailable("cursor_scope_mismatch")
            where = "AND (terminal, started_desc, session_id) > (?, ?, ?)"
        else:
            boundary, where = (), ""
        rows = connection.execute(
            "SELECT session_id, digest FROM sessions WHERE scope=? " + where
            + " ORDER BY terminal, started_desc, session_id LIMIT ?",
            (scope_key, *boundary, limit + 1),
        ).fetchall()
        next_cursor = f"{generation}:{rows[limit - 1][0]}" if len(rows) > limit else ""
        page = rows[:limit], next_cursor
        return (*page, generation) if include_generation else page


class ProcessListProjectionUnavailable(RuntimeError):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def publish_process_list(
    root: Path,
    stamp: str,
    changes: dict[str, dict[str, object] | None],
    *,
    rebuild: bool,
) -> None:
    """写事务锁内按变更更新摘要，旧目录仅在确认完整迁移后发布。"""
    from ..io.sqlite_pool import open_budgeted_sqlite
    path = _process_list_path(root)
    if rebuild:
        # 先写同目录的独立数据库。重建中断仍可读旧投影或明确报告其过期。
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=".sessions-", suffix=".sqlite3")
        os.close(fd)
        destination = Path(name)
    else:
        destination = path
    try:
        with closing(open_budgeted_sqlite(destination, timeout=.02)) as connection, connection:
            connection.execute("PRAGMA auto_vacuum=INCREMENTAL")
            connection.execute("PRAGMA journal_size_limit=1048576")
            connection.execute("BEGIN IMMEDIATE")
            for statement in _PROCESS_LIST_SCHEMA:
                connection.execute(statement)
            deleted = [(sid,) for sid, record in changes.items()
                       if record is None or record.get("activation_scope") is not None]
            rows = [
                (sid, process_list_scope_key(record["access_scope"]),
                 int(record["status"] in PROCESS_TERMINAL_STATUSES), -float(record["started_at"]),
                 _record_digest(record))
                for sid, record in changes.items()
                if record is not None and record.get("activation_scope") is None
            ]
            connection.executemany("DELETE FROM sessions WHERE session_id=?", deleted)
            connection.executemany(
                """INSERT INTO sessions VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(session_id) DO UPDATE SET scope=excluded.scope, terminal=excluded.terminal,
                   started_desc=excluded.started_desc, digest=excluded.digest""",
                rows,
            )
            connection.executemany("DELETE FROM completion_tasks WHERE session_id=?", ((sid,) for sid in changes))
            connection.executemany("INSERT INTO completion_tasks VALUES(?,?)",
                ((sid, task) for sid, record in changes.items() if record and not record.get('activation_scope')
                 and (task := process_completion_task(record))))
            gen = uuid.uuid4().hex
            connection.execute("DELETE FROM publication")
            connection.execute("INSERT INTO publication VALUES (?, ?)", (gen, stamp))
            connection.execute("DELETE FROM completion_coverage")
            connection.execute("INSERT INTO completion_coverage VALUES(?)", (gen,))
        if rebuild:
            try:
                path_info = path.lstat()
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISREG(path_info.st_mode) or path_info.st_nlink != 1:
                    raise OSError("process list projection replacement is unsafe")
            os.replace(destination, path)
    finally:
        if rebuild:
            destination.unlink(missing_ok=True)


# 后台回收只处理已存在的 rollback-journal 投影，旧格式由正常发布路径重建。
def process_list_upkeep_candidate(root: Path) -> tuple[str, tuple[int, int] | None]:
    try:
        _path, identity = _checked_process_list_path(root)
        with _read_process_list_db(root) as db:
            return _process_list_upkeep_state(db), identity
    except FileNotFoundError:
        return "missing", None
    except sqlite3.Error as exc:
        return _upkeep_sqlite_reason(exc), None
    except OSError:
        return "unsafe_path", None


def _process_list_upkeep_state(db: sqlite3.Connection) -> str:
    if db.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
        return "legacy_auto_vacuum"
    if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
        return "unsupported_journal"
    return "ready" if db.execute("PRAGMA freelist_count").fetchone()[0] else "no_free_pages"


def _upkeep_sqlite_reason(exc: sqlite3.Error) -> str:
    code = getattr(exc, "sqlite_errorcode", 0) & 0xff
    if code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
        return "busy"
    if code == sqlite3.SQLITE_INTERRUPT:
        return "deadline"
    return "sqlite_" + type(exc).__name__


def vacuum_process_list(
    root: Path, identity: tuple[int, int], *, deadline: float, max_pages: int = 16,
) -> tuple[str, int]:
    """在原目录锁内独立执行一个 SQLite 回收批次，保留原发表代次。"""
    from ..io.sqlite_pool import open_budgeted_sqlite
    if type(max_pages) is not int or not 1 <= max_pages <= 16:
        raise ValueError("process list upkeep page limit must be 1 to 16")
    if time.monotonic() >= deadline:
        return "deadline", 0
    try:
        path, current = _checked_process_list_path(root)
        if current != identity:
            return "changed", 0
        with closing(open_budgeted_sqlite(path, f"{path.as_uri()}?mode=rw", uri=True, timeout=0)) as db, db:
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 16)
            try:
                db.execute("BEGIN IMMEDIATE")
                state = _process_list_upkeep_state(db)
                if state != "ready":
                    return state, 0
                before = db.execute("PRAGMA page_count").fetchone()[0]
                page_size = db.execute("PRAGMA page_size").fetchone()[0]
                db.execute(f"PRAGMA incremental_vacuum({max_pages})").fetchall()
                after = db.execute("PRAGMA page_count").fetchone()[0]
            finally:
                # 提交或回滚一旦开始由 SQLite 原子收尾，不能被本轮进度回调打断。
                db.set_progress_handler(None, 0)
            if time.monotonic() >= deadline:
                db.rollback()
                return "deadline", 0
        return "vacuumed", (before - after) * page_size
    except FileNotFoundError:
        return "missing", 0
    except sqlite3.Error as exc:
        return _upkeep_sqlite_reason(exc), 0
    except OSError:
        return "unsafe_path", 0
