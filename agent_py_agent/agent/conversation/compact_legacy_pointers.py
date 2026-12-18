"""Retire only the retired June writer's derived indexes, after the normal compact work.

None of the supported releases writes these names. The last identity check is deliberately
not advertised as an atomic conditional unlink. A cursor is an intent, never authority:
only a fresh exact writer-shape read in the selected owner's pinned directory can unlink.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import time
from collections import Counter
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from pathlib import Path

from ..common.bounded_walk import directory_page
from ..common.nofollow_fs import open_directory_beneath
from ..common.path_segments import safe_path_segment
from ..contracts.storage_lane_budget import STORAGE_LANE_SLICE_BYTES, STORAGE_LANE_SLICE_ENTRIES
from ..user_space.owner_resolver import canonical_owner_home_ref
from ..user_space.storage_lanes import StorageLaneRequest, lane_cycle_generation
from .compact_reachability import _thread_record, maintain_compact_reachability_lane

_FOLDERS = ("by_task", "by_run", "by_agent")
_CURSOR = "legacy_pointers"
_KEYS = frozenset(("schema_version", "task_id", "task_workspace", "rollup_json",
                   "compact_package", "status", "child_count", "updated_at"))
# 旧派生指针的单件有效字节上限。
_COMPACT_POINTER_MAX_FILE_BYTES = 64 * 1024
# A measured call may finish after the deadline. Leave time for the write and the publisher.
# 单页不再发起新项的墙钟门槛，不是系统调用硬截止。
_COMPACT_POINTER_PAGE_MS = 25
# 给最终摘除与游标发布预留的秒数。
_COMPACT_POINTER_PUBLISH_RESERVE_SECONDS = .002
# Three independent 1 KiB dirent buffers, lists of intents and small veto sets share a 16 KiB receipt.
# 单个目录可持久化的正向意图大小，三目录共用原有游标额度。
_COMPACT_POINTER_MAX_INTENT_BYTES = 2650
# 每目录可记住的变化名称数，超额后保留该目录的剩余库存。
_COMPACT_POINTER_MAX_VETO_COUNT = 8


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate legacy key")
    return obj


def _kind(folder, name, raw):
    try:
        obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        return "unparsable"
    if not isinstance(obj, dict) or obj.get("schema_version") != "owner-compact-index.v1":
        return "unknown_schema"
    fields = _KEYS if folder == "by_task" else _KEYS | {"run_id"}
    if obj.keys() - fields:
        return "extra_keys"
    if (obj.keys() != fields or type(obj["child_count"]) is not int
            or any(type(obj[k]) is not str for k in fields - {"child_count"})):
        return "unknown_schema"
    key = safe_path_segment(obj["task_id" if folder == "by_task" else "run_id"],
                            replacement="_", default="")
    return "candidate" if key and name == key + ".json" else "unknown_schema"


def _seal(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink)


def _ident(info):
    return [info.st_dev, info.st_ino]


def _digest(value):
    return base64.urlsafe_b64encode(hashlib.sha256(value).digest()).decode("ascii").rstrip("=")


def _safe_leaf(name):
    return (isinstance(name, str) and name.endswith(".json") and len(os.fsencode(name)) <= 255
            and bool(name[:-5]) and safe_path_segment(name[:-5], default="", replacement="_") == name[:-5])


def _inspect(fd, folder, name):
    """Classify from the open descriptor. Never open a link, device or JSON-supplied path."""
    size = 0
    try:
        try:
            pre = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return "absent", None, 0
        if not name.endswith(".json") or not stat.S_ISREG(pre.st_mode) or pre.st_nlink != 1:
            return "not_regular", None, 0
        if pre.st_size > _COMPACT_POINTER_MAX_FILE_BYTES:
            return "too_large", None, 0
        leaf = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        try:
            first = os.fstat(leaf)
            seal = _seal(first)
            if not stat.S_ISREG(first.st_mode) or seal != _seal(pre):
                return "changed", None, 0
            raw = os.read(leaf, first.st_size)
            size = len(raw)
            kind = _kind(folder, name, raw)
            named = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if (size != first.st_size or _seal(os.fstat(leaf)) != seal or _seal(named) != seal
                    or not stat.S_ISREG(named.st_mode)):
                return "changed", None, size
            return kind, seal, size
        finally:
            os.close(leaf)
    except OSError:
        return "changed", None, size


def _compact_parts(home):
    """Reject path aliases or mismatched logical/physical owner descriptors."""
    root, owner = Path(home.root), Path(home.owner_home_dir)
    ref = canonical_owner_home_ref(root, owner)
    if (Path(home.owner_compact_dir) != owner / "compact" or
            (home.owner_id and ref != "owners/" + home.owner_id)):
        raise ValueError("compact owner mismatch")
    return root, (*Path(ref).parts, "compact")


def _present(home):
    try:
        root, parts = _compact_parts(home)
        parent = open_directory_beneath(root, parts, require_dir_fd=True)
    except (AttributeError, ValueError, OSError):
        return False
    try:
        for folder in _FOLDERS:
            try:
                os.stat(folder, dir_fd=parent, follow_symlinks=False)
            # absent: 这个旧指针目录不存在，看下一个
            except FileNotFoundError:
                continue
            return True
    except OSError:
        return False
    finally:
        os.close(parent)
    return False


@contextmanager
def _directory(home, folder):
    root, parts = _compact_parts(home)
    chain = []
    parent = open_directory_beneath(root, parts, require_dir_fd=True, observations=chain)
    try:
        fd = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY, dir_fd=parent)
        try:
            identity = _ident(os.fstat(fd))
            if _ident(os.stat(folder, dir_fd=parent, follow_symlinks=False)) != identity:
                raise OSError("legacy directory changed")
            yield root, parts, tuple(chain), parent, fd, identity
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def _still_bound(opened, folder):
    root, parts, chain, _, _, identity = opened
    try:
        parent = open_directory_beneath(root, parts, require_dir_fd=True, expected_identities=chain)
        try:
            entry = os.stat(folder, dir_fd=parent, follow_symlinks=False)
            return stat.S_ISDIR(entry.st_mode) and _ident(entry) == identity
        finally:
            os.close(parent)
    # keep: changed 计入 kept 并记入 unverified_folders（_finish_folder）；核不到仍是原目录就不删
    except OSError:
        return False


def _final_match(fd, name, expected):
    current = os.stat(name, dir_fd=fd, follow_symlinks=False)
    return stat.S_ISREG(current.st_mode) and current.st_nlink == 1 and _seal(current) == expected


def _unlink_checked(fd, name, expected):
    try:
        if not _final_match(fd, name, expected):
            return "changed"
        os.unlink(name, dir_fd=fd)
        return "removed"
    except OSError:
        return "changed"


def _drop_empty(req, opened, folder):
    def remove():
        if not _still_bound(opened, folder):
            return False
        try:
            os.rmdir(folder, dir_fd=opened[3])
        # keep: changed 计入 kept 并记入 unverified_folders（_finish_folder）；目录非空或删不掉就留着，不按名字重试
        except OSError:
            return False  # Includes ENOTEMPTY; an uncertain directory is never retried by name.
        return True
    return req.run_write(remove)


def _finish_folder(state, folder, kept, *, unverified=False):
    state["folders"][folder] = {"done": True}
    counts = Counter(state["kept"])
    counts.update(kept)
    state["kept"] = dict(counts)
    if unverified:
        state.setdefault("unverified_folders", []).append(folder)
    state["complete"] = all(state["folders"].get(f, {}).get("done") for f in _FOLDERS)


def _veto(pos, name):
    """Persist a bounded list of sticky changes; overflow preserves the rest of this folder."""
    key = _digest(os.fsencode(name))
    veto = pos.setdefault("veto", [])
    if key not in veto:
        veto.append(key)
    return len(veto) <= _COMPACT_POINTER_MAX_VETO_COUNT


def _plan(state, pos, opened, folder, names, deadline, result):
    root, parts, _, _, fd, _ = opened
    prior = pos.get("walk", {})
    kept = Counter(pos.get("lap_kept", {}) if prior.get("directory_identity") else {})
    intents = []
    selected = set()
    used = 2
    overflow = False

    def visit(directory, name):
        nonlocal used, overflow
        if overflow:
            return False
        if pos.get("veto") and _digest(os.fsencode(name)) in pos["veto"]:
            kept["changed"] += 1
            return False
        reason, seal, size = _inspect(directory, folder, name)
        result["bytes"] += size
        if reason == "candidate" and _safe_leaf(name):
            if name in selected:
                return True  # Only one outstanding claim per current name, even for unstable cookies.
            item = [name, _digest(repr(seal).encode("ascii"))]
            cost = len(json.dumps(item, separators=(",", ":"))) + 1
            if used + cost <= _COMPACT_POINTER_MAX_INTENT_BYTES:
                intents.append(item)
                selected.add(name)
                used += cost
            # Even a candidate which didn't fit must force a later stable verification lap.
            return True
        if reason == "absent":
            return True  # A stale directory cookie is not a surviving leaf.
        if reason == "changed":
            overflow = not _veto(pos, name)
            reason = "changed"
        kept[reason if reason != "candidate" else "unknown_schema"] += 1
        return False

    seen, walk, done = directory_page(root, (*parts, folder), prior, min(names, 48), visit=visit, deadline=deadline,
                                      open_directory=lambda *a, **k: os.dup(fd), checkpoint_bytes=1024)
    scanned = walk.get("last_scanned", len(seen))
    result["items"] += scanned
    if scanned > len(seen):
        kept["not_regular"] += scanned - len(seen)
    if overflow:
        _finish_folder(state, folder, {"changed": len(pos["veto"])}, unverified=True)
        return
    pos["walk"], pos["lap_kept"] = walk, dict(kept)
    if intents:
        pos["intents"] = intents
    if done:
        # No intents were planned in this verified, unmodified lap. Only these survivor
        # counts are final. A prior lap's observations must never be charged twice.
        if not kept:
            pos["empty_verified"] = True
        else:
            _finish_folder(state, folder, kept)


def _apply(req, state, pos, opened, folder, limit, deadline, result):
    """Replay one already-published list. No cursor name or seal alone permits removal."""
    fd = opened[4]
    pending = pos["intents"]
    # Open/read outside the owner's write gate. A single attestation reopens the entire
    # folder chain at commit; every name still gets its own immediate fstatat + unlinkat.
    started = time.monotonic()
    read_until = started + (deadline - started) * .60
    visited = 0
    ready = {}
    for name, token in pending[:limit]:
        if time.monotonic() >= (read_until if visited else deadline):
            break
        visited += 1
        result["items"] += 1
        if not _safe_leaf(name):
            _finish_folder(state, folder, {"changed": 1}, unverified=True)
            return
        kind, seal, size = _inspect(fd, folder, name)
        result["bytes"] += size
        if kind == "absent":
            # Already absent after a published positive intent, not new physical I/O.
            state["removed"] += 1
            state["absent_after_intent"] += 1
        elif kind == "candidate" and _digest(repr(seal).encode("ascii")) == token:
            ready[name] = seal
        elif not _veto(pos, name):
            _finish_folder(state, folder, {"changed": len(pos["veto"])}, unverified=True)
            return

    unverified = object()

    def remove():
        if not _still_bound(opened, folder):
            return unverified
        processed = set()
        for name, seal in ready.items():
            if processed and time.monotonic() >= deadline:
                break
            if _unlink_checked(fd, name, seal) == "removed":
                state["removed"] += 1
                result["deleted_items"] += 1
                result["freed_bytes"] += seal[2]
            elif not _veto(pos, name):
                return unverified
            processed.add(name)
        return processed

    if ready:
        processed = req.run_write(remove)
        if processed is unverified:
            _finish_folder(state, folder, {"changed": max(1, len(pos.get("veto", ())))}, unverified=True)
            return
        if not isinstance(processed, set):
            # No confirmed result from the write gate: leave the previously committed
            # positive intentions authoritative so recovery never double-publishes counts.
            raise RuntimeError("legacy compact page commit unconfirmed")
        deferred = ready.keys() - processed
        pos["intents"] = [entry for entry in pending[:visited] if entry[0] in deferred] + pending[visited:]
    else:
        pos["intents"] = pending[visited:]
    if not pos["intents"]:
        del pos["intents"]


def _page(req, state):
    budget = req.budget.capped(
        items=STORAGE_LANE_SLICE_ENTRIES, size=STORAGE_LANE_SLICE_BYTES, ms=_COMPACT_POINTER_PAGE_MS,
    )
    limit = min(budget.max_items, budget.max_bytes // _COMPACT_POINTER_MAX_FILE_BYTES)
    deadline = budget.deadline - _COMPACT_POINTER_PUBLISH_RESERVE_SECONDS
    result = {"items": 0, "bytes": 0, "deleted_items": 0, "freed_bytes": 0}
    if limit <= 0 or time.monotonic() >= deadline:
        return result
    for step in range(len(_FOLDERS)):
        idx = (state["turn"] + step) % len(_FOLDERS)
        folder = _FOLDERS[idx]
        pos = state["folders"].setdefault(folder, {})
        if pos.get("done"):
            continue
        state["turn"] = (idx + 1) % len(_FOLDERS)
        state["pages"] += 1
        break
    else:
        return result
    with ExitStack() as scope:
        try:
            opened = scope.enter_context(_directory(req.home, folder))
        except FileNotFoundError:
            # Initially absent or a crash just after the already-verified empty rmdir.
            uncertain = bool(pos.get("identity")) and not pos.get("empty_verified")
            _finish_folder(state, folder, {"changed": 1} if uncertain else {}, unverified=uncertain)
        except (OSError, ValueError):
            _finish_folder(state, folder, {"not_regular": 1}, unverified=True)
        else:
            if pos.setdefault("identity", opened[-1]) != opened[-1]:
                _finish_folder(state, folder, {"changed": 1}, unverified=True)
            elif pos.get("empty_verified"):
                removed = _drop_empty(req, opened, folder)
                _finish_folder(state, folder, {} if removed else {"changed": 1}, unverified=not removed)
            elif pos.get("intents"):
                _apply(req, state, pos, opened, folder, limit, deadline, result)
            else:
                _plan(state, pos, opened, folder, limit, deadline, result)
    return result


def maintain_compact_lane(request: StorageLaneRequest) -> dict:
    """Existing owner lane owns pacing and the single K0 cursor write, never the foreground.

    After the checkpoint and legacy-pointer work of a round is complete, the same lane spends one page per
    tick packing settled archive leaves (compact_pack) until that pass ends; then the round is complete.
    """
    from . import compact_pack

    pack = request.cursor.get(compact_pack.PACK_CURSOR)
    known = compact_pack.valid_pack_state(pack)
    if known and pack["complete"] is False and not request.legal_hold:
        state = deepcopy(pack)
        result = compact_pack.pack_page(request, state, _thread_record)
        return {**result, "complete": state["complete"], "cursor": {**request.cursor, compact_pack.PACK_CURSOR: state},
                "cycle_generation": lane_cycle_generation(request.cursor)}
    receipt = _checkpoint_and_pointer_lane(request)
    if pack is not None:
        receipt["cursor"][compact_pack.PACK_CURSOR] = pack
    if (receipt["complete"] and not receipt.get("errors") and not request.legal_hold
            and compact_pack.pass_wanted(request.home)):
        # The normal checkpoint work always runs first. Don't give this tick a second page.
        receipt["complete"] = False
        receipt["cursor"][compact_pack.PACK_CURSOR] = compact_pack.new_pack_state()
    return receipt


def _checkpoint_and_pointer_lane(request: StorageLaneRequest) -> dict:
    previous = request.cursor.get(_CURSOR)
    if request.legal_hold:
        return maintain_compact_reachability_lane(request)
    if previous is not None and (
        not isinstance(previous, dict) or previous.get("version") != 1
        or type(previous.get("complete")) is not bool or type(previous.get("turn")) is not int
        or not 0 <= previous["turn"] < len(_FOLDERS) or not isinstance(previous.get("folders"), dict)
        or not isinstance(previous.get("kept"), dict)
        or any(type(previous.get(k)) is not int or previous[k] < 0
               for k in ("pages", "removed", "absent_after_intent"))
    ):
        # Don't interpret a foreign cursor as a previous positive cleanup intention.
        receipt = maintain_compact_reachability_lane(request)
        receipt["cursor"][_CURSOR] = previous
        receipt.setdefault("skipped", {})["legacy_pointer_cursor_unknown"] = 1
        return receipt
    if previous is None or previous.get("complete") is True:
        receipt = maintain_compact_reachability_lane(request)
        if previous is not None:
            receipt["cursor"][_CURSOR] = previous
        elif receipt["complete"] and not receipt.get("errors") and _present(request.home):
            # The normal checkpoint work always runs first. Don't give this tick a second page.
            receipt["complete"] = False
            receipt["cursor"][_CURSOR] = {"version": 1, "folders": {}, "turn": 0, "pages": 0, "complete": False,
                                           "removed": 0, "absent_after_intent": 0, "kept": {}}
        return receipt
    state = deepcopy(previous)
    result = _page(request, state)
    return {**result, "complete": state["complete"], "cursor": {**request.cursor, _CURSOR: state},
            "cycle_generation": lane_cycle_generation(request.cursor)}
