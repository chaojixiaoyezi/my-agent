"""已结算的 compact 冷副本与轮转代段进 owner 月段流 compact；读者先散叶、后打包副本，字节相同。

只在后台 compact 通道、本户存储代际已升（安装发行版已过激活围栏，与 K2a 同一证据）时打包。每页只处理一个线程：
持原账本锁（非阻塞，活动压缩即跳过）→ 一次身份核验 → 追加帧、发表定位、回读比对 → 页末再核身份 →
按 inode 复核逐个删除散叶。热账本、账本锁与 meta 不在此打包；未提交候选副本留给原生命周期回收。
导回时按原相对路径、权限、mtime 与字节放回散叶，再撤销本户 compact 定位并删除分片文件。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import time
import uuid
from contextlib import ExitStack, closing
from pathlib import Path
from types import SimpleNamespace

from ..common.json_io import locked_json_path
from ..common.nofollow_fs import open_directory_beneath
from ..local_storage.cold_segment_engine import file_stamp, unlink_verified_leaf
from ..local_storage.segment_store import SegmentStore, _transaction
from ..local_storage.stream_frames import (
    SegmentError,
    SegmentRecord,
    part_parts,
    remove_verified_part,
)
from .store_io import (
    COMPACT_PACK_STREAM,
    compact_pack_key,
    compact_pack_revision,
    compact_pack_scope,
    read_packed_compact,
)

# 已结算 compact 冷副本、轮转代段在最后一次写入或刷新 mtime 之后、可以打包之前的宽限秒数。
COMPACT_PACK_GRACE_SECONDS = 3600
# 每页最多打包的散叶数；一页只核一次身份、只处理一个线程。
_COMPACT_PACK_PAGE_ITEMS = 32
# 每页最多读入的散叶字节数。
_COMPACT_PACK_PAGE_BYTES = 4 * 1024 * 1024
# 每页最多查看的线程目录数（无候选的线程只列目录，不开数据库）。
_COMPACT_PACK_PAGE_THREADS = 64
# 单个散叶的读取上限，与热账本单行上限一致；轮转代段不超过热账本 2 MiB 预算。
_COMPACT_PACK_LEAF_MAX_BYTES = 8 * 1024 * 1024
# 每页取下一项前检查的墙钟上限（毫秒）；已开始的追加、回读与删除做完，不留半项。
_COMPACT_PACK_PAGE_MS = 50
# 每页读取额度（线程记录与散叶合计字节）。
_COMPACT_PACK_READ_BYTES = 32 * 1024 * 1024
# compact 通道游标中的打包续点键。
PACK_CURSOR = "pack"
_COPY = re.compile(r"[0-9a-f]{64}\.checkpoint\.json")
_GEN = re.compile(r"gen-[0-9]+-[0-9]+-[0-9a-f]{16}\.jsonl")
_CURSOR_REASONS = ("lock_busy", "legacy_thread", "thread_unknown", "uncommitted", "changed", "fence_closed",
                   "owner_state_unavailable", "error")


class _LeafChanged(OSError):
    """散叶在读出后被改写或替换：保留原件，下一轮重新打包。"""


class _PageWork:
    """本页读取计量，供原线程记录读取器使用；时间由本页截止点在取下一项前判断。"""

    def __init__(self, request):
        self.request = request
        self.size = 0
        remaining = request.budget.remaining_ms()
        self.deadline = time.monotonic() + min(remaining, _COMPACT_PACK_PAGE_MS) / 1000

    def read(self, size):
        if type(size) is not int or size < 0 or self.size + size > _COMPACT_PACK_READ_BYTES:
            raise OSError("compact pack read budget exhausted")
        self.size += size

    def available_bytes(self):
        return max(0, _COMPACT_PACK_READ_BYTES - self.size)

    def due(self):
        return time.monotonic() >= self.deadline


def _revision(raw: bytes, mode: int, mtime_ns: int) -> str:
    return f"v1:{hashlib.sha256(raw).hexdigest()}:{mode:o}:{mtime_ns}"


def _fence_open(owner_home: Path) -> bool:
    from ..user_space import owner_state
    from ..user_space.storage_activation import _raised

    try:
        return bool(_raised(owner_home))
    except (owner_state.OwnerStateError, OSError, ValueError, sqlite3.Error):
        return False  # 运行库缺席、权限不可信、正在导出或快照变化：都按未开闸处理，本轮不打包


def _thread_names(root: Path, after: str, limit: int):
    try:
        directory = open_directory_beneath(root, ("archive",), require_dir_fd=True)
    except FileNotFoundError:
        return []
    try:
        with os.scandir(directory) as entries:
            names = sorted(e.name for e in entries if e.name > after and e.is_dir(follow_symlinks=False))
    finally:
        os.close(directory)
    return names[:limit]


def _candidates(root: Path, tid: str, now: float):
    """未到宽限、非私有单链接普通文件或名字不符的散叶一律不选。"""
    try:
        directory = open_directory_beneath(root, ("archive", tid), require_dir_fd=True)
    except (FileNotFoundError, NotADirectoryError):
        return []
    found = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if not (_COPY.fullmatch(entry.name) or _GEN.fullmatch(entry.name)):
                    continue
                info = entry.stat(follow_symlinks=False)
                if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not info.st_mode & 0o077
                        and info.st_size <= _COMPACT_PACK_LEAF_MAX_BYTES
                        and info.st_mtime_ns <= int((now - COMPACT_PACK_GRACE_SECONDS) * 1e9)):
                    found.append(entry.name)
    finally:
        os.close(directory)
    return sorted(found)


def _read_leaf(directory: int, name: str):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_mode & 0o077
                or before.st_size > _COMPACT_PACK_LEAF_MAX_BYTES):
            raise _LeafChanged("compact pack leaf is not a private single-link file")
        chunks, left = [], before.st_size
        while left:
            block = os.read(fd, min(left, 1 << 20))
            if not block:
                raise _LeafChanged("compact pack leaf shrank while reading")
            chunks.append(block)
            left -= len(block)
        if os.read(fd, 1) or file_stamp(os.fstat(fd)) != file_stamp(before):
            raise _LeafChanged("compact pack leaf changed while reading")
    finally:
        os.close(fd)
    return b"".join(chunks), before


def _copy_row(tid: str, name: str, raw: bytes):
    from .compact_checkpoint import scoped_compact_checkpoint_id

    try:
        row = json.loads(raw)
    except (ValueError, UnicodeError):
        return None
    identity = row.get("checkpoint_id") if type(row) is dict else None
    if (type(identity) is not str or row.get("thread_id") != tid
            or hashlib.sha256(identity.encode("utf-8")).hexdigest() + ".checkpoint.json" != name
            or type(row.get("generation")) is not int):
        return None
    if row.get("schema") == "conversation_compact_checkpoint.v3" and scoped_compact_checkpoint_id(row) != identity:
        return None
    return row


def _keep(state, reason, count=1):
    kept = state.setdefault("kept", {})
    kept[reason] = kept.get(reason, 0) + count


def _pack_thread(request, work, root: Path, owner: Path, tid: str, names, state, result, thread_record):
    """返回本线程本轮是否处理完；未完时续走位置留在 state["walk"]。"""
    thread = thread_record(work, tid)
    if thread is None:
        _keep(state, "thread_unknown", len(names))
        return True
    ledger = root / "conversations" / (tid + ".jsonl")
    with ExitStack() as held:
        try:
            # 原账本写门：追加、轮转与索引维护都持它；忙即本页跳过该线程，不等待活动压缩。
            held.enter_context(locked_json_path(ledger, blocking=False, birth_commit=request.run_write))
        except BlockingIOError:
            _keep(state, "lock_busy", len(names))
            return True
        directory = open_directory_beneath(root, ("archive", tid), require_dir_fd=True)
        held.callback(os.close, directory)
        loaded, done = _generation_leaves(work, directory, [n for n in names if _GEN.fullmatch(n)], state)
        copies = {n for n in names if _COPY.fullmatch(n)}
        if copies and done and len(loaded) < _COMPACT_PACK_PAGE_ITEMS:
            done = _walk_chain(request, work, tid, thread, directory, copies, state, loaded)
        elif copies:
            done = False
        if loaded and request.run_write(
                lambda: _publish_and_retire(request, owner, tid, directory, loaded, state, result)) is not True:
            # 写门没有确认这一批：上一份游标仍是恢复依据，本页不推进。
            raise RuntimeError("compact pack page commit unconfirmed")
        return done


def _generation_leaves(work, directory, names, state):
    """轮转代段写后不变，名内含内容摘要前缀；核对后进本页。"""
    loaded = []
    for index, name in enumerate(names):
        if index >= _COMPACT_PACK_PAGE_ITEMS or (loaded and sum(len(item[1]) for item in loaded) >= _COMPACT_PACK_PAGE_BYTES):
            return loaded, False
        try:
            raw, info = _read_leaf(directory, name)
        except (FileNotFoundError, _LeafChanged):
            _keep(state, "changed")
            continue
        if hashlib.sha256(raw).hexdigest()[:16] != name[-22:-6]:
            # 名内摘要不符即非原子写成的原段，保留散叶。
            _keep(state, "changed")
            continue
        work.read(len(raw))
        loaded.append((name, raw, info))
    return loaded, True


def _walk_chain(request, work, tid, thread, directory, copies, state, loaded):
    """结算证明：自线程头（或本轮续点）沿原提交链向下走，走到的已过宽限散叶副本才进本页。

    链上下一行的副本已不在散叶（已打包）且没有未走到的候选时即停；本轮每线程只走新行。
    未走到的候选（链外的未提交副本）留给原生命周期回收。返回本线程本轮是否走完。
    """
    from dataclasses import replace

    from .compact_checkpoint import iter_committed_compact_checkpoints

    walk = state.get("walk")
    if isinstance(walk, dict) and walk.get("tid") == tid:
        start = replace(thread, compact_checkpoint_id=walk["next"], compact_generation=walk["generation"])
    elif thread.compact_checkpoint_id:
        start = None
    else:
        _keep(state, "uncommitted", len(copies))
        return True
    remaining, lowest = set(copies), None
    agent = SimpleNamespace(home_paths=request.home)
    with closing(iter_committed_compact_checkpoints(agent, start or thread, hydrate=False)) as chain:
        for row in chain:
            if start is None and "carried_view" not in row:
                # 旧格式线程下次压缩会重写全部链上副本，留给它先迁完。
                _keep(state, "legacy_thread", len(copies))
                return True
            start = start or thread
            name = hashlib.sha256(row["checkpoint_id"].encode("utf-8")).hexdigest() + ".checkpoint.json"
            if name in remaining:
                remaining.discard(name)
                _load_copy(work, tid, directory, name, state, loaded)
            elif not remaining:
                break
            elif lowest is None and not _is_loose(directory, name):
                # 已到打包前沿仍有未走到的候选：只读一次它们的代次，链走过其代次即为链外副本。
                lowest = _lowest_generation(directory, tid, remaining)
            generation, after = row["generation"] - 1, row.get("previous_checkpoint_id") or ""
            if generation <= 0 or not after or (lowest is not None and generation < lowest):
                break
            if (len(loaded) >= _COMPACT_PACK_PAGE_ITEMS or sum(len(item[1]) for item in loaded) >= _COMPACT_PACK_PAGE_BYTES
                    or work.due()):
                state["walk"] = {"tid": tid, "next": after, "generation": generation}
                return False
    state.pop("walk", None)
    if remaining:
        _keep(state, "uncommitted", len(remaining))
    return True


def _is_loose(directory, name):
    try:
        os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _lowest_generation(directory, tid, names):
    """候选过多时返回 0（走到链尾）；读不出的候选不影响停止点。"""
    if len(names) > _COMPACT_PACK_PAGE_ITEMS:
        return 0
    found = []
    for name in names:
        try:
            raw, _ = _read_leaf(directory, name)
        except (FileNotFoundError, _LeafChanged):
            continue
        row = _copy_row(tid, name, raw)
        if row is not None:
            found.append(row["generation"])
    return min(found, default=0)


def _load_copy(work, tid, directory, name, state, loaded):
    try:
        raw, info = _read_leaf(directory, name)
    except (FileNotFoundError, _LeafChanged):
        _keep(state, "changed")
        return
    if _copy_row(tid, name, raw) is None:
        _keep(state, "changed")
        return
    work.read(len(raw))
    loaded.append((name, raw, info))


def _publish_and_retire(request, owner, tid, directory, ready, state, result):
    """本页全部散叶：追加、发表、回读；页末一次身份证明后才逐个按 inode 复核删除。"""
    from ..user_space import owner_state

    with owner_state.segment_catalog(owner) as (db, check):
        store = SegmentStore(owner, db, scope=compact_pack_scope(owner, tid), stream=COMPACT_PACK_STREAM)
        published = []
        for name, raw, info in ready:
            key = compact_pack_key(("archive", tid, name))
            revision = _revision(raw, stat.S_IMODE(info.st_mode), info.st_mtime_ns)
            # 上轮已发表同一修订（发表后、删除前中断）只回读，不以新时间再追加冲突帧。
            if store.latest_revision(key) != revision:
                store.append(SegmentRecord(key, revision, float(request.now), raw))
            # 回读走读者同一合同（独立只读快照、按键取最近修订），与原散叶逐字节相同才可删散叶。
            if read_packed_compact(Path(request.home.owner_compact_dir), ("archive", tid, name)) != raw:
                raise SegmentError("segment_readback_failed: keep the loose leaf")
            published.append((name, file_stamp(info), len(raw)))
            result["items"] += 1
            result["bytes"] += len(raw)
        # 页末身份证明先于任何删除；删前逐个按 inode/大小/mtime/ctime/链接数复核。
        check()
        for name, stamp, size in published:
            try:
                unlink_verified_leaf(directory, name, stamp, changed=_LeafChanged("changed"))
            except (FileNotFoundError, _LeafChanged):
                _keep(state, "changed")
                continue
            result["deleted_items"] += 1
            result["freed_bytes"] += size
            state["packed"] = state.get("packed", 0) + 1
    return True


def pack_page(request, state: dict, thread_record) -> dict:
    """一页：最多看 64 个线程目录，只给第一个有到期散叶的线程打包。state 原地推进。

    thread_record 是可达性通道的线程记录读取器（由 compact 通道传入，本模块不反向导入可达性模块）。
    """
    from ..user_space import owner_state

    result = {"items": 0, "bytes": 0, "deleted_items": 0, "freed_bytes": 0}
    root = Path(request.home.owner_compact_dir)
    owner = Path(request.home.owner_home_dir)
    try:
        threads = _thread_names(root, state.get("after", ""), _COMPACT_PACK_PAGE_THREADS)
    except OSError:
        threads = None
    if threads is None:
        # 目录不可信或不可读：本轮不打包，原件不动，不把错误抛进 compact 通道。
        _keep(state, "error")
        state.pop("walk", None)
        state.update(complete=True, after="")
        return result
    work = _PageWork(request)
    for tid in threads:
        try:
            names = _candidates(root, tid, request.now)
        except OSError:
            _keep(state, "error")
            names = []
        if not names:
            state["after"] = tid
            continue
        if not _fence_open(owner):
            _keep(state, "fence_closed")
            state.update(complete=True, after="")
            return result
        done = True
        try:
            done = _pack_thread(request, work, root, owner, tid, names, state, result, thread_record)
        except owner_state.OwnerStateError:
            _keep(state, "owner_state_unavailable")
            state.pop("walk", None)
            state.update(complete=True, after="")
            return result
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, SegmentError):
            _keep(state, "error")
        if done:
            state.pop("walk", None)
            state["after"] = tid
        return result
    if len(threads) < _COMPACT_PACK_PAGE_THREADS:
        state.update(complete=True, after="")
    return result


def pass_wanted(home) -> bool:
    """只看 compact/archive 是否存在；没有可打包目录的户不开打包轮。"""
    try:
        os.close(open_directory_beneath(Path(home.owner_compact_dir), ("archive",), require_dir_fd=True))
    except OSError:
        return False  # 缺席、非目录、符号链接或不可读：不开打包轮
    return True


def new_pack_state() -> dict:
    return {"version": 1, "complete": False, "after": "", "packed": 0, "kept": {}}


def valid_pack_state(state) -> bool:
    walk = state.get("walk") if isinstance(state, dict) else None
    return (isinstance(state, dict) and state.get("version") == 1 and type(state.get("complete")) is bool
            and type(state.get("after")) is str and len(state["after"]) <= 255
            and type(state.get("packed")) is int and state["packed"] >= 0 and isinstance(state.get("kept"), dict)
            and all(k in _CURSOR_REASONS and type(v) is int and v >= 0 for k, v in state["kept"].items())
            and (walk is None or (isinstance(walk, dict) and set(walk) == {"tid", "next", "generation"}
                                  and type(walk["tid"]) is str and 0 < len(walk["tid"]) <= 255
                                  and type(walk["next"]) is str and 0 < len(walk["next"]) <= 512
                                  and type(walk["generation"]) is int and walk["generation"] > 0)))


def _write_exact(directory: int, name: str, payload: bytes, mode: int, mtime_ns: int) -> bool:
    """不覆盖：已有同名散叶时只比字节；新写先落临时名再硬链接到原名，原名出现即保留它。"""
    try:
        existing = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        existing = None
    if existing is not None:
        return False
    temp = f".export-compact-{uuid.uuid4().hex}"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        try:
            view = memoryview(payload)
            while view:
                view = view[os.write(fd, view):]
            os.fchmod(fd, mode)
            os.fsync(fd)
            os.utime(fd, ns=(mtime_ns, mtime_ns))
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(temp, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        except FileExistsError:
            return False
    finally:
        os.unlink(temp, dir_fd=directory)
        os.fsync(directory)
    return True


def _restored_matches(directory: int, name: str, payload: bytes, mode: int, mtime_ns: int) -> bool:
    try:
        raw, info = _read_leaf(directory, name)
    except _LeafChanged:
        return False  # 同名散叶非私有单链接或超限：它仍是原名权威，不覆盖
    return raw == payload and stat.S_IMODE(info.st_mode) == mode and info.st_mtime_ns == mtime_ns


def export_compact_packs(owner_home: Path, check) -> dict:
    """停服导回：按原相对路径、权限、mtime、字节放回打包散叶，核对后撤销本户 compact 定位并删除分片文件。

    中断可重入：先放回（已在原名的同字节散叶不动），后撤定位，最后删分片；撤定位前任何失败都保留打包副本。
    """
    from ..user_space import owner_state

    owner_home = Path(owner_home)
    root = owner_home / "compact"
    counts = {"restored": 0, "kept_loose": 0, "parts_removed": 0}
    with owner_state.segment_reader(owner_home) as db:
        if db is None:
            return counts
        rows = db.execute("""SELECT l.scope,l.id,l.revision FROM segment_lookup l WHERE l.kind=?
                             ORDER BY l.id,l.packed_at DESC,l.revision DESC""", (COMPACT_PACK_STREAM,)).fetchall()
    latest = {}
    for scope, key, revision in rows:
        latest.setdefault(key, (scope, revision))
    for key, (scope, revision) in sorted(latest.items()):
        check()
        parts = tuple(key.split("/"))
        compact_pack_key(parts)
        if scope != compact_pack_scope(owner_home, parts[1]):
            raise OSError("compact export lookup scope is not this owner's thread")
        _, mode, mtime_ns = compact_pack_revision(revision)
        payload = read_packed_compact(root, parts)
        if payload is None or _revision(payload, mode, mtime_ns) != revision:
            raise OSError("compact export packed copy changed")
        directory = open_directory_beneath(root, parts[:-1], create=True, require_dir_fd=True)
        try:
            if (_write_exact(directory, parts[-1], payload, mode, mtime_ns)
                    or _restored_matches(directory, parts[-1], payload, mode, mtime_ns)):
                counts["restored"] += 1
            else:
                # 回滚前留下的同名散叶是原名权威；不覆盖，只撤这条定位。
                counts["kept_loose"] += 1
        finally:
            os.close(directory)
    check()
    if latest or _leftover_parts(owner_home):
        counts["parts_removed"] = _retire_packs(owner_home)
    return counts


def purge_thread_packs(owner_home: Path, thread_id: str) -> int:
    """线程被清除（退休台账 purged）时删掉它的打包副本：撤定位、分片退役，再删物理分片。返回删除的分片数。"""
    if not thread_packs_present(owner_home, thread_id):
        return 0
    return _retire_packs(Path(owner_home), compact_pack_scope(owner_home, thread_id))


def thread_packs_present(owner_home: Path, thread_id: str) -> bool:
    from ..user_space import owner_state

    owner_home = Path(owner_home)
    try:
        scope = compact_pack_scope(owner_home, thread_id)
    except OSError:
        return False  # 非规范 owner 目录或非法线程名从不打包
    if not os.path.lexists(owner_home / "segments" / COMPACT_PACK_STREAM):
        return False  # 从未打包过的 owner 没有分片目录，也就没有定位；免去每次 owner 状态读取
    with owner_state.segment_reader(owner_home) as db:
        if db is None:
            return False
        if db.execute("SELECT 1 FROM segment_lookup WHERE kind=? AND scope=? LIMIT 1",
                      (COMPACT_PACK_STREAM, scope)).fetchone():
            return True
    return _leftover_parts(owner_home, scope)


def _retire_packs(owner_home: Path, scope: str | None = None) -> int:
    """撤 compact 定位、把分片记为退役（片号墓碑保留，防止再次升级后重用同名分片），再逐片核对身份后删除。"""
    from ..user_space import owner_state

    clause, args = ("", ()) if scope is None else (" AND scope=?", (scope,))
    removed = 0
    with owner_state.segment_catalog(owner_home) as (db, verify):
        with _transaction(db):
            db.execute("DELETE FROM segment_lookup WHERE kind=?" + clause, (COMPACT_PACK_STREAM, *args))
            db.execute("UPDATE segment_catalog SET state='retired',epoch=epoch+1 WHERE stream=? AND state!='retired'"
                       + clause, (COMPACT_PACK_STREAM, *args))
        cursor = db.cursor()
        cursor.row_factory = sqlite3.Row
        for row in cursor.execute("SELECT * FROM segment_catalog WHERE stream=? AND state='retired'" + clause,
                                  (COMPACT_PACK_STREAM, *args)).fetchall():
            verify()
            try:
                remove_verified_part(owner_home, row)
            except FileNotFoundError:
                continue
            except (SegmentError, ValueError, TypeError):
                # 未发表的预约或身份已变的分片不删除；没有定位指向它，旧版也不读它。
                continue
            removed += 1
    return removed


def _leftover_parts(owner_home: Path, scope: str | None = None) -> bool:
    from ..user_space import owner_state

    clause, args = ("", ()) if scope is None else (" AND scope=?", (scope,))
    with owner_state.segment_reader(owner_home) as db:
        if db is None:
            return False
        for row in db.execute("SELECT bucket,part,first_day,format,stream,state FROM segment_catalog WHERE stream=?"
                              + clause, (COMPACT_PACK_STREAM, *args)):
            names = dict(zip(("bucket", "part", "first_day", "format", "stream", "state"), row, strict=True))
            if names["state"] != "retired" or os.path.lexists(owner_home.joinpath(*part_parts(names))):
                return True
    return False
