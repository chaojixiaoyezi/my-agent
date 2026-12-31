"""停写后的全户导回清单。重入只从本次核验的安装根枚举，不用旧记录中的路径打开文件。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from itertools import chain
from pathlib import Path

from ..common import step_looks
from ..common.nofollow_fs import list_names_beneath
from ..common.packed_body import size_sql
from ..common.strict_json import load_strict_json
from ..contracts.storage_lane_budget import (
    STORAGE_EXPORT_AUXILIARY_BYTES,
    STORAGE_EXPORT_AUXILIARY_FILES,
    STORAGE_EXPORT_CAPACITY_PERCENT,
    STORAGE_EXPORT_RESERVE_BYTES,
    STORAGE_EXPORT_RESERVE_FILES,
)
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


def _recover_stopped_db(path, check, *, workspace_parent=None):
    from ..io.readonly_sqlite import (
        _projection_directory,
        _regular_file_stat,
        readonly_sqlite_connection,
    )

    private = workspace_parent is not None
    with _projection_directory(path, read_only=True, require_private_directory=private) as (fd, verify):
        if private:
            parent = os.fstat(fd)
            _require((parent.st_dev, parent.st_ino) == workspace_parent)
        before = _stopped_db(path, verify)
        wal, shm = (_regular_file_stat(path.with_name(path.name + suffix), require_owner=True)
                    for suffix in ("-wal", "-shm"))
        if (wal is None) == (shm is None):
            return  # 冷库、成对旁件（包括空索引）均交给只读快照，不刷新索引。
        check()
        _require(os.path.samestat(before, _stopped_db(path, verify)))
        with readonly_sqlite_connection(path, blocking=False, require_private_directory=private,
                                        stable_wal_snapshot=False) as db:
            db.execute("BEGIN")
            db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        _require(os.path.samestat(before, _stopped_db(path, verify)))
        check()


def _published_wal_epoch(owner, runtime_path):
    """Read the independent runtime's published witness. A state DB cannot authenticate itself."""
    _require(runtime_path == owner.path.parent / "runtime.db")
    owner.check()
    with control.runtime_snapshot(runtime_path, blocking=False, readonly_shm=True) as runtime:
        ticket = state._ticket(runtime, owner)
        _require(ticket and ticket.published and ticket.epoch.count(":") == 3)
        # _ticket binds the physical owner, runtime inode, and private state DB dev/inode.
        owner.state_file(ticket)
    owner.check()
    return ticket.epoch


def _recover_stopped_owner_wal(target, fence, confirm_scope):
    _require(type(fence) is ExportFence)
    if target.scope not in ("primary", "owner") or control._state_absent(target.owner_home / state._FILE):
        return
    with state._owner(target.owner_home) as owner:
        owner.check()
        epoch = None

        def check():
            nonlocal epoch
            confirm_scope()
            fence.check()
            observed = _published_wal_epoch(owner, target.db_path)
            if epoch is None:
                epoch = observed
            _require(observed == epoch)
            confirm_scope()
            fence.check()

        # The existing helper opens SQLite only for a single-sided pair, between two
        # checks of the same main inode. Never bind from owner_header or infer an
        # installed-but-unconfirmed replacement from its filename.
        _recover_stopped_db(owner.path, check)


def recover_stopped_wal(roots, fence, confirm_scope):
    """先在停服围栏内补齐单边日志；是否交接仍只由后续只读清单、代际和回执决定。"""
    def check():
        confirm_scope()
        fence.check()

    _require(type(fence) is ExportFence)
    check()
    for home in roots:
        with _checked_ledger(home) as path:
            if path is not None:
                _recover_stopped_db(path, check)
    # 旧版交接后也可以写运行库。回执不证明当前旁件完整，不可据此短路。
    for target in inventory._discover_targets_for_roots(roots):
        path = target.db_path
        _require(path == target.owner_home / "runtime.db" and any(path.is_relative_to(root) for root in roots))
        if inventory._verify_db_target_files(target):
            _recover_stopped_db(path, check)
            _recover_stopped_owner_wal(target, fence, confirm_scope)
    check()


def restore_memory_migration_backups(roots, check):
    """The stopped, fenced handoff materializes only archives named by current journals."""
    from ..memory_store.migration import open_migration_backup_database
    from ..memory_store.migration_backup_pack import restore_handoff_packs
    from .owner_resolver import canonical_owner_home_ref

    def owners(root):
        for target in inventory.discover_runtime_db_targets(root):
            try:
                canonical_owner_home_ref(root, target.owner_home)
            # absent: 直接或旧位置的运行库不是独立的 owner 主目录，不算一户
            except ValueError:
                continue  # direct/legacy runtime DB locations are not separate owner homes
            yield target.owner_home

    restore_handoff_packs(roots, check, owners, open_archive=open_migration_backup_database)


def _require_pack_files_supported(target):
    if target.scope in ("primary", "owner"):
        from .fr_export_state import require_supported_pack_files

        require_supported_pack_files(target.owner_home)


def _require_pack_handoff_supported(target):
    _require_pack_files_supported(target)
    if target.scope in ("primary", "owner") and not control._state_absent(target.owner_home / state._FILE):
        from .fr_export_state import require_supported_pack_catalog

        # 此处只查有没有未支持的目录，不从库内的自报身份推导任何写权限。
        with state._owner(target.owner_home) as owner:
            owner.check()
            owner.state_file()
            with control.runtime_snapshot(owner.path, blocking=False, readonly_shm=True) as db:
                require_supported_pack_catalog(db)
            owner.check()


def restore_compact_packs(roots, check):
    """兼容旧入口，只有核实没有待导回的片时才返回；不凭回调、裸路径或计数撤销任何定位。"""
    for target in inventory._discover_targets_for_roots(roots):
        check()
        _require_pack_handoff_supported(target)
        check()


def _inventory(roots, *, readonly_shm=False):
    result = {}
    for target in inventory._discover_targets_for_roots(roots):
        _require_pack_handoff_supported(target)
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
        from .fr_export import grants_for

        grants = grants_for(db, owner.key, ticket.epoch)
        if grants:  # Preserve old batch encoding when there are no new-domain rows.
            extra["fr"] = [list(g) for g in grants]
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
        fr = row.get("fr", [])
        _require(type(fr) is list and all(type(g) is list and len(g) == 3 and type(g[0]) is int
                 and type(g[1]) is str and type(g[2]) is str and re.fullmatch("[0-9a-f]{64}", g[2]) for g in fr))
        specs.append(OwnerExport(target.owner_home, row["epoch"], tuple(grants), prior=frozen,
                                 file_domains=tuple(tuple(g) for g in fr)))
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


def export_file_domains(specs, fence, capacity, summary):
    from .fr_export import export_domains
    from .storage_export import prepare_legacy_before_fr_readback

    _require(type(fence) is ExportFence)
    fence.check()
    export_domains(specs, fence, summary, capacity=capacity,
                   before_readback=lambda: prepare_legacy_before_fr_readback(specs, fence))


def handoff(roots, saved, fence):
    targets = _inventory(roots)
    _require(not any(raised for _, _, raised in targets.values()))
    specs = _specs(saved["owners"], targets)
    from .fr_export import require_verified

    require_verified(specs, fence)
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


@dataclass
class _Capacity:
    device: int
    root: Path
    block: int
    available_bytes: int
    available_files: int
    output_bytes: int = 0
    output_files: int = 0
    rebind_peak: int = 0

    def allocated(self, size):
        return ((size + self.block - 1) // self.block) * self.block

    def add_file(self, size):
        self.output_bytes += self.allocated(size)
        self.output_files += 1

    @property
    def required_bytes(self):
        total = self.output_bytes + self.rebind_peak + self.allocated(STORAGE_EXPORT_AUXILIARY_BYTES)
        return (total * STORAGE_EXPORT_CAPACITY_PERCENT + 99) // 100 + STORAGE_EXPORT_RESERVE_BYTES

    @property
    def required_files(self):
        total = self.output_files + STORAGE_EXPORT_AUXILIARY_FILES
        return (total * STORAGE_EXPORT_CAPACITY_PERCENT + 99) // 100 + STORAGE_EXPORT_RESERVE_FILES

    @property
    def enough(self):
        return self.required_bytes <= self.available_bytes and self.required_files <= self.available_files


def _capacity_device(root):
    return root.stat(follow_symlinks=False).st_dev


def _capacity_statvfs(root):
    return os.statvfs(root)


class CapacityProbeError(RuntimeError):
    """容量或挂载点不可核实，不能作为可延期的工作区读取错误。"""


def _transient_capacity_read(exc):
    """Only native contention and the read layer's precise WAL-coverage signal; never error text."""
    from ..io.readonly_sqlite import ProjectionReadUnavailableError, wal_coverage_unavailable

    if wal_coverage_unavailable(exc):
        return True
    if type(exc) is ProjectionReadUnavailableError:
        cause = exc.__cause__
        return (exc.reason == "sqlite_read_busy" and exc.retryable is True and exc.operation in ("open", "query")
                # absent: sqlite_cleanup_error 只在清理也失败时挂上（sqlite_recovery.py:72 等）；没有就是清理没失败
                and getattr(exc, "sqlite_cleanup_error", None) is None and isinstance(cause, sqlite3.Error)
                # absent: Python 里构造的 sqlite3 异常没有 sqlite_errorcode（12-18 本机 3.14t 实测），只有 C 层抛出的才有
                and type(exc.sqlite_errorcode) is int and exc.sqlite_errorcode == getattr(cause, "sqlite_errorcode", None)
                and state._sqlite_busy(cause))
    return isinstance(exc, sqlite3.Error) and state._sqlite_busy(exc)


@dataclass
class ExportCapacity:
    """本次命令的内存估算；已读的按盘计入，待读的仅留原工作区见证。"""
    disks: dict[int, _Capacity] = field(default_factory=dict)
    deferred: list[tuple[Path, state.Row, str]] = field(default_factory=list)
    fr_plans: dict = field(default_factory=dict)
    deferred_owners: int = 0
    _samples: dict[int, _Capacity] = field(default_factory=dict, repr=False, compare=False)

    @contextmanager
    def owner_estimate(self):
        """Merge only a complete owner's observation. Reuse per-device probes, not another owner's charges."""
        part = ExportCapacity(_samples=self.disks)
        yield part
        for dev, delta in part.disks.items():
            disk = self.disks.get(dev)
            if disk is None:
                self.disks[dev] = delta
            else:
                disk.output_bytes += delta.output_bytes
                disk.output_files += delta.output_files
                disk.rebind_peak = max(disk.rebind_peak, delta.rebind_peak)
        self.deferred.extend(part.deferred)
        self.fr_plans.update(part.fr_plans)

    def disk_for(self, root, *, refresh=None):
        from ..io.readonly_sqlite import _projection_directory

        try:
            with _projection_directory(root / "runtime.db", read_only=True, require_private_directory=False) as (_, verify):
                dev = _capacity_device(root)
                disk = self.disks.get(dev)
                if refresh is not None:
                    _require(disk is refresh)  # 旧计数不可转记到另一个挂载点。
                if disk is None and (sample := self._samples.get(dev)) is not None:
                    self.disks[dev] = disk = replace(sample, output_bytes=0, output_files=0, rebind_peak=0)
                if disk is None or refresh is not None:
                    vfs = _capacity_statvfs(root)
                    _require(vfs.f_bsize > 0 and vfs.f_frsize > 0
                             and 0 <= vfs.f_bavail < (1 << 64) - 1 and 0 <= vfs.f_favail < (1 << 64) - 1)
                    available = vfs.f_bavail * vfs.f_frsize
                    if disk is None:
                        self.disks[dev] = disk = _Capacity(dev, root, vfs.f_bsize, available, vfs.f_favail)
                    else:
                        _require(disk.block == vfs.f_bsize)
                        disk.available_bytes, disk.available_files = available, vfs.f_favail
                verify()
            return disk
        except Exception as exc:
            raise CapacityProbeError from exc

    def count_run(self, root, relative, files, identity):
        from .home_indexes import task_ref_lookup_scope
        from .run_workspace import task_card_output

        # 原包自带卡，或已经恢复到散件的运行，各自只在原来的入口计一次。
        work = root / relative / "work"
        if ("work/task.yaml" not in files and step_looks.entry(work / "run_workspace.json") is None
                and step_looks.entry(work / "task.yaml") is None):
            scope = step_looks.once((task_ref_lookup_scope, root), lambda: task_ref_lookup_scope(root))
            if data := task_card_output(scope, work, identity):
                folder = work if step_looks.entry(work) else work.parent
                self.disk_for(folder if step_looks.entry(folder) else folder.parent).add_file(len(data))

    def count_workspace(self, root, workspace, epoch, *, defer):
        from ..io.projection_read_error import ProjectionReadUnavailableError
        from ..local_storage.short_body_export import workspace_capacity

        if not defer:
            return workspace_capacity(root, workspace, epoch, self.disk_for)
        # 校验末页或退出只读事务也可能失败：只在整份快照成功后合入该工作区的各挂载点。
        partial = {}

        def disk_for(directory):
            disk = self.disk_for(directory)
            if disk.device not in partial:
                partial[disk.device] = replace(disk, output_bytes=0, output_files=0)
            return partial[disk.device]

        try:
            workspace_capacity(root, workspace, epoch, disk_for)
        except (ProjectionReadUnavailableError, sqlite3.Error):
            # 输出目录的 I/O 错误并非数据库快照错误，仍须停前拒绝。
            self.deferred.append((root, workspace, epoch))
            return
        for dev, delta in partial.items():
            self.disks[dev].output_bytes += delta.output_bytes
            self.disks[dev].output_files += delta.output_files

    def finish_stopped(self, fence, confirm_scope):
        from ..local_storage.short_body_export import workspace_capacity, workspace_key

        def check():
            confirm_scope()
            fence.check()

        _require(type(fence) is ExportFence and not self.deferred_owners)
        check()
        # 不在停前账本上续加，复核中断也不会留下半个工作区的计数。
        complete = ExportCapacity(disks={dev: replace(d) for dev, d in self.disks.items()})
        known = tuple(complete.disks.values())
        for root, workspace, epoch in self.deferred:
            path = root / workspace.key
            _require(workspace_key(root, path) == workspace.key and workspace.revision == 1)
            dev, ino, _ = json.loads(workspace.value)
            _recover_stopped_db(path, check, workspace_parent=(dev, ino))
            workspace_capacity(root, workspace, epoch, complete.disk_for)
        for disk in known:
            complete.disk_for(disk.root, refresh=disk)
        check()
        return complete


def _capacity_core(root, db, domain, phase, rows, disk_for):
    from ..io.readonly_sqlite import _projection_directory, _regular_file_stat

    names = set(_grant_targets(root, domain, {}))
    delta = phase == "delta_pending"
    for name, in db.execute("SELECT source FROM domain_sources WHERE domain=? AND phase IN ('absent','retired')",
                            (domain.name,)):
        _require(name in names)
        try:
            with _projection_directory(root / name, read_only=True, require_private_directory=False) as (_, verify):
                delta |= _regular_file_stat(root / name, require_owner=True) is not None
                verify()
        # absent: 这一域的投影目录不存在：没有增量
        except FileNotFoundError:
            continue
    if delta:
        # 真合并必须在停写围栏内。正式编码对整个域有硬字节上限；逐文件分块另留最多一块。
        reserved = set()
        for name in sorted(names):
            disk = disk_for((root / name).parent)
            disk.add_file(1 if disk.device in reserved else state._OWNER_STATE_MAX_BYTES)
            reserved.add(disk.device)
        return
    for name, payload in chain(domain.exporter(rows), domain.export_live(rows)):
        _require(name in names and isinstance(payload, bytes))
        names.remove(name)
        disk_for((root / name).parent).add_file(len(payload))
    _require(not names)


def _owner_capacity(root, plan, domains, *, raised, defer):
    from ..local_storage.short_body_export import workspace_key

    disk_for = plan.disk_for
    disk = disk_for(root)

    with state._owner(root) as owner:
        owner.check()
        with control.runtime_snapshot(owner.path, blocking=False, readonly_shm=True) as db:
            (epoch,), = db.execute("SELECT epoch FROM owner_header WHERE id=1")
            _require(isinstance(epoch, str) and re.fullmatch(owner.key + r":[0-9a-f]{32}:[0-9]+:[0-9]+", epoch))
            ticket = state._Ticket(epoch, True)
            owner.state_file(ticket)
            from .fr_export import count_capacity

            count_capacity(db, owner, ticket, plan, raised=raised)
            entries = db.execute("SELECT domain,layout_version,state,epoch FROM meta").fetchall()
            _require(entries)
            # 换库是串行的；同盘只付单户最大整库副本，不按旧主文件长度漏算 WAL 已提交的页。
            size = db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0]
            _require(size > 0)
            if raised:
                disk.rebind_peak = max(disk.rebind_peak, disk.allocated(size))
            for name, version, phase, token in entries:
                domain = domains.get(name)
                _require(domain and version == domain.layout_version and token == epoch
                         and phase in ("imported", "delta_pending", "exporting", "exported"))
                if domain is state.LOCAL_STORE_SHORT_BODY:
                    rows = _rows(db, domain)
                    _require(rows)
                    for workspace in rows:
                        if raised and phase != "exported":
                            plan.count_workspace(root, workspace, epoch, defer=defer)
                        else:
                            # 已交回的正文不重开。若上次停在降代之后，原工作区仍可能要签收清理。
                            path = root / workspace.key
                            _require(workspace_key(root, path) == workspace.key and workspace.revision == 1)
                            disk_for(path.parent)
                elif raised and phase != "exported":
                    _capacity_core(root, db, domain, phase, _rows(db, domain), disk_for)
            owner.state_file(ticket)
        owner.check()


def _capacity_target(target):
    _require_pack_files_supported(target)
    if not inventory._verify_db_target_files(target):
        _require(control._state_absent(target.owner_home / state._FILE))
        return False
    with control.runtime_snapshot(target.db_path, blocking=False, readonly_shm=True) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='metadata'").fetchone():
            _require(control._state_absent(target.owner_home / state._FILE))
            return False
        return storage_headers(db)[1]


def _has_fr(target):
    from .fr_export_state import has_rows

    _require_pack_files_supported(target)
    path = target.owner_home / state._FILE
    if target.scope not in ("primary", "owner") or control._state_absent(path):
        return False
    with state._owner(target.owner_home) as owner:
        owner.state_file()
        with control.runtime_snapshot(path, readonly_shm=True) as db:
            return has_rows(db)


# LLM: 展示副本按天合着放、小文件收在库里，退回时都要逐份写回原处，常比任务卡多得多；漏算就会停了服务才发现盘装不下。
#   数的就是导出时要写的那一批：展示页走导出函数本身，小文件按库里的行，各加上它们要新建的文件夹。
# 函数用途: 把一个人（主用户连同网关）要写回的散件记到他所在的盘上。
def _count_loose(target, disk_for):
    from ..conversation.display_archive import export_display_days
    from ..io.readonly_sqlite import readonly_sqlite_connection
    from .kept_files import db_path_for_root

    home = target.owner_home.resolve(strict=False)
    export_display_days(home, None, disk_for=disk_for)
    places = [(home, "user")]
    if target.scope == "primary":
        places.append((home / "workspace" / "runtime" / "services" / "gateway", "gateway"))
    for root, scope in places:
        source = db_path_for_root(root, scope)
        if not source.exists():
            continue
        disk, folders = None, set()
        with readonly_sqlite_connection(source, blocking=False, require_private_directory=False,
                                        stable_wal_snapshot=True, readonly_shm=True) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_files'").fetchone() is None:
                continue
            for family, key, size in db.execute(f"SELECT family,key,{size_sql('body')} FROM kept_files"):
                if disk is None:
                    disk = disk_for(root)  # 一份都不用写的人不算进任何盘，提示才会说没有待写回文件
                disk.add_file(size)
                folders.add((family, key.rpartition("/")[0]))
        for _ in folders:
            disk.add_file(1)


def any_file_domains(roots):
    # Discovery is explicit rollback work, not a startup/tick scan. A domain may first
    # publish between the running estimate and stopped discovery; do not reuse a negative hint.
    return any(_has_fr(t) or (t.scope in ("primary", "owner") and list_names_beneath(t.owner_home, ("runs",), limit=1))
               for t in inventory._discover_targets_for_roots(roots))


def export_capacity_plan(roots, *, pending=None, defer=True, pre_stop=True):
    """显式停服前的瞬时容量估算；只从核实的安装根枚举，绝不把估算当作冻结授权。"""
    plan = ExportCapacity()

    registered = control.domains()
    domains = {d.name: d for d in registered}
    _require(len(domains) == len(registered))
    for target in inventory._discover_targets_for_roots(roots):
        try:
            raised = _capacity_target(target)
            if target.scope in ("primary", "owner"):
                for entry in control.ENABLED:
                    for project in entry.handoff:
                        project(target.owner_home.resolve(strict=False), None, disk_for=plan.disk_for)
            with plan.owner_estimate() if pre_stop else nullcontext(plan) as part:
                if target.scope in ("primary", "owner"):
                    _count_loose(target, part.disk_for)
                if raised or (pending is not False and target.scope in ("primary", "owner")
                              and not control._state_absent(target.owner_home / state._FILE)) or _has_fr(target):
                    _require(target.scope in ("primary", "owner"))
                    _owner_capacity(target.owner_home, part, domains, raised=raised, defer=defer)
        except (OSError, sqlite3.Error) as exc:
            if not pre_stop or not _transient_capacity_read(exc):
                raise
            # A transient runtime read cannot hide an already detectable orphan or wrong owner file.
            if not control._state_absent(target.owner_home / state._FILE):
                _require(target.scope in ("primary", "owner"))
                with state._owner(target.owner_home) as owner:
                    owner.check()
                    _require(owner.state_file() is not None)
            # Never infer "not activated", generation, or domain absence from an unreadable runtime.
            # No half-counts survive. Other owners may still prove a real space/inode shortage.
            plan.deferred_owners += 1
    if plan.disks or pending is not False:
        for root in roots:
            directory = control._path(root).parent
            try:
                info = directory.lstat()
            except FileNotFoundError:
                plan.disk_for(root)  # 尚未建 system 时，进度目录及其库将出生在数据根所在盘。
            else:
                _require(stat.S_ISDIR(info.st_mode))
                plan.disk_for(directory)  # system 可独立挂载，不能借任何用户目录的余量。
                _require(os.path.samestat(info, directory.lstat()))
    return plan


def stopped_capacity_plan(roots, estimate, *, pending):
    """Read only. An incomplete running count cannot authorize freezing, export or handoff."""
    if estimate.deferred_owners or any_file_domains(roots):
        # Detect FR born since the running check too. Stopped source reads never defer an owner.
        return export_capacity_plan(roots, pending=pending, pre_stop=False)
    return estimate


def export_capacity(roots, *, pending=None):
    """完整只读估算：保持原来的元组和遇不可读即报错，不让调用方把部分清单当成总量。"""
    return tuple(export_capacity_plan(roots, pending=pending, defer=False, pre_stop=False).disks.values())
