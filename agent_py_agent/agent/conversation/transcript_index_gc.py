"""消息清单是唯一索引根；首拍只记证明，宽限期后重读当前根再清扫。"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import stat
from contextlib import ExitStack
from itertools import islice
from pathlib import Path

from ..common.json_io import locked_json_path
from ..common.nofollow_fs import unlink_file_beneath
from ..user_space import kept_files
from ..user_space.storage_lanes import (
    STORAGE_LANE_CURSOR_MAX_BYTES,
    StorageLaneRequest,
    lane_cycle_generation,
    lane_directory_entry,
)
from .hamt_reachability import (
    HAMT_MARK_MAX_NODES,
    HAMT_SWEEP_GRACE_SECONDS,
    _bounded_read,
    _BudgetExceeded,
    _Directory,
    _LaneWork,
    _MeasuredIndex,
    _owner_path,
    mark_reachable_nodes,
)
from .immutable_node_store import ImmutableNodeStore
from .message_scan import transcript_manifest, transcript_write_boundary, transcript_write_lock
from .transcript_position_index import (
    quiesce_transcript_derived,
    transcript_derived_hot,
    transcript_derived_paths,
    transcript_derived_stamp,
)

# 同时保留独立宽限证明的线程数上限，避免串行等待七天且保持游标有界。
TRANSCRIPT_INDEX_PENDING_MAX_COUNT = 48


def _has_thread_index(home, messages, tid):
    archive = messages / "archive"
    try:
        with _Directory(archive) as directory:
            if not stat.S_ISDIR(directory.stamp(tid).st_mode):
                return False
        _owner_path(home, archive / tid / "index")
    except FileNotFoundError:
        return False
    except OSError:
        # 交给线程边界报告异常目录，其他线程仍可继续。
        return True
    return True


# LLM: 必须持有与消息写者完全相同的 <tid>.jsonl 锁；只增加计量，不更改 manifest 解析规则。
# 函数用途: 验证当前规范消息清单及其全部索引节点。
def _mark_current(work, messages, tid):
    manifest_path = messages / (tid + ".manifest.json")
    raw = _bounded_read(work, messages, (manifest_path.name,))
    if json.loads(raw).get("phase") == "prepared":
        raise OSError("transcript rotation is still in flight")
    work.read(len(raw))
    manifest = transcript_manifest(messages / (tid + ".jsonl"))
    if manifest is None:
        raise OSError("transcript manifest is unavailable")
    index = _MeasuredIndex(messages, ("archive", tid, "index"), work)
    result = mark_reachable_nodes(index, [manifest["index"]], max_nodes=HAMT_MARK_MAX_NODES)
    if not result.complete:
        if not result.dangling:
            raise _BudgetExceeded("transcript HAMT mark node allowance exhausted")
        raise OSError("transcript index mark is incomplete")
    return result, manifest["index"]["ref"]["sha256"] if manifest["index"] is not None else ""


def _old_unreachable(db, reachable, cutoff):
    # refs=0 的覆盖索引排除所有入边/固定引用，已完整标记的活根还可能来自旧的散文件。
    rows = db.execute("SELECT name FROM nodes WHERE refs=0 AND touched<? ORDER BY touched,name", (cutoff,))
    return (name for (name,) in rows if name not in reachable)


def _packed_due(nodes, reachable, cutoff):
    if not nodes.exists():
        return False
    with nodes.connection() as db:
        return any(True for _ in _old_unreachable(db, reachable, cutoff))


def _sweep_packed(work, nodes, reachable, cutoff):
    # 真实轮转产生 95 个散文件扫描看不见的旧节点。保持消息写锁，按原计量和写门提交。
    if work.exhausted():
        return False
    budget = work._active_budget()
    remaining = budget.max_items - work.items

    def collect():
        deleted = 0
        with nodes.connection(write=True) as db:
            while deleted < remaining and budget.remaining_ms() > 0:
                names = tuple(islice(_old_unreachable(db, reachable, cutoff), remaining - deleted))
                if not names:
                    return deleted, True
                for name in names:
                    if budget.remaining_ms() <= 0:
                        return deleted, False
                    nodes._delete_unreferenced(db, name)
                    deleted += 1
        return deleted, False

    removed, complete = work.request.run_write(collect)
    work.items += removed
    work.deleted += removed  # SQLite 只腾出可复用页，不计物理释放字节。
    return complete


# LLM: pending 不存节点列表；第二拍只能在原 marked_at 的宽限期结束后执行，且总是重标当前根。
# 函数用途: 准备或消费一个线程的两阶段索引清扫证明。
def _thread_slice(work, messages, tid, pending):
    namespace = _owner_path(work.request.home, messages / "archive" / tid / "index")
    result, digest = _mark_current(work, messages, tid)
    started = work.request.now
    if pending is not None:
        started = pending.get("marked_at")
        if type(started) not in (float, int) or not math.isfinite(started):
            raise OSError("invalid transcript mark time")
        if work.request.now < started + HAMT_SWEEP_GRACE_SECONDS:
            return pending
    nodes = ImmutableNodeStore(messages, ("archive", tid, "index"))
    cutoff = min(started, work.request.now) - HAMT_SWEEP_GRACE_SECONDS
    packed = _packed_due(nodes, result.reachable, cutoff)
    if not packed and not work.preview(namespace, result.reachable, started):
        return pending if work.sweep_state is not None else None
    with transcript_write_boundary(
        messages / (tid + ".jsonl"), blocking=False
    ):
        _owner_path(work.request.home, namespace)
        result, digest = _mark_current(work, messages, tid)
        if pending is None:
            work.sweep_state = None
            return {"tid": tid, "root_sha": digest, "marked_at": started, "candidates": 1}
        if packed:
            # 首次预读之后根/节点可能已复用；在原写锁和 SQLite 写事务内以当前事实裁决。
            if not nodes.exists():
                work.skip("packed_index_gone")
            elif not _sweep_packed(work, nodes, result.reachable, cutoff):
                work.sweep_state = {"namespace": str(namespace.relative_to(work.request.home.owner_home_dir)), "scan": {}}
                return pending
            if not work.preview(namespace, result.reachable, started):
                return pending if work.sweep_state is not None else None
        complete = work.sweep(namespace, result.reachable, started)
        return None if complete else pending


# LLM: 首线程额度耗尽只保护并跳过本线程；后续线程普通片用尽则保留续点，下片获得首线程额度。
# 函数用途: 隔离一个线程的失败，保留其他健康线程继续维护的机会。
def _try_thread(work, messages, tid, pending, *, discovered=False):
    before = work.items
    first = False
    try:
        with work.thread_allowance(max_items=work.budget.max_items) as first:
            return "ok", _thread_slice(work, messages, tid, pending)
    except BlockingIOError:
        work.skip("lock_busy")
        return "lock_busy", pending
    except _BudgetExceeded:
        if first:
            work.sweep_state = None
            work.skip("mark_budget_exceeded")
            return "mark_budget_exceeded", None
        return "budget_exhausted", pending
    except FileNotFoundError:
        work.sweep_state = None
        if pending is not None:
            work.skip("pending_root_gone")
            return "ok", None
        work.error("transcript_index_incomplete", "messages/archive/" + tid)
        return "error", None
    except sqlite3.Error as exc:
        match exc:
            case sqlite3.Error(sqlite_errorname=reason):
                work.sweep_state = None
                work.skip("packed_index_unverified")
                work.error("transcript_index_" + reason, "messages/archive/" + tid)
                return "error", None
            case _:
                raise
    except (OSError, ValueError, TypeError, KeyError):
        work.sweep_state = None
        work.error("transcript_index_incomplete", "messages/archive/" + tid)
        return "error", None
    finally:
        if not discovered and work.items == before:
            work.items += 1


# LLM: 旧单线程字典只迁移形状，不重置 marked_at；root 必须匹配本所有者本次发现的规范消息根。
# 函数用途: 读取有界且按会话根区分身份的待清扫证明。
def _pending_rows(work, cursor, runtime):
    home = work.request.home
    rows = cursor.get("pending", [])
    if isinstance(rows, dict):
        index = cursor["root_index"]
        if index == 0:
            rows = [{**rows, "root": "conversations"}]
        else:
            rows = []
            work.skip("pending_root_gone")
    if not isinstance(rows, list):
        work.skip("pending_invalid")
        return []
    result, seen = [], set()
    for row in rows:
        if not isinstance(row, dict) or len(result) >= TRANSCRIPT_INDEX_PENDING_MAX_COUNT:
            work.skip("pending_invalid")
            continue
        root, tid, started = row.get("root"), row.get("tid"), row.get("marked_at")
        try:
            valid_time = type(started) in (float, int) and math.isfinite(started)
        except OverflowError:
            valid_time = False
        if (
            not isinstance(root, str) or not isinstance(tid, str)
            or not tid or Path(tid).name != tid or tid in {".", ".."}
            or not valid_time
            or not isinstance(row.get("root_sha"), str)
            or type(row.get("candidates")) is not int or row["candidates"] < 1
            or (root, tid) in seen
        ):
            work.skip("pending_invalid")
            continue
        seen.add((root, tid))
        if not _valid_conversation_root(root, runtime):
            work.skip("pending_root_gone")
            continue
        try:
            _owner_path(home, home.owner_home_dir / root / "messages/archive" / tid / "index")
        except FileNotFoundError:
            work.skip("pending_root_gone")
            continue
        except OSError:
            work.error("transcript_index_incomplete", "messages/archive/" + tid)
            continue
        proof = {key: row[key] for key in ("root", "tid", "root_sha", "marked_at", "candidates")}
        if not _append_pending(work, cursor, result, proof):
            work.skip("pending_full")
    return result


# LLM: 数量和最终回执游标字节数同时封顶；无法登记只多保留孤儿，不授予删除权。
# 函数用途: 尝试为另一个线程保存独立的宽限起点。
def _append_pending(work, cursor, pending, row):
    if len(pending) >= TRANSCRIPT_INDEX_PENDING_MAX_COUNT:
        return False
    candidate = {**cursor, "pending": [*pending, row]}
    encoded = json.dumps(work.receipt(candidate, False)["cursor"], separators=(",", ":"), allow_nan=False)
    # 同一回执可能同时保存发现和清扫两个原生续点，宽限证明为它们留出余量。
    proof_bytes = len(json.dumps(pending + [row], separators=(",", ":"), allow_nan=False))
    if (len(encoded) > STORAGE_LANE_CURSOR_MAX_BYTES - 1024
            or proof_bytes > STORAGE_LANE_CURSOR_MAX_BYTES // 4):
        return False
    pending.append(row)
    return True



# 消息、线程和清单均已缺失时，派生文件删除前仍须达到的最小年龄。
_TRANSCRIPT_ORPHAN_GRACE_SECONDS = 24 * 60 * 60


def _workspace_runtime(home):
    try:
        return (*Path(home.owner_workspace_dir).relative_to(home.owner_home_dir).parts, "runtime", "workspaces")
    except ValueError:
        return None


def _valid_name(value):
    return (isinstance(value, str) and value not in {"", ".", ".."}
            and not any(part in value for part in ("/", "\\", "\x00")))


def _valid_conversation_root(value, runtime):
    if value == "conversations":
        return True
    if not isinstance(value, str) or runtime is None:
        return False
    parts = Path(value).parts
    return (len(parts) == len(runtime) + 2 and parts[:-2] == runtime
            and _valid_name(parts[-2]) and parts[-1] == "conversations")


def _next_conversation(work, cursor, runtime):
    owner = Path(work.request.home.owner_home_dir)
    if cursor["root_index"] == 0:
        return owner / "conversations"
    if runtime is None:
        return None
    while "scope" not in cursor:
        if work.exhausted():
            raise _BudgetExceeded("workspace scope discovery")
        name, resume, visited, complete = lane_directory_entry(
            owner, runtime, cursor.get("scope_directory", {}), require_dir_fd=os.name != "nt")
        work.items += visited
        if complete:
            return None
        cursor["scope_directory"] = resume
        if _valid_name(name):
            scope = owner.joinpath(*runtime, name)
            try:
                _owner_path(work.request.home, scope)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                work.error("transcript_scope_incomplete", str(scope.relative_to(owner)))
                continue
            cursor["scope"] = name
    return owner.joinpath(*runtime, cursor["scope"], "conversations")


def _finish_conversation(cursor):
    cursor.pop("thread", None)
    cursor.pop("scope", None)
    cursor.pop("derived_directory", None)
    cursor.pop("derived_candidate", None)
    cursor.pop("archive_done", None)
    cursor.setdefault("scope_directory", {})
    cursor.update(root_index=1, after="", directory={})


def _exists(path):
    if kept_files.active_ref(path) is not None:
        return kept_files.exists(path)
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def _derived_orphan_proof(hot, thread, cutoff):
    if _exists(hot) or _exists(thread) or _exists(hot.with_suffix(".manifest.json")):
        return {}
    proof = {}
    for member in transcript_derived_paths(hot):
        info = transcript_derived_stamp(member)
        if info is None:
            continue
        if info.st_mtime >= cutoff:
            return {}
        proof[member] = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    return proof


def _try_derived_orphan(work, hot):
    owner = Path(work.request.home.owner_home_dir)
    thread = hot.parent.parent / "threads" / f"{hot.stem}.json"
    cutoff = work.request.now - _TRANSCRIPT_ORPHAN_GRACE_SECONDS
    try:
        if _exists(thread.parent):
            _owner_path(work.request.home, thread.parent)
        proof = _derived_orphan_proof(hot, thread, cutoff)
        if not proof:
            return
        with ExitStack() as locks:
            in_owner_db = locks.enter_context(transcript_write_lock(hot, blocking=False))
            if _exists(thread.parent):
                _owner_path(work.request.home, thread.parent)
                locks.enter_context(locked_json_path(thread, blocking=False, birth_commit=work.request.run_write))
            locks.enter_context(quiesce_transcript_derived(hot))
            if in_owner_db:
                locks.enter_context(kept_files.transaction(owner, scope="user", durable=False, wait_ms=0))
            if _derived_orphan_proof(hot, thread, cutoff) != proof:
                work.skip("transcript_derived_changed")
                return
            for member, identity in proof.items():
                work.request.run_write(lambda member=member: unlink_file_beneath(owner, member.relative_to(owner).parts))
                work.deleted += 1
                work.freed += identity[2]
    except BlockingIOError:
        work.skip("transcript_derived_busy")
    except (OSError, ValueError):
        work.error("transcript_derived_orphan_unreadable", str(hot.relative_to(owner)))


def _sweep_derived(work, cursor, messages):
    owner = Path(work.request.home.owner_home_dir)
    parts = messages.relative_to(owner).parts
    while not work.exhausted():
        candidate = cursor.pop("derived_candidate", None)
        if candidate is None:
            name, resume, visited, complete = lane_directory_entry(
                owner, parts, cursor.get("derived_directory", {}), require_dir_fd=os.name != "nt")
            if complete:
                return True
            work.items += visited
            cursor["derived_directory"] = resume
            hot = transcript_derived_hot(messages / name) if _valid_name(name) else None
            if hot is None:
                continue
            if work.exhausted():
                cursor["derived_candidate"] = hot.name
                return False
        elif _valid_name(candidate) and candidate.endswith(".jsonl"):
            hot = messages / candidate
            work.items += 1
        else:
            continue
        _try_derived_orphan(work, hot)
    return False

# LLM: pending 独立计时，等待项不占据发现续点；轮次完成与宽限/逐线程错误分开表达。
# 函数用途: 对本所有者各规范会话根执行一个可续跑的消息索引维护片。
def maintain_transcript_index_lane(request: StorageLaneRequest) -> dict:
    work = _LaneWork(request)
    cursor = {
        "root_index": max(0, int(request.cursor.get("root_index", 0))),
        "after": "",
        "directory": request.cursor.get("directory", {}),
        "cycle_generation": lane_cycle_generation(request.cursor),
    }
    if request.cursor.get("scan_incomplete") is True:
        cursor["scan_incomplete"] = True
    for field in ("scope_directory", "derived_directory"):
        if isinstance(request.cursor.get(field), dict):
            cursor[field] = request.cursor[field]
    for field in ("scope", "derived_candidate"):
        if _valid_name(request.cursor.get(field)):
            cursor[field] = request.cursor[field]
    if request.cursor.get("archive_done") is True:
        cursor["archive_done"] = True
    if cursor["root_index"] and "scope_directory" not in cursor and "scope" not in cursor:
        cursor["root_index"] = 0
    tid = request.cursor.get("thread")
    if isinstance(tid, str) and tid and Path(tid).name == tid and tid not in {".", ".."}:
        cursor["thread"] = tid
    if request.legal_hold:
        return work.receipt(request.cursor, True, "legal_hold")
    # 原字典也在零预算时保留，不能因一次只读空片遗失已等待的宽限证明。
    if "pending" in request.cursor:
        cursor["pending"] = request.cursor["pending"]
    if request.budget.exhausted():
        return work.receipt(cursor, False, "budget_exhausted")
    try:
        runtime = _workspace_runtime(request.home)
        pending = _pending_rows(work, cursor, runtime)
        cursor["pending"] = pending
        if "after" in request.cursor and "directory" not in request.cursor:
            cursor["root_index"] = 0
        processed = set()
        resume = work.sweep_state and work.sweep_state["namespace"]
        ordered = sorted(pending, key=lambda row: (
            str(Path(row["root"]) / "messages/archive" / row["tid"] / "index") != resume
        ))
        phase_two_ran = False
        for row in ordered:
            if request.now < row["marked_at"] + HAMT_SWEEP_GRACE_SECONDS:
                work.skip("pending_grace")
                continue
            if phase_two_ran:
                continue
            if work._allowance_used and work.exhausted():
                return work.receipt(cursor, False, "budget_exhausted")
            phase_two_ran = True
            messages = Path(request.home.owner_home_dir) / row["root"] / "messages"
            status, replacement = _try_thread(work, messages, row["tid"], row)
            if status in {"lock_busy", "budget_exhausted"}:
                return work.receipt(cursor, False, status)
            processed.add((row["root"], row["tid"]))
            if replacement is None:
                pending.remove(row)
            elif work.sweep_state is not None:
                return work.receipt(cursor, False, "budget_exhausted")
        while (conversation := _next_conversation(work, cursor, runtime)) is not None:
            try:
                messages = _owner_path(request.home, conversation / "messages")
            except FileNotFoundError:
                _finish_conversation(cursor)
                continue
            except OSError:
                work.error("transcript_index_incomplete", "messages")
                cursor["scan_incomplete"] = True
                work.sweep_state = None
                _finish_conversation(cursor)
                continue
            root_key = str(conversation.relative_to(request.home.owner_home_dir))
            known = processed | {(row["root"], row["tid"]) for row in pending}
            archive = messages / "archive"
            parts = archive.relative_to(request.home.owner_home_dir).parts
            while not cursor.get("archive_done"):
                if (work.items or work._allowance_used) and work.exhausted():
                    return work.receipt(cursor, False, "budget_exhausted")
                tid = cursor.get("thread")
                if tid is None:
                    tid, resume, visited, complete = lane_directory_entry(
                        Path(request.home.owner_home_dir), parts, cursor["directory"], require_dir_fd=os.name != "nt",
                    )
                    if complete:
                        cursor["archive_done"] = True
                        cursor["directory"] = {}
                        break
                    work.items += visited
                    cursor["directory"] = resume
                    if tid is None or (root_key, tid) in known or not _has_thread_index(request.home, messages, tid):
                        continue
                    if len(pending) >= TRANSCRIPT_INDEX_PENDING_MAX_COUNT:
                        work.skip("pending_full")
                        continue
                    cursor["thread"] = tid
                    cursor["after"] = tid
                    if work.budget.max_items <= work.items:
                        return work.receipt(cursor, False, "budget_exhausted")
                status, replacement = _try_thread(work, messages, tid, None, discovered=True)
                if status in {"lock_busy", "budget_exhausted"}:
                    return work.receipt(cursor, False, status)
                if replacement is not None:
                    if not _append_pending(work, cursor, pending, {**replacement, "root": root_key}):
                        work.skip("pending_full")
                if work.sweep_state is not None:
                    return work.receipt(cursor, False, "budget_exhausted")
                cursor.pop("thread", None)
            if not _sweep_derived(work, cursor, messages):
                return work.receipt(cursor, False, "budget_exhausted")
            _finish_conversation(cursor)
        cursor.pop("scope_directory", None)
        covered = not cursor.pop("scan_incomplete", False)
        cursor.update(root_index=0, after="", directory={}, cycle_generation=lane_cycle_generation(cursor, wrapped=covered))
        if not pending:
            cursor.pop("pending", None)
        return work.receipt(
            cursor, True, "reachability_incomplete" if work.errors or not covered else ""
        )
    except _BudgetExceeded:
        return work.receipt(cursor, False, "budget_exhausted")
    except BlockingIOError:
        work.skip("lock_busy")
        return work.receipt(cursor, False, "lock_busy")
    except (OSError, ValueError, TypeError, KeyError):
        if not isinstance(cursor.get("pending"), list):
            cursor.pop("pending", None)
        work.error("transcript_index_incomplete", "messages/archive")
        return work.receipt(cursor, False, "reachability_incomplete")
