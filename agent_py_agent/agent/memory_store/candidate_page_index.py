"""候选账本的持久排序投影。根与规范候选状态在同一份清单中原子发表。"""

from bisect import bisect_left
from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from heapq import merge
from itertools import islice
from typing import Generic, TypeVar

from ..common.cancellation import raise_if_cancelled
from ..common.nofollow_fs import (
    file_descriptor_change_ns,
    file_identity_snapshot,
    unlink_file_beneath,
)
from ..io.readonly_sqlite import (
    ProjectionPermissionRepairRequired,
    ProjectionReadUnavailableError,
    _projection_directory,
    _regular_file_stat,
    _regular_identity,
    _verify_sidefiles,
    _windows_sqlite_platform,
    readonly_sqlite_connection,
)
from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES, sqlite_error_details
from ..io.sqlite_scope import connect_projection_sqlite, ensure_private_sqlite_birth
from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred, runtime_db_generation_guard
from ..runtime_errors import RecoverableRuntimeError

_PageRow = TypeVar("_PageRow")


class CandidateIndexUnavailableError(RecoverableRuntimeError):
    """本次候选读取没有获得完整的一代索引。"""

    def __init__(self, code, message):
        super().__init__(message)
        self.error_code = code

    @classmethod
    def warming(cls):
        return cls("CANDIDATE_INDEX_WARMING", "候选排序索引正在准备，请稍后重试。")

    @classmethod
    def changed(cls):
        return cls("CANDIDATE_INDEX_CHANGED", "候选账本正在换代，请重试读取。")


@dataclass(frozen=True)
class CandidatePage(Generic[_PageRow]):
    rows: tuple[_PageRow, ...]
    next_cursor: tuple[str, str] | None
    total: int
    generation: str


def _key(row):
    return row.created_at or row.observed_at, row.candidate_id


# 排序叶按批保存标量键，避免为每条候选创建一份额外文件。
_PAGE_FANOUT_COUNT = 32


def _node(index, ref):
    entries = index._load(ref)["entries"]
    if entries["page/range"] != ref["maximum"]:
        raise ValueError("candidate page range reference disagrees with node")
    leaf = "page/keys" in entries
    values = entries["page/keys" if leaf else "page/children"]
    if not isinstance(values, list) or not 1 <= len(values) <= _PAGE_FANOUT_COUNT:
        raise ValueError("candidate page node fanout is invalid")
    if leaf:
        keys = [_validated_key(value) for value in values]
        if any(left >= right for left, right in zip(keys, keys[1:])):
            raise ValueError("candidate page leaf is not strictly ordered")
        first, last, count = keys[0], keys[-1], len(keys)
        values = keys
    else:
        if any(_upper(left) >= _lower(right) for left, right in zip(values, values[1:])):
            raise ValueError("candidate page child ranges overlap")
        first, last = _lower(values[0]), _upper(values[-1])
        count = sum(_size(child) for child in values)
    if (first, last, count) != (_lower(ref), _upper(ref), _size(ref)):
        raise ValueError("candidate page tree range or count is invalid")
    return leaf, values


def _validated_key(value):
    if not isinstance(value, list) or len(value) != 2 or any(type(part) is not str for part in value):
        raise ValueError("candidate page ordering key is invalid")
    return tuple(value)


def _size(ref):
    count = ref["maximum"]["page_count"]
    if type(count) is not int or count < 1:
        raise ValueError("candidate page reference count is invalid")
    return count


def _lower(ref):
    return _validated_key(ref["maximum"]["page_rank"][0])


def _upper(ref):
    return _validated_key(ref["maximum"]["page_rank"][1])


def _save(index, leaf, values):
    limits = [list(values[0]), list(values[-1])] if leaf else [list(_lower(values[0])), list(_upper(values[-1]))]
    return index._save({"entries": {
        ("page/keys" if leaf else "page/children"): values,
        "page/range": {"page_rank": limits, "page_count": len(values) if leaf else sum(map(_size, values))},
    }})


def _discard(index, ref):
    index.obsolete.add(ref["ref"]["ref"])


def _split(index, leaf, values):
    if len(values) <= _PAGE_FANOUT_COUNT:
        return [_save(index, leaf, values)] if values else []
    middle = len(values) // 2
    return [_save(index, leaf, values[:middle]), _save(index, leaf, values[middle:])]


def _consolidate(index, children, position):
    if len(children) <= 1:
        return
    start = min(position, len(children) - 2)
    left, right = children[start:start + 2]
    leaf, lower = _node(index, left)
    right_leaf, higher = _node(index, right)
    if leaf != right_leaf:
        raise ValueError("candidate page levels disagree")
    if len(lower) + len(higher) <= _PAGE_FANOUT_COUNT:
        _discard(index, left)
        _discard(index, right)
        children[start:start + 2] = [_save(index, leaf, lower + higher)]


def _rewrite(index, ref, key, *, remove):
    leaf, values = _node(index, ref)
    if leaf:
        position = bisect_left(values, key)
        exists = position < len(values) and values[position] == key
        if exists != remove:
            return [ref]
        if remove:
            del values[position]
        else:
            values.insert(position, key)
    else:
        position = min(bisect_left(values, key, key=_upper), len(values) - 1)
        affected = _rewrite(index, values[position], key, remove=remove)
        if affected == [values[position]]:
            return [ref]
        values[position:position + 1] = affected
        if remove:
            _consolidate(index, values, position)
    _discard(index, ref)
    return _split(index, leaf, values)


def _change(index, ref, key, *, remove=False):
    if ref is None:
        return None if remove else _save(index, True, [key])
    replacement = _rewrite(index, ref, key, remove=remove)
    if not replacement:
        return None
    if len(replacement) > 1:
        return _save(index, False, replacement)
    root = replacement[0]
    leaf, values = _node(index, root)
    if not leaf and len(values) == 1:
        _discard(index, root)
        return values[0]
    return root


def _descending(index, ref, before):
    if ref is None or before is not None and _lower(ref) >= before:
        return
    leaf, values = _node(index, ref)
    if leaf:
        end = len(values) if before is None else bisect_left(values, before)
        yield from reversed(values[:end])
    else:
        for child in reversed(values):
            yield from _descending(index, child, before)


def _pack(index, keys):
    leaf = True
    while len(keys) > _PAGE_FANOUT_COUNT:
        keys = [_save(index, leaf, keys[start:start + _PAGE_FANOUT_COUNT])
                for start in range(0, len(keys), _PAGE_FANOUT_COUNT)]
        leaf = False
    return _save(index, leaf, keys) if keys else None


def page_index_progress(rows):
    progress = rows.index.get(rows.root, "page/progress")
    if progress is None:
        return 0
    if type(progress) is not int or not 0 <= progress <= len(rows):
        raise ValueError("candidate page checkpoint is invalid")
    return progress


def prepare_index_window(rows, start, budget):
    """准备旧 v2 的排序标量，单飞调用方在候选权威锁之外执行。"""
    from .candidate_ledger import read_candidate_by_id

    prepared = {}
    for position in range(start, len(rows)):
        if budget.exhausted():
            break
        identifier = rows.index.get(rows.root, "pos/" + str(position))
        if not isinstance(identifier, str):
            raise ValueError("candidate indexed position is missing")
        entry = rows.index.get(rows.root, "row/" + identifier)
        if not entry or entry["position"] != position:
            raise ValueError("candidate indexed position and identity disagree")
        size = entry["record"]["byte_length"]
        if type(size) is not int or size < 1:
            raise ValueError("candidate indexed body size is invalid")
        if (budget.entries or budget.size) and size > budget.max_bytes - budget.size:
            break
        row = read_candidate_by_id(rows.index, rows.root, identifier)
        if row is None:
            raise ValueError("candidate indexed body is missing")
        # 仅保留排序标量。历史格式允许一条大正文，本片随后结束。
        prepared[position] = (row.status, _key(row))
        budget.charge(entries=1, size=size)
    rows.page_build_rows = prepared
    rows.page_build_end = start + len(prepared)


def plan_page_index(rows, root, changes):
    """写入方更新已覆盖行，兼容旧 v2 通过持久位置续点逐窗补齐。"""
    index = rows.index
    previous_progress = index.get(rows.root, "page/progress")
    progress = previous_progress or 0
    end = getattr(rows, "page_build_end", progress if progress < rows.manifest["count"] else len(rows))
    roots, additions = {}, {}
    for position, row, old in changes:
        if position >= end:
            continue
        key = _key(row)
        if old is not None and position < progress:
            if (old.status, _key(old)) == (row.status, key):
                continue
            if old.status not in roots:
                roots[old.status] = index.get(rows.root, "pageroot/" + old.status)
            roots[old.status] = _change(index, roots[old.status], _key(old), remove=True)
        additions.setdefault(row.status, []).append(key)
    for status, key in getattr(rows, "page_build_rows", {}).values():
        additions.setdefault(status, []).append(key)
    for status, keys in additions.items():
        current = roots.get(status) if status in roots else index.get(rows.root, "pageroot/" + status)
        if current is None:
            current = _pack(index, sorted(set(keys)))
        else:
            for key in keys:
                current = _change(index, current, key)
        roots[status] = current
    for status, ref in roots.items():
        root = index.put(root, "pageroot/" + status, ref)
    return index.put(root, "page/progress", end) if previous_progress != end else root


def _counts(index, root, total):
    from .candidates import CandidateStoreCorruptError
    counts = index.get(root, "counts") or {"statuses": {}, "types": {}}
    if (not isinstance(counts, dict) or set(counts) != {"statuses", "types"} or any(
        not isinstance(values, dict)
        or any(type(key) is not str or type(value) is not int or value < 0 for key, value in values.items())
        or sum(values.values()) != total for values in counts.values()
    )):
        raise CandidateStoreCorruptError("candidate counters are invalid")
    return counts


def read_page(index, header, *, statuses, limit, before, project=None):
    from .candidate_ledger import read_candidate_entry
    root, count = header["root"], header["count"]
    if count:
        progress = index.get(root, "page/progress")
        if progress is None or type(progress) is int and 0 <= progress < count:
            raise CandidateIndexUnavailableError.warming()
        if type(progress) is not int or progress != count:
            raise ValueError("candidate page checkpoint is invalid")
    counts = _counts(index, root, count)["statuses"]
    wanted = counts.keys() if statuses is None else counts.keys() & statuses
    refs = []
    for status in sorted(wanted):
        ref = index.get(root, "pageroot/" + status)
        if ref is None or _size(ref) != counts[status]:
            raise ValueError("candidate page root does not cover its status")
        refs.append(ref)
    keys = list(islice(merge(*(_descending(index, ref, before) for ref in refs), reverse=True), limit + 1))
    selected = keys[:limit]
    entries = index.get_many(root, ("row/" + identifier for _, identifier in selected), check_cancelled=raise_if_cancelled)
    rows = []
    for key in selected:
        raise_if_cancelled()
        identifier = key[1]
        row = read_candidate_entry(index, identifier, entries["row/" + identifier])
        if row is None or _key(row) != key or row.status not in wanted:
            raise ValueError("candidate sorted index and canonical body disagree")
        rows.append(row if project is None else project(row))
    return CandidatePage(tuple(rows), keys[limit - 1] if len(keys) > limit else None,
                         sum(counts[s] for s in wanted), root["ref"]["sha256"] if root else "empty")


# SQLite 原生页预算用于新索引建表和单批 B-tree 增长事前准入。
_SQLITE_PAGE_BYTES = 4096


def legacy_projection_path(path):
    return path.with_suffix(path.suffix + ".page.sqlite3")


@contextmanager
def _legacy_connection(path, *, write=False):
    path = path.absolute()
    if not write:
        try:
            with readonly_sqlite_connection(path, blocking=False) as conn:
                conn.execute("PRAGMA trusted_schema=OFF").close()
                yield conn
        except ProjectionReadUnavailableError as error:
            if error.reason == "projection_file_missing":
                raise FileNotFoundError from error
            if error.retryable:
                raise CandidateIndexUnavailableError.changed() from error
            raise
        return
    with _projection_directory(path, read_only=_windows_sqlite_platform()) as (parent_fd, verify), runtime_db_generation_guard(path):
        _verify_sidefiles(path)
        if _regular_identity(path, require_owner=True) is None:
            ensure_private_sqlite_birth(path, parent_fd=parent_fd)
        identity = _regular_identity(path, require_owner=True)

        def verify_database():
            verify()
            if identity is None or _regular_identity(path, require_owner=True) != identity:
                raise CandidateIndexUnavailableError.changed()
            _verify_sidefiles(path, transient_unlinked=True)

        verify_database()
        with closing(connect_projection_sqlite(path, timeout=0, budgeted=True)) as conn:
            verify_database()
            conn.execute("PRAGMA trusted_schema=OFF").close()
            conn.execute(f"PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}").close()
            yield conn
            verify_database()


def candidate_projection_stamp(path):
    try:
        info, changed = file_identity_snapshot(path)
    except FileNotFoundError:
        return None
    return _stamp(info, changed)


def _source_key(source):
    return sha256(":".join(map(str, source)).encode("ascii")).hexdigest()


def _stamp(info, changed):
    if changed is None:
        raise CandidateIndexUnavailableError.changed()
    return (info.st_mtime_ns, info.st_size, info.st_ino, info.st_dev, changed)


def _legacy_checkpoint(conn, generation):
    version, = conn.execute("PRAGMA user_version").fetchone()
    if version == 0:
        return None
    if version != 1:
        raise ValueError("candidate legacy projection has an unsupported schema version")
    return conn.execute(
        "SELECT offset, complete FROM watermark WHERE generation=?", (generation,),
    ).fetchone()


def _legacy_make_schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS watermark (
            generation TEXT PRIMARY KEY, offset INTEGER NOT NULL, complete INTEGER NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS rows (
            generation TEXT, candidate_id TEXT, created TEXT NOT NULL,
            status TEXT NOT NULL, kind TEXT NOT NULL, offset INTEGER NOT NULL, size INTEGER NOT NULL,
            PRIMARY KEY (generation, candidate_id)
        ) WITHOUT ROWID
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS candidate_page ON rows(generation,status,created,candidate_id)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS counter (
            generation TEXT, dimension TEXT, label TEXT, total INTEGER NOT NULL,
            PRIMARY KEY (generation, dimension, label)
        ) WITHOUT ROWID
    """)


def _legacy_records(path, source, offset, budget):
    import os

    from ..common.nofollow_fs import open_readonly_file_beneath
    from .candidates import _parse_candidate_line

    fd = open_readonly_file_beneath(path.parent, (path.name,))
    records = []
    with os.fdopen(fd, "rb") as stream:
        if _fdstamp(fd) != source:
            raise CandidateIndexUnavailableError.changed()
        stream.seek(offset)
        while not budget.exhausted():
            start = stream.tell()
            remaining = budget.max_bytes - budget.size
            raw = stream.readline(remaining)
            if not raw:
                break
            if len(raw) == remaining and not raw.endswith(b"\n") and stream.tell() < source[1]:
                if budget.entries or budget.size:
                    # 记入已经读取的前缀，游标保留在下一整行的起点。
                    budget.charge(size=len(raw))
                    stream.seek(start)
                    break
                # 旧格式允许单条合法大记录；核完这一整条后本片结束。
                raw += stream.readline()
            budget.charge(entries=1, size=len(raw))
            if raw.strip():
                row = _parse_candidate_line(raw.decode(), preserve_raw=False)
                records.append((row.candidate_id, _key(row)[0], row.status, row.candidate_type, start, len(raw)))
        end = stream.tell()
        if _fdstamp(fd) != source:
            raise CandidateIndexUnavailableError.changed()
    return records, end


def _fdstamp(fd):
    import os

    info = os.fstat(fd)
    return _stamp(info, file_descriptor_change_ns(fd, info))


def _old_legacy_generation(conn, generation):
    return conn.execute(
        "SELECT generation FROM watermark WHERE generation != ? LIMIT 1", (generation,),
    ).fetchone()


def _retire_legacy_projection_rows(conn, generation, budget):
    stale = _old_legacy_generation(conn, generation)
    if stale is None or budget.exhausted():
        return False
    old = stale[0]
    deleted = conn.execute("""
        DELETE FROM rows WHERE (generation, candidate_id) IN
          (SELECT generation, candidate_id FROM rows WHERE generation=? LIMIT ?)
    """, (old, budget.max_entries - budget.entries))
    budget.charge(entries=deleted.rowcount)
    if conn.execute("SELECT 1 FROM rows WHERE generation=? LIMIT 1", (old,)).fetchone() is None:
        conn.execute("DELETE FROM counter WHERE generation=?", (old,))
        conn.execute("DELETE FROM watermark WHERE generation=?", (old,))
        return True
    return deleted.rowcount > 0


def advance_legacy_index(path, source, *, budget, commit_projection):
    import sqlite3
    from collections import Counter

    from ..user_space.owner_quota import OwnerQuotaChange
    from .candidates import CandidateIndexAdvance, CandidateStoreCorruptError

    database = legacy_projection_path(path)
    generation = _source_key(source)
    try:
        with _legacy_connection(database) as conn:
            saved = _legacy_checkpoint(conn, generation)
            if saved and saved[1] and not _old_legacy_generation(conn, generation):
                return CandidateIndexAdvance.READY
    except FileNotFoundError:
        saved = None
    except ProjectionReadUnavailableError as error:
        if error.reason != ProjectionPermissionRepairRequired.reason:
            raise
        # 只修复已打开且核实归属的目录，保留既有进度；只读请求不会进入这里。
        import os

        with _projection_directory(database.absolute(), read_only=True, require_private_directory=False) as (fd, verify):
            def repair_directory():
                verify()
                os.fchmod(fd, 0o700)
                verify()

            commit_projection(source, [], repair_directory)
        return CandidateIndexAdvance.STALLED

    if saved and saved[1]:
        # 大账整片消耗完读预算时，沿同一维护入口继续有界回收上一代索引。
        result = CandidateIndexAdvance.STALLED

        def cleanup():
            nonlocal result
            with _legacy_connection(database, write=True) as conn, conn:
                advanced = _retire_legacy_projection_rows(conn, generation, budget)
                retired = not _old_legacy_generation(conn, generation)
            if retired:
                result = CandidateIndexAdvance.READY
            elif advanced:
                result = CandidateIndexAdvance.ADVANCED

        commit_projection(source, [], cleanup)
        return result
    offset = 0 if saved is None else saved[0]
    rows, end = _legacy_records(path, source, offset, budget)
    if end == offset and end != source[1]:
        return CandidateIndexAdvance.STALLED
    counts = Counter((dimension, value) for row in rows for dimension, value in
                     (("statuses", row[2]), ("types", row[3])))
    # 起始建表和各主/副索引可能分裂；准入按计划行个数给 B-tree 分裂余量。
    info = _regular_file_stat(database, require_owner=True)
    size = 0 if info is None else info.st_size
    changes = [OwnerQuotaChange(database, size + (8 + 4 * len(rows)) * _SQLITE_PAGE_BYTES)]

    result = CandidateIndexAdvance.STALLED

    def commit():
        nonlocal result
        with _legacy_connection(database, write=True) as conn:
            if _legacy_checkpoint(conn, generation) != saved:
                raise CandidateIndexUnavailableError.changed()
            if conn.execute("PRAGMA user_version").fetchone()[0] == 0:
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute("PRAGMA user_version").fetchone()[0] == 0:
                    _legacy_make_schema(conn)
                    conn.execute("PRAGMA user_version=1")
                retired_rows = _retire_legacy_projection_rows(conn, generation, budget)
                conn.executemany("INSERT INTO rows VALUES (?,?,?,?,?,?,?)",
                                 ((generation, *record) for record in rows))
                conn.executemany("""
                    INSERT INTO counter VALUES (?,?,?,?)
                    ON CONFLICT (generation, dimension, label) DO UPDATE SET total=total+excluded.total
                """, ((generation, dimension, label, count) for (dimension, label), count in counts.items()))
                conn.execute("INSERT OR REPLACE INTO watermark VALUES (?,?,?)",
                             (generation, end, int(end == source[1])))
                ready = end == source[1] and not _old_legacy_generation(conn, generation)
        # SQLite 已提交当前代续点或旧代回收结果，才算本片推进。
        if ready:
            result = CandidateIndexAdvance.READY
        elif end > offset or retired_rows:
            result = CandidateIndexAdvance.ADVANCED

    try:
        commit_projection(source, changes, commit)
    except sqlite3.IntegrityError as error:
        raise CandidateStoreCorruptError("candidate legacy ledger contains a duplicate identity") from error
    return result


def _legacy_counts(conn, generation):
    if not (saved := _legacy_checkpoint(conn, generation)) or not saved[1]:
        raise CandidateIndexUnavailableError.warming()
    counts = {"statuses": {}, "types": {}}
    for dimension, label, total in conn.execute(
        "SELECT dimension,label,total FROM counter WHERE generation=?", (generation,),
    ):
        counts[dimension][label] = total
    return counts


def _legacy_status_keys(conn, generation, status, before, limit):
    sql = "SELECT created,candidate_id,offset,size,status FROM rows WHERE generation=? AND status=?"
    params = (generation, status)
    if before is not None:
        sql += " AND (created,candidate_id) < (?,?)"
        params += before
    return conn.execute(sql + " ORDER BY created DESC,candidate_id DESC LIMIT ?", (*params, limit))


def _legacy_read_bodies(path, source, records, *, project=None):
    import os

    from ..common.nofollow_fs import open_readonly_file_beneath
    from .candidates import _parse_candidate_line

    if not records:
        return ()
    result = []
    fd = open_readonly_file_beneath(path.parent, (path.name,))
    with os.fdopen(fd, "rb") as stream:
        if _fdstamp(fd) != source:
            raise CandidateIndexUnavailableError.changed()
        for created, identifier, offset, size, status in records:
            raise_if_cancelled()
            if type(offset) is not int or type(size) is not int or not 0 <= offset <= source[1] - size or size <= 0:
                raise ValueError("candidate legacy index body reference is invalid")
            stream.seek(offset)
            row = _parse_candidate_line(stream.read(size).decode(), preserve_raw=False)
            if _key(row) != (created, identifier) or row.status != status:
                raise ValueError("candidate legacy index and canonical body disagree")
            result.append(row if project is None else project(row))
        if _fdstamp(fd) != source:
            raise CandidateIndexUnavailableError.changed()
    return tuple(result)


def read_legacy(path, source, *, statuses=None, limit=None, before=None, candidate_id=None, project=None):
    import sqlite3

    generation = _source_key(source)
    if source[1] == 0:
        if candidate_id is not None:
            return None
        return {"statuses": {}, "types": {}} if limit is None else CandidatePage((), None, 0, generation)
    try:
        with _legacy_connection(legacy_projection_path(path)) as conn:
            counts = _legacy_counts(conn, generation)
            if candidate_id is not None:
                selected = conn.execute(
                    "SELECT created,candidate_id,offset,size,status FROM rows WHERE generation=? AND candidate_id=?",
                    (generation, candidate_id),
                ).fetchall()
            elif limit is None:
                return counts
            else:
                status_counts = counts["statuses"]
                wanted = status_counts.keys() if statuses is None else status_counts.keys() & statuses
                cursors = [_legacy_status_keys(conn, generation, status, before, limit + 1) for status in wanted]
                selected = list(islice(merge(*cursors, reverse=True), limit + 1))
    except FileNotFoundError as error:
        raise CandidateIndexUnavailableError.warming() from error
    except ProjectionReadUnavailableError as error:
        if error.reason == ProjectionPermissionRepairRequired.reason:
            raise CandidateIndexUnavailableError(
                "CANDIDATE_INDEX_WARMING", "候选索引目录权限需要属主维护收紧，稍后重试。"
            ) from error
        raise
    except sqlite3.OperationalError as error:
        if sqlite_error_details(error).get("category") in {"busy", "locked"}:
            raise CandidateIndexUnavailableError.changed() from error
        raise ValueError("candidate legacy projection query failed") from error
    rows = _legacy_read_bodies(path, source, selected if limit is None else selected[:limit], project=project)
    if candidate_id is not None:
        return rows[0] if rows else None
    return CandidatePage(rows, selected[limit - 1][:2] if len(selected) > limit else None,
                         sum(status_counts[status] for status in wanted), generation)


def _legacy_index_leaves(path):
    database = legacy_projection_path(path).absolute()
    return (database, *(database.with_name(database.name + suffix) for suffix in ("-journal", "-wal", "-shm")))


def legacy_index_leaves_present(path):
    return any(_regular_file_stat(leaf, require_owner=True) is not None for leaf in _legacy_index_leaves(path))


def retire_legacy_index(path, *, admission, publish):
    """规范 v2 已发表且仍持原候选锁时，等遗留索引的跨进程共享门排空再清理。"""
    from ..user_space.owner_quota import OwnerQuotaChange

    if not legacy_index_leaves_present(path):
        return True
    files = _legacy_index_leaves(path)
    database = files[0]
    admission.check([OwnerQuotaChange(leaf, None) for leaf in files])

    def commit():
        with _projection_directory(database, read_only=_windows_sqlite_platform()) as (_, verify), runtime_db_generation_guard(
            database, exclusive=True, create_intent=False,
        ):
            verify()
            _verify_sidefiles(database)
            _regular_identity(database, require_owner=True)
            for leaf in reversed(files):
                try:
                    unlink_file_beneath(database.parent, (leaf.name,))
                except FileNotFoundError:
                    pass

    try:
        publish(commit)
    except RuntimeDatabaseDeferred as error:
        if error.retryable:
            return False
        raise
    return True
