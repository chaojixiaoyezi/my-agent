"""沿现有提交链标记 compact 证据；退休台账仅提供旁树删除的正面证明。"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import re
import sqlite3
import stat
import struct
import sys
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from ..common.json_io import (
    _descriptor_matches_lock_path,
    locked_json_path,
    read_json_object_report,
)
from ..common.nofollow_fs import _openat_file, _tightened_lock, open_directory_beneath
from ..io.sqlite_scope import sqlite_connection_scope
from ..memory_store.retired_thread_journal import (
    RetiredThreadPage,
    iter_retired_threads,
    retired_thread_state,
)
from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred, runtime_db_generation_guard
from ..user_space.storage_lanes import (
    StorageLaneRequest,
    lane_cycle_generation,
    lane_directory_entry,
    owner_conversation_roots,
)
from .compact_checkpoint import _read_cold_payload, iter_committed_compact_checkpoints
from .hamt_reachability import (
    HAMT_MARK_MAX_NODES,
    _bounded_read,
    _BudgetExceeded,
    _Directory,
    _LaneWork,
    _MeasuredIndex,
    _owner_path,
    _regular,
    _same_seal,
    mark_reachable_nodes,
)
from .models import ConversationThread
from .store_io import (
    CompactEvidenceIndex,
    next_packed_thread,
    purge_retired_segment_path,
    retired_segment_path,
)


# LLM: 不拿孤立 ledger 猜线程状态；任何不确定或多根重复记录均保留整棵树。
# 函数用途: 从当前所有者规范会话根取得一个可验证的原线程记录。
def _thread_record(work, tid):
    from ..user_space import kept_files

    home = work.request.home
    owner = Path(home.owner_home_dir)
    found = None
    for conversation in owner_conversation_roots(home):
        try:
            candidate_dir = Path(conversation) / "threads"
            rel_dir = candidate_dir.relative_to(owner)
            if ".." in rel_dir.parts:
                raise OSError("untrusted thread directory")
            path = owner / rel_dir / (tid + ".json")
            if kept_files.active_ref(path) is not None:
                cur = owner
                for part in rel_dir.parts:
                    cur = cur / part
                    if os.path.lexists(cur) and (cur.is_symlink() or not cur.is_dir()):
                        raise OSError("untrusted thread ancestor")
                work.read(0)
                limit = work.available_bytes()
                if limit <= 0 or kept_files.stat(path).st_size > limit:
                    raise _BudgetExceeded("object exceeds read budget")
                raw = kept_files.read(path)
                work.size += len(raw)
            else:
                directory = _owner_path(home, candidate_dir)
                with _Directory(directory) as opened:
                    info = opened.stamp(tid + ".json")
                    if not _regular(info):
                        raise OSError("untrusted thread record")
                raw = _bounded_read(
                    work, home.owner_home_dir, path.relative_to(home.owner_home_dir).parts
                )
            report = read_json_object_report(_JsonSnapshot(path, raw))
            if report.load_error is not None or found is not None:
                raise OSError("unreadable or ambiguous thread record")
            found = ConversationThread.from_dict(report.payload)
            if found.thread_id != tid:
                raise OSError("thread identity mismatch")
        except FileNotFoundError:
            continue
    return found


@dataclass(frozen=True)
class _JsonSnapshot:
    """给原 report 解析器提供已计量的只读字节，不再次按路径打开可能变大的文件。"""

    path: Path
    raw: bytes

    def read_bytes(self) -> bytes:
        return self.raw

    # LLM: 报告路径只指向原候选，不持久化任何新状态。
    # 函数用途: 在原报告里保留线程记录的真实文件身份。
    def __str__(self):
        return str(self.path)


# LLM: 同名引用只允许完整封印相同，冲突在去重前拒绝，不能覆盖掉坏根。
# 函数用途: 去重保存一个已声明的根引用。
def _retain(target, name, reference):
    if name in target and not _same_seal(target[name], reference):
        raise OSError("conflicting seals for one immutable object")
    target[name] = reference


class _MeasuredCompactIndex(_MeasuredIndex, CompactEvidenceIndex):
    """使用同一读取预算访问段和旧的 HAMT 节点。"""


def _collect_roots(work, root, thread):
    """原热行及完整提交链共同确定可达根，读证不足时保留整树。"""
    tid = thread.thread_id
    raw = _bounded_read(work, root, ("conversations", tid + ".jsonl"))
    hot = []
    for line in raw.splitlines():
        if line.strip():
            row = json.loads(line)
            if not isinstance(row, dict) or row.get("thread_id") != tid:
                raise OSError("invalid compact ledger row")
            hot.append(row)
    indexes, timelines, payloads, copies = {}, {}, {}, set()

    def collect(row):
        view = row.get("carried_view", {})
        if not isinstance(view, dict):
            raise OSError("invalid carried view")
        for name in (
            "messages",
            "tools",
            "scope_heads",
            "readable_bases",
            "checkpoint_lineage",
            "thread_timeline",
        ):
            reference = view.get(name)
            if reference is not None:
                target = timelines if name == "thread_timeline" else indexes
                _retain(target, reference["ref"]["ref"], reference)
        for name in ("operation_evidence_ref", "provider_compaction_ref"):
            reference = row.get(name)
            if reference is not None:
                _retain(payloads, reference["ref"], reference)
        identity = row.get("checkpoint_id")
        if not isinstance(identity, str) or not identity:
            raise OSError("invalid checkpoint identity")
        copies.add(hashlib.sha256(identity.encode("utf-8")).hexdigest() + ".checkpoint.json")

    for row in hot:
        collect(row)
    # 原链读取器仍是验证权威。先有界读取每个会用到的冷副本，并为其后原读取器的真实字节留足额度。
    work.read(len(raw))
    hot_by_id = {row.get("checkpoint_id"): row for row in hot}
    current, seen = thread.compact_checkpoint_id, set()
    while current:
        if current in seen:
            raise OSError("cyclic checkpoint read preflight")
        seen.add(current)
        row = hot_by_id.get(current)
        if row is None:
            name = hashlib.sha256(current.encode("utf-8")).hexdigest() + ".checkpoint.json"
            try:
                cold = _bounded_read(work, root, ("archive", tid, name))
            except FileNotFoundError:
                # 已结算副本在 owner 月段：同一读取合同，读量照样计入本片。
                from .store_io import read_packed_compact

                cold = read_packed_compact(root, ("archive", tid, name))
                if cold is None:
                    raise
                if len(cold) > work.available_bytes():
                    raise _BudgetExceeded("object exceeds read budget") from None
                work.size += len(cold)
            work.read(len(cold))
            row = json.loads(cold)
        if not isinstance(row, dict) or not isinstance(row.get("previous_checkpoint_id", ""), str):
            raise OSError("invalid checkpoint read preflight")
        current = row.get("previous_checkpoint_id", "")
    agent = SimpleNamespace(home_paths=work.request.home)
    for row in iter_committed_compact_checkpoints(agent, thread, hydrate=False):
        collect(row)
    for reference in payloads.values():
        work.read(reference["byte_length"])
        _read_cold_payload(root, tid, reference)
    marked = []
    for namespace, roots in (("indexes", indexes), ("timeline", timelines)):
        index = _MeasuredCompactIndex(root, ("evidence", tid, namespace), work)
        result = mark_reachable_nodes(index, roots.values(), max_nodes=HAMT_MARK_MAX_NODES)
        if not result.complete:
            if not result.dangling:
                raise _BudgetExceeded("compact HAMT mark node allowance exhausted")
            raise OSError("compact HAMT mark is incomplete")
        marked.append(result.reachable)
    return (*marked, frozenset(payloads), frozenset(copies))


# LLM: 原账本锁保持到清扫完成；活树绝不删除 ledger、meta 或 gen 冷段。
# 函数用途: 在全部根验证成功后清理一个活线程的四个不可变命名空间。
def _sweep_spaces(work, root, tid, marks, *, preview):
    # 升级前的原地证据只能由两阶段迁移复核后移除，失败候选的段由 pin 仓回收。
    copies = marks[3]
    spaces = ((("archive", tid), copies),)
    resume = work.sweep_state and work.sweep_state["namespace"]
    allowed = {
        str(root.joinpath(*parts).relative_to(work.request.home.owner_home_dir))
        for parts, _ in spaces
    }
    if resume not in allowed:
        resume = None
        work.sweep_state = None
    for parts, reachable in spaces:
        key = str(root.joinpath(*parts).relative_to(work.request.home.owner_home_dir))
        if resume and key != resume:
            continue
        resume = None
        try:
            path = _owner_path(work.request.home, root.joinpath(*parts))
        except FileNotFoundError:
            work.sweep_state = None
            continue
        suffix = ".checkpoint.json" if parts[0] == "archive" else ".json"
        if preview:
            if work.preview(path, reachable, work.request.now, suffix=suffix):
                return "ready"
            if work.sweep_state is not None:
                return "pending"
        elif not work.sweep(path, reachable, work.request.now, suffix=suffix):
            return "pending"
    return "complete"


@contextmanager
def _ledger_write(request, ledger):
    """只退本次补的空锁。排队写者拿到 flock 后仍会核对名字，旧锁不动。"""
    lock = ledger.with_name(ledger.name + ".lock")
    temporary = None

    def open_at_parent():
        nonlocal temporary
        # flock 后发现换代会重开，只有最终那次排他新建才能授权摘锁。
        temporary = None
        with _Directory(lock.parent) as parent:
            try:
                return _tightened_lock(_openat_file(parent.fd, lock.name, os.O_RDWR, 0o600))
            except FileNotFoundError:  # absent: 打开时无锁，按原权限排他新建
                flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                try:
                    temporary = os.open(lock.name, flags, 0o600, dir_fd=parent.fd)
                except FileExistsError as exc:
                    raise BlockingIOError(f"另一写者刚创建账本锁 {lock.name}") from exc
                return temporary

    def birth(open_lock):
        return request.run_write(open_lock if os.name == "nt" else open_at_parent)

    def retire():
        with _Directory(lock.parent) as parent:
            if not os.fstat(temporary).st_size and _descriptor_matches_lock_path(temporary, lock, directory_fd=parent.fd):
                parent.unlink(lock.name)

    with locked_json_path(ledger, blocking=False, birth_commit=birth):
        try:
            yield
        finally:
            if temporary is not None:
                request.run_write(retire)


# LLM: 锁出生前必须既有完整根又有到期叶；锁内重收根，不能用无锁观察授权删除。
# 函数用途: 无变更零写门，有变更才在原账本锁下清扫活线程。
def _live_thread(work, root, tid, thread):
    from .compact_index_lifecycle import _stores, maintain_index_store

    stores = _stores(root, tid)
    indexed = any(store.exists() for store in stores)
    if not indexed and thread.compact_checkpoint_id:
        from .compact_checkpoint import load_latest_committed_compact_checkpoint

        head = load_latest_committed_compact_checkpoint(SimpleNamespace(home_paths=work.request.home), thread)
        indexed = head is not None and 'carried_view' in head
    if indexed:
        from .compact_index_lifecycle import index_store_due

        if not index_store_due(work, root, thread, stores):
            return True
    else:
        marks = _collect_roots(work, root, thread)
        stage = _sweep_spaces(work, root, tid, marks, preview=True)
        if stage != "ready":
            return stage == "complete"
    ledger = root / "conversations" / (tid + ".jsonl")
    with _ledger_write(work.request, ledger):
        current = _thread_record(work, tid)
        if current is None:
            raise OSError("thread record disappeared")
        if indexed:
            return maintain_index_store(work, root, current)
        marks = _collect_roots(work, root, current)
        return _sweep_spaces(work, root, tid, marks, preview=False) == "complete"


# LLM: 无台账旧树保守计数；台账不完整时不能把未见行当成从未退休。
# 函数用途: 给未登记且无线程记录的旧旁树增加可见欠账。
def _count_untracked(work, root, tid):
    offset = 0
    for _ in range(work.budget.max_items):
        try:
            page = _journal_page(work, offset)
        except _BudgetExceeded:
            work.skip("untracked_inventory_incomplete")
            return
        if any(row.get("thread_id") == tid for row in page.rows):
            return
        if page.complete:
            break
        if page.next_offset <= offset:
            return
        offset = page.next_offset
    else:
        work.skip("untracked_inventory_incomplete")
        return
    for name in ("evidence", "archive"):
        try:
            _owner_path(work.request.home, root / name / tid)
        except FileNotFoundError:
            continue
        work.skip("untracked_trees")
        return


# LLM: 原分页器读取前用剩余预算探测物理行；原台账只追加，分页器仍负责协议解析。
# 函数用途: 按物理字节读取一个退休记录，不能丢掉空白字节的计量。
def _journal_page(work, offset):
    home = work.request.home
    path = Path(home.owner_data_dir) / "retention/retired_threads.jsonl"
    try:
        raw = _bounded_read(
            work,
            home.owner_home_dir,
            path.relative_to(home.owner_home_dir).parts,
            offset=offset,
            line=True,
            max_bytes=max(0, (work.available_bytes() - 1) // 2),
        )
    except FileNotFoundError:
        return RetiredThreadPage((), offset, True)
    if not raw:
        return RetiredThreadPage((), offset, True)
    extra = int(raw.endswith(b"\n"))
    work.read(len(raw) + extra)
    page = iter_retired_threads(home, offset=offset, max_rows=1)
    if raw.endswith(b"\n") and page.next_offset != offset + len(raw):
        raise OSError("retired journal changed during bounded read")
    if extra and page.complete:
        work.size -= 1
    return page


# LLM: 只读原台账的单链接元数据，不跟随父链及叶链接。
# 函数用途: 固定退休代次证明所依据的原台账水位。
def _journal_stamp(home):
    parent = _owner_path(home, Path(home.owner_data_dir) / "retention")
    with _Directory(parent) as directory:
        info = directory.stamp("retired_threads.jsonl")
        if not _regular(info):
            raise OSError("untrusted retired journal")
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


# LLM: 旧 action 不得覆盖后续退休代次；未读完台账尾部只保存标量续点，不能开始删除。
# 函数用途: 查明同线程是否再次退休，返回可在写门内复核的水位。
def _latest_retirement(work, row, next_offset, cursor):
    stamp = _journal_stamp(work.request.home)
    digest = hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()
    probe = work.retired_probe
    valid = (
        isinstance(probe, dict)
        and probe.get("row") == cursor["journal_offset"]
        and probe.get("sha") == digest
        and probe.get("inode") == list(stamp[:2])
        and type(probe.get("after")) is int
        and next_offset <= probe["after"] <= stamp[2]
    )
    offset = probe["after"] if valid else next_offset
    while offset < stamp[2]:
        work.retired_probe = {
            "row": cursor["journal_offset"],
            "sha": digest,
            "inode": list(stamp[:2]),
            "after": offset,
        }
        if work.exhausted():
            return "pending", None
        page = _journal_page(work, offset)
        work.items += 1
        if not page.rows or page.next_offset <= offset:
            return ("undecidable" if page.next_offset > offset else "unknown"), None
        if any(later.get("thread_id") == row["thread_id"] for later in page.rows):
            work.retired_probe = None
            return "superseded", None
        offset = page.next_offset
    latest = _journal_stamp(work.request.home)
    work.retired_probe = {
        "row": cursor["journal_offset"],
        "sha": digest,
        "inode": list(stamp[:2]),
        "after": offset,
    }
    if latest != stamp:
        return "pending", None
    return "current", stamp


_LIVE_SOURCES = ("conversations", "evidence", "archive", "segments")


# 损坏副本没有固定尾名，借原目录页逐个处理。中断后散落的旁件也由同一页接管。
_OFFSET_SIDE = re.compile(
    r"\.(.+\.jsonl)\.offsets\.sqlite3((?:-wal|-shm)?\.damaged-[0-9a-fA-F]{32}|-wal|-shm|\.generation\.lock)"
)


def _offset_file(directory, name):
    try:
        info = directory.stamp(name)
    except FileNotFoundError:  # absent: 旧线程也可能从来没有建过这个派生文件
        return None
    if not _regular(info):
        raise OSError(f"检查点偏移文件不是单链接普通文件: {name}")
    return info


def _exact_name(directory, name):
    """不区分大小写的卷上，同一 inode 也可能来自别名。不能为查名字开关 SQLite 文件。"""
    if sys.platform == "darwin":
        # getattrlistat 只取 ATTR_CMN_NAME，FSOPT_NOFOLLOW。返回长度、相对偏移和含 NUL 的名字长度。
        attrs = struct.pack("=HH5I", 5, 0, 1, 0, 0, 0, 0)
        encoded = os.fsencode(name)
        buf = ctypes.create_string_buffer(12 + len(encoded) + 4)
        if ctypes.CDLL(None, use_errno=True).getattrlistat(directory.fd, encoded, attrs, buf, len(buf), 1):
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), name)
        offset, size = struct.unpack_from("=iI", buf, 4)
        return buf[4 + offset:4 + offset + size] == encoded + b"\0"
    if os.name == "nt":
        return (directory.path / name).resolve(strict=True).name == name
    from ..path_access_policy import NAME_ONLY, directory_real_path

    if not NAME_ONLY:
        return False
    fd = os.open(name, NAME_ONLY | os.O_NOFOLLOW, dir_fd=directory.fd)
    try:
        return os.path.basename(directory_real_path(fd) or b"") == os.fsencode(name)
    finally:
        os.close(fd)


def _unlink_offset(directory, name):
    """首次 SQL 之前外部读者还没有字节锁，必须由同一次摘除排除已打开的句柄。"""
    if sys.platform == "darwin":
        # sys/fcntl.h 的 AT_NODELETEBUSY。不能先打开数据库探测，否则自己的描述符也会阻止摘除。
        if ctypes.CDLL(None, use_errno=True).unlinkat(directory.fd, os.fsencode(name), 0x4000):
            code = ctypes.get_errno()
            if code == errno.EBUSY:
                raise BlockingIOError(code, os.strerror(code), name)
            raise OSError(code, os.strerror(code), name)
    elif os.name != "nt" and name.endswith(".offsets.sqlite3"):
        raise RuntimeDatabaseDeferred("physical_close_unconfirmed")
    else:
        # Windows 的 SQLite 句柄本身拒绝删除已打开的库。
        directory.unlink(name)


def _retire_offsets(work, directory, name):
    """原账本来访只探一次主库，命中后在账本锁及原代次独占门内退役。"""
    if name.endswith(".jsonl"):
        ledger, extra = name, ""
    elif match := _OFFSET_SIDE.fullmatch(name):
        ledger, extra = match.groups()
        if _offset_file(directory, ledger) is None or not _exact_name(directory, ledger):
            return
    else:
        return
    db = directory.path / ("." + ledger + ".offsets.sqlite3")
    original = _offset_file(directory, db.name)
    if original is None and not extra:
        return
    if original is not None and extra and ".damaged-" not in extra:
        return  # 固定旁件随主库一起收，不从每个旁件重复进写门。
    if original is not None and not _exact_name(directory, db.name):
        return
    lock = db.with_name(db.name + ".generation.lock")

    def erase():
        existing = _offset_file(directory, lock.name)
        if existing is not None and extra != ".generation.lock" and not _exact_name(directory, lock.name):
            return
        retire_lock = existing is None
        # EX 自带闲置连接排空。这里不签发恢复意图，否则忙库旁还会多出意图和锁。
        with runtime_db_generation_guard(db, exclusive=True, create_intent=False) as fd:
            try:
                if (not _descriptor_matches_lock_path(fd, lock, directory_fd=directory.fd)
                        or (original is None and _offset_file(directory, db.name) is not None)):
                    work.skip("offset_database_changed")
                    return
                # 先摘主库，忙时整组原样保留。中断后的旁件仍由原目录页发现。
                files = {db.name: original} if original is not None else {}
                suffixes = ("-wal", "-shm") if original is not None else ()
                if extra and extra != ".generation.lock":
                    suffixes += (extra,)
                for suffix in suffixes:
                    leaf = db.name + suffix
                    info = _offset_file(directory, leaf)
                    if info is not None:
                        files[leaf] = info
                for leaf, info in files.items():
                    if leaf != db.name and not _exact_name(directory, leaf):
                        continue
                    if directory.stamp(leaf) != info or (leaf == db.name and not _exact_name(directory, leaf)):
                        work.skip("offset_database_changed")
                        return
                    _unlink_offset(directory, leaf)
                    work.deleted += 1
                    work.freed += info.st_size
                retire_lock = retire_lock or original is not None or extra == ".generation.lock"
            finally:
                if (retire_lock and os.name != "nt" and _descriptor_matches_lock_path(fd, lock, directory_fd=directory.fd)
                        and _exact_name(directory, lock.name)):
                    directory.unlink(lock.name)
                    if existing is not None:
                        work.deleted += 1
                        work.freed += existing.st_size

    with _ledger_write(work.request, directory.path / ledger):
        work.request.run_write(erase)


def _live_candidate(work, root, source, name):
    """各来源按原优先级归并，已在前置来源发现的线程只做一次维护。"""
    if _LIVE_SOURCES[source] != 'segments':
        try:
            with _Directory(root / _LIVE_SOURCES[source]) as directory:
                info = directory.stamp(name)
                if source == 0:
                    if _regular(info):
                        try:
                            _retire_offsets(work, directory, name)
                        except (RuntimeDatabaseDeferred, BlockingIOError):  # keep: 记 offset_database_busy，留待原读者退出
                            work.skip("offset_database_busy")
                        except OSError:  # keep: 记 offset_database_unverifiable，未能核验或摘除的文件留到下一轮
                            work.error("offset_database_unverifiable", "conversations/" + name)
                        return name if name.endswith(".jsonl") else None
                    return None
                if not stat.S_ISDIR(info.st_mode):
                    return None
        except FileNotFoundError:
            return None
    for earlier in range(source):
        try:
            with _Directory(root / _LIVE_SOURCES[earlier]) as directory:
                info = directory.stamp(name + ".jsonl" if earlier == 0 else name)
                if (_regular(info) if earlier == 0 else stat.S_ISDIR(info.st_mode)):
                    return None
        except FileNotFoundError:
            continue
    return name + ".jsonl"


# LLM: 仅在正面退休证明下使用；逐层流式展开，拒绝所有链接和异常叶，扫描不在写门内。
# 函数用途: 后序枚举一个退休旁树中的常规文件和空目录候选。
def _retired_tree_entries(path, depth=0):
    if depth > 32:
        raise OSError("retired compact tree is too deep")
    try:
        with _Directory(path) as directory:
            for name in directory.names():
                info = directory.stamp(name)
                child = path / name
                if stat.S_ISDIR(info.st_mode):
                    yield from _retired_tree_entries(child, depth + 1)
                elif _regular(info):
                    if not name.endswith('.lock'):
                        yield child, info, False
                else:
                    raise OSError("untrusted retired compact leaf")
        # generation 锁锚永不换 inode；仅剩锁锚的目录也必须保留。
        with _Directory(path) as remaining:
            if any(remaining.names()):
                return
        with _Directory(path.parent) as parent:
            yield path, parent.stamp(path.name), True
    except FileNotFoundError:
        return


class _PendingOffsets(BlockingIOError):
    """只有 live 扫描能确认旧库排空并收走它，须保留账本和当前退休行。"""


def _delete_retired_entry(work, path, initial, directory, *, ledger=None):
    """退休写门已核台账与会话根，摘除前再核候选 inode。"""
    with _Directory(path.parent) as parent:
        try:
            current = parent.stamp(path.name)
        except FileNotFoundError:
            return True
        if (current.st_dev, current.st_ino) != (initial.st_dev, initial.st_ino):
            return False
        if directory:
            if not stat.S_ISDIR(current.st_mode):
                return False
            if parent.fd is not None:
                os.rmdir(path.name, dir_fd=parent.fd)
            else:
                path.rmdir()
        else:
            if not _regular(current):
                return False
            if path == ledger:
                # 主库先摘，中断后可能只剩旁件。仅在最终移除退休账本时复核，日常查看不探旁件。
                for suffix in ("", "-wal", "-shm", ".generation.lock"):
                    if os.name == "nt" and suffix == ".generation.lock":
                        continue  # Windows 持锁期间无法摘锁，保留的锁锚不阻塞退休。
                    leaf = "." + ledger.name + ".offsets.sqlite3" + suffix
                    if _offset_file(parent, leaf) is not None and _exact_name(parent, leaf):
                        raise _PendingOffsets(leaf)
            if path.name.startswith('.nodes.sqlite3') and not path.name.endswith('.lock'):
                database = path.with_name('.nodes.sqlite3')
                with runtime_db_generation_guard(database, exclusive=True):
                    parent.unlink(path.name)
            else:
                parent.unlink(path.name)
        work.deleted += 1
        work.freed += 0 if directory else current.st_size
    return True


# LLM: 只按线程 scope 查/删本户 owner 月段里的 compact 打包副本；owner 状态不可核实时按 I/O 错误留到下片。
# 函数用途: 让退休线程清除同时覆盖已打包的冷副本与轮转段。
def _packed_compact(work, tid, action):
    from ..user_space.owner_state import OwnerStateError
    from .compact_pack import purge_thread_packs, thread_packs_present

    owner = Path(work.request.home.owner_home_dir)
    try:
        return thread_packs_present(owner, tid) if action == "present" else purge_thread_packs(owner, tid)
    except OwnerStateError as exc:
        raise OSError("compact packed copies of a retired thread are unverifiable") from exc


def _purge_retired(work, root, row, proof):
    """只剩锁锚或未封段的旧证据时不建锁。首项写入后沿用同一账本锁到本片结束。"""
    tid = row["thread_id"]
    if _thread_record(work, tid) is not None:
        return False
    home = work.request.home
    ledger = root / "conversations" / (tid + ".jsonl")

    # 先核验全部元数据，异常叶不能授权同线程的任何删除。
    metadata = []
    try:
        with _Directory(ledger.parent) as parent:
            for name in (tid + ".meta.json", tid + ".jsonl.meta.json", tid + ".jsonl"):
                try:
                    info = parent.stamp(name)
                except FileNotFoundError:  # absent: 已清完的账本或元数据不触发写门
                    continue
                if not _regular(info):
                    raise OSError("untrusted retired compact metadata")
                metadata.append((ledger.parent / name, info))
    except FileNotFoundError:  # absent: 没有账本目录时仍要检查旁树和打包副本
        pass

    def current():
        return (_journal_stamp(home) == proof and retired_thread_state(home, row) == "purged"
                and _thread_record(work, tid) is None)

    def birth():
        if not current():
            return False
        parts = ledger.parent.relative_to(home.owner_home_dir).parts
        os.close(open_directory_beneath(home.owner_home_dir, parts, create=True))
        return True

    with ExitStack() as held:
        locked = False

        def write(operation, *, final_batch=False):
            nonlocal locked
            if not locked:
                try:
                    _owner_path(home, ledger.parent)
                except FileNotFoundError:
                    # 旁树还在而账本目录已消失时，须先在写门内重新证明退休。
                    if not work.request.run_write(birth):
                        return False
                held.enter_context(_ledger_write(work.request, ledger))
                locked = True
            # 在复核之前判断本片是否还能开工，不能因复核本身耗时放弃已准入的单项。
            return work.request.run_write(lambda: (final_batch or not work.exhausted()) and current() and operation())

        packed = retired_segment_path(root, tid)
        while packed is not None:
            if work.exhausted() or not write(lambda: purge_retired_segment_path(root, tid, packed)):
                return False
            work.items += 1
            work.deleted += 1
            packed = retired_segment_path(root, tid)
        for name in ("evidence", "archive"):
            path = root / name / tid
            try:
                _owner_path(home, path)
            except FileNotFoundError:  # absent: 退休线程可能没有这类旁树
                continue
            for target, info, directory in _retired_tree_entries(path):
                if work.exhausted() or (name == "evidence" and not directory and target.name.endswith(".json")):
                    return False
                if not write(lambda: _delete_retired_entry(work, target, info, directory)):
                    return False
                work.items += 1
        for target, info in metadata:
            if work.exhausted() or not write(lambda: _delete_retired_entry(work, target, info, False, ledger=ledger)):
                return False
            work.items += 1

        def erase_compact_packs():
            # 本线程的分片收尾仍沿用原有界批次，不会因片预算耗尽而永远无法收尾。
            work.deleted += _packed_compact(work, tid, "purge")
            return True

        if _packed_compact(work, tid, "present") and not write(erase_compact_packs, final_batch=True):
            return False
    return True


# LLM: 等待/未知行结束本轮且保留精确字节位置；complete 只表示本轮结束，不授予清扫权。
# 函数用途: 消费一个受预算限制的退休证明窗口。
def _retired_slice(work, root, cursor):
    while not work.exhausted():
        page = _journal_page(work, cursor["journal_offset"])
        if not page.rows:
            if page.complete and page.next_offset == cursor["journal_offset"]:
                return True, ""
            if page.next_offset > cursor["journal_offset"]:
                work.skip("retired_thread_malformed")
                cursor["journal_offset"] = page.next_offset
                continue
            work.skip("retired_thread_unknown")
            work.error("retired_thread_state_unknown", "data/retention/retired_threads.jsonl")
            cursor.update(phase="live", after="")
            return True, "retired_thread_unknown"
        row = page.rows[0]
        state = retired_thread_state(work.request.home, row)
        if state in {"waiting", "unknown"}:
            work.skip("retired_thread_" + state)
            if state == "unknown":
                work.error("retired_thread_state_unknown", "data/retention/retired_threads.jsonl")
            cursor.update(phase="live", after="")
            return True, "retired_thread_" + state
        if state == "restored":
            work.skip("restored")
            work.items += 1
        else:
            latest, proof = _latest_retirement(work, row, page.next_offset, cursor)
            if latest == "pending":
                return False, "budget_exhausted" if work.exhausted() else "retired_journal_changed"
            if latest == "undecidable":
                work.skip("retired_thread_undecidable")
                work.error("retired_thread_state_unknown", "data/retention/retired_threads.jsonl")
                cursor["journal_offset"] = page.next_offset
                work.retired_probe = None
                continue
            if latest == "unknown":
                work.skip("retired_thread_unknown")
                work.error("retired_thread_state_unknown", "data/retention/retired_threads.jsonl")
                cursor.update(phase="live", after="")
                return True, "retired_thread_unknown"
            if latest == "superseded":
                work.skip("superseded_retirement")
                cursor["journal_offset"] = page.next_offset
                continue
            if work.exhausted():
                return False, "budget_exhausted"
            try:
                before = work.items
                done = _purge_retired(work, root, row, proof)
                if work.items == before and not work.exhausted():
                    work.items += 1
            except _PendingOffsets:
                work.skip("retired_offset_database_pending")
                cursor.update(source=0, directory={})
                return True, "retired_offset_database_pending"
            except BlockingIOError:
                work.skip("lock_busy")
                return False, "lock_busy"
            if not done:
                return False, "budget_exhausted" if work.exhausted() else "retired_thread_changed"
        cursor["journal_offset"] = page.next_offset
        work.retired_probe = None
        if page.complete:
            return True, ""
    return False, "budget_exhausted"


# LLM: 首线程使用独立标记额度；超额保留整树并推进，轮次完成与逐线程错误分开表达。
# 函数用途: 执行一个受预算限制的 compact 可达性维护片。
@sqlite_connection_scope(enabled=True)
def maintain_compact_reachability_lane(request: StorageLaneRequest) -> dict:
    work = _LaneWork(request)
    cursor = {
        "after": "",
        "source": request.cursor.get("source", 0),
        "directory": request.cursor.get("directory", {}),
        "cycle_generation": lane_cycle_generation(request.cursor),
        "journal_offset": max(0, int(request.cursor.get("journal_offset", 0))),
        "phase": "retired" if request.cursor.get("phase") == "retired" else "live",
    }
    name = request.cursor.get("thread_file")
    if isinstance(name, str) and name.endswith(".jsonl") and Path(name).name == name:
        cursor["thread_file"] = name
    if request.legal_hold:
        return work.receipt(request.cursor, True, "legal_hold")
    if request.budget.exhausted():
        return work.receipt(cursor, False, "budget_exhausted")
    root = Path(request.home.owner_compact_dir)
    try:
        try:
            _owner_path(request.home, root)
        except FileNotFoundError:
            cursor.update(phase="live", source=0, directory={}, cycle_generation=lane_cycle_generation(cursor, wrapped=True))
            return work.receipt(cursor, True)
        incomplete = False
        if cursor["phase"] == "live":
            owner = Path(request.home.owner_home_dir)
            source = cursor["source"]
            if type(source) is not int or not 0 <= source <= len(_LIVE_SOURCES):
                source = 0
                cursor.update(source=0, directory={})
            while source < len(_LIVE_SOURCES):
                if (work.items or work._allowance_used) and work.exhausted():
                    return work.receipt(cursor, False, "budget_exhausted")
                name = cursor.get("thread_file")
                if name is None:
                    if _LIVE_SOURCES[source] == 'segments':
                        name, resume, visited, complete = next_packed_thread(root, cursor["directory"])
                    else:
                        parts = (root / _LIVE_SOURCES[source]).relative_to(owner).parts
                        name, resume, visited, complete = lane_directory_entry(
                            owner, parts, cursor["directory"], require_dir_fd=os.name != "nt",
                        )
                    if complete:
                        source += 1
                        cursor.update(source=source, directory={})
                        continue
                    work.items += visited
                    cursor["directory"] = resume
                    name = _live_candidate(work, root, source, name) if name is not None else None
                    if name is None:
                        continue
                    cursor.update(after=name, thread_file=name)
                    if work.budget.max_items <= work.items:
                        return work.receipt(cursor, False, "budget_exhausted")
                tid = name[:-6]
                first = False
                try:
                    with work.thread_allowance(max_items=work.budget.max_items) as first:
                        try:
                            thread = _thread_record(work, tid)
                        except _BudgetExceeded:
                            raise
                        except (OSError, ValueError, TypeError, KeyError):
                            thread = None
                        if thread is None:
                            work.sweep_state = None
                            work.skip("thread_record_unavailable")
                        elif not _live_thread(work, root, tid, thread):
                            return work.receipt(cursor, False, "budget_exhausted")
                    if thread is None:
                        # 退休台账的名称查找不是线程标记，继续遵守原片预算。
                        _count_untracked(work, root, tid)
                except BlockingIOError:
                    work.skip("lock_busy")
                    return work.receipt(cursor, False, "lock_busy")
                except _BudgetExceeded:
                    if not first:
                        return work.receipt(cursor, False, "budget_exhausted")
                    work.sweep_state = None
                    work.skip("mark_budget_exceeded")
                except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
                    work.error("compact_reachability_incomplete", "conversations/" + name)
                    incomplete = True
                cursor.pop("thread_file", None)
            cursor.update(phase="retired", after="", source=0, directory={})
        done, deferred = _retired_slice(work, root, cursor)
        if done:
            cursor.update(phase="live", after="", cycle_generation=lane_cycle_generation(cursor, wrapped=True))
        return work.receipt(
            cursor, done, "reachability_incomplete" if incomplete else deferred
        )
    except _BudgetExceeded:
        return work.receipt(cursor, False, "budget_exhausted")
    except FileNotFoundError:
        return work.receipt(cursor, True)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        work.error("compact_reachability_incomplete", "compact")
        return work.receipt(cursor, False, "reachability_incomplete")
