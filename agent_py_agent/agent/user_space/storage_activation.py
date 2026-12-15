"""单维护车道的存储切换：每次一个发现页或一个重试页；不启动任务。"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from pathlib import Path

from ..common import runtime_process_discovery as fence
from ..common.runtime_launch_paths import RuntimeLayout
from ..runtime_db.schema import runtime_db_path
from ..runtime_db.storage_generation import (
    EXPORT_TOKEN_KEY,
    raise_storage_generation,
    storage_headers,
)
from . import owner_state as state
from . import storage_control as control
from .owner_resolver import _owner_id, owner_identity_from_owner_id

_MAIN = "local/main"
_OLD_PROOF = {"RETIRE_PROOF_CHANGED", "RETIRE_LOCK_BUSY", "RETIRE_BUDGET_EXHAUSTED"}


class _ReleaseLayout(RuntimeLayout):
    """离线发行包的前缀在 releases/<版>/runtime；仍按发行目录识别旧版本。"""

    def stamp(self):
        import stat

        if (self.prefix(self.target) != self.target or self.target.parent != self.releases
                or self.target.resolve(strict=True) != self.target
                or (self.target / "runtime").resolve(strict=True) != self.target / "runtime"):
            raise ValueError("inventory_gap")
        info = (self.target / "runtime/my-agent-release.json").lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_mtime_ns <= 0:
            raise ValueError("inventory_gap")
        return info.st_dev, info.st_ino, info.st_mtime_ns

    def _managed(self, executable, prefix):
        if prefix is not None and prefix.parent == self.releases:
            return super()._managed(executable, prefix / "runtime")
        return super()._managed(executable, prefix)


def current_layout(prefix=None):
    here = Path(sys.prefix).resolve(strict=True)
    if here.name == "runtime" and here.parent.parent.name == "releases":
        base = here.parents[2]
        layout = _ReleaseLayout(here.parent, base, base / "releases")
    else:
        base = here.parent
        layout = RuntimeLayout(here, base, base / "releases")
    if prefix is not None and prefix != base:
        raise ValueError("inventory_gap")
    if (base / "current").resolve(strict=True) != layout.target:
        raise ValueError("identity_changed")
    layout.stamp()
    return layout


def discover(layout):
    result = fence.discover_runtime_processes(layout, inventory_factory=fence.HostInventory)
    if result.status == "ready":
        own = [p for p in result.targets if p.pid == os.getpid()]
        if (result.old or result.unattributed or result.retry_at is not None or len(own) != 1
                or own[0].runtime_path != Path(layout.target.name) or own[0].kind != "target"
                or own[0].start_ns <= 0):
            return fence.FenceResult("inventory_gap")
    return result


def _raised(root):
    with control.runtime_snapshot(runtime_db_path(root)) as db:
        if db.execute("SELECT 1 FROM metadata WHERE key=?", (EXPORT_TOKEN_KEY,)).fetchone():
            raise state.OwnerStateError("handoff_pending")
        return storage_headers(db)[1]


def _canonical(owner):
    identity = owner_identity_from_owner_id(owner)
    if _owner_id(identity) != owner or (owner != _MAIN and identity.provider != "feishu"):
        raise ValueError("invalid_owner")
    return owner


def _entry(root, entry, stored, deadline):
    fresh = {}

    def proof_for(domain):
        previous = stored.get(domain.name)
        proof = entry.proof_for(root, domain, previous)
        if previous is not None and (not proof or proof.binding() != previous):
            raise state.OwnerStateError("RETIRE_PROOF_CHANGED")
        if proof:
            fresh[domain.name] = proof.binding()
        return proof

    outcomes = entry.activate(root, ready=True, proof_for=proof_for, deadline_s=deadline)
    if set(outcomes) != {d.name for d in entry.domains}:
        raise ValueError("missing_domain")
    codes = []
    for domain in entry.domains:
        imported, retired = outcomes[domain.name]
        code = imported.state
        if code == "imported":
            code = "ready" if retired is None or retired.state == "retired" else retired.state
        if code not in control.REASONS:
            code = "activation_failed"
        if code in _OLD_PROOF and domain.name in fresh:
            stored[domain.name] = fresh[domain.name]
        elif code != "busy" and code not in _OLD_PROOF:
            stored.pop(domain.name, None)
        codes.append(code)
    return codes


def _activate(root, proofs, deadline):
    try:
        checked = []
        for entry in control.ENABLED:
            eligible = entry.eligible(root)
            if eligible is True:
                checked.append(entry)
            elif eligible is not False:
                raise ValueError("domain_gate_unconfirmed")
        if not checked:
            return "idle"
        # 先升代，避免旧版在新状态发表后仍可写；失败保留代际，不能据失败猜测可降级。
        with state._owner(root) as owner:
            owner.check()
            if not _raised(root):
                raise_storage_generation(runtime_db_path(root))
            owner.check()
            if not _raised(root):
                return "activation_failed"
            codes = [code for entry in checked for code in _entry(root, entry, proofs, deadline)]
            owner.check()
        return next((c for c in codes if control.bucket(c) == "failed"),
                    next((c for c in codes if c in control.RETRY), "ready" if "ready" in codes else "idle"))
    except state.OwnerStateError as exc:
        return exc.code if exc.code in control.REASONS else "activation_failed"
    except BlockingIOError:
        return "busy"
    except sqlite3.Error as exc:
        return "busy" if state._sqlite_busy(exc) else "activation_failed"
    except Exception:
        return "activation_failed"


class Activation:
    """每个网关持一份。脏通知只提交规范身份，原凭据必须由域重验。"""

    def __init__(self, home):
        self.home = Path(home)
        self._wake = object()
        self._settled = None
        self._not_before = 0.0

    @property
    def idle(self):
        return self._settled is self._wake

    def notify(self, owner):
        if not control.ENABLED:
            return
        with control.ledger(self.home) as db, db:
            # 即便同一户已有重试，片内发生的新通知也要另给 rowid；提交只消费本次已见的那一条。
            db.execute("""INSERT OR REPLACE INTO queue VALUES(?,COALESCE(
                          (SELECT proofs FROM queue WHERE owner=?),'{}'))""", (_canonical(owner), owner))
        self._wake = object()

    def tick(self):
        if not control.ENABLED or self.idle or time.monotonic() < self._not_before:
            return
        token = self._wake
        with control.ledger(self.home) as db:
            if control.has_pending(db):
                self._settled = token
                return
            signature = [[d.name, d.layout_version] for d in control.domains()]
            progress = control.read(db, "progress", {})
            if progress.get("domains") != signature:
                progress = {"domains": signature}
            queued = db.execute("SELECT rowid,owner,proofs FROM queue ORDER BY rowid LIMIT 16").fetchall()
            if progress.get("done") and (not queued or (not progress.get("main_checked")
                    and not db.execute("SELECT 1 FROM queue WHERE owner=?", (_MAIN,)).fetchone())):
                self._settled = token
                return
            try:
                status = discover(current_layout()).status
            except (ValueError, OSError):
                status = "visibility_unknown"
            progress["discovery"] = status if status in control.DISCOVERY else "inventory_gap"
            if status != "ready":
                progress["reason"] = progress["discovery"]
                self._not_before = time.monotonic() + fence.STORAGE_FENCE_RECHECK_SECONDS
            else:
                self._advance(db, progress, queued)
            with db:
                control.write(db, "progress", progress)
            if progress.get("done") and not db.execute("SELECT 1 FROM queue LIMIT 1").fetchone():
                self._settled = token

    def _advance(self, db, progress, queued):
        from ..owner_wake_discovery import OwnerHomeDiscoveryPage, OwnerHomeDiscoveryTarget

        owners = self.home / "owners"
        main = owners / _MAIN
        first = not progress.get("main_checked")
        if not first:
            try:
                first = not _raised(main)
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                first = True
        retry = bool(queued) and (progress.get("done") or progress.get("retry_next"))
        if first:
            queued = db.execute("SELECT rowid,owner,proofs FROM queue WHERE owner=?", (_MAIN,)).fetchall()
            retry = False
            if not os.path.lexists(main):
                progress.update(main_checked=False, done=True, reason="main_required")
                if queued:
                    db.execute("DELETE FROM queue WHERE rowid=?", (queued[0][0],))
                return
        elif not retry:
            queued = []

        def visit(root, *, ready):
            owner = root.relative_to(owners).as_posix()
            if first and root != main:
                raise state.OwnerStateError("main_required")
            if not ready or (root != main and root.parts[-3] != "feishu"):
                return None
            _canonical(owner)
            row = db.execute("SELECT rowid,proofs FROM queue WHERE owner=?", (owner,)).fetchone()
            proofs = json.loads(row[1]) if row else {}
            if root != main and not _raised(main):
                raise state.OwnerStateError("main_required")
            code = _activate(root, proofs, deadline)
            return owner, code, proofs, row[0] if row else None

        def page(*args, **kwargs):
            items = tuple(OwnerHomeDiscoveryTarget(None, owners / _canonical(k)) for _, k, _ in queued)
            return OwnerHomeDiscoveryPage(items, None, len(items))

        deadline = time.monotonic() + 2
        after = progress.get("after")
        cursor = state.Cursor(not first, tuple(after) if after else None)
        try:
            following, results = state.advance_slice(
                owners, None, cursor=cursor, limit=1 if first else 16, ready=True, visit=visit,
                discover_page=page if retry else None)
        except state.OwnerStateError as exc:
            progress["reason"] = "main_required" if exc.code == "main_required" else "owner_page_incomplete"
            return
        progress["retry_next"] = not retry
        progress["reason"] = "ready"
        if not retry:
            progress.update(main_checked=following.main_checked, after=following.after, done=following.done)
        for item in results:
            if not item:
                continue
            owner, code, proofs, rowid = item
            if rowid is not None:
                db.execute("DELETE FROM queue WHERE owner=? AND rowid=?", (owner, rowid))
            if code in control.RETRY:
                db.execute("""INSERT INTO queue VALUES(?,?) ON CONFLICT(owner)
                              DO UPDATE SET proofs=excluded.proofs""", (owner, json.dumps(proofs)))
            if code != "ready":
                progress["reason"] = code
            control.record(db, owner, code)
            progress["visited"] = progress.get("visited", 0) + 1
        if first and (not results or results[0][1] != "ready" or not _raised(main)):
            # 不越过本地主用户。非瞬时失败只由新的脏事件唤醒。
            progress.update(main_checked=False, done=True)
            if not results or progress["reason"] == "ready":
                progress["reason"] = "main_required"
