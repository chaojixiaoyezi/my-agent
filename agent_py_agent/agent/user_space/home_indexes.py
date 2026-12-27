
# LLM: Global index files are disposable lookup projections over canonical owner
# homes. Runtime writes are change-only and rebuild replaces them with compact
# snapshots; no caller may treat duplicate JSONL history as machine authority.
# 共享整体替换先核原模式拒门；owner受控追加与纯读取不受该门扩大，仍各守原调用权限。
# 模块用途: 维护跨用户任务和子代理的轻量索引，避免相同状态反复追加导致磁盘与内存膨胀。

from __future__ import annotations

import json
import os
import sqlite3
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..common.bounded_byte_cache import ShardedByteBudgetCache
from ..common.bounded_read import read_at_most
from ..common.cache_freshness import cache_stat_signature
from ..common.capacity_profile import derived_cache_budget_bytes
from ..common.json_io import (
    append_private_jsonl_records_unlocked,
    locked_json_path,
    read_jsonl_objects_report,
    terminal_json_path,
    write_private_text_file_atomic_unlocked,
)
from ..common.nofollow_fs import (
    ensure_private_dir,
    open_directory_beneath,
    open_private_regular,
)
from .home_layout import MyAgentHomePaths, home_paths
from .owner_resolver import OwnerHomeResult

# 实体指纹和文件代次各自有界；缓存逐出只会多写一条投影，不影响原件。
_INDEX_WRITE_CACHE_CAPACITY_COUNT = 50_000
# 索引写入去重指纹缓存的分片数量（2 的幂，用于降低多核锁竞争）。
_INDEX_WRITE_CACHE_SHARDS_COUNT = 16
# 索引写入去重指纹缓存占进程受限缓存总预算的百分比。
_INDEX_WRITE_CACHE_BUDGET_PERCENT = 15
# 索引写入去重指纹缓存的字节预算下限（12 MiB）。
_INDEX_WRITE_CACHE_MIN_BYTES = 12 * 1024 * 1024
# 索引写入去重指纹缓存的字节预算上限（192 MiB）。
_INDEX_WRITE_CACHE_MAX_BYTES = 192 * 1024 * 1024
# 索引写入去重指纹单条缓存项的固定开销估算（字节）。
_INDEX_WRITE_CACHE_ENTRY_OVERHEAD_BYTES = 128
# 索引文件代次缓存的分片数量（2 的幂）。
_INDEX_WRITE_FILES_SHARDS_COUNT = 8
# 索引文件代次缓存占进程受限缓存总预算的百分比。
_INDEX_WRITE_FILES_BUDGET_PERCENT = 5
# 索引文件代次缓存的字节预算下限（4 MiB）。
_INDEX_WRITE_FILES_MIN_BYTES = 4 * 1024 * 1024
# 索引文件代次缓存的字节预算上限（64 MiB）。
_INDEX_WRITE_FILES_MAX_BYTES = 64 * 1024 * 1024
# 索引文件代次单条缓存项的固定开销估算（字节）。
_INDEX_WRITE_FILES_ENTRY_OVERHEAD_BYTES = 128
# 紧凑字符串缓存键中路径与实体主键字段之间的分隔符。
_INDEX_CACHE_KEY_SEP = "\x1f"
_INDEX_WRITE_CACHE = ShardedByteBudgetCache(
    "owner_index_writes",
    shard_count=_INDEX_WRITE_CACHE_SHARDS_COUNT,
    max_entries=lambda: _INDEX_WRITE_CACHE_CAPACITY_COUNT,
    max_bytes=lambda: derived_cache_budget_bytes(
        _INDEX_WRITE_CACHE_BUDGET_PERCENT / 100.0,
        floor_bytes=_INDEX_WRITE_CACHE_MIN_BYTES,
        ceiling_bytes=_INDEX_WRITE_CACHE_MAX_BYTES,
    ),
)
_INDEX_WRITE_FILES = ShardedByteBudgetCache(
    "owner_index_files",
    shard_count=_INDEX_WRITE_FILES_SHARDS_COUNT,
    max_entries=lambda: _INDEX_WRITE_CACHE_CAPACITY_COUNT,
    max_bytes=lambda: derived_cache_budget_bytes(
        _INDEX_WRITE_FILES_BUDGET_PERCENT / 100.0,
        floor_bytes=_INDEX_WRITE_FILES_MIN_BYTES,
        ceiling_bytes=_INDEX_WRITE_FILES_MAX_BYTES,
    ),
)


@dataclass(frozen=True)
class TaskIndexRef:
    owner_id: str
    task_id: str
    task_path: str | Path
    status: str
    title: str = ""


@dataclass(frozen=True)
class RunIndexRef:
    owner_id: str
    run_id: str
    task_id: str
    run_path: str | Path
    status: str


@dataclass(frozen=True)
class AgentIndexRef:
    owner_id: str
    agent_id: str
    task_id: str
    run_path: str | Path
    status: str


@dataclass(frozen=True)
class _IndexSpec:
    kind: str
    path: Path
    path_field: str
    key_fields: tuple[str, ...]


# LLM: 四份索引各自的**权威键定义**。写入侧（register_*_ref）与维护侧的按 key 压缩
#   （home_index_compact.key_fields_for）都从这里取，避免同一概念在多处各抄一份表——
#   抄两份的后果是 spec 改了以后压缩会把不同实体的行当成同一个 key 合并掉。
#   键用文件名索引，因为压缩只拿到路径；文件名与 home_layout 的字段一一对应。
# 函数用途: 按索引文件名取该文件记录的唯一键字段。
INDEX_KEY_FIELDS_BY_FILE: dict[str, tuple[str, ...]] = {
    "owners.jsonl": ("owner_id",),
    "active_tasks.jsonl": ("owner_id", "task_id"),
    "active_runs.jsonl": ("owner_id", "run_id"),
    "active_agents.jsonl": ("owner_id", "agent_id"),
}


def key_fields_for_index_file(path: str | Path) -> tuple[str, ...]:
    """按索引文件名返回权威键定义；未知文件名退化成 owners 的键（最保守的单一键）。"""
    return INDEX_KEY_FIELDS_BY_FILE.get(Path(path).name, ("owner_id",))


@dataclass(frozen=True)
class IndexRefsReport:
    records: list[dict[str, Any]]
    load_errors: list[dict[str, object]]


@dataclass(frozen=True)
class TaskRefLookupScope:
    """定位缓存只属于可信 owner 根；里面没有任务业务状态。"""

    owner_root: Path
    owner_id: str
    source: Path
    projection: Path


def task_ref_lookup_scope(owner_home: object) -> TaskRefLookupScope:
    if isinstance(owner_home, MyAgentHomePaths):
        owner_root = owner_home.owner_home_dir
        base = owner_home.root
        owner_id = owner_home.owner_id or "local/main"
        source = owner_home.global_index_active_tasks_jsonl
    elif isinstance(owner_home, OwnerHomeResult):
        owner_root, owner_id = owner_home.home_dir, owner_home.owner_id
        base = owner_home.root
        source = home_paths(owner_home.root).global_index_active_tasks_jsonl
    else:
        owner_root = Path(owner_home).expanduser().absolute()
        # 只按宿主既有 owner 布局解释可信路径，不用索引正文构造 owner 根。
        if owner_root.parent.name == "local" and owner_root.parent.parent.name == "owners":
            base = owner_root.parents[2]
            owner_id = "local/" + owner_root.name
        elif (
            len(owner_root.parents) >= 5
            and owner_root.parent.name in {"users", "groups"}
            and owner_root.parents[2].name == "providers"
            and owner_root.parents[3].name == "owners"
        ):
            base = owner_root.parents[4]
            owner_id = owner_root.relative_to(base / "owners").as_posix()
        else:
            # 老版单 owner 布局；根本身就是调用方已绑定的 local/main 空间。
            base, owner_id = owner_root, "local/main"
        source = home_paths(base).global_index_active_tasks_jsonl
    raw_root = Path(owner_root).expanduser().absolute()
    if raw_root.is_symlink() or ".." in raw_root.parts:
        raise OSError("owner root cannot be rebound through a symlink")
    relative = raw_root.relative_to(Path(base).expanduser().absolute())
    anchor = Path(base).resolve(strict=True)
    descriptor = open_directory_beneath(anchor, relative.parts)
    os.close(descriptor)
    root = anchor.joinpath(*relative.parts)
    return TaskRefLookupScope(root, owner_id, source, root / "cache" / "task_locator.sqlite3")


def task_ref_meta(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM locator_meta WHERE key=?", (key,)).fetchone()
    return str(row[0]) if row is not None else default


def set_task_ref_meta(conn: sqlite3.Connection, key: str, value: object) -> None:
    text = str(value)
    if task_ref_meta(conn, key) != text:
        conn.execute("INSERT OR REPLACE INTO locator_meta(key,value) VALUES (?,?)", (key, text))


def _task_ref_binding(scope: TaskRefLookupScope) -> str:
    identity = scope.owner_root.stat()
    return f"{scope.owner_root}:{identity.st_dev}:{identity.st_ino}:{scope.owner_id}:{scope.source}"


@contextmanager
def task_ref_projection(owner_home: object, *, timeout_seconds: float = 5.0):
    """每次精确查询使用有界 SQLite 页缓存；游标与位置投影同事务提交，可删除重建。"""
    from ..io.sqlite_pool import open_budgeted_sqlite
    from ..io.sqlite_scope import ensure_private_sqlite_beneath
    scope = task_ref_lookup_scope(owner_home)
    ensure_private_dir(scope.projection.parent, canonical_root=scope.owner_root)
    ensure_private_sqlite_beneath(scope.owner_root, ("cache", scope.projection.name))
    timeout_seconds = max(0.0, float(timeout_seconds))
    conn = open_budgeted_sqlite(scope.projection, timeout=timeout_seconds)
    try:
        conn.execute(f"PRAGMA busy_timeout={int(timeout_seconds * 1000)}")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA cache_size=-256")
        conn.execute("CREATE TABLE IF NOT EXISTS locator_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
        conn.execute("""CREATE TABLE IF NOT EXISTS task_refs(
            owner_id TEXT NOT NULL, task_id TEXT NOT NULL, path TEXT NOT NULL, origin TEXT NOT NULL,
            PRIMARY KEY(owner_id,task_id,origin,path))""")
        conn.execute("""CREATE TABLE IF NOT EXISTS legacy_dirs(
            path TEXT PRIMARY KEY, depth INTEGER NOT NULL, position INTEGER NOT NULL DEFAULT 0,
            signature TEXT NOT NULL DEFAULT '', done INTEGER NOT NULL DEFAULT 0,
            cursor TEXT NOT NULL DEFAULT '')""")
        conn.execute("BEGIN IMMEDIATE")
        if not any(row[1] == "cursor" for row in conn.execute("PRAGMA table_info(legacy_dirs)")):
            conn.execute("ALTER TABLE legacy_dirs ADD COLUMN cursor TEXT NOT NULL DEFAULT ''")
        conn.execute("""CREATE INDEX IF NOT EXISTS legacy_dirs_pending
            ON legacy_dirs(depth DESC, path) WHERE done=0""")
        conn.execute("""CREATE INDEX IF NOT EXISTS task_refs_legacy_path
            ON task_refs(path) WHERE origin='legacy'""")
        binding = _task_ref_binding(scope)
        if task_ref_meta(conn, "binding") != binding:
            conn.execute("DELETE FROM locator_meta")
            conn.execute("DELETE FROM task_refs")
            conn.execute("DELETE FROM legacy_dirs")
            set_task_ref_meta(conn, "binding", binding)
        with conn:
            yield scope, conn
    finally:
        conn.close()


def _task_ref_source_stamp(info: os.stat_result) -> str:
    return ":".join(str(v) for v in (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))


# 函数用途: 首次预检和持久续扫按同一合同区分本户引用、异户行和损坏行。
def _task_publication(raw, owner_id):
    row = json.loads(raw)
    if not isinstance(row, dict) or not isinstance(row.get("owner_id"), str) or not row["owner_id"]:
        raise ValueError("invalid task reference owner_id")
    if row["owner_id"] != owner_id:
        return None
    task_id, path = row.get("task_id"), row.get("task_path")
    if not isinstance(task_id, str) or not task_id or not isinstance(path, str) or not path:
        raise ValueError("invalid task reference task_id or task_path")
    return task_id, path


def _sync_task_ref_source(scope: TaskRefLookupScope, conn: sqlite3.Connection, max_records: int) -> dict:
    """沿现成 active_tasks.jsonl 的准确字节位置增量消费，不全读/反序列化历史。"""
    previous = task_ref_meta(conn, "index.stamp")
    offset = int(task_ref_meta(conn, "index.offset", "0"))
    try:
        info = scope.source.stat(follow_symlinks=False)
    except FileNotFoundError:
        if previous != "missing":
            conn.execute("DELETE FROM task_refs WHERE origin='publisher'")
            set_task_ref_meta(conn, "index.stamp", "missing")
            set_task_ref_meta(conn, "index.offset", 0)
            set_task_ref_meta(conn, "index.errors", 0)
        return {"index_complete": True, "index_records_read": 0, "index_errors": 0,
                "index_errors_total": 0, "index_offset": 0}
    if not stat.S_ISREG(info.st_mode):
        raise OSError("unsafe task reference source")
    stamp = _task_ref_source_stamp(info)
    reset = previous in {"", "missing"}
    if not reset:
        old = tuple(int(v) for v in previous.split(":"))
        reset = old[:2] != (info.st_dev, info.st_ino) or info.st_size < old[2]
        reset |= info.st_size == old[2] and stamp != previous
    scanned = errors = 0
    with os.fdopen(open_private_regular(scope.source), "rb") as stream:
        if _task_ref_source_stamp(os.fstat(stream.fileno())) != stamp:
            raise OSError("task reference source changed before open")
        if not reset and offset:
            stream.seek(max(0, offset - 128))
            reset = stream.read(min(offset, 128)).hex() != task_ref_meta(conn, "index.anchor")
        if reset:
            conn.execute("DELETE FROM task_refs WHERE origin='publisher'")
            offset = 0
            set_task_ref_meta(conn, "index.errors", 0)
        discarding = False if reset else task_ref_meta(conn, "index.discarding") == "1"
        stream.seek(offset)
        # 正常未完成行不签收。超长坏行按有界字节片丢弃到换行，保存丢弃状态，
        # 不能为限制单行内存就永久堵住其后的正常记录。
        steps = 0
        while steps < max_records and stream.tell() < info.st_size:
            start = stream.tell()
            raw = stream.readline(65537)
            steps += 1
            if discarding:
                discarding = not raw.endswith(b"\n")
                continue
            if len(raw) > 65536:
                scanned += 1
                errors += 1
                discarding = not raw.endswith(b"\n")
                continue
            if not raw.endswith(b"\n"):
                stream.seek(start)
                break
            scanned += 1
            try:
                publication = _task_publication(raw, scope.owner_id)
            # keep: 保留发布原件，坏行计入累计错误，继续核验后面的任务。
            except (ValueError, RecursionError):
                errors += 1
                continue
            if publication is None:
                continue
            task_id, path = publication
            conn.execute("DELETE FROM task_refs WHERE owner_id=? AND task_id=? AND origin='publisher'",
                         (scope.owner_id, task_id))
            conn.execute("INSERT INTO task_refs VALUES (?,?,?,'publisher')", (scope.owner_id, task_id, path))
        offset = stream.tell()
        stream.seek(max(0, offset - 128))
        anchor = stream.read(min(offset, 128)).hex()
        after = os.fstat(stream.fileno())
    current = scope.source.stat(follow_symlinks=False)
    if _task_ref_source_stamp(current) != _task_ref_source_stamp(after) or _task_ref_source_stamp(after) != stamp:
        raise OSError("task reference source changed during slice")
    set_task_ref_meta(conn, "index.stamp", stamp)
    set_task_ref_meta(conn, "index.offset", offset)
    set_task_ref_meta(conn, "index.anchor", anchor)
    set_task_ref_meta(conn, "index.discarding", int(discarding))
    total_errors = int(task_ref_meta(conn, "index.errors", "0")) + errors
    set_task_ref_meta(conn, "index.errors", total_errors)
    return {"index_complete": offset == info.st_size and not discarding, "index_records_read": scanned,
            "index_errors": errors, "index_errors_total": total_errors, "index_offset": offset}


# LLM: 只认SQLite结构化主码，扩展码取低八位；只有缺失码时才读协议名称，绝不解析错误文案。
# 函数用途: 区分可重试锁竞争与真正的损坏、权限或SQL错误。
def is_sqlite_busy(error: BaseException) -> bool:
    if not isinstance(error, sqlite3.OperationalError):
        return False
    code = getattr(error, "sqlite_errorcode", None)
    if type(code) is int:
        return code & 0xff in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
    name = getattr(error, "sqlite_errorname", "")
    return isinstance(name, str) and (name in {"SQLITE_BUSY", "SQLITE_LOCKED"}
        or name.startswith(("SQLITE_BUSY_", "SQLITE_LOCKED_")))


# LLM: 每次重试重开原owner绑定事务；耗尽原异常向上交接，不降级为空结果或触发投影修复。
# 函数用途: 对瞬态锁竞争指数退避，其它失败立即原样抛出。
def lookup_task_ref(owner_home: object, task_id: str, *, max_records: int = 128,
                    busy_retries: int = 3, backoff_seconds: float = 0.05) -> dict:
    retries = max(0, int(busy_retries))
    for attempt in range(retries + 1):
        try:
            return _lookup_task_ref_once(owner_home, task_id, max_records=max_records)
        except sqlite3.OperationalError as error:
            if not is_sqlite_busy(error) or attempt >= retries:
                raise
            time.sleep(max(0.0, float(backoff_seconds)) * (2 ** attempt))
    raise AssertionError("unreachable SQLite retry state")


def _projected_task_ref(scope: TaskRefLookupScope, conn: sqlite3.Connection, task_id: str, coverage: dict) -> dict:
    paths = []
    if coverage["index_complete"]:
        rows = conn.execute(
            "SELECT path,origin FROM task_refs WHERE owner_id=? AND task_id=? ORDER BY origin DESC LIMIT 17",
            (scope.owner_id, task_id),
        ).fetchall()
        published = [path for path, origin in rows if origin == "publisher"]
        paths = published or [path for path, _ in rows]
    if "legacy_complete" not in coverage:
        coverage.update(legacy_files_scanned=0, legacy_total_scanned=int(task_ref_meta(conn, "legacy.total", "0")),
                        legacy_complete=task_ref_meta(conn, "legacy.done") == "1",
                        legacy_errors=int(task_ref_meta(conn, "legacy.errors", "0")))
    return {"status": "partial" if not coverage["index_complete"] else "found" if paths else "missing",
            "paths": paths, "coverage": coverage}


# 函数用途: 同一批任务共用一次只读快照，未追平时不建库、不续扫。
def read_current_task_refs(scope: TaskRefLookupScope, task_ids) -> dict | None:
    """既有缓存只读快路，只接受当前发布文件已完整消费的快照。"""
    from ..common.nofollow_fs import open_readonly_file_beneath
    from ..io.readonly_sqlite import readonly_sqlite_connection

    if not scope.projection.is_file():
        return None
    try:
        with readonly_sqlite_connection(
            scope.projection, blocking=False, stable_wal_snapshot=True, require_private_directory=False,
        ) as conn:
            conn.execute("BEGIN")
            binding = _task_ref_binding(scope)
            if task_ref_meta(conn, "binding") != binding:
                return None
            try:
                source = scope.source.stat(follow_symlinks=False)
            except FileNotFoundError:
                source = None
            stamp = _task_ref_source_stamp(source) if source is not None else "missing"
            offset = int(task_ref_meta(conn, "index.offset", "0"))
            if (task_ref_meta(conn, "index.stamp") != stamp or offset != (source.st_size if source else 0)
                    or task_ref_meta(conn, "index.discarding") == "1"
                    or source is not None and not stat.S_ISREG(source.st_mode)):
                return None
            # 与续扫同样核对已消费末尾；若期间发生发布变动，交回有界续扫。
            if source is not None and offset:
                descriptor = open_readonly_file_beneath(scope.source.parent, (scope.source.name,))
                with os.fdopen(descriptor, "rb") as stream:
                    if _task_ref_source_stamp(os.fstat(stream.fileno())) != stamp:
                        return None
                    stream.seek(max(0, offset - 128))
                    if stream.read(min(offset, 128)).hex() != task_ref_meta(conn, "index.anchor"):
                        return None
            coverage = {"index_complete": True, "index_records_read": 0, "index_errors": 0,
                        "index_errors_total": int(task_ref_meta(conn, "index.errors", "0")), "index_offset": offset}
            result = {task_id: _projected_task_ref(scope, conn, task_id, coverage) for task_id in task_ids}
            try:
                latest = _task_ref_source_stamp(scope.source.stat(follow_symlinks=False))
            except FileNotFoundError:
                latest = "missing"
            if latest != stamp or _task_ref_binding(scope) != binding:
                return None
            return result
    except (OSError, ValueError, sqlite3.Error):
        return None


# 函数用途: 单任务查询与批量读使用相同的来源代次和游标校验。
def _read_current_task_ref(scope: TaskRefLookupScope, task_id: str) -> dict | None:
    found = read_current_task_refs(scope, (task_id,))
    return found[task_id] if found is not None else None


# 函数用途: 首次维护时，能在一个行长预算内确定整页与本批无关，就不为该户创建定位库。
def _needs_task_projection(scope, task_ids, limit):
    from ..common.settled_files import settled_private_bytes

    try:
        info = scope.source.lstat()
    # absent: 还没有发布源也没有定位库，未定位的任务留待下一轮核对。
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError(f"unsafe task reference source: {scope.source}")
    if info.st_size > 65536:
        return True
    raw = settled_private_bytes(scope.source.parent, (scope.source.name,), max_bytes=65536)
    if not raw:
        return False
    # 半行、坏行和超出一页的来源仍交给原游标处理，不能把不完整的读取当成没有任务。
    if not raw.endswith(b"\n") or raw.count(b"\n") > limit:
        return True
    for line in raw[:-1].split(b"\n"):
        try:
            publication = _task_publication(line, scope.owner_id)
        # keep: 交给持久定位游标逐条登记错误，不能跳过坏行之后的有效发布。
        except (ValueError, RecursionError):
            return True
        if publication is not None and publication[0] in task_ids:
            return True
    return False


# 函数用途: 仅维护方可沿原发布游标推进一片，不在事务内打开任务目录。
def maintain_task_refs(scope: TaskRefLookupScope, task_ids) -> dict | None:
    limit = 128
    if not scope.projection.is_file() and not _needs_task_projection(scope, task_ids, limit):
        return None
    found = read_current_task_refs(scope, task_ids)
    if found is not None:
        return found
    with task_ref_projection(scope.owner_root, timeout_seconds=0) as (current, conn):
        coverage = _sync_task_ref_source(current, conn, limit)
        if not coverage["index_complete"]:
            return None
        return {task_id: _projected_task_ref(current, conn, task_id, coverage) for task_id in task_ids}


def _lookup_task_ref_once(owner_home: object, task_id: str, *, max_records: int = 128) -> dict:
    """返回位置候选；未追平时沿原游标推进，调用方仍须核对规范状态。"""
    scope = task_ref_lookup_scope(owner_home)
    cached = _read_current_task_ref(scope, task_id)
    if cached is not None:
        return cached
    with task_ref_projection(owner_home, timeout_seconds=0) as (scope, conn):
        coverage = _sync_task_ref_source(scope, conn, max(1, min(max_records, 128)))
        return _projected_task_ref(scope, conn, task_id, coverage)


# LLM: Owner registration is a latest-state projection. Reconstructing the same
# scoped Agent in one process must not append another identical owner row.
# 函数用途: 登记用户目录位置；内容没变化时不重复写索引。
def register_owner_ref(home: MyAgentHomePaths, owner: OwnerHomeResult) -> dict[str, Any]:
    payload = _owner_payload(owner)
    _append_changed_index_record(
        home.global_index_owners_jsonl,
        payload,
        key_fields=key_fields_for_index_file(home.global_index_owners_jsonl),
    )
    return payload


# LLM: Task projection writes only semantic changes; updated_at alone cannot
# grow the global index. Canonical task state remains under the owner home.
# 函数用途: 登记任务最新位置和状态，重复心跳不会制造重复行。
def register_task_ref(home: MyAgentHomePaths, ref: TaskIndexRef) -> dict[str, Any]:
    payload = _task_payload(ref)
    _append_changed_index_record(
        home.global_index_active_tasks_jsonl,
        payload,
        key_fields=key_fields_for_index_file(home.global_index_active_tasks_jsonl),
    )
    return payload


# LLM: Run projection is change-only and never substitutes for the canonical
# run state. A status/path change still appends one new latest-state record.
# 函数用途: 登记一次运行的最新引用，状态不变时不重复落盘。
def register_run_ref(home: MyAgentHomePaths, ref: RunIndexRef) -> dict[str, Any]:
    payload = _run_payload(ref)
    _append_changed_index_record(
        home.global_index_active_runs_jsonl,
        payload,
        key_fields=key_fields_for_index_file(home.global_index_active_runs_jsonl),
    )
    return payload


def recent_run_ref(scope: TaskRefLookupScope, task_id: str) -> Path | None:
    """显式续跑先看末片，未命中时沿同一代运行索引有界读完前段。"""
    from io import BytesIO

    from ..common.nofollow_fs import open_readonly_file_beneath, read_tail_snapshot_beneath
    from ..contracts.storage_lane_budget import STORAGE_LANE_SLICE_BYTES

    path = scope.source.with_name("active_runs.jsonl")
    tail = read_tail_snapshot_beneath(
        path.parent.parent, (path.parent.name, path.name), max_bytes=STORAGE_LANE_SLICE_BYTES,
    )
    if tail is None:
        return None
    incomplete = False

    def latest(rows, end):
        nonlocal incomplete
        found = None
        while rows.tell() < end:
            raw = rows.readline(min(STORAGE_LANE_SLICE_BYTES, end - rows.tell()))
            if not raw.endswith(b"\n"):
                raise ValueError("运行索引行不完整或超出单片预算")
            try:
                row = json.loads(raw)
            except (ValueError, RecursionError):  # keep: 仍核实后续精确引用，坏行不能证明任务不存在
                incomplete = True
                continue
            if (isinstance(row, dict) and row.get("owner_id") == scope.owner_id and row.get("task_id") == task_id
                    and isinstance(row.get("run_path"), str) and row["run_path"]):
                found = Path(row["run_path"])
        return found

    prefix = tail.stat.st_size - len(tail.content)
    with BytesIO(tail.content) as rows:
        if prefix:
            prefix += len(rows.readline())  # 跨片的那一行留给前段完整读取。
        found = latest(rows, len(tail.content))
    if found is None and prefix:
        stamp = _task_ref_source_stamp(tail.stat)
        fd = open_readonly_file_beneath(path.parent.parent, (path.parent.name, path.name))
        with os.fdopen(fd, "rb") as rows:
            if _task_ref_source_stamp(os.fstat(rows.fileno())) != stamp:
                raise OSError("运行索引在查找期间已更换")
            found = latest(rows, prefix)
            if _task_ref_source_stamp(path.lstat()) != stamp:
                raise OSError("运行索引在查找期间已变化")
    if found is None and incomplete:
        raise ValueError("运行索引含不可读记录")
    return found


# LLM: Agent projection follows the same change-only rule as task/run indexes;
# identity and status come from structured refs, never display text.
# 函数用途: 登记子代理最新引用，避免每次状态刷新都写一模一样的记录。
def register_agent_ref(home: MyAgentHomePaths, ref: AgentIndexRef) -> dict[str, Any]:
    payload = _agent_payload(ref)
    _append_changed_index_record(
        home.global_index_active_agents_jsonl,
        payload,
        key_fields=key_fields_for_index_file(home.global_index_active_agents_jsonl),
    )
    return payload


# LLM: Payload builders normalize structured refs only; timestamps are display
# metadata and are excluded later from semantic change detection.
# 函数用途: 把用户目录引用转成可写入全局索引的统一记录。
def _owner_payload(owner: OwnerHomeResult) -> dict[str, Any]:
    return {
        "schema_version": "global-owner-index.v1",
        "owner_id": owner.owner_id,
        "provider": owner.identity.provider,
        "owner_kind": owner.identity.owner_kind,
        "owner_home": str(owner.home_dir),
        "updated_at": _now_iso(),
    }


# LLM: Task payloads preserve canonical owner/task identity and latest projected
# status; they never infer lifecycle from titles or paths.
# 函数用途: 把任务引用整理成稳定的索引记录。
def _task_payload(ref: TaskIndexRef) -> dict[str, Any]:
    return {
        "schema_version": "global-task-index.v1",
        "owner_id": str(ref.owner_id or ""),
        "task_id": str(ref.task_id or ""),
        "task_path": str(ref.task_path),
        "status": str(ref.status or ""),
        "title": str(ref.title or ""),
        "updated_at": _now_iso(),
    }


# LLM: Run payloads keep explicit run/task/owner fields as the only identity
# authority and add no compatibility aliases.
# 函数用途: 把运行引用整理成稳定的索引记录。
def _run_payload(ref: RunIndexRef) -> dict[str, Any]:
    return {
        "schema_version": "global-run-index.v1",
        "owner_id": str(ref.owner_id or ""),
        "run_id": str(ref.run_id or ""),
        "task_id": str(ref.task_id or ""),
        "run_path": str(ref.run_path),
        "status": str(ref.status or ""),
        "updated_at": _now_iso(),
    }


# LLM: Agent payloads use explicit owner/agent/task identity and structured
# lifecycle state; display descriptions do not participate in routing.
# 函数用途: 把子代理引用整理成稳定的索引记录。
def _agent_payload(ref: AgentIndexRef) -> dict[str, Any]:
    return {
        "schema_version": "global-agent-index.v1",
        "owner_id": str(ref.owner_id or ""),
        "agent_id": str(ref.agent_id or ""),
        "task_id": str(ref.task_id or ""),
        "run_path": str(ref.run_path),
        "status": str(ref.status or ""),
        "updated_at": _now_iso(),
    }


# LLM: This process-local fingerprint cache is bounded and excludes timestamps.
def _append_changed_index_record(
    path: Path,
    payload: dict[str, Any],
    *,
    key_fields: tuple[str, ...],
) -> bool:
    cache_key = _index_cache_key(path, payload, key_fields)
    file_key = cache_key.partition(_INDEX_CACHE_KEY_SEP)[0]
    fingerprint = _index_fingerprint(payload)
    cached = _INDEX_WRITE_CACHE.get(cache_key)
    if cached is not None and cached[1] == fingerprint and cached[0] == _index_file_generation(file_key):
        return False
    # 内容不同必然要写。直接追加已核过文件身份，只在可能去重或通用写口时提前查一次。
    with locked_json_path(path):
        cached = _INDEX_WRITE_CACHE.get(cache_key)
        same = cached is not None and cached[1] == fingerprint
        generation = _index_file_generation(file_key) if same or os.name == "nt" else None
        if same and cached[0] == generation:
            return False
        before = append_private_jsonl_records_unlocked(path, [payload], sort_keys=True)
        stamp = _index_file_stamp(file_key)
        if before is not None:
            prior = cache_stat_signature(before)
            if not stamp or stamp[:2] != prior[:2]:
                raise OSError(f"INDEX_REPLACED_DURING_APPEND 已追加的索引文件被更换，请重新核对投影 {path}")
            generation = _index_generation_for_stamp(file_key, prior)
        elif generation is None:
            # 新建或补过半行的文件不能沿用旧代次。
            generation = object()
        _remember_index_fingerprint(cache_key, fingerprint, generation)
        _remember_index_generation(file_key, stamp, generation)
    return True


# LLM: A rebuild is a projection compaction, not an event append. Each file is
# replaced atomically under the same sidecar lock used by appenders, then the
# in-process change cache is reseeded from the new snapshot.
#   原模式拒门先于锁、临时文件和写缓存；不将worker可追加自己owner引用扩成整体重建权限。
# 函数用途: 默认模式按原四索引顺序替换紧凑投影，受限worker/host在共享写副作用前拒绝。
def replace_home_index_snapshots(
    home: MyAgentHomePaths,
    *,
    owners: tuple[OwnerHomeResult, ...],
    task_refs: tuple[TaskIndexRef, ...],
    run_refs: tuple[RunIndexRef, ...],
    agent_refs: tuple[AgentIndexRef, ...],
    expected_source_stamps: dict | None = None,
) -> None:

    snapshots = (
        (
            home.global_index_owners_jsonl,
            [_owner_payload(item) for item in owners],
            key_fields_for_index_file(home.global_index_owners_jsonl),
        ),
        (
            home.global_index_active_tasks_jsonl,
            [_task_payload(item) for item in task_refs],
            key_fields_for_index_file(home.global_index_active_tasks_jsonl),
        ),
        (
            home.global_index_active_runs_jsonl,
            [_run_payload(item) for item in run_refs],
            key_fields_for_index_file(home.global_index_active_runs_jsonl),
        ),
        (
            home.global_index_active_agents_jsonl,
            [_agent_payload(item) for item in agent_refs],
            key_fields_for_index_file(home.global_index_active_agents_jsonl),
        ),
    )
    from contextlib import ExitStack

    from .home_index_rebuild import _index_source_stamp

    with ExitStack() as locks:
        for path, _records, _fields in sorted(snapshots, key=lambda item: str(item[0].resolve())):
            locks.enter_context(locked_json_path(path))
        if expected_source_stamps is not None:
            for path, _records, _fields in snapshots:
                if _index_source_stamp(path) != expected_source_stamps[str(path)]:
                    raise RuntimeError("INDEX_REBUILD_SOURCE_CHANGED: no snapshots replaced; rerun preview")
        for path, records, key_fields in snapshots:
            content = "".join(
                json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
                for record in records
            )
            write_private_text_file_atomic_unlocked(path, content)
            key = str(path.resolve())
            stamp = _index_file_stamp(key)
            generation = object()
            for start in range(0, len(records), 128):
                fingerprints = [
                    (_format_index_cache_key(key, record, key_fields), _index_fingerprint(record))
                    for record in records[start:start + 128]
                ]
                for cache_key, fingerprint in fingerprints:
                    _remember_index_fingerprint(cache_key, fingerprint, generation)
            _remember_index_generation(key, stamp, generation)


# 函数用途: 用已解析的索引文件路径与实体主键字段拼装紧凑字符串缓存键。
def _format_index_cache_key(
    resolved_path: str,
    payload: dict[str, Any],
    key_fields: tuple[str, ...],
) -> str:
    return _INDEX_CACHE_KEY_SEP.join(
        (resolved_path, *(str(payload.get(field) or "") for field in key_fields))
    )


# LLM: Cache identity includes the resolved projection path and the schema's
# structured key fields so unrelated homes or entity kinds can never collide.
# 函数用途: 为一条索引实体生成进程内紧凑字符串去重键。
def _index_cache_key(
    path: Path,
    payload: dict[str, Any],
    key_fields: tuple[str, ...],
) -> str:
    # 这里只给去重指纹分组，不据此定位文件。另一个拼写最多多记一行；每次命中仍核对文件代次。
    return _format_index_cache_key(str(path.absolute()), payload, key_fields)


# LLM: The semantic fingerprint intentionally ignores updated_at; otherwise an
# unchanged heartbeat would still be treated as a new projection state.
# 函数用途: 生成不受写入时间影响的索引内容指纹。
def _index_fingerprint(payload: dict[str, Any]) -> str:
    stable = {key: value for key, value in payload.items() if key != "updated_at"}
    return json.dumps(stable, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


# LLM: Fingerprint retention is bounded LRU state only; evicting an entry may
# cause one harmless extra append, never loss of canonical task data.
# 函数用途: 记住最近写入指纹，并限制去重缓存的内存占用。
def _remember_index_fingerprint(
    cache_key: str, fingerprint: str, generation: object,
) -> None:
    size_bytes = len(cache_key) + len(fingerprint) + _INDEX_WRITE_CACHE_ENTRY_OVERHEAD_BYTES
    _INDEX_WRITE_CACHE.put(cache_key, (generation, fingerprint), size_bytes=size_bytes)


def _remember_index_generation(path: str, stamp: tuple[int, ...] | None, generation: object) -> None:
    size_bytes = len(path) + _INDEX_WRITE_FILES_ENTRY_OVERHEAD_BYTES
    _INDEX_WRITE_FILES.put(path, (stamp, generation), size_bytes=size_bytes)

def _index_file_stamp(path: str) -> tuple[int, ...] | None:
    try:
        identity = Path(path).stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    return cache_stat_signature(identity)


def _index_file_generation(path: str) -> object:
    """外部替换/改写使整份投影换代；旧实体通过代次比较失效，不扫描全局缓存。"""
    return _index_generation_for_stamp(path, _index_file_stamp(path))


def _index_generation_for_stamp(path: str, stamp: tuple[int, ...] | None) -> object:
    cached = _INDEX_WRITE_FILES.get(path)
    return cached[1] if cached is not None and cached[0] == stamp else object()


def dangling_index_refs(home: MyAgentHomePaths, *, limit: int = 100) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for spec in _dangling_index_specs(home):
        findings.extend(_dangling_refs_for(spec, remaining=limit - len(findings)))
        if len(findings) >= limit:
            return findings[:limit]
    return findings


# LLM: 悬空引用检查要读的三份索引。键一律从 INDEX_KEY_FIELDS_BY_FILE 取：
#   读取键一旦和压缩用的键不一致，压缩会把读取侧视为不同的行合并掉，而没有测试会发现
#   （9b 的 MH12 就是这条）。抽成函数是为了让测试能直接核对这三处。
# 函数用途: 返回悬空引用检查用的三份索引 spec。
def _dangling_index_specs(home: MyAgentHomePaths) -> tuple[_IndexSpec, ...]:
    return (
        _IndexSpec(
            "task",
            home.global_index_active_tasks_jsonl,
            "task_path",
            key_fields_for_index_file(home.global_index_active_tasks_jsonl),
        ),
        _IndexSpec(
            "run",
            home.global_index_active_runs_jsonl,
            "run_path",
            key_fields_for_index_file(home.global_index_active_runs_jsonl),
        ),
        _IndexSpec(
            "agent",
            home.global_index_active_agents_jsonl,
            "run_path",
            key_fields_for_index_file(home.global_index_active_agents_jsonl),
        ),
    )


def _dangling_refs_for(
    spec: _IndexSpec,
    *,
    remaining: int,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    if remaining <= 0:
        return findings
    for record in _latest_unique_refs(spec.path, key_fields=spec.key_fields, limit=0):
        target = Path(str(record.get(spec.path_field) or ""))
        if target.exists():
            continue
        findings.append({"kind": spec.kind, "missing_path": str(target), "record": record})
        if len(findings) >= remaining:
            break
    return findings


def _latest_unique_refs(path: Path, *, key_fields: tuple[str, ...], limit: int) -> list[dict[str, Any]]:
    return _latest_unique_refs_report(path, key_fields=key_fields, limit=limit, context="home_indexes.refs").records


def _latest_unique_refs_report(path: Path, *, key_fields: tuple[str, ...], limit: int, context: str) -> IndexRefsReport:
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, ...]] = set()
    report = _latest_jsonl_records_report(path, limit=0, context=context)
    for record in report.records:
        key = tuple(str(record.get(field) or "") for field in key_fields)
        if key in seen:
            continue
        seen.add(key)
        rows.append(record)
        if limit > 0 and len(rows) >= limit:
            break
    return IndexRefsReport(rows, report.load_errors)


def _latest_jsonl_records_report(path: Path, *, limit: int, context: str) -> IndexRefsReport:
    if not path.exists():
        return IndexRefsReport([], [])
    report = read_jsonl_objects_report(path, context=context)
    rows = list(reversed(report.records))
    if limit > 0:
        rows = rows[:limit]
    return IndexRefsReport(rows, report.load_errors)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


__all__ = [
    "AgentIndexRef",
    "IndexRefsReport",
    "RunIndexRef",
    "TaskIndexRef",
    "dangling_index_refs",
    "lookup_task_ref",
    "register_agent_ref",
    "register_owner_ref",
    "register_run_ref",
    "register_task_ref",
    "replace_home_index_snapshots",
]


def publish_workspace_refs(home, *, task_id: str, run_id: str, root: Path, title: str = "", max_bytes: int | None = None) -> dict:
    """原状态锁内发布已提交身份；迟到归档不得覆盖下一轮运行的投影。"""
    state_path = Path(root) / "work" / "state.json"
    if Path(root).is_symlink() or state_path.parent.is_symlink() or state_path.is_symlink():
        return {"status": "unknown", "code": "UNSAFE_CANONICAL_WORKSPACE_PATH"}
    if not state_path.parent.is_dir():
        # 迟到归档碰上已整目录打包退役的运行（run_dir_pack）：答案同原来读不到状态，不为取锁重建空的 work/。
        return {"status": "unknown", "code": "FileNotFoundError"}
    with terminal_json_path(state_path, retire_empty_lock=True) as retire:
        try:
            with os.fdopen(open_private_regular(state_path), "rb") as source:
                if max_bytes is not None:
                    if os.fstat(source.fileno()).st_size > max_bytes:
                        return {"status": "unknown", "code": "CANONICAL_STATE_EXCEEDS_BUDGET"}
                raw = source.read() if max_bytes is None else read_at_most(source, max_bytes)
            state = json.loads(raw)
        except (OSError, ValueError, UnicodeError) as exc:
            return {"status": "unknown", "code": type(exc).__name__}
        return publish_locked_workspace_refs(home, root=Path(root), state=state,
                                             task_id=task_id, run_id=run_id, title=title, retire=retire)


def publish_locked_workspace_refs(home, *, root: Path, state: dict, task_id: str, run_id: str, title: str, retire) -> dict:
    """仅供持有 state.json 原锁的写者发表刚提交或读回的状态。"""
    state_path = root / "work" / "state.json"
    if not isinstance(state, dict) or str(state.get("task_id") or "") != task_id:
        return {"status": "unknown", "code": "TASK_IDENTITY_MISMATCH"}
    current_run = str(state.get("primary_run_id") or state.get("run_id") or "")
    if current_run and current_run != run_id:
        return {"status": "protected", "code": "RUN_GENERATION_CHANGED"}
    task_status, run_status = workspace_index_statuses(state, run_id)
    register_task_ref(home, TaskIndexRef(
        owner_id=home.owner_id, task_id=task_id, task_path=Path(root),
        status=task_status, title=title or str(state.get("task_name") or task_id),
    ))
    register_run_ref(home, RunIndexRef(
        owner_id=home.owner_id, task_id=task_id, run_id=run_id,
        run_path=Path(root) / "work", status=run_status,
    ))
    if (task_status == "done" and not state.get("child_run_ids")
            and Path(root).parent.parent == Path(home.root) / "owners" / home.owner_id / "runs"
            and not os.path.lexists(state_path.with_name("task.yaml"))):
        retire()
    return {"status": "published"}


def workspace_index_statuses(state: dict, run_id: str) -> tuple[str, str]:
    """任务生命周期与同身份执行回执分别投影；旧执行证明不能套用到新一代。"""
    task_status = str(state.get("status") or "UNKNOWN").lower()
    task_status = "active" if task_status == "running" else task_status
    run_status = str(state.get("run_status") or task_status).lower()
    if state.get("terminal_run_id") == run_id and state.get("finished_at"):
        runtime = str(state.get("runtime_status") or "").lower()
        outcomes = {"ok": "done", "cancelled": "cancelled", "failed": "failed",
                    "blocked": "blocked", "context_overflow": "blocked", "unfinished": "blocked",
                    "needs_user_input": "blocked", "approval_required": "blocked"}
        run_status = outcomes.get(runtime, "unknown")
    return task_status, run_status


# 函数用途: 初次核对和后续打开使用同一个投影位置。
def workspace_checks_path(home):
    return home.global_index_dir / "workspace_checks.sqlite3"


# 每种索引只存当前键的位置。新行和待核行暂存原字节，终态在日期变化或轮到复核时按位置回读。
# 函数用途: 在共享索引目录下借用短连接，沿原写门创建可重建的对账投影。
@contextmanager
def workspace_checks(request):
    from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
    from ..io.sqlite_probe import require_plain_sqlite_files
    from ..io.sqlite_scope import (
        DamagedProjection,
        connect_projection_sqlite,
        ensure_private_sqlite_beneath,
        raise_projection_damage,
        rebuild_damaged_projection,
    )

    home = request.home
    path = workspace_checks_path(home)
    try:
        require_plain_sqlite_files(path, beneath=home.root)
        info = path.lstat()
    except FileNotFoundError:
        info = request.run_write(lambda: ensure_private_sqlite_beneath(home.root, path.relative_to(home.root).parts))
        require_plain_sqlite_files(path, beneath=home.root)
    conn = None
    try:
        try:
            conn = connect_projection_sqlite(path, timeout=0, budgeted=True)
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute(f"PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}")
            if conn.execute("PRAGMA user_version").fetchone()[0] < 2:
                request.run_write(lambda: _install_workspace_checks(conn))
            yield conn
        except sqlite3.DatabaseError as exc:
            raise_projection_damage(path, info, exc, conn)
        finally:
            if conn is not None:
                conn.close()
    except DamagedProjection as damage:
        # 原库已关闭，沿宿主的代次门保全坏库。下片从共享原件重放，不在本片重试。
        error, identity = damage.error, damage.identity
        request.run_write(lambda: rebuild_damaged_projection(
            path, error, lambda: {"source": "active_tasks.jsonl,active_runs.jsonl"}, expected_identity=identity,
        ))
        raise


# 函数用途: 共享文件的消费位置、每个键的最新行和每户各日期已核到的字节位置分别建索引。
def _install_workspace_checks(conn):
    conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
    conn.execute("PRAGMA journal_mode=WAL")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS sources(
            phase INTEGER PRIMARY KEY, generation INTEGER NOT NULL, token TEXT NOT NULL, stamp TEXT NOT NULL,
            position INTEGER NOT NULL, anchor BLOB NOT NULL, discard INTEGER NOT NULL, tail INTEGER NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS refs(
            phase INTEGER NOT NULL, generation INTEGER NOT NULL, owner TEXT NOT NULL, entity TEXT NOT NULL,
            day TEXT NOT NULL, position INTEGER NOT NULL, length INTEGER NOT NULL, pending BLOB,
            PRIMARY KEY(phase,generation,owner,entity))""")
        conn.execute("CREATE INDEX IF NOT EXISTS by_day ON refs(phase,generation,owner,day,position)")
        conn.execute("""CREATE INDEX IF NOT EXISTS pending_by_day ON refs(phase,generation,owner,day,position)
                        WHERE pending IS NOT NULL""")
        conn.execute("""CREATE TABLE IF NOT EXISTS checked_days(
            phase INTEGER NOT NULL, generation INTEGER NOT NULL, owner TEXT NOT NULL, day TEXT NOT NULL,
            stamp TEXT NOT NULL, position INTEGER NOT NULL, PRIMARY KEY(phase,generation,owner,day))""")
        # 单独建空表，升级时不在旧引用全表上建索引。首次核过的页逐片排期。
        conn.execute("""CREATE TABLE IF NOT EXISTS reviews(
            phase INTEGER NOT NULL, generation INTEGER NOT NULL, owner TEXT NOT NULL, day TEXT NOT NULL,
            position INTEGER NOT NULL, due INTEGER NOT NULL, PRIMARY KEY(phase,generation,position)) WITHOUT ROWID""")
        conn.execute("""CREATE INDEX IF NOT EXISTS due_by_day ON reviews(phase,generation,owner,day,due,position)""")
        conn.execute("""CREATE TRIGGER IF NOT EXISTS forget_replaced_review
            AFTER UPDATE OF position,pending ON refs WHEN OLD.pending IS NULL AND
            (NEW.position!=OLD.position OR NEW.pending IS NOT NULL) BEGIN
            DELETE FROM reviews WHERE phase=OLD.phase AND generation=OLD.generation AND position=OLD.position;
            END""")
        conn.execute("""CREATE TRIGGER IF NOT EXISTS forget_retired_review
            AFTER DELETE ON refs WHEN OLD.pending IS NULL BEGIN
            DELETE FROM reviews WHERE phase=OLD.phase AND generation=OLD.generation AND position=OLD.position;
            END""")
        conn.execute("PRAGMA user_version=2")


# 函数用途: 拿到同一文件的共享读取进度。令牌还区分投影库被删除后从头编号的两代。
def workspace_source(conn, phase):
    return conn.execute("SELECT generation,token,stamp,position,anchor,discard,tail FROM sources WHERE phase=?",
                        (phase,)).fetchone()


# 函数用途: 读盘、解析和核对均在事务外，核实起点没被其他维护者推进才一起提交位置和行。
def save_workspace_source(conn, phase, previous, current, rows):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if workspace_source(conn, phase) != previous:
            return False
        conn.executemany("""INSERT INTO refs VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(phase,generation,owner,entity) DO UPDATE SET day=excluded.day,
                position=excluded.position,length=excluded.length,pending=excluded.pending""", rows)
        conn.execute("INSERT OR REPLACE INTO sources VALUES(?,?,?,?,?,?,?,?)", (phase, *current))
    return True


# 函数用途: 没有旧代时不进写门，不为每个路过的用户开启写事务。
def outdated_workspace_checks(conn, phase, generation):
    return conn.execute("""SELECT 1 FROM refs WHERE phase=? AND generation<?
        UNION ALL SELECT 1 FROM checked_days WHERE phase=? AND generation<? LIMIT 1""",
                        (phase, generation, phase, generation)).fetchone()


# 函数用途: 按原分片上限清理已换代的位置和日期，不为替换一个文件重写整表。
def retire_workspace_checks(conn, phase, generation, limit):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        removed = conn.execute("""DELETE FROM refs WHERE rowid IN (
            SELECT rowid FROM refs WHERE phase=? AND generation<? LIMIT ?)""", (phase, generation, limit)).rowcount
        removed += conn.execute("""DELETE FROM checked_days WHERE rowid IN (
            SELECT rowid FROM checked_days WHERE phase=? AND generation<? LIMIT ?)""",
                                (phase, generation, limit - removed)).rowcount
        if removed:
            conn.execute("PRAGMA incremental_vacuum(1)")
        return removed


# 函数用途: 用日期键直接跨到下一组，不枚举这一天所有已确认的引用。
def next_workspace_day(conn, scope, after):
    return conn.execute("""SELECT day FROM refs WHERE phase=? AND generation=? AND owner=? AND day>?
                           ORDER BY day LIMIT 1""", (*scope, after)).fetchone()


# 函数用途: 得到曾经完整核过的日期指纹及该日最后一个本户键的字节位置。
def workspace_day_check(conn, group):
    return conn.execute("""SELECT stamp,position FROM checked_days
                           WHERE phase=? AND generation=? AND owner=? AND day=?""", group).fetchone()


# 函数用途: 已核前缀只找未结项，新增部分按字节顺序取。日期变过时前缀长度为零。
def workspace_day_rows(conn, group, after, checked, end, limit):
    return conn.execute("""SELECT position,length,pending FROM refs
        WHERE phase=? AND generation=? AND owner=? AND day=? AND position>? AND position<=?
            AND pending IS NOT NULL
        UNION ALL SELECT position,length,pending FROM refs
        WHERE phase=? AND generation=? AND owner=? AND day=? AND position>? AND position<=?
        ORDER BY position LIMIT ?""", (*group, after, min(checked, end),
                                       *group, max(after, checked), end, limit))


# 函数用途: 先按到期日取本户一小片，再逐个按位置读行长。待核和新行已由日核查处理。
def due_workspace_rows(conn, group, today, after, checked, limit):
    return conn.execute("""SELECT q.due,r.position,r.length,r.pending FROM reviews q
        CROSS JOIN refs r ON r.phase=q.phase AND r.generation=q.generation AND r.owner=q.owner
            AND r.day=q.day AND r.position=q.position
        WHERE q.phase=? AND q.generation=? AND q.owner=? AND q.day=?
            AND (q.due,q.position)>(?,?) AND q.due<=? AND q.position<=?
        ORDER BY q.due,q.position LIMIT ?""", (*group, *after, today, checked, limit))


# 函数用途: 只收下仍指向原行的检查结果。后到的旧页不能覆盖另一个维护者刚消费的新引用。
def save_workspace_checks(conn, scope, token, updates, days, reviews):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        source = workspace_source(conn, scope[0])
        if source is None or source[:2] != (scope[1], token):
            return False
        conn.executemany("""UPDATE refs SET pending=?
            WHERE phase=? AND generation=? AND owner=? AND day=? AND position=?""", updates)
        conn.executemany("""INSERT OR REPLACE INTO reviews
            SELECT phase,generation,owner,day,position,? FROM refs
            WHERE phase=? AND generation=? AND owner=? AND day=? AND position=? AND pending IS NULL""", reviews)
        conn.executemany("INSERT OR REPLACE INTO checked_days VALUES(?,?,?,?,?,?)", days)
    return True
