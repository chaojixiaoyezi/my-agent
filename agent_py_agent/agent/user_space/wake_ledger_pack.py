"""新版调度轮次（监控等定时任务）的唤醒两份账结算后由 owner 维护打包进本户月段；读回核对后才删原件及两把锁。

两份账：已处理信封 conversations/wake_queue/handled/<wake>.json 与去重发布记录
conversations/wake_queue/dedupe/<thread>.scheduler-run_<run>.json，各带一把同名 .lock，每轮 4 个散件。
会话库有两处：户级 conversations/，以及工作区会话库 workspace/runtime/workspaces/<工作区>/conversations/
（SimpleAgent 真实路径的监控轮次都记在这里）。两处同样处理，打包件的相对路径带各自的前缀。
轮次已离开调度库（终态已入历史、无待停）、唤醒已处理满宽限后，按固定次序处理一对：追加帧 → 发表定位 →
读回逐字节核对 → 持原发布门与原锁、核 inode 后先删去重记录、再删已处理信封（与原 14 天规则同序），
最后删两把锁。任一步中断只留原件或已核的打包件；重跑按 (相对路径, 修订) 幂等，不重复追加。

只打包本版发布的调度唤醒：信号元数据带本版归属标记（scheduler.service.WAKE_LEDGER_PACK_ORIGIN_KEY），
发布时冻结，两份账同值。旧版写的、回退期间旧版发布的唤醒没有标记，永远留散件，归原 14 天规则
（主人 12-18：旧件只保证能读，从更新开始精简）。

读者：store_wake_publication 的身份与回执读口在原件缺失时读同一相对路径最新打包的版本，打包件读不了与
原件坏账同样报错。打包件随本流的段留存回收：段内最新一条打包满 14 天后整段退役，不留逐轮文件。
回退不导回：1208/1117 看不到已打包的两份账，与它们自己的 14 天规则成对删掉后的状态相同；它们只为排队中
的轮次发布这类键，已结算轮次不再发布，所以不重跑、不重发。
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import sqlite3
import stat
import time
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from ..common.json_io import terminal_json_path
from ..common.nofollow_fs import open_directory_beneath
from ..io.sqlite_scope import sqlite_owner_lane
from ..local_storage.cold_segment_engine import file_stamp, unlink_verified_leaf
from ..local_storage.segment_store import SegmentStore
from ..local_storage.stream_frames import SegmentError, SegmentRecord
from . import owner_state as k0

WAKE_LEDGER_STREAM = "wake_ledger"
# 唤醒已处理后，再等多久才由 owner 维护打包进本户月段并删除两份账及其锁（秒）。
WAKE_LEDGER_PACK_GRACE_SECONDS = 3600
# 单页最多打包的轮次数（每轮一对，每对两次追加与两次删除，各自落盘）；一次维护一户只走一页，页小以压住单拍耗时。
_WAKE_LEDGER_PAGE_PAIR_COUNT = 6
# 单页最多检查的目录项数（含锁、旧存量和跳过项），到数即带续点交还。
_WAKE_LEDGER_PAGE_ENTRIES = 1024
# 单页发现阶段的墙钟预算（毫秒）；用尽即不再取新文件。
_WAKE_LEDGER_PAGE_MS = 40
# 发现阶段每次按目录物理续点读取的目录项数；每页至少看完一批才看时限，一页写满时本批没看的名字随续点留给下一页。
_WAKE_LEDGER_DISCOVERY_BATCH_COUNT = 32
# 一页失败（忙、身份变化、门未开等）后，本户等多久再试同一续点（秒）。
_WAKE_LEDGER_RETRY_SECONDS = 300
# 单份账原件的读取上限（字节）；更大的留在原处。
_WAKE_LEDGER_RECORD_MAX_BYTES = 1 << 20
# 与原件的 14 天规则同值（conversation.store_ledger_retention.HANDLED_WAKE_RETENTION_DAYS），测试核对两者相等。
# 打包件的段留存（秒）：段内最新一条打包满这么久，整段退役。
_WAKE_LEDGER_RETENTION_SECONDS = 14 * 86400

_SEGMENT_ROOT = "archive"
_QUEUE = ("conversations", "wake_queue")
# 工作区会话库所在目录（user_space.runtime_paths 的默认布局）：每个工作区一个 <名>/conversations。
_WORKSPACES = ("workspace", "runtime", "workspaces")
_HANDLED = (*_QUEUE, "handled")
_DEDUPE = (*_QUEUE, "dedupe")
_KEY_STEM = ".scheduler-run_"
_HAS = "SELECT 1 FROM segment_lookup WHERE scope=? AND kind=? AND id=? AND revision=?"
_EXPIRED = ("SELECT segment FROM segment_catalog WHERE scope=? AND stream=? AND state IN ('open','closed','retiring')"
            " AND retire_after IS NOT NULL AND max_time IS NOT NULL AND MAX(retire_after, max_time + ?) <= ?"
            " ORDER BY segment LIMIT 1")


def _locate(path):
    """只认会话库 wake_queue 的已处理信封与调度轮次去重记录（户级 conversations/，或工作区会话库
    workspace/runtime/workspaces/<工作区>/conversations/）；返回 (owner 根, 相对路径)。"""
    parts = Path(path).absolute().parts
    if (len(parts) > 5 and parts[-4:-2] == _QUEUE and parts[-2] in ("handled", "dedupe")
            and parts[-1].endswith(".json") and (parts[-2] == "handled" or _KEY_STEM in parts[-1])):
        cut = -8 if len(parts) > 9 and parts[-8:-5] == _WORKSPACES else -4
        return Path(*parts[:cut]), "/".join(parts[cut:])
    return None


def _packed(db, root, scope, relative):
    store = SegmentStore(root / _SEGMENT_ROOT, db, scope=scope, stream=WAKE_LEDGER_STREAM)
    revision = store.latest_revision(relative)
    if revision is None:
        return None
    from .turn_file_pack import parse_revision

    try:
        record = store.read(relative, revision)
    except KeyError:
        return None  # 同一页里整段刚满期退役：与原件被 14 天规则删掉一样，按没有处理。
    meta = parse_revision(revision)
    if meta is None or hashlib.sha256(record.payload).hexdigest() != meta[2]:
        raise SegmentError("segment_payload_mismatch: digest")
    return record.payload


def read_packed_wake_record(path: str | Path) -> bytes | None:
    """原件缺失时的回退：本户 owner_state 快照里同一相对路径最新打包的原字节；没有返回 None，读不了抛 OSError。

    不是这两类账的路径、或本户从没打包过本流时只多一次 stat，不开 owner_state。"""
    located = _locate(path)
    if located is None:
        return None
    root, relative = located
    if not os.path.isdir(root / _SEGMENT_ROOT / "segments" / WAKE_LEDGER_STREAM):
        return None
    try:
        with k0._owner(root) as owner:
            ticket = k0._confirmed_file_row_ticket(owner)
            with k0._file_row_snapshot(owner, ticket, blocking=False) as db:
                if not k0._segment_schema_current(db):
                    raise k0.OwnerStateError("OWNER_STATE_FR_SCHEMA_REQUIRED")
                return _packed(db, root, owner.key, relative)
    except (OSError, ValueError, KeyError, sqlite3.Error, k0.OwnerStateError, SegmentError) as exc:
        raise OSError(errno.EIO, f"WAKE_LEDGER_PACKED_UNREADABLE: {type(exc).__name__}", str(path)) from exc


# ---- 打包 ----


@dataclass
class _Leaf:
    parts: tuple[str, ...]
    name: str
    info: os.stat_result | None = None
    data: bytes = b""

    @property
    def relative(self) -> str:
        return "/".join((*self.parts, self.name))


@dataclass
class _Pair:
    signal: object
    handled: _Leaf
    dedupe: _Leaf  # info 为 None：原件已在上次中断前删掉，写页内须核到同一份打包件


def _read_leaf(root, parts, name):
    """no-follow 读一个单链接普通文件；不存在返回 None，形状、大小或读取前后身份不符抛 _Changed。"""
    parent = open_directory_beneath(root, parts, require_dir_fd=True)
    try:
        try:
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _WAKE_LEDGER_RECORD_MAX_BYTES:
            raise _Changed(errno.EINVAL, "wake ledger leaf is not a small private file", name)
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), dir_fd=parent)
        with os.fdopen(fd, "rb") as handle:
            before = os.fstat(handle.fileno())
            data = handle.read(_WAKE_LEDGER_RECORD_MAX_BYTES + 1)
            after = os.fstat(handle.fileno())
    finally:
        os.close(parent)
    if file_stamp(before) != file_stamp(after) or file_stamp(before) != file_stamp(info) or len(data) != info.st_size:
        raise _Changed(errno.EAGAIN, "wake ledger leaf changed while read", name)
    return before, data


def _json(data):
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _new_scheduler_wake(payload, name):
    """已处理的本版调度轮次唤醒（带归属标记、文件名即信号 ID）；其它一律 None，留给原规则。"""
    from ..conversation.models import WakeSignal
    from ..scheduler.service import (
        WAKE_LEDGER_PACK_ORIGIN,
        WAKE_LEDGER_PACK_ORIGIN_KEY,
        is_scheduler_run_wake,
    )

    if payload is None:
        return None
    try:
        signal = WakeSignal.from_dict(payload)
    except (ValueError, TypeError, KeyError, OverflowError):
        return None
    metadata = signal.metadata if isinstance(signal.metadata, dict) else {}
    handled_at = payload.get("handled_at")
    if (signal.status != "handled" or f"{signal.wake_signal_id}.json" != name or not signal.thread_id
            or not is_scheduler_run_wake(signal) or metadata.get(WAKE_LEDGER_PACK_ORIGIN_KEY) != WAKE_LEDGER_PACK_ORIGIN
            or type(handled_at) not in (int, float) or not 0 < handled_at < float("inf")):
        return None
    return signal


def _dedupe_matches(data, signal):
    """去重记录须是同一代已发布的 v2 记录、非 retain_handled，且冻结信号与已处理信封除处理字段外一致。"""
    from ..conversation.store_wake_publication import _frozen_pair, _stable_signal
    from ..runtime_errors import DataCorruptionError

    record = _json(data)
    if record is None or record.get("schema_version") != "wake_dedupe.v2" or record.get("phase") != "published":
        return False
    try:
        _, frozen = _frozen_pair(record, signal.thread_id, signal.dedupe_key)
    except (DataCorruptionError, ValueError, TypeError, KeyError):
        return False
    return (record.get("retain_handled") is False and frozen.wake_signal_id == signal.wake_signal_id
            and _stable_signal(frozen) == _stable_signal(signal))


class _Changed(OSError):
    """原件在发现后被改写、替换或形状不符；保留原件，下一轮按新修订再看。"""


class _Page:
    def __init__(self, root, now, deadline, activated_ns, held):
        self.root, self.now, self.deadline, self.activated_ns, self.held = root, now, deadline, activated_ns, held
        self.entries = self.bytes = 0
        self.items: list[_Pair] = []
        self.orphans: list[tuple[tuple[str, ...], str]] = []
        self.pre: tuple[str, ...] = ()  # 正在扫的会话库前缀：户级为空，工作区库为 workspace/runtime/workspaces/<名>
        self._busy = None

    def capped(self):
        return len(self.items) >= _WAKE_LEDGER_PAGE_PAIR_COUNT or self.bytes >= k0._OWNER_STATE_MAX_BYTES

    def full(self):
        return self.capped() or self.entries >= _WAKE_LEDGER_PAGE_ENTRIES or time.monotonic() >= self.deadline

    def busy(self):
        """调度库仍持有的轮次（活动或待停）；读不了返回 None，本页不打包。每页最多读一次。"""
        if self._busy is None:
            from .run_workspace_locks import scheduler_busy_run_ids

            try:
                self._busy = scheduler_busy_run_ids(self.root)
            except (OSError, ValueError):
                self._busy = False
        return self._busy if self._busy is not False else None


def _candidate(page, name):
    root, now = page.root, page.now
    handled, queue = (*page.pre, *_HANDLED), (*page.pre, *_QUEUE)
    try:
        info = os.stat(root.joinpath(*handled, name), follow_symlinks=False)
    except OSError:
        return None
    # 启用前写的信封只有旧存量（旧版写的或本版启用前发布的），只 stat 不读；放行只看信号里的归属标记。
    if (type(page.activated_ns) is not int or info.st_mtime_ns <= page.activated_ns
            or info.st_mtime_ns > (now - WAKE_LEDGER_PACK_GRACE_SECONDS) * 1e9):
        return None
    try:
        read = _read_leaf(root, handled, name)
    except OSError:
        return None
    if read is None:
        return None
    page.entries += 1
    signal = _new_scheduler_wake(_json(read[1]), name)
    if (signal is None or signal.handled_at > now - WAKE_LEDGER_PACK_GRACE_SECONDS
            or signal.root_task_id in page.held):
        return None
    busy = page.busy()
    if busy is None or signal.root_task_id in busy or signal.wake_signal_id in busy:
        return None
    for kind in ("urgent", "normal"):
        if os.path.lexists(root.joinpath(*queue, kind, name)):
            return None
    from ..conversation.store_io import safe_file_stem

    dedupe = _Leaf((*page.pre, *_DEDUPE), f"{safe_file_stem(signal.thread_id)}.{safe_file_stem(signal.dedupe_key)}.json")
    try:
        found = _read_leaf(root, dedupe.parts, dedupe.name)
    except OSError:
        return None
    page.entries += 1
    if found is not None:
        if not _dedupe_matches(found[1], signal):
            return None
        dedupe.info, dedupe.data = found
    return _Pair(signal, _Leaf(handled, name, *read), dedupe)


def _after_activation(path, activated_ns):
    try:
        return type(activated_ns) is int and os.stat(path, follow_symlinks=False).st_mtime_ns > activated_ns
    except OSError:
        return False


def _ledger_name(name):
    return (type(name) is str and name.endswith((".json", ".json.lock")) and "/" not in name and "\0" not in name
            and len(os.fsencode(name)) <= 255)


def _next_batch(page, at, parts=_HANDLED, count=_WAKE_LEDGER_DISCOVERY_BATCH_COUNT):
    """按目录物理续点取下一批名字（不排序、不先列全目录）。"""
    from .directory_paging import directory_page

    try:
        names, at, complete = directory_page(page.root, parts, at, count, require_dir_fd=False)
    except ValueError:
        # 续点读不懂（坏了或是别的格式）：从头开一轮，不在坏续点上原地打转。
        names, at, complete = directory_page(page.root, parts, {}, count, require_dir_fd=False)
    # 读一次目录记 1，读到但不可用的目录项也记；可用的名字在逐个查看时各记 1。
    scanned = at.get("last_scanned") if isinstance(at, dict) else None
    scanned = scanned if type(scanned) is int and scanned >= len(names) else len(names)
    page.entries += 1 + scanned - len(names)
    return list(names), at, complete, scanned


def _discover(page, walk):
    """先扫户级会话库，再按目录物理续点一个一个扫工作区会话库；返回 (续点, 是否扫完)。续点在单库续点之外记
    space（当前库，户级为空串）与 spaces（工作区目录续点）。一个库扫完就先取下一个库：没有了即一轮扫完；本页已满
    时续点停在新库开头，所以每页都往前走。取库时目录一项也没读到（可移植枚举让路）记 next，下一页不重扫本库。"""
    walk = walk if isinstance(walk, dict) else {}
    space, spaces = walk.get("space", ""), walk.get("spaces", {})
    skip = walk.get("next") is True
    inner = {} if skip else walk
    while True:
        if not skip:
            page.pre = (*_WORKSPACES, space) if space else ()
            inner, done = _discover_store(page, inner)
            if not done:
                return {**inner, "space": space, "spaces": spaces}, False
        names, spaces, complete, scanned = _next_batch(page, spaces, _WORKSPACES, 1)
        if names:
            space, inner, skip = names[0], {}, False
            if page.full():
                return {"space": space, "spaces": spaces}, False
        elif complete:
            return {}, True
        elif not scanned or page.full():
            return {"space": space, "spaces": spaces, "next": True}, False
        else:
            skip = True


def _discover_store(page, walk):
    """一个会话库（page.pre）的已处理目录按目录物理续点分批续扫；返回 (续点, 是否扫完)，续点为
    {"at": 目录续点, "left": 本批没看的名字}。每页至少看完一批才看时限和目录项额度，所以过了预算续点也往前走；
    一页写满时，本批还没看的名字随续点交给下一页，不丢也不重看。"""
    handled = (*page.pre, *_HANDLED)
    directory = page.root.joinpath(*handled)
    walk = walk if isinstance(walk, dict) else {}
    at = walk.get("at") if isinstance(walk.get("at"), dict) else {}
    left = walk.get("left") if isinstance(walk.get("left"), list) else []
    names = [name for name in left[:_WAKE_LEDGER_DISCOVERY_BATCH_COUNT] if _ledger_name(name)]
    complete, seen = False, 0
    while True:
        if not names:
            if complete:
                return {}, True
            if seen >= _WAKE_LEDGER_DISCOVERY_BATCH_COUNT and page.full():
                return {"at": at}, False
            names, at, complete, scanned = _next_batch(page, at, handled)
            if not (scanned or complete):
                return {"at": at}, False  # 这次一项也没读到（如可移植枚举让路）：带续点交还，不原地空转
            seen += scanned - len(names)
            continue
        if page.capped() or (seen >= _WAKE_LEDGER_DISCOVERY_BATCH_COUNT and page.full()):
            return {"at": at, "left": names}, False
        name = names.pop(0)
        seen += 1
        page.entries += 1
        if name.endswith(".json.lock"):
            body = name[:-5]
            # 只收启用后留下的锁：旧存量的孤锁归原 24 小时孤锁回收，不为它们逐轮开写门。
            if not os.path.lexists(directory / body) and _after_activation(directory / name, page.activated_ns):
                page.orphans.append((page.pre, body))
        elif name.endswith(".json"):
            item = _candidate(page, name)
            if item is not None:
                size = len(item.handled.data) + len(item.dedupe.data)
                if page.items and page.bytes + size > k0._OWNER_STATE_MAX_BYTES:
                    return {"at": at, "left": [name, *names]}, False
                page.items.append(item)
                page.bytes += size


def _retire_leaf(root, leaf, *, packed_stamp):
    """持原锁、核同一 inode 后删原件；原件不在时删锁。packed_stamp 为 None 只收锁。"""
    path = root.joinpath(*leaf.parts, leaf.name)
    with ExitStack() as stack:
        retire = stack.enter_context(terminal_json_path(path, blocking=False))
        parent = open_directory_beneath(root, leaf.parts, require_dir_fd=True)
        stack.callback(os.close, parent)
        if packed_stamp is not None:
            unlink_verified_leaf(parent, leaf.name, packed_stamp, changed=_Changed())
        try:
            os.stat(leaf.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            retire()


def _pack_leaf(db, store, scope, leaf, now):
    from .turn_file_pack import _revision

    revision = _revision(leaf.info, leaf.data)
    if db.execute(_HAS, (scope, WAKE_LEDGER_STREAM, leaf.relative, revision)).fetchone() is None:
        store.append(SegmentRecord(leaf.relative, revision, float(now), leaf.data), source_stamp=revision)
    if store.read(leaf.relative, revision).payload != leaf.data:
        raise SegmentError("segment_readback_failed: keep the original")


def _pack_pair(db, store, scope, storage, root, pair, now):
    """先两份都进段并读回；再在原发布门内按原 14 天规则的次序删：去重记录、已处理信封，各自随后收锁。"""
    from ..conversation.store_wake_publication import (
        remove_task_locator,
        signal_responsibility_guard,
    )

    if pair.dedupe.info is not None:
        _pack_leaf(db, store, scope, pair.dedupe, now)
    else:
        packed = _packed(db, root, scope, pair.dedupe.relative)
        if packed is None or not _dedupe_matches(packed, pair.signal):
            # 两处都找不到同一代去重记录：不是本步留下的状态，已处理信封留给原规则。
            raise _Changed(errno.ENOENT, "packed dedupe record is missing", pair.dedupe.name)
    _pack_leaf(db, store, scope, pair.handled, now)
    with signal_responsibility_guard(storage, pair.signal, blocking=False):
        # 同原 14 天规则：删原件前补做被打断的去定位，段退役后也不会留下指向空处的根定位；库忙保留原件。
        remove_task_locator(storage, pair.signal, blocking=False)
        stamp = None if pair.dedupe.info is None else file_stamp(pair.dedupe.info)
        _retire_leaf(root, pair.dedupe, packed_stamp=stamp)
        _retire_leaf(root, pair.handled, packed_stamp=file_stamp(pair.handled.info))


def _retire_orphan(db, store, scope, root, pre, name):
    """已处理信封已删、锁还在（上次在收锁前中断）：确有打包件才收它和同一代去重记录留下的锁。"""
    handled = _Leaf((*pre, *_HANDLED), name)
    data = _packed(db, root, scope, handled.relative)
    signal = _new_scheduler_wake(_json(data), name) if data is not None else None
    if signal is None:
        return 0
    from ..conversation.store_io import safe_file_stem

    dedupe = _Leaf((*pre, *_DEDUPE), f"{safe_file_stem(signal.thread_id)}.{safe_file_stem(signal.dedupe_key)}.json")
    retired = 0
    for leaf in (dedupe, handled):
        path = root.joinpath(*leaf.parts, leaf.name)
        if os.path.lexists(path) or not os.path.lexists(path.with_name(path.name + ".lock")):
            continue
        if leaf is dedupe and _packed(db, root, scope, leaf.relative) is None:
            continue
        _retire_leaf(root, leaf, packed_stamp=None)
        retired += 1
    return retired


def _write_page(root, page, *, retire_expired):
    from ..conversation.store_layout import ConversationStorage
    from .local_store_short_body import _catchup_grant
    from .turn_file_pack import _export_pending, _main_granted

    counts = {"packed": 0, "bytes": 0, "kept": 0, "locks": 0, "retired_segments": 0}
    with k0._owner(root) as owner:
        # 门同每轮文件打包（K2a）：已装版本已升代、无导回令牌、无恢复待办、本户 K0 见证已确认。门读不了与门关同样处理。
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
            # 不写 FileRows 标记：回退不导回本流，export-back 不因它拒绝。
            db.commit()
            store = SegmentStore(root / _SEGMENT_ROOT, db, scope=owner.key, stream=WAKE_LEDGER_STREAM,
                                 retention_seconds=_WAKE_LEDGER_RETENTION_SECONDS)
            os.close(open_directory_beneath(root, (_SEGMENT_ROOT,), create=True, require_dir_fd=True))
            storages = {}
            for pair in page.items:
                pre = pair.handled.parts[:-len(_HANDLED)]
                if pre not in storages:
                    storages[pre] = ConversationStorage(root.joinpath(*pre, "conversations"), initialize=False)
                try:
                    _pack_pair(db, store, owner.key, storages[pre], root, pair, page.now)
                except (BlockingIOError, _Changed, FileNotFoundError):
                    counts["kept"] += 1
                    continue
                counts["packed"] += 1
                counts["bytes"] += len(pair.handled.data) + len(pair.dedupe.data)
            for pre, name in page.orphans:
                try:
                    counts["locks"] += _retire_orphan(db, store, owner.key, root, pre, name)
                except BlockingIOError:
                    continue
            if retire_expired:
                # 本流的段留存：段内最新一条打包满 14 天后整段退役；保全期间一段也不退。一页最多退一段。
                row = db.execute(_EXPIRED, (owner.key, WAKE_LEDGER_STREAM, _WAKE_LEDGER_RETENTION_SECONDS, page.now)).fetchone()
                if row is not None and store.retire(row[0], now=page.now, pinned=lambda _segment: bool(page.held)):
                    counts["retired_segments"] += 1
    return counts


def _expired_segment(root, now):
    """本流有满期的段时返回 True；本户从没打包过、门没开或读不了都返回 False（下一轮再看）。"""
    if not os.path.isdir(root / _SEGMENT_ROOT / "segments" / WAKE_LEDGER_STREAM):
        return False
    try:
        with k0._owner(root) as owner:
            ticket = k0._confirmed_file_row_ticket(owner)
            with k0._file_row_snapshot(owner, ticket, blocking=False) as db:
                return bool(k0._segment_schema_current(db) and db.execute(
                    _EXPIRED, (owner.key, WAKE_LEDGER_STREAM, _WAKE_LEDGER_RETENTION_SECONDS, now)).fetchone())
    except (OSError, ValueError, sqlite3.Error, k0.OwnerStateError):
        return False


def pack_wake_ledgers_slice(home, prior: dict, *, now: float) -> dict:
    """一次 owner 维护至多一页。返回发布到 storage_maintenance.wake_ledger_pack 的有界状态。"""
    from .turn_file_pack import _activated_ns, _held_task_ids

    prior = prior if isinstance(prior, dict) else {}
    cursor = {"walk": prior["walk"]} if isinstance(prior.get("walk"), dict) else {}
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
        return rest_for(WAKE_LEDGER_PACK_GRACE_SECONDS, "legal_hold_or_policy")
    if "activated_ns" not in cursor:
        # 启用时刻只取一次并随续点保存；还没启用的户一小时后再看，不列目录。
        try:
            activated = _activated_ns(root)
        except (OSError, ValueError, sqlite3.Error, k0.OwnerStateError):
            activated = None
        if activated is None:
            return rest_for(WAKE_LEDGER_PACK_GRACE_SECONDS, "not_activated")
        cursor["activated_ns"] = activated
    # 先只读发现；有可打包件、遗留锁或满期段才在写页里核门，无件的整轮不碰运行库。
    page = _Page(root, now, time.monotonic() + _WAKE_LEDGER_PAGE_MS / 1000, cursor["activated_ns"], held)
    walk, done = _discover(page, cursor.get("walk"))
    retire_expired = done and _expired_segment(root, now)
    counts = {"packed": 0, "bytes": 0, "kept": 0, "locks": 0, "retired_segments": 0}
    if page.items or page.orphans or retire_expired:
        try:
            counts = _write_page(root, page, retire_expired=retire_expired)
        except (OSError, ValueError, sqlite3.Error, SegmentError, k0.OwnerStateError) as exc:
            # 未核件一个都没删；短暂休息后从同一续点重来，不在坏状态上逐拍空转。
            return rest_for(_WAKE_LEDGER_RETRY_SECONDS, getattr(exc, "code", None) or type(exc).__name__)
        reason = counts.pop("reason", None)
        if reason:
            return rest_for(WAKE_LEDGER_PACK_GRACE_SECONDS, reason)
    if done:
        # 一轮走完：续点清零，到下一次宽限后的维护才再列目录。
        return {"activated_ns": cursor["activated_ns"], "resume_at": now + WAKE_LEDGER_PACK_GRACE_SECONDS,
                "pending": False, **counts}
    return {"activated_ns": cursor["activated_ns"], "walk": walk, "pending": True, **counts}


__all__ = [
    "WAKE_LEDGER_PACK_GRACE_SECONDS",
    "WAKE_LEDGER_STREAM",
    "pack_wake_ledgers_slice",
    "read_packed_wake_record",
]
