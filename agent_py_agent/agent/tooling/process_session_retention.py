# LLM: 只消费原进程目录的退役责任；目录锁有界，变更经原协调写门，未知状态保留，不扫描 job 名推断归属。
# 模块用途: 按游标维护进程终态、孤儿侧车和已经登记的后台日志。
from __future__ import annotations

import json
import math
import os
import re
import stat
import tempfile
import time
from pathlib import Path

from ..common.directory_lock import locked_private_directory
from ..common.nofollow_fs import (
    ManagedFileReadLimitExceeded,
    open_directory_beneath,
    read_bytes_beneath,
)
from ..gateway_parts.io import cleanup_orphan_lock_files
from ..user_space.storage_lanes import (
    STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT,
    STORAGE_LANE_SLICE_BYTES,
    STORAGE_LANE_SLICE_ENTRIES,
    STORAGE_LANE_SLICE_MS,
    StorageLaneRequest,
    lane_cycle_generation,
    lane_directory_entry,
    owner_retention_override,
)
from .process_registry import _process_instance_terminated
from .process_session_cleanup import _extract_prior_obligations
from .process_session_commit import process_list_upkeep_candidate, vacuum_process_list
from .process_session_records import (
    MANAGED_PROCESS_SESSION_SCHEMAS,
    PROCESS_TERMINAL_STATUSES,
    validate_process_record,
    validate_session_id,
)
from .process_session_store import (
    PROCESS_LOST_REASON,
    ProcessSessionStore,
    _activation_exit_confirmed,
    _completion_obligation_finished,
    _process_list_stamp,
    _record_ttl_expired,
    _unlink_session_if_unchanged,
    process_session_store_root,
)

_OPEN_UNLINK_STAT_BY_DIR_FD = os.open in os.supports_dir_fd and os.unlink in os.supports_dir_fd and os.stat in os.supports_dir_fd
_OPEN_STAT_BY_DIR_FD = os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd
_OPEN_BY_DIR_FD = os.open in os.supports_dir_fd

# 已结束后台命令日志的默认保留天数。
BACKGROUND_JOB_LOG_RETENTION_DAYS = 7
# 日志退役台账已消费前缀达到该字节数时尝试压缩。
BACKGROUND_LOG_RETIREMENT_COMPACT_BYTES = 1 * 1024 * 1024
# 对同一进程目录执行终态 TTL 裁剪的最短间隔秒数。
_PROCESS_SESSION_LANE_PRUNE_INTERVAL_SECONDS = 3600
# 等待原进程目录锁的最长毫秒数，超时按锁忙留待下一片。
_PROCESS_SESSION_LANE_LOCK_WAIT_MS = 20
# 索引每次只使用本片剩余预算，最多留 20ms 给独立回收。
_PROCESS_LIST_UPKEEP_MAX_MS = 20


# LLM: 回调只约束原锁准入，不打断已经开始的原子提交。
# 函数用途: 为进程目录锁生成有界等待检查。
def _bounded_wait(deadline):
    def check():
        if time.monotonic() >= deadline:
            raise BlockingIOError("process_session_lock_busy")
    return check


# LLM: 从绝对锚逐层 lstat，拒绝链接、父级穿越及非目录；从不创建路径。
# 函数用途: 检查通道即将进入的完整目录链。
def _real_directories(path):
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        return False
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        if not stat.S_ISDIR(os.lstat(current).st_mode):
            return False
    return True


def _matches_remount_proof(row, parent, info):
    return (stat.S_ISDIR(parent.st_mode) and parent.st_dev == info.st_dev
            and row.get("remount_proof") == [parent.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns])


# LLM: 缺失与身份变化仅结束这条责任，不授权删除新文件；路径须来自合法台账且父链不含链接。
# 函数用途: 取符合规范日志名、根及原始 inode 身份的普通单链接文件状态。
def _log_identity(row):
    path = Path(row["output_file"])
    if (not path.is_absolute() or ".." in path.parts or path.parent.name != ".background_jobs"
            or str(path.parent) != row["log_root"] or not re.fullmatch(r"job-\d+\.log", path.name)):
        return None
    try:
        if not _real_directories(path.parent):
            return None
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_ino != row["ino"]:
        return None
    if info.st_dev == row["dev"]:
        return info
    try:
        parent = path.parent.lstat()
    except FileNotFoundError:
        return None
    if _matches_remount_proof(row, parent, info):
        return info
    return None


# LLM: 只接受冻结 schema 及有限数值时间；坏行不能被当成过期，也不能跳过后丢失责任。
# 函数用途: 解码一条完整台账行并验证游标可消费的最小合同。
def _decode_row(raw):
    row = json.loads(raw)
    if not isinstance(row, dict) or row.get("schema") != "background_log_retirement.v1":
        raise ValueError("background_log_retirement_schema_unknown")
    validate_session_id(row.get("session_id"))
    if any(type(row.get(key)) is not str or not row[key] for key in ("output_file", "log_root")):
        raise ValueError("background_log_retirement_path_invalid")
    if any(type(row.get(key)) is not int or row[key] < 0 for key in ("dev", "ino")):
        raise ValueError("background_log_retirement_identity_invalid")
    finished = row.get("finished_at")
    if type(finished) not in (int, float) or not math.isfinite(finished) or finished < 0:
        raise ValueError("background_log_retirement_time_unknown")
    return row


# LLM: 目录和叶均在打开前后核验；返回的二进制句柄由调用方关闭，拒绝链接及多链接文件。
# 函数用途: 安全打开可按字节续读的日志退役台账。
def _open_ledger(root):
    if not _real_directories(root):
        raise OSError("process_session_root_unsafe")
    path = root / ".log_retirement.jsonl"
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise OSError("background_log_retirement_ledger_unsafe")
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        opened, current = os.fstat(descriptor), path.lstat()
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino)
                or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)):
            raise OSError("background_log_retirement_ledger_changed")
        return os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise


# LLM: 此对象只活一片，回执不含私有绝对路径；cursor 仍由上游维护权威发布。
# 类用途: 归集通道预算、阶段续点和实际回收计量。
class _Pass:
    def __init__(self, request, root):
        self.request, self.root = request, root
        source = request.budget
        self.budget = source.capped(
            items=STORAGE_LANE_SLICE_ENTRIES, size=STORAGE_LANE_SLICE_BYTES, ms=STORAGE_LANE_SLICE_MS,
        )
        self.result = {"cursor": {"next_prune_at": request.cursor.get("next_prune_at", 0.0),
                                  "log_offset": request.cursor.get("log_offset", 0),
                                  "phase": request.cursor.get("phase", "prune")},
                       "complete": False, "items": 0, "bytes": 0, "deleted_items": 0,
                       "freed_bytes": 0, "skipped": {}, "backlog": 0, "oldest_due_age_seconds": 0.0, "errors": []}
        cursor = self.result["cursor"]
        next_prune, offset, phase = cursor["next_prune_at"], cursor["log_offset"], cursor["phase"]
        self.ledger_generation = None
        if type(phase) is str and "@" in phase:
            phase, generation = phase.split("@", 1)
            try:
                dev, ino = generation.split(":")
                self.ledger_generation = (int(dev), int(ino))
                if min(self.ledger_generation) < 0:
                    phase = "invalid"
            except (ValueError, TypeError):
                phase = "invalid"
        self.phase = phase
        generation = lane_cycle_generation(request.cursor)
        self.result["cycle_generation"] = cursor["cycle_generation"] = generation
        reap_after = request.cursor.get("reap_after", "")
        self.invalid_cursor = (type(next_prune) not in (int, float) or not math.isfinite(next_prune) or next_prune < 0
                               or type(offset) is not int or offset < 0
                               or type(phase) is not str
                               or phase not in {"prune", "reap_hosts", "launch_locks", "root_locks", "logs", "compact"}
                               or (phase == "reap_hosts" and not _valid_reap_after(reap_after)))
        if self.invalid_cursor:
            self.result["cursor"] = {"next_prune_at": 0.0, "log_offset": 0, "phase": "prune"}
        else:
            for key in ("prune_directory", "reap_directory"):
                if isinstance(request.cursor.get(key), dict):
                    cursor[key] = request.cursor[key]
            if request.cursor.get("archive_reap_completed") is True:
                cursor["archive_reap_completed"] = True
            if request.cursor.get("list_projection_pending") is True:
                cursor["list_projection_pending"] = True
        if not self.invalid_cursor and phase != "reap_hosts" and self.ledger_generation is None and offset:
            # 无代际的旧续点只能重放，不能把当前台账前缀直接认作已消费。
            self.result["cursor"].update(log_offset=0, phase="logs")
            self.phase = "logs"
            self.skip("ledger_generation_unknown")

    # phase 的后缀绑定台账 inode，避免把旧的日志续点用到换代后的文件。
    def set_phase(self, phase):
        self.phase = phase
        suffix = "" if self.ledger_generation is None else f"@{self.ledger_generation[0]}:{self.ledger_generation[1]}"
        self.result["cursor"]["phase"] = phase + suffix

    def available(self):
        return not self.budget.exhausted(self.result["items"], self.result["bytes"])

    def skip(self, code, count=1):
        skipped = self.result["skipped"]
        skipped[code] = skipped.get(code, 0) + count

    def error(self, code):
        if len(self.result["errors"]) < STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT:
            self.result["errors"].append({"code": code})

    def transaction(self):
        deadline = time.monotonic() + _PROCESS_SESSION_LANE_LOCK_WAIT_MS / 1000
        return ProcessSessionStore(self.root).transaction(wait_check=_bounded_wait(deadline))


def _valid_reap_after(value):
    # 续点只参与排序，坏文件名也必须能越过，实际读取另行校验 session_id。
    return type(value) is str and (not value or (
        value.startswith("bg-") and value.endswith(".json") and Path(value).name == value
    ))


def _recorded_instance_terminated(pid, birth):
    """缺失 PID 只能结清已经登记了宿主出生标识的实例。"""
    kind, _, value = birth.partition(":")
    if kind == "proc":
        observed = value.isascii() and value.isdecimal()
    else:
        # host: 同时承接本地化的旧 POSIX 标识和 Windows 的进程时间。
        observed = kind == "host" and bool(value.strip())
    return observed and _process_instance_terminated(pid, birth)


def _pid_slot_absent(pid):
    if os.name == "nt":
        return _process_instance_terminated(pid, "")
    try:
        os.getpgid(pid)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def _group_absent(pid):
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def _lost_host_changes(record, now):
    """在原锁外只读核对实例及进程组，只有确证结束才写终态。"""
    pid, birth = record["pid"], record["pid_birth_token"]
    if not pid or not _pid_slot_absent(pid) or not _recorded_instance_terminated(pid, birth):
        return None  # 复用原 PID 的活实例也可能属于原进程组。
    child_pid = record["child_pid"]
    child_admitted = record["child_launch_started"]
    unknown = {"status": "unknown"} if record["status"] != "unknown" else None
    if child_admitted and not child_pid:
        return unknown
    if os.name == "posix":
        if not _group_absent(pid) or (child_pid and not _group_absent(child_pid)):
            return unknown
    elif child_admitted:
        return unknown  # 该平台没有可靠的原进程组存活观察。
    if child_pid and not _recorded_instance_terminated(child_pid, record["child_pid_birth_token"]):
        return unknown
    prior = _extract_prior_obligations(record, include_top_level_bare=True)
    if prior.tree_incomplete or prior.bare_unresolved_pids or any(
        not _recorded_instance_terminated(instance["pid"], instance["birth_token"])
        for instance in prior.unresolved_instances
    ):
        return unknown
    return {"status": "exited" if child_admitted else "not_started",
            "reason": PROCESS_LOST_REASON, "finished_at": now, "exit_code": None}


def _lost_record_can_archive(record):
    return (record.get("reason") == PROCESS_LOST_REASON
            and record["status"] in PROCESS_TERMINAL_STATUSES
            and not record.get("retain_until_consumed")
            and record.get("activation_scope") is None
            and _completion_obligation_finished(record, None))


def _commit_lost_host(p, record):
    changes = None
    if record["status"] not in PROCESS_TERMINAL_STATUSES:
        try:
            changes = _lost_host_changes(record, p.request.now)
        except (OSError, OverflowError, ValueError):
            p.skip("process_state_unknown")
            p.error("process_session_scan_failed")
            return
    if changes is None and not _lost_record_can_archive(record):
        return

    def operation():
        with p.transaction() as transaction:
            current = transaction.load(record["session_id"])
            if current != record:
                return
            if changes is not None:
                current = transaction.write({**current, **changes})
            if _lost_record_can_archive(current) and (p.root / (current["session_id"] + ".json")).is_file():
                transaction.archive_session(current)

    p.request.run_write(operation)


def _read_maintenance_record(p, parts, name):
    try:
        session_id = validate_session_id(name.removesuffix(".json"))
        remaining = p.budget.max_bytes - p.result["bytes"]
        raw = read_bytes_beneath(p.root, (*parts, name), max_bytes=remaining)
        if raw is None:
            return None, 0, False
        p.result["bytes"] += len(raw)
        record = validate_process_record(json.loads(raw))
        if record["session_id"] != session_id:
            raise ValueError("managed process filename and record identity differ")
        return record, len(raw), False
    except ManagedFileReadLimitExceeded as exc:
        if p.result["bytes"] and exc.observed_bytes <= p.budget.max_bytes:
            return None, 0, True
    except (OSError, TypeError, ValueError, RecursionError):
        pass
    p.skip("process_state_unknown")
    p.error("process_session_scan_failed")
    return None, 0, False


def _reap_hosts(p):
    """Check active host records within the lane budget."""
    cursor = p.result["cursor"]
    position = cursor.get("reap_directory", {})
    while p.available():
        try:
            name, resume, visited, complete = lane_directory_entry(p.root, (), position, require_dir_fd=False)
        except (TypeError, ValueError):
            cursor.pop("reap_directory", None)
            p.skip("process_state_unknown")
            p.error("process_session_scan_failed")
            return True
        p.result["items"] += visited
        if complete:
            cursor.pop("reap_directory", None)
            return True
        if name is not None and name.startswith("bg-") and name.endswith(".json"):
            record, _, retry = _read_maintenance_record(p, (), name)
            if retry:
                return False
            if record is not None and record["schema"] in MANAGED_PROCESS_SESSION_SCHEMAS:
                _commit_lost_host(p, record)
        cursor["reap_directory"] = position = resume
        if not visited:
            return False
    return False


def _archived_record_expired(record, now):
    return (record["status"] in PROCESS_TERMINAL_STATUSES
            and not record.get("retain_until_consumed")
            and (record.get("activation_scope") is None or (
                not record.get("stop_requested") and _activation_exit_confirmed(record)))
            and _completion_obligation_finished(record, lambda _notice: True)
            and _record_ttl_expired(record, 86400.0, now))


def _prune(p):
    """Page history independently and retire one revalidated file at a time."""
    cursor = p.result["cursor"]
    history = p.root / "finished"
    position = cursor.get("prune_directory", {})
    try:
        if not _real_directories(history):
            p.skip("unsafe_path")
            return False
    except FileNotFoundError:
        pass
    else:
        parts = ("finished",)
        cursor["prune_directory"] = position
        while p.available():
            name, resume, visited, complete = lane_directory_entry(p.root, parts, position, require_dir_fd=False)
            p.result["items"] += visited
            if complete:
                break
            if name is not None and not name.startswith(".") and name.endswith(".json"):
                record, size, retry = _read_maintenance_record(p, parts, name)
                if retry:
                    return False
                if record is not None and _archived_record_expired(record, p.request.now):
                    def retire():
                        with p.transaction():
                            return _unlink_session_if_unchanged(p.root, record, record_root=history)
                    if p.request.run_write(retire):
                        p.result["deleted_items"] += 1
                        p.result["freed_bytes"] += size
            cursor["prune_directory"] = position = resume
            if not visited:
                return False
        else:
            return False
    cursor.pop("prune_directory", None)
    cursor["next_prune_at"] = p.request.now + _PROCESS_SESSION_LANE_PRUNE_INTERVAL_SECONDS
    return True


# LLM: 只做一次目录枚举；候选必须是陈旧、无数据的普通侧车，永久目录锁不参与。
# 函数用途: 在写门外判断是否真的有孤儿锁需要清扫。
def _orphan_candidates(directory, now):
    if not _real_directories(directory):
        return 0
    count = 0
    with os.scandir(directory) as entries:
        for entry in entries:
            if entry.name == ".process-sessions.lock" or not entry.name.endswith(".lock"):
                continue
            if not Path(entry.name[:-5]).suffix:
                continue
            info = entry.stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or now - info.st_mtime < 86400:
                continue
            try:
                os.lstat(directory / entry.name[:-5])
            except FileNotFoundError:
                count += 1
    return count


# LLM: 旧积压使用原试锁/身份协议的一次批次；有 dir_fd 才固定完整父链，portable 仍走原跨平台清扫器。
# 函数用途: 有真实候选时经协调写门清扫一个目录的孤儿锁。
def _locks(p, directory):
    if directory == p.root:
        cursor = p.result["cursor"]
        cursor.pop("list_projection_pending", None)
        state = _advance_list_projection(p.request, p.root, p.budget, p.result)
        if state == "blocked":
            p.skip("list_projection_record_unavailable")
        elif state == "deferred":
            p.skip("list_projection_deferred")
        if state in {"pending", "deferred"}:
            cursor["list_projection_pending"] = True
        if state == "pending":
            return True
        if not p.available():
            return state in {"blocked", "deferred"}
    try:
        count = _orphan_candidates(directory, p.request.now)
    except FileNotFoundError:
        return True
    if not count:
        return True
    p.result["backlog"] += count  # 首轮遗留积压在清扫前计量，不把它误报为稳态单条工作。
    # 与 prune 一样只在阶段入口检查预算，首轮旧积压按规格作为一个原子维护批次。
    def operation():
        with p.transaction() as transaction:
            if not _real_directories(directory):
                raise OSError("process_session_lock_directory_unsafe")
            if _OPEN_STAT_BY_DIR_FD:
                descriptor = open_directory_beneath(directory.anchor, directory.parts[1:])
                try:
                    removed = cleanup_orphan_lock_files(directory, now=p.request.now, data_sidecars_only=True,
                                                        directory_fd=descriptor)
                finally:
                    os.close(descriptor)
            else:
                removed = cleanup_orphan_lock_files(directory, now=p.request.now, data_sidecars_only=True)
            transaction.list_directory_known = directory == p.root
            return removed

    p.result["deleted_items"] += p.request.run_write(operation)
    p.result["items"] += 1
    return True


# LLM: 台账写入成功但 metadata 删除失败时责任尚未生效；任何同名记录（含坏文件）都阻止删日志。
# 函数用途: 保守检查准确 session 定位文件是否仍在。
def _record_present(root, session_id):
    try:
        os.lstat(root / (session_id + ".json"))
    except FileNotFoundError:
        return False
    return True


# LLM: fsync 不改变目录内容；缺失日志重试也同步父目录，避免先丢台账而掉电后恢复已删名字。
# 函数用途: 将规范日志目录已发生的删除同步到磁盘，不跟随链接。
def _sync_log_parent(row):
    if os.name == "nt":
        return  # Windows 没有可移植的目录 fsync，保留原平台 unlink 语义。
    path = Path(row["output_file"])
    if (not path.is_absolute() or ".." in path.parts or path.parent.name != ".background_jobs"
            or str(path.parent) != row["log_root"] or not re.fullmatch(r"job-\d+\.log", path.name)):
        return
    try:
        if not _real_directories(path.parent):
            return
        if _OPEN_BY_DIR_FD:
            descriptor = open_directory_beneath(path.anchor, path.parts[1:-1])
        else:
            descriptor = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


# LLM: 最后一次身份核验与 unlink 共用固定父 FD；portable 无 dir_fd 时复核原父链与单链接叶，不伪称同等竞态强度。
# 函数用途: 删除仍绑定台账原始身份的一个日志，返回实际释放字节。
def _unlink_log(row, expected):
    path = Path(row["output_file"])
    if _OPEN_UNLINK_STAT_BY_DIR_FD:
        descriptor = open_directory_beneath(path.anchor, path.parts[1:-1])
        try:
            info = os.stat(path.name, dir_fd=descriptor, follow_symlinks=False)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or (info.st_dev, info.st_ino) != (expected.st_dev, expected.st_ino)):
                return None
            if info.st_dev != row["dev"] and not _matches_remount_proof(row, os.fstat(descriptor), info):
                return None
            os.unlink(path.name, dir_fd=descriptor)
            os.fsync(descriptor)
            return info.st_size
        finally:
            os.close(descriptor)
    info = _log_identity(row)
    if info is None or (info.st_dev, info.st_ino) != (expected.st_dev, expected.st_ino):
        return None
    os.unlink(path)
    _sync_log_parent(row)
    return info.st_size


# LLM: 复核在原目录事务内，唯一变更在协调写门内；记录仍在、文件替换、锁忙都不能丢掉未完成的责任。
# 函数用途: 最终复核一条日志退休责任并执行一次身份绑定的删除。
def _delete_log(p, row):
    def operation():
        with p.transaction():
            if _record_present(p.root, row["session_id"]):
                return "protected", 0
            expected = _log_identity(row)
            if expected is None:
                return "changed", 0
            try:
                size = _unlink_log(row, expected)
            except FileNotFoundError:
                return "changed", 0
            return ("changed", 0) if size is None else ("deleted", size)
    return p.request.run_write(operation)


# LLM: 只消费完整行；未来、坏行、失败及预算边界都保留当前字节续点，不扫描未登记的日志。
# 函数用途: 在条目、字节和时间上限内逐条退休日志。
def _logs(p):
    offset = p.result["cursor"]["log_offset"]
    try:
        handle = _open_ledger(p.root)
    except FileNotFoundError:
        p.result["cursor"]["log_offset"] = 0
        return True
    days = owner_retention_override(p.request.home, "background_job_log_days", BACKGROUND_JOB_LOG_RETENTION_DAYS)
    with handle:
        original = os.fstat(handle.fileno())
        generation = (original.st_dev, original.st_ino)
        if p.ledger_generation is not None and p.ledger_generation != generation:
            p.skip("ledger_changed")
            offset = p.result["cursor"]["log_offset"] = 0
        p.ledger_generation = generation
        p.set_phase("logs")
        if original.st_size < offset:
            p.skip("ledger_shrank")
            p.result["cursor"]["log_offset"] = 0
            return False
        handle.seek(offset)
        while p.available():
            remaining = p.budget.max_bytes - p.result["bytes"]
            raw = handle.readline(remaining)
            p.result["bytes"] += len(raw)
            if not raw or not raw.endswith(b"\n"):
                return len(raw) < remaining
            p.result["items"] += 1
            current = (p.root / ".log_retirement.jsonl").lstat()
            if (current.st_dev, current.st_ino) != (original.st_dev, original.st_ino):
                p.skip("ledger_changed")
                p.result["cursor"]["log_offset"] = 0
                p.ledger_generation = (current.st_dev, current.st_ino)
                p.set_phase("logs")
                return False
            try:
                row = _decode_row(raw)
            except (ValueError, TypeError, UnicodeError):
                p.skip("log_state_unknown")
                p.error("background_log_retirement_invalid")
                return False
            due = row["finished_at"] + days * 86400
            if p.request.now < due:
                return True
            p.result["oldest_due_age_seconds"] = max(0.0, p.request.now - due)
            if _record_present(p.root, row["session_id"]):
                p.skip("session_record_present")
                p.result["backlog"] += 1
                return False
            if _log_identity(row) is None:
                try:
                    _sync_log_parent(row)
                except OSError:
                    p.error("background_log_unlink_failed")
                    return False
                outcome, size = "changed", 0
            else:
                try:
                    outcome, size = _delete_log(p, row)
                except BlockingIOError:
                    raise
                except OSError:
                    p.error("background_log_unlink_failed")
                    return False
            if outcome == "protected":
                p.skip("session_record_present")
                return False
            if outcome == "changed":
                p.skip("log_identity_changed")
            else:
                p.result["deleted_items"] += 1
                p.result["freed_bytes"] += size
            p.result["cursor"]["log_offset"] = handle.tell()
            p.result["oldest_due_age_seconds"] = 0.0
    return False


# LLM: 与追加同一目录锁；复制原始尾字节而非重新序列化；尾部超过本片预算时先继续消费，不做无界复制。
# 函数用途: 将较长的已消费台账前缀原子压缩，保留未消费尾部的精确字节。
def _compact(p):
    offset = p.result["cursor"]["log_offset"]
    if offset < BACKGROUND_LOG_RETIREMENT_COMPACT_BYTES:
        return True
    path = p.root / ".log_retirement.jsonl"
    info = path.lstat()
    generation = (info.st_dev, info.st_ino)
    if p.ledger_generation is not None and p.ledger_generation != generation:
        p.skip("ledger_changed")
        p.result["cursor"]["log_offset"] = 0
        p.ledger_generation = generation
        p.set_phase("logs")
        return False
    p.ledger_generation = generation
    p.set_phase("compact")
    if info.st_size < offset:
        p.skip("ledger_shrank")
        p.result["cursor"]["log_offset"] = 0
        return False
    remaining = p.budget.max_bytes - p.result["bytes"]
    if info.st_size - offset > p.budget.max_bytes:
        p.set_phase("logs")
        return False
    if not p.available() or info.st_size - offset > remaining:
        return False

    def operation():
        with p.transaction(), _open_ledger(p.root) as handle:
            opened = os.fstat(handle.fileno())
            if (opened.st_dev, opened.st_ino) != p.ledger_generation:
                return None
            if os.fstat(handle.fileno()).st_size < offset:
                return None
            handle.seek(offset)
            tail = handle.read(remaining + 1)
            if len(tail) > remaining:
                return None
            descriptor, name = tempfile.mkstemp(prefix=".log_retirement-", suffix=".tmp", dir=p.root)
            try:
                with os.fdopen(descriptor, "wb") as output:
                    output.write(tail)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(name, path)
                current = path.lstat()
                p.ledger_generation = (current.st_dev, current.st_ino)
                if os.name != "nt":
                    parent = os.open(p.root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                    try:
                        os.fsync(parent)
                    finally:
                        os.close(parent)
            finally:
                try:
                    os.unlink(name)
                except FileNotFoundError:
                    pass  # best-effort: 成功 replace 后临时名字本就不再存在。
            return len(tail)

    copied = p.request.run_write(operation)
    if copied is None:
        p.skip("ledger_changed")
        p.result["cursor"]["log_offset"] = 0
        p.ledger_generation = None
        p.set_phase("logs")
        return False
    p.result["bytes"] += copied
    p.result["items"] += 1
    p.result["cursor"]["log_offset"] = 0
    return True


def _advance_list_projection(request, root, budget, receipt, *, projection_only=False):
    store = ProcessSessionStore(root)
    if store.list_projection_current():
        return "complete"
    state, visited, read_bytes = store.maintain_list_projection(
        max_entries=budget.max_items - receipt["items"], deadline=budget.deadline,
        run_write=request.run_write, max_bytes=budget.max_bytes,
        consumed_bytes=receipt["bytes"], projection_only=projection_only,
    )
    receipt["items"] += visited
    receipt["bytes"] += read_bytes
    return state


def _process_projection_source_revision(home):
    owner = home.owner_home_dir
    root = process_session_store_root(owner, owner)
    try:
        if _real_directories(owner) and _real_directories(root):
            return _process_list_stamp(root)
    except FileNotFoundError:
        return None
    return None


def maintain_process_session_projection_lane(request: StorageLaneRequest) -> dict:
    """沿原构建游标续建分页投影，规范记录与退役游标保持原样。"""
    owner = request.home.owner_home_dir
    root = process_session_store_root(owner, owner)
    receipt = {"cursor": dict(request.cursor), "complete": True, "items": 0, "bytes": 0}
    try:
        if not (_real_directories(owner) and _real_directories(root)):
            return {**receipt, "deferred_reason": "process_session_root_unsafe"}
    except FileNotFoundError:
        return receipt
    budget = request.budget.capped(
        items=STORAGE_LANE_SLICE_ENTRIES, size=STORAGE_LANE_SLICE_BYTES, ms=STORAGE_LANE_SLICE_MS,
    )
    state = _advance_list_projection(request, root, budget, receipt, projection_only=True)
    receipt["complete"] = state in {"complete", "blocked"}
    if state == "blocked":
        receipt["deferred_reason"] = "list_projection_record_unavailable"
    elif state == "deferred":
        receipt["deferred_reason"] = "list_projection_deferred"
    return receipt


maintain_process_session_projection_lane.maintenance_source_revision = _process_projection_source_revision


def _maintain_list_projection(p):
    if not p.available():
        p.skip("list_projection_deadline")
        return
    state, identity = process_list_upkeep_candidate(p.root)
    if state != "ready":
        p.skip(f"list_projection_{state}")
        return
    now = time.monotonic()
    deadline = min(p.budget.deadline, now + _PROCESS_LIST_UPKEEP_MAX_MS / 1000)
    if now >= deadline:
        p.skip("list_projection_deadline")
        return

    def operation():
        # 独立拿原目录锁防止发布替换数据库，不进入业务事务或恢复 redo。
        with locked_private_directory(p.root, lock_name=".process-sessions.lock", wait_check=_bounded_wait(deadline)):
            return vacuum_process_list(p.root, identity, deadline=deadline)

    try:
        state, freed_bytes = p.request.run_write(operation)
    except BlockingIOError:
        state, freed_bytes = "busy", 0
    if state == "vacuumed":
        p.result["freed_bytes"] += freed_bytes
    else:
        p.skip(f"list_projection_{state}")


# LLM: 只有原 owner 进程目录和台账授权的外部 workspace 日志参与；空 owner、legal_hold、无候选不调用写门。
# 函数用途: 依次推进 TTL、锁侧车、日志退休和台账压缩，并返回可验证的维护回执。
def maintain_process_sessions_lane(request: StorageLaneRequest) -> dict:
    root = process_session_store_root(request.home.owner_home_dir, request.home.owner_home_dir)
    p = _Pass(request, root)
    if request.legal_hold:
        return {**p.result, "complete": True, "deferred_reason": "legal_hold"}
    if p.invalid_cursor or type(request.now) not in (int, float) or not math.isfinite(request.now):
        p.skip("maintenance_input_unknown")
        return p.result
    try:
        try:
            root_info = root.lstat()
        except FileNotFoundError:
            return {**p.result, "complete": True}
        if (not stat.S_ISDIR(root_info.st_mode) or not _real_directories(Path(request.home.owner_home_dir))
                or not _real_directories(root)):
            p.skip("unsafe_path")
            return p.result
        phase = p.phase
        if phase == "prune":
            cursor = p.result["cursor"]
            due = request.now >= p.result["cursor"]["next_prune_at"]
            if not p.available():
                return p.result
            if due:
                # Give the active directory a turn even when the archive's page is unfinished.
                try:
                    if _prune(p):
                        _maintain_list_projection(p)
                except BlockingIOError:
                    p.skip("lock_busy")
                except (OSError, TypeError, ValueError):
                    p.skip("process_state_unknown")
                    p.error("process_session_scan_failed")
            if cursor.get("archive_reap_completed") and "prune_directory" in cursor:
                return p.result
            reaped = cursor.pop("archive_reap_completed", False)
            p.set_phase("reap_hosts" if due and not reaped else "launch_locks")
            phase = p.phase
        if phase == "reap_hosts":
            if not p.available():
                return p.result
            if not _reap_hosts(p):
                if "prune_directory" in p.result["cursor"]:
                    p.set_phase("prune")
                return p.result
            if "prune_directory" in p.result["cursor"]:
                p.result["cursor"]["archive_reap_completed"] = True
            p.set_phase("launch_locks")
            phase = p.phase
        for step, directory, following in (("launch_locks", root / ".launches", "root_locks"),
                                            ("root_locks", root, "logs")):
            if phase == step:
                if not p.available() or not _locks(p, directory):
                    return p.result
                p.set_phase(following)
                phase = p.phase
        if phase == "logs":
            if not p.available() or not _logs(p):
                return p.result
            p.set_phase("compact")
            phase = p.phase
        if phase == "compact":
            if not _compact(p):
                return p.result
            p.set_phase("prune")
            if ("prune_directory" in p.result["cursor"]
                    or p.result["cursor"].get("list_projection_pending")):
                return p.result
            p.result["complete"] = True
            generation = lane_cycle_generation(p.result["cursor"], wrapped=True)
            p.result["cycle_generation"] = p.result["cursor"]["cycle_generation"] = generation
    except BlockingIOError:
        p.skip("lock_busy")
    except (OSError, ValueError, TypeError, RuntimeError):
        p.skip("process_state_unknown")
        p.error("process_session_maintenance_failed")
    return p.result
