"""Derived projection writes for subagent persistence.

Canonical subagent state is saved before this module runs. Everything here is a
rebuildable projection for humans, owner indexes, or control-plane lookup, so a
projection error is collected into ``projection_warnings.json`` instead of
blocking the canonical save.

Projections are published after the canonical guard is released.  A per-run
publication lock, canonical revision check and published-revision watermark keep an older commit from
overwriting or appending after a newer one, and a per-commit pending marker lets a
later replay converge a commit whose publication was interrupted. Replay captures
a fully indexed snapshot under the canonical guard, releases it, and verifies the
snapshot under the publication lock before writing derived data. I/O failures of the fence bookkeeping defer the publication to the
replay instead of failing the already committed save.  The watermark only advances
when every required projection step succeeded; a failed step keeps the revision's
pending marker so the replay retries it.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from collections import deque
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ....common.derived_record_facts import derived_metadata_scopes, derived_terminal_expired
from ....common.json_io import (
    locked_json_path,
    write_private_json_file_atomic,
    write_private_text_file_atomic,
    write_private_text_file_atomic_unlocked,
)
from ....common.nofollow_fs import (
    create_private_file_beneath,
    inspect_file_snapshot_beneath,
    list_names_beneath,
    open_directory_beneath,
    open_private_lock_beneath_tightened,
    open_readonly_file_beneath,
    read_bytes_snapshot_beneath,
    write_text_atomic_beneath,
)
from ....common.opaque_id import OpaqueIdError, validate_opaque_id
from ....common.value_parsing import decode_json_document
from ....contracts.protocol_status import TOOL_STATUS_FAILED
from ....local_storage.records import DERIVED_RECORD_TTL_SECONDS
from ....user_space.home_indexes import (
    AgentIndexRef,
    RunIndexRef,
    TaskIndexRef,
    register_agent_ref,
    register_run_ref,
    register_task_ref,
)
from ...models import SubAgentTask
from ..agent_run_state import (
    CANONICAL_STATE_FILENAME,
    build_agent_run_state,
    build_owner_agent_projection,
    canonical_state_path_for_task,
    is_agent_state_locator,
)
from ..control_plane_projection import sync_subagent_control_plane_projection
from .run_index import SubagentRunIndexUnavailable

# 子代理只读投影账本最多保留的行数，不替代原执行账本。
MAX_PROJECTION_LEDGER_LINE_COUNT = 2000
# 发表水位文件与 canonical guard 同在系统定位目录 <workspace>/<run_id>/，记录已完整发表的 canonical 版本。
PROJECTION_PUBLICATION_FILE_NAME = ".projection_publication.json"
# 待发表登记目录位于子代理工作区根下，每次提交一个空文件 <run_id>.<state_revision>。
PROJECTION_PENDING_DIR_NAME = ".projection_pending"
# 发布锁内读取字节上限。旧格式 task.json 可直接保存完整规范状态，沿用同一读限。
MAX_PROJECTION_STATE_CHECK_BYTES = 16 * 1024 * 1024
# 发布锁内读取单个已提交投影版本水位标记文件的字节上限。
MAX_PROJECTION_WATERMARK_CHECK_BYTES = 64 * 1024

_LOGGER = logging.getLogger(__name__)


# 发表栅栏簿记（发表锁打开、水位与 canonical 版本读取、水位写入）的 I/O 失败：canonical 已提交，本次发表推迟给重放。
class ProjectionFenceUnavailable(Exception):
    pass


# 重放须让给 run_index 仍未结的提交（首存或中途失败的提交待索引恢复）：仍计 busy、保留登记，但不是锁忙，不记入闩住后
#   的锁忙复核；恢复补齐后由 _after_pending_recovery 重新武装，永不恢复的坏 pending 也不会让每个入口重查。
class ProjectionAwaitingIndexRecovery(BlockingIOError):
    pass


# 重放同步时有必需投影步骤失败：水位不前进、登记保留，按重放失败计入 errors，由既有重放节奏重试。
class ProjectionStepsFailed(Exception):
    pass


@dataclass(frozen=True)
class ProjectionRecord:
    step: str
    status: str
    updated_at: float
    error_type: str = ""
    message: str = ""

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "schema_version": "subagent_projection_record.v1",
            "step": self.step,
            "status": self.status,
            "updated_at": self.updated_at,
        }
        if self.error_type:
            payload["error_type"] = self.error_type
        if self.message:
            payload["message"] = self.message
        return payload


# 函数用途: 列出一次派生投影同步中失败的必需步骤名；元数据声明过期的 skipped 不算失败。
def failed_projection_steps(records) -> tuple[str, ...]:
    return tuple(record.step for record in records if record.status == TOOL_STATUS_FAILED)


# LLM: canonical保存早于本入口；过期终态不再回填全文，轻量注册和非索引人类投影仍可重建，异常保原warnings。
# 函数用途: 同步可重建投影，但不让30天外派生全文重新长回数据库。
def sync_derived_projections(
    manager: Any,
    task: SubAgentTask,
    task_dir: Path,
    owner_projection: dict[str, Any],
) -> tuple[ProjectionRecord, ...]:
    from ...manager_work_orders import ensure_work_order_documents

    ensure_work_order_documents(task)
    records: list[ProjectionRecord] = []
    projection_dir = _projection_dir(task, task_dir)

    def run_step(name: str, action: Callable[[], None]) -> None:
        try:
            action()
            records.append(ProjectionRecord(name, "ok", time.time()))
        except Exception as exc:  # noqa: BLE001 - projections must not break canonical state.
            records.append(
                ProjectionRecord(
                    name,
                    "failed",
                    time.time(),
                    error_type=type(exc).__name__,
                    message=str(exc),
                )
            )

    run_step("status_report", lambda: _write_status_report(task))
    run_step(
        "thought_markdown",
        lambda: write_private_text_file_atomic(projection_dir / "thought.md", render_thought_markdown(task)),
    )
    run_step("owner_agent_projection", lambda: _write_owner_agent_projection(manager, task, owner_projection))
    run_step("owner_runtime_indexes", lambda: register_owner_runtime_indexes(manager, task))
    if not _task_projection_expired(task):
        run_step("manager_index", lambda: manager.indexing.index_task(task))
    else:
        records.append(ProjectionRecord("manager_index", "skipped", time.time()))
    run_step("local_store_projection", lambda: _sync_local_store_projection(manager, task))
    _append_projection_ledger(projection_dir, records)
    _write_projection_warnings(projection_dir, records)
    return tuple(records)


def _projection_dir(task: SubAgentTask, task_dir: Path) -> Path:
    raw = str(getattr(task, "agent_run_workspace_dir", "") or "").strip()
    if raw:
        path = Path(raw)
        path.mkdir(parents=True, exist_ok=True)
        return path
    return task_dir


def rebuild_derived_projections(manager: Any, run_id: str) -> tuple[ProjectionRecord, ...]:
    """Rebuild derived projections from canonical subagent state."""
    return _rebuild_published(manager, run_id, force=True)[1]


@dataclass(frozen=True)
class _CanonicalProjectionSnapshot:
    path: Path
    revision: int
    payload: dict[str, Any]


def _same_replay_snapshot(expected: _CanonicalProjectionSnapshot, current: _CanonicalProjectionSnapshot) -> bool:
    if (expected.path, expected.revision) != (current.path, current.revision):
        return False
    if expected.payload == current.payload:
        return True
    # runner 会话心跳在相同版本内刷新。重放仍使用锁内已确认的旧正文。
    return _without_runner_heartbeat(expected.payload) == _without_runner_heartbeat(current.payload)


def _without_runner_heartbeat(payload: dict[str, Any]) -> dict[str, Any]:
    fields = dict(payload)
    fields.pop("heartbeat_at", None)
    fields.pop("updated_at", None)
    attributes = fields.get("attributes")
    if isinstance(attributes, dict):
        fields["attributes"] = {
            key: value for key, value in attributes.items()
            if key not in {"runner_session", "runner_session_history"}
        }
    return fields


def repair_terminal_projection(manager, expected, confirm_quiescent):
    """源和发表门均只尝试一次；即使发表水位已是该版，也能修复旧的状态和成员关系。"""
    from ....contracts.protocol_status import SUBAGENT_TERMINAL_STATUSES
    from .locator_hygiene import read_projection_object

    workspace = Path(manager.workspace)
    key = validate_opaque_id(expected.id, kind="run_id")
    with ExitStack() as stack:
        if (not _enter_canonical_guard(stack, workspace, key) or _awaiting_index_recovery(manager, workspace, key)
                or not _enter_publication_lock(stack, workspace, key, blocking=False)):
            raise BlockingIOError("terminal projection busy")
        snapshot = _read_canonical_snapshot(workspace, key)
        if (snapshot is None or snapshot.revision != _revision(expected)
                or snapshot.path != canonical_state_path_for_task(expected)
                or snapshot.payload.get("status") not in SUBAGENT_TERMINAL_STATUSES):
            return
        task = manager.persistence.task_from_payload(snapshot.payload)
        current = read_projection_object(Path(manager.owner_home_dir) / "agents" / key / "state.json",
                                         optional=True, max_bytes=MAX_PROJECTION_STATE_CHECK_BYTES)
        if (current and (current.get("run_id") != key or current.get("owner_id") != task.owner
                         or current.get("canonical_state_ref") != str(snapshot.path)
                         or current.get("runtime_closeout_pending"))):
            return
        confirm_quiescent(task)
        index = manager.persistence.run_index
        stale = not index.has_published_projection(index._prepare_projection(task))
        if stale:
            index.upsert(task)
        if not current or current.get("status") != task.status or stale:
            register_owner_runtime_indexes(manager, task)
            _write_owner_agent_projection(manager, task, build_owner_agent_projection(task, build_agent_run_state(task)))


def _committed_replay_snapshot(manager: Any, workspace: Path, key: str) -> _CanonicalProjectionSnapshot | None:
    with ExitStack() as stack:
        if not _enter_canonical_guard(stack, workspace, key):
            return None
        if _awaiting_index_recovery(manager, workspace, key):
            raise ProjectionAwaitingIndexRecovery(f"subagent run awaits pending run index recovery: {key}")
        return _read_canonical_snapshot(workspace, key)


def _rebuild_published(
    manager: Any,
    run_id: str,
    *,
    force: bool,
    blocking: bool = True,
) -> tuple[int | None, tuple[ProjectionRecord, ...]]:
    from .service import sync_committed_workspace, task_from_payload

    workspace = getattr(manager, "workspace", None)
    if workspace is None:
        task = manager.load(run_id)
        return _revision(task), _sync_task_projections(manager, task)
    workspace = Path(workspace)
    key = validate_opaque_id(run_id, kind="run_id")
    expected = None
    if not force:
        expected = _committed_replay_snapshot(manager, workspace, key)
        if expected is None:
            return None, ()
    with ExitStack() as stack:
        if not _enter_publication_lock(stack, workspace, key, blocking=blocking):
            if force:
                raise FileNotFoundError(f"subagent run locator directory missing: {key}")
            return None, ()
        current = _read_canonical_snapshot(workspace, key)
        if current is None:
            if force:
                raise FileNotFoundError(f"subagent run locator missing: {key}")
            return None, ()
        # 快照变动时交给提交者发表，或由锁忙回查重新获取已完成索引的快照。
        if expected is not None and not _same_replay_snapshot(expected, current):
            raise BlockingIOError(f"subagent canonical state changed during projection replay: {key}")
        snapshot = expected if expected is not None else current
        published = _published_revision(workspace, key)
        revision = snapshot.revision
        if not force and (
            revision == published or (revision < published and not _projection_marker_exists(workspace, key, revision))
        ):
            return published, ()
        task = task_from_payload(snapshot.payload)
        if not force and task.agent_run_workspace_dir:
            sync_committed_workspace(manager, task)
        records = _sync_task_projections(manager, task)
        failed = failed_projection_steps(records)
        if failed:
            if force:
                return published, records
            raise ProjectionStepsFailed(f"subagent projection steps failed: {', '.join(failed)}")
        _record_published_revision(workspace, key, revision)
        return revision, records


# 函数用途: 由已加载的 canonical 任务计算 owner 投影并同步全部派生投影。
def _sync_task_projections(manager: Any, task: SubAgentTask) -> tuple[ProjectionRecord, ...]:
    state = build_agent_run_state(task)
    owner_projection = build_owner_agent_projection(task, state)
    return sync_derived_projections(manager, task, Path(task.task_dir), owner_projection)


def _revision(task: SubAgentTask) -> int:
    return max(0, int(task.state_revision or 0))


def note_projection_pending(workspace: Path, key: str, revision: int, *, required: bool = False) -> None:
    parts = (PROJECTION_PENDING_DIR_NAME, f"{key}.{int(revision)}")
    if required:
        write_text_atomic_beneath(workspace, parts, "")
        # 首次创建待发表目录时，父目录也要刷盘才能保证断电后可重放。
        _sync_projection_directory(workspace, ())
        return
    try:
        descriptor = create_private_file_beneath(workspace, parts)
    except FileExistsError:
        return
    except (OSError, ValueError) as exc:
        _LOGGER.warning("subagent projection pending marker unavailable: %s", type(exc).__name__)
        return
    os.close(descriptor)


def publish_derived_projections(
    manager: Any,
    task: SubAgentTask,
    task_dir: Path,
    owner_projection: dict[str, Any],
    *,
    workspace: Path,
    key: str,
    workspace_sync: Callable[[Any, SubAgentTask], None] | None = None,
) -> tuple[ProjectionRecord, ...]:
    workspace = Path(workspace)
    revision = _revision(task)
    marker = f"{key}.{revision}"
    records: tuple[ProjectionRecord, ...] = ()
    with ExitStack() as stack:
        try:
            locked = _enter_publication_lock(stack, workspace, key)
            if not locked:
                _clear_projection_pending(workspace, marker)
                return ()
            current = _read_canonical_snapshot(workspace, key)
            published = _published_revision(workspace, key)
            if current is None:
                _clear_projection_pending(workspace, marker)
                return ()
            if current.revision != revision:
                # 新版本没有接手时，老登记仍能让重放发现当前权威版本。
                if current.revision <= revision or (
                    published != current.revision and not _sync_successor_marker(workspace, key, current.revision)
                ):
                    raise ProjectionFenceUnavailable("current canonical revision lacks a published or durable successor marker")
                _clear_projection_pending(workspace, marker)
                return ()
            if current.path != (canonical_state_path_for_task(task) or workspace / key / "task.json"):
                raise ValueError("canonical projection path changed")
        except (OSError, ValueError, TypeError) as exc:
            raise ProjectionFenceUnavailable(f"subagent projection fence unavailable: {type(exc).__name__}") from exc
        if revision != published:
            if workspace_sync is not None:
                workspace_sync(manager, task)
            records = sync_derived_projections(manager, task, task_dir, owner_projection)
            if failed_projection_steps(records):
                return records
            try:
                _record_published_revision(workspace, key, revision)
            except OSError as exc:
                raise ProjectionFenceUnavailable(
                    f"subagent projection watermark not recorded: {type(exc).__name__}") from exc
        _clear_projection_pending(workspace, marker)
    return records


def _projection_marker_exists(workspace: Path, key: str, revision: int) -> bool:
    parts = (PROJECTION_PENDING_DIR_NAME, f"{key}.{revision}")
    return inspect_file_snapshot_beneath(workspace, parts) is not None


def _sync_successor_marker(workspace: Path, key: str, revision: int) -> bool:
    parts = (PROJECTION_PENDING_DIR_NAME, f"{key}.{revision}")
    try:
        descriptor = open_readonly_file_beneath(workspace, parts)
    except FileNotFoundError:
        return False
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    _sync_projection_directory(workspace, parts[:-1])
    _sync_projection_directory(workspace, ())
    return True


def _sync_projection_directory(workspace: Path, parts: tuple[str, ...]) -> None:
    if os.name == "nt":  # Windows 打不开文件夹，没有这一步；登记文件自己已经落盘
        return
    descriptor = open_directory_beneath(workspace, parts)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


# LLM: 登记按 run 分组，每个 run 经 canonical guard 与发表锁（均非阻塞）处理一次：任一被占用说明有提交者或发表者
#   在途，跳过由它完成，并把该 run 的全部登记 (run_id, 版本) 记入 lock_busy，供闩住后的入口点查复核（持有者若没发表
#   就退出，登记仍在而锁已空闲）；run_index 仍有未结提交时让给索引恢复（同计 busy、登记保留，但不记入 lock_busy，由
#   恢复重新武装）；其余同步尚未发表的当前版本。回退后仍有当前版本精确登记时，以该版本重建并重置水位。
#   只撤销版本不高于本次确认水位的登记；
#   run 定位目录、locator 或整个规范运行目录已移除，且没有待恢复的提交时，登记无对象可发表，全部撤销；其它失败保留登记、计入
#   errors，并把该 run 记入 failed；其中可重试的存储/依赖失败（见 _replay_failure_retryable）另记入 retryable，
#   供调度方与永久坏记录区分。
# 函数用途: 收敛 canonical 已提交但派生投影未发表完成的 run，返回重放、跳过、撤销、在途和失败计数。
def replay_pending_projections(
    manager: Any,
    *,
    failed: set[str] | None = None,
    lock_busy: set[tuple[str, int]] | None = None,
    retryable: set[str] | None = None,
) -> dict[str, int]:
    workspace = Path(manager.workspace)
    markers: dict[str, list[tuple[int, str]]] = {}
    for name in pending_projection_names(workspace):
        key, _, raw = name.rpartition(".")
        try:
            validate_opaque_id(key, kind="run_id")
        except OpaqueIdError:
            continue
        if raw.isdigit():
            markers.setdefault(key, []).append((int(raw), name))
    report = {"replayed": 0, "skipped": 0, "cleared": 0, "busy": 0, "errors": 0}
    for key, entries in markers.items():
        newest = max(revision for revision, _ in entries)
        try:
            published, records = _rebuild_published(manager, key, force=False, blocking=False)
        except ProjectionAwaitingIndexRecovery:
            report["busy"] += 1
            continue
        except BlockingIOError:
            report["busy"] += 1
            if lock_busy is not None:
                lock_busy.update((key, revision) for revision, _ in entries)
            continue
        except Exception as exc:  # noqa: BLE001 - 失败保留登记，下次重放再收敛。
            _LOGGER.warning("subagent projection replay failed: %s", type(exc).__name__)
            report["errors"] += 1
            if failed is not None:
                failed.add(key)
            if retryable is not None and _replay_failure_retryable(exc):
                retryable.add(key)
            continue
        if published is None:
            published = newest
        report["replayed" if records else "skipped"] += 1
        for revision, name in entries:
            if revision <= published:
                _clear_projection_pending(workspace, name)
                report["cleared"] += 1
    return report


def try_publish_pending_projection(manager: Any, run_id: str) -> bool:
    """单条 O(1) 非阻塞发表派生投影：锁空闲时即刻发表并清理该版本登记，锁忙或索引恢复中留给后台重放。"""
    workspace = getattr(manager, "workspace", None)
    try:
        key = validate_opaque_id(run_id, kind="run_id")
        published, _ = _rebuild_published(manager, key, force=False, blocking=False)
    except (OpaqueIdError, ProjectionAwaitingIndexRecovery, BlockingIOError):
        return False
    if workspace is not None and published is not None:
        _clear_projection_pending(Path(workspace), f"{key}.{published}")
    return True


# LLM: canonical 已能加载、只是必需投影步骤失败（派生存储写入），或栅栏/加载/索引点查遇到存储 I/O、SQLite 与
#   run_index 暂不可用，都是依赖恢复后可完成的失败；canonical 无法解析或规范化等其它异常是该记录自身的永久损坏。
# 函数用途: 判断一次重放失败是否属于可重试的存储/依赖失败（而非永久坏记录）。
def _replay_failure_retryable(exc: Exception) -> bool:
    return isinstance(exc, (ProjectionStepsFailed, OSError, sqlite3.Error, SubagentRunIndexUnavailable))


# 函数用途: 列出工作区内的待发表登记名，目录缺失为空。
def pending_projection_names(workspace: Path) -> list[str]:
    return list_names_beneath(workspace, (PROJECTION_PENDING_DIR_NAME,))


# LLM: 只点查一条登记、不列目录，供 pending 提交恢复判断恢复出的 canonical 版本是否仍待发表；无法确认时按仍在
#   处理，交给重放列举。
# 函数用途: 判断某 run 某 canonical 版本的待发表登记是否还在。
def projection_pending_noted(workspace: Path, key: str, revision: int) -> bool:
    try:
        os.lstat(Path(workspace) / PROJECTION_PENDING_DIR_NAME / f"{key}.{int(revision or 0)}")
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


# LLM: 闩住的服务复核锁忙登记时用，与 _rebuild_published 同一对原语：锁文件只在仍存在的定位目录下出生（不建目录），
#   只非阻塞试取该 run 的 canonical guard 与发表锁，取得即释放。任一被占用说明仍有存活持有者（提交者或发表者会发表
#   自己的版本，失败时重新武装）；定位目录已移除、两把锁都取得、或试取遇到忙以外的 OSError，都按无存活持有者处理，
#   交给重放（重放已覆盖这些路径）。
# 函数用途: 判断某 run 此刻是否仍有存活的 canonical guard 或发表锁持有者，不阻塞、不重建目录。
def projection_locks_held(workspace: Path, key: str) -> bool:
    workspace = Path(workspace)
    try:
        with ExitStack() as stack:
            if _enter_canonical_guard(stack, workspace, key):
                _enter_publication_lock(stack, workspace, key, blocking=False)
    except BlockingIOError:
        return True
    except OSError:
        return False
    return False


# LLM: 登记只提示“可能未发表”，撤销不刷目录：断电后复现的登记只会多一次幂等重放。
# 函数用途: 撤销一条待发表登记，缺失视为已撤销。
def _clear_projection_pending(workspace: Path, name: str) -> None:
    try:
        (workspace / PROJECTION_PENDING_DIR_NAME / name).unlink(missing_ok=True)
    except OSError as exc:
        _LOGGER.warning("subagent projection pending marker not cleared: %s", type(exc).__name__)


# LLM: 发表锁与水位都在系统定位目录 <workspace>/<run_id>/ 内，随 run 目录一起移除，不另留残余文件。锁文件描述符
#   固定在已存在的定位目录下出生（不走按缺失段补建目录的默认出生），目录已被移除时打开即 FileNotFoundError，
#   因此任何发表与重放路径都不会重建已删除的 run 目录。
# 函数用途: 进入某 run 定位目录下的一把文件锁；定位目录已不存在时返回 False。
def _enter_run_dir_lock(stack: ExitStack, path: Path, *, blocking: bool) -> bool:
    lock_name = f"{path.name}.lock"
    try:
        stack.enter_context(locked_json_path(
            path,
            blocking=blocking,
            birth_commit=lambda _default_birth: open_private_lock_beneath_tightened(path.parent, (lock_name,)),
        ))
    except FileNotFoundError:
        return False
    return True


# 函数用途: 进入某 run 的派生投影发表锁；定位目录已不存在时返回 False。
def _enter_publication_lock(stack: ExitStack, workspace: Path, key: str, *, blocking: bool = True) -> bool:
    return _enter_run_dir_lock(stack, workspace / key / PROJECTION_PUBLICATION_FILE_NAME, blocking=blocking)


# 函数用途: 非阻塞进入某 run 的 canonical guard（与提交者同一把锁），被占用时抛 BlockingIOError，定位目录已不存在时返回 False。
def _enter_canonical_guard(stack: ExitStack, workspace: Path, key: str) -> bool:
    from .service import _canonical_state_guard_path

    return _enter_run_dir_lock(stack, _canonical_state_guard_path(workspace, SimpleNamespace(id=key)), blocking=False)


# 函数用途: 判断该 run 的定位目录仍在且 run_index 还有它的未结提交（canonical 已写、索引待恢复）。
def _awaiting_index_recovery(manager: Any, workspace: Path, key: str) -> bool:
    run_index = getattr(getattr(manager, "persistence", None), "run_index", None)
    if run_index is None:
        return False
    return (workspace / key).is_dir() and run_index.pending_record(key) is not None


def _read_canonical_snapshot(workspace: Path, key: str) -> _CanonicalProjectionSnapshot | None:
    # 从当前定位读规范记录，延迟快照可能仍指向已更换的物理位置。
    path = workspace / key / "task.json"
    try:
        payload = _read_projection_json(workspace, (key, "task.json"), MAX_PROJECTION_STATE_CHECK_BYTES)
    except FileNotFoundError:
        return None
    if payload is None:
        return None
    if is_agent_state_locator(payload):
        if payload.get("run_id") != key:
            raise ValueError("canonical projection locator identity unavailable")
        root = Path(str(payload.get("task_workspace_dir") or ""))
        run_workspace = Path(str(payload.get("agent_run_workspace_dir") or "").strip())
        if not root.is_absolute() or root == Path(root.anchor) or ".." in root.parts:
            raise ValueError("canonical projection locator workspace unavailable")
        if ".." in run_workspace.parts or not run_workspace.is_relative_to(root):
            raise ValueError("canonical projection locator route unavailable")
        path = run_workspace / CANONICAL_STATE_FILENAME
        # 保留原路径组件，由 no-follow 读链确认每一级仍在该工作区内。
        parts = path.relative_to(root).parts
        try:
            payload = _read_projection_json(root, parts, MAX_PROJECTION_STATE_CHECK_BYTES)
        except FileNotFoundError:
            payload = None
        if payload is None:
            try:
                descriptor = open_directory_beneath(root, parts[:-1])
            except FileNotFoundError:
                return None
            os.close(descriptor)
            raise ValueError("canonical projection state unavailable")
        if str(payload.get("agent_run_workspace_dir") or "").strip() != str(path.parent):
            raise ValueError("canonical projection state path mismatch")
    revision = payload.get("state_revision", 0)
    if payload.get("id") != key or type(revision) is not int or revision < 0:
        raise ValueError("canonical projection identity or revision unavailable")
    return _CanonicalProjectionSnapshot(path, revision, payload)


def _read_projection_json(root: Path, parts: tuple[str, ...], max_bytes: int) -> dict[str, Any] | None:
    snapshot = read_bytes_snapshot_beneath(root, parts, max_bytes=max_bytes)
    if snapshot is None:
        return None
    payload = decode_json_document(snapshot.content)
    if not isinstance(payload, dict):
        raise ValueError("projection fence record must be a JSON object")
    return payload


# LLM: 水位缺失或损坏按 0 处理：只会多发表一次，不会把较新的版本当成已发表而跳过。
# 函数用途: 读取某 run 派生投影已发表到的 canonical 版本。
def _published_revision(workspace: Path, key: str) -> int:
    try:
        payload = _read_projection_json(workspace, (key, PROJECTION_PUBLICATION_FILE_NAME),
                                        MAX_PROJECTION_WATERMARK_CHECK_BYTES)
    except ValueError:
        return 0
    value = payload.get("published_revision") if payload is not None else None
    return value if type(value) is int and value > 0 else 0


# LLM: 水位只用于栅栏，丢失只导致重复发表，因此不刷盘；只写入已存在的定位目录，目录已被移除时不写也不重建。
# 函数用途: 调用方持发表锁时原子替换某 run 的已发表水位。
def _record_published_revision(workspace: Path, key: str, revision: int) -> None:
    payload = {"published_revision": int(revision), "schema_version": "subagent_projection_publication.v1"}
    try:
        write_text_atomic_beneath(workspace / key, (PROJECTION_PUBLICATION_FILE_NAME,),
                                  json.dumps(payload, sort_keys=True) + "\n", durable=False)
    except FileNotFoundError:
        return


def _write_status_report(task: SubAgentTask) -> None:
    if not task.status_report_json:
        return
    write_private_json_file_atomic(Path(task.status_report_json), asdict(task.latest_status_report))


def render_thought_markdown(task: SubAgentTask) -> str:
    return (
        "# Thought\n\n"
        f"{task.thought}\n\n"
        "## Plan\n"
        + "\n".join(f"- {item}" for item in task.plan)
        + "\n\n"
        "## Capability Boundary\n"
        f"- Agent: {task.agent_name}\n"
        f"- Role: {task.role}\n"
        f"- Owner: {task.owner or 'none'}\n"
        f"- Supervisor: {task.supervisor or 'none'}\n"
        f"- Final owner: {task.final_owner or 'none'}\n"
        f"- Parent: {task.parent_id or 'none'}\n"
        f"- Depth: {task.depth}\n"
        f"- Allowed skills: {', '.join(task.allowed_skills) or 'none'}\n"
        f"- Allowed tools: {', '.join(task.allowed_tools) or 'none'}\n\n"
        "## Write Boundary\n"
        f"- Task dir: {task.task_dir}\n"
        f"- Allowed write roots: {', '.join(task.allowed_write_roots) or 'none'}\n"
        f"- Forbidden write roots: {', '.join(task.forbidden_write_roots) or 'none'}\n\n"
        "## Acceptance Checks\n"
        + "\n".join(f"- {item}" for item in task.acceptance_checks or ["未设置"])
        + "\n\n"
        "## Evidence\n"
        + "\n".join(f"- [{item.kind}] {item.summary}" for item in task.evidence or [])
        + ("\n" if task.evidence else "- 暂无\n")
    )


# LLM: task/thread仍为权威，过期终态只保留轻量task_registry，不刷新全文或控制面派生快照时间。
# 函数用途: 在30天准入内刷新子代理SQLite投影，始终保留任务注册。
def _sync_local_store_projection(manager: Any, task: SubAgentTask) -> None:
    if not manager.local_store:
        return
    try:
        if not _task_projection_expired(task):
            sync_subagent_control_plane_projection(
                manager.local_store,
                task,
                getattr(manager, "conversation_store", None),
            )
    finally:
        # 全文或控制面同步失败也要保留原轻量注册；同一版本仍由原发表锁负责。
        manager.local_store.task_registry.register_task(
            task_id=task.id,
            session_id=task.root_id,
            user_id=task.owner or "",
            status=task.status,
            goal=task.goal,
        )


# LLM: 原task顶层与attributes沿LocalStore同一有界scope检查；明示delivery/consume/callback欠账也不能跳过。
# 函数用途: 判断全文是否过期，保留嵌套通知/收口事实，不将待处理任务误当历史归档。
def _task_projection_expired(task, *, now: float | None = None):
    names = ("status", "ended_at", "updated_at", "completed_at", "created_at", "runtime_closeout_pending",
             "completion_notice_pending", "notification_pending", "wake_pending", "pending_closeout", "closeout_pending",
             "notify_pending", "completion_delivery_pending", "pending_completion_notification", "closeout_status",
             "notification_status", "completion_notification_status", "completion_delivery_status", "completion_notified",
             "parent_notified", "delivery_pending", "consume_pending", "callback_pending", "attributes", "metadata",
             "conversation_runtime", "closeout", "notification", "wake", "scope")
    # 缺失字段不补None；真实声明的None通知状态仍按共享规则保守保留。
    missing = object()
    payload = {name: value for name in names if (value := getattr(task, name, missing)) is not missing}
    if any(scope.get(key) for scope in derived_metadata_scopes(payload)
           for key in ("delivery_pending", "consume_pending", "callback_pending")):
        return False
    current = time.time() if now is None else float(now)
    return derived_terminal_expired(payload, current - DERIVED_RECORD_TTL_SECONDS)


def _write_owner_agent_projection(manager: Any, task: SubAgentTask, projection: dict[str, Any]) -> None:
    owner_home = str(getattr(manager, "owner_home_dir", "") or "").strip()
    if not owner_home:
        return
    root = Path(owner_home) / "agents" / task.id
    root.mkdir(parents=True, exist_ok=True)
    write_private_json_file_atomic(root / "state.json", projection)
    from ....local_storage.owner_read_index import note_pending_projection_dirty

    note_pending_projection_dirty(owner_home, "wake", task.id)
    refs = {
        "schema_version": "owner-agent-projection.v1",
        "run_id": task.id,
        "owner_id": task.owner,
        "task_workspace_dir": task.task_workspace_dir,
        "agent_run_workspace_dir": task.agent_run_workspace_dir,
        "final_report": task.agent_run_final_report_md,
        "output_json": task.output_json,
        "runner_result": task.runner_result_json,
        "result_file": task.runner_result_file,
        "artifact_refs": list(getattr(task, "artifact_refs", []) or []),
        "updated_at": task.updated_at,
    }
    write_private_json_file_atomic(root / "refs.json", refs)


# LLM: A descendant owns only its run/agent projections. A standalone manager
# root (id == root_id) may seed its own task row, but child goals/statuses must
# never race to overwrite the shared parent task's title or lifecycle. Index
# write errors propagate so the projection step is recorded as failed and replayed.
# 函数用途: 登记子代理运行和代理引用；只有独立根运行才登记自己的任务行。
def register_owner_runtime_indexes(manager: Any, task: SubAgentTask) -> None:
    home_paths = getattr(manager, "home_paths", None)
    if home_paths is None or not str(getattr(home_paths, "owner_home_dir", "") or "").strip():
        return
    owner_id = str(getattr(home_paths, "owner_id", "") or task.owner or getattr(manager, "owner_id", "") or "")
    task_id = str(task.root_id or task.id)
    task_path = str(getattr(task, "task_workspace_dir", "") or "").strip()
    run_path = str(getattr(task, "agent_run_workspace_dir", "") or task.task_dir or "").strip()
    if task.id == task_id and task_path:
        register_task_ref(
            home_paths,
            TaskIndexRef(
                owner_id=owner_id,
                task_id=task_id,
                task_path=task_path,
                status=task.status,
                title=task.goal,
            ),
        )
    if run_path:
        register_run_ref(
            home_paths,
            RunIndexRef(
                owner_id=owner_id,
                run_id=task.id,
                task_id=task_id,
                run_path=run_path,
                status=task.status,
            ),
        )
    register_agent_ref(
        home_paths,
        AgentIndexRef(
            owner_id=owner_id,
            agent_id=task.id,
            task_id=task_id,
            run_path=run_path,
            status=task.status,
        ),
    )


def _append_projection_ledger(task_dir: Path, records: list[ProjectionRecord]) -> None:
    lines = _projection_ledger_lines(records)
    if not lines:
        return
    _append_jsonl_lines(task_dir / "projection_ledger.jsonl", lines)


def _projection_ledger_lines(records: list[ProjectionRecord]) -> list[str]:
    return [json.dumps(record.to_dict(), ensure_ascii=False, sort_keys=True) for record in records]


# LLM: 双层同路径锁覆盖读取/合并/原子替换，deque有界；nofollow读取与0600私有替换保留原权限边界。
# 函数用途: 滚动保留投影台账最后2000行，超大旧文件也不全量载入内存。
def _append_jsonl_lines(path: Path, lines: list[str]) -> None:
    try:
        with locked_json_path(path):
            retained = _projection_ledger_tail(path)
            retained.extend(f"{line}\n" for line in lines)
            write_private_text_file_atomic_unlocked(path, "".join(retained))
    except OSError:
        return


# LLM: 只保留尾部行，缺文件为空；拒绝链接，不让旧坏UTF8阻断可重建诊断投影。
# 函数用途: 流式读取有界投影台账尾部。
def _projection_ledger_tail(path):
    try:
        descriptor = open_readonly_file_beneath(path.parent, (path.name,))
    except FileNotFoundError:
        return deque(maxlen=MAX_PROJECTION_LEDGER_LINE_COUNT)
    with os.fdopen(descriptor, "r", encoding="utf-8", errors="replace") as handle:
        return deque(handle, maxlen=MAX_PROJECTION_LEDGER_LINE_COUNT)


def _write_projection_warnings(task_dir: Path, records: list[ProjectionRecord]) -> None:
    path = task_dir / "projection_warnings.json"
    warnings = [
        {
            "step": record.step,
            "error_type": record.error_type,
            "message": record.message,
        }
        for record in records
        if record.status == TOOL_STATUS_FAILED
    ]
    if not warnings:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return
    try:
        write_private_json_file_atomic(
            path,
            {
                "schema_version": "subagent_projection_warnings.v1",
                "warnings": warnings,
                "updated_at": time.time(),
            },
        )
    except OSError:
        return
