"""Read-only rollback contract for K7. A mirror is never a source of guard files or creator authority."""
from __future__ import annotations

import hashlib
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from ..common.nofollow_fs import inspect_file_snapshot_beneath, read_bytes_snapshot_beneath
from ..common.strict_json import load_strict_json
from . import creation_root_rows as mirror
from . import fr_export_state as journal
from . import owner_state as state
from .fr_domain_registry import DOMAINS, ROOT_LOCK_DOMAIN
from .fr_export_old import OldReader, Probe
from .fr_source_identity import _namespace, identity_for_source
from .owner_state_rows import Entity

DOMAIN = ROOT_LOCK_DOMAIN
_EMPTY = hashlib.sha256(b'').hexdigest()
_CHECK = """
def verify(old, args):
    ws = args['workspace']
    for anchor, stamp, exclusive, lock_inode in args['rows']:
        generation = old.creation_generation(ws, root_id=anchor)
        path = old._root_guard_path(ws, anchor) if anchor else old._guard_path(ws)
        lock = old._guard_stamp(path.with_suffix('.lock') if anchor else path.with_name(path.name + '.lock'))
        if (lock[0] if lock is not None else None) != lock_inode:
            return False
        if generation[1] != (tuple(stamp) if stamp is not None else None):
            return False
        expected = tuple(exclusive) if exclusive is not None else None
        if anchor:
            if generation[2] != expected or old.creation_root_sidecars_exist(ws, anchor) != (
                    stamp is not None or lock_inode is not None):
                return False
        elif old._guard_stamp(path.with_name('.creation-exclusive-generation.lock')) != expected:
            return False
    return True
"""
_PROBE = Probe('agent/subagents/coordination.py', _CHECK)


@dataclass(frozen=True)
class _Batch:
    watermark: journal.Watermark
    workspace: Path
    rows: tuple


def _arguments(batch, _release):
    return {'workspace': str(batch.workspace), 'rows': batch.rows}


@dataclass(frozen=True)
class _UnchangedFiles(OldReader):
    # No legacy outputs to read back. Keep both original probes in the existing watermark
    # fingerprint (and for offline compatibility tests), never as a claim that a child ran.
    required_releases: ClassVar[tuple[str, ...]] = ()


@dataclass(frozen=True)
class _FileAuthority:
    """No output, destination resolver, or body callback exists on this adapter."""
    version: str = 'k7-file-authority-v1'
    old_reader: OldReader = _UnchangedFiles(_PROBE, _PROBE, _arguments)


EXPORTER = _FileAuthority()


def _require(ok):
    journal.need(ok, 'K7_MIRROR_MISMATCH', DOMAIN)


def _file(root, parts, *, lock=False):
    if lock:
        # The legacy contract is the reservation's identity/presence, never the bytes of a live lock.
        observed = inspect_file_snapshot_beneath(root, parts, require_dir_fd=True)
    else:
        # Both released producers write a tiny empty JSON object to advance a generation.
        observed = read_bytes_snapshot_beneath(root, parts, max_bytes=64, require_dir_fd=True)
        if observed is not None:
            _require(load_strict_json(observed.content) == {})
    if observed is None:
        return None
    _require(observed.stat.st_uid == os.geteuid() and not observed.stat.st_mode & 0o022)
    return mirror._source_stat(observed.stat, lock=lock)


def _project(root, parts):
    return (_file(root, (*parts, '.create-subagents.guard')),
            _file(root, (*parts, '.create-subagents.guard.lock'), lock=True),
            _file(root, (*parts, '.creation-exclusive-generation.lock')))


def _evidence(root, parts, scope, project, head):
    key, wire = head.key, head.value
    _require(not head.deleted and type(wire) is bytes and hashlib.sha256(wire).digest() == head.source_signature)
    if key == mirror._WORKSPACE_KEY:
        anchor, stamp, lock = '', project[0], project[1]
        expected = mirror._records((*project, None, None), None, {key: head}, None)[key]
    else:
        fields = load_strict_json(key)
        _require(type(fields) is list and len(fields) == 2 and fields[0] == 'root'
                 and mirror._json(fields).decode() == key)
        _, anchor = identity_for_source(scope, tuple(fields)).key
        # The anchor is not a pathname. Both old versions take precisely this hash of its UTF-8 bytes.
        digest = hashlib.sha256(anchor.encode()).hexdigest()
        directory = (*parts, '.creation-roots', digest[:2])
        stamp = _file(root, (*directory, digest))
        lock = _file(root, (*directory, digest + '.lock'), lock=True)
        previous = load_strict_json(wire)
        _require(type(previous) is dict and type(previous.get('creator_confirmed')) is bool
                 and all(previous.get(k) is None or type(previous[k]) is str
                         for k in ('creator_run', 'creating_parent')))
        reservation = previous.get('reservation')
        _require(reservation is None or type(reservation) is list and len(reservation) == 3
                 and all(type(n) is int and n >= 0 for n in reservation))
        # Historical creator attribution may survive closure. It is not derivable from sidecars,
        # not supplied to old readers, and must never be used to authorize a restore or retirement.
        expected = mirror._records((*project, stamp, lock), key, {key: head, mirror._WORKSPACE_KEY: None}, None)[key]
    _require(mirror._json(expected) == wire)
    exclusive = project[2]
    return anchor, stamp[1:] if stamp else None, exclusive[1:] if exclusive else None, lock[1] if lock else None


def pages(db, source):
    """Pin one physical scope/SQLite snapshot and stream bounded old-reader inputs in birth order."""
    mark, root = source.watermark, source.root
    try:
        row = db.execute('SELECT id,physical_owner,workspace,incarnation,domain,epoch,last_birth '
                         'FROM fr_namespace WHERE id=?', (mark.ns,)).fetchone()
        journal.need(row and mark == journal.capture(db, row, mark.contract), 'WATERMARK_CHANGED', DOMAIN)
        # This producer creates only committed observation rows, never segments, tombstones,
        # reclaim checkpoints or business intents. Do not sign off on unrecognised obligations.
        journal.need(mark.domain == DOMAIN and mark.last_birth > 0 and not mark.visible_prefix
                     and not mark.delete_revision and mark.deletes == mark.outbox == _EMPTY
                     and not db.execute('SELECT 1 FROM fr_intent WHERE ns=? AND NOT '
                                        "(canonical_key=? AND revision=1 AND kind='reproject' AND "
                                        "intent_key='verified' AND phase='done') LIMIT 1",
                                        (mark.ns, journal._KEY)).fetchone(), 'SOURCE_UNKNOWN', DOMAIN)
        parts = tuple(mark.workspace.split('/'))
        _require(len(parts) == 4 and parts[:3] == ('workspace', 'runtime', 'workspaces')
                 and parts[3] not in ('', '.', '..') and '\x00' not in parts[3] and '\\' not in parts[3])
        workspace = root.joinpath(*parts)
        data = (*parts, 'subagents')
        with _namespace(root, workspace, DOMAINS[DOMAIN], 'object') as scope:
            loc = scope.workspace
            _require(scope.physical_owner == mark.owner and loc.location == parts
                     and mirror._json([loc.directory, loc.registration.hex()]).decode() == mark.incarnation)
            project = _project(root, data)
            batch, used, count, shared = [], 0, 0, False
            for key, rev, birth, deleted, sig, wire in db.execute(
                    'SELECT canonical_key,revision,birth,deleted,source_signature,value FROM fr_entity '
                    'WHERE ns=? ORDER BY birth', (mark.ns,)):
                count += 1
                _require(birth == count)
                evidence = _evidence(root, data, scope, project, Entity(key, rev, bool(deleted), sig, wire))
                size = max(len(key.encode()) + len(sig) + len(wire), len(journal.encode(evidence)))
                _require(size <= state._OWNER_STATE_MAX_BYTES)
                if batch and (len(batch) >= state._OWNER_STATE_MAX_ENTRIES or used + size > state._OWNER_STATE_MAX_BYTES):
                    yield _Batch(mark, workspace / 'subagents', tuple(batch))
                    batch, used = [], 0
                shared |= key == mirror._WORKSPACE_KEY
                batch.append(evidence)
                used += size
            _require(count == mark.last_birth and shared and _project(root, data) == project)
            if batch:
                yield _Batch(mark, workspace / 'subagents', tuple(batch))
    except journal.Refusal:
        raise
    except (OSError, sqlite3.Error, ValueError, RuntimeError, TypeError) as exc:
        raise journal.Refusal('K7_MIRROR_MISMATCH', DOMAIN) from exc


def inspect(db, source, *, check=None, readers=None):
    """Verify every unchanged original against the frozen row census before journal signoff."""
    result = hashlib.sha256()
    journal.feed(result, (EXPORTER.version, source.watermark.token))
    for batch in pages(db, source):
        if check:
            check()
        for observation in batch.rows:
            journal.feed(result, observation)
        if readers is not None:
            EXPORTER.old_reader.check_outputs(readers, batch, DOMAINS[DOMAIN])
    return result.hexdigest()


def check_authoritative_files(db, source):
    """Called by the low-level lowering path as well, independently of the outer coordinator."""
    if source.watermark.domain == DOMAIN:
        journal.need(inspect(db, source) == journal.read_mark(db, source.watermark),
                     'WATERMARK_CHANGED', DOMAIN)
