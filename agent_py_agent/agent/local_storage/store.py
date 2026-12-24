# LLM: 组装原存储领域，线程本地槽仅给显式短批次使用，不创建跨线程连接池或新持久状态。
# LLM: C实例只存IO策略，callback由原global scope临时运输，不将来源或连接放进Store。
# 模块用途: 组装原存储与连接范围，C本地末写要求当次原scope。
from __future__ import annotations

"""Composition root for LocalStore persistence, search, events, and ledgers."""

import logging
import sqlite3
from pathlib import Path
from threading import local

from ..contracts.storage_lane_budget import Period
from ..task_registry import TaskRegistry
from ..user_space import kept_files
from .control_plane import LocalStoreControlPlaneMixin
from .control_plane_panel import LocalStoreSharedProgressPanelMixin
from .events import LocalStoreEventMixin
from .ledger_redaction import LocalStoreLedgerRedactionMixin
from .maintenance import LocalStoreMaintenanceMixin
from .records import LocalStoreRecordMixin
from .runtime_gate_ledger import LocalStoreRuntimeGateLedgerMixin
from .schema import LocalStoreSchemaMixin
from .search import LocalStoreSearchMixin, normalize_scan_slice_ms
from .tool_operations import LocalStoreToolOperationMixin
from .waiting_rows import take

_LOG = logging.getLogger(__name__)


# LLM: 每个实例保留原文件/schema归属；临时连接限调用线程，搜索、事件及账本仍沿各自领域实现。

# 类用途: 提供原Store入口和纯IO策略，保持正式数据与投影边界。
class LocalStore(
    LocalStoreSchemaMixin,
    LocalStoreRecordMixin,
    LocalStoreSearchMixin,
    LocalStoreEventMixin,
    LocalStoreControlPlaneMixin,
    LocalStoreSharedProgressPanelMixin,
    LocalStoreRuntimeGateLedgerMixin,
    LocalStoreToolOperationMixin,
    LocalStoreLedgerRedactionMixin,
    LocalStoreMaintenanceMixin,
):
    """Composes the local durable store APIs used by the runtime."""

    # LLM: 每个store的批次连接只绑定当前线程，初始化仍建原schema；不增加常驻数据库连接或跨线程共享。

    # 函数用途: 组装原Store与连接槽，C实例每次本地末写都须当前原scope。
    def __init__(
        self,
        db_path: str | Path,
        *,
        files_dir: str | Path | None = None,
        events_path: str | Path | None = None,
        enable_fts: bool = True,
        scan_slice_ms: int = 25,
        event_segment_period: Period = "day",
        event_segment_max_bytes: int | None = None,
        _managed_owner_root: str | Path | None = None,
        _operations_elsewhere: bool = False,
    ):
        self.db_path = Path(db_path)
        self.root = self.db_path.parent
        self.files_dir = Path(files_dir) if files_dir is not None else self.root / "files"
        self.events_path = Path(events_path) if events_path is not None else self.root / "events.jsonl"
        if event_segment_period not in ("day", "week"):
            raise ValueError("EVENT_SEGMENT_PERIOD_INVALID: use day or week")
        if event_segment_max_bytes is not None and (
            type(event_segment_max_bytes) is not int or event_segment_max_bytes < 0
        ):
            raise ValueError("EVENT_SEGMENT_LIMIT_INVALID: use a nonnegative byte limit")
        self._event_rotation_options = {}
        if event_segment_period == "week" or event_segment_max_bytes:
            self._event_rotation_options = {"period": event_segment_period, "max_bytes": event_segment_max_bytes}
        self.enable_fts = enable_fts
        self.scan_slice_ms = normalize_scan_slice_ms(scan_slice_ms)
        self._fts_available = False
        self._connection_local = local()
        self._operations_elsewhere = _operations_elsewhere
        self._init_schema(managed_owner_root=_managed_owner_root)
        self.task_registry = TaskRegistry(self)

    @property
    def fts_available(self) -> bool:
        return self.enable_fts and self._fts_available

    # LLM: 每个查记录的入口先走这里，刚说过的话也查得到。不会写库的进程收不了，查到的可能少最近十几句。
    # 函数用途: 查之前，把排着的检索行收进来。
    def take_waiting_rows(self) -> None:
        if not kept_files.is_writable_process():
            return
        try:
            take(self)
        except (OSError, sqlite3.Error) as exc:
            # keep: 磁盘满、库正忙时写不进去，已有的照样能查；排着的行还在，下次查或下次写再收
            _LOG.warning("SEARCH_ROWS_STILL_WAITING store=%s error=%s", self.db_path, type(exc).__name__)


__all__ = ["LocalStore"]
