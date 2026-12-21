"""Completed backup naming: <run>/manifest.json is retained logically in <run>.mbak.

This is maintenance of a host-owned shared directory, not owner memory collection.
Interpret absolute names in an old manifest as lexical evidence only; never read a source
named there. Discover all pending journals before visiting the stock; a normal new journal
can only name the never-reused directory its own writer just created. Recheck that owner's
journal and its complete marker before changing the namespace. Unknown provenance stays put.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import threading
import time
from copy import deepcopy
from pathlib import Path

from ..common.bounded_walk import directory_page
from . import migration_backup_archive as arc

_RUN = re.compile(r"memory-v2-[0-9]{8}T[0-9]{12}Z-[0-9a-f]{12}\Z")

# 目录超过此冷却期才允许归档，缺证保留；静默期使用同一周期复查。
_MIGRATION_BACKUP_MIN_AGE_SECONDS = 24 * 60 * 60
_SCHEMA = "my-agent.memory-migration.v2"
_JOURNAL = ("memory", "migration.journal.json")
_MARKER = ("memory", "migration.json")


def _run(value):
    return isinstance(value, str) and _RUN.fullmatch(value) is not None


class _PageFull(Exception):
    """Resume the same verified metadata item with a fresh byte budget."""


def _json(root, rel, limit, budget=None):
    with arc.source(root, tuple(rel)) as stream:
        before = arc.stamp(os.fstat(stream.fileno()))
        arc.require(before[2] <= limit and (budget is None or before[2] <= budget.max_bytes))
        if budget is not None and before[2] > budget.max_bytes-budget.size:
            raise _PageFull
        raw = stream.read(before[2]+1)
        if budget is not None:
            budget.charge(size=len(raw))
        doc = json.loads(raw)
        arc.require(isinstance(doc, dict) and arc.stamp(os.fstat(stream.fileno())) == before)
        return doc, before


def _manifest_row(row, seen, run, root, owner_id):
    arc.require(isinstance(row, dict) and isinstance(row.get("source"), str) and type(row.get("existed")) is bool)
    src, dst = Path(row["source"]), row.get("backup")
    arc.require(src.is_absolute() and ".." not in src.parts and isinstance(dst, str))
    if src.parts[-2:] == _MARKER:
        original = src.parents[1]
        # Only a marker in a canonical owner root is ownership evidence. An
        # unrelated nested legacy file named memory/migration.json is not.
        for n in (3, 5):
            tail = original.parts[-n:]
            if len(tail) == n and tail[0] == "owners":
                try:
                    owner_id(root, root.joinpath(*tail))
                except ValueError:  # absent: not a canonical owner root, so this marker is no ownership evidence
                    continue
                arc.require(seen.setdefault("marker", str(original)) == str(original))
    if not row["existed"]:
        arc.require(dst == "")
        return
    dest = Path(dst)
    arc.require(dest.is_absolute() and ".." not in dest.parts)
    chain = (*arc.ROOT, run)
    hits = [i for i, part in enumerate(dest.parts) if part == chain[0] and dest.parts[i:i+len(chain)] == chain]
    arc.require(len(hits) == 1)
    i = hits[0]
    anchor = Path(*dest.parts[:i])
    rel = dest.parts[i+len(chain):]
    arc.require(len(rel) >= 2 and rel[0] in ("owner", "home", "external"))
    if rel[0] == "owner":
        suffix = rel[1:]
        arc.require(src.parts[-len(suffix):] == suffix)
        actual_owner = src.parents[len(suffix)-1]
        binding = [owner_id(root, root/actual_owner.relative_to(anchor)), str(anchor), str(actual_owner)]
        arc.require(seen.setdefault("binding", binding) == binding)
    elif rel[0] == "home":
        arc.require(anchor.joinpath(*rel[1:]) == src)
    else:
        expected = hashlib.sha256(str(src).encode("utf-8", "replace")).hexdigest()[:16]
        arc.require(rel == ("external", expected, src.name))
    # An already incomplete source is not a proved backup. All filesystem reads
    # stay beneath the CURRENT backup; absolute names above were only evidence.
    arc.require(stat.S_ISREG(arc.leaf(root, (*arc.ROOT, run, *rel)).st_mode))


class _ManifestLocal(threading.local):
    """One incomplete JSON token per thread; the durable offset stays at a complete token."""
    tail: tuple[tuple, bytes] | None = None


# Restart may reread that one token, never the completed prefix of the manifest.
_manifest_local = _ManifestLocal()


def _manifest_page(root, active, budget, owner_id):
    import codecs

    run, sig = active["run"], active["manifest"]
    s = active.setdefault("reader", {"token": "open", "offset": 0, "keys": []})
    offset = s["offset"]
    key = str(root), run, tuple(sig), offset
    carry = _manifest_local.tail
    prefix = carry[1] if carry and carry[0] == key else b""
    room = budget.max_bytes-budget.size
    if room <= 0:
        return False
    with arc.source(root, arc.ROOT + (run, "manifest.json")) as handle:
        arc.require(arc.stamp(os.fstat(handle.fileno())) == sig)
        handle.seek(offset+len(prefix))
        block = handle.read(min(room, max(0, arc.MIGRATION_BACKUP_CHUNK_BYTES-len(prefix))))
        eof = handle.tell() == sig[2]
        arc.require(arc.stamp(os.fstat(handle.fileno())) == sig)
    budget.charge(size=len(block))
    raw = prefix+block
    text = codecs.getincrementaldecoder("utf-8")().decode(raw, final=eof)
    i, decoder = 0, json.JSONDecoder()
    # The three budgets cover directory items, manifest rows and archive chunks;
    # an alias or malformed/truncated token never advances past verified input.
    while i < len(text) and budget.entries < budget.max_entries:
        if time.monotonic() >= budget.deadline:
            break
        if text[i] in " \t\r\n":
            i += 1
            continue
        token, c = s["token"], text[i]
        if token in ("key", "value", "row") and not (token == "value" and s["field"] == "files"):
            if token == "row" and c == "]" and s.pop("empty", False):
                s["token"] = "field_end"
                i += 1
                continue
            try:
                value, end = decoder.raw_decode(text, i)
            except json.JSONDecodeError:
                if eof or (i == 0 and len(raw) >= arc.MIGRATION_BACKUP_CHUNK_BYTES):
                    raise
                break
            if token == "key":
                arc.require(value in ("schema_version", "created_at", "files") and value not in s["keys"])
                s["keys"].append(value)
                s.update(field=value, token="colon")
            elif token == "value":
                arc.require(isinstance(value, str) and (s["field"] != "schema_version" or value == _SCHEMA))
                s["token"] = "field_end"
            else:
                _manifest_row(value, s, run, root, owner_id)
                s["empty"] = False
                s["token"] = "row_end"
                budget.charge(entries=1)
            i = end
            continue
        if token == "field_end" and c in ",}":
            s["token"] = "key" if c == "," else "end"
        elif token == "row_end" and c in ",]":
            s["token"] = "row" if c == "," else "field_end"
        elif token == "open" and c == "{":
            s["token"] = "key"
        elif token == "colon" and c == ":":
            s["token"] = "value"
        elif token == "value" and s["field"] == "files" and c == "[":
            s.update(token="row", empty=True)
        else:
            raise ValueError("MEMORY_MIGRATION_MANIFEST_UNVERIFIED")
        i += 1
    consumed = len(text[:i].encode("utf-8"))
    s["offset"] += consumed
    leftover = raw[consumed:]
    # The on-disk format contains paths and booleans, not source bodies. Retain
    # neither an unbounded token nor unparsed text in the shared maintenance cursor.
    arc.require(len(leftover) < 3*arc.MIGRATION_BACKUP_CHUNK_BYTES)
    _manifest_local.tail = ((str(root), run, tuple(sig), s["offset"]), leftover)
    if not (eof and s["offset"] == sig[2]):
        return False
    arc.require(s["token"] == "end" and "schema_version" in s["keys"] and "files" in s["keys"]
                and "binding" in s and s.get("marker") == s["binding"][2])
    _manifest_local.tail = None
    owner, origin, _ = s["binding"]
    active.update(authority=dict(owner=owner, origin=origin, manifest=sig, run=run), step="build")
    del active["reader"]
    return True


def _journal_ref(root, rel, limit, budget=None):
    try:
        journal, _ = _json(root, (*rel, *_JOURNAL), limit, budget)
    except FileNotFoundError:  # absent: this run folder has no migration journal
        return None
    value = journal.get("backup_dir")
    arc.require(isinstance(value, str) and _run(Path(value).name))
    return Path(value).name


def _complete(root, authority, run, active, budget):
    owner = arc.parts(authority["owner"])
    rel = owner+_MARKER
    checked = active.pop("checked_marker", None)
    if not checked or arc.stamp(arc.leaf(root, rel)) != checked:
        marker, checked = _json(root, rel, 1 << 20, budget)
        ref, current = marker.get("backup_dir"), marker.get("run_id")
        arc.require(marker.get("schema_version") == _SCHEMA and marker.get("status") == "complete" and _run(current))
        # An older completed run or a different suffix at the same timestamp
        # cannot establish completion for a newer abandoned folder.
        arc.require(current == run or current.rsplit("-", 1)[0] > run.rsplit("-", 1)[0])
        arc.require(ref == "" or ref == str(Path(authority["origin"]).joinpath(*arc.ROOT, current))
                    or ref == str(root.joinpath(*arc.ROOT, current)))
    try:
        arc.require(_journal_ref(root, owner, 8 << 20, budget) != run)
    except _PageFull:
        active["checked_marker"] = checked
        raise


def _is_owner(root, rel, owner_id):
    try:
        return owner_id(root, root.joinpath(*rel))
    except ValueError:  # absent: not a canonical owner root; None means no owner
        return None


def _new_frame(rel):
    return dict(rel=list(rel), cursor={}, names=[], done=False)


def _census(root, state, budget, owner_id):
    frames = state.setdefault("owners", [_new_frame(("owners",))])
    refs = state.setdefault("pending", [])
    while frames and not budget.exhausted():
        frame = frames[-1]
        rel = tuple(frame["rel"])
        if not frame["names"]:
            if frame["done"]:
                frames.pop()
                continue
            names, cursor, done = directory_page(root, rel, frame["cursor"], min(8, budget.max_entries-budget.entries))
            arc.require(cursor.get("last_scanned", len(names)) == len(names))
            frame.update(cursor=cursor, names=names[::-1], done=done)
            budget.charge(entries=max(1, len(names)))
            continue
        name = frame["names"].pop()
        child = (*rel, name)
        budget.charge(entries=1)
        if (name == ".my-agent-runtime" or rel == ("owners",) and name not in ("local", "providers")
                or len(rel) == 3 and rel[:2] == ("owners", "providers") and name not in ("groups", "users")):
            continue
        try:
            with arc.directory(root, rel) as parent:
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:  # absent: the entry left between listing and stat
            continue
        if not stat.S_ISDIR(info.st_mode):
            continue
        arc.checked(info)
        if len(child) == 3 and child[:2] == ("owners", "local") or len(child) == 5:
            if _is_owner(root, child, owner_id):
                try:
                    ref = _journal_ref(root, child, budget.max_bytes, budget)
                except _PageFull:
                    frame["names"].append(name)
                    return
                if ref and ref not in refs:
                    refs.append(ref)
        else:
            frames.append(_new_frame(child))
    if not frames:
        state.pop("owners")
        state["phase"] = "stock"


def _stock_state(root):
    try:
        info = arc.leaf(root, arc.ROOT)
    except (FileNotFoundError, NotADirectoryError):  # absent: no legacy backup root, so there is no stock to pack
        return []
    arc.require(stat.S_ISDIR(info.st_mode))
    return arc.stamp(info)[:4]


def due(home, cursor, now):
    if not hasattr(os, "geteuid"):  # absent: a host without POSIX IDs has no private backup pack
        return False
    if not isinstance(cursor, dict):
        return False
    try:
        sig = _stock_state(home.root)
    except (OSError, ValueError):
        return False
    return bool(sig and (cursor.get("phase") or now >= cursor.get("next_at", 0) or
                         cursor.get("stock_stamp") != sig))


def _begin(root, run, now, pending):
    arc.require(_run(run) and run not in pending)
    info = arc.leaf(root, arc.ROOT+(run,))
    arc.require(stat.S_ISDIR(info.st_mode) and now-info.st_mtime > _MIGRATION_BACKUP_MIN_AGE_SECONDS)
    manifest = arc.leaf(root, arc.ROOT+(run, "manifest.json"))
    arc.require(stat.S_ISREG(manifest.st_mode))
    return dict(run=run, token=secrets.token_hex(12), manifest=arc.stamp(manifest), folder=arc.stamp(info), step="manifest")


def _names(active):
    run, token = active["run"], active["token"]
    arc.require(_run(run) and re.fullmatch("[0-9a-f]{24}", token) is not None)
    return run, "."+run+"."+token+".part", run+".mbak", "."+run+"."+token+".retiring"


def _stat(fd, name):
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:  # absent: _stat answers None for a missing name; every caller checks it
        return None


def _clear_stage(root, active):
    # The random name was durably reserved in the existing election cursor before
    # first creation. Remove only that private staging file; never a final archive.
    _run_name, stage, _, _ = _names(active)
    with arc.directory(root, arc.ROOT) as fd:
        for name in (stage+"-journal", stage):
            info = _stat(fd, name)
            if info is not None:
                arc.checked(info, private=True)
                os.unlink(name, dir_fd=fd)


def _advance_active(root, active, now, pending, budget, owner_id, open_archive):
    run, stage, archive, aside = _names(active)
    arc.require(run not in pending)
    # The token is stored before first staging. A crash can put the verified
    # archive on disk before the outer cursor records its rename/retirement.
    if active["step"] in ("manifest", "build"):
        with arc.directory(root, arc.ROOT) as parent:
            existing = _stat(parent, archive)
        if existing is not None:
            with open_archive(root, archive) as db:
                authority = arc.get(db, "authority")
                if arc.get(db, "token") == active["token"]:
                    original = json.loads(db.execute("SELECT stamp FROM members WHERE path=''").fetchone()[0])
                    arc.require(arc.get(db, "format") == arc.FORMAT and arc.get(db, "work")["phase"] == "sealed"
                                and authority["run"] == run and original == active["folder"])
                    active.update(step="retire", authority=authority, published=arc.stamp(existing))
                else:
                    # A journal recovered while the old original was still retiring.
                    # Never overwrite its archive or assume the newly materialized folder is identical.
                    sig = arc.stamp(arc.checked(existing, private=True))
                    arc.require(active.setdefault("prior", sig) == sig)
    if active["step"] == "manifest":
        arc.require(arc.stamp(arc.leaf(root, arc.ROOT+(run,))) == active["folder"])
        if not _manifest_page(root, active, budget, owner_id) or budget.exhausted():
            return False
    authority = active["authority"]
    _complete(root, authority, run, active, budget)
    if budget.exhausted():
        return False
    with arc.directory(root, arc.ROOT) as fd:
        src, retired, final = (_stat(fd, n) for n in (run, aside, archive))
        if retired is None and src is not None:
            arc.require(arc.stamp(arc.checked(src)) == active["folder"] and now-src.st_mtime > _MIGRATION_BACKUP_MIN_AGE_SECONDS)
            arc.require(arc.stamp(arc.leaf(root, arc.ROOT+(run, "manifest.json"))) == authority["manifest"])
        if active.get("prior"):
            arc.require(arc.stamp(arc.checked(final, private=True)) == active["prior"])
        if active["step"] == "build":
            arc.require(src is not None and retired is None and (final is None or active.get("prior")))
            new = _stat(fd, stage) is None
            with open_archive(root, stage, writable=True, create=new) as db:
                if new:
                    arc.init(db, authority, src, active["token"])
                sealed = arc.build(db, root, run, active["token"], budget)
            if not sealed:
                return False
            active.update(step="compare" if active.get("prior") else "publish",
                          seal=arc.stamp(arc.checked(_stat(fd, stage), private=True))[:4])
            if budget.exhausted():
                return False
        if active["step"] == "compare":
            arc.require(arc.stamp(arc.checked(_stat(fd, stage), private=True))[:4] == active["seal"])
            with open_archive(root, archive) as prior, open_archive(root, stage) as fresh:
                arc.require(arc.get(fresh, "token") == active["token"])
                if not arc.verify_existing(prior, fresh, active.setdefault("comparison", {}), budget):
                    return False
            active.update(step="retire", published=active["prior"])
            if budget.exhausted():
                return False
        if active["step"] == "publish":
            if final is None:
                arc.require(src is not None and arc.stamp(arc.checked(_stat(fd, stage), private=True))[:4] == active["seal"])
                arc.renamed(fd, stage, archive)
                final = _stat(fd, archive)
            arc.require(arc.stamp(arc.checked(final, private=True))[:4] == active["seal"])
            active.update(step="retire", published=arc.stamp(final))
            if budget.exhausted():
                return False
        arc.require(active["step"] == "retire" and final is not None and arc.stamp(arc.checked(final, private=True)) == active["published"])
        if retired is None:
            if src is None:
                if active.get("prior") and _stat(fd, stage) is not None:
                    arc.require(arc.stamp(arc.checked(_stat(fd, stage), private=True))[:4] == active["seal"])
                    _clear_stage(root, active)
                return True  # already finished prior to saving the final cursor
            arc.renamed(fd, run, aside)
            retired = _stat(fd, aside)
        arc.require(arc.stamp(arc.checked(retired))[:2] == active["folder"][:2])
        index = stage if active.get("prior") else archive
        if active.get("prior"):
            arc.require(arc.stamp(arc.checked(_stat(fd, stage), private=True))[:4] == active["seal"])
        with open_archive(root, index) as db:
            arc.require(arc.get(db, "work")["phase"] == "sealed" and arc.get(db, "token") == active["token"]
                        and arc.get(db, "authority") == authority)
            left = arc.retire(db, root, aside, active.get("left"), budget)
        active["left"] = left
        if not left:
            if active.get("prior"):
                _clear_stage(root, active)
            os.fsync(fd)
        return not left


def advance(home, previous, now, budget, owner_id, *, open_archive, capacity_deferred: type[sqlite3.Error]):
    root = home.root
    state = deepcopy(previous) if isinstance(previous, dict) else {}
    state.setdefault("phase", "journals")
    try:
        if state["phase"] == "journals":
            _census(root, state, budget, owner_id)
        while state.get("phase") == "stock" and not budget.exhausted():
            suspended = state.get("suspended", [])
            if not state.get("active") and suspended and suspended[0]["retry_at"] <= now:
                state["active"] = suspended.pop(0)
            active = state.get("active")
            if active:
                if not _advance_active(root, active, now, state["pending"], budget, owner_id, open_archive):
                    return state
                state.pop("active")
                state["progress"] = True
                continue
            names = state.setdefault("names", [])
            if not names:
                if state.get("done"):
                    if state.get("progress"):
                        return {"phase":"journals", "suspended": suspended}  # directory mutations can reorder cookies
                    return {"next_at": min(now+_MIGRATION_BACKUP_MIN_AGE_SECONDS, suspended[0]["retry_at"]) if suspended else now+_MIGRATION_BACKUP_MIN_AGE_SECONDS,
                            "stock_stamp": _stock_state(root), "suspended": suspended}
                names, cursor, done = directory_page(root, arc.ROOT, state.get("cursor", {}), min(16, budget.max_entries-budget.entries))
                state.update(names=names[::-1], cursor=cursor, done=done)
                budget.charge(entries=max(1, len(names)))
                continue
            run = names.pop()
            budget.charge(entries=1)
            if _run(run):
                try:
                    state["active"] = _begin(root, run, now, state["pending"])
                except (OSError, ValueError, KeyError, TypeError):
                    continue  # an absent owner/marker, unknown identity or unreadable manifest is never evidence
                return state  # save the private stage reservation before its first mutation
    except _PageFull:
        return state
    except capacity_deferred:
        # 连接额度满不是归档坏了；原维护者看到同一拒绝，不清暂存库或消耗它的续点。
        raise
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError):
        if state.get("active"):
            active = state.pop("active")
            if active.get("step") in ("build", "compare"):
                _clear_stage(root, active)
            elif active.get("step") in ("publish", "retire"):
                active["retry_at"] = now+_MIGRATION_BACKUP_MIN_AGE_SECONDS
                state.setdefault("suspended", []).append(active)
        else:
            return {"next_at": now+_MIGRATION_BACKUP_MIN_AGE_SECONDS, "stock_stamp": _stock_state(root), "suspended": state.get("suspended", [])}
    return state


def _restore_member(db, root, dest, row):
    rel = arc.parts(row["path"])
    if not rel:
        arc.require(row["kind"] == "d")
        return
    with arc.directory(root, (*arc.ROOT, dest, *rel[:-1])) as parent:
        if row["kind"] == "d":
            try:
                os.mkdir(rel[-1], 0o700, dir_fd=parent)
            except FileExistsError:  # absent: an interrupted restore made this folder; its type and mode are checked next
                pass
            info = arc.checked(os.stat(rel[-1], dir_fd=parent, follow_symlinks=False))
            arc.require(stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700)
            return
        arc.require(row["kind"] == "f" and re.fullmatch("[a-f0-9]{64}", row["sha"]))
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            fd = os.open(rel[-1], flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        except FileExistsError:  # resume our own interrupted private extraction, only byte-identical prefixes
            fd = os.open(rel[-1], flags, dir_fd=parent)
        with os.fdopen(fd, "r+b") as out:
            old = arc.checked(os.fstat(fd), private=True).st_size
            size = json.loads(row["stamp"])[2]
            arc.require(0 <= old <= size)
            seen, digest = 0, hashlib.sha256()
            for offset, length, data in db.execute(
                "SELECT off,length(data),substr(data,1,?) FROM chunks WHERE member=? ORDER BY off",
                (arc.MIGRATION_BACKUP_CHUNK_BYTES, row["id"]),
            ):
                arc.require(offset == seen and 0 < length == len(data) and seen+length <= size)
                digest.update(data)
                prefix = min(len(data), max(0, old-seen))
                arc.require(out.read(prefix) == data[:prefix])
                if prefix < len(data):
                    out.write(data[prefix:])
                seen += len(data)
            arc.require(seen == size and digest.hexdigest() == row["sha"])
            out.flush()
            os.fsync(fd)
            arc.require(os.path.samestat(os.fstat(fd), os.stat(rel[-1], dir_fd=parent, follow_symlinks=False)))
            out.seek(0)
            arc.require(hashlib.file_digest(out, "sha256").hexdigest() == row["sha"])


def _check_extraction(db, root, dest):
    stack = [()]
    found = 0
    while stack:
        rel = stack.pop()
        found += 1
        with arc.directory(root, (*arc.ROOT, dest, *rel)) as fd:
            with os.scandir(fd) as entries:
                for entry in entries:
                    child = (*rel, entry.name)
                    kind = "d" if entry.is_dir(follow_symlinks=False) else "f"
                    row = db.execute("SELECT kind FROM members WHERE path=?", ("/".join(child),)).fetchone()
                    arc.require(row is not None and row[0] == kind)
                    arc.checked(entry.stat(follow_symlinks=False))
                    if kind == "d":
                        stack.append(child)
                    else:
                        found += 1
            os.fsync(fd)
    arc.require(found == db.execute("SELECT count(*) FROM members").fetchone()[0])


def restore_pending_pack(root, owner, journal, *, open_archive, before_publish=lambda: None):
    """Materialize only the journal's own run. Never extract into an existing folder."""
    root, owner = Path(root), Path(owner)
    run = journal.get("run_id")
    # If it could not be a run produced by this archiver, preserve the existing
    # recovery contract (including genuinely older, differently named generations).
    if not _run(run):
        return False
    archive = run+".mbak"
    try:
        os.lstat(root.joinpath(*arc.ROOT, archive))
    except FileNotFoundError:  # absent: no packed archive for this run, so there is nothing to restore
        return False
    arc.require(journal.get("owner_home") == str(owner)
                and journal.get("backup_dir") == str(root.joinpath(*arc.ROOT, run)))
    arc.require(hasattr(os, "geteuid") and hasattr(os, "O_NOFOLLOW"))  # absent: not all hosts have POSIX IDs and no-follow opens.
    owner_name = owner.relative_to(root).as_posix()
    arc.require(arc.parts(owner_name)[:1] == ("owners",))
    arc.require(journal.get("status") == "prepared" and
                journal.get("schema_version") == "my-agent.memory-migration-journal.v1")
    with arc.directory(root, arc.ROOT) as parent:
        existing = _stat(parent, run)
        if existing is not None:
            arc.require(stat.S_ISDIR(arc.checked(existing).st_mode))
            return False
        seal = arc.stamp(arc.checked(_stat(parent, archive), private=True))
        with open_archive(root, archive) as db:
            authority = arc.get(db, "authority")
            arc.require(arc.get(db, "format") == arc.FORMAT and arc.get(db, "work")["phase"] == "sealed"
                        and authority["owner"] == owner_name and authority["run"] == run)
            for path, field in (("manifest.json", "backup_manifest_sha256"), ("long_term_records.jsonl", "records_sha256")):
                if field == "records_sha256" and not journal.get(field):
                    continue
                value = db.execute("SELECT sha FROM members WHERE path=? AND kind='f'", (path,)).fetchone()
                arc.require(value is not None and value[0] == journal.get(field))
            token = arc.get(db, "token")
            arc.require(re.fullmatch("[a-f0-9]{24}", token))
            dest = "."+run+"."+token+".unpack"
            try:
                os.mkdir(dest, 0o700, dir_fd=parent)
            except FileExistsError:  # absent: an interrupted unpack left this folder; it is checked as private next
                pass
            tmp = arc.checked(_stat(parent, dest))
            arc.require(stat.S_ISDIR(tmp.st_mode) and stat.S_IMODE(tmp.st_mode) == 0o700)
            for row in db.execute("SELECT * FROM members ORDER BY id"):
                _restore_member(db, root, dest, row)
            _check_extraction(db, root, dest)
        before_publish()
        arc.require(arc.stamp(arc.checked(_stat(parent, archive), private=True)) == seal
                    and os.path.samestat(tmp, arc.checked(_stat(parent, dest))))
        arc.renamed(parent, dest, run)
        # A materialized, independently read-back copy now owns the bytes. Never drop
        # the archive while an interrupted retirement could still depend on its index.
        if _stat(parent, "."+run+"."+token+".retiring") is None:
            before_publish()
            arc.require(arc.stamp(arc.checked(_stat(parent, archive), private=True)) == seal)
            os.unlink(archive, dir_fd=parent)
            os.fsync(parent)
        return True


def restore_handoff_packs(roots, check, owners_for_root, *, open_archive):
    """Called only after the real --all stop/fence. Homes with no packed runs need nothing."""
    for root in roots:
        try:
            # A home that has never created these backups needs no POSIX archive
            # support. In particular its legacy rollback remains unchanged on Windows.
            stock = root.joinpath(*arc.ROOT)
            arc.require(stat.S_ISDIR(os.lstat(stock).st_mode))
            if not hasattr(os, "geteuid"):  # absent: a host without POSIX IDs can roll back only if no pack exists.
                with os.scandir(stock) as entries:
                    arc.require(not any(e.name.endswith(".mbak") and _run(e.name[:-5]) for e in entries))
                continue
            with arc.directory(root, arc.ROOT) as parent, os.scandir(parent) as entries:
                packed = any(e.name.endswith(".mbak") and _run(e.name[:-5]) for e in entries)
        except FileNotFoundError:  # absent: this root has no backup folder, so it holds no pack
            continue
        if not packed:
            continue
        for owner in owners_for_root(root):
            check()
            try:
                journal, _ = _json(root, (*owner.relative_to(root).parts, *_JOURNAL), 256 << 20)
            except FileNotFoundError:  # absent: this owner has no migration journal, so it has no pending pack
                continue
            restore_pending_pack(root, owner, journal, open_archive=open_archive, before_publish=check)
