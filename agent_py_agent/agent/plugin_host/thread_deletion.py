"""按会话归属登记删除范围，并在原消息锁下分批回收。"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
import time
from contextlib import ExitStack, suppress
from dataclasses import dataclass, replace

from ..common.json_io import locked_json_path
from ..common.nofollow_fs import (
    NoFollowPathError,
    inspect_file_snapshot_beneath,
    open_directory_beneath,
    read_bytes_beneath,
    read_bytes_snapshot_beneath,
    write_text_atomic_beneath,
)
from ..conversation.message_scan import (
    TRANSCRIPT_MAX_SEGMENT_BYTES,
    TRANSCRIPT_ROTATE_BYTES,
    MessageReadDeferred,
    _manifest_chunk_witness,
    _validate_transcript_manifest,
)
from ..conversation.message_scan import (
    TRANSCRIPT_ROTATE_ROWS as DELETE_BATCH_SIZE,
)
from ..conversation.store_io import ImmutableJsonIndex
from ..conversation.store_threads import _drop_cached_thread
from ..conversation.transcript_position_index import (
    quiesce_transcript_derived,
    transcript_derived_paths,
)
from ..gateway_parts.io import update_json_file_atomic, write_json_file_atomic
from .contracts import DomainResult
from .errors import HostAPIError
from .schemas import REQUEST_MAX_BYTES, canonical_json

_MARKER_SCHEMA = "plugin_thread_delete.v1"
_INDEX_NAME = re.compile(r"[0-9a-f]{64}\.json")
_SHARDS = tuple(f"{value:02x}" for value in range(256))


def _parts(root, path):
    return path.relative_to(root).parts


def _observe_file(root, parts):
    try:
        snapshot = inspect_file_snapshot_beneath(root, parts, require_dir_fd=True)
    except FileNotFoundError:
        return None
    return snapshot.stat if snapshot is not None else None


def _identity(root, parts):
    info = _observe_file(root, parts)
    return [info.st_dev, info.st_ino] if info is not None else None


def _directory_identity(root, parts):
    try:
        descriptor = open_directory_beneath(root, parts, require_dir_fd=True)
    except FileNotFoundError:
        return None
    try:
        stat_result = os.fstat(descriptor)
        return [stat_result.st_dev, stat_result.st_ino]
    finally:
        os.close(descriptor)


def _unlink(root, parts, *, stamp=None, identity=None):
    # 不打开 SQLite 文件，避免释放本进程已经持有的文件锁。
    try:
        parent = open_directory_beneath(root, parts[:-1], require_dir_fd=True)
    except FileNotFoundError:
        return
    try:
        try:
            info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise NoFollowPathError("thread deletion member is not a private regular file")
        if ((identity is not None and identity != [info.st_dev, info.st_ino])
                or (stamp is not None and _file_stamp(stamp) != _file_stamp(info))):
            raise NoFollowPathError("thread deletion member was replaced")
        os.unlink(parts[-1], dir_fd=parent)
        os.fsync(parent)
    finally:
        os.close(parent)


def _file_stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _same_inode(value):
    return type(value) is list and len(value) == 2 and all(type(part) is int for part in value)


def _unlink_sealed(root, parts, expected_digest, byte_limit, *, expected_size=None):
    snapshot = read_bytes_snapshot_beneath(root, parts, max_bytes=byte_limit, require_dir_fd=True)
    if snapshot is None:
        return 0
    raw = snapshot.content
    if ((expected_size is not None and len(raw) != expected_size)
            or hashlib.sha256(raw).hexdigest() != expected_digest):
        raise NoFollowPathError("thread deletion member does not match its canonical digest")
    _unlink(root, parts, stamp=snapshot.stat)
    return len(raw)


def _read_json(root, parts, limit):
    raw = read_bytes_beneath(root, parts, max_bytes=limit, require_dir_fd=True)
    if raw is None:
        return None
    value = json.loads(raw)
    if type(value) is not dict:
        raise ValueError("invalid deletion metadata")
    return value


def _layout(root, hot):
    raw = _read_json(root, _parts(root, hot.with_suffix(".manifest.json")), REQUEST_MAX_BYTES)
    if raw is None:
        return 0, [], None
    state = _manifest_chunk_witness(raw, encode=False)
    stage = None
    if state.get("phase") == "prepared":
        before, after = state["before"], state["after"]
        _validate_transcript_manifest(before, hot)
        _validate_transcript_manifest(after, hot)
        stage = state.get("new_identity")
        if (not _same_inode(stage) or after is None
                or (before is not None and before["segment_count"] >= after["segment_count"])):
            raise ValueError("invalid prepared transcript layout")
        layouts = (before, after)
    else:
        _validate_transcript_manifest(state, hot)
        layouts = (state,)
    roots = [[layout["segment_count"], layout.get("index")] for layout in layouts
             if layout is not None and layout["segment_count"]]
    return (roots[-1][0] if roots else 0), roots, stage


def _extra_rotation_members(root, archive, hot, segments, archive_identity):
    if archive_identity and not segments:
        directory = open_directory_beneath(root, archive, require_dir_fd=True)
        try:
            with os.scandir(directory) as entries:
                if next(entries, None) is not None:
                    return True
        finally:
            os.close(directory)
    following = segments + 1
    next_segment = (*archive, f"seg-{following:020d}.jsonl")
    next_stage = (*_parts(root, hot)[:-1], f".{hot.name}.rotation-{following}.stage")
    return _identity(root, next_segment) is not None or _identity(root, next_stage) is not None


def _marker(root, parts):
    state = _read_json(root, parts, REQUEST_MAX_BYTES)
    if state is None:
        return None
    integers = ("segments", "next_segment", "index_bucket")
    if (type(state) is not dict or state.get("schema") != _MARKER_SCHEMA
            or any(type(state.get(name)) is not int for name in integers)
            or (state.get("revision") is not None and (type(state["revision"]) is not int or state["revision"] < 1))
            or not 0 <= state["segments"] < 2**63 or not 1 <= state["next_segment"] <= state["segments"] + 1
            or not 0 <= state["index_bucket"] <= len(_SHARDS) + 1
            or type(state.get("index_roots")) is not list or len(state["index_roots"]) > 2
            or any(type(root_ref) is not list or len(root_ref) != 2 or type(root_ref[0]) is not int
                   or not 0 < root_ref[0] <= state["segments"] or type(root_ref[1]) is not dict
                   for root_ref in state["index_roots"])
            or (state["segments"] and (
                not state["index_roots"] or state["index_roots"][-1][0] != state["segments"]))
            or (state.get("hot_stamp") is not None and (
                type(state["hot_stamp"]) is not list or len(state["hot_stamp"]) != 5
                or any(type(part) is not int for part in state["hot_stamp"])))
            or any(not _same_inode(state.get(name))
                   for name in ("metadata_identity", "manifest_identity", "archive_identity", "index_identity",
                                "stage_identity")
                   if name == "metadata_identity" or state.get(name) is not None)):
        raise ValueError("invalid thread deletion marker")
    return state


def _save(root, parts, state):
    write_text_atomic_beneath(root, parts, canonical_json(state))


def _remove_empty(root, parts):
    try:
        parent = open_directory_beneath(root, parts[:-1], require_dir_fd=True)
    except FileNotFoundError:
        return True
    try:
        try:
            os.rmdir(parts[-1], dir_fd=parent)
        except OSError as error:
            if error.errno in {errno.ENOTEMPTY, errno.EEXIST}:
                return False
            if error.errno != errno.ENOENT:
                raise
        else:
            os.fsync(parent)
        return True
    finally:
        os.close(parent)


@dataclass
class _DeleteReadBudget:
    max_bytes: int = TRANSCRIPT_MAX_SEGMENT_BYTES
    size: int = 0

    def exhausted(self):
        return self.size >= self.max_bytes

    def charge(self, *, size):
        self.size += size


def _delete_index_bucket(root, parts, required_prefix, budget, read_budget):
    try:
        directory = open_directory_beneath(root, parts, require_dir_fd=True)
    except FileNotFoundError:
        return budget, True
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                name = entry.name
                if required_prefix is None:
                    if name in _SHARDS:
                        continue
                    if name == ".gc-quarantine":
                        # GC 保留原摘要文件名，隔离目录只接受叶子，并沿用本批预算。
                        budget, emptied = _delete_index_bucket(root, (*parts, name), "", budget, read_budget)
                        if not emptied:
                            return budget, False
                        continue
                if _INDEX_NAME.fullmatch(name) is None or (
                    required_prefix is not None and not name.startswith(required_prefix)
                ):
                    raise NoFollowPathError("unexpected transcript index member")
                if not budget or read_budget.max_bytes - read_budget.size < TRANSCRIPT_ROTATE_BYTES:
                    return budget, False
                size = _unlink_sealed(root, (*parts, name), name.removesuffix(".json"), TRANSCRIPT_ROTATE_BYTES)
                read_budget.charge(size=size)
                budget -= 1
    finally:
        os.close(directory)
    if required_prefix is not None and not _remove_empty(root, parts):
        return budget, False
    return budget, True


def _segment_descriptor(index, roots, number, budget):
    values = [index.get(root_ref, f"segment:{number}", read_budget=budget)
              for end, root_ref in roots if number <= end]
    if not values or type(values[0]) is not dict or any(value != values[0] for value in values):
        raise NoFollowPathError("missing or conflicting transcript segment descriptor")
    value = values[0]
    start, end, content_hash = value.get("start"), value.get("end"), value.get("sha256")
    if (type(start) is not int or type(end) is not int or not 0 <= start < end
            or end - start > TRANSCRIPT_MAX_SEGMENT_BYTES or type(content_hash) is not str
            or _INDEX_NAME.fullmatch(f"{content_hash}.json") is None):
        raise NoFollowPathError("invalid transcript segment descriptor")
    return end - start, content_hash


def _cleanup_archives(root, archive, state):
    budget = DELETE_BATCH_SIZE
    lookup_budget, bytes_budget = _DeleteReadBudget(), _DeleteReadBudget()
    index_parts = (*archive, "index")
    index = ImmutableJsonIndex(root, index_parts)
    while state["next_segment"] <= state["segments"] and budget:
        number = state["next_segment"]
        parts = (*archive, f"seg-{number:020d}.jsonl")
        if _identity(root, parts) is not None:
            try:
                size, content_hash = _segment_descriptor(index, state["index_roots"], number, lookup_budget)
            except MessageReadDeferred:
                return False
            if size > bytes_budget.max_bytes - bytes_budget.size:
                return False
            _unlink_sealed(root, parts, content_hash, size, expected_size=size)
            bytes_budget.charge(size=size)
        state["next_segment"] += 1
        budget -= 1
    if state["next_segment"] <= state["segments"]:
        return False

    while state["index_bucket"] <= len(_SHARDS) and budget:
        bucket = state["index_bucket"]
        shard = _SHARDS[bucket - 1] if bucket else None
        parts = (*index_parts, shard) if shard is not None else index_parts
        budget, emptied = _delete_index_bucket(root, parts, shard, budget, bytes_budget)
        if not emptied:
            return False
        state["index_bucket"] += 1
    return state["index_bucket"] > len(_SHARDS)


def _pending(thread_id, code, instruction):
    return {"thread_id": thread_id, "deleted": False, "cleanup_pending": True,
            "cleanup_code": code, "next_action": instruction}


def _check_resume(state, handler, params, thread_id, operation_id):
    from .conversations import thread_scoped

    home = handler.context.owner_home
    if (state.get("thread_id") != thread_id or state.get("owner_id") != home.owner_id
            or state.get("owner_home") != str(home.home_dir)
            or (handler.authorized is not None and not thread_scoped(
                thread_id, {"installation_ref": state.get("installation_ref")}, handler.authorized))):
        raise HostAPIError("RESOURCE_NOT_FOUND", 404)
    revision = params.get("expected_revision")
    if revision is not None and (type(revision) is not int or revision < 1):
        raise HostAPIError("INVALID_SCHEMA")
    if revision is not None and revision != state["revision"]:
        raise HostAPIError("REVISION_CONFLICT", 409)
    if state.get("operation_id") != operation_id:
        raise HostAPIError("THREAD_DELETE_PENDING", 409, message="请使用发起删除时的幂等键重试。")


def _deletion_paths(storage, thread_id):
    try:
        metadata, hot = storage.thread_path(thread_id), storage.message_path(thread_id)
    except (TypeError, ValueError):
        raise HostAPIError("RESOURCE_NOT_FOUND", 404) from None
    marker = (*_parts(storage.root, hot)[:-1], ".thread-delete", f"{hot.stem}.json")
    return metadata, hot, marker


def _preflight(store, context, authorized, thread_id, marker):
    from .conversations import ConversationDomain, thread_scoped

    try:
        state = _marker(store.storage.root, marker)
    except (OSError, ValueError):
        state = None
    if state is None:
        ConversationDomain(None, None, default_thread=lambda *_: False).require_thread(store, thread_id, authorized, context)
        return
    owner = context.owner_home
    if (state.get("thread_id") != thread_id or state.get("owner_id") != owner.owner_id
            or state.get("owner_home") != str(owner.home_dir)
            or not thread_scoped(thread_id, {"installation_ref": state.get("installation_ref")}, authorized)):
        raise HostAPIError("RESOURCE_NOT_FOUND", 404)


def _forget_hot(root, hot, expected_stamp):
    from ..conversation.message_selection import _POSITION_CACHE, _POSITION_CACHE_LOCK

    parts = _parts(root, hot)
    info = _observe_file(root, parts)
    if info is not None:
        if list(_file_stamp(info)) != expected_stamp:
            raise NoFollowPathError("thread deletion hot transcript was replaced")
        _unlink(root, parts, stamp=info)
        with _POSITION_CACHE_LOCK:
            _POSITION_CACHE.pop((info.st_dev, info.st_ino), None)


def _detach_indexes(storage, thread_id):
    for index in (storage.bindings_path, storage.user_latest_path):
        if _identity(storage.root, _parts(storage.root, index)) is not None:
            with suppress(FileNotFoundError):
                update_json_file_atomic(index, lambda data: {
                    key: value for key, value in data.items() if value != thread_id
                }, require_existing=True)


def delete_thread(handler, params, *, operation_id=None, commit=None):
    from .conversations import ConversationDomain, thread_state

    storage = handler.store.storage
    root, thread_id = storage.root, params.get("thread_id", "")
    metadata, hot, marker = _deletion_paths(storage, thread_id)
    metadata_parts, hot_parts = _parts(root, metadata), _parts(root, hot)
    manifest_parts = _parts(root, hot.with_suffix(".manifest.json"))
    if handler.authorized is not None:
        _preflight(handler.store, handler.context, handler.authorized, thread_id, marker)
    elif _marker(root, marker) is None:
        handler._require(params)
    archive = (*hot_parts[:-1], "archive", hot.stem)

    with locked_json_path(hot), locked_json_path(metadata), ExitStack() as locks:
        try:
            state = _marker(root, marker)
            observed = _identity(root, metadata_parts)
        except (OSError, ValueError):
            raise HostAPIError("THREAD_DELETE_STATE_UNREADABLE", 503, "unknown",
                               "无法确认线程删除状态。请修复存储后使用原请求重试。") from None
        if state is not None:
            _check_resume(state, handler, params, thread_id, operation_id)
            if observed is not None and state["metadata_identity"] != observed:
                raise HostAPIError("THREAD_DELETE_SOURCE_CHANGED", 409, "unknown",
                                   "线程元数据已变更，请核对本地存储和原删除记录。")
        if observed is not None or state is None:
            owner_domain = ConversationDomain(None, None, default_thread=lambda *_: False)
            if handler.authorized is not None:
                owner_domain.require_thread(handler.store, thread_id, handler.authorized, handler.context)
            row = handler._require(params)
            owner_domain.check_archive(handler.store, row, handler.context, locks)
            if state is None:
                try:
                    segments, index_roots, stage_identity = _layout(root, hot)
                    hot_info = _observe_file(root, hot_parts)
                    archive_identity = _directory_identity(root, archive)
                    if _extra_rotation_members(root, archive, hot, segments, archive_identity):
                        return _pending(thread_id, "THREAD_DELETE_ROTATION_UNPUBLISHED",
                                        "请核对或恢复未发表的转录轮转后使用原请求重试。")
                    index_identity = _directory_identity(root, (*archive, "index")) if archive_identity else None
                    state = {
                        "schema": _MARKER_SCHEMA, "thread_id": thread_id, "owner_id": row.owner_id,
                        "owner_home": row.owner_home, "installation_ref": thread_state(row).get("installation_ref"),
                        "operation_id": operation_id, "revision": params.get("expected_revision"),
                        "metadata_identity": observed, "segments": segments, "index_roots": index_roots,
                        "stage_identity": stage_identity,
                        "hot_stamp": list(_file_stamp(hot_info)) if hot_info is not None else None,
                        "manifest_identity": _identity(root, manifest_parts),
                        "archive_identity": archive_identity, "index_identity": index_identity,
                        "next_segment": 1, "index_bucket": 0,
                    }
                except (OSError, ValueError, TypeError, KeyError):
                    raise HostAPIError("THREAD_DELETE_LAYOUT_UNSAFE", 409, "not_started",
                                       "无法核验线程冷热文件归属。请修复清单或文件链接后重试。") from None
                _save(root, marker, state)

        # 先关闭活跃入口。掉电后用已刷盘的删除记录继续，已清除成员允许缺失。
        try:
            manifest_identity = _identity(root, manifest_parts)
            if manifest_identity is not None and manifest_identity != state["manifest_identity"]:
                raise NoFollowPathError("thread deletion transcript manifest was replaced")
            if state["segments"]:
                for field, parts in (("archive_identity", archive), ("index_identity", (*archive, "index"))):
                    identity = _directory_identity(root, parts)
                    if identity is not None and identity != state[field]:
                        raise NoFollowPathError("thread deletion archive was replaced")
            locks.enter_context(quiesce_transcript_derived(hot))
            if observed is not None:
                _unlink(root, metadata_parts)
                _drop_cached_thread(metadata)
            for member in transcript_derived_paths(hot):
                _unlink(root, _parts(root, member))
            _forget_hot(root, hot, state.get("hot_stamp"))
            _detach_indexes(storage, thread_id)
            if state["stage_identity"] is not None:
                stage = f'.{hot.name}.rotation-{state["segments"]}.stage'
                _unlink(root, (*hot_parts[:-1], stage), identity=state["stage_identity"])
            if state["segments"] and not _cleanup_archives(root, archive, state):
                _save(root, marker, state)
                return _pending(thread_id, "THREAD_DELETE_BATCH_PENDING", "请使用原请求继续清理。")
            if state["segments"]:
                if not _remove_empty(root, (*archive, "index")) or not _remove_empty(root, archive):
                    raise NoFollowPathError("unproven transcript archive members remain")
            _unlink(root, manifest_parts)
        except (OSError, ValueError):
            with suppress(OSError):
                _save(root, marker, state)
            return _pending(thread_id, "THREAD_DELETE_STORAGE_BLOCKED", "请核查线程存储后使用原请求重试。")

        result = {"thread_id": thread_id, "deleted": True}
        if commit is not None:
            commit(result, state.get("installation_ref"))
        # 回执先持久化。若现场无法移除记录，重放仍可使用已提交回执。
        if commit is None:
            _unlink(root, marker)
        else:
            with suppress(OSError):
                _unlink(root, marker)
        return result


def run_gateway_thread_delete(portal, authorized, context, effect):
    from ..gateway_parts import control_operation_service as controls
    from ..gateway_parts.control_operation_service import GatewayControlScope
    from .conversations import digest, read_context, thread_scoped

    call = authorized.call
    binding = authorized.binding
    owner = context.owner_home
    message_id = digest([binding.installation_ref, owner.owner_id, call.action, call.idempotency_key])
    scope = GatewayControlScope(user_id=owner.owner_id, channel="plugin",
                                conversation_id=binding.installation_ref, resolved_owner=context.identity,
                                metadata={"message_id": message_id})
    safe_text = canonical_json({"action": call.action, "payload_sha256": digest(call.payload)})
    operation_id, fingerprint = controls.gateway_control_operation_identity(scope, safe_text)
    paths = portal.resources.paths_for(context)
    observed = controls.read_gateway_control_operation(paths, operation_id, read_only=True)
    if observed is None or observed.state != "completed":
        store = portal.resources.store_for(context)
        thread_id = call.payload["thread_id"]
        _, _, marker = _deletion_paths(store.storage, thread_id)
        try:
            _preflight(store, context, authorized, thread_id, marker)
        except HostAPIError as error:
            if error.status != 404:
                raise
            # 同键请求可能已完成并移除了删除记录，回执仍须进原事务锁复核。
            latest = controls.read_gateway_control_operation(paths, operation_id, read_only=True)
            if latest is None or latest.state != "completed":
                raise

    with controls.gateway_control_operation_transition(paths, operation_id):
        read_context(authorized)
        prior = controls.read_gateway_control_operation(paths, operation_id)
        if prior is not None and prior.input_digest != fingerprint:
            raise HostAPIError("IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_PAYLOAD", 409)
        if prior is not None and prior.state == "completed":
            saved = prior.result.get("details", {})
            thread_id = call.payload["thread_id"]
            if not thread_scoped(thread_id, {"installation_ref": saved.get("thread_installation_ref")}, authorized):
                raise HostAPIError("RESOURCE_NOT_FOUND", 404)
            return DomainResult(saved["status"], saved["data"])
        if prior is not None and (prior.command_kind != "plugin_domain" or prior.state != "executing"):
            raise HostAPIError("OUTCOME_UNKNOWN", 503, "unknown")
        receipt = prior or controls._new_control_operation_receipt(
            scope, "plugin_domain", safe_text, operation_id, fingerprint)
        path = controls.gateway_control_operation_path(paths, operation_id)
        if prior is None:
            write_json_file_atomic(path, replace(receipt, state="executing", updated_at=time.time()).to_dict())

        def commit(data, installation_ref):
            write_json_file_atomic(path, replace(receipt, state="completed", updated_at=time.time(), result={
                "kind": "plugin_domain", "ok": True, "message": "",
                "details": {"status": 200, "data": data, "thread_installation_ref": installation_ref},
            }).to_dict())

        try:
            return effect(operation_id, commit)
        except HostAPIError as error:
            if prior is None and error.outcome == "not_started":
                path.unlink(missing_ok=True)
            raise
