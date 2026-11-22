"""按规范文件版本分页核验退役前的调度和业务义务。"""
from __future__ import annotations

import json
import os
import stat
from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock

from ..common import nofollow_fs
from ..scheduler.alert_topic_anchor_migration import _MigrationLimits, _Reader, _SliceEnd
from ..scheduler.repository import (
    _ACTIVE_RUN_STATUSES,
    SchedulerStateError,
    parse_scheduler_job,
    scheduler_job_thread_ids,
    validate_scheduler_store,
)
from .background_team_lifecycle import bound_subscription_controller
from .business_receipt_rows import ReceiptRows
from .business_spaces import BusinessSpaceService
from .managed_subscriptions import ManagedSubscriptionService, has_open_obligation

_PAGE_BYTES = 256 * 1024
_PAGE_RECORDS = 32
_HOST_SOURCE_LIMIT = 3
_SCANS_LOCK = Lock()


def _signature(info):
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size


def _stamp(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("idle_policy_source_type_unknown")
    return _signature(info)


@dataclass
class _Scan:
    stamp: tuple
    cursor: int = 0
    phase: str = "root"
    section: str = ""
    budget: int = _PAGE_BYTES
    header: dict = field(default_factory=dict)
    rows: dict = field(default_factory=dict)
    check: Iterator | None = None
    blocking: dict = field(default_factory=dict)
    aliases: dict = field(default_factory=dict)
    complete: bool = False
    error: str = ""
    gate: Lock = field(default_factory=Lock)


class IdlePolicyEvidenceCache:
    """一个 owner 维护周期持有三份当前源的续点。"""

    def __init__(self):
        self.scans = OrderedDict()
        self.lock = Lock()

    def scan_for(self, key, stamp):
        with self.lock:
            scan = self.scans.get(key)
            if scan is None or scan.stamp != stamp:
                scan = self.scans[key] = _Scan(stamp)
            self.scans.move_to_end(key)
            while len(self.scans) > _HOST_SOURCE_LIMIT:
                self.scans.popitem(last=False)
            return scan

    def discard(self, key, scan):
        with self.lock:
            if self.scans.get(key) is scan:
                del self.scans[key]


def _host_cache(host):
    with _SCANS_LOCK:
        cache = getattr(host, "idle_policy_evidence_cache", None)
        if cache is None:
            cache = host.idle_policy_evidence_cache = IdlePolicyEvidenceCache()
        return cache


def _consume_page(fd, scan, sections):
    """仅在完整 JSON 项边界保存游标；分隔符和文件尾也必须通过语法核验。"""
    reader = _Reader(fd, scan.cursor, scan.budget)
    initial_cursor = scan.cursor
    try:
        for _ in range(_PAGE_RECORDS):
            reader.whitespace()
            scan.cursor = reader.offset
            phase = scan.phase
            if phase == "root":
                reader.expect("{")
                scan.phase = "first_field"
            elif phase in {"first_field", "next_field"}:
                if phase == "first_field" and reader.peek() == "}":
                    reader.expect("}")
                    scan.phase = "tail"
                    continue
                field_name = reader.value()
                if type(field_name) is not str or field_name in scan.header or field_name in scan.rows:
                    raise ValueError("idle_policy_duplicate_or_invalid_field")
                reader.expect(":")
                if field_name in sections:
                    reader.expect("{")
                    scan.rows[field_name] = {}
                    scan.section = field_name
                    scan.phase = "first_row"
                else:
                    scan.header[field_name] = reader.value()
                    scan.phase = "field_separator"
            elif phase in {"first_row", "next_row"}:
                if phase == "first_row" and reader.peek() == "}":
                    reader.expect("}")
                    scan.phase = "field_separator"
                    continue
                key = reader.value()
                collection = scan.rows[scan.section]
                if type(key) is not str or key in collection:
                    raise ValueError("idle_policy_duplicate_or_invalid_row")
                reader.expect(":")
                collection[key] = reader.value()
                scan.phase = "row_separator"
            elif phase == "tail":
                if reader.peek():
                    raise ValueError("idle_policy_trailing_content")
                scan.phase = "validate"
                return
            else:
                token = reader.peek()
                if token not in {",", "}"}:
                    raise ValueError("idle_policy_invalid_separator")
                reader.expect(token)
                if phase == "field_separator":
                    scan.phase = "next_field" if token == "," else "tail"
                else:
                    scan.phase = "next_row" if token == "," else "field_separator"
            scan.cursor = reader.offset
    except _SliceEnd:
        if scan.cursor == initial_cursor:
            if scan.budget >= _MigrationLimits.MAX_MIGRATION_BYTES:
                raise ValueError("idle_policy_record_exceeds_read_bound") from None
            scan.budget = min(scan.budget * 2, _MigrationLimits.MAX_MIGRATION_BYTES)
        else:
            scan.budget = _PAGE_BYTES


def _source_page(root, path, scan, sections):
    parts = path.relative_to(root).parts
    before = nofollow_fs.inspect_file_snapshot_beneath(root, parts)
    if before is None or _signature(before.stat) != scan.stamp:
        raise ValueError("idle_policy_source_changed")
    opened_parents = []
    if nofollow_fs._supports_dir_fd():
        fd = nofollow_fs.open_readonly_file_beneath(root, parts, directory_observations=opened_parents)
    else:
        target = nofollow_fs._portable_path(root, parts, create=False)
        fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    try:
        opened = os.fstat(fd)
        if (opened_parents and tuple(opened_parents) != before.parents
                or not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or not nofollow_fs._snapshot_stat_fields_match(before.stat, opened, cross_windows=os.name == "nt")
                or before.changed_ns != nofollow_fs.file_descriptor_change_ns(fd, opened)):
            raise ValueError("idle_policy_source_changed")
        _consume_page(fd, scan, sections)
        after = nofollow_fs.inspect_file_snapshot_beneath(root, parts)
        observed = os.fstat(fd)
        if (after is None or after.parents != before.parents or after.changed_ns != before.changed_ns
                or not nofollow_fs._snapshot_stat_fields_match(before.stat, after.stat)
                or not nofollow_fs._snapshot_stat_fields_match(opened, observed)
                or before.changed_ns != nofollow_fs.file_descriptor_change_ns(fd, observed)):
            raise ValueError("idle_policy_source_changed")
    finally:
        os.close(fd)


def _scheduler_rows(scan, owner):
    state = validate_scheduler_store({**scan.header, **scan.rows}, None, owner)
    by_job = {}
    for key, raw in state["jobs"].items():
        job, error = parse_scheduler_job(raw, owner)
        if error or job["job_id"] != key:
            raise ValueError("idle_scheduler_job_unknown")
        targets = by_job[key] = scheduler_job_thread_ids(job)
        if has_open_obligation({**job, "state": job["status"]}):
            for target in targets:
                scan.blocking[target] = "idle_scheduler_job_outstanding"
        yield
    for run in state["runs"].values():
        if (type(run) is not dict or run.get("owner") != owner
                or run.get("status") not in _ACTIVE_RUN_STATUSES
                or not isinstance(run.get("job_id"), str)
                or run["job_id"] not in by_job):
            raise ValueError("idle_scheduler_run_unknown")
        explicit = (run.get(key) for key in ("thread_id", "source_thread_id", "origin_thread_id"))
        for target in (*by_job[run["job_id"]], *(value for value in explicit if type(value) is str and value)):
            scan.blocking[target] = "idle_scheduler_run_outstanding"
        yield


def _catalog_rows(scan, catalog):
    # 用原校验器验证同一份规范目录。借用真实引用子集避免每行重扫全集。
    required = ("spaces", "assets", "bindings", "receipts")
    if any(name not in scan.rows for name in required):
        raise ValueError("idle_business_catalog_unknown")
    base = {**scan.header, **dict.fromkeys(required, {})}
    catalog._validate_catalog(base)
    spaces = scan.rows["spaces"]
    for key, space in spaces.items():
        catalog._validate_catalog({**base, "spaces": {key: space}})
        yield
    for collection in ("bindings", "assets", "receipts"):
        for key, row in scan.rows[collection].items():
            if type(row) is not dict:
                raise ValueError("idle_business_catalog_unknown")
            if collection == "bindings":
                refs = row.get("space_ids")
                if type(refs) is not list or any(type(ref) is not str for ref in refs):
                    raise ValueError("idle_business_catalog_unknown")
            elif collection == "assets":
                refs = [row.get("space_id")]
                if type(refs[0]) is not str:
                    raise ValueError("idle_business_catalog_unknown")
            else:
                refs = ()
            catalog._validate_catalog({**base, "spaces": {ref: spaces[ref] for ref in refs if ref in spaces},
                                       collection: {key: row}})
            yield
    state = {"bindings": scan.rows["bindings"]}
    service = ManagedSubscriptionService(catalog)
    for key, row in scan.rows.get("subscriptions", {}).items():
        service._rows({"subscriptions": {key: row}})
        if has_open_obligation(row):
            target = (bound_subscription_controller(state, row, catalog.owner_id)
                      or row.get("agent_id") or row.get("target_agent_id") or row.get("thread_id"))
            if type(target) is not str or not target:
                raise ValueError("idle_subscription_obligation_or_unknown")
            reason = "idle_subscription_obligation_or_unknown"
            scan.blocking[target] = reason
            binding = state["bindings"].get(row.get("source_ref"), {})
            if binding.get("controller_thread_id") != target:
                scan.aliases[target] = reason
        yield


def _monitor_rows(scan, monitor):
    if not {"records", "receipts"} <= scan.rows.keys():
        raise ValueError("idle_monitor_catalog_unknown")
    monitor._validate_state({**scan.header, "records": {}, "receipts": {}}, "monitor_rules")
    for key, row in scan.rows["receipts"].items():
        monitor._validate_state({**scan.header, "records": {}, "receipts": {key: row}}, "monitor_rules")
        yield
    for key, row in scan.rows["records"].items():
        if not key or type(row) is not dict:
            raise ValueError("idle_monitor_catalog_unknown")
        if "_scheduler_pending" in row:
            pending = row["_scheduler_pending"]
            if type(pending) is not dict or not isinstance(target := pending.get("agent_id"), str) or not target:
                raise ValueError("idle_monitor_policy_publication_pending")
            scan.blocking[target] = "idle_monitor_policy_publication_pending"
        yield


def _proof(cache, root, path, stamp, owner_id, target, sections, validate, *, aliases=()):
    if stamp is None:
        return
    key = path, owner_id
    scan = cache.scan_for(key, stamp)
    if not scan.gate.acquire(blocking=False):
        raise ValueError("idle_policy_scan_pending")
    try:
        if scan.error:
            raise ValueError(scan.error)
        if not scan.complete:
            try:
                if scan.phase != "validate":
                    _source_page(root, path, scan, sections)
                if scan.phase == "validate":
                    if scan.check is None:
                        scan.check = validate(scan)
                    for _ in range(_PAGE_RECORDS):
                        if next(scan.check, False) is False:
                            scan.complete = True
                            scan.check = None
                            scan.rows.clear()
                            scan.header.clear()
                            break
            except OSError as error:
                cache.discard(key, scan)
                raise ValueError("idle_policy_source_unavailable") from error
            except (KeyError, ValueError, TypeError, SchedulerStateError) as error:
                reason = str(error)
                scan.error = reason if reason.startswith("idle_") else "idle_policy_source_unknown"
                scan.rows.clear()
                scan.header.clear()
                scan.check = None
                raise ValueError(scan.error) from error
        if not scan.complete:
            raise ValueError("idle_policy_scan_pending")
        if reason := scan.blocking.get(target) or next((scan.aliases[name] for name in aliases if name in scan.aliases), None):
            raise ValueError(reason)
    finally:
        scan.gate.release()


def _quiet_journal(root, journal, stamp, reason):
    if stamp is not None:
        if stamp[-1] > _PAGE_BYTES:
            raise ValueError(reason)
        raw = nofollow_fs.read_bytes_beneath(root, journal.relative_to(root).parts, max_bytes=_PAGE_BYTES)
        if raw is None or json.loads(raw) != {}:
            raise ValueError(reason)


def idle_policy_evidence(host, thread):
    """在身份锁外推进固定来源一页；只返回已完整核验的当前版本。"""
    from ..assets.workspace_assets import _BATCH_FILE
    from ..business_spaces.v13_store import V13Store

    home = host.home_paths
    owner_id = thread.owner_id
    home_root = Path(home.owner_home_dir)
    if home.owner_id != owner_id:
        raise ValueError("idle_policy_owner_unknown")
    scheduler = Path(home.owner_scheduler_dir) / "store.json"
    repository = getattr(host, "scheduler_repository", None)
    if repository is not None and Path(repository.store_path) != scheduler:
        raise ValueError("idle_scheduler_scope_unknown")
    owner = {"provider": home.owner_provider, "kind": home.owner_kind, "id": owner_id}
    asset_batch = home_root / _BATCH_FILE
    catalog = getattr(host, "business_spaces_catalog", None)
    if catalog is None:
        catalog = BusinessSpaceService(home_root, owner_id=owner_id, enabled=True)
    if catalog.owner_id != owner_id or Path(catalog.owner_root) != home_root:
        raise ValueError("idle_business_catalog_scope_unknown")
    catalog_path = Path(catalog.state_path)
    receipt_rows = ReceiptRows(catalog)
    catalog_journal = home_root.joinpath(*receipt_rows.journal)
    monitor = V13Store(home_root, owner_id=owner_id)
    monitor_path = home_root.joinpath(*monitor._collection("monitor_rules"))
    monitor_journal = monitor_path.parent / ".transaction.json"
    paths = scheduler, asset_batch, catalog_path, catalog_journal, monitor_path, monitor_journal
    observed = {path: _stamp(path) for path in paths}
    # 缺失正文时只核固定历史标记，并把缺失也纳入结果版本验证。
    if observed[catalog_path] is None:
        for name in ("receipts", ".receipt-migration.json"):
            observed[catalog_path.parent / name] = _stamp(catalog_path.parent / name)
            if observed[catalog_path.parent / name] is not None:
                raise ValueError("idle_business_catalog_unknown")
    if observed[monitor_path] is None:
        for marker in (home_root.joinpath(*monitor._rows("monitor_rules").base),
                       monitor_path.parent / ".migrate-monitor_rules.json"):
            observed[marker] = _stamp(marker)
            if observed[marker] is not None:
                raise ValueError("idle_monitor_catalog_unknown")
    stamps = tuple(observed.items())
    if observed[asset_batch] is not None:
        raise ValueError("idle_scheduler_publication_pending")
    catalog_version = catalog.reference_source_identity()
    _quiet_journal(home_root, catalog_journal, observed[catalog_journal], "idle_business_catalog_publication_pending")
    _quiet_journal(home_root, monitor_journal, observed[monitor_journal], "idle_monitor_policy_publication_pending")
    cache = _host_cache(host)
    _proof(cache, home_root, scheduler, observed[scheduler], owner_id, thread.thread_id, {"jobs", "runs"},
           lambda scan: _scheduler_rows(scan, owner))
    metadata = getattr(thread, "metadata", {}) or {}
    identity = metadata.get("background_agent", {})
    identity_name = identity.get("name") if isinstance(identity, dict) else None
    legacy_names = tuple(name for name in (getattr(thread, "title", None), identity_name)
                         if type(name) is str and name)
    _proof(cache, home_root, catalog_path, observed[catalog_path], owner_id, thread.thread_id,
           {"spaces", "bindings", "assets", "receipts", "subscriptions"},
           lambda scan: _catalog_rows(scan, catalog), aliases=legacy_names)
    _proof(cache, home_root, monitor_path, observed[monitor_path], owner_id, thread.thread_id, {"records", "receipts"},
           lambda scan: _monitor_rows(scan, monitor))
    if (any(_stamp(path) != stamp for path, stamp in stamps)
            or catalog.reference_source_identity() != catalog_version):
        raise ValueError("idle_policy_source_changed")
    return stamps, catalog, catalog_version
