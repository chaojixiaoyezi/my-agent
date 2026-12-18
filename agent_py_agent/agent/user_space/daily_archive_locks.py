"""Retire only the three reproducible sidecars of a quiet memory-archive day."""
from __future__ import annotations

import os
import sqlite3
import stat
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, date, datetime
from itertools import islice
from pathlib import Path

from ..common.nofollow_fs import NoFollowPathError, open_directory_beneath
from ..local_storage.cold_segment_engine import file_stamp, unlink_verified_leaf

_BUNDLES = ("memory_archive", "snapshots", "context_bundles")
_AUDIT = ("audit",)
_TELEMETRY = ("data", "telemetry")
_SEGMENTS = (*_TELEMETRY, "task_calls_segments")
_LATEST = ("latest_context_bundle.json", "latest_context_bundle.md")
# Bounded total discovery, per-day proof and time for this owner, not per workspace.
_PAGE_NAMES, _DAY_GROUPS, _DAY_SEGMENTS = 24, 2, 24
# A small directory name page is cheaper than opening a read-only catalog. Keep its byte/count
# ceiling separate from the maximum number of actual segment identities we will certify.
_SEGMENT_PAGE_NAMES, _SEGMENT_PAGE_BYTES = 64, 4096
_PAGE_SECONDS, _MARKER_RESERVE, _FINISH_RESERVE = .025, .007, .005


@dataclass(frozen=True, slots=True)
class ArchiveLockMaintenance:
    """Borrow the original writer transaction; use the owner's bounded pager and an existing physical read-only DB reader."""
    directory_page: Callable
    borrow_existing: Callable
    readonly_catalog: Callable
    grace_seconds: int


class _KeepDay(Exception):
    """A writer is active, a source is recent, or this bounded proof is incomplete."""


class _YieldDay(Exception):
    """Keep this date's discovery position for a new budget."""


def _name_date(name):
    try:
        parsed = date.fromisoformat(name)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == name else None


def _info(fd, name):
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _regular(info):
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


class _Day:
    """All original locks first. The only queued removals are empty, published sidecars."""

    def __init__(self, root, parts, day, cutoff, stack, deadline, ports):
        self.root, self.parts, self.day = root, parts, day
        self.cutoff, self.stack, self.deadline = cutoff, stack, deadline
        self.ports = ports
        self.dirs = {}
        self.locks = []
        self.observed = []

    def directory(self, parts):
        if parts not in self.dirs:
            chain = []
            try:
                fd = open_directory_beneath(self.root, self.parts + parts, observations=chain, require_dir_fd=True)
            except FileNotFoundError:
                fd = None
            else:
                self.stack.callback(os.close, fd)
            self.dirs[parts] = (fd, tuple(chain))
        return self.dirs[parts][0]

    def verify_directories(self):
        for parts, (fd, chain) in self.dirs.items():
            try:
                check = open_directory_beneath(self.root, self.parts + parts, require_dir_fd=True,
                                               expected_identities=chain if fd is not None else None)
            except FileNotFoundError:
                if fd is None:
                    continue
                raise _KeepDay from None
            os.close(check)
            if fd is None:
                raise _KeepDay

    def borrow(self, parts, fd, name):
        path = self.root.joinpath(*self.parts, *parts, name)
        if not self.stack.enter_context(self.ports.borrow_existing(fd, path)):
            raise _KeepDay("writer_busy")

    def observe_pair(self, parts, name):
        fd = self.directory(parts)
        if fd is None:
            return
        before, lock = _info(fd, name), _info(fd, name + ".lock")
        if lock is not None:
            if before is None or not _regular(lock) or lock.st_size != 0 or lock.st_mtime_ns > self.cutoff:
                raise _KeepDay
            self.borrow(parts, fd, name)
            # Get the exact source identity while holding the writer's own sidecar, not from discovery.
            locked = _info(fd, name + ".lock")
            if locked is None or file_stamp(locked) != file_stamp(lock):
                raise _KeepDay
            self.locks.append((fd, name + ".lock", file_stamp(locked)))
        for leaf, prior in ((name, before), (name + ".lock", lock)):
            if prior is not None and (not _regular(prior) or prior.st_mtime_ns > self.cutoff):
                raise _KeepDay
            self.observed.append((fd, leaf, file_stamp(prior) if prior is not None else None))

    def observe_telemetry(self):
        fd = self.directory(_SEGMENTS)
        if fd is None:
            return
        parent = self.directory(_TELEMETRY)
        if parent is None:
            raise _KeepDay
        # The permanent writer lock is BORROWED only, never queued or unlinked. All foreground
        # telemetry publishers use this same physical flock (directory_lock.locked_private_directory).
        self.borrow(_TELEMETRY, parent, ".telemetry")
        prefix = f"day-{self.day}-"
        name_bytes = matches = 0
        with os.scandir(fd) as entries:
            for k, entry in enumerate(islice(entries, _SEGMENT_PAGE_NAMES + 1)):
                name_bytes += len(os.fsencode(entry.name)) + 1
                if k >= _SEGMENT_PAGE_NAMES or name_bytes > _SEGMENT_PAGE_BYTES:
                    self.observe_indexed_segments(fd, prefix)
                    return
                if not k % 8 and time.monotonic() + _FINISH_RESERVE >= self.deadline:
                    raise _YieldDay
                if entry.name.startswith(prefix):
                    matches += 1
                    if matches > _DAY_SEGMENTS:
                        raise _KeepDay("unproved_segment_inventory")
                    info = _info(fd, entry.name)
                    if info is None or not _regular(info) or info.st_mtime_ns > self.cutoff:
                        raise _KeepDay

    def observe_indexed_segments(self, fd, prefix):
        """Large stock: inspect only this day's bounded bucket and actual files under its permanent writer lock."""
        if os.fstat(fd).st_mtime_ns > self.cutoff:
            # A recently created but not catalogued native file cannot be excluded on a partial directory page.
            raise _KeepDay("uncatalogued_segment_not_excluded")
        path = self.root.joinpath(*self.parts, *_TELEMETRY, "task_calls.sqlite3")
        # Original publisher creates a new file exclusively, and otherwise reopens only a catalogued segment
        # (task_call_retention._append_frame). An old unregistered segment cannot receive a later append.
        # Use the physically read-only mode; never repair an index or create SQLite companions to perform GC.
        with self.ports.readonly_catalog(path, blocking=False, timeout=0, deadline=self.deadline - _FINISH_RESERVE,
                                        stable_wal_snapshot=True, readonly_shm=True) as db:
            if db.execute("PRAGMA user_version").fetchone()[0] not in (1, 2):
                raise _KeepDay("unknown_segment_index")
            n = 0
            for bucket in (prefix[:-1], prefix[:-1] + ":heads"):
                rows = db.execute("SELECT name, size, mtime_ns FROM segments INDEXED BY segment_bucket "
                                  "WHERE bucket=? ORDER BY serial LIMIT ?", (bucket, _DAY_SEGMENTS + 1 - n))
                for name, size, mtime in rows:
                    n += 1
                    token = name.removeprefix(prefix).removesuffix(".jsonl") if isinstance(name, str) else ""
                    if (n > _DAY_SEGMENTS or not (len(token) == 16 and token.isascii() and token.isdigit())
                            or name != prefix + token + ".jsonl"):
                        raise _KeepDay("unproved_segment_inventory")
                    info = _info(fd, name)
                    if (info is None or not _regular(info) or info.st_size != size
                            or info.st_mtime_ns != mtime or info.st_mtime_ns > self.cutoff):
                        raise _KeepDay("segment_recent_or_unverified")

    def prepare(self):
        parts = (*_BUNDLES, self.day)
        fd = self.directory(parts)
        if fd is not None:
            # All documented per-request bundle writers replace adjacent native files atomically.
            # A recent publication changes the date directory even when its two latest copies match.
            if os.fstat(fd).st_mtime_ns > self.cutoff:
                raise _KeepDay
            for name in _LATEST:
                self.observe_pair(parts, name)
        self.observe_pair(_AUDIT, self.day + ".jsonl")
        if not self.locks:
            raise _KeepDay("no_target")
        self.observe_telemetry()
        self.verify_directories()
        if fd is not None and os.fstat(fd).st_mtime_ns > self.cutoff:
            raise _KeepDay
        for parent, leaf, expected in self.observed:
            current = _info(parent, leaf)
            if (file_stamp(current) if current is not None else None) != expected:
                raise _KeepDay

    def release_sidecars(self):
        # Do not start a group without time for all (at most three) verified unlinks.
        if time.monotonic() + _FINISH_RESERVE >= self.deadline:
            raise _YieldDay
        count = 0
        for fd, leaf, stamp in self.locks:
            try:
                unlink_verified_leaf(fd, leaf, stamp, changed=_KeepDay())
            except (OSError, NoFollowPathError, _KeepDay):
                break
            count += 1
        return count


def _settle(root, parts, day, cutoff, deadline, ports):
    try:
        with ExitStack() as stack:
            group = _Day(root, parts, day, cutoff, stack, deadline, ports)
            group.prepare()
            return group.release_sidecars(), ""
    except _KeepDay as exc:
        return 0, str(exc) or "recent_or_changed"
    except (OSError, NoFollowPathError, ValueError, sqlite3.Error):
        if time.monotonic() + _FINISH_RESERVE >= deadline:
            raise _YieldDay from None
        return 0, "source_unverified"


def settle_daily_archive_locks(home, cursor, *, now, ports):
    """One bounded page on a canonical owner; scan positions only, never persisted deletion proofs."""
    root, owner = Path(home.root), Path(home.owner_home_dir)
    try:
        parts = owner.relative_to(root).parts
    except ValueError:
        parts = ()
    canonical = ((len(parts) == 3 and parts[:2] == ("owners", "local")) or
                 (len(parts) == 5 and parts[:2] == ("owners", "providers") and parts[3] in ("users", "groups")))
    if not canonical or ".." in parts or "/".join(parts[1:]) != home.owner_id or os.name != "posix":
        return {"partial": False, "cursor": {}, "retired": 0, "scanned": 0, "kept": {"owner_unverified": 1}}
    state = cursor if isinstance(cursor, dict) else {}
    kind = "audit" if state.get("kind") == "audit" else "bundles"
    position = state.get("page") if isinstance(state.get("page"), dict) else {}
    today = datetime.fromtimestamp(now, UTC).date()
    cutoff = int((now - ports.grace_seconds) * 1_000_000_000)
    until = time.monotonic() + _PAGE_SECONDS - _MARKER_RESERVE
    next_page = until - _FINISH_RESERVE
    retired = scanned = 0
    seen, kept = set(), {}
    complete = False
    def visit(_pinned_fd, name):
        nonlocal retired
        raw = kind == "audit"
        key = name.removesuffix(".jsonl.lock") if raw else name
        day = _name_date(key) if not raw or key != name else None
        if day is None or (today - day).days < 2 or key in seen:
            return False
        seen.add(key)
        count, reason = _settle(root, parts, key, cutoff, until, ports)
        retired += count
        if reason:
            kept[reason] = kept.get(reason, 0) + 1
        # Only audit entries themselves may be unlinked. An altered directory cookie cannot
        # certify full coverage: the original pager demands one complete unchanged circuit.
        return raw and count > 0

    try:
        while (not retired and scanned < _PAGE_NAMES and len(seen) < _DAY_GROUPS
               and time.monotonic() < next_page):
            directory = _AUDIT if kind == "audit" else _BUNDLES
            names, new_position, end = ports.directory_page(root, parts + directory, position, 1,
                                                          deadline=next_page, visit=visit)
            if not names and not end:
                position = new_position
                break
            scanned += max(1, new_position.get("last_scanned", 0))
            if end and kind == "audit":
                complete = True
                break
            if end:
                kind, position = "audit", {}
            else:
                position = new_position
    except _YieldDay:
        pass
    except (OSError, NoFollowPathError, ValueError):
        # A stale/unknown source never relaxes the check; retry from the roots on the next due round.
        complete = True
        kept["page_unverified"] = 1
    return {"partial": not complete, "cursor": {} if complete else {"kind": kind, "page": position},
            "retired": retired, "scanned": scanned, "kept": kept}
