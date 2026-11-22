"""可重建恢复投影的有界位置与写前责任；不授予业务执行、结算或文件删除权。"""
from __future__ import annotations

import base64
import ctypes
import errno
import json
import logging
import os
import sqlite3
import stat
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from ..common.json_io import check_io_deadline, locked_json_path
from ..io.readonly_sqlite import (
    ProjectionReadUnavailableError as ProjectionReadUnavailableError,
)
from ..io.readonly_sqlite import (
    _projection_directory,
    _regular_identity,
    readonly_sqlite_connection,
)
from ..io.sqlite_pool import open_budgeted_sqlite

_logger = logging.getLogger(__name__)
_PROJECTION_JOURNAL_LIMIT = 1024 * 1024


# LLM: 仅供可重建投影使用；父链已私有且稳定，不吞损坏、不截断文件、不改变canonical；连接/描述符逐次关闭。
# 函数用途: 在原路径跨进程锁内安全连接私有SQLite并原子提交单次投影事务。
@contextmanager
def private_projection_connection(path: Path, *, blocking: bool = True, deadline: float | None = None, read_only: bool = False):
    check_io_deadline(deadline)
    path = Path(path).absolute()
    if read_only:
        with readonly_sqlite_connection(path, blocking=blocking, deadline=deadline) as db:
            yield db
        return
    # 显式非阻塞调用保持一次试锁；阻塞调用的两层锁与 SQLite 共用绝对截止。
    lock_options = {"deadline_s": deadline} if blocking and deadline is not None else {}
    with _projection_directory(path) as (parent_fd, verify), locked_json_path(path, blocking=blocking, **lock_options):
        check_io_deadline(deadline)
        verify()
        identity = _regular_identity(path)
        if identity is None:
            from ..io.sqlite_scope import ensure_private_sqlite_birth
            ensure_private_sqlite_birth(path, parent_fd=parent_fd)
            identity = _regular_identity(path)
        db = None
        try:
            if identity is None:
                raise ValueError("projection identity missing before connect")
            for suffix in ("-journal", "-wal", "-shm"):
                _regular_identity(path.with_name(path.name + suffix))
            # 权限收紧只操作元数据，不能为已打开库另开关裸 FD。
            os.chmod(path.name, 0o600, dir_fd=parent_fd, follow_symlinks=False)
            verify()
            timeout = max(0.0, deadline - time.monotonic()) if deadline is not None else 5.0
            db = open_budgeted_sqlite(path, path.as_uri() + "?mode=rw", uri=True, timeout=timeout if blocking else 0.0)
            verify()
            if _regular_identity(path) != identity:
                raise ValueError("projection identity changed during connect")
            db.execute("PRAGMA synchronous=FULL")
            if os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False).st_size == 0:
                # 空库还没有数据页，可以在建表前设置增量回收。旧库需离线转换。
                db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            db.execute(f"PRAGMA journal_size_limit={_PROJECTION_JOURNAL_LIMIT}")
            db.execute("PRAGMA cache_size=-256")
            with db:
                yield db
                check_io_deadline(deadline)
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise BlockingIOError(errno.EBUSY, "projection is busy", str(path)) from exc
            raise
        finally:
            if db is not None:
                db.close()


def maintain_private_projection(db: sqlite3.Connection, *, max_pages: int = 16,
                                max_checkpoint_pages: int = 256) -> dict:
    """在低频维护中借用已锁定的写连接，先完成业务事务再调用。"""
    if type(max_pages) is not int or not 1 <= max_pages <= 256:
        raise ValueError("projection vacuum requires max_pages between 1 and 256 (not_started)")
    if type(max_checkpoint_pages) is not int or not 1 <= max_checkpoint_pages <= 1024:
        raise ValueError("projection checkpoint requires max_checkpoint_pages between 1 and 1024 (not_started)")
    if db.in_transaction:
        raise ValueError("projection maintenance requires a settled writer transaction (not_started)")
    mode = db.execute("PRAGMA auto_vacuum").fetchone()[0]
    before = db.execute("PRAGMA freelist_count").fetchone()[0]
    result = {"auto_vacuum": mode, "offline_rebuild_required": mode == 0, "vacuumed_pages": 0,
              "checkpoint": {"state": "no_wal"}}
    if mode == 2 and before:
        db.execute(f"PRAGMA incremental_vacuum({max_pages})").fetchall()
        db.commit()
        result["vacuumed_pages"] = before - db.execute("PRAGMA freelist_count").fetchone()[0]
    if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
        return result

    # SQLite 的 PASSIVE 无页数参数。原写锁下只检查一段能落在预算内的 WAL。
    main = db.execute("PRAGMA database_list").fetchone()[2]
    wal = Path(main + "-wal")
    try:
        info = wal.lstat()
    except FileNotFoundError:
        return result
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("projection maintenance requires a single-link WAL (checkpoint=not_started)")
    size = info.st_size
    if size <= 32:
        return result
    page_size = db.execute("PRAGMA page_size").fetchone()[0]
    if size > 32 + max_checkpoint_pages * (page_size + 24):
        result["checkpoint"] = {"state": "over_budget"}
        return result
    busy, frames, written = db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    result["checkpoint"] = {"state": "partial" if busy or frames != written else "complete",
                            "frames": frames, "written": written}
    return result


# LLM: cookie保存内核块位置与至多32KiB未解码尾部；每页最多读取一个块、解码128项并关闭FD。
#   尾部也随cookie落盘，目录插入锁侧车时不按旧字节位置重读已经变化的块，重启不丢进度。
#   只支持已明确实现dirent ABI的Darwin/Linux，未知平台保守报错，绝不悄悄全量枚举或跳过N个前缀。
# 函数用途: 按原生目录位置领取固定数量真实目录项，返回下一内核位置和EOF。
def directory_page(directory: Path, cookie: str = "") -> tuple[tuple[str, ...], str, bool]:
    if not (sys.platform.startswith("linux") or sys.platform == "darwin"):
        raise OSError(errno.ENOTSUP, "bounded directory discovery requires a supported native cursor")
    descriptor = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        state = json.loads(cookie) if cookie else {}
        position = int(state.get("offset", 0))
        data = base64.b64decode(state.get("tail", ""), validate=True)
        if len(data) > 32768:
            raise ValueError("native directory continuation exceeds bounded block")
        count = len(data)
        if not data:
            os.lseek(descriptor, position, os.SEEK_SET)
            library = ctypes.CDLL(None, use_errno=True)
            buffer = ctypes.create_string_buffer(32768)
            if sys.platform == "darwin":
                read_dir = library.__getdirentries64
                read_dir.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_int64)]
                read_dir.restype = ctypes.c_ssize_t
                base = ctypes.c_int64()
                count = read_dir(descriptor, buffer, len(buffer), ctypes.byref(base))
            else:
                read_dir = library.getdents64
                read_dir.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t]
                read_dir.restype = ctypes.c_ssize_t
                count = read_dir(descriptor, buffer, len(buffer))
            if count < 0:
                raise OSError(ctypes.get_errno(), "cannot read bounded directory cursor", str(directory))
            position = os.lseek(descriptor, 0, os.SEEK_CUR)
            data = buffer.raw[:count]
        names = []
        consumed = 0
        offset = 0
        while offset < len(data) and consumed < 128:
            length = int.from_bytes(data[offset + 16:offset + 18], sys.byteorder)
            name_offset = 21 if sys.platform == "darwin" else 19
            if length < 24 or offset + length > len(data):
                raise ValueError("invalid native directory entry length")
            name = os.fsdecode(data[offset + name_offset:offset + length].split(b"\0", 1)[0])
            if name not in {".", ".."}:
                names.append(name)
            offset += length
            consumed += 1
        next_cookie = json.dumps({"offset": position, "tail": base64.b64encode(data[offset:]).decode("ascii")}, separators=(",", ":"))
        return tuple(names), next_cookie, count == 0
    finally:
        os.close(descriptor)


# LLM: 数据库键不授予路径权限；Unicode请求编号可保留，但只允许一个普通文件名片段。
# 函数用途: 在拼规范路径前拒绝投影键中的越目录、空键与跨平台特殊分隔符。
def projection_key(value: str) -> str:
    if not isinstance(value, str) or not value or value in {".", ".."} or any(c in value for c in "/\\\0:"):
        raise ValueError("invalid recovery projection key")
    return value


# LLM: 指纹只是调度提示，不能作为终态或输入结算证明；缺失和非普通文件均不能产生执行许可。
# 函数用途: 无正文读取地记录规范文件的结构版本。
def projection_file_stamp(path: Path) -> str:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "missing"
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return "invalid"
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"


def _recovery_read_failure(reason, detail, *, retryable=False):
    error = ProjectionReadUnavailableError(
        f"RECOVERY_PROJECTION_READ_UNAVAILABLE: {reason}: {detail}; effect_outcome=not_started; "
        "next_action=retry after recovery projection maintenance"
    )
    error.reason = reason
    error.retryable = retryable
    error.effect_scope = "projection_read"
    error.effect_outcome = "not_started"
    return error


# LLM: 只保存定位、版本与待核责任；写前登记先于canonical，确认必须在原路径锁内重读权威并按版本CAS。
# 类用途: 提供终态投影和输入回执的有界keyset队列、目录发现与逐页文件身份审计。
class RecoveryPendingIndex:
    # 构造只记录位置；明确的 canonical 写前登记才会启动写连接。
    def __init__(self, root: Path, *, blocking: bool = True, deadline: float | None = None,
                 _initial_change: tuple[str, str] | None = None) -> None:
        self.root = Path(root)
        self.blocking, self.deadline = blocking, deadline
        self.path = self.root / "projection_state" / "recovery_pending.sqlite3"
        if _initial_change is not None:
            self.begin(*_initial_change)

    @contextmanager
    def connect(self):
        """写入和维护沿原独占门初始化；只读入口不进入这里。"""
        with private_projection_connection(self.path, blocking=self.blocking, deadline=self.deadline) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in {0, 1}:
                raise ValueError(f"unsupported recovery projection schema version: {version}")
            if version == 0:
                db.executescript("""
                    BEGIN;
                    CREATE TABLE IF NOT EXISTS entries (
                        kind TEXT NOT NULL, request_id TEXT NOT NULL, version INTEGER NOT NULL,
                        pending INTEGER NOT NULL, stamp TEXT NOT NULL,
                        PRIMARY KEY(kind, request_id));
                    CREATE INDEX IF NOT EXISTS recovery_pending ON entries(kind, request_id)
                        WHERE pending=1;
                    CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    INSERT OR IGNORE INTO meta VALUES ('sequence', '0');
                    PRAGMA user_version=1;
                    COMMIT;
                """)
            yield db

    @contextmanager
    def _read_connection(self):
        with readonly_sqlite_connection(self.path, blocking=False, deadline=self.deadline, stable_wal_snapshot=True) as db:
            try:
                db.execute("BEGIN")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version != 1:
                    raise _recovery_read_failure("schema_unavailable", f"user_version={version}, expected=1")
                yield db
            except sqlite3.Error as exc:
                name = getattr(exc, "sqlite_errorname", type(exc).__name__)
                code = getattr(exc, "sqlite_errorcode", 0) & 0xff
                busy = code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
                raise _recovery_read_failure(
                    "sqlite_read_busy" if busy else "projection_query_unavailable", name, retryable=busy
                ) from exc

    # LLM: 单个元数据值是游标提示，不是执行或结算裁决。
    # 函数用途: 在已持投影事务时读取持久位置。
    def _get(self, db, key: str, default: str = "") -> str:
        row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    # LLM: 不重写相同元数据，避免稳态轮询制造无效数据库写入。
    # 函数用途: 单点更新一个游标或维护时间。
    def _set(self, db, key: str, value) -> None:
        db.execute("INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value "
                   "WHERE meta.value!=excluded.value", (key, str(value)))

    # LLM: 在同一个SQLite投影事务内维护O(1)隔离计数，下限归零，不改表结构。
    # 函数用途: 增减某种恢复投影当前的隔离计数元数据。
    def _adjust_quarantined_count(self, db, kind: str, delta: int) -> None:
        key = f"quarantined_{kind}"
        current = int(self._get(db, key, "0") or "0")
        self._set(db, key, max(0, current + delta))

    # LLM: 序号在同一跨进程投影事务内增长，旧tick不能确认更晚的canonical变化。
    # 函数用途: 取得一个耐久单调变更序号。
    def _next(self, db) -> int:
        value = int(self._get(db, "sequence", "0")) + 1
        self._set(db, "sequence", value)
        return value

    # LLM: 调用者必须先持原canonical路径锁；登记成功后即使写入/进程失败，也保留可重读责任。
    # 函数用途: 在规范提交之前登记一次可重放变更。
    def begin(self, kind: str, request_id: str) -> int:
        with self.connect() as db:
            return self._begin(db, kind, request_id)

    # 单调责任只能在原可信连接内登记；构造和显式begin复用同一正文。
    def _begin(self, db, kind: str, request_id: str) -> int:
        request_id = projection_key(request_id)
        if kind not in {"terminal", "receipt"}:
            raise ValueError("invalid recovery projection kind")
        row = db.execute("SELECT pending FROM entries WHERE kind=? AND request_id=?", (kind, request_id)).fetchone()
        if row is not None and row[0] == 2:
            self._adjust_quarantined_count(db, kind, -1)
        version = self._next(db)
        db.execute("INSERT INTO entries VALUES (?,?,?,1,'') ON CONFLICT(kind,request_id) "
                   "DO UPDATE SET version=excluded.version,pending=1", (kind, request_id, version))
        return version

    # LLM: 审计观察只唤醒变化行；相同stat不能反复制造新版本而饿死原恢复页。
    # 函数用途: 登记一条新发现或结构版本变化的文件。
    def _observe(self, db, kind: str, request_id: str, stamp: str, row) -> tuple[int, int]:
        if row is not None and row[2] == stamp:
            return row[0], row[1]
        if row is not None and row[1] == 2:
            self._adjust_quarantined_count(db, kind, -1)
        version = self._next(db)
        db.execute("INSERT INTO entries VALUES (?,?,?,1,?) ON CONFLICT(kind,request_id) "
                   "DO UPDATE SET version=excluded.version,pending=1,stamp=excluded.stamp",
                   (kind, request_id, version, stamp))
        return version, 1

    def _refresh_position(self, db, kind):
        names = ("audit", "identity", "cookie", "directory", "pass", "scan_after")
        return tuple(self._get(db, f"{name}_{kind}") for name in names)

    def _entry(self, db, kind, key):
        return db.execute("SELECT version,pending,stamp FROM entries WHERE kind=? AND request_id=?",
                          (kind, key)).fetchone()

    def refresh(self, kind: str, directory: Path, *, force: bool = False) -> tuple[tuple[str, int, int], ...]:
        """锁外扫描一个目录页及一页已知键，用原位置和逐行版本核验后发布。"""
        if kind not in {"terminal", "receipt"}:
            raise ValueError("invalid recovery projection kind")
        directory = Path(directory)
        with self.connect() as db:
            database_identity = _regular_identity(self.path)
            position = self._refresh_position(db, kind)
            sequence = self._get(db, "sequence", "0")
            after, previous_identity, cookie, directory_stamp, pass_stamp, scan_after = position
            rows = db.execute("SELECT request_id,version,pending,stamp FROM entries "
                              "WHERE kind=? AND request_id>? ORDER BY request_id LIMIT 128", (kind, after)).fetchall()
            if not rows and after:
                rows = db.execute("SELECT request_id,version,pending,stamp FROM entries "
                                  "WHERE kind=? ORDER BY request_id LIMIT 128", (kind,)).fetchall()

        try:
            info = directory.lstat()
        except FileNotFoundError:
            info = None
        if info is not None and not stat.S_ISDIR(info.st_mode):
            raise ValueError("recovery directory must not be a link")
        identity = (info.st_dev, info.st_ino) if info else None
        names, invalid = [], []
        scan = False
        if info is not None:
            directory_identity = f"{info.st_dev}:{info.st_ino}"
            stamp = f"{directory_identity}:{info.st_mtime_ns}:{info.st_ctime_ns}"
            if previous_identity != directory_identity:
                cookie = ""
            scan = bool(cookie or force or stamp != directory_stamp or time.time() >= float(scan_after or 0))
            if scan:
                names, next_cookie, complete = directory_page(directory, cookie)
                pass_stamp = pass_stamp if cookie else stamp

        known = {projection_key(row[0]): row[1:] for row in rows}
        discovered = set()
        for name in names:
            if name.endswith(".json"):
                try:
                    discovered.add(projection_key(name[:-5]))
                except ValueError:
                    invalid.append(name)
        fresh_keys = discovered.difference(known)
        if fresh_keys:
            with self._read_connection() as db:
                sequence = self._get(db, "sequence", "0")
                for key in sorted(fresh_keys):
                    known[key] = self._entry(db, kind, key)
        observed = {key: projection_file_stamp(directory / f"{key}.json") for key in known}
        check_io_deadline(self.deadline)

        with self.connect() as db:
            # 先复核原目录及游标，避免重建或并发读页回退维护水位。
            if _regular_identity(self.path) != database_identity or self._refresh_position(db, kind) != position:
                return ()
            try:
                current = directory.lstat()
            except FileNotFoundError:
                current = None
            if current is not None and not stat.S_ISDIR(current.st_mode):
                return ()
            if identity != ((current.st_dev, current.st_ino) if current else None):
                return ()
            audited = []
            new_row_safe = self._get(db, "sequence", "0") == sequence
            for key, original in known.items():
                current_row = self._entry(db, kind, key)
                if original != current_row or (original is None and not new_row_safe):
                    continue
                if key in fresh_keys and observed[key] in {"missing", "invalid"}:
                    continue
                version, pending = self._observe(db, kind, key, observed[key], current_row)
                if key not in fresh_keys:
                    audited.append((key, version, pending))
            self._set(db, f"audit_{kind}", rows[-1][0] if rows else "")
            if scan and new_row_safe:
                if invalid:
                    self._set(db, f"invalid_{kind}", json.dumps(
                        {"count": len(invalid), "names": invalid[:8]}, ensure_ascii=False))
                self._set(db, f"identity_{kind}", directory_identity)
                self._set(db, f"pass_{kind}", pass_stamp)
                self._set(db, f"cookie_{kind}", "" if complete else next_cookie)
                if complete:
                    self._set(db, f"directory_{kind}", pass_stamp)
                    self._set(db, f"scan_after_{kind}", time.time() + 3600)
        if invalid:
            _logger.warning("RECOVERY_DISCOVERY_INVALID_NAMES directory=%s names=%r", directory, invalid[:8])
        return tuple(audited)

    # LLM: 候选只取pending部分索引并按持久调用方位置轮转；坏行或不断插入的新前缀不能重置旧积压。
    # 函数用途: 取得至多128个待核键及其确切版本。
    def page(self, kind: str, *, after: str = "", limit: int = 128) -> tuple[tuple[str, int], ...]:
        count = max(0, min(128, int(limit)))
        with self._read_connection() as db:
            rows = db.execute("SELECT request_id,version FROM entries WHERE kind=? AND pending=1 "
                              "AND request_id>? ORDER BY request_id LIMIT ?", (kind, after, count)).fetchall()
            if len(rows) < count and after:
                rows += db.execute("SELECT request_id,version FROM entries WHERE kind=? AND pending=1 "
                                   "AND request_id<=? ORDER BY request_id LIMIT ?",
                                   (kind, after, count-len(rows))).fetchall()
            return tuple((projection_key(key), version) for key, version in rows)

    # LLM: 调用方在canonical原锁内已复核当前权威；只确认领取版本，不能清掉tick期间更晚的写前登记。
    # 函数用途: CAS确认单条恢复投影，保留并发提交的新责任。
    def acknowledge(self, kind: str, request_id: str, version: int, stamp: str) -> bool:
        key = projection_key(request_id)
        with self.connect() as db:
            row = db.execute("SELECT pending FROM entries WHERE kind=? AND request_id=? AND version=?",
                             (kind, key, version)).fetchone()
            result = db.execute("UPDATE entries SET pending=0,stamp=? WHERE kind=? AND request_id=? AND version=?",
                                (stamp, kind, key, version))
            if result.rowcount == 1 and row is not None and row[0] == 2:
                self._adjust_quarantined_count(db, kind, -1)
            return result.rowcount == 1

    # LLM: 仅用于原路径锁内已确认不存在的松散规范文件，不删除任何历史或封存账；新版本CAS不匹配则保留。
    # 函数用途: 去掉已经不存在文件的调度引用。
    def forget(self, kind: str, request_id: str, version: int) -> None:
        key = projection_key(request_id)
        with self.connect() as db:
            row = db.execute("SELECT pending FROM entries WHERE kind=? AND request_id=? AND version=?",
                             (kind, key, version)).fetchone()
            result = db.execute("DELETE FROM entries WHERE kind=? AND request_id=? AND version=?",
                                (kind, key, version))
            if result.rowcount == 1 and row is not None and row[0] == 2:
                self._adjust_quarantined_count(db, kind, -1)

    # LLM: 标记/答复损坏只唤醒已知键；不构造终态、不发业务IO、不清其它待办。
    # 函数用途: 将已知完成投影重新排入有界恢复队列。
    def wake(self, kind: str, request_id: str, version: int) -> None:
        key = projection_key(request_id)
        with self.connect() as db:
            row = db.execute("SELECT pending FROM entries WHERE kind=? AND request_id=? AND version=?",
                             (kind, key, version)).fetchone()
            result = db.execute("UPDATE entries SET pending=1 WHERE kind=? AND request_id=? AND version=?",
                                (kind, key, version))
            if result.rowcount == 1 and row is not None and row[0] == 2:
                self._adjust_quarantined_count(db, kind, -1)

    # LLM: 隔离只更新本页领取版本且仍待核的记录；同一事务维护O(1)隔离计数，不升schema版以保回滚兼容。
    # 函数用途: CAS把连续确定性坏账的待核项移出活跃页，等待文件指纹变化后再唤醒。
    def quarantine(self, kind: str, request_id: str, version: int, stamp: str) -> bool:
        if kind not in {"terminal", "receipt"}:
            raise ValueError("invalid recovery projection kind")
        key = projection_key(request_id)
        with self.connect() as db:
            result = db.execute(
                "UPDATE entries SET pending=2,stamp=? WHERE kind=? AND request_id=? AND version=? AND pending=1",
                (stamp, kind, key, version),
            )
            if result.rowcount == 1:
                self._adjust_quarantined_count(db, kind, 1)
                return True
            return False

    # LLM: 仅读meta中持久化的O(1)计数，不扫描entries表；未知kind立即拒绝。
    # 函数用途: 常数时间返回当前处于隔离态的恢复项总数。
    def quarantined_count(self, kind: str) -> int:
        if kind not in {"terminal", "receipt"}:
            raise ValueError("invalid recovery projection kind")
        with self._read_connection() as db:
            return max(0, int(self._get(db, f"quarantined_{kind}", "0") or "0"))

    # LLM: 仅按严格递增keyset前向分页，不回绕；未知kind立即拒绝。
    # 函数用途: 取得至多128个处于隔离态的恢复键及其当前版本。
    def quarantined_page(self, kind: str, *, after: str = "", limit: int = 128) -> tuple[tuple[str, int], ...]:
        if kind not in {"terminal", "receipt"}:
            raise ValueError("invalid recovery projection kind")
        count = max(0, min(128, int(limit)))
        with self._read_connection() as db:
            rows = db.execute(
                "SELECT request_id,version FROM entries WHERE kind=? AND pending=2 "
                "AND request_id>? ORDER BY request_id LIMIT ?",
                (kind, after, count),
            ).fetchall()
            return tuple((projection_key(key), version) for key, version in rows)

    # LLM: 追平只表示当前已知pending为空且发现页已到EOF，不是业务全部成功的证明。
    # 函数用途: 返回本根本类发现与恢复队列的当前排空提示。
    def caught_up(self, kind: str) -> bool:
        with self._read_connection() as db:
            return (not self._get(db, f"cookie_{kind}")
                    and db.execute("SELECT 1 FROM entries WHERE kind=? AND pending=1 LIMIT 1", (kind,)).fetchone() is None)


# LLM: 只认识Gateway既有两种canonical布局；不追逐marker/答复/state等派生JSON，也不扩大原写者权限。
# 函数用途: 为原JSON writer登记一次可恢复的写前变更。
def record_canonical_change(path: Path, *, blocking: bool = True, deadline: float | None = None) -> None:
    path = Path(path)
    if path.suffix != ".json":
        return
    if path.parent.name == "input_receipts":
        root, kind = path.parent.parent, "receipt"
    elif path.parent.name == "terminal" and path.parent.parent.name == "requests":
        root, kind = path.parents[2], "terminal"
    else:
        return
    RecoveryPendingIndex(root, blocking=blocking, deadline=deadline, _initial_change=(kind, path.stem))
