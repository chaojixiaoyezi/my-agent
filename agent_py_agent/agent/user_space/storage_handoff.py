"""停写后的全户导回清单。重入只从本次核验的安装根枚举，不用旧记录中的路径打开文件。"""
from __future__ import annotations

import hashlib
import json
import os
import time

from ..runtime_db import offline_generation_adoption as inventory
from ..runtime_db.storage_generation import EXPORT_TOKEN_KEY, storage_headers
from . import owner_state as state
from . import storage_control as control
from .storage_export import Grant, OwnerExport


def _require(condition):
    if not condition:
        raise state.OwnerStateError("OWNER_STATE_EXPORT_INVENTORY_UNCONFIRMED")


def _inventory(roots):
    result = {}
    for target in inventory._discover_targets_for_roots(roots):
        if not inventory._verify_db_target_files(target):
            _require(not os.path.lexists(target.owner_home / "owner_state.sqlite3"))
            continue
        with control.runtime_snapshot(target.db_path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='metadata'").fetchone() is None:
                # 从未建表的库（线上 local/main 有 0 字节的 data/runtime.db）没有代际头，不可能已升代或持有导出票；
                # 但同目录若已有 owner_state，说明见证丢失，不能当作未升代跳过。
                _require(not os.path.lexists(target.owner_home / "owner_state.sqlite3"))
                result[str(target.db_path)] = target, None, False
                continue
            prior, raised = storage_headers(db)
            token = db.execute("SELECT 1 FROM metadata WHERE key=?", (EXPORT_TOKEN_KEY,)).fetchone()
            _require(raised or not token)
        result[str(target.db_path)] = target, prior, raised
    return result


def _freeze(target, prior):
    root = target.owner_home
    with state._owner(root) as owner:
        ticket = state._read_ticket(owner)
        _require(ticket and ticket.published)
        with state._state(owner, ticket) as (db, _):
            rows = db.execute("SELECT domain,layout_version,rev,state,epoch FROM meta ORDER BY domain").fetchall()
            _require(rows and all(phase == "imported" and epoch == ticket.epoch
                                  for _, _, _, phase, epoch in rows))
    return {"key": str(target.db_path), "prior": prior, "epoch": ticket.epoch,
            "domains": [[name, version, rev] for name, version, rev, _, _ in rows]}


def _specs(rows, targets):
    registered = control.domains()
    domains = {domain.name: domain for domain in registered}
    _require(len(domains) == len(registered))
    keys = {row["key"] for row in rows}
    _require(rows and len(rows) == len(keys) and keys <= targets.keys())
    _require(all(not raised or key in keys for key, (_, _, raised) in targets.items()))
    specs = []
    for row in rows:
        target, prior, _ = targets[row["key"]]
        _require(prior == row["prior"] and target.scope in {"primary", "owner"})
        grants = []
        for name, version, rev in row["domains"]:
            domain = domains.get(name)
            _require(domain and domain.layout_version == version and type(rev) is int and rev > 0
                     and domain.export_live is not None)
            # 仅支持已审查的固定完整旧路径。目录通配域须先交付独立的目标授权合同。
            names = tuple(s.pattern for s in domain.sources)
            _require(all(not any(c in name for c in "*?[") for name in names))
            grants.append(Grant(domain, rev, names))
        _require(grants)
        specs.append(OwnerExport(target.owner_home, row["epoch"], tuple(grants)))
    return tuple(specs)


def freeze(roots):
    targets = _inventory(roots)
    with control.ledger(roots[0]) as db:
        saved = control.read(db, "pending")
        if saved is not None:
            _require(saved["roots"] == list(map(str, roots)))
            return saved, _specs(saved["owners"], targets)
        rows = [_freeze(target, prior) for target, prior, raised in targets.values() if raised]
        specs = _specs(rows, targets)
        saved = {"roots": list(map(str, roots)), "owners": rows}
        with db:
            db.execute("INSERT INTO control VALUES('pending',?)", (json.dumps(saved),))
    return saved, specs


def handoff(roots, saved, fence):
    targets = _inventory(roots)
    _require(not any(raised for _, _, raised in targets.values()))
    _specs(saved["owners"], targets)
    _require(inventory.check_update_storage(roots) == "ready")
    fence.check()
    # 第三代已全部撤销，新的网关必须从 local/main 重扫；最后才消费恢复清单。
    for home in reversed(roots):
        if not home.is_dir():
            continue
        with control.ledger(home) as db, db:
            if home == roots[0]:
                _require(control.read(db, "pending") == saved)
                control.write(db, "handoff", {
                    "owners": len(saved["owners"]), "at": time.time(),
                    "batch": hashlib.sha256(json.dumps(saved, sort_keys=True).encode()).hexdigest(),
                })
                db.execute("DELETE FROM control WHERE key='pending'")
            db.execute("DELETE FROM results")
            db.execute("DELETE FROM totals")
            db.execute("DELETE FROM queue")
            control.write(db, "progress", {"reason": "handed_off", "discovery": "ready"})
