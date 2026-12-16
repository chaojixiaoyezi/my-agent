"""停写后的全户导回清单。重入只从本次核验的安装根枚举，不用旧记录中的路径打开文件。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from dataclasses import dataclass

from ..common.strict_json import load_strict_json
from ..runtime_db import offline_generation_adoption as inventory
from ..runtime_db.storage_generation import EXPORT_TOKEN_KEY, storage_headers
from . import owner_state as state
from . import storage_control as control
from .storage_export import Grant, OwnerExport, _rows


def _require(condition):
    if not condition:
        raise state.OwnerStateError("OWNER_STATE_EXPORT_INVENTORY_UNCONFIRMED")


def _stopped_db(path, verify):
    from ..io.readonly_sqlite import _regular_file_stat

    verify()
    main = _regular_file_stat(path, require_owner=True)
    _require(main is not None and not main.st_mode & 0o022)
    control._runtime_sidefiles(path, _regular_file_stat)
    return main


def recover_stopped_wal(roots, fence, confirm_scope):
    """限定正式停服路径。只让 SQLite 恢复 WAL 视图，不拿这次读作为代际或回退授权。"""
    from ..io.readonly_sqlite import (
        _projection_directory,
        _regular_file_stat,
        readonly_sqlite_connection,
    )
    from .storage_export import ExportFence

    _require(type(fence) is ExportFence)
    confirm_scope()
    fence.check()
    completed = _completion(roots)
    if completed is not None and completed.receipt is not None:
        return  # 交接后旧版可能已写入，严格走原来的无副作用复核。
    for target in inventory._discover_targets_for_roots(roots):
        path = target.db_path
        _require(path == target.owner_home / "runtime.db" and any(path.is_relative_to(root) for root in roots))
        if not inventory._verify_db_target_files(target):
            continue
        with _projection_directory(path, read_only=True, require_private_directory=False) as (_, verify):
            before = _stopped_db(path, verify)
            wal, shm = (_regular_file_stat(path.with_name(path.name + suffix), require_owner=True)
                        for suffix in ("-wal", "-shm"))
            if wal is None and shm is None:
                continue
            if wal is not None and not wal.st_size and shm is not None and shm.st_size:
                continue  # 空 WAL 没有尾帧；保留原旁件供 freeze 严格复核。
            # 普通稳定投影在缺 SHM 时早于 connect 拒绝。仅在停服围栏内允许原生 mode=ro
            # 从 WAL 恢复索引，绝不用 immutable 绕过尾帧。复核主件、目录及全部旁件权限。
            fence.check()
            confirm_scope()
            _require(os.path.samestat(before, _stopped_db(path, verify)))
            with readonly_sqlite_connection(path, blocking=False, require_private_directory=False,
                                            stable_wal_snapshot=False) as db:
                db.execute("BEGIN")
                db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            _require(os.path.samestat(before, _stopped_db(path, verify)))
    fence.check()


def _inventory(roots, *, readonly_shm=False):
    result = {}
    for target in inventory._discover_targets_for_roots(roots):
        if not inventory._verify_db_target_files(target):
            _require(not os.path.lexists(target.owner_home / "owner_state.sqlite3"))
            continue
        with control.runtime_snapshot(target.db_path, readonly_shm=readonly_shm) as db:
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
    extra = {}
    with state._owner(root) as owner:
        ticket = state._read_ticket(owner)
        _require(ticket and ticket.published)
        with state._state(owner, ticket) as (db, _):
            rows = db.execute("SELECT domain,layout_version,rev,state,epoch FROM meta ORDER BY domain").fetchall()
            _require(rows and all(phase == "imported" and epoch == ticket.epoch
                                  for _, _, _, phase, epoch in rows))
            local = state.LOCAL_STORE_SHORT_BODY
            if any(row[0] == local.name for row in rows):
                # 域水位与工作区必须来自同一见证、同一快照。换件后不可改用新见证重签目标。
                bindings = _rows(db, local)
                _require(bindings and all(r.revision == 1 for r in bindings))
                extra["workspaces"] = [r.key for r in bindings]
    return {"key": str(target.db_path), "prior": prior, "epoch": ticket.epoch,
            "domains": [[name, version, rev] for name, version, rev, _, _ in rows], **extra}


def _grant_targets(root, domain, row):
    if domain is state.LOCAL_STORE_SHORT_BODY:
        from ..local_storage.short_body_export import workspace_key

        # 进度库只保存原授权。实际开库前，_plans 仍须逐项比对本户登记行并绑定完整行摘要。
        names = row.get("workspaces")
        _require(type(names) is list and names and all(type(n) is str and n and "\x00" not in n for n in names)
                 and names == sorted(set(names)))
        try:
            _require(all(workspace_key(root, root / n) == n for n in names))
        except ValueError as exc:
            raise state.OwnerStateError("OWNER_STATE_EXPORT_INVENTORY_UNCONFIRMED") from exc
        return tuple(names)
    _require(domain.export_live is not None)
    # 仅支持已审查的固定完整旧路径。目录通配域须先交付独立的目标授权合同。
    names = tuple(s.pattern for s in domain.sources)
    _require(all(not any(c in name for c in "*?[") for name in names))
    return names


def _specs(rows, targets):
    registered = control.domains()
    _require(all(d is state.LOCAL_STORE_SHORT_BODY or
                 (type(d) is state.Domain and d.name != state.LOCAL_STORE_SHORT_BODY.name) for d in registered))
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
            _require(domain and type(version) is int and domain.layout_version == version
                     and type(rev) is int and rev > 0)
            grants.append(Grant(domain, rev, _grant_targets(target.owner_home, domain, row)))
        _require(grants)
        specs.append(OwnerExport(target.owner_home, row["epoch"], tuple(grants)))
    return tuple(specs)


@dataclass(frozen=True)
class NoExport:
    """没有待办，不是可交给导出器的空授权。历史回执不说明交接后的正文状态。"""
    receipt: dict | None


def _receipt(db):
    row = db.execute("SELECT value FROM control WHERE key='handoff'").fetchone()
    if row is None:
        return None
    record = load_strict_json(row[0])
    _require(type(record) is dict and record.keys() == {"owners", "at", "batch"}
             and type(record["owners"]) is int and record["owners"] > 0
             and type(record["at"]) in (int, float) and record["at"] > 0
             and type(record["batch"]) is str and re.fullmatch("[0-9a-f]{64}", record["batch"]))
    return record


def _ledger_stamp(path):
    from ..io.readonly_sqlite import _regular_file_stat

    info = _regular_file_stat(path, require_owner=True)
    if info is None:
        _require(control._state_absent(path))
        return None
    _require(stat.S_IMODE(info.st_mode) == 0o600)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _completion(roots):
    """先看待办；只从本安装的主进度库读旧回执。未建库时也不能创建目录、修权限或漏掉孤立旁件。"""
    from ..io.readonly_sqlite import _projection_directory

    receipt = None
    for home in roots:
        path = control._path(home)
        with _projection_directory(path.parent, read_only=True, require_private_directory=False) as (fd, verify):
            try:
                directory = os.stat(path.parent.name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                verify()
                continue
            _require(stat.S_ISDIR(directory.st_mode))
            with _projection_directory(path, read_only=True, require_private_directory=False) as (_, check):
                before = _ledger_stamp(path)
                if before is not None:
                    with control.snapshot(home, readonly_shm=True) as db:
                        _require(db is not None)
                        if control.has_pending(db):
                            _require(home == roots[0])
                            return None  # 必须继续复核冻结批次，即使所有户已经降代。
                        if home == roots[0]:
                            receipt = _receipt(db)
                _require(_ledger_stamp(path) == before)
                check()
            verify()
    return NoExport(receipt)


def freeze(roots):
    targets = _inventory(roots, readonly_shm=True)
    if not any(raised for _, _, raised in targets.values()):
        completed = _completion(roots)
        if completed is not None:
            _require(inventory.check_update_storage(roots, readonly_shm=True) == "ready")
            return completed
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
