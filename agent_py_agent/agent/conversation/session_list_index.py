"""可丢弃的列表定位投影。只保存文件引用/排序元数据，不保存任务正文、状态或执行许可。

旧目录按有界批次回填，未追平明确partial；常规写者提交canonical后发布索引修订。
每次返回仍读原文件，跨进程原位改写以文件身份复核；不缓存可变Session。
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import sqlite3
import stat
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from functools import partial
from pathlib import Path

from ..common.json_io import locked_json_path
from ..common.nofollow_fs import ensure_private_dir
from ..io.readonly_sqlite import readonly_sqlite_connection
from ..io.sqlite_probe import _opened_sqlite_header
from ..io.sqlite_scope import (
    connect_projection_sqlite,
    scoped_connection,
    scoped_guarded_connection,
)
from ..runtime_db.recovery_guard import guarded_runtime_connect
from ..user_space.directory_paging import directory_page
from .observation_index import _close_failed_factory

_REBUILD_BATCH = 128
# 展示游标只保留短时查询边界，过期后从首页重新建立。
_LIST_CURSOR_TTL_SECONDS = 120
# 一批展示最多读取的过滤键数及原文总量。
_LIST_PAGE_MAX_KEYS = 100
# 会话清单生成一页时允许读取的来源总字节数。
_LIST_PAGE_SOURCE_MAX_BYTES = 8 * 1024 * 1024
# 列表投影建表结论缓存上限；键为 (路径, dev, ino, kind)，值为建表提交后的 schema_version，超出按 LRU 淘汰。
_LIST_PROJECTION_DDL_MEMO_ENTRIES = 4096
_LIST_PROJECTION_DDL_MEMO: OrderedDict[tuple[str, int, int, str], int] = OrderedDict()
_LIST_PROJECTION_DDL_LOCK = threading.Lock()
# S4-5c：本进程定位投影发布失败（规范写入已落盘、投影没跟上）时的唤醒钩子；Gateway 读视图维护据此退出空载退避。
_PUBLISH_FAILURE_WAKERS: tuple[Callable[[], None], ...] = ()
_PUBLISH_FAILURE_WAKERS_LOCK = threading.Lock()


# LLM: 只省去已提交且 schema_version 未变的幂等建表；换 inode、删库重建或他处改表都重新走原 DDL。
# 函数用途: 判断这条新连接是否可以跳过 CREATE IF NOT EXISTS 建表语句。
def _projection_ddl_current(key: tuple[str, int, int, str] | None, version: int) -> bool:
    if key is None or version <= 0:
        return False
    with _LIST_PROJECTION_DDL_LOCK:
        if _LIST_PROJECTION_DDL_MEMO.get(key) != version:
            return False
        _LIST_PROJECTION_DDL_MEMO.move_to_end(key)
        return True


# 函数用途: 记住某个投影身份在建表提交后的 schema_version。
def _remember_projection_ddl(key: tuple[str, int, int, str] | None, version: int) -> None:
    if key is None or version <= 0:
        return
    with _LIST_PROJECTION_DDL_LOCK:
        _LIST_PROJECTION_DDL_MEMO[key] = version
        _LIST_PROJECTION_DDL_MEMO.move_to_end(key)
        while len(_LIST_PROJECTION_DDL_MEMO) > _LIST_PROJECTION_DDL_MEMO_ENTRIES:
            _LIST_PROJECTION_DDL_MEMO.popitem(last=False)


# LLM: 钩子只能做常数时间、不抛异常的事（如 Event.set）：它在发布失败的异常上抛前同步调用；注销函数可重复调用。
# 函数用途: 登记一个本进程定位投影发布失败的唤醒钩子，返回注销函数。
def register_list_publish_failure_waker(waker: Callable[[], None]) -> Callable[[], None]:
    global _PUBLISH_FAILURE_WAKERS
    with _PUBLISH_FAILURE_WAKERS_LOCK:
        _PUBLISH_FAILURE_WAKERS = (*_PUBLISH_FAILURE_WAKERS, waker)

    def unregister() -> None:
        global _PUBLISH_FAILURE_WAKERS
        with _PUBLISH_FAILURE_WAKERS_LOCK:
            _PUBLISH_FAILURE_WAKERS = tuple(item for item in _PUBLISH_FAILURE_WAKERS if item is not waker)

    return unregister


def _stamp(path: Path) -> str:
    try:
        item = path.lstat()
    except FileNotFoundError:
        return "missing"
    if stat.S_ISLNK(item.st_mode) or (not stat.S_ISREG(item.st_mode) and not stat.S_ISDIR(item.st_mode)):
        raise ValueError("list projection source is not a regular file/directory")
    return f"{item.st_dev}:{item.st_ino}:{item.st_size}:{item.st_mtime_ns}:{item.st_ctime_ns}"


class SessionListIndex:
    """每次查询内存与正文读取有界，SQLite只作检索；删除索引不会删除或改变业务记录。"""

    def __init__(self, root: Path, *, kind: str, reader):
        if kind not in {"session", "session_task", "thread"}:
            raise ValueError("invalid list projection kind")
        self.root, self.kind, self.reader = Path(root), kind, reader
        self.path = self.root.parent / f".{self.root.name}-{kind}-list.sqlite3"
        # OPT-O7a：留下这次解析出的规范根，子类按它计算自己的 scope，不再对同一个 root 第二次 resolve。
        self._resolved_root = self.root.resolve()
        self.scope = hashlib.sha256(f"{self._resolved_root}:{kind}".encode()).hexdigest()[:24]

    @contextmanager
    def _connection(self, *, blocking=True, lock_held=False, projection_page=False):
        ensure_private_dir(self.path.parent)
        guard = nullcontext() if lock_held else locked_json_path(self.path, blocking=blocking)
        with guard:
            if not self.path.exists():
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
                os.close(fd)
            _stamp(self.path)
            info = self.path.lstat()
            if info.st_nlink != 1:
                raise ValueError("list projection hardlink rejected")
            if projection_page:
                # 活跃 owner 轮转不能在一座坏库前等待全量恢复；结构错误意图仍经原代次门登记。
                connect = partial(self._open_projection, timeout=0, projection_page=True)
                guarded = partial(guarded_runtime_connect, self.path, connect, admission_wait_seconds=0.0)
                scope = scoped_guarded_connection(self.path, False, guarded)
            else:
                connect = self._open_projection if blocking else lambda: self._open_projection(timeout=0)
                scope = scoped_connection(self.path, False, connect, rebuild_projection=self._projection_rebuild_proof,
                                          admission_wait_seconds=None if blocking else 0.0)
            with scope as conn:
                try:
                    yield conn
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise

    def _projection_rebuild_proof(self):
        return _stamp(self.root) if self.root.is_dir() else None

    # LLM: 两个排序索引分别服务过滤和无过滤 keyset 查询，按原建库路径幂等升级。
    #   同一 inode 建表已提交且 schema_version 未变时只跳过全部 CREATE；WAL 设置与 revision 种子写仍每次执行，
    #   保持“打开即进入写事务、首条语句即发现 meta/表结构损坏”的原合同。
    # 函数用途: 打开私有列表投影并补齐有界分页所需索引。
    def _open_projection(self, *, timeout=5.0, projection_page=False):
        conn = connect_projection_sqlite(self.path, timeout=timeout)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
            try:
                info = self.path.lstat()
                key = (str(self.path), info.st_dev, info.st_ino, self.kind)
            except OSError:
                key = None
            installed = _projection_ddl_current(key, conn.execute("PRAGMA schema_version").fetchone()[0])
            # 只读 SQLite 打开活跃 WAL 可能创建 -wal/-shm；写者迁移展示库，
            # 只读页在首条 SQL 前验证当前文件头。pending 专用子类保留 WAL。
            mode = "DELETE" if projection_page or self._projection_header()[18:20] == b"\x01\x01" else "WAL"
            if conn.execute(f"PRAGMA journal_mode={mode}").fetchone()[0].lower() != mode.lower():
                raise sqlite3.OperationalError("list projection journal mode did not change")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA cache_size=-1024")
            if not installed:
                # C5：建表与 schema_version 读取在同一写事务内完成，提交成功后才记 memo；中途失败由
                #   _close_failed_factory 关连接回滚、不记 memo；WAL 等 PRAGMA 已在事务外执行。
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("CREATE TABLE IF NOT EXISTS entries (path TEXT PRIMARY KEY, sort_at REAL, filter_key TEXT, stamp TEXT, generation INTEGER)")
                conn.execute("CREATE INDEX IF NOT EXISTS list_order ON entries(filter_key, sort_at DESC, path DESC)")
                conn.execute("CREATE INDEX IF NOT EXISTS list_order_all ON entries(sort_at DESC, path DESC)")
                conn.execute("CREATE INDEX IF NOT EXISTS list_generation ON entries(generation,path)")
                conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
                if self.kind == 'session_task':
                    conn.execute('CREATE TABLE IF NOT EXISTS artifact_refs (artifact_id TEXT, task_path TEXT, PRIMARY KEY(artifact_id,task_path))')
                    conn.execute('CREATE INDEX IF NOT EXISTS artifact_refs_task ON artifact_refs(task_path)')
                    conn.execute('CREATE TABLE IF NOT EXISTS artifact_errors (task_path TEXT PRIMARY KEY)')
                    conn.execute('CREATE TRIGGER IF NOT EXISTS artifact_entry_deleted AFTER DELETE ON entries BEGIN '
                                 'DELETE FROM artifact_refs WHERE task_path=OLD.path; '
                                 'DELETE FROM artifact_errors WHERE task_path=OLD.path; END')
                if self._tracks_task_changes:
                    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_changes'").fetchone() is None:
                        conn.execute("CREATE TABLE task_changes "
                                     "(path TEXT PRIMARY KEY, position INTEGER NOT NULL UNIQUE)")
                        conn.execute("DELETE FROM meta WHERE key IN ('task_change_epoch','task_change_source')")
                    conn.execute("CREATE TABLE IF NOT EXISTS task_list_publications "
                                 "(path TEXT PRIMARY KEY, position INTEGER NOT NULL, birth INTEGER NOT NULL, "
                                 "deleted INTEGER NOT NULL, published_at REAL NOT NULL)")
                    conn.execute("CREATE INDEX IF NOT EXISTS task_list_tombstones "
                                 "ON task_list_publications(published_at,path) WHERE deleted=1")
                    conn.execute("CREATE TRIGGER IF NOT EXISTS task_change_entry_deleted AFTER DELETE ON entries BEGIN "
                                 "DELETE FROM task_changes WHERE path=OLD.path; END")
                version = conn.execute("PRAGMA schema_version").fetchone()[0]
                conn.commit()
                _remember_projection_ddl(key, version)
            conn.execute("INSERT OR IGNORE INTO meta VALUES ('revision', ?)", (str(time.time_ns()),))
            return conn
        except BaseException as error:
            _close_failed_factory(conn, error)
            raise

    def _meta(self, conn, key, default=""):
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def _put_meta(self, conn, key, value):
        conn.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, str(value)))

    def _record(self, conn, path: Path, generation: int):
        relative = str(path.relative_to(self.root))
        if not path.exists():
            conn.execute("DELETE FROM entries WHERE path=?", (relative,))
            return
        version = _stamp(path)
        payload, error = self.reader(path)
        if error is not None:
            # 坏记录也保留定位引用，页面读原文件时返回load_errors，不能当不存在。
            sort_at, filter_key = 0.0, ""
        else:
            sort_at = float(payload.get("created_at" if self.kind == "session_task" else "updated_at") or 0)
            filter_key = str(payload.get(self._filter_field()) or "")
        if self._tracks_task_changes and self._meta(conn, "page_epoch"):
            prior = conn.execute("SELECT sort_at,filter_key FROM entries WHERE path=?", (relative,)).fetchone()
            if prior is not None and tuple(prior) != (sort_at, filter_key):
                self._put_meta(conn, "page_epoch", uuid.uuid4().hex)
        conn.execute("INSERT INTO entries VALUES (?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET "
                     "sort_at=excluded.sort_at,filter_key=excluded.filter_key,stamp=excluded.stamp,"
                     "generation=excluded.generation", (relative, sort_at, filter_key, version, generation))
        if self.kind == 'session_task':
            conn.execute('DELETE FROM artifact_refs WHERE task_path=?', (relative,))
            conn.execute('DELETE FROM artifact_errors WHERE task_path=?', (relative,))
            metadata = payload.get('metadata', {}) if error is None else {}
            refs = metadata.get('result_artifacts', []) if isinstance(metadata, dict) else None
            invalid = error is not None or not isinstance(refs, list)
            for item in refs if isinstance(refs, list) else []:
                identifier = item.get('artifact_id') if isinstance(item, dict) else None
                if (not isinstance(identifier, str) or not identifier or len(identifier.encode()) > 128
                        or '/' in identifier or '\\' in identifier):
                    invalid = True
                    continue
                conn.execute('INSERT OR IGNORE INTO artifact_refs VALUES(?,?)', (identifier, relative))
            if invalid:
                conn.execute('INSERT OR IGNORE INTO artifact_errors VALUES(?)', (relative,))

    @property
    def _tracks_task_changes(self):
        return self.kind == "session_task" and type(self)._record is SessionListIndex._record

    @contextmanager
    def track_task_change(self, path: Path):
        """Hold the list lock across the canonical replacement and its publication."""
        with locked_json_path(self.path):
            source_before = _stamp(self.root)
            file_before = _stamp(path)
            yield
            if _stamp(path) != file_before or _stamp(self.root) != source_before:
                self.publish(path, source_before=source_before, lock_held=True)

    def _task_publication(self, conn, relative, *, deleted, already_indexed=False):
        position = int(self._meta(conn, "task_change_position", "0")) + 1
        conn.execute(
            "INSERT INTO task_list_publications VALUES (?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET "
            "position=excluded.position, birth=CASE WHEN task_list_publications.deleted=1 "
            "THEN excluded.birth ELSE task_list_publications.birth END, deleted=excluded.deleted, "
            "published_at=excluded.published_at",
            (relative, position, 0 if already_indexed else position, int(deleted), time.time()),
        )
        if deleted:
            conn.execute("DELETE FROM task_changes WHERE path=?", (relative,))
        else:
            conn.execute("INSERT INTO task_changes VALUES (?,?) ON CONFLICT(path) "
                         "DO UPDATE SET position=excluded.position", (relative, position))
        self._put_meta(conn, "task_change_position", position)

    # LLM: S4-5c：发布失败（任何异常）照原样上抛，上抛前唤醒已登记的读视图维护，让后台尽快补齐这条没跟上的投影。
    # 函数用途: 在原定位事务中发布规范变更及可排序水位。
    def publish(self, path: Path, *, source_before=None, lock_held=False) -> None:
        """在原定位事务中发布规范变更及可排序水位。"""
        try:
            self._publish_projection(path, source_before=source_before, lock_held=lock_held)
        except Exception:
            for waker in _PUBLISH_FAILURE_WAKERS:
                waker()
            raise

    # LLM: 原 publish 事务体原样搬入，语义不变；只能经 publish 调用，失败唤醒由 publish 负责。
    # 函数用途: publish 的原事务体：写入定位记录、推进版本与任务变更水位。
    def _publish_projection(self, path: Path, *, source_before=None, lock_held=False) -> None:
        with self._connection(lock_held=lock_held) as conn:
            generation = int(self._meta(conn, "generation", "0"))
            known = self._tracks_task_changes and conn.execute(
                "SELECT 1 FROM entries WHERE path=?", (path.name,)
            ).fetchone() is not None
            self._record(conn, path, generation)
            self._put_meta(conn, "revision", int(self._meta(conn, "revision", "0")) + 1)
            if not self._tracks_task_changes:
                return
            source = _stamp(self.root)
            self._task_publication(conn, path.name, deleted=not path.exists(), already_indexed=known)
            if source_before is not None:
                if self._meta(conn, "task_change_source") == source_before:
                    self._put_meta(conn, "task_change_source", source)
                # 单条原文不完整时不能把发布证明升级成已覆盖，需要原后台重建补齐。
                healthy = conn.execute(
                    "SELECT 1 FROM artifact_errors WHERE task_path=?", (path.name,)
                ).fetchone() is None
                if healthy and self._meta(conn, "directory") == source_before:
                    self._put_meta(conn, "directory", source)

    def task_change_page(self, epoch, after, *, limit):
        """Return an indexed change page at a canonical directory boundary.

        A projection created, rebuilt or separated from the source by an
        unaccounted write starts a new epoch. Readers then need a canonical walk.
        """
        with self._connection() as conn:
            source = _stamp(self.root)
            current = self._meta(conn, "task_change_epoch")
            head = int(self._meta(conn, "task_change_position", "0"))
            if not current or self._meta(conn, "task_change_source") != source:
                current = uuid.uuid4().hex
                self._put_meta(conn, "task_change_epoch", current)
                self._put_meta(conn, "task_change_source", source)
            if epoch != current or after > head:
                return current, head, []
            rows = conn.execute(
                "SELECT position,path FROM task_changes WHERE position>? AND position<=? ORDER BY position LIMIT ?",
                (after, head, limit),
            )
            return current, head, [(row["position"], row["path"]) for row in rows]

    def _filter_field(self):
        return {"session": "user_id", "session_task": "target_thread_id", "thread": "owner_id"}[self.kind]

    # LLM: 仅在未覆写 _record 的基类/同类子类重建批内复用未变 stamp（session_task 存在 artifact_errors 行时仍走 _record 重读）；覆写 _record 的子类须维护自有引用表。
    # 函数用途: 有界重建期间按文件身份决定仅推进代次还是全量重读。
    def _refresh_entry(self, conn, path: Path, generation: int) -> None:
        if type(self)._record is SessionListIndex._record:
            relative = str(path.relative_to(self.root))
            if not path.exists():
                conn.execute("DELETE FROM entries WHERE path=?", (relative,))
                return
            version = _stamp(path)
            known = conn.execute("SELECT stamp FROM entries WHERE path=?", (relative,)).fetchone()
            retry_source = False
            if self.kind == "session_task":
                retry_source = conn.execute(
                    "SELECT 1 FROM artifact_errors WHERE task_path=?", (relative,)
                ).fetchone() is not None
            if known is not None and known[0] == version and not retry_source:
                conn.execute("UPDATE entries SET generation=? WHERE path=?", (generation, relative))
                return
        self._record(conn, path, generation)

    @staticmethod
    def _can_refresh_one(budget, ensure_progress):
        # 显式维护已用非阻塞方式进入 SQLite。若准备耗尽墙钟，只保留一个尚未花费的条目，
        # 仍遵守条目和字节限额，不延长时钟，也不再进入第二个条目。
        return (ensure_progress and budget.entries == 0 and budget.size == 0
                and budget.max_entries > 0 and budget.max_bytes > 0)

    # 写者只发布单条记录、不推进目录戳的种类（线程）置真：一轮在途时目录变化不从头重扫，
    # 本轮记脏照常走完，走完后清理并从头再开一轮补漏；只有干净的一轮才算 complete。
    _continues_pass = False

    def _start_pass(self, conn, directory):
        self._put_meta(conn, "directory", directory)
        self._put_meta(conn, "directory_cursor", "{}")
        self._put_meta(conn, "offset", 0)
        self._put_meta(conn, "complete", 0)
        self._put_meta(conn, "generation", int(self._meta(conn, "generation", "0")) + 1)
        self._put_meta(conn, "revision", int(self._meta(conn, "revision", "0")) + 1)
        if self._continues_pass:
            self._put_meta(conn, "pass_dirty", 0)

    # LLM: 重建和游标版本在同一连接事务提交；每批成员变化都废弃前一批的游标。
    # 函数用途: 有界补齐定位记录，防止后续批次插入到已越过的排序区间。
    def _refresh(self, conn, *, budget=None, ensure_progress=False) -> bool:
        current = _stamp(self.root)
        if self._meta(conn, "directory") != current:
            if (self._continues_pass and self._meta(conn, "complete", "0") != "1"
                    and self._meta(conn, "directory_cursor") not in ("", "{}")):
                self._put_meta(conn, "pass_dirty", 1)
            else:
                self._start_pass(conn, current)
        if self._meta(conn, "complete", "0") == "1":
            if ensure_progress:
                return not self._probe_file_identities(conn, budget=budget, ensure_progress=True)
            return not (self._probe_file_identities(conn) if budget is None
                        else self._probe_file_identities(conn, budget=budget))
        cursor_raw = self._meta(conn, "directory_cursor")
        cursor: dict = {}
        valid_cursor = False
        if cursor_raw:
            try:
                parsed = json.loads(cursor_raw)
                if isinstance(parsed, dict):
                    cursor = parsed
                    valid_cursor = True
            except (ValueError, TypeError):
                cursor = {}
        # 仅维护兼容进度计数；严禁把历史数字 offset 当作目录 cookie 重放。
        enumerated = int(self._meta(conn, "offset", "0") or 0) if valid_cursor else 0
        generation = int(self._meta(conn, "generation", "0"))
        before = conn.total_changes
        pending = cursor.pop("list_pending", [])
        if pending:
            names, exhausted = pending, bool(cursor.pop("list_exhausted", False))
        else:
            count = min(_REBUILD_BATCH, max(0, budget.max_entries - budget.entries)) if budget is not None else _REBUILD_BATCH
            if ensure_progress and budget.exhausted():
                count = min(count, 1) if self._can_refresh_one(budget, ensure_progress) else 0
            names, cursor, exhausted = directory_page(
                self.root, (), cursor, count, require_dir_fd=False,
            )
        consumed = 0
        for position, name in enumerate(names):
            if budget is not None and budget.exhausted() and not self._can_refresh_one(budget, ensure_progress):
                cursor["list_pending"] = names[position:]
                cursor["list_exhausted"] = exhausted
                exhausted = False
                break
            path, record_bytes = self._refresh_candidate(name)
            if ensure_progress and record_bytes > budget.max_bytes - budget.size:
                cursor["list_pending"] = names[position:]
                cursor["list_exhausted"] = exhausted
                exhausted = False
                break
            if budget is not None:
                budget.charge(entries=1, size=record_bytes)
            consumed += 1
            if path is not None:
                self._refresh_entry(conn, path, generation)
        changed = conn.total_changes > before
        complete = exhausted and current == _stamp(self.root)
        ended = complete
        if self._continues_pass:
            ended = exhausted
            complete = complete and self._meta(conn, "pass_dirty", "0") != "1"
        self._put_meta(conn, "directory_cursor", json.dumps(cursor))
        self._put_meta(conn, "offset", enumerated + consumed)
        self._put_meta(conn, "complete", int(complete))
        if ended:
            stale = conn.execute("SELECT path FROM entries WHERE generation<? ORDER BY generation,path LIMIT ?",
                                 (generation, _REBUILD_BATCH)).fetchall()
            removed = 0
            settled = True
            for row in stale:
                path = self.root / row[0]
                if budget is not None and budget.exhausted() and not self._can_refresh_one(budget, ensure_progress):
                    complete = settled = False
                    self._put_meta(conn, "complete", 0)
                    break
                if self._continues_pass:
                    # 记脏的一轮可能漏掉被换到游标之后的同名文件；仍是常规文件的就重记，不当作已删除。
                    found, record_bytes = self._refresh_candidate(row[0])
                    exists = found is not None
                else:
                    exists = self._tracks_task_changes and _stamp(path) != "missing"
                    record_bytes = path.lstat().st_size if exists else 0
                if ensure_progress and record_bytes > budget.max_bytes - budget.size:
                    complete = settled = False
                    self._put_meta(conn, "complete", 0)
                    break
                if budget is not None:
                    budget.charge(entries=1, size=record_bytes)
                if exists:
                    self._refresh_entry(conn, path, generation)
                    continue
                if self._tracks_task_changes:
                    self._task_publication(conn, row[0], deleted=True)
                removed += conn.execute("DELETE FROM entries WHERE path=?", (row[0],)).rowcount
            if len(stale) == _REBUILD_BATCH:
                complete = settled = False
                self._put_meta(conn, "complete", 0)
            changed = changed or removed > 0
            if self._continues_pass and settled and not complete:
                self._put_meta(conn, "passes_completed", int(self._meta(conn, "passes_completed", "0")) + 1)
                self._start_pass(conn, _stamp(self.root))
        # entries 的写入或最终清理与版本一起提交，不能签发跨批仍有效的旧游标。
        if changed:
            self._put_meta(conn, "revision", int(self._meta(conn, "revision", "0")) + 1)
        return complete

    def _refresh_candidate(self, name):
        if self.kind != "session" and not name.endswith(".json"):
            return None, 0
        path = self.root / name
        try:
            info = path.lstat()
            if self.kind == "session":
                if not stat.S_ISDIR(info.st_mode):
                    return None, 0
                path /= "session.json"
                info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                return path, info.st_size
        except FileNotFoundError:
            pass
        return None, 0

    def _probe_file_identities(self, conn, *, budget=None, ensure_progress=False):
        # 老写者可原位改正文而不改变目录mtime。每页只stat两个引用，循环游标落原投影；
        # 发现变化才读正文修位置。稳定页不全目录遍历、不把未抽中的可变对象当权限依据。
        after = self._meta(conn, "probe_after")
        rows = conn.execute("SELECT path,stamp FROM entries WHERE path>? ORDER BY path LIMIT 2", (after,)).fetchall()
        if not rows:
            rows = conn.execute("SELECT path,stamp FROM entries ORDER BY path LIMIT 2").fetchall()
        changed = False
        checked = []
        for row in rows:
            if budget is not None and budget.exhausted() and not self._can_refresh_one(budget, ensure_progress):
                break
            path = self.root / row["path"]
            version = _stamp(path)
            record_bytes = path.lstat().st_size if version not in ("missing", row["stamp"]) else 0
            if ensure_progress and record_bytes > budget.max_bytes - budget.size:
                break
            checked.append(row)
            if budget is not None:
                budget.charge(entries=1, size=record_bytes)
            if version != row["stamp"]:
                if self._tracks_task_changes and _stamp(path) == "missing":
                    self._task_publication(conn, row["path"], deleted=True)
                self._record(conn, path, int(self._meta(conn, "generation", "0")))
                changed = True
        if checked or not rows:
            self._put_meta(conn, "probe_after", checked[-1]["path"] if checked else "")
        if changed:
            self._put_meta(conn, "revision", int(self._meta(conn, "revision")) + 1)
        return changed

    def page(self, *, limit: int = 50, cursor: str | None = None, filter_key: str | None = None,
             projection_only: bool = False) -> dict:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("list limit must be 1..100")
        if projection_only:
            return self._published_pages([filter_key], limit=limit, cursor=cursor)[filter_key]
        with self._connection() as conn:
            complete = self._refresh(conn)
            revision = self._meta(conn, "revision", "0")
            after = None
            if cursor:
                try:
                    value = json.loads(base64.urlsafe_b64decode(cursor.encode()))
                    if value[:3] != [self.scope, revision, filter_key]:
                        return {"items": [], "next_cursor": None, "coverage": "expired", "load_errors": []}
                    after = (float(value[3]), str(value[4]))
                except (ValueError, TypeError, IndexError):
                    raise ValueError("invalid list cursor") from None
            where, args = [], []
            if filter_key is not None:
                where.append("(filter_key=? OR filter_key='')")
                args.append(filter_key)
            if after is not None:
                where.append("(sort_at,path)<(?,?)")
                args.extend(after)
            sql = "SELECT * FROM entries" + (" WHERE " + " AND ".join(where) if where else "")
            rows = conn.execute(sql + " ORDER BY sort_at DESC,path DESC LIMIT ?", (*args, limit + 1)).fetchall()
            result, errors = [], []
            changed = False
            for row in rows[:limit]:
                path = self.root / row["path"]
                if _stamp(path) != row["stamp"]:
                    self._record(conn, path, int(self._meta(conn, "generation", "0")))
                    changed = True
                if not path.exists():
                    continue
                payload, error = self.reader(path)
                if error:
                    errors.append(error)
                elif filter_key is None or str(payload.get(self._filter_field()) or "") == filter_key:
                    result.append(payload)
            if changed:
                self._put_meta(conn, "revision", int(revision) + 1)
                complete = False
            last = rows[min(limit, len(rows)) - 1] if rows else None
            next_cursor = base64.urlsafe_b64encode(json.dumps([
                self.scope, revision, filter_key, last["sort_at"], last["path"]], separators=(",", ":")).encode()).decode() if last and len(rows) > limit and not changed else None
            return {"items": result, "next_cursor": next_cursor,
                    "coverage": "complete" if complete else "partial", "load_errors": errors}


    # LLM: 等价于对每个 key 各调一次 page(limit=limit, filter_key=key)（无游标）：同一连接只 _refresh 一次，
    #   键行用一条 filter_key IN (...) 窗口查询各取前 limit+1，空键行另取一次全局前 limit+1，按原排序合并。
    #   60-TUI 实测名册 N+1：每个助手一次独占锁+刷新，121/128 个 HTTP 工人卡在这里。
    # 函数用途: 一次取多个过滤键的首页，返回 {key: 与 page() 同形的页}。
    def first_pages(self, filter_keys, *, limit: int = 50, projection_only: bool = False) -> dict:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("list limit must be 1..100")
        keys = list(dict.fromkeys(str(key) for key in filter_keys))
        if not keys:
            return {}
        if projection_only:
            if len(keys) > _LIST_PAGE_MAX_KEYS:
                raise ValueError("list page accepts at most 100 filter keys")
            return self._published_pages(keys, limit=limit)
        with self._connection() as conn:
            complete = self._refresh(conn)
            revision = self._meta(conn, "revision", "0")
            keyed: dict[str, list] = {key: [] for key in keys}
            query_keys = [key for key in keys if key]
            for start in range(0, len(query_keys), 500):
                chunk = query_keys[start:start + 500]
                marks = ",".join("?" * len(chunk))
                for row in conn.execute(
                        "SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY filter_key "
                        "ORDER BY sort_at DESC, path DESC) AS rank_in_key FROM entries "
                        f"WHERE filter_key IN ({marks})) WHERE rank_in_key<=?", (*chunk, limit + 1)):
                    keyed[row["filter_key"]].append(row)
            shared = conn.execute("SELECT * FROM entries WHERE filter_key='' ORDER BY sort_at DESC,path DESC LIMIT ?",
                                  (limit + 1,)).fetchall()
            generation = int(self._meta(conn, "generation", "0"))
            restamped, payloads, pages, any_changed = set(), {}, {}, False
            for key in keys:
                rows = sorted([*keyed[key], *shared], key=lambda row: (row["sort_at"], row["path"]), reverse=True)[:limit + 1]
                result, errors, changed = [], [], False
                for row in rows[:limit]:
                    path = self.root / row["path"]
                    if row["path"] not in restamped and _stamp(path) != row["stamp"]:
                        self._record(conn, path, generation)
                        restamped.add(row["path"])
                    changed = changed or row["path"] in restamped
                    if not path.exists():
                        continue
                    if row["path"] not in payloads:
                        payloads[row["path"]] = self.reader(path)
                    payload, error = payloads[row["path"]]
                    if error:
                        errors.append(error)
                    elif str(payload.get(self._filter_field()) or "") == key:
                        result.append(payload)
                any_changed = any_changed or changed
                last = rows[min(limit, len(rows)) - 1] if rows else None
                next_cursor = base64.urlsafe_b64encode(json.dumps([
                    self.scope, revision, key, last["sort_at"], last["path"]], separators=(",", ":")).encode()).decode(
                ) if last and len(rows) > limit and not changed else None
                pages[key] = {"items": result, "next_cursor": next_cursor,
                              "coverage": "complete" if complete and not changed else "partial", "load_errors": errors}
            if any_changed:
                self._put_meta(conn, "revision", int(revision) + 1)
            return pages
    def refresh_page(self, *, budget) -> dict:
        """维护方显式推进一片，不等待前台持有的索引写锁。"""
        with self._connection(blocking=False, projection_page=True) as conn:
            generation = self._meta(conn, "page_epoch")
            if not generation:
                self._put_meta(conn, "page_epoch", uuid.uuid4().hex)
            complete = self._refresh(conn, budget=budget, ensure_progress=True)
            if self._tracks_task_changes and complete and not budget.exhausted():
                conn.execute(
                    "DELETE FROM task_list_publications WHERE path IN (SELECT path FROM task_list_publications "
                    "WHERE deleted=1 AND published_at<? ORDER BY published_at,path LIMIT ?)",
                    (time.time() - _LIST_CURSOR_TTL_SECONDS, _REBUILD_BATCH),
                )
            return {"coverage": "complete" if complete else "partial",
                    "generation": self._page_generation(conn),
                    "publication_position": int(self._meta(conn, "task_change_position", "0"))}

    def _page_generation(self, conn):
        epoch = self._meta(conn, "page_epoch")
        key = "generation" if self._tracks_task_changes else "revision"
        return f"{epoch}:{self._meta(conn, key, '0')}"

    def _projection_header(self):
        if os.name == "nt":
            with self.path.open("rb") as stream:
                return stream.read(20)
        return _opened_sqlite_header(self.path)

    def _published_pages(self, keys, *, limit, cursor=None):
        """从已完成的发布读取定位快照；原文复核不持有 SQLite 事务。"""
        pages = {key: {"items": [], "next_cursor": None, "coverage": "initializing", "load_errors": [],
                       "generation": None, "publication_position": 0} for key in keys}
        try:
            if not self.path.is_file():
                return pages
            source = _stamp(self.root)
            with readonly_sqlite_connection(self.path, blocking=False, stable_wal_snapshot=True) as conn:
                conn.row_factory = sqlite3.Row
                ticks_left = max(64, len(keys) * (limit + 1))
                def meter():
                    nonlocal ticks_left
                    ticks_left -= 1
                    return int(ticks_left <= 0)
                conn.set_progress_handler(meter, 256)
                conn.execute("BEGIN")
                if not self._meta(conn, "page_epoch"):
                    return pages
                generation = self._page_generation(conn)
                publication = int(self._meta(conn, "task_change_position", "0"))
                complete = self._meta(conn, "complete") == "1"
                stale = self._meta(conn, "directory") != source
                rows_by_key = {}
                now = time.time()
                for key, page in pages.items():
                    page.update(generation=generation, publication_position=publication)
                    if source == "missing":
                        page["coverage"] = "stale"
                        continue
                    boundary = self._page_boundary(cursor, key, generation, publication, now)
                    if boundary is None:
                        page["coverage"] = "expired"
                        continue
                    position, issued, after = boundary
                    rows = self._read_page_rows(conn, key, after, position, limit + 1)
                    rows_by_key[key] = (rows, position, issued)
                    page["coverage"] = "stale" if stale else "complete" if complete else "partial"
        except (OSError, sqlite3.Error) as error:
            for page in pages.values():
                page.update(coverage="unavailable", load_errors=[{
                    "code": "SESSION_LIST_PROJECTION_UNAVAILABLE", "reason": type(error).__name__,
                    "effect_outcome": "not_started", "next_action": "retry after index maintenance",
                }])
            return pages

        payloads = {}
        remaining = _LIST_PAGE_SOURCE_MAX_BYTES
        for key, (rows, position, issued) in rows_by_key.items():
            page = pages[key]
            last = None
            has_more = len(rows) > limit
            for row in rows[:limit]:
                relative = row["path"]
                path = self.root / relative
                if relative not in payloads:
                    try:
                        parts = Path(relative).parts
                        if (Path(relative).is_absolute() or any(part in {".", ".."} for part in parts)
                                or len(parts) != (2 if self.kind == "session" else 1)):
                            raise ValueError("invalid list projection locator")
                        if self.kind == "session" and not stat.S_ISDIR(path.parent.lstat().st_mode):
                            raise ValueError("invalid list projection source parent")
                        cost = path.lstat().st_size
                        if cost > _LIST_PAGE_SOURCE_MAX_BYTES:
                            stamp, payload = "oversized", {}
                            error = {"code": "SESSION_LIST_SOURCE_TOO_LARGE", "path": str(path)}
                        else:
                            if cost > remaining:
                                page["coverage"] = "partial"
                                has_more = True
                                break
                            remaining -= cost
                            stamp = _stamp(path)
                            payload, error = self.reader(path) if stamp != "missing" else ({}, None)
                            if _stamp(path) != stamp:
                                stamp = "changed"
                    except (OSError, ValueError):
                        stamp, payload = "missing", {}
                        error = {"code": "SESSION_LIST_SOURCE_CHANGED", "path": str(path)}
                    payloads[relative] = (stamp, payload, error)
                last = row
                stamp, payload, error = payloads[relative]
                if error:
                    page["load_errors"].append(error)
                    page["coverage"] = "partial"
                elif stamp != row["stamp"]:
                    page["coverage"] = "partial"
                elif key is None or str(payload.get(self._filter_field()) or "") == key:
                    page["items"].append(payload)
            if last is not None and has_more:
                value = [self.scope, generation, key, position, issued, last["sort_at"], last["path"]]
                page["next_cursor"] = base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode()).decode()
        try:
            source_changed = _stamp(self.root) != source
        except (OSError, ValueError):
            source_changed = True
        if source_changed:
            for key in rows_by_key:
                if pages[key]["coverage"] == "complete":
                    pages[key]["coverage"] = "stale"
        return pages

    def _page_boundary(self, cursor, key, generation, publication, now):
        if not cursor:
            return publication, now, None
        if type(cursor) is not str or len(cursor) > 4096:
            raise ValueError("invalid list cursor")
        try:
            scope, epoch, filter_key, position, issued, sort_at, path = json.loads(
                base64.urlsafe_b64decode(cursor.encode())
            )
            if (type(position) is not int or type(issued) not in (int, float)
                    or type(sort_at) not in (int, float) or not math.isfinite(sort_at)
                    or not isinstance(path, str)):
                raise ValueError
            if ([scope, epoch, filter_key] != [self.scope, generation, key]
                    or not 0 <= position <= publication or not 0 <= now - issued <= _LIST_CURSOR_TTL_SECONDS):
                return None
            return position, issued, (sort_at, path)
        except (ValueError, TypeError, OverflowError):
            raise ValueError("invalid list cursor") from None

    def _read_page_rows(self, conn, key, after, position, limit):
        # 每键单独沿排序索引 seek，空过滤键只承担原坏记录的诊断定位。
        rows = []
        for selected in (None,) if key is None else ("", key) if key else ("",):
            where, args = [], []
            if selected is not None:
                where.append("filter_key=?")
                args.append(selected)
            if after is not None:
                where.append("(sort_at,path)<(?,?)")
                args.extend(after)
            if self._tracks_task_changes:
                where.append("COALESCE((SELECT birth FROM task_list_publications WHERE path=entries.path),0)<=?")
                args.append(position)
            sql = "SELECT * FROM entries"
            if where:
                sql += " WHERE " + " AND ".join(where)
            rows.extend(conn.execute(sql + " ORDER BY sort_at DESC,path DESC LIMIT ?", (*args, limit)))
        return sorted(rows, key=lambda row: (row["sort_at"], row["path"]), reverse=True)[:limit]

    def artifact_tasks(self, artifact_id: str, *, limit: int = 2) -> dict:
        """只在原session_task索引定位候选；旧行每次32条回填，返回前重读原记录。"""
        if self.kind != 'session_task' or type(limit) is not int or not 1 <= limit <= 10:
            raise ValueError('invalid artifact task lookup')
        with self._connection() as conn:
            complete = self._refresh(conn)
            if self._meta(conn, 'artifact_backfill_complete') != '1':
                after = self._meta(conn, 'artifact_backfill_after')
                rows = conn.execute('SELECT path FROM entries WHERE path>? ORDER BY path LIMIT 33', (after,)).fetchall()
                for row in rows[:32]:
                    self._record(conn, self.root / row['path'], int(self._meta(conn, 'generation', '0')))
                if rows:
                    self._put_meta(conn, 'artifact_backfill_after', rows[min(32, len(rows)) - 1]['path'])
                if len(rows) <= 32 and complete:
                    self._put_meta(conn, 'artifact_backfill_complete', 1)
            complete = complete and self._meta(conn, 'artifact_backfill_complete') == '1'
            candidates = conn.execute('SELECT e.path,e.stamp FROM artifact_refs a JOIN entries e ON e.path=a.task_path '
                'WHERE a.artifact_id=? ORDER BY e.path LIMIT ?', (artifact_id, limit + 1)).fetchall()
            if len(candidates) > limit:
                complete = False
            items, errors = [], []
            for row in candidates[:limit]:
                path = self.root / row['path']
                payload, error = self.reader(path)
                if error is not None:
                    errors.append('ARTIFACT_TASK_SOURCE_UNREADABLE')
                    complete = False
                    continue
                # 索引只定位，当前原记录必须仍宣称同一ID；失效行通过原发布路径修复。
                refs = payload.get('metadata', {}).get('result_artifacts', [])
                if not any(isinstance(item, dict) and item.get('artifact_id') == artifact_id for item in refs):
                    self._record(conn, path, int(self._meta(conn, 'generation', '0')))
                    complete = False
                    continue
                items.append(payload)
            if conn.execute('SELECT 1 FROM artifact_errors LIMIT 1').fetchone():
                complete = False
            return {'items': items, 'coverage': 'complete' if complete else 'partial', 'load_errors': errors,
                    'truncated': len(candidates) > limit}
