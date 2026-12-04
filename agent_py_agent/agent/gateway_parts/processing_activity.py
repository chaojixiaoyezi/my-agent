"""从现有活动索引有界核读控制命令的 processing 候选。"""

from ..io.bounded_directory import directory_generation
from ..runtime_errors import DataCorruptionError
from . import request_active_index as active_index
from .io import read_json_snapshot
from .recovery_pending_index import projection_file_stamp, projection_key
from .request_owner_binding import frozen_request_owner

# 单次控制活动核对最多读取的候选数；超限按覆盖不全处理。
_MAX_PROCESSING_ACTIVITY_CANDIDATE_COUNT = 128


def read_processing_activity(paths, scope):
    """返回原认领快照与覆盖缺口。快照仅用于选择，动作端仍须复核原代次。"""
    shards = active_index.status_scope_shards(scope)
    if not shards or scope.resolved_owner is None:
        return (), "STATUS_ACTIVE_INDEX_SCOPE_UNKEYED"
    try:
        source = directory_generation(paths.processing)
        if source is None:
            return (), ""
    except OSError:
        return (), "STATUS_SPOOL_UNREADABLE"
    # 无法从原件恢复归属的登记项也属于覆盖范围；读失败不能推断当前会话空闲。
    shards = (*shards, "unreadable:", "corrupt:")
    for _ in range(2):
        view = active_index.read_active_shards(paths.inbox, shards, limit=_MAX_PROCESSING_ACTIVITY_CANDIDATE_COUNT)
        if view.gap:
            active_index.wake_active_index_after_failure(paths.inbox)
            if view.gap == "STATUS_ACTIVE_INDEX_MISSING" and active_index.active_spool_is_known_empty(paths.inbox):
                return (), ""
            return (), view.gap
        if len(view.names) > _MAX_PROCESSING_ACTIVITY_CANDIDATE_COUNT:
            active_index.wake_active_index_after_failure(paths.inbox)
            return (), "STATUS_ACTIVE_INDEX_SHARD_TRUNCATED"
        records, gap = _read_processing_members(paths, scope.resolved_owner, view.names)
        try:
            current_source = directory_generation(paths.processing)
        except OSError:
            return (), "STATUS_SPOOL_UNREADABLE"
        if current_source is None or current_source[:2] != source[:2]:
            return (), "STATUS_PROCESSING_SOURCE_CHANGED"
        if active_index.read_active_frontiers(paths.inbox, shards) == (view.generation, view.committed):
            return records, gap
    return (), "STATUS_ACTIVE_INDEX_FRONTIER_MOVED"


def _read_processing_members(paths, owner, names):
    records = []
    for name in names:
        try:
            if not projection_key(name).endswith(".json"):
                return (), "STATUS_PROCESSING_RECORD_UNREADABLE"
            path = paths.processing / name
            if projection_file_stamp(path) == "missing":
                continue
            report = read_json_snapshot(path, context="gateway.control.processing_activity", trusted_root=paths.root)
            if report.load_error is not None:
                return (), "STATUS_PROCESSING_RECORD_UNREADABLE"
            payload = report.payload
            if not payload and projection_file_stamp(path) == "missing":
                continue
            frozen_owner = frozen_request_owner(payload)
            if frozen_owner is not None and frozen_owner != owner:
                continue
            attempt = payload.get("execution_attempt_id", "")
            generation = payload.get("lease_epoch", 0)
            if (payload.get("id") != path.stem or payload.get("request_id", path.stem) != path.stem
                    or payload.get("request_identity_error") or type(attempt) is not str
                    or type(generation) is not int or generation < 0):
                return (), "STATUS_PROCESSING_RECORD_UNREADABLE"
            records.append((path, payload))
        except (OSError, ValueError, DataCorruptionError):
            return (), "STATUS_PROCESSING_RECORD_UNREADABLE"
    return tuple(records), ""
