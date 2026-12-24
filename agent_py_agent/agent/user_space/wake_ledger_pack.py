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
# 下面四个是单页预算，主控整合时改指 storage_lane_budget 的共用 owner 维护单页预算（Dot 563），值不变。
# 已处理满宽限才打包，用 conversation.ledger_gc.THREAD_SETTLE_GRACE_SECONDS（与运行目录打包同一小时）；段留存用原件的
# 14 天规则 conversation.store_ledger_retention.HANDLED_WAKE_RETENTION_DAYS。本模块不另设时长。

# measured: 单页最多打包几对。12-18 本机（6 路测试并发）实测一页 6 对 CPU 79–87 毫秒、墙钟 237–411 毫秒
_WAKE_LEDGER_PAGE_PAIR_COUNT = 6
# measured: 单页最多看几项。12-18 本机实测旧存量 1024 项一页 CPU 29–39 毫秒（墙钟 34–239），与 40 毫秒页时限相当
_WAKE_LEDGER_PAGE_ENTRIES = 1024
# measured: 单页发现的墙钟时限（毫秒）。12-18 本机实测 1024 项发现 CPU 29–39 毫秒；并发时墙钟先到，续点照常前进
_WAKE_LEDGER_PAGE_MS = 40
# measured: 每次按目录续点读几项、每页至少看完一批。12-18 本机实测 32 项约 1 毫秒 CPU，超时限至多再多约 1 毫秒
_WAKE_LEDGER_DISCOVERY_BATCH_COUNT = 32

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
    # absent: 同一页里整段刚按 14 天规则退役，与原件被该规则删掉相同，确实没有这份账
    except KeyError:
        return None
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


class _Keep(Exception):
    """这一项（一对账或一把遗留锁）安全性证明不了：原件原样留着，按原因码计入本页 kept。"""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class _CursorUnreadable(ValueError):
    """续点不是本流写的形状：报原因，本轮从头列目录。"""


class _StoreUnopenable(Exception):
    """一个会话库的已处理目录列不了（被换成符号链接、权限、不是目录）：不跟随、不读，计数后扫下一个库。"""

    def __init__(self, kind):
        super().__init__(kind)
        self.kind = kind


@dataclass
class _Pair:
    signal: object
    handled: _Leaf
    dedupe: _Leaf  # info 为 None：原件已在上次中断前删掉，写页内须核到同一份打包件


def _leaf_stamp(info) -> tuple:
    from . import kept_files

    if isinstance(info, kept_files.KeptStat):
        return (0, int(info.revision), int(info.st_size), int(info.st_mtime_ns), int(info.st_mtime_ns))
    return file_stamp(info)


def _read_leaf(root, parts, name):
    """no-follow 读一个单链接普通文件（或 kept_files 行）；不存在返回 None，身份不符抛 _Keep。"""
    from . import kept_files

    path = root.joinpath(*parts, name)
    if kept_files.active_ref(path) is not None:
        found = kept_files.read_with_stat(path)
        if found is None:
            return None
        data, st = found
        try:
            after = kept_files.stat(path)
        except FileNotFoundError:  # absent: kept wake record removed concurrently while reading
            raise _Keep("changed_while_read") from None
        if after != st or len(data) != st.st_size:
            raise _Keep("changed_while_read")
        return st, data
    parent = open_directory_beneath(root, parts, require_dir_fd=True)
    try:
        try:
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        # absent: 列目录之后已被原规则或上一页删掉，没有可读的原件
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise _Keep("not_private_file")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
        with os.fdopen(fd, "rb") as handle:
            before = os.fstat(handle.fileno())
            data = handle.read()
            after = os.fstat(handle.fileno())
    finally:
        os.close(parent)
    if file_stamp(before) != file_stamp(after) or file_stamp(before) != file_stamp(info) or len(data) != info.st_size:
        raise _Keep("changed_while_read")
    return before, data


def _json(data):
    """账正文须是 JSON 对象；否则抛 ValueError（UnicodeDecodeError、JSONDecodeError 都是它的子类）。"""
    payload = json.loads(data.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("wake ledger record is not a JSON object")
    return payload


def _new_scheduler_wake(payload, name):
    """已处理的本版调度轮次唤醒（带归属标记、文件名即信号 ID）；其它一律 None，留给原规则。"""
    from ..conversation.models import WakeSignal
    from ..scheduler.service import (
        WAKE_LEDGER_PACK_ORIGIN,
        WAKE_LEDGER_PACK_ORIGIN_KEY,
        is_scheduler_run_wake,
    )

    try:
        signal = WakeSignal.from_dict(payload)
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        raise _Keep("envelope_invalid") from exc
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

    try:
        record = _json(data)
    except ValueError as exc:
        raise _Keep("dedupe_not_json") from exc
    if record.get("schema_version") != "wake_dedupe.v2" or record.get("phase") != "published":
        return False
    try:
        _, frozen = _frozen_pair(record, signal.thread_id, signal.dedupe_key)
    except (DataCorruptionError, ValueError, TypeError, KeyError) as exc:
        raise _Keep("dedupe_invalid") from exc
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
        self.kept: dict[str, int] = {}
        self.pre: tuple[str, ...] = ()  # 正在扫的会话库前缀：户级为空，工作区库为 workspace/runtime/workspaces/<名>
        self._busy = None

    def capped(self):
        return len(self.items) >= _WAKE_LEDGER_PAGE_PAIR_COUNT or self.bytes >= k0._OWNER_STATE_MAX_BYTES

    def full(self):
        return self.capped() or self.entries >= _WAKE_LEDGER_PAGE_ENTRIES or time.monotonic() >= self.deadline

    def busy(self):
        """调度库仍持有的轮次（活动或待停）；每页最多读一次，读不了照常抛出（本页报原因，续点不动）。"""
        if self._busy is None:
            from .run_workspace_locks import scheduler_busy_run_ids

            self._busy = scheduler_busy_run_ids(self.root)
        return self._busy

    def keep(self, code):
        self.kept[code] = self.kept.get(code, 0) + 1


def _candidate(page, name):
    from ..conversation.ledger_gc import THREAD_SETTLE_GRACE_SECONDS
    from . import kept_files

    root, now = page.root, page.now
    handled, queue = (*page.pre, *_HANDLED), (*page.pre, *_QUEUE)
    handled_path = root.joinpath(*handled, name)
    try:
        info = (
            kept_files.stat(handled_path)
            if kept_files.active_ref(handled_path) is not None
            else os.stat(handled_path, follow_symlinks=False)
        )
    # absent: 列目录之后已被原 14 天规则或上一页删掉，没有可打包的原件
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _Keep("unreadable") from exc
    # 启用前写的信封只有旧存量（旧版写的或本版启用前发布的），只 stat 不读；放行只看信号里的归属标记。
    if info.st_mtime_ns <= page.activated_ns or info.st_mtime_ns > (now - THREAD_SETTLE_GRACE_SECONDS) * 1e9:
        return None
    try:
        read = _read_leaf(root, handled, name)
    except OSError as exc:
        raise _Keep("unreadable") from exc
    if read is None:
        return None
    page.entries += 1
    try:
        payload = _json(read[1])
    except ValueError as exc:
        raise _Keep("envelope_not_json") from exc
    signal = _new_scheduler_wake(payload, name)
    if (signal is None or signal.handled_at > now - THREAD_SETTLE_GRACE_SECONDS
            or signal.root_task_id in page.held):
        return None
    busy = page.busy()
    if signal.root_task_id in busy or signal.wake_signal_id in busy:
        return None
    for kind in ("urgent", "normal"):
        pending_path = root.joinpath(*queue, kind, name)
        if (
            kept_files.exists(pending_path)
            if kept_files.active_ref(pending_path) is not None
            else os.path.lexists(pending_path)
        ):
            return None
    from ..conversation.store_io import safe_file_stem

    dedupe = _Leaf((*page.pre, *_DEDUPE), f"{safe_file_stem(signal.thread_id)}.{safe_file_stem(signal.dedupe_key)}.json")
    try:
        found = _read_leaf(root, dedupe.parts, dedupe.name)
    except OSError as exc:
        raise _Keep("dedupe_unreadable") from exc
    page.entries += 1
    if found is not None:
        if not _dedupe_matches(found[1], signal):
            return None
        dedupe.info, dedupe.data = found
    return _Pair(signal, _Leaf(handled, name, *read), dedupe)


def _after_activation(path, activated_ns):
    try:
        return os.stat(path, follow_symlinks=False).st_mtime_ns > activated_ns
    # absent: 列目录之后锁已被收走，没有遗留锁要收
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise _Keep("lock_unreadable") from exc


def _ledger_name(name):
    return (type(name) is str and name.endswith((".json", ".json.lock")) and "/" not in name and "\0" not in name
            and len(os.fsencode(name)) <= 255)


def _next_batch(page, at, parts=_HANDLED, count=_WAKE_LEDGER_DISCOVERY_BATCH_COUNT):
    """按目录物理续点（或 kept_files 键序续点）取下一批名字。"""
    from . import kept_files
    from .directory_paging import directory_page

    directory = page.root.joinpath(*parts)
    if kept_files.active_dir(directory) is not None:
        if not isinstance(at, dict) or ("kept_after" in at and not isinstance(at["kept_after"], str)):
            raise _CursorUnreadable("directory_position")
        if not at and directory.is_relative_to(page.root):
            kept_files.verify_directory_path(page.root, directory)
        after_leaf = at.get("kept_after", "")
        names_tup, next_after, complete = kept_files.listing_page(directory, "*", after=after_leaf, limit=count)
        next_at = {} if complete else {"kept_after": next_after}
        scanned = len(names_tup)
        page.entries += 1
        return list(names_tup), next_at, complete, scanned
    try:
        names, at, complete = directory_page(page.root, parts, at, count, require_dir_fd=False)
    except ValueError as exc:
        raise _CursorUnreadable("directory_position") from exc
    # 读一次目录记 1，读到但不可用的目录项也记；可用的名字在逐个查看时各记 1。
    scanned = at.get("last_scanned") if isinstance(at, dict) else None
    scanned = scanned if type(scanned) is int and scanned >= len(names) else len(names)
    page.entries += 1 + scanned - len(names)
    return list(names), at, complete, scanned


def _discover(page, walk):
    """先扫户级会话库，再按实体目录和数据库续点逐个扫工作区会话库；返回 (续点, 是否扫完)。续点在单库续点之外记
    space（当前库，户级为空串）与 spaces（工作区目录续点）。一个库扫完就先取下一个库：没有了即一轮扫完；本页已满
    时续点停在新库开头，所以每页都往前走。取库时目录一项也没读到（可移植枚举让路）记 next，下一页不重扫本库。"""
    if type(walk) is not dict:
        # 续点来自上一拍发布的状态；不是本流写的形状就按读不懂处理，调用方清零重扫，不让整拍报错。
        raise _CursorUnreadable("walk")
    space, spaces, skip = _part(walk, "space", str, ""), _part(walk, "spaces", dict, {}), _part(walk, "next", bool, False)
    inner = {} if skip else walk
    while True:
        if not skip:
            page.pre = (*_WORKSPACES, space) if space else ()
            inner, done = _discover_counted(page, inner)
            if not done:
                return {**inner, "space": space, "spaces": spaces}, False
        batch = _next_space(page, spaces)
        if batch is None:
            return {}, True
        names, spaces, complete, scanned = batch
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


def _discover_counted(page, walk):
    """扫一个库（page.pre）；库是链接或列不了时当作这个库已扫完，原因计入 kept，walk 接着取下一个库。"""
    try:
        return _discover_store(page, walk)
    # keep: store_unopenable:<类型> 计入 kept；这个库不跟随、不读、不删，接着扫下一个库，整轮维护照常
    except _StoreUnopenable as exc:
        page.keep(f"store_unopenable:{exc.kind}")
        return {}, True


def _next_space(page, spaces):
    """先沿原物理目录续点，再按已登记的 handled/dedupe 家族键逐个取没有实体目录的工作区。"""
    from . import kept_files
    from .kept_file_families import FAMILIES, _valid_wildcard_value

    if "kept_space_after" not in spaces:
        try:
            names, at, complete, scanned = _next_batch(page, spaces, _WORKSPACES, 1)
        except FileNotFoundError:  # absent: 工作区可能只有本户库中的键
            names, at, complete, scanned = [], {}, True, 0
        except OSError as exc:  # keep: 原工作区目录无法安全打开，不跨过其权限边界继续
            page.keep(f"workspaces_unopenable:{type(exc).__name__}")
            return None
        if not complete:
            return names, at, False, scanned
        if names:
            return names, {"kept_space_after": ""}, False, scanned
        spaces = {"kept_space_after": ""}

    after = _part(spaces, "kept_space_after", str, "")
    lower = after + "0" if after else ""  # '/' 的下一个码点跳过该工作区全部记录。
    candidates = []
    with kept_files.readonly_probe_scope(page.root, scope="user") as get_conn:
        conn = get_conn()
        if conn is not None:
            for family in ("user_ws_wake_handled", "user_ws_wake_dedupe"):
                if not kept_files.is_family_marked(page.root, FAMILIES[family]):
                    continue
                row = conn.execute("SELECT key FROM kept_files WHERE family=? AND key>=? ORDER BY key LIMIT 1",
                                   (family, lower)).fetchone()
                if row is not None:
                    candidates.append(row[0])
    page.entries += 1
    if not candidates:
        return [], {}, True, 0
    name, slash, _ = min(candidates).partition("/")
    if not slash or not _valid_wildcard_value(name):
        raise ValueError("invalid wake ledger workspace key")
    directory = page.root.joinpath(*_WORKSPACES, name)
    # 实体目录（含不可用的原址）已由第一段枚举处理过，不重复打开，也不跟随链接。
    names = [] if os.path.lexists(directory) else [name]
    return names, {"kept_space_after": name}, False, 1


def _part(walk, key, kind, default):
    value = walk.get(key, default)
    if type(value) is not kind:
        raise _CursorUnreadable(key)
    return value


def _discover_store(page, walk):
    """一个会话库（page.pre）的已处理目录按目录物理续点分批续扫；返回 (续点, 是否扫完)，续点为
    {"at": 目录续点, "left": 本批没看的名字}。每页至少看完一批才看时限和目录项额度，所以过了预算续点也往前走；
    一页写满时，本批还没看的名字随续点交给下一页，不丢也不重看。"""
    handled = (*page.pre, *_HANDLED)
    directory = page.root.joinpath(*handled)
    at, names = _part(walk, "at", dict, {}), list(_part(walk, "left", list, []))
    if not all(_ledger_name(name) for name in names):
        raise _CursorUnreadable("left")
    complete, seen = False, 0
    while True:
        if not names:
            if complete:
                return {}, True
            if seen >= _WAKE_LEDGER_DISCOVERY_BATCH_COUNT and page.full():
                return {"at": at}, False
            try:
                names, at, complete, scanned = _next_batch(page, at, handled)
            except OSError as exc:
                raise _StoreUnopenable(type(exc).__name__) from exc
            if not (scanned or complete):
                return {"at": at}, False  # 这次一项也没读到（如可移植枚举让路）：带续点交还，不原地空转
            seen += scanned - len(names)
            continue
        if page.capped() or (seen >= _WAKE_LEDGER_DISCOVERY_BATCH_COUNT and page.full()):
            return {"at": at, "left": names}, False
        name = names.pop(0)
        seen += 1
        page.entries += 1
        item = _examine(page, directory, name)
        if item is not None:
            size = len(item.handled.data) + len(item.dedupe.data)
            if page.items and page.bytes + size > k0._OWNER_STATE_MAX_BYTES:
                return {"at": at, "left": [name, *names]}, False
            page.items.append(item)
            page.bytes += size


def _examine(page, directory, name):
    """看一个名字：启用后留下的孤锁记入 page.orphans；可打包的账返回待打包项，其余返回 None。"""
    try:
        if name.endswith(".json.lock"):
            body = name[:-5]
            # 只收启用后留下的锁：旧存量的孤锁归原 24 小时孤锁回收，不为它们逐轮开写门。
            if not os.path.lexists(directory / body) and _after_activation(directory / name, page.activated_ns):
                page.orphans.append((page.pre, body))
        elif name.endswith(".json"):
            return _candidate(page, name)
    # keep: 原因码计入本页 kept（unreadable、changed_while_read、envelope_invalid 等），原件留在原处
    except _Keep as keep:
        page.keep(keep.code)
    return None


def _retire_leaf(root, leaf, *, packed_stamp):
    """持原锁、核同一 inode（或 kept_files revision）后删原件；原件不在时删锁。packed_stamp 为 None 只收锁。"""
    from . import kept_files

    path = root.joinpath(*leaf.parts, leaf.name)
    if kept_files.active_ref(path) is not None:
        with terminal_json_path(path, blocking=False):
            if packed_stamp is not None:
                found = kept_files.read_with_stat(path)
                if found is not None:
                    if _leaf_stamp(found[1]) != packed_stamp:
                        raise _Changed(errno.EAGAIN, "kept wake ledger changed before retire", str(path))
                    kept_files.remove(path, missing_ok=False)
        return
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
        require_removed_task_locator,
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
        # 非忙未知沿原短退避重试同一页；不删原件，也不在尚待核实的这页继续退休旧段。
        require_removed_task_locator(storage, pair.signal)
        stamp = None if pair.dedupe.info is None else _leaf_stamp(pair.dedupe.info)
        _retire_leaf(root, pair.dedupe, packed_stamp=stamp)
        _retire_leaf(root, pair.handled, packed_stamp=_leaf_stamp(pair.handled.info))


def _retire_orphan(db, store, scope, root, pre, name):
    """已处理信封已删、锁还在（上次在收锁前中断）：确有打包件才收它和同一代去重记录留下的锁。"""
    handled = _Leaf((*pre, *_HANDLED), name)
    data = _packed(db, root, scope, handled.relative)
    # 打包件是本流自己写的：不是 JSON 对象抛 ValueError（本页报原因）；不是本版新唤醒时 _Keep 记数、留锁。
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
    from ..conversation.store_ledger_retention import HANDLED_WAKE_RETENTION_DAYS
    from .local_store_short_body import _catchup_grant
    from .turn_file_pack import _main_granted

    retention_seconds = HANDLED_WAKE_RETENTION_DAYS * 86400
    counts = {"packed": 0, "bytes": 0, "locks": 0, "retired_segments": 0}
    with k0._owner(root) as owner:
        # 门同每轮文件打包（K2a）：已装版本已升代、无导回令牌、无恢复待办、本户 K0 见证已确认。门读不了照常抛出。
        ticket = _main_granted(root) and _catchup_grant(root, owner, require_ticket=True)
        if not ticket or not ticket.published:
            return {**counts, "reason": "storage_fence"}
        with sqlite_owner_lane(root), k0._state(owner, ticket, write=True, nonblocking=True) as (db, _):
            if k0._export_pending(db, ticket):
                return {**counts, "reason": "export_pending"}
            k0._install_file_row_step(db)
            k0._install_segment_step(db)
            # 不写 FileRows 标记：回退不导回本流，export-back 不因它拒绝。
            db.commit()
            store = SegmentStore(root / _SEGMENT_ROOT, db, scope=owner.key, stream=WAKE_LEDGER_STREAM,
                                 retention_seconds=retention_seconds)
            os.close(open_directory_beneath(root, (_SEGMENT_ROOT,), create=True, require_dir_fd=True))
            storages = {}
            for pair in page.items:
                pre = pair.handled.parts[:-len(_HANDLED)]
                if pre not in storages:
                    storages[pre] = ConversationStorage(root.joinpath(*pre, "conversations"), initialize=False)
                try:
                    _pack_pair(db, store, owner.key, storages[pre], root, pair, page.now)
                # keep: pair_busy 计入 kept，发布门或原锁正被持有，两份原件留给下一页
                except BlockingIOError:
                    page.keep("pair_busy")
                    continue
                # keep: pair_changed 计入 kept，原件在发现后被改写或打包件不符，两份原件原样留着
                except _Changed:
                    page.keep("pair_changed")
                    continue
                # absent: 发现之后原件已被原 14 天规则删掉，没有要打包的了（仍计入 kept 的 pair_gone）
                except FileNotFoundError:
                    page.keep("pair_gone")
                    continue
                # keep: 原因码计入 kept，打包件的去重记录证明不了，两份原件原样留着
                except _Keep as keep:
                    page.keep(keep.code)
                    continue
                counts["packed"] += 1
                counts["bytes"] += len(pair.handled.data) + len(pair.dedupe.data)
            for pre, name in page.orphans:
                try:
                    counts["locks"] += _retire_orphan(db, store, owner.key, root, pre, name)
                # keep: lock_busy 计入 kept，遗留锁正被持有，留给下一页
                except BlockingIOError:
                    page.keep("lock_busy")
                # keep: 原因码计入 kept，打包件证明不了这把锁属于本版新唤醒，锁留着
                except _Keep as keep:
                    page.keep(keep.code)
            if retire_expired:
                # 本流的段留存：段内最新一条打包满 14 天后整段退役；保全期间一段也不退。一页最多退一段。
                row = db.execute(_EXPIRED, (owner.key, WAKE_LEDGER_STREAM, retention_seconds, page.now)).fetchone()
                if row is not None and store.retire(row[0], now=page.now, pinned=lambda _segment: bool(page.held)):
                    counts["retired_segments"] += 1
    return counts


def _expired_segment(root, now):
    """本流有满期的段时返回 True；本户从没打包过返回 False；读不了照常抛出（本页报原因）。"""
    from ..conversation.store_ledger_retention import HANDLED_WAKE_RETENTION_DAYS

    if not os.path.isdir(root / _SEGMENT_ROOT / "segments" / WAKE_LEDGER_STREAM):
        return False
    with k0._owner(root) as owner:
        ticket = k0._confirmed_file_row_ticket(owner)
        with k0._file_row_snapshot(owner, ticket, blocking=False) as db:
            return bool(k0._segment_schema_current(db) and db.execute(
                _EXPIRED, (owner.key, WAKE_LEDGER_STREAM, HANDLED_WAKE_RETENTION_DAYS * 86400, now)).fetchone())


def _resume(prior):
    """上一拍发布的有界状态 → (续点, 休息到)。形状不是本流写的抛 _CursorUnreadable。"""
    if not isinstance(prior, dict):
        raise _CursorUnreadable("prior")
    cursor = {}
    if "walk" in prior:
        cursor["walk"] = _part(prior, "walk", dict, {})
    if "activated_ns" in prior:
        if type(prior["activated_ns"]) is not int or prior["activated_ns"] <= 0:
            raise _CursorUnreadable("activated_ns")
        cursor["activated_ns"] = prior["activated_ns"]
    rest = prior.get("resume_at", 0.0)
    if type(rest) not in (int, float):
        raise _CursorUnreadable("resume_at")
    return cursor, rest


def pack_wake_ledgers_slice(home, prior: dict, *, now: float) -> dict:
    """一次 owner 维护至多一页。返回发布到 storage_maintenance.wake_ledger_pack 的有界状态。

    门没开、保全、读不了、续点坏都返回 reason（原件一个不删，续点不动；续点坏时本轮从头列目录），下一次维护再看。"""
    from ..conversation.ledger_gc import THREAD_SETTLE_GRACE_SECONDS
    from .turn_file_pack import _activated_ns, _held_task_ids

    try:
        cursor, rest = _resume(prior)
    except _CursorUnreadable as exc:
        return {"pending": False, "reason": "cursor_unreadable", "field": str(exc)}
    if rest > now:
        return {**cursor, "resume_at": rest, "pending": False}
    root = Path(home.owner_home_dir).absolute()
    held = _held_task_ids(home)
    if held is None:
        return {**cursor, "pending": False, "reason": "legal_hold_or_policy"}
    if "activated_ns" not in cursor:
        # 启用时刻只取一次并随续点保存；还没启用的户不列目录。
        activated = _activated_ns(root)
        if activated is None:
            return {**cursor, "pending": False, "reason": "not_activated"}
        cursor["activated_ns"] = activated
    # 先只读发现；有可打包件、遗留锁或满期段才在写页里核门，无件的整轮不碰运行库。
    page = _Page(root, now, time.monotonic() + _WAKE_LEDGER_PAGE_MS / 1000, cursor["activated_ns"], held)
    counts = {"packed": 0, "bytes": 0, "locks": 0, "retired_segments": 0}
    try:
        walk, done = _discover(page, cursor.get("walk", {}))
        retire_expired = done and _expired_segment(root, now)
        if page.items or page.orphans or retire_expired:
            counts = _write_page(root, page, retire_expired=retire_expired)
    except _CursorUnreadable as exc:
        return {"activated_ns": cursor["activated_ns"], "pending": False, "reason": "cursor_unreadable",
                "field": str(exc), "kept": page.kept}
    except (OSError, ValueError, sqlite3.Error, SegmentError, k0.OwnerStateError) as exc:
        # 未核件一个都没删；续点原样留着，下一次维护从同一续点重来。
        return {**cursor, "pending": False, "kept": page.kept, "detail": str(exc)[:160],
                "reason": exc.code if isinstance(exc, k0.OwnerStateError) else type(exc).__name__}
    reason = counts.pop("reason", None)
    if reason:
        return {**cursor, "pending": False, "reason": reason, "kept": page.kept}
    if done:
        # 一轮走完：续点清零。新唤醒要处理满一个宽限才可打包，所以隔一个宽限再列目录；
        # 12-18 test_old_stock_lap 实测这样的空闲拍中位数 1 微秒。
        return {"activated_ns": cursor["activated_ns"], "resume_at": now + THREAD_SETTLE_GRACE_SECONDS,
                "pending": False, **counts, "kept": page.kept}
    return {"activated_ns": cursor["activated_ns"], "walk": walk, "pending": True, **counts, "kept": page.kept}


__all__ = [
    "WAKE_LEDGER_STREAM",
    "pack_wake_ledgers_slice",
    "read_packed_wake_record",
]
