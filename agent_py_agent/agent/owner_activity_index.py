"""Cell 级可重建活动索引；NULL 是未知/无期限，投影不授予执行或休眠权。"""
from __future__ import annotations

import logging
import math
import os
import sqlite3
import tempfile
import threading
import time
import uuid
from collections import Counter, deque
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from weakref import WeakValueDictionary

from .common.step_looks import step_real_path
from .path_access_policy import real_path
from .storage_backend import ensure_sqlite_wal

_DEADLINES = {"runtime_wake": "next_wake_at", "scheduler_due": "next_job_due_at", "maintenance": "next_maintenance_at"}
_UNKNOWN_FACTS = "(hard_facts IS NULL OR soft_facts IS NULL OR facts_checked_at IS NULL)"
_KNOWN_FACTS = "(hard_facts IS NOT NULL AND soft_facts IS NOT NULL AND facts_checked_at IS NOT NULL)"
_SIGNALLED_FACTS = f"({_KNOWN_FACTS} AND (hard_facts!=0 OR soft_facts!=0 OR last_activity_at>facts_checked_at))"
_DEADLINE_READY_FACTS = f"({_KNOWN_FACTS} OR facts_checked_at IS NULL)"
_LAST_FACT_ATTEMPT = "COALESCE(facts_checked_at,0)"
_REVISION_LOCK = threading.Lock()
_REVISION = time.time_ns()
_FACT_ORDERS = WeakValueDictionary()
_GATEWAY_ROOT_BY_HOME: dict[Path, Path] = {}
_ORPHAN_SCHEMA_READY: set[Path] = set()


def next_hint_revision() -> int:
    """在提交后的通知叶分配一次修订，不用墙钟倒退或旧行时间当版本。"""
    global _REVISION
    with _REVISION_LOCK:
        _REVISION += 1
        return _REVISION


class _FactOrder:
    """同进程分配的在途修订按库共享。只记没落盘的下界，不用它代替数据库里的实际事实。"""

    # measured: 已知最大副本 11,399 户，与发现器的安静户容量一致。满了就把后来的修订落库，不淘汰仍有效的下界。
    max_count = 16_384

    # 函数用途: 最后一个库持有者退出时释放整份表。修订锁只保护内存，不跨库读写。
    def __init__(self):
        self.floors = {}
        self.writers = 0
        self.sequence = 0

    # 函数用途: 读期间有事实发表，可能看到旧快照，须在原写事务里按修订排序。
    def remember(self, rows, same, revision, sequence):
        with _REVISION_LOCK:
            if self.writers or self.sequence != sequence:
                return rows
            changed = []
            for row in rows:
                key = row[:3]
                if row not in same or (key not in self.floors and len(self.floors) >= self.max_count):
                    changed.append(row)
                elif revision > same[row]:
                    self.floors[key] = max(revision, self.floors.get(key, same[row]))
            return changed

    # 函数用途: 单户和分页都在进入写事务前核对省写下界。已经进入的写者由同值读者见到，双方改用库内比较。
    @contextmanager
    def publishing(self, rows, revision):
        with _REVISION_LOCK:
            accepted = [row for row in rows if row[:3] not in self.floors or self.floors[row[:3]] < revision]
            self.writers += 1
        try:
            yield accepted
        finally:
            with _REVISION_LOCK:
                self.writers -= 1
                self.sequence += 1


def register_gateway_root_for_home(home_root: Path | str, gateway_root: Path | str) -> None:
    """登记 agent home 对应的 gateway 根目录，让孤儿日志复用 gateway_state.sqlite3 连接池。"""
    home_key = Path(os.path.realpath(home_root))
    gw_key = Path(os.path.realpath(gateway_root))
    with _REVISION_LOCK:
        _GATEWAY_ROOT_BY_HOME[home_key] = gw_key


def _default_gateway_root_for_home(home_key: Path) -> Path:
    from .common.home_paths import home_paths
    from .user_space.runtime_paths import runtime_paths_for_agent

    home = home_paths(home_key)
    return real_path(runtime_paths_for_agent(None, home.owner_home_dir, home)["gateway_workspace"])


def _gateway_root_for_home(home_root: Path | str) -> Path | None:
    home_key = step_real_path(home_root)
    with _REVISION_LOCK:
        registered = _GATEWAY_ROOT_BY_HOME.get(home_key)
    if registered is not None:
        return registered
    derived = _default_gateway_root_for_home(home_key)
    return derived if derived.is_dir() else None


# 跨进程未结标记：每个 owner 一行，seq 取单行计数器（只增不减，删行不会让新标记落在读者游标之后）。
# 写者在提交后覆盖本 owner 的 seq；网关按 seq 游标翻页，证实空闲后按所见 seq CAS 删行。c5 不读这两张表。
_ORPHAN_JOURNAL_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS orphan_journal_meta (id INTEGER PRIMARY KEY CHECK (id = 1), seq INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS orphan_changes (owner_ref TEXT PRIMARY KEY, seq INTEGER NOT NULL)",
    "CREATE INDEX IF NOT EXISTS orphan_changes_seq ON orphan_changes(seq)",
)
_GW_ORPHAN_JOURNAL_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS gw_orphan_meta (id INTEGER PRIMARY KEY CHECK (id = 1), seq INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS gw_orphan_changes (owner_ref TEXT PRIMARY KEY, seq INTEGER NOT NULL)",
    "CREATE INDEX IF NOT EXISTS gw_orphan_changes_seq ON gw_orphan_changes(seq)",
)
# 提交路径只做尽力标记：忙等上限内写不进，进程内提示和冷兜底仍在。
_ORPHAN_JOURNAL_TIMEOUT_SECONDS = 1.0
# 网关每拍至多读取的持久未结标记行数（一页）；更多变化留到下一拍续读。
ORPHAN_JOURNAL_PAGE = 256


def _ensure_gw_orphan_schema(conn: sqlite3.Connection, gw_root: Path) -> None:
    from .user_space import kept_files

    if gw_root in _ORPHAN_SCHEMA_READY:
        return
    for statement in _GW_ORPHAN_JOURNAL_SCHEMA:
        conn.execute(statement)
    kept_files.after_commit(gw_root, lambda: _ORPHAN_SCHEMA_READY.add(gw_root), scope="gateway")


def orphan_owner_ref(home):
    """owner home（含符号链接别名）→ (agent home 根, 规范 owner 编号)；不是规范 owner home 返回 None。"""
    try:
        path = step_real_path(home)
    except (TypeError, ValueError, OSError):
        return None
    parts = path.parts
    if len(parts) > 3 and parts[-3:-1] == ("owners", "local"):
        return path.parents[2], "local/" + parts[-1]
    if (len(parts) > 5 and parts[-5:-3] == ("owners", "providers") and parts[-2] in ("users", "groups")
            and parts[-3:-1] != ("local", "users")):
        return path.parents[4], "/".join(parts[-4:])
    return None


def orphan_journal_path(root) -> Path:
    return Path(root) / "global_index" / "owner_activity.sqlite3"


def _open_orphan_journal(path, *, install):
    from .io.sqlite_pool import close_sqlite_on_error, open_budgeted_sqlite

    if install:
        path.parent.mkdir(parents=True, exist_ok=True)
    with close_sqlite_on_error(open_budgeted_sqlite(path, timeout=_ORPHAN_JOURNAL_TIMEOUT_SECONDS)) as conn:
        # 标记只是提示：WAL 下不逐次 fsync，进程崩溃不丢，掉电丢的由启动发现与冷兜底补齐。
        conn.execute("PRAGMA synchronous=NORMAL")
        if install:
            ensure_sqlite_wal(conn)
            with conn:
                for statement in _ORPHAN_JOURNAL_SCHEMA:
                    conn.execute(statement)
        return conn


@contextmanager
def _orphan_writer(path, *, install):
    from .io.sqlite_scope import owns_connection_scope, projection_writer_lease

    if os.name == "posix" and not install and owns_connection_scope() and path.is_file():
        with projection_writer_lease(path, timeout=_ORPHAN_JOURNAL_TIMEOUT_SECONDS, opener=_orphan_writer) as conn:
            conn.execute("PRAGMA synchronous=NORMAL")
            yield conn
    else:
        with closing(_open_orphan_journal(path, install=install)) as conn:
            yield conn


def _write_orphan_marks(gw_root, refs) -> None:
    """把未结标记写进网关库；调用方已经开着这个库的写事务时，跟着那一笔一起提交。"""
    from .user_space import kept_files

    with kept_files.transaction(gw_root, scope="gateway", durable=False) as conn:
        _ensure_gw_orphan_schema(conn, gw_root)
        for ref in refs:
            conn.execute(
                "INSERT INTO gw_orphan_meta(id, seq) VALUES(1, 1) "
                "ON CONFLICT(id) DO UPDATE SET seq=seq+1"
            )
            conn.execute(
                "INSERT INTO gw_orphan_changes(owner_ref, seq) "
                "VALUES(?, (SELECT seq FROM gw_orphan_meta WHERE id=1)) "
                "ON CONFLICT(owner_ref) DO UPDATE SET seq=excluded.seq",
                (ref,),
            )


def _note_orphan_journal(root, ref) -> bool:
    gw_root = _gateway_root_for_home(root)
    if gw_root is not None:
        try:
            _write_orphan_marks(gw_root, (ref,))
            return True
        except (sqlite3.Error, OSError):
            with _REVISION_LOCK:
                _ORPHAN_SCHEMA_READY.discard(gw_root)
            return False

    path = orphan_journal_path(root)
    for install in (False, True):
        try:
            with _orphan_writer(path, install=install) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("INSERT INTO orphan_journal_meta(id, seq) VALUES(1, 1) "
                             "ON CONFLICT(id) DO UPDATE SET seq=seq+1")
                conn.execute("INSERT INTO orphan_changes(owner_ref, seq) "
                             "VALUES(?, (SELECT seq FROM orphan_journal_meta WHERE id=1)) "
                             "ON CONFLICT(owner_ref) DO UPDATE SET seq=excluded.seq", (ref,))
            return True
        except (sqlite3.Error, OSError):
            continue  # 首次缺库/缺表时建表重试一次；仍失败留给进程内提示与冷兜底。
    return False


class OrphanJournalReader:
    """控制线程独占的一条读连接；库被替换（inode 变化）或读错后下次重开。"""

    def __init__(self, root, *, gateway_root: Path | str | None = None):
        gw = Path(os.path.realpath(gateway_root)) if gateway_root is not None else _gateway_root_for_home(root)
        self._gateway_root = gw
        if gw is not None:
            from .user_space import kept_files

            self.path = kept_files.db_path_for_root(gw, "gateway")
        else:
            self.path = orphan_journal_path(root)
        self._conn = None
        self._identity = None

    def _ensure_gw_ready(self) -> None:
        if self._gateway_root is None:
            return
        with _REVISION_LOCK:
            if self._gateway_root in _ORPHAN_SCHEMA_READY:
                return
        from .user_space import kept_files

        with kept_files.transaction(self._gateway_root, scope="gateway", durable=False) as conn:
            _ensure_gw_orphan_schema(conn, self._gateway_root)

    def _connection(self):
        try:
            info = os.stat(self.path)
            identity = (info.st_dev, info.st_ino)
        except FileNotFoundError:
            identity = None
        if self._conn is not None and identity == self._identity:
            return self._conn
        self.close()
        conn = _open_orphan_journal(self.path, install=True)
        info = os.stat(self.path)
        self._conn, self._identity = conn, (info.st_dev, info.st_ino)
        return conn

    def last_seq(self) -> int:
        if self._gateway_root is not None:
            from .user_space import kept_files

            self._ensure_gw_ready()
            with kept_files._borrow_read_connection(self._gateway_root, "gateway") as conn:
                row = conn.execute("SELECT seq FROM gw_orphan_meta WHERE id=1").fetchone()
            return int(row[0]) if row else 0
        try:
            row = self._connection().execute("SELECT seq FROM orphan_journal_meta WHERE id=1").fetchone()
        except sqlite3.Error:
            self.close()
            raise
        return int(row[0]) if row else 0

    def read(self, after: int):
        if self._gateway_root is not None:
            from .user_space import kept_files

            self._ensure_gw_ready()
            with kept_files._borrow_read_connection(self._gateway_root, "gateway") as conn:
                return conn.execute(
                    "SELECT owner_ref, seq FROM gw_orphan_changes WHERE seq>? ORDER BY seq LIMIT ?",
                    (after, ORPHAN_JOURNAL_PAGE),
                ).fetchall()
        try:
            return self._connection().execute(
                "SELECT owner_ref, seq FROM orphan_changes WHERE seq>? ORDER BY seq LIMIT ?",
                (after, ORPHAN_JOURNAL_PAGE)).fetchall()
        except sqlite3.Error:
            self.close()
            raise

    def clear(self, marks) -> None:
        """一笔删掉一批 (编号, seq)；只删读者见过的那一版，写者其后覆盖的更新 seq 保留。"""
        if self._gateway_root is not None:
            from .user_space import kept_files

            self._ensure_gw_ready()
            with kept_files.transaction(self._gateway_root, scope="gateway", durable=False) as conn:
                conn.executemany("DELETE FROM gw_orphan_changes WHERE owner_ref=? AND seq<=?", marks)
            return
        conn = self._connection()
        try:
            with conn:
                conn.executemany("DELETE FROM orphan_changes WHERE owner_ref=? AND seq<=?", marks)
        except sqlite3.Error:
            self.close()
            raise

    def close(self):
        conn, self._conn, self._identity = self._conn, None, None
        if conn is not None:
            conn.close()


# 每个线程各自一份：None 表示没有人在攒，标记当场写。
class _MarksInHand(threading.local):
    notes: list | None = None


# LLM: 盘上的标记只管两件事：别的进程里的读者看得到，重启后知道先查谁。读者就在本进程时（网关的孤儿核对），行还在就够了，
#   后来的变化只走内存环；读者证实空闲、又没有还没读到的变化，才先放掉标记再删行，所以跳过落盘不会漏掉新开的运行。
#   没有读者的进程（命令行、子代理）每次都落盘。环被覆盖时，读者把还有标记的所有者全部当作有变化。
class OrphanChanges:
    """按提交顺序只记 (根, owner 编号)；读者各持游标。持久日志先写，跨进程与重启都能看到。"""

    capacity = 16_384

    def __init__(self):
        self._sequence = 0
        self._ring: list[tuple[Path, str]] = []
        self._followed: set[Path] = set()
        self._marked: set[tuple[Path, str]] = set()
        self._hand = _MarksInHand()

    def follow(self, root: Path) -> None:
        with _REVISION_LOCK:
            self._followed.add(root)

    def unfollow(self, root: Path) -> None:
        with _REVISION_LOCK:
            self._followed.discard(root)
            self._marked = {located for located in self._marked if located[0] != root}

    def marked(self, root: Path) -> tuple[tuple[Path, str], ...]:
        with _REVISION_LOCK:
            return tuple(located for located in self._marked if located[0] == root)

    def note(self, home):
        if not home:
            return
        located = orphan_owner_ref(home)
        if located is None:
            return
        # 旧修订锁只保护内存槽位。路径解析和存储操作全部在锁外。
        with _REVISION_LOCK:
            if located in self._marked:
                self._append_locked(located)
                return
        in_hand = self._hand.notes
        if in_hand is not None:
            in_hand.append(located)
            return
        self._publish((located,), written=_note_orphan_journal(*located))

    def _append_locked(self, located) -> None:
        if len(self._ring) < self.capacity:
            self._ring.append(located)
        else:
            self._ring[self._sequence % self.capacity] = located
        self._sequence += 1

    def _publish(self, changes, *, written) -> None:
        with _REVISION_LOCK:
            for located in changes:
                if written and located[0] in self._followed:
                    self._marked.add(located)
                self._append_locked(located)

    @contextmanager
    def in_hand(self):
        """本线程新开的运行先记在手里，由紧接着的网关绑定那一笔带走；离开时还没带走的单独写。"""
        outer = self._hand.notes
        self._hand.notes = notes = []
        try:
            yield
        finally:
            self._hand.notes = outer
            for located in dict.fromkeys(notes):
                self._publish((located,), written=_note_orphan_journal(*located))

    def join_commit(self, gateway_root: Path) -> None:
        """把手里的标记写进本线程正开着的网关写事务，提交成功才算数。"""
        from .user_space import kept_files

        notes = self._hand.notes
        if not notes or not kept_files.is_enabled(gateway_root, scope="gateway"):
            return
        real_root = step_real_path(gateway_root)
        carried = [located for located in dict.fromkeys(notes) if _gateway_root_for_home(located[0]) == real_root]

        def committed():
            notes[:] = [located for located in notes if located not in carried]
            self._publish(carried, written=True)

        if carried:
            _write_orphan_marks(gateway_root, [ref for _, ref in carried])
            kept_files.after_commit(gateway_root, committed, scope="gateway")

    def release(self, root: Path, refs, after: int) -> set[str]:
        """读者要删这些行：只放掉没有新变化的，返回可以删的编号。环被覆盖时一个都不放。"""
        with _REVISION_LOCK:
            if self._sequence - after > len(self._ring):
                return set()
            unseen = {self._ring[i % self.capacity] for i in range(after, self._sequence)}
            free = {ref for ref in refs if (root, ref) not in unseen}
            self._marked -= {(root, ref) for ref in free}
            return free

    def cursor(self):
        with _REVISION_LOCK:
            return self._sequence

    def read(self, after):
        with _REVISION_LOCK:
            start = max(after, self._sequence - len(self._ring))
            end = min(start + 256, self._sequence)
            refs = tuple(self._ring[i % self.capacity] for i in range(start, end))
        return end, refs, start != after


orphan_changes = OrphanChanges()
note_orphan_change = orphan_changes.note


def owner_key(owner) -> tuple[str, str, str]:
    if isinstance(owner, tuple) and len(owner) == 3:
        return tuple(str(value) for value in owner)
    if isinstance(owner, dict):
        return str(owner["provider"]), str(owner.get("kind", owner.get("owner_kind"))), str(owner.get("id", owner.get("owner_id")))
    return owner.provider, owner.owner_kind, owner.owner_id


@dataclass(frozen=True)
class _WakePriorityCursor:
    database: tuple[int, int]
    now: float
    facts_before: float
    positions: dict[str, tuple]


def _create_activity_schema(conn: sqlite3.Connection, table: str, rev_table: str, idx_prefix: str) -> None:
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {table} (
        provider TEXT NOT NULL, owner_kind TEXT NOT NULL, owner_id TEXT NOT NULL,
        next_wake_at REAL, next_job_due_at REAL, next_maintenance_at REAL,
        hard_facts INTEGER, soft_facts INTEGER,
        facts_revision INTEGER NOT NULL DEFAULT 0, facts_checked_at REAL,
        last_activity_at REAL, PRIMARY KEY(provider, owner_kind, owner_id))""")
    # 各kind独立CAS；不能让较新的job通知吞掉较旧但尚未发表的runtime通知。
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {rev_table} (
        provider TEXT NOT NULL, owner_kind TEXT NOT NULL, owner_id TEXT NOT NULL,
        kind TEXT NOT NULL, revision INTEGER NOT NULL,
        PRIMARY KEY(provider, owner_kind, owner_id, kind))""")
    conn.execute(f"CREATE INDEX IF NOT EXISTS {idx_prefix}_checked ON {table}(facts_checked_at)")
    conn.execute(f"""CREATE INDEX IF NOT EXISTS {idx_prefix}_unknown
        ON {table}(provider,owner_kind,owner_id)
        WHERE hard_facts IS NULL OR soft_facts IS NULL OR facts_checked_at IS NULL""")
    for column in _DEADLINES.values():
        conn.execute(f"CREATE INDEX IF NOT EXISTS {idx_prefix}_{column} ON {table}({column})")
    conn.execute(f"""CREATE INDEX IF NOT EXISTS {idx_prefix}_unknown_attempt
        ON {table}({_LAST_FACT_ATTEMPT},provider,owner_kind,owner_id) WHERE {_UNKNOWN_FACTS}""")
    conn.execute(f"""CREATE INDEX IF NOT EXISTS {idx_prefix}_known_checked
        ON {table}(facts_checked_at) WHERE {_KNOWN_FACTS}""")
    conn.execute(f"""CREATE INDEX IF NOT EXISTS {idx_prefix}_signalled
        ON {table}(facts_checked_at) WHERE {_SIGNALLED_FACTS}""")
    for column in _DEADLINES.values():
        conn.execute(f"""CREATE INDEX IF NOT EXISTS {idx_prefix}_ready_{column}
            ON {table}({column}) WHERE {_DEADLINE_READY_FACTS} AND {column} IS NOT NULL""")


_ACTIVITY_FIELDS = ("provider", "owner_kind", "owner_id", "next_wake_at", "next_job_due_at",
                    "next_maintenance_at", "hard_facts", "soft_facts", "facts_revision",
                    "facts_checked_at", "last_activity_at")
_LEGACY_ACTIVITY = ("owner_activity", "deadline_revisions", "orphan_journal_meta", "orphan_changes")
_GATEWAY_ACTIVITY = ("gw_owner_activity", "gw_deadline_revisions", "gw_orphan_meta", "gw_orphan_changes")
_SQLITE_SIDECARS = ("-shm", "-wal", "-journal")


class ActivityMergeConflict(ValueError):
    def __init__(self, reasons):
        self.reasons = dict(reasons)
        super().__init__(f"OWNER_ACTIVITY_MERGE_CONFLICT: {self.reasons}")


def _merge_activity(src, dst, source, destination):
    activity, revisions, meta, orphans = source
    dest_activity, dest_revisions, dest_meta, dest_orphans = destination
    tables = {r[0] for r in src.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if source == _LEGACY_ACTIVITY:
        known = dict(zip(source, (_ACTIVITY_FIELDS, (*_ACTIVITY_FIELDS[:3], "kind", "revision"),
                                  ("id", "seq"), ("owner_ref", "seq"))))
        unknown = sum(not t.startswith("sqlite_") and t not in known for t in tables)
        extra = sum(r[1] not in known[t] for t in tables.intersection(known)
                    for r in src.execute(f"PRAGMA table_info({t})"))
        if not tables.intersection(known):
            raise ActivityMergeConflict({"unrecognized_activity_database": 1})
        if unknown or extra:
            raise ActivityMergeConflict({"unmapped_tables": unknown, "unmapped_columns": extra})
    source_revs = {tuple(r[:4]): r[4] for r in src.execute(
        f"SELECT provider,owner_kind,owner_id,kind,revision FROM {revisions}")} if revisions in tables else {}
    invalid = sum(type(v) is not int for v in source_revs.values())
    if invalid:
        raise ActivityMergeConflict({"deadline_revision": invalid})
    revision_owners = Counter(k[:3] for k in source_revs)
    conflicts = Counter()
    columns = ",".join(_ACTIVITY_FIELDS)
    key_match = "provider=? AND owner_kind=? AND owner_id=?"
    values = ",".join("?" for _ in _ACTIVITY_FIELDS)
    processed = 0
    if activity in tables:
        for r in src.execute(f"SELECT {columns} FROM {activity}"):
            key = tuple(r[:3])
            revision_owners.pop(key, None)
            current = dst.execute(f"SELECT {columns} FROM {dest_activity} WHERE {key_match}", key).fetchone()
            processed += 1
            if current is None:
                dst.execute(f"INSERT INTO {dest_activity}({columns}) VALUES({values})", tuple(r))
                continue
            merged = list(current)
            if type(r[8]) is not int or type(current[8]) is not int:
                conflicts["facts_revision"] += 1
            elif r[8] > current[8]:
                merged[6:10] = r[6:10]
            elif r[8] == current[8] and tuple(r[6:10]) != tuple(current[6:10]):
                conflicts["facts_equal_revision"] += 1
            if any(v is not None and type(v) not in (int, float) for v in (r[10], current[10])):
                conflicts["activity_timestamp"] += 1
            elif r[10] is not None and (current[10] is None or r[10] > current[10]):
                merged[10] = r[10]
            current_revs = dict(dst.execute(
                f"SELECT kind,revision FROM {dest_revisions} WHERE {key_match}", key))
            for idx, kind in enumerate(_DEADLINES, start=3):
                incoming, existing = source_revs.get((*key, kind)), current_revs.get(kind)
                if any(v is not None and type(v) is not int for v in (incoming, existing)):
                    conflicts["deadline_revision"] += 1
                    continue
                if r[idx] == current[idx] or (r[idx] is None and incoming is None):
                    continue
                if current[idx] is None and existing is None:
                    merged[idx] = r[idx]
                elif type(incoming) is not int or type(existing) is not int or incoming == existing:
                    conflicts["deadline_unordered"] += 1
                elif incoming > existing:
                    merged[idx] = r[idx]
            if merged != list(current):
                updates = ",".join(f"{field}=?" for field in _ACTIVITY_FIELDS[3:])
                dst.execute(f"UPDATE {dest_activity} SET {updates} WHERE {key_match}", (*merged[3:], *key))
    if revision_owners:
        conflicts["deadline_without_activity"] = sum(revision_owners.values())
    if conflicts:
        raise ActivityMergeConflict(conflicts)
    dst.executemany(f"INSERT INTO {dest_revisions}(provider,owner_kind,owner_id,kind,revision) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(provider,owner_kind,owner_id,kind) DO UPDATE SET revision=max(revision,excluded.revision)",
                    ((*key, rev) for key, rev in source_revs.items()))
    for src_table, dest_table, key_column in ((meta, dest_meta, "id"), (orphans, dest_orphans, "owner_ref")):
        if src_table in tables:
            dst.executemany(f"INSERT INTO {dest_table}({key_column},seq) VALUES(?,?) "
                            f"ON CONFLICT({key_column}) DO UPDATE SET seq=max(seq,excluded.seq)",
                            src.execute(f"SELECT {key_column},seq FROM {src_table}"))
    return processed


class OwnerActivityIndex:
    """持久化期限和事实，供发现路径筛选候选。"""

    def __init__(self, path, *, legacy_path: Path | str | None = None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._use_gateway_db = self.path.name == "gateway_state.sqlite3"
        self._gateway_root = Path(os.path.realpath(self.path.parent)) if self._use_gateway_db else None
        self._legacy_path = Path(legacy_path) if legacy_path is not None else None
        self._table = "gw_owner_activity" if self._use_gateway_db else "owner_activity"
        self._rev_table = "gw_deadline_revisions" if self._use_gateway_db else "deadline_revisions"
        self._idx_prefix = "gw_owner_activity" if self._use_gateway_db else "owner_activity"
        self._cached_identity: tuple[int, int] | None = None

        if self._use_gateway_db:
            persisted = self._initialize_gateway()
            status = self.path.stat()
            self._cached_identity = (status.st_dev, status.st_ino)
        else:
            from .io.sqlite_connection import sqlite_error_details
            from .io.sqlite_scope import rebuild_damaged_projection

            # SQLite 会把既有零字节文件当新库。保留这种快照但不声称它原来一定有数据；真正首次创建不备份。
            try:
                empty = self.path.lstat().st_size == 0
            except FileNotFoundError:  # absent: 规范路径尚不存在，本次是首次建库，没有旧快照要保存。
                empty = False

            def source():
                return {"source": "owner_homes_and_scheduler_ledgers"}

            if empty:
                rebuild_damaged_projection(self.path, ValueError("preexisting_empty_projection"), source,
                                           keep_empty_source=True)
            try:
                persisted = self._initialize()
            except sqlite3.DatabaseError as error:
                if sqlite_error_details(error).get("category") != "structural":
                    raise
                # 这里只存发现提示，各 owner 的目录、调度账本和运行记录由原分页发现补齐。
                rebuild_damaged_projection(self.path, error, source)
                persisted = self._initialize()
                logging.getLogger(__name__).warning("OWNER_ACTIVITY_INDEX_REBUILT path=%s reason=%s", self.path, error)
            else:
                if empty:
                    logging.getLogger(__name__).warning("OWNER_ACTIVITY_EMPTY_SNAPSHOT path=%s", self.path)
        # 重启恰遇墙钟回退时，也不能用较低的进程序号覆盖已持久化修订。
        def publish_revision():
            global _REVISION
            with _REVISION_LOCK:
                _REVISION = max(_REVISION, int(persisted or 0))

        if self._use_gateway_db:
            from .user_space import kept_files

            kept_files.after_commit(self._gateway_root, publish_revision, scope="gateway")
        else:
            publish_revision()
        identity = self.wake_database_identity()
        with _REVISION_LOCK:
            self._fact_order = _FACT_ORDERS.setdefault(identity, _FactOrder())

    def _initialize_gateway(self):
        from .io.readonly_sqlite import _regular_file_stat
        from .user_space import kept_files

        has_older = self._legacy_path is not None and _regular_file_stat(self._legacy_path, require_owner=True) is not None
        with kept_files.transaction(self._gateway_root, scope="gateway", durable=has_older) as conn:
            _create_activity_schema(conn, self._table, self._rev_table, self._idx_prefix)
            # 只留在网关库，不进回退导出。旧活动库只认原有四张表和列。
            conn.execute("""CREATE TABLE IF NOT EXISTS gw_owner_quiet (
                provider TEXT NOT NULL, owner_kind TEXT NOT NULL, owner_id TEXT NOT NULL,
                revision INTEGER NOT NULL, digest TEXT NOT NULL,
                PRIMARY KEY(provider,owner_kind,owner_id)) WITHOUT ROWID""")
            _ensure_gw_orphan_schema(conn, self._gateway_root)
            if has_older:
                # 这里只有发现提示，接不成也不耽误启动：没接上的由目录和账本的分页发现补齐，原件留着。
                kept_files.look_again(self._gateway_root, "gw_owner_activity", scope="gateway")
                kept_files.adopt_tables(self._gateway_root, "gw_owner_activity", found=lambda: has_older,
                                        install=self._adopt_older_activity, scope="gateway", for_write=False)
            row = conn.execute(
                f"SELECT MAX(revision) FROM ("
                f"SELECT MAX(facts_revision) AS revision FROM {self._table} "
                f"UNION ALL SELECT MAX(revision) FROM {self._rev_table})"
            ).fetchone()
            return row[0] if row else 0

    def _adopt_older_activity(self, conn, _first, older):
        with older.database(self._legacy_path, timeout=0) as src:
            if src is not None:
                _merge_activity(src, conn, _LEGACY_ACTIVITY, _GATEWAY_ACTIVITY)

    def _initialize(self):
        with closing(self._connect()) as conn, conn:
            ensure_sqlite_wal(conn)
            _create_activity_schema(conn, self._table, self._rev_table, self._idx_prefix)
            return conn.execute(
                f"SELECT MAX(revision) FROM (SELECT MAX(facts_revision) AS revision FROM {self._table} "
                f"UNION ALL SELECT MAX(revision) FROM {self._rev_table})"
            ).fetchone()[0]

    def _connect(self, *, timeout=None):
        from .io.sqlite_pool import close_sqlite_on_error, open_budgeted_sqlite
        options = {} if timeout is None else {"timeout": timeout}
        with close_sqlite_on_error(open_budgeted_sqlite(self.path, **options)) as conn:
            conn.row_factory = sqlite3.Row
            return conn

    @contextmanager
    def _write(self, timeout=None, *, immediate: bool = False):
        if self._use_gateway_db:
            from .user_space import kept_files

            wait_ms = None if timeout is None else max(0, int(timeout * 1000))
            with kept_files.transaction(
                self._gateway_root, scope="gateway", durable=False, wait_ms=wait_ms
            ) as conn:
                prev_factory = conn.row_factory
                conn.row_factory = sqlite3.Row
                try:
                    yield conn
                finally:
                    conn.row_factory = prev_factory
            return

        from .io.sqlite_scope import owns_connection_scope, projection_writer_lease

        if os.name == "posix" and owns_connection_scope() and self.path.is_file():
            # measured: 原 sqlite3.connect 默认忙等 5 秒，显式预算逐次传入。
            with projection_writer_lease(self.path, timeout=5.0 if timeout is None else timeout, opener=type(self)) as conn:
                conn.row_factory = sqlite3.Row
                with conn:
                    if immediate:
                        conn.execute("BEGIN IMMEDIATE")
                    yield conn
        else:
            with closing(self._connect() if timeout is None else self._connect(timeout=timeout)) as conn:
                with conn:
                    if immediate:
                        conn.execute("BEGIN IMMEDIATE")
                    yield conn

    def note_deadline(self, owner, kind, due_wall: float | None, *, revision: int,
                      timeout=None, is_current=None, clear_existing=False):
        column = _DEADLINES[kind]
        if due_wall is not None and not math.isfinite(due_wall):
            raise ValueError("deadline must be finite or None")
        key = owner_key(owner)
        deadline = None if timeout is None else time.monotonic() + float(timeout)
        if self._use_gateway_db and is_current is None:
            with self._read_connection() as rconn:
                if clear_existing:
                    existing_val = rconn.execute(
                        f"SELECT {column} FROM {self._table} WHERE provider=? AND owner_kind=? AND owner_id=?",
                        key,
                    ).fetchone()
                    if existing_val is None or existing_val[0] is None:
                        return
                rev_row = rconn.execute(
                    f"SELECT revision FROM {self._rev_table} "
                    "WHERE provider=? AND owner_kind=? AND owner_id=? AND kind=?",
                    (*key, kind),
                ).fetchone()
                if rev_row is not None and rev_row[0] >= revision:
                    return
        remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
        with self._write(remaining, immediate=is_current is not None) as conn:
            if is_current is not None and not is_current():
                return
            if clear_existing and conn.execute(
                f"SELECT 1 FROM {self._table} WHERE provider=? AND owner_kind=? AND owner_id=? AND {column} IS NOT NULL",
                key,
            ).fetchone() is None:
                return
            changed = conn.execute(
                f"INSERT INTO {self._rev_table} VALUES(?,?,?,?,?) "
                "ON CONFLICT(provider,owner_kind,owner_id,kind) DO UPDATE SET revision=excluded.revision "
                f"WHERE excluded.revision > {self._rev_table}.revision",
                (*key, kind, revision),
            ).rowcount
            if changed:
                conn.execute(
                    f"INSERT INTO {self._table}(provider,owner_kind,owner_id,{column}) VALUES(?,?,?,?) "
                    f"ON CONFLICT(provider,owner_kind,owner_id) DO UPDATE SET {column}=excluded.{column}",
                    (*key, due_wall),
                )

    # 函数用途: 冷启动按本页主键取旧摘要，不从库里恢复任何路径、授权、任务状态或时刻。
    def quiet_digests(self, owners):
        if not self._use_gateway_db:
            return {}
        # 运行时期限独立于事实修订。重启时有残留或将来期限的户仍须由原登记路径查库、清除或布防。
        query = ("SELECT q.digest FROM gw_owner_quiet q JOIN gw_owner_activity a "
                 "USING(provider,owner_kind,owner_id) WHERE q.provider=? AND q.owner_kind=? AND q.owner_id=? "
                 "AND a.facts_revision=q.revision AND a.hard_facts=0 AND a.soft_facts=0 "
                 "AND a.next_wake_at IS NULL "
                 "AND a.facts_checked_at IS NOT NULL AND (a.last_activity_at IS NULL OR a.last_activity_at<=a.facts_checked_at)")
        with self._read_connection() as conn:
            return {key: row[0] for key in owners if (row := conn.execute(query, key).fetchone()) is not None}

    def note_facts(self, owner, hard: bool | None, soft: bool | None, *, revision: int, digest=None):
        self._publish_facts([(*owner_key(owner), hard, soft)], revision, digest=digest)

    def note_facts_page(self, rows, *, revision: int):
        """复用安静结论时只修差异。上次完整探测的时间留在库里，重启后仍按原时间复查。"""
        rows = [(*owner_key(owner), hard, soft) for owner, hard, soft in rows]
        if not rows:
            return
        # 另一进程可能已经改变提示，不能只凭发现器记得的结论跳过。未知、未签收的活动照常发表。
        query = (f"SELECT facts_revision FROM {self._table} WHERE provider=? AND owner_kind=? AND owner_id=? "
                 "AND hard_facts=? AND soft_facts=? AND facts_checked_at IS NOT NULL "
                 "AND (last_activity_at IS NULL OR last_activity_at<=facts_checked_at)")
        with _REVISION_LOCK:
            sequence = self._fact_order.sequence
        # 网关借公用读连接。独立活动投影沿用原登记租期，单纯 SELECT 不起写事务。
        with (self._read_connection() if self._use_gateway_db else self._write()) as conn:
            same = {row: match[0] for row in rows if (match := conn.execute(query, row).fetchone()) is not None
                    and type(match[0]) is int}
        changed = self._fact_order.remember(rows, same, revision, sequence)
        if changed:
            self._publish_facts(changed, revision, same=same)

    # 函数用途: 完整探测、失败退避和被改过的安静行仍按各自的修订拒绝迟到结果。
    def _publish_facts(self, rows, revision, *, digest=None, same=None):
        with self._fact_order.publishing(rows, revision) as accepted:
            if accepted:
                self._write_facts(accepted, revision, digest, same)

    # 函数用途: 并行发表或内存已满时，同值行只推进修订。若期间行已改动，仍须走原条件写入。
    def _advance_observation(self, conn, row, previous, revision):
        if previous >= revision:
            return True
        key = row[:3]
        advanced = conn.execute(
            f"UPDATE {self._table} SET facts_revision=? WHERE provider=? AND owner_kind=? AND owner_id=? "
            "AND facts_revision=? AND (last_activity_at IS NULL OR last_activity_at<=facts_checked_at)",
            (revision, *key, previous),
        ).rowcount
        if advanced and self._use_gateway_db:
            conn.execute("UPDATE gw_owner_quiet SET revision=? WHERE provider=? AND owner_kind=? AND owner_id=? "
                         "AND revision=?", (revision, *key, previous))
        return advanced

    # 函数用途: 只有写事务能确认落盘次序，不能用内存下界跳过 SQL 的修订比较。
    def _write_facts(self, rows, revision, digest, same):
        checked = time.time()
        with self._write() as conn:
            params = [(*row, revision, checked) for row in rows
                      if not same or row not in same or not self._advance_observation(conn, row, same[row], revision)]
            if not params:
                return
            updated = conn.executemany(
                f"INSERT INTO {self._table}(provider,owner_kind,owner_id,hard_facts,soft_facts,facts_revision,facts_checked_at) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(provider,owner_kind,owner_id) DO UPDATE SET "
                "hard_facts=excluded.hard_facts,soft_facts=excluded.soft_facts,"
                "facts_revision=excluded.facts_revision,facts_checked_at=excluded.facts_checked_at "
                f"WHERE excluded.facts_revision > {self._table}.facts_revision",
                params,
            )
            if self._use_gateway_db and digest is not None and updated.rowcount == 1:
                conn.execute("INSERT OR REPLACE INTO gw_owner_quiet VALUES (?,?,?,?,?)",
                             (*rows[0][:3], revision, digest))

    def note_activity(self, owner, at):
        key = owner_key(owner)
        if self._use_gateway_db:
            with self._read_connection() as rconn:
                row = rconn.execute(
                    f"SELECT last_activity_at FROM {self._table} WHERE provider=? AND owner_kind=? AND owner_id=?",
                    key,
                ).fetchone()
                if row is not None and row[0] is not None and row[0] >= at:
                    return
        with self._write() as conn:
            conn.execute(
                f"INSERT INTO {self._table}(provider,owner_kind,owner_id,last_activity_at) VALUES(?,?,?,?) "
                "ON CONFLICT(provider,owner_kind,owner_id) DO UPDATE SET "
                "last_activity_at=MAX(COALESCE(last_activity_at,excluded.last_activity_at),excluded.last_activity_at)",
                (*key, at),
            )

    @contextmanager
    def _read_connection(self):
        if self._use_gateway_db:
            from .user_space import kept_files

            with kept_files._borrow_read_connection(self._gateway_root, "gateway") as conn:
                prev_factory = conn.row_factory
                conn.row_factory = sqlite3.Row
                try:
                    yield conn
                finally:
                    conn.row_factory = prev_factory
            return

        from .io.readonly_sqlite import readonly_sqlite_connection

        with readonly_sqlite_connection(
            self.path, stable_wal_snapshot=True, require_private_directory=False,
        ) as conn:
            conn.row_factory = sqlite3.Row
            yield conn

    def row(self, owner):
        key = owner_key(owner)
        with self._read_connection() as conn:
            row = conn.execute(
                f"SELECT * FROM {self._table} WHERE provider=? AND owner_kind=? AND owner_id=?", key
            ).fetchone()
            if row is None:
                return None
            revisions = conn.execute(
                f"SELECT kind,revision FROM {self._rev_table} WHERE provider=? AND owner_kind=? AND owner_id=?", key
            ).fetchall()
        return {**dict(row), "deadline_revisions": {row["kind"]: row["revision"] for row in revisions}}

    def due_owners(self, kind, *, now, limit):
        """只取某类期限已到的头部（按期限先后、有界）；一次短连接，不逐owner读行。"""
        column = _DEADLINES[kind]
        with self._read_connection() as conn:
            return [tuple(row) for row in conn.execute(
                f"SELECT provider,owner_kind,owner_id FROM {self._table} WHERE {column}<=? ORDER BY {column} LIMIT ?",
                (now, max(1, int(limit))),
            )]

    def priority_owners(self, *, now, facts_before, limit):
        """到期项保留席位，读失败的 owner 到复核时刻后按最早尝试顺序重试。"""
        owners, _ = self._priority_page(now, facts_before, limit, paging=False)
        return owners

    def wake_database_identity(self) -> tuple[int, int]:
        if self._use_gateway_db and self._cached_identity is not None:
            return self._cached_identity
        # 同库 note_facts 会推进修改时间，不能据此让常驻到期项重复占据表头。
        status = self.path.stat()
        return status.st_dev, status.st_ino

    def wake_priority_page(self, *, now, facts_before, limit, after, expected_database=None, include_stale=True):
        """两条共享唤醒车道按前沿续取；换库后 rowid 和已耗尽的前沿都不再有效。"""
        database = expected_database if expected_database is not None else self.wake_database_identity()
        if after is None or after.database != database:
            after = _WakePriorityCursor(database, now, facts_before, {})
        # 只在同一库的同一轮冻结上界，否则慢盘下刚复核过的行可能在轮末再次变旧。
        owners, following = self._priority_page(
            after.now, after.facts_before, limit, paging=True, positions=after.positions, include_stale=include_stale)
        if self.wake_database_identity() != database:
            # 读页跨过换库，不发表混合结果。只保留续拍标记，下拍再从新库头部开始。
            return [], _WakePriorityCursor(database, now, facts_before, {})
        cursor = _WakePriorityCursor(database, after.now, after.facts_before, following) if following else None
        return owners, cursor

    def _priority_page(self, now, facts_before, limit, *, paging, positions=None, include_stale=True):
        limit = max(1, int(limit))
        positions = positions or {}
        following = {}
        with self._read_connection() as conn:
            def frontier(index, predicate, stamp, ceiling, *, by_owner=False):
                if positions and index not in positions:
                    return deque()  # 这一前沿已经耗尽。
                rows = _frontier_rows(conn, self._table, index, predicate, stamp, ceiling, positions.get(index),
                                      limit + int(paging), by_owner=by_owner)
                if len(rows) > limit:
                    rows.pop()
                    last = rows[-1]
                    following[index] = (last[3], last[:3] if by_owner else (last[4],))
                return deque(row[:3] for row in rows)

            unknown = frontier(f"{self._idx_prefix}_unknown_attempt", _UNKNOWN_FACTS,
                               _LAST_FACT_ATTEMPT, max(0, facts_before), by_owner=True)
            # 即使外部进程只更新活动库而未发本机通知，正事实仍保留原复核上界。
            stale = (frontier(f"{self._idx_prefix}_known_checked", _KNOWN_FACTS, "facts_checked_at", facts_before)
                     if include_stale else frontier(f"{self._idx_prefix}_signalled", _SIGNALLED_FACTS,
                                                    "facts_checked_at", facts_before))
            deadlines = [
                frontier(f"{self._idx_prefix}_ready_{column}", _DEADLINE_READY_FACTS, column, now)
                for kind, column in _DEADLINES.items() if not paging or kind != "maintenance"
            ]

        candidates = {}
        if paging:
            # 每个前沿只取一片；整批交给发现器按数量和时间分拍，连 limit=1 时也不会饿死次前沿。
            frontiers = [*deadlines, unknown, stale]
            _take_priority_candidates(frontiers, candidates, sum(map(len, frontiers)))
        else:
            _take_priority_candidates(deadlines, candidates, (limit + 1) // 2)
            _take_priority_candidates([unknown, stale], candidates, limit)
            _take_priority_candidates(deadlines, candidates, limit)
        return list(candidates), following

    def forget_owner(self, owner):
        """只清失效投影，不删除任何owner权威文件。"""
        key = owner_key(owner)
        if self._use_gateway_db:
            with self._read_connection() as rconn:
                has_act = rconn.execute(
                    f"SELECT 1 FROM {self._table} WHERE provider=? AND owner_kind=? AND owner_id=?",
                    key,
                ).fetchone()
                has_rev = rconn.execute(
                    f"SELECT 1 FROM {self._rev_table} WHERE provider=? AND owner_kind=? AND owner_id=? LIMIT 1",
                    key,
                ).fetchone()
                if has_act is None and has_rev is None:
                    return
        with self._write() as conn:
            conn.execute(f"DELETE FROM {self._table} WHERE provider=? AND owner_kind=? AND owner_id=?", key)
            conn.execute(f"DELETE FROM {self._rev_table} WHERE provider=? AND owner_kind=? AND owner_id=?", key)
            if self._use_gateway_db:
                conn.execute("DELETE FROM gw_owner_quiet WHERE provider=? AND owner_kind=? AND owner_id=?", key)


# LLM: 这份索引只是“什么时候去看谁”的提示，旧版自己也会重建；旧目标坏了、合不拢，不能挡住整个回退。
# 函数用途: 把活动索引写回旧库；旧目标合不进来就原样挪到旁边留着，用库里的内容另写一份。
def export_owner_activity_to_legacy(gateway_root: Path | str, legacy_path: Path | str) -> int:
    from .user_space import kept_files

    target = Path(legacy_path).absolute()
    try:
        return _export_owner_activity(gateway_root, target)
    except (ActivityMergeConflict, *kept_files.OLDER_CONTENT_ERRORS) as reason:
        if not any(target.with_name(target.name + suffix).exists() for suffix in ("", *_SQLITE_SIDECARS)):
            raise
        held = f"{target.name}.held-{uuid.uuid4().hex[:12]}"
        for suffix in ("", *_SQLITE_SIDECARS):
            leaf = target.with_name(target.name + suffix)
            if os.path.lexists(leaf):
                os.replace(leaf, target.with_name(held + suffix))
        kept_files.hold_older(f"owner activity index kept as {held}", reason)
    return _export_owner_activity(gateway_root, target)


def _export_owner_activity(gateway_root: Path | str, legacy_path: Path) -> int:
    """旧版索引离线导回；先合并原目标仍有效的行，再发表同目录的独立、已关闭数据库。"""
    from .common.json_io import _sync_parent_directory
    from .common.nofollow_fs import publish_exclusive
    from .io.readonly_sqlite import _read_wal_generation, readonly_sqlite_connection
    from .user_space import kept_files

    gw_root = Path(os.path.realpath(gateway_root))
    target = legacy_path
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=f".{target.name}.export-", dir=target.parent)
    os.close(descriptor)
    stage = Path(name)
    try:
        existing = target.exists()
        with closing(sqlite3.connect(stage, timeout=_ORPHAN_JOURNAL_TIMEOUT_SECONDS)) as dst:
            dst.execute("PRAGMA synchronous=FULL")
            with dst:
                _create_activity_schema(dst, "owner_activity", "deadline_revisions", "owner_activity")
                for stmt in _ORPHAN_JOURNAL_SCHEMA:
                    dst.execute(stmt)
                if existing:
                    cold, original = _read_wal_generation(target)
                    if not cold:
                        raise ActivityMergeConflict({"legacy_has_sidecars": 1})
                    with readonly_sqlite_connection(target, blocking=False, require_private_directory=False,
                                                    stable_wal_snapshot=True, readonly_shm=True) as previous:
                        _merge_activity(previous, dst, _LEGACY_ACTIVITY, _LEGACY_ACTIVITY)
                with kept_files.read_connection(gw_root, scope="gateway") as src:
                    if src.in_transaction:
                        raise RuntimeError("owner activity export needs a gateway connection without an open transaction")
                    src.execute("BEGIN")
                    try:
                        count = _merge_activity(src, dst, _GATEWAY_ACTIVITY, _LEGACY_ACTIVITY)
                    finally:
                        src.rollback()
        # 新库从未开 WAL，关闭后主文件自足。此时只打开我们自己的、已关闭的临时库。
        with stage.open("rb") as saved:
            os.fsync(saved.fileno())
        if existing:
            if _read_wal_generation(target) != (True, original):
                raise ActivityMergeConflict({"legacy_changed": 1})
            os.replace(stage, target)
        else:
            sidecars = sum(Path(f"{target}{suffix}").exists() for suffix in _SQLITE_SIDECARS)
            if sidecars:
                raise ActivityMergeConflict({"legacy_sidecars_without_main": sidecars})
            publish_exclusive(stage, target)
        _sync_parent_directory(target)
        return count
    finally:
        stage.unlink(missing_ok=True)


def _frontier_rows(conn, table, index, predicate, stamp, ceiling, after, count, *, by_owner):
    """沿已有部分索引定位。相同时间可能覆盖整库，先精确续完同值段，再取更晚的时间段。"""
    tie = "provider,owner_kind,owner_id" if by_owner else "rowid"
    query = (f"SELECT provider,owner_kind,owner_id,{stamp},rowid FROM {table} "
             f"INDEXED BY {index} WHERE {predicate} AND {stamp}<=?")
    rows = []
    args = [ceiling]
    if after is not None:
        value, last = after
        marks = ",".join("?" for _ in last)
        rows = conn.execute(
            f"{query} AND {stamp}=? AND ({tie})>({marks}) ORDER BY {tie} LIMIT ?",
            (ceiling, value, *last, count),
        ).fetchall()
        if len(rows) == count:
            return rows
        query += f" AND {stamp}>?"
        args.append(value)
    rows.extend(conn.execute(f"{query} ORDER BY {stamp},{tie} LIMIT ?", (*args, count - len(rows))))
    return rows


def _take_priority_candidates(frontiers, candidates, limit):
    active = deque(frontier for frontier in frontiers if frontier)
    while len(candidates) < limit and active:
        frontier = active.popleft()
        candidates[frontier.popleft()] = None
        if frontier:
            active.append(frontier)
