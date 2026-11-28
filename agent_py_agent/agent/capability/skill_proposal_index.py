"""S1 遗留提案的可丢弃排序投影。原生 JSON 仍是详情、状态及确认的唯一权威。"""
from __future__ import annotations

import stat
from collections import OrderedDict
from pathlib import Path
from threading import Lock
from weakref import WeakValueDictionary, finalize

from ..common.cancellation import raise_if_cancelled
from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
from ..io.sqlite_pool import open_budgeted_sqlite, sqlite_capacity_limits
from ..settings.defaults import resident_owner_capacity
from ..user_space.directory_paging import directory_page

# 并发请求共享同一构建。常驻数复用 Gateway 已配置的 owner 槽位。
_INDEXES: OrderedDict[Path, ProposalIndex] = OrderedDict()
_ACTIVE: WeakValueDictionary[Path, ProposalIndex] = WeakValueDictionary()
_INDEX_LOCK = Lock()


class ProposalIndexUnavailable(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def directory_generation(directory: Path) -> tuple[int, int, int, int] | None:
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_INVALID_ROOT")
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns


class ProposalIndex:
    """排序键使用 SQLite 可溢写的私有临时库，关连接后自动删除。"""

    def __init__(self) -> None:
        self._db = None
        self._dispose = None
        self.generation = None
        self.cursor = {}
        self.complete = False
        self.invalid_generation = None
        self.lock = Lock()

    @staticmethod
    def _connect(directory: Path):
        # 空目标名是 SQLite 自管的临时库。普通 SQLite 容量准入仍覆盖可能分配的 FD。
        db = open_budgeted_sqlite(directory / ".proposal-projection", "", check_same_thread=False, timeout=0)
        try:
            db.executescript(f"""
                PRAGMA temp_store = FILE;
                PRAGMA auto_vacuum = INCREMENTAL;
                PRAGMA journal_size_limit = {SQLITE_JOURNAL_SIZE_LIMIT_BYTES};
                CREATE TABLE proposals (id TEXT PRIMARY KEY, status TEXT, stamp TEXT);
                CREATE INDEX order_all ON proposals(stamp DESC, id DESC);
                CREATE INDEX order_status ON proposals(status, stamp DESC, id DESC);
            """)
        except BaseException:
            db.close()
            raise
        return db

    def page(self, directory, *, read, scan_limit, status, before, inclusive, limit):
        raise_if_cancelled()
        start = directory_generation(directory)
        if start is None:
            return (), None
        if not self.lock.acquire(blocking=False):
            raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_BUSY")
        try:
            if self.generation != start or self.invalid_generation == start:
                self.invalid_generation = None
                self.generation = None
                # 换代直接释放旧树，避免在 HTTP 请求中逐行删除上一代。
                if self._dispose is not None:
                    self._dispose()
                    self._dispose = None
                self._db = self._connect(directory)
                self._dispose = finalize(self, self._db.close)
                self._dispose.atexit = False
                self.generation, self.cursor, self.complete = start, {}, False
            if not self.complete:
                try:
                    names, cursor, complete = directory_page(
                        directory, (), self.cursor, scan_limit, require_dir_fd=False,
                    )
                except (OSError, TypeError, ValueError) as exc:
                    self.invalid_generation = start
                    raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_SCAN_FAILED") from exc
                batch = []
                for name in names:
                    raise_if_cancelled()
                    if name.startswith(".") or not name.endswith(".json"):
                        continue
                    proposal = read(directory / name)
                    batch.append((proposal.proposal_id, proposal.status, proposal.created_at))
                if directory_generation(directory) != start:
                    raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_CHANGED")
                with self._db:
                    self._db.executemany("INSERT OR REPLACE INTO proposals VALUES (?, ?, ?)", batch)
                self.cursor, self.complete = cursor, complete
                if not complete:
                    raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_WARMING")
            clauses, params = [], []
            if status is not None:
                clauses.append("status = ?")
                params.append(status)
            if before is not None:
                comparator = "<=" if inclusive else "<"
                clauses.append(f"(stamp, id) {comparator} (?, ?)")
                params.extend(before)
            where = " WHERE " + " AND ".join(clauses) if clauses else ""
            rows = tuple(self._db.execute(
                "SELECT id, status, stamp FROM proposals" + where + " ORDER BY stamp DESC, id DESC LIMIT ?",
                (*params, limit),
            ))
        finally:
            self.lock.release()
        if self.invalid_generation == start or directory_generation(directory) != start:
            raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_CHANGED")
        return rows, start

    def invalidate(self, generation):
        self.invalid_generation = generation


def index_for(directory: Path) -> ProposalIndex:
    evicted = None
    with _INDEX_LOCK:
        index = _ACTIVE.get(directory)
        if index is None:
            index = ProposalIndex()
            _ACTIVE[directory] = index
        _INDEXES[directory] = index
        _INDEXES.move_to_end(directory)
        capacity = min(resident_owner_capacity(), sqlite_capacity_limits()["cache_per_process"])
        if len(_INDEXES) > capacity:
            evicted = _INDEXES.popitem(last=False)
    # 退出缓存锁后才归还连接容量和可能已分配的临时文件。
    del evicted
    return index
