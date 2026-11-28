"""可重建的待派发索引。权威请求和领取资格仍在原队列文件。"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import stat
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .recovery_pending_index import (
    ProjectionReadUnavailableError,
    directory_page,
    private_projection_connection,
    projection_file_stamp,
    projection_key,
)
from .request_active_index import (
    adopt_active_request,
    adopt_active_requests,
    register_active_intent,
    resolve_active_intent,
    wake_active_index,
)

_log = logging.getLogger(__name__)
_PAGE = 128
_RETRYABLE = (OSError, ValueError, sqlite3.Error)
# S4-5d：本进程就绪索引留下脏行（确认失败、搬运没登记上）时的唤醒钩子，按待派发目录登记；维护车道空载退避时靠它立即醒来。
_DIRTY_WAKERS: dict[str, tuple[Callable[[], None], ...]] = {}
_DIRTY_WAKERS_LOCK = threading.Lock()


# LLM: 钩子只能做常数时间、不抛异常的事（如 Event.set）；目录按调用方给的路径字面比较，与写者拼写不同时不唤醒，
#   由派发侧目录戳唤醒与车道空载封顶兜底。
# 函数用途: 登记一个本进程就绪索引脏行的唤醒钩子，返回注销函数（可重复调用）。
def register_ready_dirty_waker(inbox: Path, waker: Callable[[], None]) -> Callable[[], None]:
    key = str(Path(inbox))
    with _DIRTY_WAKERS_LOCK:
        _DIRTY_WAKERS[key] = (*_DIRTY_WAKERS.get(key, ()), waker)

    def unregister() -> None:
        with _DIRTY_WAKERS_LOCK:
            remaining = tuple(item for item in _DIRTY_WAKERS.get(key, ()) if item is not waker)
            if remaining:
                _DIRTY_WAKERS[key] = remaining
            else:
                _DIRTY_WAKERS.pop(key, None)

    return unregister


# 函数用途: 唤醒登记在该待派发目录上的就绪索引维护车道（没有登记时什么也不做）。
def _wake_ready_dirty(inbox: Path) -> None:
    for waker in _DIRTY_WAKERS.get(str(inbox), ()):
        waker()


def _database(inbox: Path) -> Path:
    return inbox.parent.parent / "request-ready.sqlite3"


def _initialize(db: sqlite3.Connection) -> None:
    db.execute("PRAGMA journal_size_limit=1048576")
    version, = db.execute("PRAGMA user_version").fetchone()
    if version == 3:
        return
    if version in (1, 2):
        db.execute("BEGIN IMMEDIATE")
        if version == 1:
            db.execute("ALTER TABLE requests ADD pin_thread TEXT NOT NULL DEFAULT ''")
            db.execute("ALTER TABLE requests ADD pin_attempt TEXT NOT NULL DEFAULT ''")
            db.execute("ALTER TABLE requests ADD pin_epoch TEXT NOT NULL DEFAULT '0'")
        db.execute("ALTER TABLE requests ADD history_wait INTEGER")
        db.execute("CREATE INDEX requests_history_wait ON requests(name) WHERE dirty=0 AND history_wait=1")
        db.execute("PRAGMA user_version=3")
        return
    if version != 0:
        raise ValueError(f"unsupported Gateway ready schema version {version}")
    db.execute("PRAGMA auto_vacuum=INCREMENTAL")
    db.execute("""CREATE TABLE IF NOT EXISTS requests(
        name TEXT PRIMARY KEY, stamp TEXT, due REAL NOT NULL DEFAULT 0,
        rank INTEGER NOT NULL DEFAULT 1, queued REAL NOT NULL DEFAULT 0,
        conversation TEXT NOT NULL DEFAULT '', pin INTEGER NOT NULL DEFAULT 0,
        pin_thread TEXT NOT NULL DEFAULT '', pin_attempt TEXT NOT NULL DEFAULT '',
        pin_epoch TEXT NOT NULL DEFAULT '0',
        owner TEXT NOT NULL DEFAULT '',
        revision TEXT NOT NULL, dirty INTEGER NOT NULL DEFAULT 1, history_wait INTEGER)""")
    db.execute("CREATE INDEX IF NOT EXISTS requests_due ON requests(due, rank, queued, name) WHERE dirty=0")
    db.execute("""CREATE INDEX IF NOT EXISTS requests_conversation_pin
                  ON requests(conversation, rank, queued, name) WHERE dirty=0 AND pin=1""")
    db.execute("CREATE INDEX IF NOT EXISTS requests_dirty ON requests(name) WHERE dirty=1")
    db.execute("""CREATE INDEX IF NOT EXISTS requests_owner_due
                  ON requests(owner, rank, due, queued, name) WHERE dirty=0""")
    db.execute("""CREATE TABLE IF NOT EXISTS owner_heads(
        owner TEXT NOT NULL, rank INTEGER NOT NULL, name TEXT NOT NULL,
        due REAL NOT NULL, queued REAL NOT NULL, PRIMARY KEY(owner, rank))""")
    db.execute("""CREATE INDEX IF NOT EXISTS owner_heads_due
                  ON owner_heads(due, rank, queued, name)""")
    db.execute("""CREATE INDEX IF NOT EXISTS owner_heads_priority
                  ON owner_heads(rank, due, queued, name)""")
    db.execute("""CREATE TABLE IF NOT EXISTS sweep(
        id INTEGER PRIMARY KEY CHECK(id=1), stamp TEXT NOT NULL, cookie TEXT NOT NULL, complete INTEGER NOT NULL)""")
    db.execute("INSERT OR IGNORE INTO sweep VALUES(1, '', '', 0)")
    db.execute("""CREATE TABLE IF NOT EXISTS audit(
        id INTEGER PRIMARY KEY CHECK(id=1), name TEXT NOT NULL, next_at REAL NOT NULL,
        dirty_after TEXT NOT NULL)""")
    db.execute("INSERT OR IGNORE INTO audit VALUES(1, '', ?, '')", (time.time() + 30,))
    db.execute("CREATE INDEX IF NOT EXISTS requests_history_wait ON requests(name) WHERE dirty=0 AND history_wait=1")
    db.execute("PRAGMA user_version=3")


def _inbox_stamp(inbox: Path) -> str:
    info = inbox.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"invalid Gateway pending directory: {inbox}")
    return f"{info.st_dev}:{info.st_ino}:{info.st_mtime_ns}:{info.st_ctime_ns}"


def _number(value: object) -> float:
    try:
        number = float(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return 0.0 if math.isnan(number) else number


def _owner_lane(db: sqlite3.Connection, name: str) -> tuple[str, int] | None:
    return db.execute("SELECT owner, rank FROM requests WHERE name=?", (name,)).fetchone()


@dataclass
class _ReadyBatch:
    lanes: set = field(default_factory=set)
    adopted: list = field(default_factory=list)


def _refresh_owner_heads(db: sqlite3.Connection, *lanes: tuple[str, int] | None, batch=None) -> None:
    if batch is not None:
        batch.lanes.update(lanes)
        return
    for lane in dict.fromkeys(lanes):
        if lane is None or not lane[0]:
            continue
        head = db.execute("""SELECT name, due, queued FROM requests WHERE dirty=0 AND owner=? AND rank=?
                           ORDER BY due, queued, name LIMIT 1""", lane).fetchone()
        if head is None:
            db.execute("DELETE FROM owner_heads WHERE owner=? AND rank=?", lane)
        else:
            db.execute("""INSERT INTO owner_heads VALUES(?,?,?,?,?)
                       ON CONFLICT(owner,rank) DO UPDATE SET name=excluded.name,due=excluded.due,queued=excluded.queued""",
                       (*lane, *head))


def _forget(db: sqlite3.Connection, name: str, revision: str, *, batch=None) -> bool:
    previous = _owner_lane(db, name)
    deleted = db.execute("DELETE FROM requests WHERE name=? AND revision=?", (name, revision))
    if deleted.rowcount:
        _refresh_owner_heads(db, previous, batch=batch)
    return bool(deleted.rowcount)


def _history_dependency_waiting(payload: dict) -> bool:
    from .recovery import history_preparation_waiting

    return payload.get("cancel_requested") is not True and history_preparation_waiting(payload)


# LLM: S5-1：发布成功（行转为对派发可见）时同事务把请求名并入活动索引的 owner 分片，派发方看得见的待派发
#   请求一定在某个 owner 分片里；其余就绪字段与 CAS 语义不变。
# 函数用途: 按原正文计算就绪字段并按代次 CAS 发布一行，返回其到期时刻（CAS 失败返回 None）。
def _publish(db: sqlite3.Connection, path: Path, payload: dict, revision: str, stamp: str, *, terminal: bool, batch=None) -> float | None:
    from .inbox_fairness import gateway_inbox_owner
    from .recovery import GATEWAY_SAFE_RESTART_CAUSE
    from .request_worker import (
        _pending_admission_attempt_id,
        gateway_conversation_execution_identity,
        request_conversation_key,
    )

    is_recovery = str(payload.get("priority") or "").strip().lower() == "recovery" or bool(payload.get("requeued_at"))
    marker = payload.get("active_turn_recovery")
    planned = isinstance(marker, dict) and marker.get("cause") == GATEWAY_SAFE_RESTART_CAUSE
    rank = (0 if planned else 2) if is_recovery else 1
    queued = next((value for key in ("created_at", "submitted_at", "requeued_at")
                   if (value := _number(payload.get(key)))), 0.0)
    if not queued and stamp not in {"missing", "invalid"}:
        queued = int(stamp.split(":")[3]) / 1e9
    due = _number(payload.get("not_before_at"))
    history_wait = not terminal and _history_dependency_waiting(payload)
    if stamp == "invalid" or history_wait:
        due = math.inf
    elif terminal or payload.get("cancel_requested") is True:
        due = 0.0  # 已提交终态的补交及停止结算优先于原退避。
    conversation = request_conversation_key(payload)
    binding = payload.get("conversation_claim")
    claimed = (isinstance(binding, dict) and binding.get("schema_version") == "gateway_conversation_claim.v1"
               and binding.get("request_id") == path.stem and binding.get("task_id") == f"gateway:{path.stem}")
    pin = bool(conversation and (claimed or (payload.get("id") == path.stem and _pending_admission_attempt_id(payload))))
    identity = gateway_conversation_execution_identity(payload) if pin else {}
    pin_thread = str(binding.get("thread_id") or "") if claimed else ""
    pin_attempt = str(identity.get("execution_attempt_id") or "")
    pin_epoch = str(identity.get("lease_epoch") or 0)
    owner = json.dumps(gateway_inbox_owner(payload), ensure_ascii=False, separators=(",", ":"))
    previous = _owner_lane(db, path.name)
    updated = db.execute("""UPDATE requests SET stamp=?, due=?, rank=?, queued=?, conversation=?, pin=?,
                    pin_thread=?, pin_attempt=?, pin_epoch=?, owner=?, history_wait=?, dirty=0
                    WHERE name=? AND revision=?""",
               (stamp, due, rank, queued, conversation, pin, pin_thread, pin_attempt, pin_epoch,
                owner, history_wait, path.name, revision))
    if updated.rowcount:
        _refresh_owner_heads(db, previous, (owner, rank), batch=batch)
        if batch is None:
            adopt_active_request(db, path, payload)
        else:
            batch.adopted.append((path, payload))
        return due
    return None


def _defer_changed_sources(inbox: Path, applied: dict, *, deadline=None) -> set[str]:
    # 领取方始终独立核原件。外部直接投递者可不经 SQLite，二次锁外核对将变动叶留给下一拍。
    stale = {name for name, (_revision, observed_stamp, terminal) in applied.items()
             if projection_file_stamp(inbox / name) != observed_stamp
             or (terminal is not None
                 and (projection_file_stamp(inbox.parent / "terminal" / name) != "missing") != terminal)}
    if stale:
        with private_projection_connection(_database(inbox), blocking=False, deadline=deadline) as db:
            lanes = set()
            for name in stale:
                revision, observed_stamp, _terminal = applied[name]
                if observed_stamp == "missing":
                    db.execute("INSERT OR IGNORE INTO requests(name,revision) VALUES(?,?)", (name, uuid.uuid4().hex))
                else:
                    lane = _owner_lane(db, name)
                    if db.execute("""UPDATE requests SET dirty=1 WHERE name=? AND revision=? AND stamp=?""",
                                  (name, revision, observed_stamp)).rowcount:
                        lanes.add(lane)
            _refresh_owner_heads(db, *lanes)
    return stale


def _register_pending_change(db: sqlite3.Connection, path: Path, revision: str,
                             *, observe_readiness: bool = False):
    _initialize(db)
    previous_readiness = None
    if observe_readiness:
        previous = db.execute(
            "SELECT owner, rank, due, dirty FROM requests WHERE name=?", (path.name,),
        ).fetchone()
        if previous is not None:
            previous_readiness, previous = previous[2:], previous[:2]
    else:
        previous = _owner_lane(db, path.name)
    db.execute("""INSERT INTO requests(name, revision) VALUES(?, ?)
        ON CONFLICT(name) DO UPDATE SET dirty=1, revision=excluded.revision""", (path.name, revision))
    _refresh_owner_heads(db, previous)
    return previous_readiness


# LLM: S4-5d：确认失败时脏行对派发不可见，除原持久脏登记补偿外立即唤醒本进程就绪索引维护车道；其余语义不变。
#   T4-01：原写入本身抛错时脏行同样已提交、同样不可见，也立即唤醒，再原样上抛。
#   S5-1：带正文的 pending 写在同一登记事务里推进 owner 分片的规范提交前沿（登记失败原写入不进行），
#   在同一确认事务里应用（并入成员、推进已应用前沿）；确认失败时意图留下，另唤醒活动索引后台重建。
# 函数用途: 先登记变更，再执行原写入，写入后确认就绪索引并在转为就绪时通知派发。
@contextmanager
def pending_ready_change(path: Path, payload: dict | None, *, blocking: bool = True,
                         deadline: float | None = None, after_ready=None):
    """先登记变更，再执行原写入。异常或进程退出留下可恢复的登记。"""
    if path.suffix != ".json" or path.parent.parent.name != "requests" or path.parent.name not in {"pending", "terminal"}:
        yield
        return
    terminal = path.parent.name == "terminal"
    if terminal:
        path = path.parent.with_name("pending") / path.name
        payload = None
        if not path.exists():
            yield
            return
    # 原写入者在释放规范 JSON 锁后通知。仅从不可见或退避状态转为就绪才需要唤醒。
    observe_readiness = after_ready is not None and payload is not None
    db_path = _database(path.parent)
    revision = uuid.uuid4().hex
    try:
        with private_projection_connection(db_path, blocking=blocking and not terminal, deadline=deadline) as db:
            previous_readiness = _register_pending_change(
                db, path, revision, observe_readiness=observe_readiness,
            )
            intent = register_active_intent(db, path, payload) if payload is not None else None
    except _RETRYABLE:
        if not terminal:
            raise
        # 原终态的可靠写前登记由 P0 处理；派发提示失败不能阻止原终态提交。
        yield
        return
    try:
        yield
    except BaseException:
        _wake_ready_dirty(path.parent)
        raise
    # 原 canonical 结果已经提交。确认失败由持久 dirty 登记负责补偿。
    try:
        published_due = None
        stamp = projection_file_stamp(path)
        terminal_present = (projection_file_stamp(path.parent.parent / "terminal" / path.name) != "missing"
                            if payload is not None and stamp != "missing" else None)
        with private_projection_connection(db_path, blocking=blocking, deadline=deadline) as db:
            if intent is not None:
                resolve_active_intent(db, path, intent, payload)
            if stamp == "missing":
                _forget(db, path.name, revision)
            elif payload is not None:
                db.execute("INSERT OR IGNORE INTO requests(name, revision) VALUES(?,?)", (path.name, revision))
                published_due = _publish(db, path, payload, revision, stamp, terminal=bool(terminal_present))
        if _defer_changed_sources(path.parent, {path.name: (revision, stamp, terminal_present)}, deadline=deadline):
            published_due = None
            _wake_ready_dirty(path.parent)
    except _RETRYABLE:
        _log.debug("Gateway pending ready confirmation deferred for %s", path.name, exc_info=True)
        # S4-5d：脏行对派发不可见，只有维护车道能补；立即唤醒（空载退避中也是）。
        _wake_ready_dirty(path.parent)
        if intent is not None:
            wake_active_index(path.parent)
    else:
        now = time.time()
        previously_ready = previous_readiness is not None and not previous_readiness[1] and previous_readiness[0] <= now
        if observe_readiness and not previously_ready and published_due is not None and published_due <= now:
            from .request_event_hub import notify_dispatch_ready

            after_ready(notify_dispatch_ready, path.parents[2])


# LLM: S4-5d：登记失败时原样搬运，随后唤醒就绪索引维护车道补偿；登记已提交而搬运失败仍上抛，不重试搬运。
#   T4-01：登记已提交而搬运没完成（任何异常）时，请求仍在待派发目录里、它的索引行却是脏的（对派发不可见），只有维护
#   车道能补：上抛之前立即唤醒它。搬运已完成后的异常不唤醒（请求已离开待派发目录，脏行隐藏它正是对的）。
# 函数用途: 认领搬运 pending→processing：先提交脏行，再在投影写锁内 rename。
def _move_claimed_pending_request(source: Path, target: Path) -> None:
    """提交脏行后只持原投影写锁完成 rename，防止维护方重新发布旧正文。"""
    committed = moved = False
    try:
        with private_projection_connection(_database(source.parent), blocking=False) as db:
            _register_pending_change(db, source, uuid.uuid4().hex)
            db.commit()
            committed = True
            source.replace(target)
            moved = True
    except _RETRYABLE:
        if committed:
            raise  # 规范 rename 失败沿原调用方恢复，不能重试搬运。
        _log.debug("Gateway pending move deferred ready indexing for %s", source.name, exc_info=True)
        source.replace(target)
        _wake_ready_dirty(source.parent)
    finally:
        if committed and not moved:
            _wake_ready_dirty(source.parent)


# LLM: S4-5d：登记失败时搬运照常进行，搬运后唤醒就绪索引维护车道补偿；认领搬运走专用路径。
# 函数用途: 搬运一个待派发请求并登记就绪索引变化，重排队时记公平性。
def move_pending_request(source: Path, target: Path, payload: dict | None = None) -> None:
    if (source.suffix == ".json" and source.parent.name == "pending"
            and source.parent.parent.name == "requests"
            and target == source.parent.with_name("processing") / source.name):
        _move_claimed_pending_request(source, target)
        return
    path = target if target.parent.name == "pending" else source
    deferred = False
    with ExitStack() as recorded:
        try:
            recorded.enter_context(pending_ready_change(path, payload if path == target else None, blocking=False))
        except _RETRYABLE:
            deferred = True
            _log.debug("Gateway pending move deferred ready indexing for %s", path.name, exc_info=True)
        # 规范移动仍由原 T/claim 驱动；目录代次让未登记的移动可被重新发现。
        source.replace(target)
    if deferred:
        _wake_ready_dirty(path.parent)
    if (payload is not None and payload.get("id") == target.stem
            and target.parent.name == "pending" and target.parent.parent.name == "requests"
            and source.parent == target.parent.with_name("processing")):
        from .inbox_fairness import track_gateway_inbox_requeue
        from .paths import gateway_paths_from_root

        track_gateway_inbox_requeue(gateway_paths_from_root(target.parents[2]), payload)


def _observe(inbox: Path, path: Path, stamp: str) -> tuple[str, dict] | None:
    """复用调用方刚取得的读前版本，完整校验读后版本。"""
    from .io import read_json_snapshot

    if stamp in {"invalid", "missing"}:
        return stamp, {}
    report = read_json_snapshot(path, context="gateway.ready.snapshot", trusted_root=inbox.parent.parent)
    if projection_file_stamp(path) != stamp or report.lock_busy:
        return None
    return stamp, report.payload


def _valid_leaf(name: str) -> bool:
    try:
        projection_key(name)
    except ValueError:
        return False
    return True


# LLM: S4-5d：on_settled(下一次审计的墙钟时刻) 只在两处调用，都是“本域无脏、无到期”的证明：只读快路径（本目录戳的发现
#   已完成、审计未到期、无脏行、无陈旧提示、schema 当前），以及慢路径到尾（已覆盖当前目录戳、无脏行、无审计页、本片
#   没有任何改动、没有发布与延期发现）。返回值语义不变（True 表示还有剩余工作）。
# 函数用途: 维护方每轮最多发现一页、补偿一页，返回本域是否还有剩余工作。
def reconcile_ready_slice(inbox: Path, *, stale_names: tuple[str, ...] = (),
                          discovered_future=None, on_change=None, on_ready=None, on_settled=None) -> bool:
    """维护方每轮最多发现一页，补偿一页。已登记同行写者不会被旧观察覆盖。"""
    db_path = _database(inbox)
    current = _inbox_stamp(inbox)
    now = time.time()
    current_schema = False
    if db_path.exists():
        settled_at = None
        with private_projection_connection(db_path, blocking=False, read_only=True) as db:
            done, = db.execute("SELECT complete FROM sweep WHERE id=1 AND stamp=?", (current,)).fetchone() or (False,)
            audit_row = db.execute("SELECT next_at<=?, next_at FROM audit WHERE id=1", (now,)).fetchone()
            audit_due = audit_row[:1] if audit_row is not None else None
            current_schema = db.execute("PRAGMA user_version").fetchone() == (3,)
            if current_schema and not stale_names and done and audit_due == (0,) and db.execute("SELECT 1 FROM requests WHERE dirty=1 LIMIT 1").fetchone() is None:
                settled_at = float(audit_row[1])
        if settled_at is not None:
            if on_settled is not None:
                on_settled(settled_at)
            return False
    with private_projection_connection(db_path, blocking=False, read_only=current_schema) as db:
        if not current_schema:
            _initialize(db)
        sweep = db.execute("SELECT stamp, cookie, complete FROM sweep WHERE id=1").fetchone()
        audit = db.execute("SELECT name, next_at, dirty_after FROM audit WHERE id=1").fetchone()
        dirty = db.execute("SELECT name FROM requests WHERE dirty=1 AND name>? ORDER BY name LIMIT ?",
                           (audit[2], _PAGE)).fetchall()
        dirty_remain = bool(dirty or audit[2])
        audit_names = db.execute("SELECT name FROM requests WHERE name>? ORDER BY name LIMIT ?",
                                 (audit[0], _PAGE)).fetchall() if audit[1] <= now else []
    stamp, cookie, complete = sweep
    if (complete and stamp != current) or not stamp:
        stamp, cookie, complete = current, "", False
    names, next_cookie, eof = directory_page(inbox, cookie) if not complete else ((), cookie, True)
    names = tuple(dict.fromkeys((*stale_names, *(name for name, in dirty + audit_names),
                                *(name for name in names if name.endswith(".json") and _valid_leaf(name)))))
    if names:
        with private_projection_connection(db_path, blocking=False, read_only=True) as db:
            rows = {row[0]: row[1:] for row in db.execute(
                f"SELECT name, revision, stamp, dirty, history_wait FROM requests WHERE name IN ({','.join('?' for _ in names)})", names)}
        observations = {}
        for name in names:
            path = inbox / projection_key(name)
            row = rows.get(name)
            before = projection_file_stamp(path)
            if row is not None and not row[2] and row[3] is not None and row[1] == before:
                continue
            observed = _observe(inbox, path, before)
            if observed is not None:
                terminal = projection_file_stamp(inbox.parent / "terminal" / name) != "missing"
                observations[name] = (*observed, terminal)
    else:
        rows, observations = {}, {}
    deferred = []
    applied = {}
    changed = False
    ready_names = set()
    latest = _inbox_stamp(inbox)
    batch = _ReadyBatch()
    with private_projection_connection(db_path, blocking=False) as db:
        for name, (observed_stamp, payload, terminal) in observations.items():
            path = inbox / name
            old = rows.get(name)
            if old is None:
                if observed_stamp == "missing":
                    continue
                revision = uuid.uuid4().hex
                if not db.execute("INSERT OR IGNORE INTO requests(name, revision) VALUES(?,?)",
                                  (name, revision)).rowcount:
                    continue
            else:
                revision = old[0]
                # 同一个已登记写者可在两次读取间完成发表而保留 revision，因此比较整行观察。
                if not db.execute("""UPDATE requests SET dirty=1 WHERE name=? AND revision=?
                                  AND stamp IS ? AND dirty=? AND history_wait IS ?""", (name, *old)).rowcount:
                    continue
            applied[name] = (revision, observed_stamp, terminal)
            if observed_stamp == "missing":
                changed |= _forget(db, name, revision, batch=batch)
            else:
                published_due = _publish(db, path, payload, revision, observed_stamp, batch=batch, terminal=terminal)
                published = published_due is not None
                changed |= published
                if on_ready is not None and published and published_due <= now:
                    ready_names.add(name)
                if published and discovered_future is not None and old is None and _number(payload.get("not_before_at")) > now:
                    deferred.append((path, payload))
        if batch.lanes:
            _refresh_owner_heads(db, *batch.lanes)
        if batch.adopted:
            adopt_active_requests(db, batch.adopted)
        covered = eof and latest == stamp
        if eof and not covered:
            stamp, next_cookie = latest, ""
        next_audit_at = audit[1]
        if audit[1] <= now:
            next_name = audit_names[-1][0] if len(audit_names) == _PAGE else ""
            next_audit_at = now if next_name else now + 30
            db.execute("UPDATE audit SET name=?, next_at=? WHERE id=1 AND name=? AND next_at=?",
                       (next_name, next_audit_at, *audit[:2]))
            if covered and not next_name:
                db.execute("PRAGMA incremental_vacuum(8)")
        if dirty_remain:
            dirty_after = dirty[-1][0] if len(dirty) == _PAGE else ""
            db.execute("UPDATE audit SET dirty_after=? WHERE id=1 AND dirty_after=?", (dirty_after, audit[2]))
        db.execute("""UPDATE sweep SET stamp=?, cookie=?, complete=?
          WHERE id=1 AND stamp=? AND cookie=? AND complete=?""",
                   (stamp, next_cookie, covered, *sweep))
    stale = _defer_changed_sources(inbox, applied)
    if changed and on_change is not None:
        on_change()
    ready_published = bool(ready_names - stale)
    if ready_published:
        on_ready()
    for path, payload in deferred:
        if path.name not in stale:
            discovered_future(path, payload)
    remaining = not covered or dirty_remain or bool(audit_names) or bool(stale)
    if (on_settled is not None and not remaining and not changed and not ready_published and not deferred
            and not stale_names and not observations):
        on_settled(float(next_audit_at))
    return remaining


@dataclass(frozen=True)
class ReadyCursor:
    queue: tuple[float, int, float, str] | None
    owners: tuple[float, int, float, str] | None


@dataclass(frozen=True)
class ReadyConversationPin:
    conversation: str
    request_id: str
    thread_id: str
    execution_attempt_id: str
    lease_epoch: int


@dataclass(frozen=True)
class ReadySelection:
    candidates: tuple[tuple[Path, dict], ...]
    more: bool
    next_due: float | None
    cursor: ReadyCursor | None = None
    stale_names: tuple[str, ...] = ()
    blocked_names: frozenset[str] = frozenset()
    pins: tuple[ReadyConversationPin, ...] = ()


def select_ready_requests(inbox: Path, *, now: float | None = None,
                          after: ReadyCursor | None = None,
                          include_pins: bool = False) -> ReadySelection:
    """只读就绪页。发送给领取者的正文必须仍与自己的索引代次一致。"""
    current = time.time() if now is None else now
    initial = (-math.inf, -1, -math.inf, "")
    # 某一路游标为 None 表示已读完本轮，等另一条路追齐后才重新从头观察。
    bound = after.queue if after is not None else initial
    owner_bound = after.owners if after is not None else initial
    rows = []
    heads = []
    priority = []
    blocked = set()
    pins = {}
    with private_projection_connection(_database(inbox), blocking=False, read_only=True) as db:
        if bound is not None:
            rows = db.execute("""SELECT name, stamp, due, rank, queued FROM requests
              WHERE dirty=0 AND due<=? AND (due, rank, queued, name)>(?,?,?,?)
              ORDER BY due, rank, queued, name LIMIT ?""", (current, *bound, _PAGE + 1)).fetchall()
        if owner_bound is not None:
            heads = db.execute("""SELECT head.name, request.stamp, head.due, head.rank, head.queued
            FROM owner_heads AS head JOIN requests AS request ON request.name=head.name
            WHERE head.due<=? AND (head.due, head.rank, head.queued, head.name)>(?,?,?,?)
            ORDER BY head.due, head.rank, head.queued, head.name LIMIT ?""",
            (current, *owner_bound, _PAGE + 1)).fetchall()
        for rank in (0, 2):
            priority.extend(db.execute("""SELECT head.name, request.stamp, head.due, head.rank, head.queued
                FROM owner_heads AS head JOIN requests AS request ON request.name=head.name
                WHERE head.rank=? AND head.due<=? ORDER BY head.due, head.queued, head.name LIMIT 1""",
                (rank, current)))
        future, = db.execute("SELECT MIN(due) FROM requests WHERE dirty=0 AND due>?", (current,)).fetchone()
        audit_at, = db.execute("SELECT next_at FROM audit WHERE id=1").fetchone()
        wake_at = audit_at if future is None else min(future, audit_at)
        selected_by_name = {row[0]: row for row in priority}
        owners_next = _include_ready_prefix(heads, selected_by_name, capacity=_PAGE // 2)
        queue_next = _include_ready_prefix(rows, selected_by_name, capacity=_PAGE)
        selected = selected_by_name.values()
        if include_pins and selected:
            names = tuple(row[0] for row in selected)
            placeholders = ",".join("?" for _ in names)
            for name, previous, stamp, conversation, thread, attempt, epoch in db.execute(f"""
               SELECT selected.name, pin.name, pin.stamp, pin.conversation, pin.pin_thread, pin.pin_attempt, pin.pin_epoch
               FROM requests AS selected JOIN requests AS pin
               ON pin.name=(SELECT name FROM requests WHERE dirty=0 AND pin=1
                 AND conversation=selected.conversation AND conversation<>'' ORDER BY rank,queued,name LIMIT 1)
               WHERE pin.name<>selected.name AND selected.name IN ({placeholders})""", names):
                path = inbox / projection_key(previous)
                if projection_file_stamp(path) == stamp:
                    blocked.add(name)
                    pins[conversation] = ReadyConversationPin(conversation, path.stem, thread, attempt, int(epoch))
    candidates = []
    stale = []
    for name, stamp, *_ in sorted(selected, key=lambda row: (row[3], row[4], row[0])):
        path = inbox / projection_key(name)
        before = projection_file_stamp(path)
        if before != stamp:
            stale.append(name)
            continue
        observed = _observe(inbox, path, before)
        if observed is None:
            stale.append(name)
            continue
        payload = observed[1]
        # 兼容尚在审计迁移的旧投影回执，仅 canonical 同代请求决定是否仍在等待。
        if (_history_dependency_waiting(payload)
                and projection_file_stamp(inbox.parent / "terminal" / name) == "missing"):
            continue
        candidates.append((path, payload))
    cursor = ReadyCursor(queue_next, owners_next) if queue_next is not None or owners_next is not None else None
    return ReadySelection(tuple(candidates), cursor is not None or bool(stale), wake_at, cursor, tuple(stale), frozenset(blocked), tuple(pins.values()))


def waiting_history_page(inbox: Path, *, after: str = "", limit: int = 8) -> tuple[tuple[tuple[Path, dict], ...], str]:
    """只读已发表的等待区。缺库等待原写者建立投影，下轮仍重查。"""
    if type(limit) is not int or not 1 <= limit <= _PAGE:
        raise ValueError(f"等待历史的页大小必须在 1 到 {_PAGE} 之间")
    try:
        with private_projection_connection(_database(inbox), blocking=False, read_only=True) as db:
            if db.execute("PRAGMA user_version").fetchone() != (3,):
                return (), ""
            rows = db.execute("""SELECT name, stamp FROM requests
                WHERE dirty=0 AND history_wait=1 AND name>? ORDER BY name LIMIT ?""",
                              (after, limit + 1)).fetchall()
    except (FileNotFoundError, ProjectionReadUnavailableError) as error:
        if (isinstance(error, FileNotFoundError)
                or getattr(error, "reason", "") == "projection_file_missing"
                or isinstance(error.__cause__, FileNotFoundError)):
            return (), ""
        raise
    candidates = []
    for name, stamp in rows[:limit]:
        path = inbox / projection_key(name)
        observed = _observe(inbox, path, stamp)
        if observed is not None and _history_dependency_waiting(observed[1]):
            candidates.append((path, observed[1]))
    return tuple(candidates), rows[limit - 1][0] if len(rows) > limit else ""


def _include_ready_prefix(rows: list[tuple], selected: dict, *, capacity: int) -> tuple[float, int, float, str] | None:
    """只越过本页实际选中的前缀，给队列与 owner 首项都预留扫描位。"""
    previous = None
    for row in rows:
        name, _, due, rank, queued = row
        if name not in selected:
            if len(selected) >= capacity:
                return previous
            selected[name] = row
        previous = due, rank, queued, name
    return None
