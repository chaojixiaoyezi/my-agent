# LLM: 待办只取原审批/私卡账和当前claim，签名不是批准；原字段、秘密和ref不进入公开结果。
# 模块用途: 为生产交互域冷读取原待办，并把内部真人票据交还原提交服务。
from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
import threading
import time
from collections import OrderedDict, deque
from contextlib import closing, contextmanager
from functools import partial
from types import SimpleNamespace

from ..common.json_io import (
    locked_json_path,
    path_thread_lock,
    write_private_text_file_atomic_unlocked,
)
from ..common.nofollow_fs import (
    ManagedFileReadLimitExceeded,
    ensure_private_dir,
    open_directory_beneath,
    read_bytes_beneath,
)
from ..concurrency.lock_order import LockLevel
from ..conversation.input_dependencies import InputDependencyAccess
from ..path_access_policy import PRIVATE_INTERACTIONS_OWNER_PARTS
from ..subagents.services.persistence.service import load_subagent_task
from ..user_space.interaction_refs import verify_interaction_reference
from .contracts import resolve_read_context
from .conversations import BoundCursor, digest
from .errors import HostAPIError
from .gateway_runtime import RUNTIME_RECORD_MAX_BYTES, runtime_rows
from .interactions import (
    approval_interaction,
    approval_revision,
    check_response_scope,
    respond_approval,
)
from .schemas import PAGE_MAX_BYTES, canonical_json, strict_json, thaw

_PENDING_STATUSES = {"task_credential": "pending", "model_configuration": "active", "feishu_oauth": "pending"}
_PENDING_INDEX_DIR = ".plugin-pending"
# 插件待处理记录单页读取以及定期清理过期记录的批量上限。
_PENDING_READ_COUNT = 128


def _pending_thread(row):
    scope = row.get("scope")
    thread = row.get("thread_id") or (scope.get("thread_id") if isinstance(scope, dict) else None)
    return thread if isinstance(thread, str) and thread else None


@contextmanager
def _pending_db(root, *, write=False):
    from ..io.sqlite_pool import open_budgeted_sqlite
    from ..io.sqlite_scope import ensure_private_sqlite_beneath

    path = root / "index.sqlite3"
    identity = root.lstat()
    if not stat.S_ISDIR(identity.st_mode):
        raise OSError("私卡索引目录形态无效")
    if write:
        ensure_private_sqlite_beneath(root, (path.name,))
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise OSError("私卡索引文件形态无效")
    if os.name != "nt" and stat.S_IMODE(before.st_mode) & 0o077:
        raise OSError("私卡索引文件权限无效")
    for suffix in ("-journal", "-wal", "-shm"):
        sidecar = path.with_name(path.name + suffix)
        try:
            info = sidecar.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("私卡索引附属文件形态无效")
        if os.name != "nt" and stat.S_IMODE(info.st_mode) & 0o077:
            raise OSError("私卡索引附属文件权限无效")
    uri = path.absolute().as_uri() + ("?mode=rw" if write else "?mode=ro")
    with closing(open_budgeted_sqlite(path, uri, uri=True, timeout=0)) as db:
        current, current_root = path.lstat(), root.lstat()
        if (before.st_dev, before.st_ino, identity.st_dev, identity.st_ino) != (
                current.st_dev, current.st_ino, current_root.st_dev, current_root.st_ino):
            raise OSError("私卡索引身份已变化")
        if write:
            db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            db.execute("PRAGMA journal_size_limit=1048576")
        with db:
            yield db


def _directory_identity(directory):
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise OSError("私卡目录形态无效")
    return [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns]


def publish_pending_card(path, row, *, text=None, blocking=True):
    """原卡调用方持原记录锁。先登记不可用标记，原卡提交后原子发布路由。"""
    directory = path.parent
    if tuple(directory.parts[-len(PRIVATE_INTERACTIONS_OWNER_PARTS):]) != PRIVATE_INTERACTIONS_OWNER_PARTS:
        raise ValueError("私卡规范目录不匹配")
    index = directory / _PENDING_INDEX_DIR
    ensure_private_dir(index)
    with locked_json_path(index / ".publish", blocking=blocking, category=LockLevel.SQLITE):
        with _pending_db(index, write=True) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS cards (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL, thread TEXT NOT NULL,
                    kind TEXT NOT NULL, state TEXT NOT NULL, expiry REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS card_thread_page ON cards(thread,seq);
                CREATE INDEX IF NOT EXISTS card_expiry ON cards(expiry);
                CREATE TABLE IF NOT EXISTS coverage (
                    id INTEGER PRIMARY KEY CHECK(id=1), stamp TEXT NOT NULL, revision INTEGER NOT NULL,
                    complete INTEGER NOT NULL
                );
            """)
            metadata = db.execute("SELECT stamp,revision,complete FROM coverage WHERE id=1").fetchone()
            if metadata is None:
                # 判断旧原卡覆盖只需找到首个 JSON，正文由旧目录读口核验。
                with os.scandir(directory) as entries:
                    complete = not any(entry.name.endswith(".json") and entry.name != "key.json"
                                       for entry in entries)
                revision = 0
            else:
                complete = bool(metadata[2]) and bool(metadata[0])
                revision = metadata[1]
            db.execute("INSERT INTO coverage VALUES (1,'',?,0) ON CONFLICT(id) "
                       "DO UPDATE SET stamp='',complete=0", (revision,))
        write_private_text_file_atomic_unlocked(path, text if text is not None else canonical_json(row))
        with _pending_db(index, write=True) as db:
            thread = _pending_thread(row)
            kind, state = row.get("kind"), row.get("status")
            if kind in _PENDING_STATUSES and state == _PENDING_STATUSES[kind]:
                if thread is None:
                    complete = False
                else:
                    db.execute("INSERT INTO cards(name,thread,kind,state,expiry) VALUES (?,?,?,?,?) "
                               "ON CONFLICT(name) DO UPDATE SET thread=excluded.thread,kind=excluded.kind,"
                               "state=excluded.state,expiry=excluded.expiry",
                               (path.name, thread, kind, state, row["expires_at"]))
            else:
                db.execute("DELETE FROM cards WHERE name=?", (path.name,))
            db.execute("DELETE FROM cards WHERE seq IN (SELECT seq FROM cards WHERE expiry<=? "
                       "ORDER BY expiry LIMIT ?)", (time.time(), _PENDING_READ_COUNT))
            db.execute("UPDATE coverage SET stamp=?,revision=?,complete=? WHERE id=1",
                       (canonical_json(_directory_identity(directory)), revision + 1, int(complete)))
            if revision % _PENDING_READ_COUNT == 0:
                db.execute("PRAGMA incremental_vacuum(1)")


def _indexed_candidates(context, thread_id, after):
    directory = context.owner_home.home_dir.joinpath(*PRIVATE_INTERACTIONS_OWNER_PARTS)
    index = directory / _PENDING_INDEX_DIR
    if not (index / "index.sqlite3").exists():
        return None
    handle = path_thread_lock(index / ".publish")
    if not handle.lock.acquire(blocking=False):
        raise HostAPIError("STORE_UNAVAILABLE", 503, message="私卡索引正在提交，请稍后重试。")
    try:
        with _pending_db(index) as db:
            db.execute("BEGIN")
            meta = db.execute("SELECT stamp,revision,complete FROM coverage WHERE id=1").fetchone()
            if meta is None or not meta[0]:
                raise HostAPIError("STORE_UNAVAILABLE", 503, message="私卡提交覆盖未知，请由宿主重新核对提交后重试。")
            if not meta[2]:
                return None
            rows = db.execute("SELECT seq,name FROM cards WHERE thread=? AND seq>? "
                              "ORDER BY seq LIMIT ?", (thread_id, after, _PENDING_READ_COUNT + 1)).fetchall()
            return meta[1], rows
    except (ValueError, OSError, sqlite3.Error) as exc:
        if isinstance(exc, HostAPIError):
            raise
        raise HostAPIError("STORE_UNAVAILABLE", 503, message=
                           f"私卡索引无法校验（{type(exc).__name__}），请由宿主核验后重试。") from exc
    finally:
        handle.lock.release()


# LLM: 只能借用已存在且owner完全相同的Agent来核其活动claim，不触发pool创建，不继承其执行器。
# 函数用途: 找到原审批所需的当前已加载宿主。
def loaded_owner_agent(services, context):
    agent = services.resources.server.agent
    home = getattr(getattr(agent, "home_paths", None), "owner_home_dir", None)
    return agent if home == context.owner_home.home_dir else None


# LLM: 冷输入读取只使用原Store和子任务reader；没有quota/upsert，因此这个对象不能用来写。
# 函数用途: 建立原输入依赖的只读访问口。
def read_inputs(services, context):
    paths = services.resources.runtime_paths(context)
    return InputDependencyAccess(services.resources.store_for(context), context.identity, None,
                                partial(load_subagent_task, paths["subagent_workspace"]), None)


# LLM: MAC、原owner和原输入current都需通过；过期卡不是活待办，坏签名不泄漏其原引用。
# 函数用途: 从原私卡有界读取当前线程的安全内部交互投影。
def _read_candidate(home, inputs, row, thread_id):
    from ..gateway_parts.private_interaction_service import read_plugin_pending_input

    kind = row.get("kind")
    if (kind not in _PENDING_STATUSES or row.get("status") != _PENDING_STATUSES[kind]
            or row.get("expires_at", 0) <= time.time()):
        return None
    indexed_thread = _pending_thread(row)
    if indexed_thread is not None and indexed_thread != thread_id:
        return None
    reference = row.get("reference") or row.get("state")
    try:
        payload = verify_interaction_reference(home.root, reference, channel=row["channel"], actor_id=row["actor_id"])
    except (ValueError, KeyError, TypeError) as exc:
        raise HostAPIError("STORE_UNAVAILABLE", 503, message="待办私卡的宿主签名无效，请由宿主核验后重试。") from exc
    presentation = "presentation-" + hashlib.sha256(reference.encode()).hexdigest()[:40]
    item = read_plugin_pending_input(home.home_dir, inputs, payload, presentation_ref=presentation)
    return {**item, "payload": payload} if item is not None and item["thread_id"] == thread_id else None


def pending_inputs(services, authorized, context, thread_id, *, after=0, with_position=False):
    """旧资料未覆盖时走有总字节预算的原目录发现。"""
    home = context.owner_home
    inputs = read_inputs(services, context)
    directory = home.home_dir.joinpath(*PRIVATE_INTERACTIONS_OWNER_PARTS)
    with closing(runtime_rows(home, directory, after=after, with_position=True)) as rows:
        for position, row in rows:
            value = _read_candidate(home, inputs, row, thread_id)
            if with_position:
                yield position, value
            elif value is not None:
                yield value


class _PendingCardPageBudgetReached(Exception):
    """单条卡合法，但放进本页会超出累计读取预算。"""


def _read_indexed_cards(services, context, thread_id, refs):
    home = context.owner_home
    directory = home.home_dir.joinpath(*PRIVATE_INTERACTIONS_OWNER_PARTS).relative_to(home.root).parts
    inputs = read_inputs(services, context)
    remaining = RUNTIME_RECORD_MAX_BYTES
    for position, name in refs:
        try:
            raw = read_bytes_beneath(home.root, (*directory, name), max_bytes=remaining, require_dir_fd=True)
            if raw is None:
                yield position, None
                continue
            remaining -= len(raw)
            row = strict_json(raw, RUNTIME_RECORD_MAX_BYTES)
        except ManagedFileReadLimitExceeded as exc:
            if exc.observed_bytes <= RUNTIME_RECORD_MAX_BYTES and remaining < RUNTIME_RECORD_MAX_BYTES:
                raise _PendingCardPageBudgetReached from exc
            raise HostAPIError("STORE_UNAVAILABLE", 503, message=
                               f"私卡原记录超过 {RUNTIME_RECORD_MAX_BYTES} 字节，请由宿主核验后重试。") from exc
        except (OSError, ValueError, TypeError) as exc:
            raise HostAPIError("STORE_UNAVAILABLE", 503, message=
                               f"私卡原记录无法验证（{type(exc).__name__}），请由宿主核验后重试。") from exc
        yield position, _read_candidate(home, inputs, row, thread_id)


def _pending_source_stamp(context):
    home = context.owner_home
    directory = home.home_dir.joinpath(*PRIVATE_INTERACTIONS_OWNER_PARTS)
    try:
        descriptor = open_directory_beneath(home.root, directory.relative_to(home.root).parts)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise HostAPIError("STORE_UNAVAILABLE", 503) from exc
    try:
        info = os.fstat(descriptor)
        return [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns]
    finally:
        os.close(descriptor)


def pending_input_page(services, authorized, payload, *, visible):
    context = resolve_read_context(authorized)
    thread_id = payload["thread_id"]
    cursor = BoundCursor(services.cursors, authorized, context, {k: v for k, v in payload.items() if k != "cursor"})
    saved = cursor.decode(payload.get("cursor"))
    stamp = _pending_source_stamp(context)
    after = saved["offset"] if saved else 0
    indexed = _indexed_candidates(context, thread_id, after)
    anchor = {"source": stamp, "revision": indexed[0] if indexed else None, "view": "pending-inputs.v1"}
    if saved is not None and saved["anchor"] != anchor:
        raise HostAPIError("CURSOR_EXPIRED", 409)
    items = []
    count_limit = payload.get("limit", 50)
    # 为游标和响应信封留出余量，逐条累计公开 DTO 字节。
    remaining_bytes = PAGE_MAX_BYTES - 4096
    refs = indexed[1] if indexed is not None else None
    has_more = refs is not None and len(refs) > _PENDING_READ_COUNT
    if refs is None:
        candidates = pending_inputs(services, authorized, context, thread_id, after=after, with_position=True)
    else:
        candidates = _read_indexed_cards(services, context, thread_id, refs[:_PENDING_READ_COUNT])
    try:
        with closing(candidates) as rows:
            for count, (position, row) in enumerate(rows, 1):
                if count > _PENDING_READ_COUNT:
                    has_more = True
                    break
                item = visible(row) if row is not None else None
                if item is None:
                    after = position
                    continue
                size = len(canonical_json(item).encode("utf-8")) + 1
                if len(items) >= count_limit or size > remaining_bytes:
                    if not items:
                        raise HostAPIError("STORE_UNAVAILABLE", 503)
                    has_more = True
                    break
                items.append(item)
                after = position
                remaining_bytes -= size
    except _PendingCardPageBudgetReached:
        has_more = True
    if stamp != _pending_source_stamp(context):
        raise HostAPIError("CURSOR_EXPIRED" if saved else "STORE_UNAVAILABLE", 409 if saved else 503)
    services.revalidate(authorized)
    token = cursor.encode(anchor, after, saved["expires"] if saved else time.time() + 900) if has_more else None
    return {"items": items, "next_cursor": token, "snapshot_id": digest(anchor), "complete": not has_more,
            "load_errors": []}


# 单进程保留当前审批发现轮次的最大作用域数量，避免闲置owner累积内存。
_PENDING_DISCOVERY_CACHE_LIMIT_COUNT = 64
# 未在使用的轮次空闲超过此秒数后允许释放；重建仍从unknown开始。
_PENDING_DISCOVERY_CACHE_IDLE_SECONDS = 60.0
_pending_cache_clock = time.monotonic
_current_approval_roots = OrderedDict()
_current_approval_roots_lock = threading.RLock()


def _run_membership_stamp(index):
    revision = index.current_membership_revision()
    try:
        info = index.path.stat(follow_symlinks=False)
    except FileNotFoundError:
        from ..subagents.services.persistence.run_index import holds_no_runs

        # 未派过子代理时读到的是虚拟空索引，没有 inode；有运行痕迹的缺库不能报空。
        if holds_no_runs(index.workspace):
            return None, None, revision
        raise
    return info.st_dev, info.st_ino, revision


def _current_child_approval_roots(workspace, store, thread_id, *, deadline, scan_limit=128):
    """复用原status分页索引；跨poll推进，源变化使整个当前集合发现失效。"""
    from pathlib import Path

    from ..subagents.models import SUBAGENT_ENDED_STATUSES, SUBAGENT_TASK_STATUSES
    from ..subagents.services.persistence.run_index import SubagentRunIndex

    workspace = Path(workspace)
    if not workspace.exists():
        return set(), True
    index = SubagentRunIndex(workspace, read_only=True)
    key = str(workspace), thread_id
    if not _current_approval_roots_lock.acquire(blocking=False):
        return set(), False
    state = None
    try:
        touched = _pending_cache_clock()
        for old, value in list(_current_approval_roots.items()):
            if not value['in_use'] and touched - value['touched'] >= _PENDING_DISCOVERY_CACHE_IDLE_SECONDS:
                _current_approval_roots.pop(old)
        stamp = _run_membership_stamp(index)
        state = _current_approval_roots.get(key)
        if state is None or state['stamp'] != stamp:
            if state is None and len(_current_approval_roots) >= _PENDING_DISCOVERY_CACHE_LIMIT_COUNT:
                retired = next((old for old, value in _current_approval_roots.items() if value['complete']), None)
                if retired is None:
                    return set(), False
                _current_approval_roots.pop(retired)
            state = {'stamp': stamp, 'after': '', 'roots': set(), 'root_threads': {}, 'complete': False,
                     'touched': touched, 'in_use': False}
            _current_approval_roots[key] = state
        _current_approval_roots.move_to_end(key)
        state.update(touched=touched, in_use=True)
        # 完整缓存也须走原index覆盖/pending门；只保查找refs，不借缓存绕过canonical提交。
        if state['complete']:
            readiness = index.readiness()
            if readiness.get('complete') is not True or readiness.get('pending'):
                raise HostAPIError('STORE_UNAVAILABLE', 503)
        else:
            statuses = tuple(sorted(SUBAGENT_TASK_STATUSES - SUBAGENT_ENDED_STATUSES))
            ids, after = index.candidate_ids(statuses=statuses, after=state['after'], limit=scan_limit)
            for position, run_id in enumerate(ids):
                if time.monotonic() >= deadline:
                    state['after'] = ids[position - 1] if position else state['after']
                    return set(), False
                task = load_subagent_task(workspace, run_id)
                if task is None:
                    raise HostAPIError('STORE_UNAVAILABLE', 503)
                if task.status in SUBAGENT_ENDED_STATUSES:
                    raise HostAPIError('STORE_UNAVAILABLE', 503)
                root = str(task.root_id or '')
                if root not in state['root_threads']:
                    link, error = store.tasks.load_report(root)
                    if error is not None or link is None:
                        raise HostAPIError('STORE_UNAVAILABLE', 503)
                    state['root_threads'][root] = link.thread_id
                if state['root_threads'][root] == thread_id:
                    state['roots'].add(root)
                state['after'] = run_id
            state['after'] = after
            state['complete'] = not after
        if stamp != _run_membership_stamp(index):
            _current_approval_roots.pop(key, None)
            return set(), False
        return set(state['roots']) if state['complete'] else set(), state['complete']
    finally:
        if state is not None:
            state.update(touched=_pending_cache_clock(), in_use=False)
        # pending/忙只是当前不可用；保留游标，下一拍先核持久成员代次再决定能否续用。
        _current_approval_roots_lock.release()


_approval_root_rounds = OrderedDict()
_approval_root_rounds_lock = threading.RLock()


def _approval_round(store, thread_id, roots):
    key = str(store.storage.root), thread_id
    with _approval_root_rounds_lock:
        touched = _pending_cache_clock()
        for old, value in list(_approval_root_rounds.items()):
            if touched - value['touched'] < _PENDING_DISCOVERY_CACHE_IDLE_SECONDS:
                continue
            if value['lock'].acquire(blocking=False):
                try:
                    _approval_root_rounds.pop(old)
                finally:
                    value['lock'].release()
        state = _approval_root_rounds.get(key)
        if state is None or state['roots'] != roots:
            if state is None and len(_approval_root_rounds) >= _PENDING_DISCOVERY_CACHE_LIMIT_COUNT:
                # 不逐出未完成轮次，保住已开始owner的公平进展；完成轮次可随时冷重建。
                retired = next((old for old, value in _approval_root_rounds.items() if not value['queue'] and not value['lock'].locked()), None)
                if retired is None:
                    raise HostAPIError('STORE_UNAVAILABLE', 503)
                _approval_root_rounds.pop(retired)
            state = {'roots': roots, 'queue': deque(roots), 'refs': {}, 'stamps': {}, 'lock': threading.Lock(),
                     'touched': touched}
            _approval_root_rounds[key] = state
        _approval_root_rounds.move_to_end(key)
        state['touched'] = touched
        return state


def _pending_approval_round(agent, store, thread_id, roots, *, deadline):
    from ..conversation.agent_tool_approval import (
        _approval_directory_stamp,
        _approval_root_for_store,
        _strict_pending_approval,
        list_pending_agent_tool_approvals_report,
    )

    state = _approval_round(store, thread_id, roots)
    if not state['lock'].acquire(blocking=False):
        raise HostAPIError('STORE_UNAVAILABLE', 503)
    try:
        remaining, visited = 128, 0
        while state['queue'] and remaining > 0 and visited < 128 and time.monotonic() < deadline:
            root = state['queue'][0]
            progress = {}
            _rows, complete = list_pending_agent_tool_approvals_report(
                agent, root_task_id=root, deadline=deadline, scan_limit=remaining, scan_progress=progress)
            remaining -= progress.get('entries', 0)
            if not complete:
                break
            state['refs'][root] = progress['references']
            state['stamps'][root] = progress['source_stamp']
            state['queue'].popleft()
            visited += 1
        if state['queue']:
            raise HostAPIError('STORE_UNAVAILABLE', 503)
        changed = [root for root in roots if state['stamps'][root] != _approval_directory_stamp(_approval_root_for_store(store, root))]
        if changed:
            state['queue'].extend(changed)
            raise HostAPIError('STORE_UNAVAILABLE', 503)
        # 输出工作只随当前pending数量增长；扫描历史的128预算不截断owner的有效结果。
        rows = []
        for root in roots:
            for path in state['refs'][root]:
                row = _strict_pending_approval(agent, root, path)
                if row is not None:
                    rows.append(row)
        if any(state['stamps'][root] != _approval_directory_stamp(_approval_root_for_store(store, root)) for root in roots):
            state['queue'].extend(root for root in roots if root not in state['queue'])
            raise HostAPIError('STORE_UNAVAILABLE', 503)
        return rows
    finally:
        state['touched'] = _pending_cache_clock()
        state['lock'].release()


# LLM: 原TaskLink确定审批根；无加载主体且确有审批记录时无法核当前claim，应明确不可用而非伪空。
# 函数用途: 汇合准确线程的原审批和原输入元数据。
def pending_interactions(services, authorized, thread_id, *, include_inputs=True):
    from ..conversation.task_promotion import conversation_thread_execution_state

    context = resolve_read_context(authorized)
    store = services.resources.store_for(context)
    deadline = time.monotonic() + 1.5
    try:
        tasks, errors = store.tasks.active_report(thread_id)
        execution = conversation_thread_execution_state(store, thread_id)
        if errors or execution.get('state_available') is not True:
            raise HostAPIError('STORE_UNAVAILABLE', 503)
        roots = {task.task_id for task in tasks}
        for task_id in execution.get('running_task_ids') or []:
            link, error = store.tasks.link_report(thread_id, task_id)
            if error is not None:
                raise HostAPIError('STORE_UNAVAILABLE', 503)
            if link is not None:
                roots.add(link.task_id)
        paths = services.resources.runtime_paths(context)
        children, complete = _current_child_approval_roots(paths['subagent_workspace'], store, thread_id, deadline=deadline)
        if not complete:
            raise HostAPIError('STORE_UNAVAILABLE', 503)
        roots.update(children)
        result = list(pending_inputs(services, authorized, context, thread_id)) if include_inputs else []
        agent = loaded_owner_agent(services, context)
        permitted = []
        for root in sorted(roots):
            link, error = store.tasks.link_report(thread_id, root)
            if error is not None or link is None:
                raise HostAPIError('STORE_UNAVAILABLE', 503)
            if services.allows(authorized, 'task', root):
                permitted.append(root)
        if agent is None:
            from ..common.nofollow_fs import open_directory_beneath
            for root in permitted:
                try:
                    descriptor = open_directory_beneath(store.storage.root, ('subagent_tool_approvals', root))
                except FileNotFoundError:
                    continue
                try:
                    with os.scandir(descriptor) as entries:
                        if next(entries, None) is not None:
                            raise HostAPIError('HOST_NOT_READY', 503)
                finally:
                    os.close(descriptor)
            return result
        pending = _pending_approval_round(agent, store, thread_id, tuple(permitted), deadline=deadline)
        for item in pending:
            reference = 'approval-' + hashlib.sha256(str(item['request']['permission_id']).encode()).hexdigest()[:40]
            result.append(approval_interaction(agent, item, reference))
        return result
    except HostAPIError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        raise HostAPIError('STORE_UNAVAILABLE', 503) from None


# LLM: 公开插件调用不能直接进入本口；只有ResponseTickets的已认证冻结HumanResponse可到这里。
# 函数用途: 提交当前owner原审批或私卡的准确真人决定。
def respond_interaction(services, authorized, ticket):
    context = resolve_read_context(authorized)
    agent = loaded_owner_agent(services, context)
    if agent is None:
        raise HostAPIError("HOST_NOT_READY", 503)
    if ticket.interaction["kind"] == "tool_approval":
        return respond_approval(services, agent, authorized, ticket)
    from ..capability.runtime_config_reload import deployment_capability_config
    from ..conversation.input_dependencies import input_dependency_owner_resources
    from ..gateway_parts.private_interaction_service import execute_plugin_input
    from ..user_space.owner_resolver import home_paths_with_owner
    from ..user_space.task_credential_forms import CredentialFormValidationError
    resources = services.resources
    paths = resources.runtime_paths(context)
    inputs, repo = input_dependency_owner_resources(resources.store_for(context), context.identity,
        owner_home=context.owner_home.home_dir, subagent_workspace=paths["subagent_workspace"], commit=None, blocking=True)
    entered = False

    # LLM: guard由原卡锁内调用，不能在提交前假装CAS已经通过。
    # 函数用途: 在原写门内再次核当前来源及原卡版本。
    def guard(row):
        nonlocal entered
        if inputs.owner != authorized.effective_owner:
            raise HostAPIError("TARGET_DENIED", 403)
        check_response_scope(services, inputs.store, authorized, ticket)
        if approval_revision(row) != ticket.revision:
            raise HostAPIError("REVISION_CONFLICT", 409)
        entered = True

    try:
        native = SimpleNamespace(base=agent, inputs=inputs,
            home_paths=home_paths_with_owner(agent.home_paths, context.owner_home),
            capability=deployment_capability_config(agent.home_paths))
        try:
            result = execute_plugin_input(native, thaw(ticket.interaction["payload"]), thaw(ticket.decision_payload),
                                          thaw(ticket.human_identity), guard)
        except CredentialFormValidationError:
            raise HostAPIError("INVALID_ARGUMENT", 400) from None
        if not entered or result.get("ok") is not True:
            raise HostAPIError("OUTCOME_UNKNOWN", 503, "unknown")
        return "cancelled" if ticket.decision_payload.get("decision") == "cancel" else "submitted"
    finally:
        repo.close()
