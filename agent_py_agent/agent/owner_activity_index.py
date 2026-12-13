"""Cell 级可重建活动索引；NULL 是未知/无期限，投影不授予执行或休眠权。"""
from __future__ import annotations

import math
import os
import sqlite3
import threading
import time
from collections import deque
from contextlib import closing
from pathlib import Path

from .storage_backend import ensure_sqlite_wal

_DEADLINES = {"runtime_wake": "next_wake_at", "scheduler_due": "next_job_due_at", "maintenance": "next_maintenance_at"}
_UNKNOWN_FACTS = "(hard_facts IS NULL OR soft_facts IS NULL OR facts_checked_at IS NULL)"
_KNOWN_FACTS = "(hard_facts IS NOT NULL AND soft_facts IS NOT NULL AND facts_checked_at IS NOT NULL)"
_DEADLINE_READY_FACTS = f"({_KNOWN_FACTS} OR facts_checked_at IS NULL)"
_LAST_FACT_ATTEMPT = "COALESCE(facts_checked_at,0)"
_REVISION_LOCK = threading.Lock()
_REVISION = time.time_ns()


def next_hint_revision() -> int:
    """在提交后的通知叶分配一次修订，不用墙钟倒退或旧行时间当版本。"""
    global _REVISION
    with _REVISION_LOCK:
        _REVISION += 1
        return _REVISION


# 跨进程未结标记：每个 owner 一行，seq 取单行计数器（只增不减，删行不会让新标记落在读者游标之后）。
# 写者在提交后覆盖本 owner 的 seq；网关按 seq 游标翻页，证实空闲后按所见 seq CAS 删行。c5 不读这两张表。
_ORPHAN_JOURNAL_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS orphan_journal_meta (id INTEGER PRIMARY KEY CHECK (id = 1), seq INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS orphan_changes (owner_ref TEXT PRIMARY KEY, seq INTEGER NOT NULL)",
    "CREATE INDEX IF NOT EXISTS orphan_changes_seq ON orphan_changes(seq)",
)
# 提交路径只做尽力标记：忙等上限内写不进，进程内提示和冷兜底仍在。
_ORPHAN_JOURNAL_TIMEOUT_SECONDS = 1.0
# 网关每拍至多读取的持久未结标记行数（一页）；更多变化留到下一拍续读。
ORPHAN_JOURNAL_PAGE = 256


def orphan_owner_ref(home):
    """owner home（含符号链接别名）→ (agent home 根, 规范 owner 编号)；不是规范 owner home 返回 None。"""
    try:
        path = Path(os.path.realpath(home))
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


def _note_orphan_journal(root, ref) -> bool:
    path = orphan_journal_path(root)
    for install in (False, True):
        try:
            with closing(_open_orphan_journal(path, install=install)) as conn, conn:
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

    def __init__(self, root):
        self.path = orphan_journal_path(root)
        self._conn = None
        self._identity = None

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
        try:
            row = self._connection().execute("SELECT seq FROM orphan_journal_meta WHERE id=1").fetchone()
        except sqlite3.Error:
            self.close()
            raise
        return int(row[0]) if row else 0

    def read(self, after: int):
        try:
            return self._connection().execute(
                "SELECT owner_ref, seq FROM orphan_changes WHERE seq>? ORDER BY seq LIMIT ?",
                (after, ORPHAN_JOURNAL_PAGE)).fetchall()
        except sqlite3.Error:
            self.close()
            raise

    def clear(self, ref: str, seq: int) -> None:
        """只删读者见过的那一版；写者其后覆盖的更新 seq 保留。"""
        conn = self._connection()
        try:
            with conn:
                conn.execute("DELETE FROM orphan_changes WHERE owner_ref=? AND seq<=?", (ref, seq))
        except sqlite3.Error:
            self.close()
            raise

    def close(self):
        conn, self._conn, self._identity = self._conn, None, None
        if conn is not None:
            conn.close()


class OrphanChanges:
    """按提交顺序只记 (根, owner 编号)；读者各持游标。持久日志先写，跨进程与重启都能看到。"""

    capacity = 16_384

    def __init__(self):
        self._sequence = 0
        self._ring: list[tuple[Path, str]] = []

    def note(self, home):
        if not home:
            return
        located = orphan_owner_ref(home)
        if located is None:
            return
        _note_orphan_journal(*located)
        # 旧修订锁只保护内存槽位。路径解析和存储操作全部在锁外。
        with _REVISION_LOCK:
            if len(self._ring) < self.capacity:
                self._ring.append(located)
            else:
                self._ring[self._sequence % self.capacity] = located
            self._sequence += 1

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


class OwnerActivityIndex:
    """持久化期限和事实，供发现路径筛选候选。"""

    def __init__(self, path):
        global _REVISION
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn, conn:
            ensure_sqlite_wal(conn)
            conn.execute("""CREATE TABLE IF NOT EXISTS owner_activity (
                provider TEXT NOT NULL, owner_kind TEXT NOT NULL, owner_id TEXT NOT NULL,
                next_wake_at REAL, next_job_due_at REAL, next_maintenance_at REAL,
                hard_facts INTEGER, soft_facts INTEGER,
                facts_revision INTEGER NOT NULL DEFAULT 0, facts_checked_at REAL,
                last_activity_at REAL, PRIMARY KEY(provider, owner_kind, owner_id))""")
            # 各kind独立CAS；不能让较新的job通知吞掉较旧但尚未发表的runtime通知。
            conn.execute("""CREATE TABLE IF NOT EXISTS deadline_revisions (
                provider TEXT NOT NULL, owner_kind TEXT NOT NULL, owner_id TEXT NOT NULL,
                kind TEXT NOT NULL, revision INTEGER NOT NULL,
                PRIMARY KEY(provider, owner_kind, owner_id, kind))""")
            conn.execute("CREATE INDEX IF NOT EXISTS owner_activity_checked ON owner_activity(facts_checked_at)")
            conn.execute("""CREATE INDEX IF NOT EXISTS owner_activity_unknown
                ON owner_activity(provider,owner_kind,owner_id)
                WHERE hard_facts IS NULL OR soft_facts IS NULL OR facts_checked_at IS NULL""")
            for column in _DEADLINES.values():
                conn.execute(f"CREATE INDEX IF NOT EXISTS owner_activity_{column} ON owner_activity({column})")
            conn.execute(f"""CREATE INDEX IF NOT EXISTS owner_activity_unknown_attempt
                ON owner_activity({_LAST_FACT_ATTEMPT},provider,owner_kind,owner_id) WHERE {_UNKNOWN_FACTS}""")
            conn.execute(f"""CREATE INDEX IF NOT EXISTS owner_activity_known_checked
                ON owner_activity(facts_checked_at) WHERE {_KNOWN_FACTS}""")
            for column in _DEADLINES.values():
                conn.execute(f"""CREATE INDEX IF NOT EXISTS owner_activity_ready_{column}
                    ON owner_activity({column}) WHERE {_DEADLINE_READY_FACTS} AND {column} IS NOT NULL""")
            persisted = conn.execute("SELECT MAX(revision) FROM (SELECT MAX(facts_revision) AS revision FROM owner_activity "
                "UNION ALL SELECT MAX(revision) FROM deadline_revisions)").fetchone()[0]
        # 重启恰遇墙钟回退时，也不能用较低的进程序号覆盖已持久化修订。
        with _REVISION_LOCK:
            _REVISION = max(_REVISION, int(persisted or 0))

    def _connect(self, *, timeout=None):
        from .io.sqlite_pool import close_sqlite_on_error, open_budgeted_sqlite
        options = {} if timeout is None else {"timeout": timeout}
        with close_sqlite_on_error(open_budgeted_sqlite(self.path, **options)) as conn:
            conn.row_factory = sqlite3.Row
            return conn

    def note_deadline(self, owner, kind, due_wall: float | None, *, revision: int,
                      timeout=None, is_current=None, clear_existing=False):
        column = _DEADLINES[kind]
        if due_wall is not None and not math.isfinite(due_wall):
            raise ValueError("deadline must be finite or None")
        key = owner_key(owner)
        with closing(self._connect() if timeout is None else self._connect(timeout=timeout)) as conn, conn:
            if is_current is not None:
                # 先占 SQLite 写事务，再检查内存代次。忘记 owner 先撤销代次，再删投影。
                conn.execute("BEGIN IMMEDIATE")
                if not is_current():
                    return
            if clear_existing and conn.execute(
                f"SELECT 1 FROM owner_activity WHERE provider=? AND owner_kind=? AND owner_id=? AND {column} IS NOT NULL",
                key,
            ).fetchone() is None:
                return
            changed = conn.execute("""INSERT INTO deadline_revisions VALUES(?,?,?,?,?)
                ON CONFLICT(provider,owner_kind,owner_id,kind) DO UPDATE SET revision=excluded.revision
                WHERE excluded.revision > deadline_revisions.revision""", (*key, kind, revision)).rowcount
            if changed:
                conn.execute(f"""INSERT INTO owner_activity(provider,owner_kind,owner_id,{column}) VALUES(?,?,?,?)
                    ON CONFLICT(provider,owner_kind,owner_id) DO UPDATE SET {column}=excluded.{column}""", (*key, due_wall))

    def note_facts(self, owner, hard: bool | None, soft: bool | None, *, revision: int):
        with closing(self._connect()) as conn, conn:
            conn.execute("""INSERT INTO owner_activity(provider,owner_kind,owner_id,hard_facts,soft_facts,facts_revision,facts_checked_at)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(provider,owner_kind,owner_id) DO UPDATE SET
                hard_facts=excluded.hard_facts,soft_facts=excluded.soft_facts,
                facts_revision=excluded.facts_revision,facts_checked_at=excluded.facts_checked_at
                WHERE excluded.facts_revision > owner_activity.facts_revision""",
                (*owner_key(owner), hard, soft, revision, time.time()))

    def note_activity(self, owner, at):
        with closing(self._connect()) as conn, conn:
            conn.execute("""INSERT INTO owner_activity(provider,owner_kind,owner_id,last_activity_at) VALUES(?,?,?,?)
                ON CONFLICT(provider,owner_kind,owner_id) DO UPDATE SET
                last_activity_at=MAX(COALESCE(last_activity_at,excluded.last_activity_at),excluded.last_activity_at)""",
                (*owner_key(owner), at))

    def row(self, owner):
        key = owner_key(owner)
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM owner_activity WHERE provider=? AND owner_kind=? AND owner_id=?", key).fetchone()
            if row is None:
                return None
            revisions = conn.execute("SELECT kind,revision FROM deadline_revisions WHERE provider=? AND owner_kind=? AND owner_id=?", key).fetchall()
        return {**dict(row), "deadline_revisions": {row["kind"]: row["revision"] for row in revisions}}

    def priority_owners(self, *, now, facts_before, limit):
        """到期项保留席位，读失败的 owner 到复核时刻后按最早尝试顺序重试。"""
        limit = max(1, int(limit))
        with closing(self._connect()) as conn:
            unknown = deque(map(tuple, conn.execute(
                f"SELECT provider,owner_kind,owner_id FROM owner_activity "
                f"WHERE {_UNKNOWN_FACTS} AND {_LAST_FACT_ATTEMPT}<=MAX(0,?) "
                f"ORDER BY {_LAST_FACT_ATTEMPT},provider,owner_kind,owner_id LIMIT ?",
                (facts_before, limit),
            )))
            stale = deque(map(tuple, conn.execute(
                "SELECT provider,owner_kind,owner_id FROM owner_activity INDEXED BY owner_activity_known_checked "
                f"WHERE {_KNOWN_FACTS} AND facts_checked_at<=? ORDER BY facts_checked_at LIMIT ?",
                (facts_before, limit),
            )))
            deadlines = [
                deque(map(tuple, conn.execute(
                    f"SELECT provider,owner_kind,owner_id FROM owner_activity INDEXED BY owner_activity_ready_{column} "
                    f"WHERE {_DEADLINE_READY_FACTS} AND {column}<=? ORDER BY {column} LIMIT ?",
                    (now, limit),
                )))
                for column in _DEADLINES.values()
            ]

        candidates = {}
        _take_priority_candidates(deadlines, candidates, (limit + 1) // 2)
        _take_priority_candidates([unknown, stale], candidates, limit)
        _take_priority_candidates(deadlines, candidates, limit)
        return list(candidates)

    def forget_owner(self, owner):
        """只清失效投影，不删除任何owner权威文件。"""
        key = owner_key(owner)
        with closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM owner_activity WHERE provider=? AND owner_kind=? AND owner_id=?", key)
            conn.execute("DELETE FROM deadline_revisions WHERE provider=? AND owner_kind=? AND owner_id=?", key)

    def rebuild(self, owner_iter):
        """按调用方给的有界页补投影，允许重启续页；不清除并发通知刚发表的期限。"""
        for item in owner_iter:
            owner, data = item if len(item) == 2 and isinstance(item[1], dict) else (item, {})
            revision = data.get("facts_revision", next_hint_revision())
            if data:
                self.note_facts(owner, data.get("hard_facts"), data.get("soft_facts"), revision=revision)
                for kind, column in _DEADLINES.items():
                    if column in data:
                        self.note_deadline(owner, kind, data[column], revision=revision)
                if data.get("last_activity_at") is not None:
                    self.note_activity(owner, data["last_activity_at"])
            else:
                with closing(self._connect()) as conn, conn:
                    conn.execute("INSERT OR IGNORE INTO owner_activity(provider,owner_kind,owner_id) VALUES(?,?,?)", owner_key(owner))


def _take_priority_candidates(frontiers, candidates, limit):
    active = deque(frontier for frontier in frontiers if frontier)
    while len(candidates) < limit and active:
        frontier = active.popleft()
        candidates[frontier.popleft()] = None
        if frontier:
            active.append(frontier)
