"""Retire the empty writer sidecars of settled background run workspaces (runs/<date>/<key>/work)."""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from ..common.bounded_read import read_at_most
from ..common.nofollow_fs import NoFollowPathError, open_directory_beneath
from ..local_storage.cold_segment_engine import file_stamp

# Six of the eight canonical bodies of one run workspace (run_workspace._run_workspace_paths_for_root). Every
# writer of them, in this release, 1208 and 1117, takes `<body>.lock` through locked_json_path and creates
# it on demand (common/json_io._open_private_lock_descriptor), so a retired sidecar comes back on the next write.
# state.json and timeline.jsonl stay out: a cancelled or timed-out run's child agents share and may
# still write them after the parent settles (review 537 P1), so their locks are kept.
# state.json 与 timeline.jsonl 由父轮和仍在运行的子代理共写（审查 537 P1），这两把锁保留不退役。
_BODIES = (
    (("work",), "task.yaml"), (("work",), "run_workspace.json"),
    (("work", "refs", "artifacts"), "manifest.json"),
    (("work", "collab"), "messages.jsonl"), (("work", "collab"), "findings.jsonl"),
    (("work", "collab"), "blackboard.md"),
)
# finish_run_workspace writes these; BLOCKED can still resume, so it is not settled.
_FINISHED = frozenset({"DONE", "FAILED", "CANCELLED", "ABANDONED", "TIMEOUT", "CHANNEL_ERROR"})
# The real background path never writes a terminal state.json: its task link (the lifecycle authority) closes,
# but without a task_path nothing projects it (conversation/store_tasks.sync_task_workspace_status). A RUNNING
# run is therefore settled only by the same task-link proof as a finished one; any other status keeps the run.
_SETTLEABLE = _FINISHED | {"RUNNING"}
# Only the scheduler's runs reach a RUNNING proof: their task link is written by scheduler/service._prepare_task_link.
# A gateway run keeps its files as before (task_id is not its run key and no store holds a link for it); it is kept
# as not_scheduled_run before any link lookup, so it costs one small identity read per page and nothing else.
_SCHEDULED_SOURCES = frozenset({"scheduler_tool", "background_main_agent"})
# run_workspace.RUN_TASK_LINK_STORE_KEY: where the run's agent keeps its task links, relative to the owner home.
_LINK_STORE_KEY = "task_link_store"
_PAGE_RUNS, _PAGE_SECONDS, _FINISH_RESERVE = 16, .025, .005
# 每页的打包个数有硬上限；墙钟用于判断首项之后能否再开一次打包，不中断已接手的首项。
_PACK_RUNS, _PACK_SECONDS = 8, .2
# measured: 12-18 07:2x, 84 synthetic real-path monitor runs: state.json max 489 B, run_workspace.json max 1731 B
_STATE_MAX_BYTES = 1 << 20


@dataclass(frozen=True, slots=True)
class RunLockMaintenance:
    """Borrow the original writer locks; settle facts come from the owner's own task and scheduler records."""
    directory_page: Callable
    borrow_existing: Callable
    task_unsettled: Callable  # (task_id, cutoff seconds, the identity's link store value) -> "" when settled, else a reason
    busy_run_ids: Callable  # () -> frozenset of scheduler run ids that are active or have a pending stop
    grace_seconds: int
    # Days of run folders a pass looks at (owner_maintenance derives it from the owner's tool-output retention). A run
    # still unsettled after this keeps its sidecars; its folder stays as it is.
    lookback_days: int
    repair_empty_state: Callable  # 复用工作区写者的身份核验和状态发布，不在目录扫描器另写一份。
    # Pack settled runs that this release created, each as one unit, into the owner's month segment (run_dir_pack).
    # The page only runs when the owner has no legal hold at all (owner_maintenance._own_store_deletion_safe).
    pack: bool = False


class _Keep(Exception):
    """A writer is active, the run is not settled, or the proof is incomplete."""


class _Yield(Exception):
    """Keep the position for a new budget."""


def _info(fd, name):
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:  # absent: a file that is not there is reported as None
        return None


def _regular(info):
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


# state.json and run_workspace.json are the run writer's own small JSON objects; one bound for both.
def _read_json(fd, name, kind):
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
    with os.fdopen(descriptor, "rb") as handle:
        raw = read_at_most(handle, _STATE_MAX_BYTES + 1)
    if len(raw) > _STATE_MAX_BYTES:
        raise _Keep(kind + "_too_large")
    try:
        value = json.loads(raw)
    except ValueError:
        raise _Keep(kind + "_unreadable") from None
    if not isinstance(value, dict):
        raise _Keep(kind + "_unreadable")
    return value


def _read_state(fd):
    return _read_json(fd, "state.json", "state")


def _task_proof(ports, identity, task, cutoff):
    """The task-link proof, read only from the store the run's identity names, for a run past every cheaper check."""
    reason = ports.task_unsettled(task, cutoff / 1_000_000_000, identity.get(_LINK_STORE_KEY))
    if reason:
        raise _Keep(reason)


def _task_id(state):
    task = state.get("task_id")
    if not isinstance(task, str) or not task or task in {".", ".."} or any(ch in task for ch in "/\\\x00"):
        raise _Keep("state_unreadable")
    return task


class _Run:
    """All sidecars of one run are borrowed first; nothing is unlinked unless every borrow and re-check held."""

    def __init__(self, root, parts, cutoff, stack, ports, busy):
        self.root, self.parts, self.cutoff = root, parts, cutoff
        self.stack, self.ports, self.busy = stack, ports, busy
        self.chain = []
        self.base = open_directory_beneath(root, parts, observations=self.chain, require_dir_fd=True)
        stack.callback(os.close, self.base)
        self.dirs = {(): (self.base, None)}
        self.locks = []
        self.observed = []

    def directory(self, sub):
        """Open below the pinned run folder one no-follow step at a time; remember each step's identity."""
        if sub not in self.dirs:
            parent = self.directory(sub[:-1])
            fd = None
            if parent is not None:
                try:
                    fd = os.open(sub[-1], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                except FileNotFoundError:  # absent: a run without this subfolder has nothing to retire there
                    fd = None
                else:
                    self.stack.callback(os.close, fd)
            info = os.fstat(fd) if fd is not None else None
            self.dirs[sub] = (fd, (info.st_dev, info.st_ino) if info is not None else None)
        return self.dirs[sub][0]

    def verify_directories(self):
        check = open_directory_beneath(self.root, self.parts, require_dir_fd=True,
                                       expected_identities=tuple(self.chain))
        os.close(check)
        for sub, (fd, identity) in self.dirs.items():
            if not sub:
                continue
            parent = self.dirs[sub[:-1]][0]
            current = _info(parent, sub[-1]) if parent is not None else None
            if (current is None) != (identity is None) or (
                    current is not None and (current.st_dev, current.st_ino) != identity):
                raise _Keep("directory_changed")
            if fd is not None and os.fstat(fd).st_mtime_ns > self.cutoff:
                raise _Keep("directory_changed")

    def prepare(self):
        work = self.directory(("work",))
        if work is None:
            raise _Keep("no_workspace")
        # Cheap first: a run whose sidecars are already gone needs no settle proof at all.
        if not any(fd is not None and _info(fd, name + ".lock") is not None
                   for fd, name in ((self.directory(sub), name) for sub, name in _BODIES)):
            return
        state_info = _info(work, "state.json")
        if state_info is None or not _regular(state_info) or state_info.st_mtime_ns > self.cutoff:
            raise _Keep("recent_or_changed")
        state = _read_state(work)
        status = str(state.get("status") or "").strip().upper()
        if status not in _SETTLEABLE:
            raise _Keep("run_open")
        task = _task_id(state)
        runs = {task, *(state.get(key) for key in ("primary_run_id", "terminal_run_id"))}
        if not runs.isdisjoint(self.busy):
            raise _Keep("scheduler_pending")
        identity = _read_json(work, "run_workspace.json", "identity")
        if status == "RUNNING" and identity.get("source") not in _SCHEDULED_SOURCES:
            raise _Keep("not_scheduled_run")
        _task_proof(self.ports, identity, task, self.cutoff)
        for sub, name in _BODIES:
            fd = self.directory(sub)
            if fd is None:
                continue
            if os.fstat(fd).st_mtime_ns > self.cutoff:
                raise _Keep("recent_or_changed")
            body, lock = _info(fd, name), _info(fd, name + ".lock")
            for prior in (body, lock):
                if prior is not None and (not _regular(prior) or prior.st_mtime_ns > self.cutoff):
                    raise _Keep("recent_or_changed")
            if lock is not None:
                if body is None or lock.st_size != 0:
                    raise _Keep("lock_without_body")
                path = self.root.joinpath(*self.parts, *sub, name)
                if not self.stack.enter_context(self.ports.borrow_existing(fd, path)):
                    raise _Keep("writer_busy")
                locked = _info(fd, name + ".lock")
                if locked is None or file_stamp(locked) != file_stamp(lock):
                    raise _Keep("recent_or_changed")
                self.locks.append((fd, name + ".lock", file_stamp(locked)))
            if body is not None:
                self.observed.append((fd, name, file_stamp(body)))
        if not self.locks:
            return
        # Everything below is checked while all of this run's writer locks are held.
        self.verify_directories()
        for fd, leaf, expected in self.observed:
            current = _info(fd, leaf)
            if current is None or file_stamp(current) != expected:
                raise _Keep("recent_or_changed")
        # A RUNNING state proves nothing by itself: the state file must be the one the task proof was made for.
        again = _info(work, "state.json")
        if again is None or file_stamp(again) != file_stamp(state_info):
            raise _Keep("recent_or_changed")
        if str(_read_state(work).get("status") or "").strip().upper() not in _SETTLEABLE:
            raise _Keep("run_open")

    def release(self):
        # Once every borrow and re-check held, finish this run: a yield here would only redo the proof.
        count, touched, reason = 0, {}, ""
        for fd, leaf, expected in self.locks:
            # Same check as cold_segment_engine.unlink_verified_leaf; one directory fsync per folder below.
            current = _info(fd, leaf)
            if current is None or file_stamp(current) != expected:
                break
            try:
                os.unlink(leaf, dir_fd=fd)
            except OSError:  # keep: lock_unlink_failed, counted; this run's other locks stay for the next pass
                reason = "lock_unlink_failed"
                break
            touched[fd] = True
            count += 1
        for fd in touched:
            try:
                os.fsync(fd)
            except OSError:  # keep: lock_fsync_unverified, counted; a lost unlink only brings back an empty lock
                reason = reason or "lock_fsync_unverified"
        return count, reason


def _settle(root, parts, cutoff, deadline, ports, busy, packer=None):
    """Returns (retired locks, kept reason, packed files): a run this release created is packed whole when it can be."""
    from . import PackBudgetSpent, RunPackKeep

    try:
        with ExitStack() as stack:
            run = _Run(root, parts, cutoff, stack, ports, busy)
            work = run.directory(("work",))
            state = _info(work, "state.json") if work is not None else None
            if work is not None and (state is None or (_regular(state) and state.st_size == 0)):
                path = root.joinpath(*parts, "work", "state.json")
                if ports.repair_empty_state(path, root.joinpath(*parts[:-3])):
                    return 0, "state_rebuilt", None
                return 0, "state_unverified", None
            if packer is not None:
                # The same pinned run folder: the pack reads the mark and the state through it.
                packed = packer(run, busy)
                if packed is not None:
                    return 0, "", packed
            run.prepare()
            retired, reason = run.release()
            return retired, reason, None
    except (_Keep, RunPackKeep) as exc:
        return 0, str(exc) or "recent_or_changed", None
    except PackBudgetSpent:
        raise _Yield from None
    # keep: 本项来源或结束时间不可核实，记录原因并保留原目录。
    except (OSError, NoFollowPathError, ValueError, sqlite3.Error, OverflowError, RecursionError):
        # Nothing of the run was retired: a pack that failed before its rename leaves the whole folder in place.
        if time.monotonic() + _FINISH_RESERVE >= deadline:
            raise _Yield from None
        return 0, "source_unverified", None


def _day_folder_present(path):
    """A missing day folder is skipped without a page; anything else unclear is left to the pager to report."""
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):  # absent: no folder for this day means no runs to visit
        return False


def _valid_since(value):
    try:
        parsed = date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:  # absent: a since that is not an ISO date is no since; the pass starts the day before today
        return None
    return parsed if parsed is not None and parsed.isoformat() == value else None


def settle_run_workspace_locks(home, cursor, *, now, since, ports):
    """One bounded page on a canonical owner. Only folders of days from `since` on are visited."""
    root, owner = Path(home.root), Path(home.owner_home_dir)
    today = datetime.fromtimestamp(now).date()
    # The first pass after the update also covers the day before it: run folders carry the writer's date.
    first = _valid_since(since) or today - timedelta(days=1)
    result = {"partial": False, "cursor": {}, "retired": 0, "scanned": 0, "kept": {}, "since": first.isoformat(),
              "packed_runs": 0, "packed_files": 0}
    parts = owner.relative_to(root).parts if owner.is_relative_to(root) else ()
    canonical = ((len(parts) == 3 and parts[:2] == ("owners", "local")) or
                 (len(parts) == 5 and parts[:2] == ("owners", "providers") and parts[3] in ("users", "groups")))
    if not canonical or ".." in parts or "/".join(parts[1:]) != home.owner_id or os.name != "posix":
        result["kept"] = {"owner_unverified": 1}
        return result
    state = cursor if isinstance(cursor, dict) else {}
    # Folder names follow the writer's date (run_workspace._date_key: the date of created_at, UTC for
    # the scheduler's runs, else the local date); one day of slack each way covers the time zones.
    days = [today - timedelta(days=offset) for offset in range(ports.lookback_days, -2, -1)]
    # Days without a folder cost one lstat and no page budget, so an owner without new runs finishes in one pass.
    days = [day.isoformat() for day in days
            if day >= first and _day_folder_present(owner.joinpath("runs", day.isoformat()))]
    current_day = state.get("day") if state.get("day") in days else (days[0] if days else None)
    position = state.get("page") if isinstance(state.get("page"), dict) and state.get("day") == current_day else {}
    cutoff = int((now - ports.grace_seconds) * 1_000_000_000)
    start = time.monotonic()
    until = start + _PAGE_SECONDS
    kept = result["kept"]
    busy = None
    with ExitStack() as pages:
        packer = _packer(root.joinpath(*parts), now, ports, pages, result, start) if ports.pack else None
        # 暂存续片直接从上次目录位置继续，避免重扫所有运行或被页首冲突挡住。
        staging = state.get("staging") if isinstance(state.get("staging"), dict) else {}
        if packer is None or not staging:
            _page(root, parts, ports, cutoff, until, days, current_day, position, result, kept, busy, packer)
        if packer is not None and packer.session.reason:
            # 打包门没开或会话起不来：这一页的运行都整目录留着（只退锁），原因记在结果里。
            result["pack_fence"] = packer.session.reason
        if packer is not None and not result["partial"]:
            # The last page of a pass clears what an interrupted retirement left in the trash; a page that dies
            # on the way sweeps nothing.
            packer.session.staging_cursor = staging
            packer.sweep()
            if packer.session.staging_cursor:
                result.update(partial=True, cursor={"staging": packer.session.staging_cursor})
        return result


def _packer(owner, now, ports, pages, result, start):
    from . import RunPackSession, pack_run_directory, sweep_run_pack_staging

    session = pages.enter_context(RunPackSession(owner, now))

    def budget_left():
        # 首项在骨架核验期间也可能耗尽墙钟；它若再让出，下一拍会从同一运行重新核验。
        return result["packed_runs"] < _PACK_RUNS and (
            result["scanned"] == 1 or time.monotonic() < start + _PACK_SECONDS)

    def pack(run, busy):
        def settle(state, identity):
            task = _task_id(state)
            runs = {task, *(state.get(key) for key in ("primary_run_id", "terminal_run_id"))}
            if not runs.isdisjoint(busy):
                raise _Keep("scheduler_pending")
            _task_proof(ports, identity, task, run.cutoff)

        return pack_run_directory(run.root, run.parts, run.base, run.chain, run.directory(("work",)),
                                  cutoff=run.cutoff, finished=_SETTLEABLE, scheduled=_SCHEDULED_SOURCES, settle=settle,
                                  borrow=ports.borrow_existing, session=session, budget_left=budget_left)

    def sweep():
        # Leftovers of an interrupted retirement (their unit is already published), at most _STAGING_SWEEP_MAX_DIRS.
        try:
            removed, unremovable = sweep_run_pack_staging(owner, session)
        except OSError:  # keep: staging_unverified, counted below; the leftovers stay for the next pass
            session.staging_cursor = {}
            removed, unremovable = 0, 1
        result["packed_files"] += removed
        if unremovable:
            result["kept"]["staging_unverified"] = result["kept"].get("staging_unverified", 0) + unremovable

    pack.sweep, pack.session = sweep, session
    return pack


def _page(root, parts, ports, cutoff, until, days, current_day, position, result, kept, busy, packer):
    mutated = bool(position.get("visit_changed"))
    first_step = True
    try:
        while (current_day is not None and result["scanned"] < _PAGE_RUNS
               and (first_step or time.monotonic() + _FINISH_RESERVE < until)):
            # 开页或开目录时被抢占也要走完一个原有的单项分页；空日、隐藏项同样只占这一次。
            names, following, end = ports.directory_page(root, parts + ("runs", current_day), position, 1,
                                                         deadline=None if first_step else until - _FINISH_RESERVE)
            first_step = False
            following = {key: value for key, value in following.items() if key != "last_scanned"}
            if not names and not end:
                break
            for name in names:
                if name.startswith("."):
                    continue
                if busy is None:
                    busy = ports.busy_run_ids()
                result["scanned"] += 1
                # A yield inside this run keeps the old position, so the run is visited again.
                count, reason, packed = _settle(root, parts + ("runs", current_day, name), cutoff, until, ports,
                                                busy, packer)
                result["retired"] += count
                if packed is not None:
                    result["packed_runs"] += 1
                    result["packed_files"] += packed
                    mutated = True
                    # Packing has its own page budget (_PACK_RUNS, _PACK_SECONDS); the scan goes on within it.
                    until = max(until, time.monotonic() + _PAGE_SECONDS)
                if reason:
                    kept[reason] = kept.get(reason, 0) + 1
            if not end:
                position = {**following, "visit_changed": True} if mutated else following
                continue
            if mutated:
                position = {}
                mutated = False
                continue
            index = days.index(current_day) + 1
            current_day = days[index] if index < len(days) else None
            position = {}
    except _Yield:  # keep: partial, the page budget is spent and the cursor resumes at this run next tick
        if mutated and position:
            position = {**position, "visit_changed": True}
    except (OSError, NoFollowPathError, ValueError):
        # An unknown source never relaxes a check; start from the first day on the next due pass.
        kept["page_unverified"] = kept.get("page_unverified", 0) + 1
        return result
    if current_day is not None:
        result.update(partial=True, cursor={"day": current_day, "page": position})
    return result


def scheduler_busy_run_ids(owner_home):
    """Run ids the owner's scheduler still holds: active runs and every job's pending stop."""
    path = Path(owner_home) / "data" / "scheduler" / "store.json"
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return frozenset()
    with os.fdopen(descriptor, "rb") as handle:
        raw = read_at_most(handle, (32 << 20) + 1)
    if len(raw) > 32 << 20:
        raise ValueError("scheduler_store_too_large")
    store = json.loads(raw)
    runs, jobs = (store.get("runs"), store.get("jobs")) if isinstance(store, dict) else (None, None)
    if not isinstance(runs, dict) or not isinstance(jobs, dict):
        raise ValueError("scheduler_store_unreadable")
    busy = set(runs)
    for run in runs.values():
        if isinstance(run, dict):
            busy.update(value for value in (run.get("run_id"), run.get("task_id")) if isinstance(value, str))
    for job in jobs.values():
        pending = job.get("cancel_pending_run_ids") if isinstance(job, dict) else None
        if pending is not None and not isinstance(pending, list):
            raise ValueError("scheduler_store_unreadable")
        busy.update(value for value in pending or () if isinstance(value, str))
    return frozenset(busy)

