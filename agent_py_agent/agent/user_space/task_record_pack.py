"""本版调度建立的监控运行任务记录（TaskLink）和它的历史成员，结算满宽限后成对打包进本户月段，读回核对后删原件。

热路径照旧写原文件。打包门、月段和修订号与每轮文件打包（turn_file_pack）同一套：已装版本已升代、无导回、
本户 K0 见证已确认才写；修订号带原 mtime、权限和摘要。一对的次序固定：两帧追加并发表 → 读回逐字节核对 →
先在线程 JSON 锁内核 inode 删成员 → 再借原转场锁、持记录 JSON 锁核 inode 删记录，最后删它的 JSON 锁。
先删成员：中途崩溃只会留下“记录在、成员已打包”，1208/1117 的 heal 只把“成员在、记录缺”的当幽灵，不会误删。

只打包带本版归属标记的记录（ThreadTaskLink.pack_origin，调度首次建链时写入，之后不改）；旧版写的、或被旧版
重写丢了标记的都留散件（主人 12-18：旧件只保证能读）。会话库有两处：户级 conversations/，和真实运行实际写的
workspace/runtime/workspaces/<scope>/conversations/ 工作区会话库；两处同一套规则，月段键是相对户根的原路径。结算证明复用运行工作区锁退役的同一组既有事实：链接已
关闭且静置满宽限、不在活动集、控制面执行态不含它、无待投 guidance/wake、调度库没有它的活动运行或待停。

读者：原件在读原件，缺失才读同一相对路径最近发表的打包修订；打包件读不了抛 OSError，不当缺失。迟到写先在
原 JSON 锁内把打包原字节放回原名（新 mtime，宽限内不会再被打包），再走原写口；新散件为准，字段不丢。
回退不导回：1208/1117 看不到已打包的记录和成员，只当不存在，不重跑、不重发。
"""
from __future__ import annotations

import errno
import hashlib
import os
import sqlite3
import time
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from ..common.json_io import (
    locked_json_path,
    terminal_json_path,
    write_private_text_file_atomic_unlocked,
)
from ..common.nofollow_fs import open_directory_beneath
from ..io.sqlite_scope import sqlite_owner_lane
from ..local_storage.cold_segment_engine import file_stamp, unlink_verified_leaf
from ..local_storage.segment_store import SegmentStore
from ..local_storage.stream_frames import SegmentError, SegmentRecord
from . import owner_state as k0
from .directory_paging import directory_page
from .turn_file_pack import (
    _HAS,
    _SEGMENT_ROOT,
    TURN_FILE_PACK_GRACE_SECONDS,
    TurnFile,
    _activated_ns,
    _Changed,
    _export_pending,
    _held_task_ids,
    _json,
    _main_granted,
    _read_leaf,
    _revision,
    _sorted_names,  # noqa: F401 发现不再全列目录；保留此名，供观察“每页列了多少名字”的审查测试替换
    parse_revision,
)

TASK_RECORD_STREAM, TASK_MEMBER_STREAM = "task_record", "task_member"
# 监控任务记录打包单页最多处理的记录/成员对数；一次维护一户只走一页。
_TASK_RECORD_PACK_PAGE_RECORDS = 16
# 监控任务记录打包单页最多检查的目录项数（含锁、旧件和跳过项），到数即带续点交还。
_TASK_RECORD_PACK_PAGE_ENTRIES = 256
# 监控任务记录打包单页发现阶段的墙钟预算（毫秒）；用尽即不再取新候选。
_TASK_RECORD_PACK_PAGE_MS = 40
# 监控任务记录打包每次向 tasks 目录物理续点领取的名字条数；领到没看完的随续点保存，下页先看。
_TASK_RECORD_PACK_LIST_ENTRIES = 32
# 见证读忙（OWNER_STATE_READ_BUSY）时，读打包件前最多再试几次；仍忙就报读不了（EAGAIN），不当缺失。
_PACKED_BUSY_RETRY_COUNT = 4
# 见证读忙时两次重试之间等多少毫秒。
_PACKED_BUSY_RETRY_MS = 25
# 监控任务记录打包一页失败（忙、门读不了等）后，本户等多久再试同一续点（秒）。
_TASK_RECORD_PACK_RETRY_SECONDS = 300
# 已打包修订原字节的进程内缓存条数上限；键含修订（带摘要），内容不变，到上限整表清空，不需失效。
_PACKED_CACHE_ENTRIES = 4096
# 一次批量查最近修订时每条 SQL 最多带的路径数。
_PACKED_LOOKUP_PATHS = 256
_TASKS = ("conversations", "tasks")
_HISTORY = ("conversations", "threads", "task_history")
_WORKSPACE_STORES = ("workspace", "runtime", "workspaces")
_packed_cache: dict = {}


def _store_parts(scope: str) -> tuple[str, ...]:
    """会话库相对户根的位置：空名是户级会话库，其余是 workspace/runtime/workspaces/<scope> 工作区会话库。"""
    return (*_WORKSPACE_STORES, scope) if scope else ()


def _locate(path: Path):
    """只认两种原相对路径：<库>/conversations/tasks/<id>.json 与 <库>/conversations/threads/task_history/<thread>/
    members/<2>/<62>.json。库是户根，或户根下 workspace/runtime/workspaces/<scope> 工作区会话库；后者的相对路径
    带这段前缀，户根取前缀之上（月段和 K0 见证都在户根）。"""
    parts = path.absolute().parts
    if len(parts) > 3 and parts[-3:-1] == _TASKS and parts[-1].endswith(".json") and not parts[-1].startswith("."):
        stream, depth = TASK_RECORD_STREAM, 3
    elif len(parts) > 7 and parts[-7:-4] == _HISTORY and parts[-3] == "members" and parts[-1].endswith(".json"):
        stream, depth = TASK_MEMBER_STREAM, 7
    else:
        return None
    if len(parts) > depth + 4 and parts[-depth - 4:-depth - 1] == _WORKSPACE_STORES:
        depth += 4
    return stream, Path(*parts[:-depth]), "/".join(parts[-depth:])


def read_packed_task_files(paths) -> dict[Path, TurnFile]:
    """同户同流的几个原路径只开一次 owner_state，返回找到的最近发表修订；打包件读不了抛 OSError。

    本户从没打包过这个流（没有对应分片目录）时只多一次 stat，不开库。"""
    groups: dict[tuple[str, Path], list[tuple[Path, str]]] = {}
    for path in map(Path, paths):
        located = _locate(path)
        if located is not None and os.path.isdir(located[1] / _SEGMENT_ROOT / "segments" / located[0]):
            groups.setdefault(located[:2], []).append((path, located[2]))
    found: dict[Path, TurnFile] = {}
    for (stream, root), items in groups.items():
        found.update(_read_packed(stream, root, items))
    return found


def _read_packed(stream, root, items):
    """在已核实的物理户见证及同一纪元的只读快照内读最近发表的修订。

    本户见证确认未发布（回退导回之后、重新升级启用之前）或还没有分片表时，月段不是当前权威：按旧版语义当作没有
    打包件，新建任务、调度领取照常进行，已打包的记录暂时看不到（与 1208/1117 相同，不剔除、不重跑）。
    见证读忙先短等重试，仍忙与库忙、坏件、摘要不符一样抛 OSError（忙为 EAGAIN），不当缺失，下次再核。"""
    found = {}
    path = items[0][0]
    try:
        with k0._owner(root) as owner:
            ticket = _witness_ticket(owner)
            if ticket is None:
                return found
            with k0._file_row_snapshot(owner, ticket) as db:
                if not k0._segment_schema_current(db):
                    return found
                store = SegmentStore(root / _SEGMENT_ROOT, db, scope=owner.key, stream=stream)
                latest = _latest_revisions(db, owner.key, stream, [relative for _, relative in items])
                for path, relative in items:
                    revision = latest.get(relative)
                    meta = parse_revision(revision) if revision is not None else None
                    if revision is None:
                        continue
                    key = (owner.key, stream, relative, revision)
                    payload = _packed_cache.get(key)
                    if payload is None:
                        payload = store.read(relative, revision).payload
                        if meta is None or hashlib.sha256(payload).hexdigest() != meta[2]:
                            raise SegmentError("segment_payload_mismatch: digest")
                        if len(_packed_cache) >= _PACKED_CACHE_ENTRIES:
                            _packed_cache.clear()
                        _packed_cache[key] = payload
                    found[path] = TurnFile(path, payload, meta[0], meta[1], True)
    except (OSError, ValueError, KeyError, sqlite3.Error, k0.OwnerStateError, SegmentError) as exc:
        busy = getattr(exc, "code", None) == "OWNER_STATE_READ_BUSY"
        raise OSError(errno.EAGAIN if busy else errno.EIO,
                      f"TASK_RECORD_PACKED_UNREADABLE: {getattr(exc, 'code', None) or type(exc).__name__}",
                      str(path)) from exc
    return found


def _witness_ticket(owner):
    """已确认发布的见证票；确认未发布返回 None。读忙短等重试，仍忙抛原 OWNER_STATE_READ_BUSY。"""
    for attempt in range(_PACKED_BUSY_RETRY_COUNT + 1):
        try:
            return k0._confirmed_file_row_ticket(owner)
        except k0.OwnerStateError as exc:
            if exc.code == "OWNER_STATE_NOT_CONFIRMED":
                return None
            if exc.code != "OWNER_STATE_READ_BUSY" or attempt == _PACKED_BUSY_RETRY_COUNT:
                raise
        time.sleep(_PACKED_BUSY_RETRY_MS / 1000)
    return None


def _latest_revisions(db, scope, stream, relatives):
    """每个相对路径最近发表的修订（同 turn_file_pack._LATEST：packed_at 最大，再比修订号），按块批量查。"""
    latest: dict[str, tuple[float, str]] = {}
    unique = list(dict.fromkeys(relatives))
    for start in range(0, len(unique), _PACKED_LOOKUP_PATHS):
        chunk = unique[start:start + _PACKED_LOOKUP_PATHS]
        marks = ",".join("?" * len(chunk))
        for relative, revision, packed_at in db.execute(
                f"SELECT id, revision, packed_at FROM segment_lookup WHERE scope=? AND kind=? AND id IN ({marks})",
                (scope, stream, *chunk)):
            if relative not in latest or (packed_at, revision) > latest[relative]:
                latest[relative] = (packed_at, revision)
    return {relative: value[1] for relative, value in latest.items()}


def restore_packed_task_record(path, *, blocking: bool = True) -> bool:
    """迟到写的前置：记录原件缺失而有打包修订时，在原 JSON 锁内把打包原字节写回原名；返回是否写回。

    写回的散件是新 mtime，宽限内不会再被打包；随后的原写口照常读改写它，新散件为准。成员不经这里：
    它们只在线程锁内由 task_history 改写，缺失时读打包件、改后写新散件即可。blocking 沿调用方的取锁方式。"""
    path = Path(path)
    located = _locate(path)
    if located is None or located[0] != TASK_RECORD_STREAM or os.path.lexists(path):
        return False
    found = read_packed_task_files((path,)).get(path)
    if found is None:
        return False
    with locked_json_path(path, blocking=blocking):
        if os.path.lexists(path):
            return False
        write_private_text_file_atomic_unlocked(path, found.data.decode("utf-8", "surrogateescape"),
                                               ensure_parent_private=False, preserve_bytes=True)
    return True


# ---- 打包 ----


@dataclass
class _Pair:
    task_id: str
    thread_id: str
    record: tuple  # (os.stat_result, bytes) 记录原件
    member_parts: tuple[str, ...]
    member: tuple | None  # 成员原件；None 表示成员已在上次中断前打包并删除，只剩记录要处理
    store: object = None  # 这一对所在的会话库（ConversationStore）
    store_parts: tuple[str, ...] = ()  # 会话库相对户根的位置（户级为空）


class _Page:
    def __init__(self, now, deadline, activated_ns):
        self.now, self.deadline, self.activated_ns = now, deadline, activated_ns
        self.entries = self.bytes = 0
        self.pairs: list[_Pair] = []
        self.orphans: list[tuple[tuple[str, ...], str]] = []  # 记录已删、JSON 锁还在（删锁前中断）的（库位置, 记录文件名）

    def full(self):
        return (len(self.pairs) >= _TASK_RECORD_PACK_PAGE_RECORDS or self.entries >= _TASK_RECORD_PACK_PAGE_ENTRIES
                or self.bytes >= k0._OWNER_STATE_MAX_BYTES or time.monotonic() >= self.deadline)


def _member_visible(record, manifest, page_rows, task_id):
    """成员须是本线程历史里一条可见、位置与已发表页槽一致的记录（同 task_history._contains_member）。"""
    from ..conversation import task_history

    if not isinstance(record, dict) or not isinstance(manifest, dict) or manifest.get("incomplete"):
        return False
    position = record.get("position")
    if (record.get("task_id") != task_id or record.get("removed") or type(position) is not int
            or not 0 <= position < manifest["count"] or record.get("copy_epoch") != manifest.get("copy_epoch")):
        return False
    offset = position % task_history.PAGE_SIZE
    return isinstance(page_rows, list) and offset < len(page_rows) and page_rows[offset] == task_id


def _pair_for(root, store, task_id, link, page):
    """读同一线程的历史索引、页和成员；成员原件缺失时只接受本户已打包且仍可见的那一份。"""
    from ..conversation import task_history

    history = task_history.history_root(store.storage.thread_path(link["thread_id"]))
    try:
        relative = history.relative_to(root).parts
    except ValueError:
        return None
    manifest = task_history._read(history, ("index.json",))
    parts = (*relative, *task_history._member_parts(task_id))
    page.entries += 3
    try:
        member = _read_leaf(root, parts[:-1], parts[-1], page.now, page.activated_ns)
    except FileNotFoundError:
        member = None
    if member is not None:
        record = _json(member[1])
    else:
        if os.path.lexists(root.joinpath(*parts)):
            return None  # 原件在但还年轻或不合格：留到下一轮。
        found = read_packed_task_files((root.joinpath(*parts),)).get(root.joinpath(*parts))
        record = _json(found.data) if found is not None else None
    if not isinstance(record, dict) or type(record.get("position")) is not int:
        return None
    rows = task_history._read(history, ("pages", f"{record['position'] // task_history.PAGE_SIZE}.json"))
    if not _member_visible(record, manifest, rows, task_id):
        return None
    return _Pair(task_id, link["thread_id"], (), parts, member)


def _names(value):
    """续点里保存的待看名字（至多一次领取的条数）。"""
    return [name for name in value if isinstance(name, str)][:_TASK_RECORD_PACK_LIST_ENTRIES] if isinstance(
        value, list) else []


def _discover(root, store, after, page, held, busy):
    """一个物理续点走完本户全部会话库：先户级会话库，再 workspace/runtime/workspaces 下逐个工作区会话库；库按目录
    物理次序，库内名字也按物理次序，不全列、不排序。只取带本版归属、已关闭、静置满宽限且结算事实齐全的一对。

    每次列目录（含没有 tasks/ 的工作区那一次探查）、实际看过的每个库名和每个名字各记一个目录项额度；额度、对数、
    字节或时间用尽即交还，领到还没看的库名和名字随续点保存，下页先看。每页至少看一项，一开页就超时也前进。旧件
    （没有本版归属）只看一眼，不打包。after 是上页续点（空即从头）；store 是户级会话库（可空，用到才开）。
    返回 (续点, 是否走完一遍)。"""
    from ..conversation.ledger_gc import THREAD_SETTLE_GRACE_SECONDS
    from ..conversation.models import TASK_LINK_PACK_ORIGIN, THREAD_TASK_LINK_INACTIVE_STATUSES
    from ..conversation.store import ConversationStore
    from .owner_maintenance import _run_task_unsettled

    state = after if isinstance(after, dict) else {}
    scope = state.get("scope") if isinstance(state.get("scope"), str) else ""
    if scope.startswith(".") or "/" in scope or "\0" in scope:
        state, scope = {}, ""  # 续点坏了：从头走一遍，不卡在这里
    position = state.get("dir") if isinstance(state.get("dir"), dict) else {}
    queue, eof = _names(state.get("queue")), state.get("eof") is True
    scopes = state.get("scopes") if isinstance(state.get("scopes"), dict) else {}
    pending, scopes_eof = _names(state.get("scope_queue")), state.get("scopes_eof") is True
    opened = {} if store is None else {"": store}
    page.entries += 1
    cutoff = page.now - THREAD_SETTLE_GRACE_SECONDS
    visited = 0
    while True:
        if visited and page.full():
            break
        want = max(1, min(_TASK_RECORD_PACK_LIST_ENTRIES, _TASK_RECORD_PACK_PAGE_ENTRIES - page.entries))
        if not queue and eof:
            # 这个库走完：换下一个工作区会话库；库名也按物理续点领取，没看的随续点保存。
            if not pending:
                if scopes_eof:
                    return {}, True
                try:
                    names, following, scopes_eof = directory_page(root, _WORKSPACE_STORES, scopes, want,
                                                                  require_dir_fd=False)
                except OSError:
                    names, following, scopes_eof = [], {}, True  # 工作区目录打不开（换成链接等）：本遍到此为止，不卡全户
                page.entries += 1
                if not names and not scopes_eof and following == scopes:
                    break  # 目录流暂时领不到：本页停在原续点，下页再来
                scopes, pending = following, list(names)
                continue
            name = pending.pop(0)
            visited += 1
            page.entries += 1
            if not name.startswith("."):
                scope, position, queue, eof = name, {}, [], False
            continue
        parts = (*_store_parts(scope), *_TASKS)
        if not queue:
            try:
                # 没有 tasks/ 的工作区：这一次打开就返回空且走完，代价同列一次空目录。
                names, following, eof = directory_page(root, parts, position, want, require_dir_fd=False)
            except OSError:
                if not scope:
                    raise
                names, following, eof = [], {}, True  # 这个工作区会话库打不开（换成链接等）：本遍跳过，不卡全户
            page.entries += 1
            if not names and not eof and following == position:
                break
            position, queue = following, list(names)
            continue
        name = queue.pop(0)
        visited += 1
        page.entries += 1
        if not name.startswith(".") and name.endswith(".json.lock"):
            if not os.path.lexists(root.joinpath(*parts, name[:-5])):
                page.orphans.append((_store_parts(scope), name[:-5]))
            continue
        if name.startswith(".") or not name.endswith(".json"):
            continue
        try:
            read = _read_leaf(root, parts, name, page.now, page.activated_ns)
        except OSError:
            read = None
        link = _json(read[1]) if read is not None else None
        task_id = name[:-5]
        if (link is None or link.get("pack_origin") != TASK_LINK_PACK_ORIGIN or link.get("task_id") != task_id
                or str(link.get("status") or "") not in THREAD_TASK_LINK_INACTIVE_STATUSES
                or not isinstance(link.get("thread_id"), str) or not link["thread_id"] or task_id in held):
            continue
        if busy is None:
            from .run_workspace_locks import scheduler_busy_run_ids

            busy = scheduler_busy_run_ids(root)
        page.entries += 4
        if task_id in busy:
            continue
        if scope not in opened:
            opened[scope] = ConversationStore(root.joinpath(*_store_parts(scope), "conversations"), initialize=False)
        here = opened[scope]
        try:
            # 结算证明按这个记录所在的会话库取；读不清（坏账、忙、身份不符）一律留散件，不影响本户其余维护。
            pair = None if _run_task_unsettled(here, task_id, cutoff) else _pair_for(root, here, task_id, link, page)
        except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error):
            pair = None
        if pair is None:
            continue
        pair.record, pair.store, pair.store_parts = read, here, _store_parts(scope)
        page.pairs.append(pair)
        page.bytes += len(read[1]) + (len(pair.member[1]) if pair.member is not None else 0)
    return {"scope": scope, "dir": position, "queue": queue, "eof": eof,
            "scopes": scopes, "scope_queue": pending, "scopes_eof": scopes_eof}, False


def _retire_member(root, store, pair):
    """线程 JSON 锁（成员唯一写者的锁）内核 inode 后删成员；成员没有自己的锁文件。"""
    with locked_json_path(store.storage.thread_path(pair.thread_id), blocking=False):
        parent = open_directory_beneath(root, pair.member_parts[:-1], require_dir_fd=True)
        try:
            unlink_verified_leaf(parent, pair.member_parts[-1], file_stamp(pair.member[0]), changed=_Changed())
        finally:
            os.close(parent)


def _retire_record(root, pair, borrow):
    """借原转场锁（在才借，不新建）、持记录 JSON 锁，核 inode 后删记录，再删它的 JSON 锁。

    转场锁只减少与进行中的停止/引导撞车；正确性靠记录 JSON 锁和写口的放回重试（store_tasks.update_task_link_file）。"""
    parts = (*pair.store_parts, *_TASKS)
    tasks = root.joinpath(*parts)
    with ExitStack() as stack:
        parent = open_directory_beneath(root, parts, require_dir_fd=True)
        stack.callback(os.close, parent)
        transition = tasks / f".{pair.task_id}.transition"
        if borrow is not None and os.path.lexists(transition.with_name(transition.name + ".lock")):
            if not stack.enter_context(borrow(parent, transition)):
                raise BlockingIOError("task transition busy")
        retire = stack.enter_context(terminal_json_path(tasks / f"{pair.task_id}.json", blocking=False))
        unlink_verified_leaf(parent, f"{pair.task_id}.json", file_stamp(pair.record[0]), changed=_Changed())
        retire()


def _write_page(root, page, borrow):
    from .local_store_short_body import _catchup_grant

    counts = {"packed": 0, "bytes": 0, "kept": 0, "locks": 0}
    with k0._owner(root) as owner:
        # 门同每轮文件打包：已装版本已升代、无导回令牌、本户 K0 见证已确认；门读不了与门关同样处理。
        try:
            ticket = _main_granted(root) and _catchup_grant(root, owner, require_ticket=True)
        except (OSError, ValueError, sqlite3.Error, k0.OwnerStateError):
            ticket = None
        if not ticket or not ticket.published:
            return {**counts, "reason": "storage_fence"}
        with sqlite_owner_lane(root), k0._state(owner, ticket, write=True, nonblocking=True) as (db, _):
            if _export_pending(db):
                return {**counts, "reason": "export_pending"}
            k0._install_file_row_step(db)
            k0._install_segment_step(db)
            db.commit()
            stores = {stream: SegmentStore(root / _SEGMENT_ROOT, db, scope=owner.key, stream=stream)
                      for stream in (TASK_RECORD_STREAM, TASK_MEMBER_STREAM)}
            os.close(open_directory_beneath(root, (_SEGMENT_ROOT,), create=True, require_dir_fd=True))
            for pair in page.pairs:
                leaves = [(TASK_RECORD_STREAM, "/".join((*pair.store_parts, *_TASKS, f"{pair.task_id}.json")),
                           pair.record)]
                if pair.member is not None:
                    leaves.insert(0, (TASK_MEMBER_STREAM, "/".join(pair.member_parts), pair.member))
                for stream, relative, (info, data) in leaves:
                    revision = _revision(info, data)
                    if db.execute(_HAS, (owner.key, stream, relative, revision)).fetchone() is None:
                        stores[stream].append(SegmentRecord(relative, revision, float(page.now), data),
                                              source_stamp=revision)
                    if stores[stream].read(relative, revision).payload != data:
                        raise SegmentError("segment_readback_failed: keep the original")
                try:
                    if pair.member is not None:
                        _retire_member(root, pair.store, pair)
                    _retire_record(root, pair, borrow)
                except (BlockingIOError, _Changed, FileNotFoundError):
                    counts["kept"] += 1
                    continue
                counts["packed"] += 1
                counts["bytes"] += sum(len(leaf[2][1]) for leaf in leaves)
            for store_parts, name in page.orphans:
                # 只收已打包记录的锁：记录在月段里、原件不在；锁正被用就留到下一轮。
                tasks = (*store_parts, *_TASKS)
                if db.execute("SELECT 1 FROM segment_lookup WHERE scope=? AND kind=? AND id=? LIMIT 1",
                              (owner.key, TASK_RECORD_STREAM, "/".join((*tasks, name)))).fetchone() is None:
                    continue
                try:
                    with terminal_json_path(root.joinpath(*tasks, name), blocking=False) as retire:
                        retire()
                except BlockingIOError:
                    continue
                counts["locks"] += 1
    return counts


def pack_task_records_slice(home, prior: dict, *, now: float, borrow=None) -> dict:
    """一次 owner 维护至多一页。返回发布到 storage_maintenance.task_record_pack 的有界状态。

    borrow 是 owner 维护传入的借原锁口（gateway_parts.io.try_existing_file_transition_at）。"""
    prior = prior if isinstance(prior, dict) else {}
    cursor = {"cursor": prior["cursor"]} if isinstance(prior.get("cursor"), dict) else {}
    activated = prior.get("activated_ns")
    if type(activated) is int and activated > 0:
        cursor["activated_ns"] = activated
    rest = prior.get("resume_at")
    if type(rest) in (int, float) and rest > now:
        return {**cursor, "resume_at": rest, "pending": False}
    root = Path(home.owner_home_dir).absolute()

    def rest_for(seconds, reason):
        return {**cursor, "resume_at": now + seconds, "pending": False, "reason": reason}

    held = _held_task_ids(home)
    if held is None:
        return rest_for(TURN_FILE_PACK_GRACE_SECONDS, "legal_hold_or_policy")
    if "activated_ns" not in cursor:
        # 启用时刻只取一次并随续点保存；还没启用的户一小时后再看，不列目录。
        try:
            activated = _activated_ns(root)
        except (OSError, ValueError, sqlite3.Error, k0.OwnerStateError):
            activated = None
        if activated is None:
            return rest_for(TURN_FILE_PACK_GRACE_SECONDS, "not_activated")
        cursor["activated_ns"] = activated
    if not root.joinpath(*_TASKS).is_dir() and not root.joinpath(*_WORKSPACE_STORES).is_dir():
        return {"activated_ns": cursor["activated_ns"], "resume_at": now + TURN_FILE_PACK_GRACE_SECONDS,
                "pending": False, "packed": 0, "bytes": 0, "kept": 0, "locks": 0}
    # 先只读发现（会话库用到才开）；有可打包的一对才在写页里核门，无件的整轮不碰运行库。
    page = _Page(now, time.monotonic() + _TASK_RECORD_PACK_PAGE_MS / 1000, cursor["activated_ns"])
    try:
        position, done = _discover(root, None, cursor.get("cursor") or {}, page, held, None)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        return rest_for(_TASK_RECORD_PACK_RETRY_SECONDS, getattr(exc, "code", None) or type(exc).__name__)
    counts = {"packed": 0, "bytes": 0, "kept": 0, "locks": 0}
    if page.pairs or page.orphans:
        try:
            counts = _write_page(root, page, borrow)
        except (OSError, ValueError, sqlite3.Error, SegmentError, k0.OwnerStateError) as exc:
            # 未核件一个都没删；短暂休息后从同一续点重来。
            return rest_for(_TASK_RECORD_PACK_RETRY_SECONDS, getattr(exc, "code", None) or type(exc).__name__)
        reason = counts.pop("reason", None)
        if reason:
            return rest_for(TURN_FILE_PACK_GRACE_SECONDS, reason)
    if done:
        # 一轮走完：续点清零，到下一次宽限后的维护才再列目录。
        return {"activated_ns": cursor["activated_ns"], "resume_at": now + TURN_FILE_PACK_GRACE_SECONDS,
                "pending": False, **counts}
    return {"activated_ns": cursor["activated_ns"], "cursor": position, "pending": True, **counts}


__all__ = [
    "TASK_MEMBER_STREAM",
    "TASK_RECORD_STREAM",
    "pack_task_records_slice",
    "read_packed_task_files",
    "restore_packed_task_record",
]
