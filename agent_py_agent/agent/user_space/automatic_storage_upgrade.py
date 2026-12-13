"""Gateway 就绪后的可抢占旧库升级。数据库和切换日志是持久权威。"""

from __future__ import annotations

import hashlib
import logging
import os
import time
from pathlib import Path

from ..common.host_path_safety import is_real_directory_within
from ..contracts.storage_lane_budget import STORAGE_LANE_SLICE_ENTRIES, STORAGE_LANE_SLICE_MS
from ..settings.defaults import config_value_or_default
from .directory_paging import directory_page
from .storage_lanes import StorageLaneBudget

_LOGGER = logging.getLogger(__name__)

def _local_upgrade_candidate(owner, db):
    from ..local_storage.candidate_paths import local_store_database_candidate_exists
    from ..local_storage.shadow_rebuild import _journal

    return local_store_database_candidate_exists(owner, db) or (
        is_real_directory_within(owner, db.parent) and os.path.lexists(_journal(db))
    )


def _local_page_budget() -> StorageLaneBudget:
    return StorageLaneBudget(
        STORAGE_LANE_SLICE_ENTRIES, None, time.monotonic() + STORAGE_LANE_SLICE_MS / 1000,
    )


class AutomaticStorageUpgrade:
    def __init__(self, agent, owners_dir: Path, base_home: Path | None, idle_seconds: float):
        self.agent = agent
        self.owners_dir = Path(owners_dir)
        self.base_home = base_home
        self.idle_seconds = idle_seconds
        self._base_pending = base_home is not None
        self._owner_cursor = None
        self._remaining = None
        self._current_owner = None
        # 只保留当前 owner、库和备份页，走到本 owner 的最后一个候选才交给下一 owner。
        self._store_progress = {}
        self._pass_finished = False

    def _next_owner(self):
        from ..owner_wake_discovery import discover_owner_home_page

        if self._base_pending:
            self._base_pending = False
            return self.base_home
        discovery = getattr(getattr(self.agent, "_owner_wake_hints", None), "discovery", None)
        if self._owner_cursor is None and discovery is not None and discovery.key == str(self.owners_dir.resolve()):
            candidate = discovery.upgrade_candidate(self._remaining)
            if candidate is not NotImplemented:
                home, self._remaining = candidate
                if home is None:
                    self._base_pending = self.base_home is not None
                return home
            self._remaining = None
        page = discover_owner_home_page(self.owners_dir, limit=1, after_cursor=self._owner_cursor)
        self._owner_cursor = page.next_cursor
        if not page.targets:
            self._base_pending = self.base_home is not None
            return None
        if page.next_cursor is None:
            self._base_pending = self.base_home is not None
            # 下一拍先交还低峰间隔；本项仍要处理。
            self._pass_finished = True
        return Path(page.targets[0].home_dir)

    def run(self, stop_event):
        from .storage_migration import idle_foreground_window

        while not stop_event.is_set():
            if self._pass_finished and self._current_owner is None:
                self._pass_finished = False
                if stop_event.wait(self.idle_seconds):
                    return
            foreground_window = idle_foreground_window()
            if foreground_window is None:
                stop_event.wait(self.idle_seconds)
                continue

            def is_idle():
                return not stop_event.is_set() and foreground_window()

            try:
                if self._current_owner is None:
                    self._current_owner = self._next_owner()
                    if self._current_owner is None:
                        stop_event.wait(self.idle_seconds)
                        continue
                if self._advance_owner(self._current_owner, is_idle):
                    self._current_owner = None
                    self._store_progress.clear()
                    if not self._pass_finished and stop_event.wait(min(self.idle_seconds, STORAGE_LANE_SLICE_MS / 1000)):
                        return
            except Exception as error:
                _LOGGER.warning("STORAGE_AUTO_UPGRADE_DEFERRED error_type=%s", type(error).__name__)
                if "selected" in self._store_progress:
                    self._finish_store()
                else:
                    self._current_owner = None
                    self._store_progress.clear()
                stop_event.wait(self.idle_seconds)

    def _advance_owner(self, owner, is_idle) -> bool:
        from ..local_storage.cold_segment_engine import IdleStorageScan
        from ..local_storage.maintenance import LOCAL_STORE_VACUUM_FREE_PERCENT
        from ..local_storage.shadow_rebuild import (
            SHADOW_REBUILD_AUTO_SWITCH_WINDOW_SECONDS,
            _journal,
            automatic_shadow_rebuild_step,
            recover_interrupted_shadow_rebuild,
        )
        from ..runtime_db.operation_index_maintenance import advance_owner_operation_created_index
        from ..runtime_db.schema import runtime_db_path

        config = self.agent.config
        progress = self._store_progress
        if not is_idle():
            return False
        if not progress.get("runtime_index_checked"):
            budget = getattr(config, "runtime_db_operation_index_budget_ms", 0)
            if budget > 0:
                scan = IdleStorageScan(runtime_db_path(owner), "runtime_index", budget)
                if not scan.unchanged(time.time()):
                    result = advance_owner_operation_created_index(owner, config, is_idle=is_idle)
                    self._report(owner, "runtime_index", result)
                    if result.get("status") == "already_present":
                        scan.remember()
            progress["runtime_index_checked"] = True
        if not is_idle():
            return False
        if "selected" not in progress:
            selected = self._next_store(owner, is_idle)
            if selected is None:
                return bool(progress.get("store_scan_finished"))
            progress["selected"] = selected
        if not is_idle():
            return False
        db, files = progress["selected"]
        if not is_real_directory_within(owner, db.parent):
            self._report(owner, "local_shadow", {"status": "deferred", "reason": "local_store_path_unverified"})
            return self._finish_store()

        if "backup_cursor" not in progress:
            fence = SHADOW_REBUILD_AUTO_SWITCH_WINDOW_SECONDS
            if os.path.lexists(_journal(db)):
                recovery = recover_interrupted_shadow_rebuild(db, deadline=time.monotonic() + fence)
                self._report(owner, "local_recovery", recovery)
                if recovery.get("outcome") == "recovery_pending":
                    return self._finish_store()
            budget = getattr(config, "local_store_shadow_rebuild_budget_seconds", 0)
            # 只跳过未变化的库判定；切换恢复与有时间条件的备份到期照常检查。
            scan = IdleStorageScan(db, "local_shadow", files, budget)
            if budget > 0 and not scan.unchanged(time.time()):
                if not is_idle():
                    return False
                result = automatic_shadow_rebuild_step(
                    db, files_dir=files, owner_root=owner, min_free_page_ratio=LOCAL_STORE_VACUUM_FREE_PERCENT / 100,
                    deadline=time.monotonic() + budget, fence_window_seconds=fence, is_idle=is_idle,
                    shadow_backoff_initial_seconds=config_value_or_default(
                        config, "local_store_shadow_rebuild_backoff_initial_seconds",
                    ),
                    shadow_backoff_max_seconds=config_value_or_default(
                        config, "local_store_shadow_rebuild_backoff_max_seconds",
                    ),
                    shadow_owner_quiet_seconds=config_value_or_default(
                        config, "local_store_shadow_rebuild_owner_quiet_seconds",
                    ),
                )
                self._report(owner, "local_shadow", result)
                if result.get("reason") in {
                    "shadow_background_below_size", "shadow_background_not_legacy",
                    "shadow_background_below_free_page_ratio",
                }:
                    scan.remember()
            progress["backup_cursor"] = {}

        if not is_idle():
            return False
        cursor = self._advance_backup_expiration(owner, db, progress["backup_cursor"], is_idle)
        if cursor is not None:
            progress["backup_cursor"] = cursor
            return False
        return self._finish_store()

    def _finish_store(self) -> bool:
        progress = self._store_progress
        progress.pop("selected")
        progress.pop("backup_cursor", None)
        return bool(progress.get("store_scan_finished"))

    def _advance_backup_expiration(self, owner, db, cursor, is_idle):
        from ..local_storage.maintenance import local_events_deletion_veto
        from ..local_storage.shadow_rebuild import prune_expired_shadow_backups
        from ..memory_store.retention_scan import _load_policy
        from .storage_migration import RETENTION_POLICY_PARTS

        policy_path = owner.joinpath(*RETENTION_POLICY_PARTS)

        def may_delete():
            return is_idle() and local_events_deletion_veto(*_load_policy(policy_path)) is None

        if not may_delete():
            return None
        try:
            result = prune_expired_shadow_backups(
                db, cursor=cursor, is_idle=may_delete, directory_page=directory_page,
                budget=_local_page_budget(),
            )
        except BlockingIOError:
            return None
        if result["removed"]:
            self._report(owner, "local_backup_expiration", {"status": "removed", **result})
        return result["cursor"] if not result["complete"] else None

    def _next_store(self, owner, is_idle):
        from ..local_storage.fts_upgrade import next_owner_local_store_database

        progress = self._store_progress
        if progress.get("store_scan_finished"):
            return None
        if not progress.get("base_store_checked"):
            progress["base_store_checked"] = True
            store = getattr(self.agent, "local_store", None) if owner == self.base_home else None
            if store is not None:
                db, files = Path(store.db_path), Path(store.files_dir)
                if db.is_relative_to(owner) and files.is_relative_to(owner):
                    return db, files
                self._report(owner, "local_shadow", {"status": "deferred", "reason": "configured_store_outside_owner"})
        budget = _local_page_budget()
        discovered = progress.setdefault("discovery", {})
        for scanned in range(STORAGE_LANE_SLICE_ENTRIES):
            if not is_idle() or budget.exhausted(scanned):
                return None
            db, complete = next_owner_local_store_database(
                owner, discovered, directory_page=directory_page, inspect_candidate=_local_upgrade_candidate,
            )
            if complete:
                progress["store_scan_finished"] = True
            if db is not None:
                base_store = getattr(self.agent, "local_store", None) if owner == self.base_home else None
                if base_store is None or db != Path(base_store.db_path):
                    return db, db.parent / "files"
            if complete:
                return None
        return None

    @staticmethod
    def _report(owner, operation, result):
        status = result.get("status", result.get("outcome", "unknown"))
        reason = result.get("reason")
        if status in {"already_present", "disabled", "missing", "no_pending_rebuild"} or reason in {
            "shadow_background_below_size", "shadow_background_below_free_page_ratio", "shadow_background_not_legacy",
            "shadow_background_backoff", "shadow_owner_recently_active",
        }:
            return
        owner_ref = hashlib.sha256(os.fsencode(owner)).hexdigest()[:16]
        _LOGGER.info("STORAGE_AUTO_UPGRADE owner_ref=%s operation=%s status=%s reason=%s before_bytes=%s after_bytes=%s "
                     "fence_elapsed_seconds=%s", owner_ref, operation, status, reason, result.get("before_bytes"),
                     result.get("after_bytes"), result.get("fence_elapsed_seconds"))
