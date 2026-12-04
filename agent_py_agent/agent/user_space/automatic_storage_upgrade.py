"""Gateway 就绪后的可抢占旧库升级。数据库和切换日志是持久权威。"""

from __future__ import annotations

import hashlib
import logging
import os
import time
from collections import OrderedDict
from pathlib import Path

from ..common.host_path_safety import is_real_directory_within
from ..contracts.storage_lane_budget import STORAGE_LANE_SLICE_ENTRIES, STORAGE_LANE_SLICE_MS
from .directory_paging import directory_page

_LOGGER = logging.getLogger(__name__)

# 游标被逐出会重发现。已安装索引或已换代的库依然由原库识别。
_STORAGE_UPGRADE_CURSOR_COUNT = 128


def _local_upgrade_candidate(owner, db):
    from ..local_storage.candidate_paths import local_store_database_candidate_exists
    from ..local_storage.shadow_rebuild import _journal

    return local_store_database_candidate_exists(owner, db) or (
        is_real_directory_within(owner, db.parent) and os.path.lexists(_journal(db))
    )


class AutomaticStorageUpgrade:
    def __init__(self, agent, owners_dir: Path, base_home: Path | None, idle_seconds: float):
        self.agent = agent
        self.owners_dir = Path(owners_dir)
        self.base_home = base_home
        self.idle_seconds = idle_seconds
        self._base_pending = base_home is not None
        self._owner_cursor = None
        self._local_cursors = OrderedDict()
        self._pass_finished = False

    def _next_owner(self):
        from ..owner_wake_discovery import discover_owner_home_page

        if self._base_pending:
            self._base_pending = False
            return self.base_home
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
            if self._pass_finished:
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
                if self._owner_cursor is False:
                    self._owner_cursor = None
                    stop_event.wait(self.idle_seconds)
                    continue
                owner = self._next_owner()
                if owner is None:
                    stop_event.wait(self.idle_seconds)
                    continue
                self._advance_owner(owner, is_idle)
            except Exception as error:
                _LOGGER.warning("STORAGE_AUTO_UPGRADE_DEFERRED error_type=%s", type(error).__name__)
                stop_event.wait(self.idle_seconds)

    def _advance_owner(self, owner, is_idle):
        from ..local_storage.maintenance import LOCAL_STORE_VACUUM_FREE_PERCENT
        from ..local_storage.shadow_rebuild import (
            _journal,
            automatic_shadow_rebuild_step,
            recover_interrupted_shadow_rebuild,
        )
        from ..runtime_db.operation_index_maintenance import advance_owner_operation_created_index

        config = self.agent.config
        if getattr(config, "runtime_db_operation_index_budget_ms", 0) > 0 and is_idle():
            result = advance_owner_operation_created_index(owner, config, is_idle=is_idle)
            self._report(owner, "runtime_index", result)
        budget = getattr(config, "local_store_shadow_rebuild_budget_seconds", 0)
        if not is_idle():
            return
        selected = self._next_store(owner, is_idle)
        if selected is None or not is_idle():
            return
        db, files = selected
        if not is_real_directory_within(owner, db.parent):
            self._report(owner, "local_shadow", {"status": "deferred", "reason": "local_store_path_unverified"})
            return
        fence = config.retention_scan_slice_ms / 1000 if hasattr(config, "retention_scan_slice_ms") else (
            STORAGE_LANE_SLICE_MS / 1000
        )
        if os.path.lexists(_journal(db)):
            recovery = recover_interrupted_shadow_rebuild(db, deadline=time.monotonic() + fence)
            self._report(owner, "local_recovery", recovery)
            if recovery.get("outcome") == "recovery_pending":
                return
        if budget <= 0 or not is_idle():
            return
        result = automatic_shadow_rebuild_step(
            db, files_dir=files, owner_root=owner, min_free_page_ratio=LOCAL_STORE_VACUUM_FREE_PERCENT / 100,
            deadline=time.monotonic() + budget, fence_window_seconds=fence, is_idle=is_idle,
        )
        self._report(owner, "local_shadow", result)

    def _next_store(self, owner, is_idle):
        from ..local_storage.fts_upgrade import next_owner_local_store_database

        progress = self._local_cursors.setdefault(owner, {})
        self._local_cursors.move_to_end(owner)
        if len(self._local_cursors) > _STORAGE_UPGRADE_CURSOR_COUNT:
            self._local_cursors.popitem(last=False)
        if not progress.get("base_store_checked"):
            progress["base_store_checked"] = True
            store = getattr(self.agent, "local_store", None) if owner == self.base_home else None
            if store is not None:
                db, files = Path(store.db_path), Path(store.files_dir)
                if db.is_relative_to(owner) and files.is_relative_to(owner):
                    return db, files
                self._report(owner, "local_shadow", {"status": "deferred", "reason": "configured_store_outside_owner"})
        deadline = time.monotonic() + STORAGE_LANE_SLICE_MS / 1000
        discovered = progress.setdefault("discovery", {})
        for _ in range(STORAGE_LANE_SLICE_ENTRIES):
            if not is_idle() or time.monotonic() >= deadline:
                break
            db, complete = next_owner_local_store_database(
                owner, discovered, directory_page=directory_page, inspect_candidate=_local_upgrade_candidate,
            )
            if complete:
                progress.pop("base_store_checked", None)
            if db is not None:
                base_store = getattr(self.agent, "local_store", None) if owner == self.base_home else None
                if base_store is None or db != Path(base_store.db_path):
                    return db, db.parent / "files"
            if complete:
                break
        return None

    @staticmethod
    def _report(owner, operation, result):
        status = result.get("status", result.get("outcome", "unknown"))
        reason = result.get("reason")
        if status in {"already_present", "disabled", "missing", "no_pending_rebuild"} or reason in {
            "shadow_background_below_size", "shadow_background_below_free_page_ratio", "shadow_background_not_legacy",
        }:
            return
        owner_ref = hashlib.sha256(os.fsencode(owner)).hexdigest()[:16]
        _LOGGER.info("STORAGE_AUTO_UPGRADE owner_ref=%s operation=%s status=%s reason=%s before_bytes=%s after_bytes=%s "
                     "fence_elapsed_seconds=%s", owner_ref, operation, status, reason, result.get("before_bytes"),
                     result.get("after_bytes"), result.get("fence_elapsed_seconds"))
