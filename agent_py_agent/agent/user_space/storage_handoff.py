"""停写后的全户导回清单。重入只从本次核验的安装根枚举，不用旧记录中的路径打开文件。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass

from ..common.strict_json import load_strict_json
from ..runtime_db import offline_generation_adoption as inventory
from ..runtime_db.storage_generation import EXPORT_TOKEN_KEY, storage_headers
from . import owner_state as state
from . import storage_control as control
from .storage_export import ExportFence, Grant, OwnerExport, _matches_prior, _rows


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
    """先在停服围栏内补齐单边日志；是否交接仍只由后续只读清单、代际和回执决定。"""
    from ..io.readonly_sqlite import (
        _projection_directory,
        _regular_file_stat,
        readonly_sqlite_connection,
    )

    def check():
        confirm_scope()
        fence.check()

    def recover(path):
        with _projection_directory(path, read_only=True, require_private_directory=False) as (_, verify):
            before = _stopped_db(path, verify)
            wal, shm = (_regular_file_stat(path.with_name(path.name + suffix), require_owner=True)
                        for suffix in ("-wal", "-shm"))
            if (wal is None) == (shm is None):
                return  # 冷库、成对旁件（包括空索引）均交给只读快照，不刷新索引。
            check()
            _require(os.path.samestat(before, _stopped_db(path, verify)))
            with readonly_sqlite_connection(path, blocking=False, require_private_directory=False,
                                            stable_wal_snapshot=False) as db:
                db.execute("BEGIN")
                db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            _require(os.path.samestat(before, _stopped_db(path, verify)))
            check()

    _require(type(fence) is ExportFence)
    check()
    for home in roots:
        with _checked_ledger(home) as path:
            if path is not None:
                recover(path)
    # 旧版交接后也可以写运行库。回执不证明当前旁件完整，不可据此短路。
    for target in inventory._discover_targets_for_roots(roots):
        path = target.db_path
        _require(path == target.owner_home / "runtime.db" and any(path.is_relative_to(root) for root in roots))
        if inventory._verify_db_target_files(target):
            recover(path)
    check()


def restore_memory_migration_backups(roots, check):
    """The stopped, fenced handoff materializes only archives named by current journals."""
    from ..memory_store.migration_backup_pack import restore_handoff_packs
    from .owner_resolver import canonical_owner_home_ref

    def owners(root):
        for target in inventory.discover_runtime_db_targets(root):
            try:
                canonical_owner_home_ref(root, target.owner_home)
            except ValueError:
                continue  # direct/legacy runtime DB locations are not separate owner homes
            yield target.owner_home

    restore_handoff_packs(roots, check, owners)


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


class DeltaPending(state.OwnerStateError):
    """冻结前发现尚未合并的文件差量；只允许持有本次封口的调用方重入。"""


def _watermarks(owner, ticket):
    extra = {}
    with state._state(owner, ticket) as (db, _):
        rows = db.execute("SELECT domain,layout_version,rev,state,epoch FROM meta ORDER BY domain").fetchall()
        _require(rows and all(phase in ("imported", "exported", "delta_pending") and epoch == ticket.epoch
                              for _, _, _, phase, epoch in rows))
        file_owned = [name for name, _, _, phase, _ in rows if phase == "exported"]
        if file_owned:
            _require(db.execute("SELECT current FROM export_binding").fetchall() == [(ticket.epoch,)])
            extra["file_owned"] = file_owned
        local = state.LOCAL_STORE_SHORT_BODY
        if any(row[0] == local.name for row in rows) and local.name not in file_owned:
            # 域水位与工作区必须来自同一见证、同一快照。换件后不可改用新见证重签目标。
            bindings = _rows(db, local)
            _require(bindings and all(r.revision == 1 for r in bindings))
            extra["workspaces"] = [r.key for r in bindings]
    return rows, extra


def _freeze(target, prior, *, fence=None):
    root = target.owner_home
    with state._owner(root) as owner:
        ticket = state._read_ticket(owner)
        _require(ticket and ticket.published)
        rows, extra = _watermarks(owner, ticket)
        pending = [(name, version) for name, version, _, phase, _ in rows if phase == "delta_pending"]
        if pending:
            # 普通盘点不构成重导授权。只在本次停服围栏内重走原单源、原合并规则；
            # 若遇歧义、坏件或再次变化，既不冻结旧水位，也不拿旧行覆盖文件。
            if fence is None:
                raise DeltaPending("OWNER_STATE_EXPORT_INVENTORY_UNCONFIRMED")
            _require(type(fence) is ExportFence)
            registered = {d.name: d for d in control.domains()}
            for name, version in pending:
                domain = registered.get(name)
                _require(domain and domain.whole_file_after_export and domain.layout_version == version)
                fence.check()
                state._require_reupgrade(owner, ticket)
                # 普通导入将缺源记作 absent 并保留旧行；这不是已接收晚到写入的证据。
                # 先确认原名存在，仍由 activate 自行取像、逐行合并并复核，发布前再比实盘。
                source = domain.sources[0].pattern
                _require(state._snapshots(root, domain, check_only=True).keys() == {source})
                result = state.activate(root, domain, ready=True)
                _require(result.state == "imported" and result.retained == 1)
            fence.check()
            _require(state._read_ticket(owner) == ticket)
            rows, extra = _watermarks(owner, ticket)
            _require(all(phase != "delta_pending" for _, _, _, phase, _ in rows))
        if pending or "file_owned" in extra:
            state._require_reupgrade(owner, ticket)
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
        target, prior, raised = targets[row["key"]]
        frozen = row["prior"]
        _require(_matches_prior(prior, frozen, raised=raised) and target.scope in {"primary", "owner"})
        grants = []
        file_owned = row.get("file_owned", [])
        _require(type(file_owned) is list and file_owned == sorted(set(file_owned))
                 and set(file_owned) <= {name for name, _, _ in row["domains"]})
        for name, version, rev in row["domains"]:
            domain = domains.get(name)
            _require(domain and type(version) is int and domain.layout_version == version
                     and type(rev) is int and rev > 0)
            if name in file_owned:
                _require(domain is state.LOCAL_STORE_SHORT_BODY or domain.whole_file_after_export)
                grants.append(Grant(domain, rev, (), file_owned=True))
            else:
                grants.append(Grant(domain, rev, _grant_targets(target.owner_home, domain, row)))
        _require(grants)
        # 头可在降代后合法前进，但不能用新头重签已冻结的批次。
        specs.append(OwnerExport(target.owner_home, row["epoch"], tuple(grants), prior=frozen))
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


@contextmanager
def _checked_ledger(home):
    """未建库时不创建目录、不修权限；本安装的进度库必须始终是同一私有主件。"""
    from ..io.readonly_sqlite import _projection_directory

    path = control._path(home)
    with _projection_directory(path.parent, read_only=True, require_private_directory=False) as (fd, verify):
        try:
            directory = os.stat(path.parent.name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            verify()
            yield None
            return
        _require(stat.S_ISDIR(directory.st_mode))
        with _projection_directory(path, read_only=True, require_private_directory=False) as (_, check):
            before = _ledger_stamp(path)
            yield path if before is not None else None
            _require(_ledger_stamp(path) == before)
            check()
        verify()


def _completion(roots):
    """先看待办；只从本安装的主进度库读旧回执。"""
    receipt = None
    for home in roots:
        with _checked_ledger(home) as path:
            if path is None:
                continue
            with control.snapshot(home, readonly_shm=True) as db:
                _require(db is not None)
                if control.has_pending(db):
                    _require(home == roots[0])
                    return None  # 必须继续复核冻结批次，即使所有户已经降代。
                if home == roots[0]:
                    receipt = _receipt(db)
    return NoExport(receipt)


def freeze(roots, *, fence=None):
    completed = _completion(roots)
    targets = _inventory(roots, readonly_shm=True)
    if completed is not None and not any(raised for _, _, raised in targets.values()):
        _require(inventory.check_update_storage(roots, readonly_shm=True) == "ready")
        return completed
    with control.ledger(roots[0]) as db:
        saved = control.read(db, "pending")
        if saved is not None:
            _require(saved["roots"] == list(map(str, roots)))
            return saved, _specs(saved["owners"], targets)
        rows = [_freeze(target, prior, fence=fence) for target, prior, raised in targets.values() if raised]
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
