"""Read/repair the K7 shadow of the existing creation guards. Never grant a guard from a row.

Root stamps and the semantic presence of their lock are the legacy source, including for
an old process. The two project-wide epochs have one shared row, not one stale copy
per root. Process-local pins and sequence counters are intentionally not persisted.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import stat
from pathlib import Path

_LOG = logging.getLogger(__name__)
_DOMAIN = "w_root_lock"
_WORKSPACE_KEY = '["workspace_epoch"]'


def _json(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _source(path, *, lock=False):
    try:
        info = path.stat(follow_symlinks=False)
    # absent: 来源文件不存在：没有来源信息可读
    except FileNotFoundError:
        return None
    return _source_stat(info, lock=lock)


def _source_stat(info, *, lock=False):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("ROOT_SOURCE_UNVERIFIED")
    if lock:
        # macOS/Windows expose birthtime. On other systems a change to the
        # weaker ctime evidence may drop attribution, never grant it to a new lock.
        # absent: 只有 Windows 的 stat 带 st_birthtime_ns（12-18 本机 macOS 3.14t 实测没有），其余平台用 ctime
        return [info.st_dev, info.st_ino, getattr(info, "st_birthtime_ns", info.st_ctime_ns)]
    return [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns]


def _image(project, root):
    return (
        _source(project), _source(project.with_name(project.name + ".lock"), lock=True),
        _source(project.with_name(".creation-exclusive-generation.lock")),
        _source(root) if root is not None else None,
        _source(root.with_suffix(".lock"), lock=True) if root is not None else None,
    )


def _old(head):
    if head is None:
        return {}
    if head.deleted:
        # The writer-switch job owns tombstones, not this shadow writer.
        raise ValueError("ROOT_HEAD_TOMBSTONED")
    if not head.value or hashlib.sha256(head.value).digest() != head.source_signature:
        return {}
    value = json.loads(head.value)
    return value if isinstance(value, dict) else {}


def _records(image, root_key, heads, creator):
    workspace, barrier, exclusive, stamp, lock = image
    result = {}
    if any((workspace, barrier, exclusive)) or heads[_WORKSPACE_KEY]:
        result[_WORKSPACE_KEY] = {
            "workspace_generation": workspace, "exclusive_generation": exclusive,
            "lock_identity": barrier[:2] if barrier else None,
        }
    if root_key is None or not (stamp or lock or heads[root_key]):
        return result
    previous = _old(heads[root_key])
    phase = "published" if stamp else "prepared" if lock else "closed"
    same = bool(lock and previous.get("reservation") == lock and previous.get("state") != "closed")
    retain = same or phase == "closed"
    # Source files {} / empty never contain a parent. Only bind an actual
    # creating task to this physical reservation before its first publication.
    run = previous.get("creator_run") if retain else None
    parent = previous.get("creating_parent") if retain else None
    confirmed = retain and previous.get("creator_confirmed") is True
    if creator is not None and lock and not stamp and not confirmed:
        run, parent, confirmed = creator
    if phase == "published" and not confirmed:
        # An older writer may have published after somebody else abandoned a
        # preparation. A stamp is not evidence that the prepared task succeeded.
        run = parent = None
    result[root_key] = {
        "state": phase, "root_generation": stamp, "lock_identity": lock[:2] if lock else None,
        "reservation": lock if lock else previous.get("reservation") if retain else None,
        "creator_run": run, "creating_parent": parent, "creator_confirmed": confirmed,
    }
    return result


def _warn_root_diverged(reason=None):
    if reason is None:
        _LOG.warning("ROOT_ROW_DIVERGED reason=legacy_observation action=repair_from_files "
                     "创建记录的副本与原文件不同，系统将按原文件重新核对副本。")
    else:
        _LOG.warning("ROOT_ROW_DIVERGED reason=%s action=retain_files_retry_next_operation "
                     "本次未能核实副本，仍以原文件为准；下一次相关操作会重新核对。", reason)


def _repair(repo, project, root, root_key, *, mutation, acquired, creator):
    from .owner_state import OwnerStateError
    from .owner_state_rows import Observed

    keys = (_WORKSPACE_KEY, root_key) if root_key else (_WORKSPACE_KEY,)
    notified = False
    # Another root may advance the shared epoch while our shared barrier is
    # held. Never replay an old snapshot against a newly fetched revision.
    for _ in range(3):
        heads = repo.mirror_heads(keys)
        image = _image(project, root)
        wanted = _records(image, root_key, heads, creator)
        changes = []
        for key, value in wanted.items():
            head = heads[key]
            wire = _json(value)
            signature = hashlib.sha256(wire).digest()
            if not head or head.deleted or (head.value, head.source_signature) != (wire, signature):
                changes.append(Observed(key, head.revision if head else 0, wire, signature))
        if not changes:
            return
        def expected_birth(change):
            if not acquired:
                return False
            old = heads[change.key]
            if change.key == _WORKSPACE_KEY:
                return old is None and image[0] is None and image[2] is None
            return (old is None or _old(old).get("state") == "closed") and image[3] is None and image[4] is not None

        if not mutation and not notified and not all(map(expected_birth, changes)):
            _warn_root_diverged()
            notified = True
        try:
            repo.commit_observations(tuple(changes), still_current=lambda: image == _image(project, root), ready=True)
        except OwnerStateError as exc:
            if exc.code in {"OWNER_STATE_FR_REV_CONFLICT", "OWNER_STATE_FR_SOURCE_CHANGED"}:
                continue
            raise
        # A file-only writer can move again after the SQLite COMMIT. Verify
        # both sides, preserving the bounded retry even when there is churn.
        checked = repo.mirror_heads(keys)
        if (all(checked[r.key] and not checked[r.key].deleted
                and (checked[r.key].source_signature, checked[r.key].value) == (r.source_signature, r.value)
                for r in changes) and _image(project, root) == image):
            return
    raise OwnerStateError("ROOT_SOURCE_MOVING")


def mirror_creation_root(workspace, project: Path, root: Path | None, anchor: str, *,
                         mutation=False, acquired=False, creator=None, missing_witnesses=None):
    """One point lookup; unavailable K0 or an unregistered override never changes file semantics."""
    ws = Path(os.path.abspath(workspace))
    if ws.name != "subagents" or ws.parts[-5:-2] != ("workspace", "runtime", "workspaces"):
        return
    home = ws.parents[4]
    try:
        if project.parent != ws or ws.resolve(strict=False) != ws:
            raise ValueError("ROOT_WORKSPACE_UNVERIFIED")
        try:
            (home / "owner_state.sqlite3").lstat()
        except FileNotFoundError:
            # 缺库时只查曾经登记的证据，不参与本次授权。整批同一 owner 退出创建锁后
            # 复核一次；期间若已建库，按当时文件核对，不把旧的创建者身份写到新库。
            if missing_witnesses is not None:
                missing_witnesses[home] = lambda _: mirror_creation_root(workspace, project, root, anchor)
                return
            # Never turn a previously witnessed database loss into a normal
            # unadmitted owner. The witness probe does not birth a runtime DB.
            from . import owner_state

            with owner_state._owner(home) as owner:
                if owner.runtime_id is not None:
                    owner_state._read_ticket(owner)
            return
        if not ws.is_dir():
            raise ValueError("ROOT_WORKSPACE_UNVERIFIED")
        from .fr_domain_registry import DOMAINS
        from .fr_source_identity import _namespace, identity_for_source
        from .owner_state_rows import FileRows

        with _namespace(home, ws.parent, DOMAINS[_DOMAIN], "object") as scope:
            loc = scope.workspace
            incarnation = _json([loc.directory, loc.registration.hex()]).decode()
            repo = FileRows.open(home, workspace="/".join(loc.location), incarnation=incarnation,
                                 domain=_DOMAIN, nonblocking=True)
            if repo.namespace.owner != scope.physical_owner:
                raise ValueError("ROOT_PHYSICAL_OWNER_CHANGED")
            key = _json(identity_for_source(scope, ("root", anchor)).key).decode() if anchor else None
            _repair(repo, project, root, key, mutation=mutation, acquired=acquired, creator=creator)
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        # absent: 捕获的几类异常里只有部分带 code 或 sqlite_errorname，其余用类型名作原因
        _warn_root_diverged(getattr(exc, "code", None) or getattr(exc, "sqlite_errorname", None) or type(exc).__name__)
