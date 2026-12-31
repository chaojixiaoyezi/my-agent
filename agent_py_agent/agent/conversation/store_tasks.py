# LLM: 任务关联、索引、选择CAS共用原文件；选择必须先领取再I/O，执行权由本地callback核验，不拥有执行器或另一份状态。
# 模块用途: 保存任务、工作区投影和一次选择标记；终态沿原能力关闭进度，坏选择标记不影响普通任务读取。
from __future__ import annotations

import copy
import errno
import hashlib
import json
import logging
import os
import sqlite3
import stat
import threading
import uuid
from collections.abc import Callable, Iterable
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..common import step_looks
from ..common.bounded_byte_cache import ShardedByteBudgetCache
from ..common.cache_freshness import cache_stat_signature
from ..common.capacity_profile import derived_cache_budget_bytes
from ..common.json_io import (
    jsonl_lines,
    locked_json_path,
    observe_json_commit,
    read_private_text,
    terminal_json_path,
    verified_json_commit,
    workspace_pin_owner,
    workspace_pin_publication,
    write_private_json_file_atomic_no_newline_unlocked,
    write_private_text_file_atomic,
)
from ..contracts.optimization_contracts import require_schema_generation
from ..gateway_parts.io import (
    _mark_gateway_request_started,
    locked_file_transition,
    update_json_file_atomic,
)
from ..path_access_policy import resolve_access_path
from ..runtime_errors import DataCorruptionError, runtime_error_report
from . import task_history
from .capability_selection_state import TaskCapabilitySelection
from .host_actor import HostActorError, HostChannelActor
from .host_message_context import HostMessageContextBinding
from .store_index import _file_fingerprint, _look_at_file


# LLM: 身份只来自 typed keyword；已有主根不能被新发言人覆盖，旧未知根不自动补认。
# 函数用途: 在原 bind 锁内比较并冻结新主根身份，不建立第二份账。
def _bind_actor_link(data, link, actor, thread):
    if actor is None:
        return link
    if not isinstance(actor, HostChannelActor):
        raise HostActorError("CHANNEL_ACTOR_IDENTITY_INVALID")
    from .execution_threads import EXECUTION_ORIGIN_KEY
    reference = thread.metadata.get(EXECUTION_ORIGIN_KEY)
    if reference is not None and not isinstance(reference, dict):
        raise HostActorError("CHANNEL_ACTOR_IDENTITY_INVALID")
    source_thread_id = reference.get("source_thread_id") if isinstance(reference, dict) else thread.thread_id
    if thread.owner_id != actor.owner_id or source_thread_id != actor.source_thread_id:
        raise HostActorError("CHANNEL_ACTOR_SCOPE_MISMATCH")
    if reference is not None and reference.get("binding") != actor.binding():
        raise HostActorError("CHANNEL_ACTOR_IDENTITY_CONFLICT")
    if data:
        old = data.get("host_channel_actor")
        if old is None:
            raise HostActorError("CHANNEL_ACTOR_IDENTITY_REQUIRED")
        if HostChannelActor.from_record(old) != actor:
            raise HostActorError("CHANNEL_ACTOR_IDENTITY_CONFLICT")
    return replace(link, host_channel_actor=actor.to_record())


# LLM: 上下文只认typed宿主参数；已有根不能被新输入补认或改写，普通生命周期保留原值，锁由bind持有。
# 函数用途: 在原TaskLink同次写入中冻结唯一引用输入位置，不接模型request同名字段。
def _bind_message_context(data, link, binding):
    if binding is None:
        return link
    if not isinstance(binding, HostMessageContextBinding) or link.host_channel_actor is None:
        raise ValueError('根引用上下文缺少可信宿主身份')
    if binding.snapshot is not None and binding.snapshot.actor.to_record() != link.host_channel_actor:
        raise ValueError('根引用上下文与发起人冲突')
    record = binding.to_record()
    if data and data.get('host_message_context') != record:
        raise ValueError('已有根引用上下文不可改写')
    return replace(link, host_message_context=record)


_STORE_LOGGER = logging.getLogger("agent.conversation.store")
from .models import (
    THREAD_TASK_LINK_INACTIVE_STATUSES,
    THREAD_TASK_LINK_NON_RESURRECTABLE_STATUSES,
    ConversationThread,
    MessageLogEntry,
    ThreadTaskLink,
)
from .store_io import (
    LEDGER_ARCHIVE_DIR,
    now,
    safe_file_stem,
)
from .store_layout import ConversationStorage
from .workspace_paths import validated_durable_work_path


# LLM: store_tasks 的持久化合同：保留既有命名比较规则，Audit 精确区分大小写，其它工作忽略大小写；修改须同步本领域调用方与存储回归。
# 函数用途: 保留既有命名比较规则，Audit 精确区分大小写，其它工作忽略大小写。
def named_work_name_matches(link: ThreadTaskLink, work_kind: str, work_name: str) -> bool:
    current = str(link.work_name or "")
    expected = str(work_name or "")
    return (
        current == expected if work_kind == "audit" else current.casefold() == expected.casefold()
    )


# LLM: store_tasks 的持久化合同：把任务身份加入线程历史和活动索引，保留原顺序及其它字段；修改须同步本领域调用方与存储回归。
# 函数用途: 把任务身份加入线程历史和活动索引，保留原顺序及其它字段。
def _thread_with_task(
    thread: ConversationThread, task_id: str, updated_at: float
) -> ConversationThread:
    task_ids, active_task_ids = task_history.window(thread, task_id, active=True)
    return replace(
        thread,
        task_ids=task_ids,
        active_task_ids=active_task_ids,
        updated_at=updated_at,
    )


# LLM: store_tasks 的持久化合同：从活动索引移除任务并保留历史身份，避免终态继续进入热扫描；修改须同步本领域调用方与存储回归。
# 函数用途: 从活动索引移除任务并保留历史身份，避免终态继续进入热扫描。
def _thread_without_task(
    thread: ConversationThread, task_id: str, updated_at: float
) -> ConversationThread:
    task_ids, active_task_ids = task_history.window(thread, task_id, active=False)
    return replace(
        thread,
        task_ids=task_ids,
        active_task_ids=active_task_ids,
        updated_at=updated_at,
    )


# LLM: 已中断标记只能是活动集里链接已核为 interrupted 的有序子集；按活动集顺序重算，不在活动集的旧标记一并丢弃。本函数无I/O。
# 函数用途: 按一条链接的最新状态计算线程的已中断标记，不改变活动集成员。
def _interrupted_marks(thread: ConversationThread, task_id: str, interrupted: bool) -> tuple[str, ...]:
    marked = frozenset(thread.interrupted_task_ids)
    return tuple(value for value in thread.active_task_ids
                 if (interrupted if value == task_id else value in marked))


# 任务关联索引进程内缓存的最大条目数。
_TASK_LINK_CACHE_MAX_ENTRIES_COUNT = 32768
# 任务关联索引缓存的分片数量（2 的幂，用于降低多核锁竞争）。
_TASK_LINK_CACHE_SHARDS_COUNT = 16
# 任务关联索引缓存占进程受限缓存总预算的百分比。
_TASK_LINK_CACHE_BUDGET_PERCENT = 20
# 任务关联索引缓存的字节预算下限（16 MiB）。
_TASK_LINK_CACHE_MIN_BYTES = 16 * 1024 * 1024
# 任务关联索引缓存的字节预算上限（256 MiB）。
_TASK_LINK_CACHE_MAX_BYTES = 256 * 1024 * 1024
# 单条任务关联允许进入缓存的最大估算字节数（256 KiB）。
_TASK_LINK_CACHE_MAX_ENTRY_BYTES = 256 * 1024
# 任务关联单条缓存项的固定开销估算（字节）。
_TASK_LINK_CACHE_ENTRY_OVERHEAD_BYTES = 256
# 兼容保留的任务关联缓存可重入锁（外部按 模块锁 -> 分片锁 顺序失效旧条目）。
_TASK_LINK_CACHE_LOCK = threading.RLock()
_TASK_LINK_CACHE = ShardedByteBudgetCache(
    "task_links",
    shard_count=_TASK_LINK_CACHE_SHARDS_COUNT,
    max_entries=lambda: _TASK_LINK_CACHE_MAX_ENTRIES_COUNT,
    max_bytes=lambda: derived_cache_budget_bytes(
        _TASK_LINK_CACHE_BUDGET_PERCENT / 100.0,
        floor_bytes=_TASK_LINK_CACHE_MIN_BYTES,
        ceiling_bytes=_TASK_LINK_CACHE_MAX_BYTES,
    ),
    max_entry_bytes=lambda: _TASK_LINK_CACHE_MAX_ENTRY_BYTES,
)


# LLM: ThreadTaskLink虽为frozen dataclass，但内部字典/绑定元组仍可变；缓存读写边界必须隔离可变容器，防止调用方原地修改污染后续读取。
# 函数用途: 克隆缓存中的任务关联对象，隔离内部可变字典成员。
def _clone_cached_task_link(link: ThreadTaskLink) -> ThreadTaskLink:
    if (
        not link.effective_source_bindings
        and not link.skill_snapshot_refs
        and not link.continuation_refs
        and not link.continuation_diagnostics
        and link.capability_selection_corruption is None
        and link.host_channel_actor is None
        and link.host_message_context is None
        and link.cutoff_continuation is None
        and link.host_user_origin is None
    ):
        return replace(link)
    return replace(
        link,
        effective_source_bindings=copy.deepcopy(link.effective_source_bindings)
        if link.effective_source_bindings
        else (),
        skill_snapshot_refs=tuple(dict(item) for item in link.skill_snapshot_refs)
        if link.skill_snapshot_refs
        else (),
        continuation_refs=copy.deepcopy(link.continuation_refs)
        if link.continuation_refs
        else (),
        continuation_diagnostics=copy.deepcopy(link.continuation_diagnostics)
        if link.continuation_diagnostics
        else (),
        capability_selection_corruption=copy.deepcopy(link.capability_selection_corruption)
        if link.capability_selection_corruption is not None
        else None,
        host_channel_actor=copy.deepcopy(link.host_channel_actor)
        if link.host_channel_actor is not None
        else None,
        host_message_context=copy.deepcopy(link.host_message_context)
        if link.host_message_context is not None
        else None,
        cutoff_continuation=copy.deepcopy(link.cutoff_continuation),
        host_user_origin=copy.deepcopy(link.host_user_origin),
    )


# LLM: 已结算的监控运行记录可能已打包进本户月段（user_space.task_record_pack）；原件缺失才读打包件，打包件读不了抛
#   OSError（不当缺失）。没有打包件时原样抛 FileNotFoundError，缺失合同不变。packed 为调用方一次批量读的结果。
# 函数用途: 原件缺失时取同一路径最近发表的打包记录正文。
def _packed_link_text(path: Path, packed: dict | None = None) -> str:
    if packed is None:
        from ..user_space import read_packed_task_files

        packed = read_packed_task_files((path,))
    found = packed.get(path)
    if isinstance(found, OSError):
        raise OSError(found.errno, found.strerror, str(path)) from found
    if found is None:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(path))
    return found.data.decode("utf-8")


# 上下文窗口可能重叠。步内只保留每个文件的一份读回结果，锁内读改写和完整列表不借用它。
def _read_task_links(storage, task_ids, *, window=False):
    share = window and step_looks.in_step()
    rows = []
    missing = []
    for identifier in task_ids:
        path = storage.task_path(identifier)
        task_id = str(identifier)
        row = step_looks.file_look(path, (_read_task_link, task_id), list) if share else []
        if not row:
            answer = _read_task_link(path, task_id, batch=True)
            if answer == (None, None):
                missing.append(path)
            else:
                row.append(answer)
        rows.append((task_id, path, row))
    if missing:
        from ..user_space import read_packed_task_files

        try:
            packed = read_packed_task_files(tuple(missing), streams={})
        except OSError as exc:
            packed = dict.fromkeys(missing, exc)
    for task_id, path, row in rows:
        if not row:
            row.append(_read_task_link(path, task_id, batch=True, packed=packed))
        link, error = row[0]
        if share:
            link, error = (_clone_cached_task_link(link), None) if link else (None, copy.deepcopy(error))
        yield task_id, link, error


# LLM: 幽灵判定只认“原件和打包件都没有”；打包件读不了时照原错抛出（忙为 EAGAIN），这一轮不剔除任何成员。
# 函数用途: 返回给定任务中记录确实不存在的那些。
def _absent_task_links(storage: ConversationStorage, task_ids) -> set[str]:
    paths = {storage.task_path(task_id): task_id for task_id in task_ids
             if not storage.task_path(task_id).exists()}
    if not paths:
        return set()
    from ..user_space import read_packed_task_files

    packed = read_packed_task_files(tuple(paths))
    return {task_id for path, task_id in paths.items() if path not in packed and not path.exists()}


# LLM: 迟到写入口的前置：原件已打包删除时，先在原 JSON 锁内把打包原字节放回原名，后续原写口照常读改写，新散件为准。
# 函数用途: 写任务记录前恢复已打包的原件；返回是否放回，没有打包件时不做任何事。blocking 沿原写口的取锁方式。
def _restore_packed_link(path: Path, *, blocking: bool = True) -> bool:
    if _record_written(path):
        return False
    from ..user_space import restore_packed_task_record

    return restore_packed_task_record(path, blocking=blocking)


# LLM: 迟到写入口取锁前只认“确实没有”，次序固定：先见原件不在，再见打包件也没有（有就放回），最后原件仍不在。
#   打包先发表、后删原件，这样判出的缺失就是记录不存在，直接返回，不取锁、不留空锁文件；其余都进锁内读改写。
# 函数用途: 判断一条任务记录在原件和打包件里都不存在。
def _task_link_absent(path: Path) -> bool:
    return not _record_written(path) and not _restore_packed_link(path) and not _record_written(path)


# LLM: 任务记录 require_existing 读改写的统一入口：先放回已打包的原件；放回检查与取锁之间若被打包页删掉原件，
#   本次放回或别的写口已先放回（同一字节）后再写一次，迟到的写绝不丢。放回的散件是新 mtime，宽限内不会再被打包，
#   所以最多再写一次。更新器开始以后抛的 FileNotFoundError 是它自己缺输入，原样交还、不重放。
# 函数用途: 对一条任务记录做原子读改写，原件已打包时照常成功，真的不存在时沿原 FileNotFoundError。
def update_task_link_file(
    path: Path, updater: Callable[[dict[str, Any]], dict[str, Any]], *, blocking: bool = True,
) -> dict[str, Any]:
    # 非阻塞写口（blocking=False）的放回也不等锁；锁忙沿原 BlockingIOError 交还调用方。
    _restore_packed_link(path, blocking=blocking)
    started = False

    def update(data: dict[str, Any]) -> dict[str, Any]:
        nonlocal started
        started = True
        return updater(data)

    try:
        return update_json_file_atomic(path, update, require_existing=True, blocking=blocking,
                                       commit_scope=lambda: observe_json_commit(path))
    except FileNotFoundError:
        if started or not (_restore_packed_link(path, blocking=blocking) or os.path.lexists(path)):
            raise
    return update_json_file_atomic(path, updater, require_existing=True, blocking=blocking)


# LLM: bind 的更新器在原 JSON 锁内：原件缺失而本户有打包修订时以它为当前值合并，绝不按“新任务”重建或复活终态。
# 函数用途: 返回原 JSON 锁内的当前记录字典（原件优先，缺失读打包件，都没有为空）。
def _current_link_payload(path: Path, data: dict[str, Any]) -> dict[str, Any]:
    if data or _record_written(path):
        return data
    try:
        text = _packed_link_text(path)
    except FileNotFoundError:  # absent: 同户同路径没有已经发表的打包修订
        return data
    payload = json.loads(text)
    if not isinstance(payload, dict) or payload.get("task_id") != path.stem or not payload.get("thread_id"):
        raise DataCorruptionError(f"conversation task link is unreadable: {path.stem}")
    return payload


# LLM: 请求 task_id 必须与原文件 payload.task_id 精确相同，即便 thread 相同也不能串账；失败沿原 load_report 坏账错误返回。
#   仅在读取前后物理文件指纹相同且身份校验通过时缓存 ThreadTaskLink，错误绝不缓存以保持原 context 诊断。
# 函数用途: 读取精确任务关联并核验身份，未变化文件复用内存快照，保留坏账错误而不推断其它任务。
def _read_task_link(
    path,
    task_id: str,
    *,
    context: str = "conversation.task_link.read",
    packed: dict | None = None,
    batch: bool = False,
) -> tuple[ThreadTaskLink | None, dict[str, Any] | None]:
    resolved_path = path if isinstance(path, Path) else Path(path)
    key = str(resolved_path)
    # 批读的第二遍只解析第一遍缺失的记录；外部传入的打包候选仍让现存原件优先。
    gone = batch and packed is not None
    committed = before_fp = None
    if not gone:
        try:
            committed = verified_json_commit(resolved_path)
            before_fp = committed[0][1:] if committed else _look_at_file(resolved_path)
        except OSError as error:  # absent: 原件不在就去打包件里找；其它错误由下面真正读它的那一步报出来
            gone = isinstance(error, FileNotFoundError)
    cache = _TASK_LINK_CACHE
    if before_fp is not None:
        if isinstance(cache, ShardedByteBudgetCache):
            cached = cache.get(key)
            if cached is not None and cached[0] == before_fp and cached[1].task_id == task_id:
                return _clone_cached_task_link(cached[1]), None
        else:
            cached_link = None
            with _TASK_LINK_CACHE_LOCK:
                cached = cache.get(key)
                if cached is not None and cached[0] == before_fp and cached[1].task_id == task_id:
                    cache.move_to_end(key)
                    cached_link = cached[1]
            if cached_link is not None:
                return _clone_cached_task_link(cached_link), None
    try:
        try:
            text = "" if gone else committed[1] if committed else read_private_text(resolved_path)
        except FileNotFoundError:  # absent: 查看与打开之间原件刚被打包，仍与其余缺件一起取。
            text = ""
        if not text:
            if batch and packed is None:
                return None, None
            # 空散件不能遮住已结算的原件，打包内容也不能按空散件的指纹缓存。
            text = _packed_link_text(resolved_path, packed)
            before_fp = None
        payload = json.loads(text)
        if not isinstance(payload, dict):
            raise ValueError(f"conversation task link is {type(payload).__name__}, expected object")
        link = ThreadTaskLink.from_dict(payload)
        if link.task_id != task_id:
            raise ValueError("conversation task link identity does not match requested task")
        after_fp = before_fp if committed or before_fp is None else _file_fingerprint(resolved_path)
        if before_fp is not None and after_fp == before_fp:
            if isinstance(cache, ShardedByteBudgetCache):
                entry_bytes = after_fp[1] + len(key) + _TASK_LINK_CACHE_ENTRY_OVERHEAD_BYTES
                if _TASK_LINK_CACHE_MAX_ENTRY_BYTES > 0 and entry_bytes > _TASK_LINK_CACHE_MAX_ENTRY_BYTES:
                    cache.put(key, (after_fp, link), size_bytes=entry_bytes)
                else:
                    snapshot = _clone_cached_task_link(link)
                    cache.put(key, (after_fp, snapshot), size_bytes=entry_bytes)
            else:
                snapshot = _clone_cached_task_link(link)
                with _TASK_LINK_CACHE_LOCK:
                    cache[key] = (after_fp, snapshot)
                    cache.move_to_end(key)
                    while len(cache) > _TASK_LINK_CACHE_MAX_ENTRIES_COUNT:
                        cache.popitem(last=False)
        return link, None
    except Exception as exc:
        report = runtime_error_report(exc, context=context)
        report["task_id"] = task_id
        report["path"] = key
        return None, report


# 函数用途: 原件和打包件里都没有这个任务；坏账、读不了都不算。
def _no_task_link(answer: tuple[ThreadTaskLink | None, dict[str, Any] | None]) -> bool:
    return answer[1] is not None and answer[1].get("error_type") == "FileNotFoundError"


_PROJECTION_ERRORS = (DataCorruptionError, OSError, TypeError, ValueError, sqlite3.Error, OverflowError, RecursionError)


# 同状态重放仍补摘要和索引。只在原状态锁内读一次原件，状态已同步时不重写也不更新时间。
# 函数用途: 幂等同步当前任务的工作区状态和摘要，既修复部分提交，也避免覆盖复用目录中的另一任务。
def sync_task_workspace_status(
    link: ThreadTaskLink,
    current: float,
    *,
    owner_home: str,
    waiting_for_children: bool = False,
    locked_state: tuple[Path, Callable] | None = None,
) -> None:
    task_path = str(link.task_path or "").strip()
    owner_path = str(owner_home or "").strip()
    if not task_path or not owner_path:
        return
    try:
        owner = Path(owner_path)
        task_root = Path(task_path)
        state_path = task_root / "work" / "state.json"
        # 只缩短规范 runs 目录的解析。内核逐段拒绝链接，旧目录、别名和不支持的平台照常完整校验。
        direct = (task_root.parent.parent == owner / "runs" and str(link.work_kind).strip().lower() != "audit"
                  and step_looks.directory_without_links(state_path.parent))
        if not direct:
            task_root = validated_durable_work_path(owner_path, task_path, str(link.work_kind or ""))
            unresolved = task_root / "work" / "state.json"
            if unresolved.is_symlink() or unresolved.parent.is_symlink():
                raise ValueError("task workspace state path cannot use symbolic links")
            state_path = resolve_access_path(unresolved)
            state_path.relative_to(task_root)
        try:
            state_info = state_path.lstat()
        except FileNotFoundError:  # absent: 缺失状态只允许按冻结身份修复
            state_info = None
        if state_info and stat.S_ISLNK(state_info.st_mode):
            raise ValueError("task workspace state path cannot use symbolic links")
    except ValueError as exc:
        _STORE_LOGGER.warning(
            "task workspace state path rejected(task=%s): %s",
            link.task_id,
            exc,
        )
        return
    except (OSError, RuntimeError) as exc:
        _STORE_LOGGER.warning(
            "task workspace state path unavailable(task=%s): %s", link.task_id, exc
        )
        return
    projected_status = _TASK_WORKSPACE_STATUS_BY_LINK.get(
        str(link.status or "").strip().lower(),
        str(link.status or "UNKNOWN").strip().upper(),
    )
    # 只改变展示，active 链接仍归原调度器；不得把子任务等待变成暂停或关闭整条父链。
    waiting = waiting_for_children and link.status == "active"
    if waiting:
        projected_status = "PENDING"
    projected_step = "等待子任务处理结果" if waiting else projected_status

    # LLM: 锁内重核身份与三字段；并发同步已满足时返回原payload，不能仅为刷新时间重复写入。
    # 函数用途: 只在当前任务投影尚未一致时更新状态，保留其它任务和已一致记录。
    def updater(data: dict[str, Any]) -> dict[str, Any]:
        if not data:
            from ..user_space.run_workspace import unwritten_workspace_state

            data = unwritten_workspace_state(state_path, owner=Path(owner_path))
            if data.get("task_id") != link.task_id:
                raise DataCorruptionError(f"任务状态不可读或冻结身份不符 task={link.task_id} path={state_path}")
        state_task_id = str(data.get("task_id") or "").strip()
        if state_task_id and state_task_id != link.task_id:
            return data
        if waiting and (state_task_id != link.task_id or data.get("status") not in {"RUNNING", "PENDING"}):
            return data
        if (data.get("task_id") == link.task_id and data.get("status") == projected_status
                and data.get("current_step") == projected_step):
            return data
        updated = dict(data)
        updated["task_id"] = link.task_id
        updated["status"] = projected_status
        updated["current_step"] = projected_step
        updated["updated_at"] = datetime.fromtimestamp(current, timezone.utc).isoformat()
        return updated

    try:
        if state_info is None or not stat.S_ISREG(state_info.st_mode):
            from ..user_space.run_workspace import repair_empty_workspace_state

            if (link.status.lower() not in THREAD_TASK_LINK_INACTIVE_STATUSES
                    or not repair_empty_workspace_state(state_path, Path(owner_path),
                                                        task_id=link.task_id, status=projected_status)):
                return
        if locked_state and locked_state[0] != state_path:
            raise ValueError(f"初态锁路径与任务目录不符 {locked_state[0]} / {state_path}")
        with (nullcontext(locked_state[1]) if locked_state else terminal_json_path(
                state_path, retire_empty_lock=True)) as retire:
            from ..user_space.run_workspace import read_workspace_state_bytes

            raw = read_workspace_state_bytes(owner, state_path)
            existing = json.loads(raw) if raw else {}
            if not isinstance(existing, dict):
                raise DataCorruptionError(f"任务状态应为对象 task={link.task_id} path={state_path}")
            require_schema_generation(existing)
            if str(existing.get("task_id") or "").strip() not in ("", link.task_id):
                return
            updated = updater(existing)
            require_schema_generation(updated)
            if locked_state and state_info and updated is existing:
                # 首绑回执还会重取代次。只交接刚在原锁下核对过的初态。
                step_looks.remember_record(read_workspace_state_bytes,
                                           (owner, state_path, cache_stat_signature(state_info)), raw)
            if updated is not existing:
                _mark_gateway_request_started()
                managed = direct or workspace_pin_owner(state_path) == resolve_access_path(owner)
                with workspace_pin_publication(state_path) if managed else nullcontext():
                    write_private_json_file_atomic_no_newline_unlocked(
                        state_path, updated, sort_keys=True, durable=False,
                    )
            try:
                _publish_task_workspace_index(task_root, owner, updated, link, retire)
            # keep: 状态已提交。先记下首个失败，摘要仍须更新，下次同状态同步可补索引。
            except _PROJECTION_ERRORS as exc:
                _STORE_LOGGER.warning("任务索引发布失败 task=%s root=%s status=%s: %s",
                                      link.task_id, task_root, updated.get("status"), exc)
        _sync_task_workspace_summary_status(task_root, state_path.parent / "summaries" / "current_summary.md", updated)
    # keep: 运行证明不可读时保留原目录，链接本身已写入。
    except _PROJECTION_ERRORS as exc:
        _STORE_LOGGER.warning(
            "task workspace state sync failed(task=%s,status=%s): %s",
            link.task_id,
            projected_status,
            exc,
        )


def _publish_task_workspace_index(task_root: Path, owner_root: Path, state: dict, link: ThreadTaskLink, retire) -> None:
    """任务状态原提交边刷新共享投影；未知 owner 布局不猜全局根。"""
    from dataclasses import replace

    from ..user_space.home_indexes import publish_locked_workspace_refs
    from ..user_space.home_layout import home_paths

    for ancestor in owner_root.parents:
        if ancestor.name != "owners":
            continue
        owner_id = owner_root.relative_to(ancestor).as_posix()
        parts = Path(owner_id).parts
        if not ((len(parts) == 2 and parts[0] == "local") or
                (len(parts) == 4 and parts[0] == "providers" and parts[2] in ("users", "groups"))):
            return
        run_id = str(state.get("primary_run_id") or state.get("run_id") or "")
        if run_id:
            publish_locked_workspace_refs(
                replace(home_paths(ancestor.parent), owner_id=owner_id), state=state, retire=retire,
                task_id=str(state.get("task_id") or ""), run_id=run_id,
                root=task_root, title=str(state.get("task_name") or str(link.goal or "").strip()[:160]),
            )
        return


# LLM: current_summary.md is a derived human/model view of canonical state.json. This writer may
# mirror typed lifecycle fields only; it must never parse the old prose to decide status or task
# completion, and it must reject symlink escapes from the validated task root.
# 函数用途: 任务状态切换后原子刷新摘要里的 status/current_step，避免 Compact 读到旧占位状态。
def _sync_task_workspace_summary_status(
    task_root: Path,
    summary_path: Path,
    state: dict[str, Any],
) -> None:
    if not summary_path.is_file():
        return
    if summary_path.is_symlink() or summary_path.parent.is_symlink():
        raise ValueError("task workspace summary path cannot use symbolic links")
    resolve_access_path(summary_path).relative_to(task_root)
    status = str(state.get("status") or "UNKNOWN").strip().upper() or "UNKNOWN"
    # 这个函数会按行重写文件，所以边界必须与写回时用的 "\n" 一致：用 splitlines() 会把
    # 摘要正文里的 NEL/U+2028 等字符当成换行切开，重写时又被落成 LF——静默改写任务产物。
    current_text = read_private_text(summary_path)
    lines = jsonl_lines(current_text)
    next_lines: list[str] = []
    status_found = False
    step_found = False
    for line in lines:
        if line.startswith("- status:"):
            next_lines.append(f"- status: {status}")
            status_found = True
        elif line.startswith("- current_step:"):
            next_lines.append(f"- current_step: {status}")
            step_found = True
        else:
            next_lines.append(line)
    if not status_found or not step_found:
        return
    next_text = "\n".join(next_lines) + ("\n" if lines else "")
    if next_text != current_text:
        # 任务摘要含任务标题与步骤，私有落盘：目录缺失按 0700 建、文件出生 0600、原子替换；
        # 文本内容与原来逐字节一致。
        write_private_text_file_atomic(summary_path, next_text)


def _record_written(path: Path) -> bool:
    from ..user_space import task_record_written

    return task_record_written(path)


# LLM: 重复绑定保留终态/身份/已发布路径及选择marker；typed pending只传给真正新建分支，不为旧任务补资格。
# 函数用途: 合并原任务绑定，防止迟到请求复活状态、覆盖上下文或重开一次选择。
def _merged_task_link(
    data: dict[str, Any],
    *,
    request: dict,
    thread_id: str,
    task_id: str,
    current: float,
    path_exists: bool,
    capability_selection: TaskCapabilitySelection | None = None,
    pack_origin: str = "",
) -> ThreadTaskLink:
    requested_duration = (
        max(1, int(request["duration_seconds"]))
        if request.get("duration_seconds") is not None
        else None
    )
    requested_expires_at = (
        float(request["expires_at"])
        if request.get("expires_at") is not None
        else current + requested_duration
        if requested_duration is not None
        else None
    )
    if not data:
        if path_exists:
            raise DataCorruptionError(f"conversation task link is unreadable: {task_id}")
        created = _new_task_link(
            request,
            thread_id=thread_id,
            task_id=task_id,
            current=current,
            requested_duration=requested_duration,
            requested_expires_at=requested_expires_at,
            capability_selection=capability_selection,
        )
        # 打包归属只在真正新建时写入；已有链接（含旧版写的）沿用原值，不补。
        return replace(created, pack_origin=pack_origin) if pack_origin else created
    existing = ThreadTaskLink.from_dict(data)
    if not existing.thread_id or existing.task_id != task_id:
        raise DataCorruptionError(f"conversation task link identity is invalid: {task_id}")
    if existing.thread_id != thread_id:
        raise ValueError(f"task {task_id} is already bound to another conversation thread")
    requested_status = str(request.get("status") or "").strip()
    # bind_task is an idempotent identity/path upsert, not a lifecycle reopen API.
    # A gateway retry, process restart, late runner callback, or repeated workspace
    # materialization may bind the same task again with its old "active" snapshot.
    # Once /stop or another terminal transition has landed, that stale bind must
    # never resurrect the task.  Deliberate reopen goes through update_task_status
    # (bind_current_conversation_workspace), where the caller names the exact task.
    existing_status = str(existing.status or "").strip()
    merged_status = (
        existing_status
        if existing_status.lower() in THREAD_TASK_LINK_NON_RESURRECTABLE_STATUSES
        else requested_status or existing_status
    )
    return _updated_task_link(
        existing,
        request,
        merged_status=merged_status,
        current=current,
        requested_duration=requested_duration,
        requested_expires_at=requested_expires_at,
    )


# LLM: 仅真正新建分支接收宿主typed pending；request中的同名键从不消费，不能给旧任务补资格；本函数无I/O。
# 函数用途: 从首次绑定请求构造任务，可写入已由宿主确认资格的一次选择初值。
def _new_task_link(
    request: dict,
    *,
    thread_id: str,
    task_id: str,
    current: float,
    requested_duration: int | None,
    requested_expires_at: float | None,
    capability_selection: TaskCapabilitySelection | None = None,
) -> ThreadTaskLink:
    return ThreadTaskLink(
        thread_id=thread_id,
        task_id=task_id,
        goal=str(request.get("goal") or ""),
        status=str(request.get("status") or "active"),
        created_at=current,
        task_path=str(request.get("task_path") or ""),
        work_kind=str(request.get("work_kind") or ""),
        work_name=str(request.get("work_name") or ""),
        duration_seconds=requested_duration,
        expires_at=requested_expires_at,
        cancellation_scope=str(request.get("cancellation_scope") or "foreground"),
        context_anchor_message_id=str(request.get("context_anchor_message_id") or ""),
        pending_prompt=str(request.get("pending_prompt") or ""),
        pending_updated_at=float(request.get("pending_updated_at") or 0.0),
        pending_prepare_request_id=str(request.get("pending_prepare_request_id") or ""),
        effective_user_prompt=str(request.get("effective_user_prompt") or ""),
        effective_revision=max(0, int(request.get("effective_revision") or 0)),
        effective_updated_at=float(request.get("effective_updated_at") or 0.0),
        effective_prepare_request_id=str(request.get("effective_prepare_request_id") or ""),
        effective_evidence_refs=tuple(
            str(item) for item in (request.get("effective_evidence_refs") or []) if str(item)
        ),
        effective_source_bindings=tuple(
            dict(item)
            for item in (request.get("effective_source_bindings") or [])
            if isinstance(item, dict)
        ),
        run_epoch=max(0, int(request.get("run_epoch") or 0)),
        run_prompt=str(request.get("run_prompt") or ""),
        capability_selection=capability_selection,
    )


# LLM: store_tasks 的持久化合同：合并已有任务的允许字段，保留原路径、时限和发布修订的优先关系；修改须同步本领域调用方与存储回归。
# 函数用途: 合并已有任务的允许字段，保留原路径、时限和发布修订的优先关系。
def _updated_task_link(
    existing: ThreadTaskLink,
    request: dict,
    *,
    merged_status: str,
    current: float,
    requested_duration: int | None,
    requested_expires_at: float | None,
) -> ThreadTaskLink:
    return replace(
        existing,
        goal=existing.goal or str(request.get("goal") or ""),
        status=merged_status,
        created_at=existing.created_at or current,
        task_path=existing.task_path or str(request.get("task_path") or ""),
        work_kind=existing.work_kind or str(request.get("work_kind") or ""),
        work_name=existing.work_name or str(request.get("work_name") or ""),
        duration_seconds=existing.duration_seconds
        if existing.duration_seconds is not None
        else requested_duration,
        expires_at=existing.expires_at if existing.expires_at is not None else requested_expires_at,
        cancellation_scope=(
            existing.cancellation_scope
            if existing.cancellation_scope != "foreground"
            else str(request.get("cancellation_scope") or existing.cancellation_scope)
        ),
        context_anchor_message_id=existing.context_anchor_message_id
        or str(request.get("context_anchor_message_id") or ""),
        pending_prompt=existing.pending_prompt or str(request.get("pending_prompt") or ""),
        pending_updated_at=existing.pending_updated_at
        or float(request.get("pending_updated_at") or 0.0),
        pending_prepare_request_id=existing.pending_prepare_request_id
        or str(request.get("pending_prepare_request_id") or ""),
        effective_user_prompt=existing.effective_user_prompt
        or str(request.get("effective_user_prompt") or ""),
        effective_revision=max(
            existing.effective_revision, int(request.get("effective_revision") or 0)
        ),
        effective_updated_at=existing.effective_updated_at
        or float(request.get("effective_updated_at") or 0.0),
        effective_prepare_request_id=existing.effective_prepare_request_id
        or str(request.get("effective_prepare_request_id") or ""),
        effective_evidence_refs=existing.effective_evidence_refs
        or tuple(str(item) for item in (request.get("effective_evidence_refs") or []) if str(item)),
        effective_source_bindings=existing.effective_source_bindings
        or tuple(
            dict(item)
            for item in (request.get("effective_source_bindings") or [])
            if isinstance(item, dict)
        ),
        run_epoch=max(existing.run_epoch, int(request.get("run_epoch") or 0)),
        run_prompt=existing.run_prompt or str(request.get("run_prompt") or ""),
    )


_TASK_WORKSPACE_STATUS_BY_LINK = {
    "abandoned": "ABANDONED",
    "active": "RUNNING",
    "blocked": "BLOCKED",
    "cancelled": "CANCELLED",
    "channel_error": "CHANNEL_ERROR",
    "completed": "DONE",
    "done": "DONE",
    "failed": "FAILED",
    "interrupted": "PAUSED",
    "superseded": "ABANDONED",
    "taken_over": "TAKEN_OVER",
    "timeout": "TIMEOUT",
}


# LLM: CAS未命中以内部信号退出原JSON更新器，避免旧/坏标记被无意义重写；只有本类型可被选择事务吞掉。
# 类用途: 表达一次选择未发生变更，不表示任务错误，也不触发任何重试。
class _CapabilitySelectionSkipped(Exception):
    pass


# LLM: 原transition锁先于JSON锁；callback仅允许本地执行权读取，不能重入任务锁、写状态或做网络I/O。
# 函数用途: 对同一任务执行一次状态CAS；缺标记/非active/执行权失效跳过，其它未知异常不被吞掉。
def _transition_capability_selection(
    store: TaskStore, *, task_id: str, thread_id: str, expected: TaskCapabilitySelection,
    updated: TaskCapabilitySelection, authority_claim: TaskCapabilitySelection,
    execution_is_current: Callable[[ThreadTaskLink, TaskCapabilitySelection], bool],
) -> TaskCapabilitySelection | None:
    if not task_id or not thread_id or not callable(execution_is_current):
        raise ValueError("CAPABILITY_SELECTION_BINDING_INVALID")

    # LLM: 原JSON锁中先复核canonical身份，再比较完整marker及执行权；未命中抛私有信号以保证文件字节不变。
    # 函数用途: 形成唯一新任务值，保留同时已更新的pins、目标及所有其它字段。
    def updater(data: dict[str, Any]) -> dict[str, Any]:
        latest = ThreadTaskLink.from_dict(data)
        if latest.task_id != task_id or latest.thread_id != thread_id:
            raise ValueError("CAPABILITY_SELECTION_BINDING_INVALID")
        if (latest.status != "active" or latest.capability_selection_corruption is not None
                or latest.capability_selection != expected):
            raise _CapabilitySelectionSkipped
        if execution_is_current(latest, authority_claim) is not True:
            raise _CapabilitySelectionSkipped
        return replace(latest, capability_selection=updated).to_dict()

    with store.transition_guard(task_id):
        try:
            payload = update_task_link_file(store.storage.task_path(task_id), updater)
        except _CapabilitySelectionSkipped:
            return None
    return ThreadTaskLink.from_dict(payload).capability_selection


# LLM: 沿 bind 原命名锁范围调用；读取原任务集合拒绝同名活跃记录，检查坏账时保持原失败语义。
# 函数用途: 核对新绑定是否与已有工作重名，不写任务、不创建索引或推断执行权。
def _assert_no_named_task_conflict(
    store: TaskStore, thread_id: str, task_id: str, work_kind: str, work_name: str,
) -> None:
    links, errors = store.active_report(thread_id)
    if errors:
        raise DataCorruptionError("conversation task links are unavailable")
    duplicate = next(
        (link for link in links
         if link.task_id != task_id
         and str(link.work_kind or "").strip().lower() == work_kind
         and named_work_name_matches(link, work_kind, work_name)
         and str(link.status or "").strip().lower() not in THREAD_TASK_LINK_INACTIVE_STATUSES),
        None,
    )
    if duplicate is not None:
        raise ValueError(f"an active {work_kind} named {work_name!r} already exists")


# LLM: 仅绑定 detached 命名任务且请求未给 anchor 时读取原消息；保持坏转录失败语义，不解析任务文案或写入会话。
#   转录的所有写者都持原消息写锁整行追加；锁外读到的坏尾可能是并发写者正在追加的半行（#207），
#   所以先在同一把写锁内重读一次，锁内仍报错才是真实坏账，照旧拒绝并带记录族、不变量与线程键。
# 函数用途: 为新绑定形成独立请求值，延续原 context anchor 规则，防止调用方字典被修改。
def _task_request_with_context_anchor(
    store: TaskStore, thread: ConversationThread, request: dict, *, work_kind: str, work_name: str,
) -> dict:
    cancellation_scope = str(request.get("cancellation_scope") or "foreground").strip().lower()
    request = dict(request)
    if (
        work_kind in {"audit", "goal"}
        and work_name
        and cancellation_scope == "detached"
        and "context_anchor_message_id" not in request
    ):
        messages, message_errors = store._recent_messages_report(
            thread.thread_id,
            limit=1,
        )
        if message_errors:
            with locked_json_path(store.storage.message_path(thread.thread_id)):
                messages, message_errors = store._recent_messages_report(thread.thread_id, limit=1)
        if message_errors:
            raise DataCorruptionError(
                "conversation transcript is unavailable for detached task binding",
                record_family="conversation.messages",
                invariant="complete_jsonl_rows_under_writer_lock",
                record_key=f"thread:{thread.thread_id}",
            )
        request["context_anchor_message_id"] = messages[-1].message_id if messages else ""
    return request


# LLM: 任务、pins与一次选择共用原文件；选择CAS按transition→JSON锁，callback只核真实执行权，不发网络或重入锁。
# 类用途: 保存任务及其上下文事实，不执行模型；原状态/目标/pin更新保留选择标记和坏账证据。
class TaskStore:
    # LLM: 线程和消息只经显式能力访问；终态进度关闭为必需依赖，不能靠隐藏继承或可选探测悄悄跳过。
    # 函数用途: 组装任务持久化所需的读取及收尾能力，不创建任务、不改变目录或进度状态。
    def __init__(
        self,
        storage: ConversationStorage,
        *,
        require_thread: Callable[[str], ConversationThread],
        load_thread_report: Callable[
            [str], tuple[ConversationThread | None, dict[str, Any] | None]
        ],
        recent_messages_report: Callable[..., tuple[list[MessageLogEntry], list[dict[str, Any]]]],
        disable_task_progress_policies: Callable[..., tuple[str, ...]],
        update_thread_atomic: Callable[..., ConversationThread],
        subagent_workspace: str | Path | None = None,
    ) -> None:
        self.storage = storage
        self._require_thread = require_thread
        self._load_thread_report = load_thread_report
        self._recent_messages_report = recent_messages_report
        self._disable_task_progress_policies = disable_task_progress_policies
        self._subagent_workspace = subagent_workspace
        self._update_thread_atomic = update_thread_atomic

    def _update_thread_file_atomic(
        self,
        path: Path,
        updater: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        require_existing: bool = True,
        durable: bool = False,
    ) -> dict[str, Any]:
        from ..user_space import kept_files
        from .store_threads import _drop_cached_thread, _owner_kept_tx

        if kept_files.active_ref(path) is not None:
            # 先拿原会话锁再开事务。会话写者按同一基准代次合入尚未落盘的展示字段和本次成员变化，
            # 只发布一次；代次变了仍丢弃旧投影。事务回滚前不提前清掉待写字段。

            def apply(thread: ConversationThread) -> ConversationThread:
                return ConversationThread.from_dict(updater(thread.to_dict()))

            with locked_file_transition(path), _owner_kept_tx(path, durable=durable):
                return self._update_thread_atomic(path.stem, apply, thread_locked=True).to_dict()

        committed = False

        @contextmanager
        def on_commit():
            nonlocal committed
            yield
            committed = True
            _drop_cached_thread(path)

        try:
            return update_json_file_atomic(
                path, updater, require_existing=require_existing, commit_scope=on_commit, durable=durable,
            )
        finally:
            if not committed:
                _drop_cached_thread(path)


    # LLM: store_tasks 的持久化合同：返回停止、引导和完成共用的精确任务锁，不在此执行状态变更；修改须同步本领域调用方与存储回归。
    # 函数用途: 返回停止、引导和完成共用的精确任务锁，不在此执行状态变更。
    def transition_guard(self, task_id: str, *, blocking: bool = True):
        """Return the cross-process lock shared by steer, stop, and completion."""
        normalized = safe_file_stem(str(task_id or ""))
        if not normalized:
            raise ValueError("task_id is required")
        step_looks.forget_file(self.storage.task_path(task_id))
        return locked_file_transition(self.storage.tasks_dir / f".{normalized}.transition", blocking=blocking)

    # LLM: store_tasks 的持久化合同：按线程、种类和名称持有原命名锁，串行同名任务创建及重启；修改须同步本领域调用方与存储回归。
    # 函数用途: 按线程、种类和名称持有原命名锁，串行同名任务创建及重启。
    def named_work_transition_guard(
        self,
        thread_id: str,
        work_kind: str,
        work_name: str,
    ):
        """Serialize one exact named-work identity across task ids.

        A pre-upgrade conversation may contain more than one terminal link with
        the same Audit name.  Reopening one of those identities must share the
        same lock as first creation, otherwise two concurrent starts could each
        resurrect a different historical task.
        """

        selected_thread = safe_file_stem(str(thread_id or ""))
        selected_kind = safe_file_stem(str(work_kind or "").strip().lower())
        selected_name = str(work_name or "").strip()
        if not selected_thread or not selected_kind or not selected_name:
            raise ValueError("thread_id, work_kind and work_name are required")
        return locked_file_transition(
            self.storage.tasks_dir
            / (
                f".named.{selected_thread}.{selected_kind}."
                f"{hashlib.sha256(selected_name.encode('utf-8')).hexdigest()[:20]}"
            )
        )

    def recover_first_binding(self, thread: ConversationThread, task_id: str) -> ConversationThread:
        """原请求已写入新链接，尚未发表会话成员时，按精确身份补齐这一处。"""
        from .models import TASK_LINK_PACK_ORIGIN

        link, error = self.load_report(task_id)
        if (error or link is None or link.pack_origin != TASK_LINK_PACK_ORIGIN
                or link.task_id != task_id or link.thread_id != thread.thread_id
                or link.status != "active" or link.superseded_by_task_id
                or link.cancellation_scope == "detached" or link.work_kind):
            return thread
        if not link.task_path:
            from ..user_space.run_workspace import recover_first_directory

            def publish(data):
                if ThreadTaskLink.from_dict(data) != link:
                    return data
                directory = recover_first_directory(Path(thread.owner_home), task_id, link.created_at)
                return replace(link, task_path=str(directory)).to_dict()

            updated = ThreadTaskLink.from_dict(update_task_link_file(self.storage.task_path(task_id), publish))
            if not updated.task_path or replace(updated, task_path="") != link:
                return thread
            link = updated
        root = validated_durable_work_path(thread.owner_home, link.task_path, link.work_kind)
        if root.parent.parent != Path(thread.owner_home) / "runs" or str(root) != link.task_path:
            return thread
        return self.update_thread_index(thread.thread_id, task_id, link.status, now(None),
                                        select_workspace=True, expected_link=link)

    # LLM: 在原线程文件锁内合并索引；成员未变时保留原payload和时间戳，避免重复状态写入驱动索引投影。
    #   已中断标记随锁内重读的本线程链接同次维护；只改标记时不推进 updated_at/历史版本，停放不改变会话近期顺序与保留期。
    # 函数用途: 修复任务历史/活动成员关系及已中断标记，关系已满足时不重写线程。
    def update_thread_index(
        self,
        thread_id: str,
        task_id: str,
        status: str,
        current: float,
        *,
        durable: bool = False,
        select_workspace: bool = False,
        expected_link: ThreadTaskLink | None = None,
    ) -> ConversationThread:
        # LLM: 身份验证先于去重；只有历史及活动成员都相同时返回原字典，实际变化仍沿原时间戳规则。
        # 函数用途: 持锁合并索引并跳过无变化写入，保留并发字段。
        def updater(data: dict[str, Any]) -> dict[str, Any]:
            if not data:
                raise DataCorruptionError(f"conversation thread is unreadable: {thread_id}")
            latest = ConversationThread.from_dict(data)
            if latest.thread_id != thread_id:
                raise DataCorruptionError(f"conversation thread identity is invalid: {thread_id}")
            # 线程锁内重读精确TaskLink，晚到的bind/status投影不能把终态重新放回活动集。
            canonical, error = _read_task_link(self.storage.task_path(task_id), task_id)
            if expected_link is not None and (canonical != expected_link or task_id in latest.active_task_ids):
                return data
            owned = canonical is not None and canonical.thread_id == thread_id
            actual_status = canonical.status if owned else status
            if error is not None and error.get('error_type') != 'FileNotFoundError':
                raise DataCorruptionError(f"conversation task link is unreadable: {task_id}")
            recent, version = task_history.add_and_recent(
                self.storage.thread_path(thread_id), latest, task_id, canonical if owned else None,
            )
            updated = (
                _thread_without_task(latest, task_id, current)
                if str(actual_status or "").strip().lower() in THREAD_TASK_LINK_INACTIVE_STATUSES
                else _thread_with_task(latest, task_id, current)
            )
            updated = replace(updated, task_ids=tuple(dict.fromkeys((*recent, *updated.active_task_ids))), task_history_version=version)
            # 标记只认锁内重读到的本线程 interrupted 链接；链接缺失时不按调用方状态标记，状态查询照常核读。
            marks = _interrupted_marks(updated, task_id, owned and canonical.status == "interrupted")
            # 首绑的存放地已经在原链接提交，随成员一起登记位置。工具仍要等身份落盘与回合回执确认。
            if select_workspace and owned and actual_status == "active" and canonical.task_path:
                updated = replace(updated, workspace_task_id=task_id)
            if (updated.workspace_task_id == latest.workspace_task_id
                    and updated.task_ids == latest.task_ids and updated.active_task_ids == latest.active_task_ids
                    and version == latest.task_history_version):
                if marks == latest.interrupted_task_ids:
                    return data
                return replace(latest, interrupted_task_ids=marks).to_dict()
            return replace(updated, interrupted_task_ids=marks).to_dict()

        payload = self._update_thread_file_atomic(
            self.storage.thread_path(thread_id),
            updater,
            require_existing=True,
            durable=durable,
        )
        return ConversationThread.from_dict(payload)

    # LLM: 重开链接前在线程锁内先摘掉已中断标记（先于链接写入）；未标记时零写入，不推进 updated_at/历史版本，活动集成员不变。
    #   线程文件不存在时没有可摘的标记，返回 False，后续链接写入与索引更新沿原错误合同。
    # 函数用途: 释放一条任务的已中断标记，返回是否真的摘除。
    def release_interrupted_index(self, thread_id: str, task_id: str) -> bool:
        released = False

        # 函数用途: 持锁核对身份后只摘除这一条标记，未标记时原样返回。
        def updater(data: dict[str, Any]) -> dict[str, Any]:
            nonlocal released
            if not data:
                raise DataCorruptionError(f"conversation thread is unreadable: {thread_id}")
            latest = ConversationThread.from_dict(data)
            if latest.thread_id != thread_id:
                raise DataCorruptionError(f"conversation thread identity is invalid: {thread_id}")
            if task_id not in latest.interrupted_task_ids:
                return data
            released = True
            return replace(latest, interrupted_task_ids=tuple(
                value for value in latest.interrupted_task_ids if value != task_id)).to_dict()

        try:
            self._update_thread_file_atomic(self.storage.thread_path(thread_id), updater, require_existing=True)
        except FileNotFoundError:
            return False
        return released

    # LLM: 只由维护巡检 ConversationStore.gc_stale_ledger_records 调用（RES-W5：读路径仍绝不修索引）。活动链接文件解析不了
    #   （与 store_threads._quarantine_thread_resolution_error 同一组错误类型）会让该会话每轮 fail-closed：原 JSON 锁内复核后
    #   移入 tasks/.ledger_archive，读路径随后按“活动链接缺失”降级；身份不符、权限错误仍拒绝。历史 id 的链接文件已不存在时
    #   在线程锁内从 task_ids 剔除（活动 id、其它字段与 updated_at 不变）。单个线程失败只记日志，整体不抛异常。
    #   本页已读的活动链接顺带核对已中断标记，不符的交线程锁内复核（旧线程补标、陈旧标记摘除），稳态不增加读取。
    # 函数用途: 自愈长寿会话里的坏活动任务链接与幽灵历史链接，返回 (隔离数, 剔除数)。
    def heal_broken_links(
        self, thread: ConversationThread, *, cursor: dict | None = None, limit: int = 128, run_write=None,
        max_bytes: int | None = None, partial_slice: bool = False,
    ) -> dict:
        """维护只消费一页活动/历史定位；续点不授予删除权。"""
        if type(limit) is not int or not 0 < limit <= 128:
            raise ValueError("invalid_task_link_heal_limit")
        position = dict(cursor or {})
        active = position.get("active", 0)
        history = position.get("history", 0)
        if any(type(value) is not int or value < 0 for value in (active, history)):
            raise ValueError("invalid_task_link_heal_cursor")
        result = {"quarantined_task_links": 0, "pruned_task_ids": 0,
                  "rebuilt_task_links": 0, "retired_active_task_ids": 0, "unresolved_task_links": 0, "bytes": 0,
                  "items": 0, "cursor": position, "complete": False}
        write = run_write or (lambda operation: operation())
        if thread.task_history_version == 0 and (thread.task_ids or thread.active_task_ids):
            # 首次维护显式迁移旧库存；先固定完整物理位置，再分页剔除，后继不重放旧大tuple。
            def migrate():
                def update(data):
                    latest = ConversationThread.from_dict(data)
                    if latest.task_history_version != 0:
                        return data
                    path = self.storage.thread_path(latest.thread_id)
                    task_history.initialize(path, latest)
                    recent = task_history.recent(path, latest)
                    return replace(latest, task_ids=tuple(dict.fromkeys((*recent, *latest.active_task_ids))),
                                   task_history_version=1).to_dict()
                return ConversationThread.from_dict(self._update_thread_file_atomic(
                    self.storage.thread_path(thread.thread_id), update, require_existing=True))
            thread = write(migrate)
        marked = frozenset(thread.interrupted_task_ids)
        stale_marks = []
        for task_id in thread.active_task_ids[active:active + limit]:
            link, error = self.load_report(task_id)
            active += 1
            result["items"] += 1
            position["active"] = active - result["retired_active_task_ids"]
            if link is None and error is None:
                from ..common.nofollow_fs import ManagedFileReadLimitExceeded
                from .runtime_reconciliation import link_from_run

                before = result["bytes"]
                try:
                    def repair():
                        version = _file_fingerprint(self.storage.task_path(task_id))
                        proof = link_from_run(self, thread, task_id, max_bytes, result)
                        if proof is None:
                            return "unresolved_task_links"
                        return self._repair_missing_link(thread, proof, version)

                    outcome = write(repair)
                # keep: 原始记录损坏或暂不可读时保留这一项，记录未能核实的编号并继续同页其他任务。
                except (OSError, ValueError, TypeError, sqlite3.Error, DataCorruptionError,
                        RecursionError, OverflowError) as exc:
                    if isinstance(exc, ManagedFileReadLimitExceeded) and max_bytes is not None:
                        result["bytes"] = max_bytes
                        if before or partial_slice:
                            # 本页余量不足，下片从该成员开始。整片也放不下则按单项未核实处理。
                            active -= 1
                            position["active"] -= 1
                            break
                    outcome = "unresolved_task_links"
                    _STORE_LOGGER.warning("TASK_LINK_REPAIR_UNAVAILABLE thread=%s task=%s error=%s",
                                          thread.thread_id, task_id, exc)
                result[outcome] += 1
                _STORE_LOGGER.info("TASK_LINK_REPAIR thread=%s task=%s result=%s", thread.thread_id, task_id, outcome)
                # 未核实的停放标志也保留，不能把旧的中断任务当成在跑。
                if outcome == "retired_active_task_ids":
                    position["active"] -= 1
                    continue
                if outcome == "unresolved_task_links":
                    continue
            if (error is not None and error.get('error_type') in {
                    'JSONDecodeError', 'UnicodeDecodeError', 'DataCorruptionError'}
                    and not self.storage.task_path(task_id).is_symlink()):
                result["quarantined_task_links"] += write(
                    lambda: self._quarantine_corrupt_active_link(thread.thread_id, task_id))
            if (link is not None and link.thread_id == thread.thread_id
                    and link.status == "interrupted") != (task_id in marked):
                stale_marks.append(task_id)
        if stale_marks:
            write(lambda: self._reconcile_interrupted_index(thread.thread_id, tuple(stale_marks)))
        remaining = limit - result["items"]
        if active < len(thread.active_task_ids) or remaining <= 0:
            return result
        ids, next_cursor = task_history.page(
            self.storage.thread_path(thread.thread_id), thread, cursor=history, limit=remaining,
        )
        result["items"] += remaining
        ghosts = _absent_task_links(self.storage, [task_id for task_id in ids
                                                   if task_id not in thread.active_task_ids])
        if ghosts:
            result["pruned_task_ids"] = write(lambda: self._prune_ghost_task_ids(thread.thread_id, ghosts))
        position["history"] = next_cursor if next_cursor is not None else history + len(ids)
        result["complete"] = next_cursor is None
        return result

    def _repair_missing_link(self, thread: ConversationThread, evidence, version) -> str:
        proof = ThreadTaskLink.from_dict(evidence.record)
        path = self.storage.task_path(proof.task_id)

        def same_member(latest):
            return (latest.thread_id == thread.thread_id and latest.owner_id == thread.owner_id
                    and latest.owner_home == thread.owner_home and proof.task_id in latest.active_task_ids)

        def publish(data):
            if (_record_written(path) or _current_link_payload(path, data)
                    or _file_fingerprint(path) != version):
                raise ValueError(f"补链前原件已变化 task={proof.task_id}")
            latest, error = self._load_thread_report(thread.thread_id)
            if (error or latest is None or not same_member(latest)
                    or not evidence.current(Path(latest.owner_home))):
                raise ValueError(f"补链前会话成员或运行代次已变化 task={proof.task_id}")
            return evidence.record

        update_json_file_atomic(path, publish, blocking=False, durable=True)
        if proof.status not in THREAD_TASK_LINK_INACTIVE_STATUSES:
            return "rebuilt_task_links"

        removed = False

        def retire(data):
            nonlocal removed
            latest = ConversationThread.from_dict(data)
            if not same_member(latest) or path.is_symlink() or _read_task_link(path, proof.task_id) != (proof, None):
                return data
            removed = True
            return replace(latest,
                           active_task_ids=tuple(key for key in latest.active_task_ids if key != proof.task_id),
                           interrupted_task_ids=tuple(key for key in latest.interrupted_task_ids
                                                      if key != proof.task_id)).to_dict()

        self._update_thread_file_atomic(self.storage.thread_path(thread.thread_id), retire, durable=True)
        return "retired_active_task_ids" if removed else "unresolved_task_links"

    # LLM: 只由 heal_broken_links 经维护写入口调用：线程锁内重读给定链接，本线程且为 interrupted 才标记，缺失/坏账/其它状态摘除；
    #   只改标记，不动活动集、updated_at 和历史版本，全部一致时零写入。
    # 函数用途: 修复旧线程缺失的已中断标记与陈旧标记，返回是否改写线程。
    def _reconcile_interrupted_index(self, thread_id: str, task_ids: tuple[str, ...]) -> bool:
        changed = False

        # 函数用途: 持锁按链接现状重算标记，按活动集顺序保存。
        def updater(data: dict[str, Any]) -> dict[str, Any]:
            nonlocal changed
            if not data:
                raise DataCorruptionError(f"conversation thread is unreadable: {thread_id}")
            latest = ConversationThread.from_dict(data)
            if latest.thread_id != thread_id:
                raise DataCorruptionError(f"conversation thread identity is invalid: {thread_id}")
            marked = set(latest.interrupted_task_ids)
            for task_id in task_ids:
                link, _error = self.load_report(task_id)
                if link is not None and link.thread_id == thread_id and link.status == "interrupted":
                    marked.add(task_id)
                else:
                    marked.discard(task_id)
            marks = tuple(value for value in latest.active_task_ids if value in marked)
            if marks == latest.interrupted_task_ids:
                return data
            changed = True
            return replace(latest, interrupted_task_ids=marks).to_dict()

        self._update_thread_file_atomic(self.storage.thread_path(thread_id), updater, require_existing=True)
        return changed

    # LLM: 先无锁读一次，只有读出坏账才进原 JSON 锁（非阻塞，忙就留到下个维护周期）复核并移动；字节保留在归档目录。
    # 函数用途: 把一条无法解析的活动任务链接移入归档目录，返回隔离条数（0 或 1）。
    def _quarantine_corrupt_active_link(self, thread_id: str, task_id: str) -> int:
        if self.load_report(task_id)[1] is None:
            return 0
        path = self.storage.task_path(task_id)
        with locked_json_path(path, blocking=False):
            _link, error = self.load_report(task_id)
            if (path.is_symlink() or error is None
                    or error.get("error_type") not in {"JSONDecodeError", "UnicodeDecodeError", "DataCorruptionError"}):
                return 0
            archive_dir = self.storage.tasks_dir / LEDGER_ARCHIVE_DIR
            archive_dir.mkdir(parents=True, exist_ok=True)
            path.rename(archive_dir / path.name)
        _STORE_LOGGER.warning("TASK_LINK_QUARANTINED thread=%s task=%s error_type=%s",
                              thread_id, task_id, error.get("error_type"))
        return 1

    # LLM: 在线程文件锁内复核：只剔除仍非活动且链接文件此刻仍不存在的 id；不改 updated_at，避免维护把旧会话顶到最近列表。
    # 函数用途: 从线程历史任务索引剔除幽灵 id，返回剔除数。
    def _prune_ghost_task_ids(self, thread_id: str, ghosts: set[str]) -> int:
        removed = 0

        # 函数用途: 持锁计算保留下来的历史 id，未变化时原样返回。
        def updater(data: dict[str, Any]) -> dict[str, Any]:
            nonlocal removed
            latest = ConversationThread.from_dict(data)
            from .run_claim import detached_task_claim_scope_id
            from .store_claims import _read_claim_report
            removable = set()
            absent = _absent_task_links(self.storage, [identifier for identifier in ghosts
                                                       if identifier not in latest.active_task_ids])
            for identifier in ghosts:
                if identifier not in absent:
                    continue
                scope = detached_task_claim_scope_id(thread_id, identifier)
                claim, error = _read_claim_report(self.storage.background_claim_path(scope))
                if error is None and claim.get('status') not in {'running', 'claimed'}:
                    removable.add(identifier)
            kept = tuple(identifier for identifier in latest.task_ids if identifier not in removable)
            thread_path = self.storage.thread_path(thread_id)
            history_exists = task_history._read(task_history.history_root(thread_path), ('index.json',)) is not None
            if history_exists:
                for identifier in removable:
                    if task_history.contains(thread_path, latest, identifier):
                        task_history.remove(thread_path, latest, identifier)
                        removed += 1
            else:
                # 迁移前显式清理的幽灵无需先写数十万个成员文件再删除。
                removed = len(latest.task_ids) - len(kept)
                if removed:
                    task_history.initialize(thread_path, replace(latest, task_ids=kept))
            return replace(latest, task_ids=kept).to_dict() if removed else data

        self._update_thread_file_atomic(self.storage.thread_path(thread_id), updater, require_existing=True)
        if removed:
            _STORE_LOGGER.warning("TASK_LINK_GHOSTS_PRUNED thread=%s removed=%d", thread_id, removed)
        return removed

    # LLM: pending只来自独立typed宿主参数并仅新建时初始化；已有link即便缺键也原样保留，不从request读选择权限。
    # LLM: 主根身份只接 typed keyword，原锁内先复核不可改写；request/模型 attrs 同名字段不能登记身份。
    # 函数用途: 幂等保存任务/主根身份及不可变引用输入，再同步原索引；冲突在原锁内落盘前拒绝。
    def bind(self, request: dict, *, capability_selection: TaskCapabilitySelection | None = None,
             host_channel_actor: HostChannelActor | None = None,
             host_message_context: HostMessageContextBinding | None = None,
             pack_origin: str = "", new_workspace: Callable[[float], Path] | None = None) -> ThreadTaskLink:
        if capability_selection is not None and (
            not isinstance(capability_selection, TaskCapabilitySelection) or capability_selection.status != "pending"
        ):
            raise ValueError("CAPABILITY_SELECTION_PENDING_REQUIRED")
        thread_id = str(request.get("thread_id") or "")
        thread = self._require_thread(thread_id)
        task_id = str(request.get("task_id") or "")
        if not task_id:
            raise ValueError("task_id is required")
        from .retired_business import legacy_business_thread

        if legacy_business_thread(thread):
            existing, error = self.load_report(task_id)
            if (error is None and existing is not None and existing.task_id == task_id
                    and existing.thread_id == thread.thread_id
                    and existing.status.strip().lower() in THREAD_TASK_LINK_NON_RESURRECTABLE_STATUSES):
                return existing
            raise PermissionError("BACKGROUND_THREAD_RETIRED")
        current = now(request.get("now"))
        work_kind = str(request.get("work_kind") or "").strip().lower()
        work_name = str(request.get("work_name") or "").strip()
        request = _task_request_with_context_anchor(self, thread, request, work_kind=work_kind, work_name=work_name)
        guard = (
            self.named_work_transition_guard(thread.thread_id, work_kind, work_name)
            if work_kind in {"audit", "goal"} and work_name
            else nullcontext()
        )
        with guard:
            if work_kind and work_name:
                _assert_no_named_task_conflict(self, thread.thread_id, task_id, work_kind, work_name)
            path = self.storage.task_path(task_id)
            created = False

            # 原件已打包删除时以打包修订为当前值合并（锁内读），新散件为准；绝不当作新任务重建。
            def write(data):
                nonlocal created
                data = _current_link_payload(path, data)
                created = not data
                # 散件及打包件均不存在才可占用本轮位置。回放、换代不能用新日期覆盖旧存放地。
                candidate = _bind_message_context(data, _bind_actor_link(data, _merged_task_link(
                    data,
                    request=request,
                    thread_id=thread.thread_id,
                    task_id=task_id,
                    current=current,
                    path_exists=bool(data) or _record_written(path),
                    capability_selection=capability_selection,
                    pack_origin=pack_origin,
                ), host_channel_actor, thread), host_message_context)
                if created and new_workspace:
                    # mkdir 和任务文件不能原子提交。先占住空路径与生日，进程中途被杀，重启可按同一编号接回空目录。
                    # 不另等落盘：断电时占位和正式链接多半一起没有，按没登记过重新登记；单独落盘反而留下接不回来的占位。
                    reservation = replace(candidate, task_path="").to_dict()
                    require_schema_generation(reservation)
                    _mark_gateway_request_started()
                    write_private_json_file_atomic_no_newline_unlocked(path, reservation, sort_keys=True, durable=False)
                    candidate = replace(candidate, task_path=str(new_workspace(current)))
                return candidate.to_dict()

            payload = update_json_file_atomic(path, write, durable=lambda: created and not pack_origin,
                                              commit_scope=lambda: observe_json_commit(path))
            link = ThreadTaskLink.from_dict(payload)
            indexed_thread = self.update_thread_index(
                thread.thread_id,
                task_id,
                link.status,
                current,
                # 分页成员只记历史位置，独立任务的活动身份仍要随会话行落盘。
                durable=not link.pack_origin,
                select_workspace=created and new_workspace is not None,
            )
            # 新根已落盘，身份和初态由激活写者一次发布。
            if not (created and new_workspace):
                sync_task_workspace_status(link, current, owner_home=indexed_thread.owner_home)
            return link

    # LLM: 仅pending可领取；宿主身份、候选和准备时实际模型绑定摘要在I/O前写入原文件，claimed重启不会重新请求。
    # 函数用途: 在原任务事务内领取一次能力选择；未命中返回None，身份或执行权读取异常原样上抛。
    def claim_capability_selection(
        self, *, task_id: str, thread_id: str, request_id: str, run_id: str, attempt_id: str,
        candidate_digest: str, model_binding_digest: str,
        execution_is_current: Callable[[ThreadTaskLink, TaskCapabilitySelection], bool],
    ) -> TaskCapabilitySelection | None:
        claimed = TaskCapabilitySelection(
            status="claimed", claim_id=uuid.uuid4().hex, request_id=request_id, run_id=run_id,
            attempt_id=attempt_id, candidate_digest=candidate_digest, model_binding_digest=model_binding_digest,
        )
        return _transition_capability_selection(
            self, task_id=task_id, thread_id=thread_id, expected=TaskCapabilitySelection.pending(),
            updated=claimed, authority_claim=claimed, execution_is_current=execution_is_current,
        )

    # LLM: 只有完整expected_claim和当前执行权均相符才结束；refs仅形成结果摘要，原pins仍是版本权威。
    # 函数用途: 保存selected/empty/failed一次终态（失败时连同无正文的failure原因）；迟到、已结束或损坏marker均不改盘，不pin或注入正文。
    def finish_capability_selection(
        self, *, task_id: str, thread_id: str, expected_claim: TaskCapabilitySelection,
        outcome: str, selected_refs=(), warning_codes=(), failure=None,
        execution_is_current: Callable[[ThreadTaskLink, TaskCapabilitySelection], bool],
    ) -> TaskCapabilitySelection | None:
        if not isinstance(expected_claim, TaskCapabilitySelection) or expected_claim.status != "claimed":
            raise ValueError("CAPABILITY_SELECTION_CLAIM_REQUIRED")
        finished = expected_claim.finished(outcome=outcome, selected_refs=selected_refs, warning_codes=warning_codes,
                                           failure=failure)
        return _transition_capability_selection(
            self, task_id=task_id, thread_id=thread_id, expected=expected_claim, updated=finished,
            authority_claim=expected_claim, execution_is_current=execution_is_current,
        )

    # LLM: This is the only durable writer for the thread's latest task projection. It validates
    # exact identity but grants no execution/cwd authority to a later ordinary turn.
    # 函数用途: 记住会话最近一次任务，供状态和导航显示；不会让后续普通消息自动进入旧目录。
    def select_workspace_task(self, request: dict) -> ConversationThread:
        thread_id = str(request.get("thread_id") or "").strip()
        task_id = str(request.get("task_id") or "").strip()
        if not thread_id or not task_id:
            raise ValueError("thread_id and task_id are required")
        thread = self._require_thread(thread_id)
        link, error = _read_task_link(
            self.storage.task_path(task_id),
            task_id,
            context="conversation.workspace_task.read",
        )
        if error is not None or link is None:
            raise DataCorruptionError(
                str(
                    (error or {}).get("message")
                    or f"conversation task link is unavailable: {task_id}"
                )
            )
        if link.thread_id != thread.thread_id:
            raise ValueError(f"task {task_id} is not bound to conversation thread {thread_id}")
        if (link.status == "active" and thread.workspace_task_id == task_id
                and task_id in thread.active_task_ids):
            return thread
        current = now(request.get("now"))

        # LLM: store_tasks 的持久化合同：只更新已被线程索引的任务显示指针，不授予新的执行目录权限；修改须同步本领域调用方与存储回归。
        # 函数用途: 只更新已被线程索引的任务显示指针，不授予新的执行目录权限。
        def updater(data: dict[str, Any]) -> dict[str, Any]:
            if not data:
                raise DataCorruptionError(f"conversation thread is unreadable: {thread_id}")
            latest = ConversationThread.from_dict(data)
            if latest.thread_id != thread_id:
                raise DataCorruptionError(f"conversation thread identity is invalid: {thread_id}")
            if not self.contains_task(thread_id, task_id):
                raise ValueError(
                    f"task {task_id} is not indexed by conversation thread {thread_id}"
                )
            if latest.workspace_task_id == task_id:
                return data
            return replace(
                latest,
                workspace_task_id=task_id,
                updated_at=max(latest.updated_at, current),
            ).to_dict()

        payload = self._update_thread_file_atomic(
            self.storage.thread_path(thread_id),
            updater,
            require_existing=True,
        )
        return ConversationThread.from_dict(payload)

    # LLM: store_tasks 的持久化合同：读取线程全部历史任务关联，需要坏账信息时使用 list_report；修改须同步本领域调用方与存储回归。
    # 函数用途: 读取线程全部历史任务关联，需要坏账信息时使用 list_report。
    def task_ids_page(self, thread_id: str, *, cursor: int = 0, limit: int = 128):
        """只读有界历史页，返回 (ids, next_cursor)。"""
        thread = self._require_thread(thread_id)
        return task_history.page(self.storage.thread_path(thread_id), thread, cursor=cursor, limit=limit)

    def iter_task_ids(self, thread_id: str):
        """显式完整历史遍历；热查询使用 contains_task 或 task_ids_page。"""
        thread = self._require_thread(thread_id)
        yield from task_history.iter_all(self.storage.thread_path(thread_id), thread)

    def contains_task(self, thread_id: str, task_id: str) -> bool:
        thread = self._require_thread(thread_id)
        link, error = _read_task_link(self.storage.task_path(task_id), task_id)
        if link is not None:
            return link.thread_id == thread_id
        if error is not None and error.get('error_type') != 'FileNotFoundError':
            raise DataCorruptionError(f"conversation task link is unreadable: {task_id}")
        return task_history.contains(self.storage.thread_path(thread_id), thread, task_id)

    def list(self, thread_id: str) -> list[ThreadTaskLink]:
        links, _load_errors = self.list_report(thread_id)
        return links

    # LLM: 版本固定在原transition→JSON锁；可选执行权复核在active检查后且查重/写入前，失权异常原样抛出。
    # 函数用途: 首次读包时固定准确版本，重读幂等；选择宿主可在同锁拒绝停止或换attempt后的迟到pin。
    def pin_skill_reference(
        self, *, task_id: str, thread_id: str, reference: dict[str, str],
        execution_authority_check: Callable[[], None] | None = None,
    ) -> ThreadTaskLink:
        from ..capability.task_references import normalize_skill_reference

        selected = safe_file_stem(str(task_id or ""))
        fixed = normalize_skill_reference(reference)
        if not selected or not thread_id or fixed.get("kind") != "capability_package":
            raise ValueError("SKILL_TASK_REFERENCE_INVALID")

        # LLM: updater持原文件锁，先核归属/active，再运行本地执行权检查；callback不得重入任务锁或发网络请求。
        # 函数用途: 复核当前执行权后合并包引用，失败零写入，重复调用保留全部任务字段。
        def updater(data: dict[str, Any]) -> dict[str, Any]:
            latest = ThreadTaskLink.from_dict(data)
            if latest.task_id != task_id or latest.thread_id != thread_id:
                raise ValueError("SKILL_TASK_BINDING_INVALID")
            if latest.status in THREAD_TASK_LINK_INACTIVE_STATUSES:
                raise ValueError("SKILL_TASK_INACTIVE")
            if execution_authority_check is not None:
                execution_authority_check()
            for previous in latest.skill_snapshot_refs:
                if previous["stable_id"] == fixed["stable_id"]:
                    if previous != fixed:
                        raise ValueError("SKILL_PACKAGE_REFERENCE_CONFLICT")
                    return data
            return replace(latest, skill_snapshot_refs=(*latest.skill_snapshot_refs, fixed)).to_dict()

        with self.transition_guard(task_id):
            result = update_task_link_file(self.storage.task_path(selected), updater)
        return ThreadTaskLink.from_dict(result)

    # LLM: store_tasks 的持久化合同：读取精确任务关联，沿原合同把损坏记录抛为 DataCorruptionError；修改须同步本领域调用方与存储回归。
    # 函数用途: 读取精确任务关联，沿原合同把损坏记录抛为 DataCorruptionError。
    def load(self, task_id: str) -> ThreadTaskLink | None:
        link, error = self.load_report(task_id)
        if error is not None:
            raise DataCorruptionError(
                str(error.get("message") or "conversation task link read failed")
            )
        return link

    # LLM: store_tasks 的持久化合同：按非空任务身份读取原文件，不存在时返回空结果，不创建记录；修改须同步本领域调用方与存储回归。
    # 函数用途: 按非空任务身份读取原文件，不存在时返回空结果，不创建记录。
    def load_report(
        self,
        task_id: str,
    ) -> tuple[ThreadTaskLink | None, dict[str, Any] | None]:
        selected = str(task_id or "").strip()
        if not selected:
            return None, None
        path = self.storage.task_path(selected)
        link, error = step_looks.unless_missing(path, lambda: _read_task_link(path, selected), _no_task_link)
        if _no_task_link((link, error)):
            return None, None
        return link, error

    # 复用单任务读口的缺失与坏账合同；归属只核链接中的线程身份，不加载线程历史索引。
    def link_report(
        self, thread_id: str, task_id: str
    ) -> tuple[ThreadTaskLink | None, dict[str, Any] | None]:
        link, error = self.load_report(task_id)
        if link is not None and link.thread_id != thread_id:
            return None, None
        return link, error

    def context_report(self, thread_id: str, *, recent_limit: int = task_history.PAGE_SIZE,
                       required_task_ids: Iterable[str] = (), include: Callable[[str], bool] | None = None):
        """热上下文只读近期、活动及显式身份；完整历史接口仍由list_report负责。"""
        thread = self._require_thread(thread_id)
        coverage = {'selection': 'recent_active_required', 'status': 'unknown', 'complete': False,
                    'history_complete': False, 'history_positions': None, 'selected_count': 0}
        try:
            if type(recent_limit) is not int or recent_limit < 0:
                raise ValueError('invalid task context window')
            limit = min(recent_limit, task_history.PAGE_SIZE)
            if isinstance(required_task_ids, (str, bytes)):
                raise ValueError('invalid required task identities')
            required = tuple(required_task_ids)
            if any(type(value) is not str or not value for value in required):
                raise ValueError('invalid required task identity')
            path = self.storage.thread_path(thread_id)
            # 从没挂过任务的会话没有历史可读，不去文件夹里找。
            tasked = bool(thread.task_history_version or thread.task_ids or thread.active_task_ids)
            manifest = task_history.read_manifest(task_history.history_root(path), thread, once_per_step=True) if tasked else None
            if ((manifest is None and thread.task_history_version == 1)
                    or (manifest is not None and manifest.get('incomplete'))):
                raise FileNotFoundError('线程历史索引被删除，已知窗口仍可继续新任务但完整历史不可证明')
            count = manifest['count'] if manifest is not None else len(thread.task_ids)
            start = max(0, count - limit)
            recent = task_history.page(path, thread, cursor=start, limit=limit, once_per_step=True,
                                       include=include)[0] if limit and tasked else ()
            pinned = (*required, *((thread.workspace_task_id,) if thread.workspace_task_id else ()), *thread.active_task_ids)
            if include is not None:
                pinned = tuple(identifier for identifier in pinned if include(identifier))
            selected = tuple(dict.fromkeys((*pinned, *recent)))
            links, errors = [], []
            for identifier, link, error in _read_task_links(self.storage, selected, window=True):
                if link is not None and link.thread_id != thread_id:
                    error = runtime_error_report(DataCorruptionError('task link belongs to another thread'),
                                                 context='conversation.task_context.scope')
                    error.update(task_id=identifier, scope_resolution='thread_mismatch', expected_thread_id=thread_id)
                    link = None
                if link is not None:
                    links.append(link)
                if error is not None:
                    errors.append(error)
            complete = start == 0 and not errors and include is None
            coverage.update(status='unknown' if errors else ('complete' if complete else 'window'),
                            complete=complete, history_complete=complete, history_positions=count,
                            recent_limit=limit, recent_from=start, selected_count=len(selected))
            warnings = [{'code': 'missing_historical_task_link', 'id': error['task_id']}
                        for error in errors if error.get('error_type') == 'FileNotFoundError'
                        and isinstance(error.get('task_id'), str) and error['task_id']
                        and error['task_id'] not in thread.active_task_ids]
            missing = {row['id'] for row in warnings}
            return links, [error for error in errors if error.get('task_id') not in missing], warnings, coverage
        except (OSError, ValueError, TypeError) as error:
            return [], [runtime_error_report(error, context='conversation.task_history.read')], [], coverage

    # 函数用途: 按父子编号核对线程成员，再沿原路径读取关联和损坏回执。
    def selected_links_report(self, thread_id, task_ids):
        thread = self._require_thread(thread_id)
        selected = task_history.selected_members(self.storage.thread_path(thread_id), thread, task_ids)
        return self._links_for_ids(selected)

    # LLM: store_tasks 的持久化合同：从线程历史任务身份读取关联及错误，不扫描其它线程；修改须同步本领域调用方与存储回归。
    # 函数用途: 从线程历史任务身份读取关联及错误，不扫描其它线程。
    def list_report(self, thread_id: str, *, classify_missing: bool = False):
        thread = self._require_thread(thread_id)
        try:
            links, errors = self._links_for_ids(tuple(self.iter_task_ids(thread_id)))
        except (OSError, ValueError, TypeError) as error:
            links, errors = [], [runtime_error_report(error, context='conversation.task_history.read')]
        if not classify_missing:
            return links, errors
        # 只给显式选择分级的历史消费者附带 warnings；活动索引、损坏及权限故障保持阻断。
        warnings = [{"code": "missing_historical_task_link", "id": error["task_id"]}
                    for error in errors if error.get("error_type") == "FileNotFoundError"
                    and isinstance(error.get("task_id"), str) and error["task_id"]
                    and error["task_id"] not in thread.active_task_ids]
        missing = {row["id"] for row in warnings}
        return links, [error for error in errors if error.get("task_id") not in missing], warnings

    # LLM: store_tasks 的持久化合同：从线程活动索引读取候选任务，完成记录不因目录扫描重新进入列表；修改须同步本领域调用方与存储回归。
    # 函数用途: 从线程活动索引读取候选任务，完成记录不因目录扫描重新进入列表。
    def active_report(self, thread_id: str) -> tuple[list[ThreadTaskLink], list[dict[str, Any]]]:
        thread = self._require_thread(thread_id)
        links, errors = self._links_for_ids(thread.active_task_ids)
        selected = []
        for link in links:
            if link.thread_id == thread_id:
                selected.append(link)
                continue
            error = runtime_error_report(DataCorruptionError('task link belongs to another thread'),
                                         context='conversation.active_tasks.scope')
            error.update(task_id=link.task_id, scope_resolution='thread_mismatch', expected_thread_id=thread_id)
            errors.append(error)
        return selected, errors

    # LLM: store_tasks 的持久化合同：按索引顺序加载任务文件并汇总错误，不改变原记录或索引；修改须同步本领域调用方与存储回归。
    # 函数用途: 按索引顺序加载任务文件并汇总错误，不改变原记录或索引。
    def _links_for_ids(
        self, task_ids: tuple[str, ...]
    ) -> tuple[list[ThreadTaskLink], list[dict[str, Any]]]:
        links: list[ThreadTaskLink] = []
        load_errors: list[dict[str, Any]] = []
        for _, link, error in _read_task_links(self.storage, task_ids):
            if link is not None:
                links.append(link)
            if error is not None:
                load_errors.append(error)
        return links, load_errors

    # LLM: store_tasks 的持久化合同：按精确任务反查线程，坏账沿原合同抛错；修改须同步本领域调用方与存储回归。
    # 函数用途: 按精确任务反查线程，坏账沿原合同抛错。
    def thread_for(self, task_id: str) -> ConversationThread | None:
        thread, load_error = self.thread_for_report(task_id)
        if load_error is not None:
            raise DataCorruptionError(
                str(load_error.get("message") or "conversation task link read failed")
            )
        return thread

    # LLM: store_tasks 的持久化合同：从任务关联的权威线程身份反查记录，保留两段读取的错误报告；修改须同步本领域调用方与存储回归。
    # 函数用途: 从任务关联的权威线程身份反查记录，保留两段读取的错误报告。
    def thread_for_report(
        self, task_id: str
    ) -> tuple[ConversationThread | None, dict[str, Any] | None]:
        path = self.storage.task_path(task_id)
        link, error = step_looks.unless_missing(
            path, lambda: _read_task_link(path, task_id, context="conversation.thread_for_task"), _no_task_link)
        if _no_task_link((link, error)):
            return None, None
        if error is not None:
            return None, error
        if link is None:
            return None, None
        return self._load_thread_report(link.thread_id)

    # LLM: 状态及线程成员已满足时只读返回；未满足沿原CAS修复，锁内重复状态保留原payload，不重做终态副作用。
    # 函数用途: 幂等提交任务状态和索引，真实状态变化才同步工作区及关闭进度策略。
    def update_status(self, request: dict) -> ThreadTaskLink | None:
        return _update_task_status(self, request)

    # LLM: Goal edits update display intent only and preserve task/thread/workspace identity.
    # 函数用途: 精确修改一个持久任务的用户可见目标文本。
    def update_goal(self, request: dict) -> ThreadTaskLink | None:
        """Update only the user-visible goal of one exact durable task link."""
        task_id = str(request.get("task_id") or "").strip()
        goal = str(request.get("goal") or "").strip()
        if not task_id or not goal:
            return None
        path = self.storage.task_path(task_id)
        if _task_link_absent(path):
            return None
        updated = False

        # LLM: store_tasks 的持久化合同：仅修改精确任务的目标文本，身份错误时拒绝提交；修改须同步本领域调用方与存储回归。
        # 函数用途: 仅修改精确任务的目标文本，身份错误时拒绝提交。
        def updater(data: dict[str, Any]) -> dict[str, Any]:
            nonlocal updated
            if not data:
                raise DataCorruptionError(f"conversation task link is unreadable: {task_id}")
            current = ThreadTaskLink.from_dict(data)
            if not current.thread_id or current.task_id != task_id:
                raise DataCorruptionError(f"conversation task link identity is invalid: {task_id}")
            updated = True
            return replace(current, goal=goal).to_dict()

        # 原件在也可能此刻刚被打包页移走：锁内读当前修订，缺失先放回打包件再改；真的没有才返回 None。
        try:
            payload = update_task_link_file(path, updater)
        except FileNotFoundError:  # absent: neither the record nor a packed copy exists; this updater reads no file
            return None
        return ThreadTaskLink.from_dict(payload) if updated else None

    # LLM: 续跑关联的唯一写入口：在文件锁内按稳定键幂等追加，重复 wake/冻结重投不会重复记账；
    #   档案不存在或参数不合法返回 None（调用方据此转诊断），坏档案沿原错误合同抛出，不静默重建。
    # 函数用途: 把一条续跑回合关联追加到原请求档案（按 message_id 去重）。
    def append_continuation_ref(self, request: dict) -> ThreadTaskLink | None:
        return _append_task_link_row(self.storage, "continuation_refs", request)

    # LLM: 诊断与 refs 互斥：解析不到原请求时留固定原因码，不猜测归属；写入口径与 refs 相同。
    # 函数用途: 把一条续跑关联诊断追加到任务档案（按 turn_id+reason 去重）。
    def append_continuation_diagnostic(self, request: dict) -> ThreadTaskLink | None:
        return _append_task_link_row(self.storage, "continuation_diagnostics", request)




def _close_terminal_task_effects(store: TaskStore, link: ThreadTaskLink, current: float) -> None:
    if str(link.status or "").strip().lower() not in THREAD_TASK_LINK_NON_RESURRECTABLE_STATUSES:
        return
    store._disable_task_progress_policies(link.task_id, now=current)
    if store._subagent_workspace is not None:
        from .agent_activity import close_task_creation_root

        close_task_creation_root(store._subagent_workspace, store, link)


class _UnconfirmedTaskEnd(Exception):
    """缺链时没有足够的终态证据，撤销本次写入。"""


# LLM: 仅供TaskStore.update_status，保原JSON锁/CAS；两个幂等路径也补工作区及终态策略，全部一致才零写返回。
# 函数用途: 提交状态、修复线程成员并补偿中断的终态副作用，不把链接已完成误当作所有收尾均完成。
def _update_task_status(store: TaskStore, request: dict) -> ThreadTaskLink | None:
    task_id = str(request.get("task_id") or "")
    path = store.storage.task_path(task_id)
    requested_status = str(request.get("status") or "active")
    expected_status = str(request.get("expected_status") or "").strip().lower()
    # 指定从 active 关闭的 CAS 不会重开或命中同状态；直接用锁内的链接核对，缺件不走无条件补链。
    closing = bool(request.get("thread_id") and expected_status == "active"
                   and requested_status in THREAD_TASK_LINK_NON_RESURRECTABLE_STATUSES)
    cached_link = None if closing else store.load(task_id)
    if cached_link is None and not closing:
        if expected_status or (requested_status.lower() not in THREAD_TASK_LINK_INACTIVE_STATUSES
                               and requested_status.lower() != "blocked"):
            return None
    current = now(request.get("now"))
    if (cached_link is not None and str(cached_link.status or "") == requested_status
            and (not expected_status or str(cached_link.status or "").strip().lower() == expected_status)):
        thread, _ = store._load_thread_report(cached_link.thread_id)
        should_be_inactive = requested_status.strip().lower() in THREAD_TASK_LINK_INACTIVE_STATUSES
        # 重复状态写入同时核对已中断标记；缺失或陈旧的标记走下方 CAS 路径由索引更新修复。
        if (thread is not None and store.contains_task(thread.thread_id, task_id)
                and should_be_inactive == (task_id not in thread.active_task_ids)
                and (requested_status == "interrupted") == (task_id in thread.interrupted_task_ids)):
            sync_task_workspace_status(cached_link, current, owner_home=thread.owner_home)
            _close_terminal_task_effects(store, cached_link, current)
            return cached_link
    updated = False
    already_satisfied = False

    # LLM: 身份及expected_status在原JSON锁内重验；已满足不序列化重建link，保留未知字段且允许后续修复线程索引。
    # 函数用途: 区分CAS未命中、状态已满足和真正状态变更。
    def updater(data: dict[str, Any]) -> dict[str, Any]:
        nonlocal updated, already_satisfied
        if not data:
            raise DataCorruptionError(f"conversation task link is unreadable: {task_id}")
        link_current = ThreadTaskLink.from_dict(data)
        if not link_current.thread_id or link_current.task_id != task_id:
            raise DataCorruptionError(f"conversation task link identity is invalid: {task_id}")
        if closing and (link_current.thread_id != request["thread_id"] or link_current.superseded_by_task_id
                        or link_current.status.strip().lower() != expected_status):
            # 即使旧件的空白、键顺序不同，也不能在失去执行权后借规范化重写。
            raise _UnconfirmedTaskEnd
        if (
            expected_status
            and str(link_current.status or "").strip().lower() != expected_status
        ):
            return data
        if str(link_current.status or "") == requested_status:
            already_satisfied = True
            return data
        if (store._subagent_workspace is not None
                and requested_status.strip().lower() in THREAD_TASK_LINK_NON_RESURRECTABLE_STATUSES):
            from .agent_activity import persist_creation_root_retirement_intent

            persist_creation_root_retirement_intent(store._subagent_workspace, store, link_current)
        updated = True
        return replace(link_current, status=requested_status).to_dict()

    # 重开顺序：先摘已中断标记，再写链接，最后更新索引；中途崩溃只留下未标记的已中断链接，状态查询照常核读。
    released = (cached_link is not None and requested_status.strip().lower() not in THREAD_TASK_LINK_NON_RESURRECTABLE_STATUSES
                and str(cached_link.status or "") == "interrupted"
                and store.release_interrupted_index(cached_link.thread_id, task_id))
    if cached_link is None and not closing:
        from ..settings.defaults import default_config_int
        from .runtime_reconciliation import link_from_run

        def proven(existing_end):
            return link_from_run(store, None, task_id, default_config_int("retention_scan_slice_bytes"), {"bytes": 0},
                                 existing_end=existing_end, attempt_id=request.get("attempt_id"))

        def finish(data):
            nonlocal updated, already_satisfied
            status = requested_status.lower()
            equivalent = {"done", "completed"} if status in {"done", "completed"} else {status}
            already_satisfied = str(data.get("status") or "").lower() in equivalent
            proof = proven(already_satisfied and status != "blocked")
            if (proof is None or proof.status not in equivalent
                    or (request.get("thread_id") and request["thread_id"] != proof.record["thread_id"])):
                raise _UnconfirmedTaskEnd
            if data:
                if data.get("thread_id") != proof.record["thread_id"] or data.get("task_id") != task_id:
                    raise _UnconfirmedTaskEnd
                if already_satisfied:
                    return data
                if data.get("status") != "active":
                    raise _UnconfirmedTaskEnd
                return updater(data)
            if _record_written(path) or _current_link_payload(path, data):
                raise _UnconfirmedTaskEnd
            updated = True
            return {**proof.record, "status": status}

        try:
            if proven(True) is None:  # 本来就没有会话关联的子代理：先看账，不为它留下一个空锁文件
                raise _UnconfirmedTaskEnd
            payload = update_json_file_atomic(path, finish, durable=True)
        except _UnconfirmedTaskEnd:  # keep: 运行未结算或链接另有原件时退出写入，不能发表空对象
            _STORE_LOGGER.info("TASK_END_UNCONFIRMED task=%s status=%s", task_id, requested_status)
            return None
    else:
        try:
            payload = update_task_link_file(path, updater)
        except _UnconfirmedTaskEnd:  # keep: 锁内发现会话或执行代次已变，原件保持逐字节不动
            return None
        except FileNotFoundError as exc:
            # absent: 精确活动链接已不存在，不能仅凭会话成员新建终态。
            if closing and (exc.filename == str(path) or exc.args == (path,)) and _task_link_absent(path):
                return None
            raise
    if not updated and not already_satisfied:
        if released:
            # CAS 未命中：按链接现状重新推导，补回刚摘掉的标记。
            store.update_thread_index(cached_link.thread_id, task_id, str(cached_link.status or ""), current)
        return None
    link = ThreadTaskLink.from_dict(payload)
    # 终态保留历史身份但移出热索引；原文件锁内合并，避免并发任务索引互相覆盖。
    indexed_thread = store.update_thread_index(
        link.thread_id, task_id, link.status, current,
        durable=not link.pack_origin and link.status not in THREAD_TASK_LINK_INACTIVE_STATUSES,
    )
    sync_task_workspace_status(link, current, owner_home=indexed_thread.owner_home)
    _close_terminal_task_effects(store, link, current)
    return link


# LLM: 续跑追加逻辑放模块级以控制 TaskStore 类体量；row 必须是结构化 dict（不存正文），判重键按字段选：
#   refs=message_id，diagnostics=turn_id+reason。只追加不改写已有行，顺序即写入顺序。
# 函数用途: 在文件锁内把一条续跑行幂等追加到指定字段；档案不存在返回 None。
def _append_task_link_row(
    storage: ConversationStorage, field: str, request: dict
) -> ThreadTaskLink | None:
    task_id = str(request.get("task_id") or "")
    row = request.get("row")
    if not task_id or not isinstance(row, dict):
        return None
    path = storage.task_path(task_id)
    if _task_link_absent(path):
        return None
    appended = False

    # LLM: store_tasks 的持久化合同：校验任务身份后按字段判重追加，重复行保持原记录；修改须同步本领域调用方与存储回归。
    # 函数用途: 校验任务身份后按稳定键判重，把一条续跑行追加到档案。
    def updater(data: dict[str, Any]) -> dict[str, Any]:
        nonlocal appended
        if not data:
            raise DataCorruptionError(f"conversation task link is unreadable: {task_id}")
        link = ThreadTaskLink.from_dict(data)
        if not link.thread_id or link.task_id != task_id:
            raise DataCorruptionError(f"conversation task link identity is invalid: {task_id}")
        rows = list(getattr(link, field) or ())
        if any(_continuation_row_matches(field, item, row) for item in rows if isinstance(item, dict)):
            return data
        rows.append(dict(row))
        appended = True
        return replace(link, **{field: tuple(rows)}).to_dict()

    # 同 update_goal：锁内缺失先放回打包件再追加；真的没有才返回 None。
    try:
        payload = update_task_link_file(path, updater)
    except FileNotFoundError:  # absent: neither the record nor a packed copy exists; this updater reads no file
        return None
    return ThreadTaskLink.from_dict(payload)


# LLM: 续跑行判重只认稳定结构化键：refs 按 message_id、diagnostics 按 turn_id+reason；空键不算命中。
# 函数用途: 判断一条续跑行是否已经在档案里（幂等判据）。
def _continuation_row_matches(
    field: str, existing: dict[str, Any], new: dict[str, Any]
) -> bool:
    if field == "continuation_refs":
        message_id = str(new.get("message_id") or "")
        return bool(message_id) and str(existing.get("message_id") or "") == message_id
    turn_id = str(new.get("turn_id") or "")
    return (
        bool(turn_id)
        and str(existing.get("turn_id") or "") == turn_id
        and str(existing.get("reason") or "") == str(new.get("reason") or "")
    )
