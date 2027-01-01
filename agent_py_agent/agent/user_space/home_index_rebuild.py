
from __future__ import annotations

import json
import os
import sqlite3
import stat
import zlib
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from ..common import cache_freshness, step_looks
from ..common.cleanup_calendar import DAY_SECONDS
from ..common.json_io import locked_json_path, read_json_object_report, runtime_error_report
from ..common.nofollow_fs import (
    ManagedFileReadLimitExceeded,
    read_bytes_beneath,
    regular_file_exists_beneath,
)
from ..common.path_segments import safe_path_segment
from ..contracts.protocol_status import SUBAGENT_TASK_STATUSES, SUBAGENT_TERMINAL_STATUSES
from ..memory_store.retention_scan_budget import RETENTION_SCAN_SLICE_MS
from . import home_indexes
from .home_indexes import (
    AgentIndexRef,
    RunIndexRef,
    TaskIndexRef,
    replace_home_index_snapshots,
)
from .home_layout import MyAgentHomePaths
from .home_runtime_query import _state_with_workspace_identity
from .local_user_store import LocalUserStore
from .owner_resolver import OwnerHomeResult, OwnerIdentity, resolve_owner_home

# measured: 210 和 2100 条终态在日期戳未变时连续七天漏查，按约定把全量复核分摊到七天。
_WORKSPACE_REVIEW_DAYS = 7
# 整天的目录都被清理收走了的记号。它不再变，不跟着上级目录每天重查，也不必每周复核。
_CLEARED_DAY = json.dumps(("weekly", "cleared"))


@dataclass(frozen=True)
class HomeIndexRebuildResult:
    applied: bool
    owners: tuple[OwnerHomeResult, ...]
    task_refs: tuple[TaskIndexRef, ...]
    run_refs: tuple[RunIndexRef, ...]
    agent_refs: tuple[AgentIndexRef, ...]
    load_errors: tuple[dict[str, object], ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "applied": self.applied,
            "owner_count": len(self.owners),
            "task_count": len(self.task_refs),
            "run_count": len(self.run_refs),
            "agent_count": len(self.agent_refs),
            "owners": [
                {
                    "owner_id": owner.owner_id,
                    "provider": owner.identity.provider,
                    "owner_kind": owner.identity.owner_kind,
                    "owner_home": str(owner.home_dir),
                }
                for owner in self.owners
            ],
            "tasks": [_task_ref_dict(ref) for ref in self.task_refs],
            "runs": [_run_ref_dict(ref) for ref in self.run_refs],
            "agents": [_agent_ref_dict(ref) for ref in self.agent_refs],
            "load_errors": list(self.load_errors),
        }


# LLM: Dry-run only scans canonical owner homes. Apply atomically replaces the
# disposable global projections instead of appending another copy of every ref.
# 函数用途: 从真实用户目录重建全局索引；应用时会把膨胀旧索引压成当前状态快照。
def rebuild_home_indexes(home: MyAgentHomePaths, *, apply: bool = False) -> HomeIndexRebuildResult:
    source_paths = (home.global_index_owners_jsonl, home.global_index_active_tasks_jsonl,
                    home.global_index_active_runs_jsonl, home.global_index_active_agents_jsonl)
    source_stamps = {str(path): _index_source_stamp(path) for path in source_paths}
    owners = tuple(_owner_records(home))
    task_refs: list[TaskIndexRef] = []
    run_refs: list[RunIndexRef] = []
    agent_refs: list[AgentIndexRef] = []
    load_errors: list[dict[str, object]] = []
    for owner in owners:
        task_states = _task_state_reports_for_owner(owner, load_errors=load_errors)
        task_refs.extend(_task_refs_for_owner(owner, task_states))
        run_refs.extend(_run_refs_for_owner(owner, task_states))
        agent_report = _agent_refs_for_owner(owner)
        agent_refs.extend(agent_report.refs)
        load_errors.extend(error for _path, _payload, error in task_states if error is not None)
        load_errors.extend(agent_report.load_errors)
    result = HomeIndexRebuildResult(
        applied=bool(apply and not load_errors),
        owners=owners,
        task_refs=tuple(task_refs),
        run_refs=tuple(run_refs),
        agent_refs=tuple(agent_refs),
        load_errors=tuple(load_errors),
    )
    if apply and not load_errors:
        replace_home_index_snapshots(
            home,
            owners=owners,
            task_refs=tuple(task_refs),
            run_refs=tuple(run_refs),
            agent_refs=tuple(agent_refs),
            expected_source_stamps=source_stamps,
        )
    return result


def _owner_records(home: MyAgentHomePaths) -> list[OwnerHomeResult]:
    records: list[OwnerHomeResult] = []
    records.extend(_local_owner_records(home))
    providers = home.owners_dir / "providers"
    if providers.exists():
        for provider_dir in sorted(path for path in providers.iterdir() if path.is_dir()):
            records.extend(_provider_owner_records(provider_dir))
    return records


# LLM: 只枚举已有本地目录；普通用户用原Store的local/user路径投影，不经旧provider回退、不物化账号。
# 函数用途: 以真实local用户目录与规范身份重建owner索引。
def _local_owner_records(home: MyAgentHomePaths) -> list[OwnerHomeResult]:
    if not home.local_owners_dir.exists():
        return []
    records = []
    for owner_dir in sorted(path for path in home.local_owners_dir.iterdir() if path.is_dir()):
        owner_name = owner_dir.name
        owner = (resolve_owner_home(home.root, OwnerIdentity.local_main()) if owner_name == "main"
                 else LocalUserStore(home.root).owner_home(owner_name))
        records.append(owner)
    return records


def _provider_owner_records(provider_dir: Path) -> list[OwnerHomeResult]:
    records: list[OwnerHomeResult] = []
    root = provider_dir.parents[2]
    provider = provider_dir.name
    for kind_dir, owner_kind in ((provider_dir / "users", "user"), (provider_dir / "groups", "group")):
        if not kind_dir.exists():
            continue
        for owner_dir in sorted(path for path in kind_dir.iterdir() if path.is_dir()):
            identity = (
                OwnerIdentity.provider_user(provider, owner_dir.name)
                if owner_kind == "user"
                else OwnerIdentity.provider_group(provider, owner_dir.name)
            )
            records.append(resolve_owner_home(root, identity))
    return records


@dataclass(frozen=True)
class _AgentRefsReport:
    refs: list[AgentIndexRef]
    load_errors: list[dict[str, object]]


def _task_state_reports_for_owner(
    owner: OwnerHomeResult, *, load_errors: list[dict[str, object]] | None = None,
) -> list[tuple[Path, dict[str, Any], dict[str, object] | None]]:
    from .home_runtime_query import _packed_run_sources

    paths = _task_state_paths(owner, load_errors)
    packed = _packed_run_sources(paths)
    return [_task_state_report(path, packed) for path in paths]


def _task_state_report(path: Path, packed=None) -> tuple[Path, dict[str, Any], dict[str, object] | None]:
    from . import RunFileSource

    _, state, state_error = _read_json_report(RunFileSource(path, packed), context="home_index_rebuild.task_state")
    state_path = path
    _workspace_path, workspace, workspace_error = _read_json_report(
        RunFileSource(path.parent / "run_workspace.json", packed),
        context="home_index_rebuild.run_workspace",
    )
    payload = _state_with_workspace_identity(state, workspace)
    return state_path, payload, state_error or workspace_error


def _task_refs_for_owner(
    owner: OwnerHomeResult,
    state_reports: list[tuple[Path, dict[str, Any], dict[str, object] | None]],
) -> list[TaskIndexRef]:
    refs: list[TaskIndexRef] = []
    for state_path, payload, load_error in state_reports:
        task_id = str(payload.get("task_id") or state_path.parents[1].name)
        refs.append(
            TaskIndexRef(
                owner_id=owner.owner_id,
                task_id=task_id,
                task_path=state_path.parents[1],
                status="UNKNOWN" if load_error else str(payload.get("status") or "active"),
                title=str(payload.get("task_name") or task_id),
            )
        )
    return refs


def _run_refs_for_owner(
    owner: OwnerHomeResult,
    state_reports: list[tuple[Path, dict[str, Any], dict[str, object] | None]],
) -> list[RunIndexRef]:
    refs: list[RunIndexRef] = []
    for state_path, payload, load_error in state_reports:
        run_id = str(payload.get("run_id") or "")
        if not run_id:
            continue
        task_id = str(payload.get("task_id") or state_path.parents[1].name)
        refs.append(
            RunIndexRef(
                owner_id=owner.owner_id,
                run_id=run_id,
                task_id=task_id,
                run_path=state_path.parent,
                status="UNKNOWN" if load_error else str(payload.get("status") or "active"),
            )
        )
    return refs


def _agent_refs_for_owner(owner: OwnerHomeResult) -> _AgentRefsReport:
    refs: list[AgentIndexRef] = []
    load_errors: list[dict[str, object]] = []
    agents_root = owner.home_dir / "agents"
    for state_path in sorted(agents_root.glob("*/state.json")):
        _path, payload, load_error = _read_json_report(state_path, context="home_index_rebuild.agent_state")
        if load_error:
            load_errors.append(load_error)
        agent_id = str(payload.get("id") or payload.get("agent_id") or state_path.parent.name)
        task_id = str(payload.get("task_id") or "")
        refs.append(
            AgentIndexRef(
                owner_id=owner.owner_id,
                agent_id=agent_id,
                task_id=task_id,
                run_path=state_path.parent,
                status="UNKNOWN" if load_error else str(payload.get("status") or "active"),
            )
        )
    return _AgentRefsReport(refs, load_errors)


# LLM: 索引是可重建投影；新 runs 与存量 tasks 的宿主 state.json 都保留，用户项目内容不用于判断状态。
# 函数用途: 重建运行索引时同时读取当前归档和升级前的记录，不搬动用户文件。
def _task_state_paths(owner: OwnerHomeResult, load_errors: list[dict[str, object]] | None) -> list[Path]:
    from . import packed_run_state_paths

    loose = {path for root in ("runs", "tasks") for path in (owner.home_dir / root).glob("*/*/work/state.json")}
    try:
        # 本版整目录打包的运行原目录已退役：同一路径照样重建索引，状态从月段读（run_dir_pack）。
        loose.update(packed_run_state_paths(owner.home_dir, None, loose))
    except OSError as exc:
        if load_errors is None:
            raise
        error = runtime_error_report(exc, context="home_index_rebuild.packed_runs")
        load_errors.append({**error, "owner_id": owner.owner_id, "path": str(owner.home_dir / "runs")})
    return sorted(loose)


def _read_json_report(path: Path, *, context: str) -> tuple[Path, dict[str, Any], dict[str, object] | None]:
    report = read_json_object_report(path, context=context)
    return path, report.payload, report.load_error


def _task_ref_dict(ref: TaskIndexRef) -> dict[str, object]:
    return {
        "owner_id": ref.owner_id,
        "task_id": ref.task_id,
        "task_path": str(ref.task_path),
        "status": ref.status,
        "title": ref.title,
    }


def _run_ref_dict(ref: RunIndexRef) -> dict[str, object]:
    return {
        "owner_id": ref.owner_id,
        "run_id": ref.run_id,
        "task_id": ref.task_id,
        "run_path": str(ref.run_path),
        "status": ref.status,
    }


def _agent_ref_dict(ref: AgentIndexRef) -> dict[str, object]:
    return {
        "owner_id": ref.owner_id,
        "agent_id": ref.agent_id,
        "task_id": ref.task_id,
        "run_path": str(ref.run_path),
        "status": ref.status,
    }


__all__ = ["HomeIndexRebuildResult", "rebuild_home_indexes"]

# measured: 12-22 本机 1,142 个用户，两份共享索引共 142 MB。逐行解析每人每天 1.84 秒、分 61 拍；按 256 KB 一块找，0.05 秒、一两拍。
_FOREIGN_ROWS_BLOCK_BYTES = 262144


class _UnsafeIndexSource(OSError):
    """共享索引不是独占的普通文件。"""


# 函数用途: 手动预览、旧游标和日维护在读取前用同一口径拒绝链接，避免把固定链接当作不断换代。
@contextmanager
def _open_index_source(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise _UnsafeIndexSource(path)
    with path.open("rb") as source:
        opened = os.fstat(source.fileno())
        if (info.st_dev, info.st_ino) != (opened.st_dev, opened.st_ino) or opened.st_nlink != 1:
            raise EOFError("index changed before open")
        yield source, opened


@dataclass(frozen=True)
class _WorkspaceSource:
    path: Path
    helper: bool


# 函数用途: 任务指向工作区，运行直接指向状态所在目录。按写端层级区分主运行和子运行。
def _workspace_source(owner_root, phase, row):
    directory = Path(row["task_path" if phase == 0 else "run_path"])
    parts = directory.relative_to(owner_root).parts
    if not parts or ".." in parts or "\x00" in str(directory):
        raise ValueError("invalid_workspace_path")
    if phase == 0:
        return _WorkspaceSource(directory / "work" / "state.json", False)
    helper = parts[-3:-1] == ("work", "agents")
    if helper:
        run_id = row["run_id"]
        if (len(parts) < 4 or not isinstance(run_id, str) or not run_id
                or directory.name != safe_path_segment(run_id, default="task", replacement="_")):
            raise ValueError("invalid_helper_run_path")
    elif len(parts) < 2 or directory.name != "work":
        raise ValueError("invalid_primary_run_path")
    return _WorkspaceSource(directory / "state.json", helper)


# 函数用途: 复用子运行写者的状态锁。锁内原件必须与刚核验身份、状态的字节一致，只发布本次运行。
def _publish_helper_run(home, path, expected, ref):
    parts = path.relative_to(home.root).parts
    if not regular_file_exists_beneath(home.root, parts):
        return {"status": "protected", "code": "RUN_STATE_MISSING_OR_UNSAFE"}
    with locked_json_path(path):
        try:
            current = read_bytes_beneath(home.root, parts, max_bytes=len(expected))
        except ManagedFileReadLimitExceeded:
            return {"status": "protected", "code": "RUN_STATE_GREW"}
        if current != expected:
            return {"status": "protected", "code": "RUN_STATE_CHANGED"}
        home_indexes.register_run_ref(home, ref)
        return {"status": "published"}


# 函数用途: 手动对账和日维护共用身份、状态及写门。只为已一致的规范终态签收，发布的新行留给字节游标。
def _check_workspace(scoped, phase, row, location, state_raw, budget, result, apply, commit_transition):
    from ..runtime_db.operations import AGENT_RUN_TERMINAL_STATUSES
    from .home_indexes import publish_workspace_refs, workspace_index_statuses

    if state_raw is None:
        raise FileNotFoundError(location.path)
    result["bytes"] += len(state_raw)
    state = json.loads(state_raw)
    if (not isinstance(state, dict) or not state.get("task_id") or state["task_id"] != row.get("task_id")
            or (state.get("owner_id") and state["owner_id"] != scoped.owner_id)):
        raise ValueError("canonical_task_identity_mismatch")
    if location.helper:
        run_id = row["run_id"]
        if (not isinstance(state["task_id"], str) or state.get("run_id") != run_id
                or ("root_task_id" in state and state["root_task_id"] != state["task_id"])
                or ("owner_id" in state and state["owner_id"] != scoped.owner_id)):
            raise ValueError("canonical_helper_identity_mismatch")
        desired = state["status"]
        if desired not in SUBAGENT_TASK_STATUSES:
            raise ValueError("canonical_helper_status_unknown")
        if row.get("status") == desired:
            return desired in SUBAGENT_TERMINAL_STATUSES
    else:
        run_id = str(state.get("primary_run_id") or state.get("run_id") or "")
        if phase == 1 and row.get("run_id") != run_id:
            result["protected"] += 1
            return False
        statuses = workspace_index_statuses(state, run_id)
        desired = statuses[phase]
        if desired == "unknown" or not run_id:
            raise ValueError("canonical_status_or_run_unknown")
        if str(row.get("status") or "").lower() == desired:
            return all(value in AGENT_RUN_TERMINAL_STATUSES for value in statuses)
    result["repaired"] += 1
    if apply:
        if budget.max_bytes is not None and result["bytes"] + len(state_raw) > budget.max_bytes:
            result["unknown"] += 1
            return False
        result["bytes"] += len(state_raw)

        # 函数用途: 持原状态锁重核运行代次后才发布，打包后缺少散件不重建目录。
        def operation():
            if location.helper:
                ref = RunIndexRef(scoped.owner_id, run_id, state["task_id"], location.path.parent, desired)
                return _publish_helper_run(scoped, location.path, state_raw, ref)
            return publish_workspace_refs(
                scoped, task_id=state["task_id"], run_id=run_id, root=location.path.parents[1],
                title=str(state.get("task_name") or row.get("title") or state["task_id"]), max_bytes=len(state_raw),
            )

        prior_effect = result["effect_outcome"]
        result["effect_outcome"] = "unknown"
        receipt = commit_transition(operation) if commit_transition else operation()
        if receipt.get("status") == "published":
            result["effect_outcome"] = "applied"
        else:
            result["effect_outcome"] = prior_effect
            result["protected"] += 1
    return False


def reconcile_home_index_page(home, *, owner_id: str, apply: bool = False,
                              cursor: str = "", limit: int | None = None,
                              config=None, budget=None, commit_transition=None) -> dict[str, object]:
    """按原索引字节游标校正位置引用；未覆盖、坏状态均不构成删除证明。"""
    import time
    from dataclasses import replace

    from .storage_lanes import StorageLaneBudget

    result = dict(owner_id=owner_id, items=0, bytes=0, repaired=0, protected=0,
                  unknown=0, errors=[], next_cursor="", partial=True, effect_outcome="not_started")
    parts = Path(owner_id).parts
    if (not owner_id or Path(owner_id).is_absolute() or '..' in parts
            or not ((len(parts) == 2 and parts[0] == 'local')
                    or (len(parts) == 4 and parts[0] == 'providers' and parts[2] in ('users', 'groups')))):
        result['errors'] = [{'code': 'INVALID_OWNER_ID'}]
        return result
    owner_root = home.root / 'owners' / owner_id
    scoped = replace(home, owner_id=owner_id)
    if budget is None:
        budget = StorageLaneBudget(
            getattr(config, 'retention_scan_slice_entries', 128),
            getattr(config, 'retention_scan_slice_bytes', 8388608),
            time.monotonic() + getattr(config, 'retention_scan_slice_ms', RETENTION_SCAN_SLICE_MS) / 1000,
        )
    cap = min(limit or budget.max_items or 128, budget.max_items or 128)
    try:
        progress = json.loads(cursor) if cursor else {'owner': owner_id, 'phase': 0, 'offset': 0}
        if progress.get('owner') != owner_id:
            raise ValueError('owner_cursor_mismatch')
        phase = int(progress['phase'])
        offset = int(progress['offset'])
        if phase not in (0, 1) or offset < 0:
            raise ValueError('invalid_cursor_boundary')
    except (ValueError, TypeError, KeyError):
        result['errors'] = [{'code': 'INVALID_INDEX_CURSOR'}]
        return result
    paths = (home.global_index_active_tasks_jsonl, home.global_index_active_runs_jsonl)
    # 写入方用 json.dumps(ensure_ascii=False)，纯 ASCII 的 owner_id 在行里就是这串字节；别的写法认不准，空串表示逐行看。
    own_id = json.dumps(owner_id).encode() if owner_id.isascii() else b''
    # 条数上限只计本 owner 的行（以及跨页丢弃的超长行、撕裂尾行）。其它 owner 的行整块越过，只受时间片约束，不计条数和字节。
    # 预算只在本页已前进至少一行后生效；否则时间片在首行前耗尽会让同一游标永远原样返回。
    advanced = 0

    def spent():
        return bool(advanced) and budget.exhausted(result['items'], result['bytes'])

    while phase < len(paths) and result['items'] < cap and not spent():
        path = paths[phase]
        try:
            with _open_index_source(path) as (source, st):
                stamp = source.fileno()
                identity = [st.st_dev, st.st_ino]
                saved_end = progress.get('end')
                if (progress.get('identity') and progress['identity'] != identity) or st.st_size < offset or (
                    saved_end is not None and st.st_size < int(saved_end)
                ):
                    if len(result['errors']) < 16:
                        result['errors'].append({'code': 'INDEX_SOURCE_CHANGED'})
                    offset = 0
                    progress = {'owner': owner_id, 'phase': phase, 'offset': 0}
                end = int(progress.get('end', st.st_size))
                source.seek(offset)
                block, block_at = b'', 0
                while offset < end and result['items'] < cap and not spent():
                    if own_id and not progress.get('discard'):
                        if not block_at <= offset < block_at + len(block):
                            source.seek(offset)
                            block, block_at = source.read(min(_FOREIGN_ROWS_BLOCK_BYTES, end - offset)), offset
                        at = offset - block_at
                        own = block.find(own_id, at)
                        own_row = block.rfind(b'\n', at, own if own >= 0 else len(block)) + 1
                        if own < 0 and at and not own_row:
                            block = b''  # 块尾只剩半行：从这一行的行首重新读一块。
                            continue
                        offset = block_at + max(at, own_row)
                        source.seek(offset)
                        if own < 0 and own_row:
                            advanced += 1
                            continue
                    remaining = (budget.max_bytes - result['bytes']) if budget.max_bytes is not None else 8388608
                    read_limit = max(1, min(remaining, end - offset))
                    raw = source.readline(read_limit)
                    result['bytes'] += len(raw)
                    if not raw.endswith(b'\n') and len(raw) < read_limit:
                        if len(result['errors']) < 16:
                            result['errors'].append({'code': 'INDEX_SOURCE_CHANGED'})
                        new_size = os.fstat(stamp).st_size
                        end = len(raw) if offset == 0 and new_size >= end else new_size
                        offset, block = 0, b''
                        progress = {'owner': owner_id, 'phase': phase, 'offset': 0}
                        source.seek(0)
                        continue
                    if progress.get('discard'):
                        # 上页遇到超整页预算的单行：只丢弃到下一个换行，不解析、不当删除证明。
                        offset += len(raw)
                        advanced += 1
                        result['items'] += 1
                        if raw.endswith(b'\n'):
                            progress = {key: value for key, value in progress.items() if key != 'discard'}
                        continue
                    if not raw or not raw.endswith(b'\n'):
                        if raw and offset + len(raw) >= end:
                            # 冻结 end 处没有换行的尾行（撕裂写或写入中）：越过它，留给下一轮新游标重读。
                            code, offset = 'INDEX_TAIL_INCOMPLETE', end
                        elif advanced == 0:
                            # 单行超过整页字节预算：跨页丢弃到换行，保证游标前进。
                            code, offset = 'INDEX_ROW_EXCEEDS_SLICE', offset + len(raw)
                            progress = dict(progress, discard=True)
                        else:
                            break  # 本页剩余字节不够读完下一行；下页从同一偏移继续，不算错误。
                        advanced += 1
                        result['items'] += 1
                        result['unknown'] += 1
                        if len(result['errors']) < 16:
                            result['errors'].append({'code': code, 'phase': phase, 'offset': offset})
                        continue
                    offset = source.tell()
                    advanced += 1
                    try:
                        row = json.loads(raw)
                        if row.get('owner_id') != owner_id:
                            continue
                        result['items'] += 1
                        location = _workspace_source(owner_root, phase, row)
                        remaining = (budget.max_bytes - result['bytes']) if budget.max_bytes is not None else 8388608
                        state_raw = read_bytes_beneath(
                            home.root, location.path.relative_to(home.root).parts, max_bytes=remaining,
                        )
                        _check_workspace(scoped, phase, row, location, state_raw, budget, result, apply, commit_transition)
                    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
                        result['unknown'] += 1
                        if len(result['errors']) < 16:
                            result['errors'].append({'code': 'CANONICAL_INDEX_SOURCE_UNAVAILABLE', 'reason': type(exc).__name__})
                # 推进游标或阶段前用已持有的 FD 再 fstat：缓冲已预取整页时同 inode 截短不会碰到真实 EOF；
                #   快照发布器原子替换已发布文件时旧 FD 仍指向旧 inode，所以还要核对已发布路径的当前身份。
                # 截短或身份不符走原 INDEX_SOURCE_CHANGED，回偏移 0 重新打开幂等重读（不读旧缓冲）；完成只凭这份同身份证明。
                if _held_source_changed(stamp, identity, end, published=path):
                    if len(result['errors']) < 16:
                        result['errors'].append({'code': 'INDEX_SOURCE_CHANGED'})
                    offset = 0
                    progress = {'owner': owner_id, 'phase': phase, 'offset': 0}
                    continue
                progress = dict(owner=owner_id, phase=phase, offset=offset, identity=identity, end=end,
                                **({'discard': True} if progress.get('discard') else {}))
                if offset < end:
                    break
        # keep: 打开期间来源换代，记录错误并交回起点，不在旧文件上推进。
        except EOFError:
            if len(result['errors']) < 16:
                result['errors'].append({'code': 'INDEX_SOURCE_CHANGED'})
            progress = {'owner': owner_id, 'phase': phase, 'offset': 0}
            break
        # keep: 链接不读取也不改写，错误单列，本轮可继续核对另一份正常的共享索引。
        except _UnsafeIndexSource:
            result['unknown'] += 1
            if len(result['errors']) < 16:
                result['errors'].append({'code': 'INDEX_SOURCE_UNSAFE', 'phase': phase})
        except FileNotFoundError:
            result['unknown'] += 1
            if len(result['errors']) < 16:
                result['errors'].append({'code': 'INDEX_SOURCE_MISSING'})
        except OSError as exc:
            result['errors'].append({'code': 'INDEX_SOURCE_UNREADABLE', 'reason': type(exc).__name__})
            break
        phase += 1
        offset = 0
        progress = dict(owner=owner_id, phase=phase, offset=0)
    result['partial'] = phase < len(paths) or bool(result['unknown']) or bool(result['errors'])
    result['next_cursor'] = json.dumps(progress, separators=(',', ':')) if phase < len(paths) else ''
    return result


# 函数用途: 追加时核对旧前缀两端，尤其要识别同 inode 先截短再写长和旧版封尾。
def _prefix_anchor(source, position):
    source.seek(0)
    head = source.read(min(position, 128))
    source.seek(max(position - 128, 0))
    return head + source.read(min(position, 128))


# 函数用途: 沿用原索引分组，子运行和无日期的工作区用周期复核，不把父任务时间当成子运行的代次。
def _workspace_day(owner_root, location):
    parts = location.path.parents[1].relative_to(owner_root).parts
    return "/".join(parts[:2]) if len(parts) == 3 and parts[0] in ("runs", "tasks") else "-"


# 函数用途: 目录时间在粗时钟窗口内不能签收。日期已整组打包时改核父目录，散件重现便重新查。
def _day_stamp(owner_root, day, cleared):
    if day == "-":
        return json.dumps(("weekly", None))
    parts = Path(day).parts
    if len(parts) != 2 or parts[0] not in ("tasks", "runs") or ".." in parts:
        raise ValueError("invalid_workspace_day")
    folder = owner_root / day
    parent = folder.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode):
        raise NotADirectoryError(folder.parent)
    try:
        info = folder.lstat()
        present = True
    except FileNotFoundError:
        if cleared(folder):
            return _CLEARED_DAY
        info = parent
        present = False
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError(folder)
    stamp = cache_freshness.cache_stat_signature(info)
    if not cache_freshness.cache_entry_trustworthy(max(stamp[3:])):
        return ""
    # 旧投影没有复核排期，首次遇到旧签收时沿原分页补齐。
    return json.dumps(("weekly", present, stamp))


# 函数用途: 新户两份发布文件都可读且为零字节时没有位置要记录，缺失或不安全仍由原分页入口逐份报告。
def _empty_workspace_sources(root, paths):
    for path in paths:
        try:
            info = path.lstat()
            if info.st_size or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return False
            if read_bytes_beneath(root, path.relative_to(root).parts, max_bytes=0) != b"":
                return False
        # keep: 不能证明为空时仍对账，保留另一份来源的处理和原有分项回执。
        except (ValueError, OSError):
            return False
    return True


class _WorkspaceChecks:
    """本拍只保留一批增量和一页结果。跨拍续点由原维护通道带回，跨日覆盖由投影保存。"""

    # 函数用途: 绑定被调度的用户，不从共享行推断本拍有哪些写权限。
    def __init__(self, request):
        from .storage_lanes import STORAGE_LANE_SLICE_BYTES, STORAGE_LANE_SLICE_ENTRIES

        self.request = request
        self.home = request.home
        self.owner = self.home.owner_id
        self.owner_root = self.home.root / "owners" / self.owner
        self.budget = request.budget
        self.limit = self.budget.max_items or STORAGE_LANE_SLICE_ENTRIES
        self.byte_limit = self.budget.max_bytes or STORAGE_LANE_SLICE_BYTES
        self.cursor = dict(request.cursor)
        self.result = dict(items=0, bytes=0, repaired=0, protected=0, unknown=0, errors=[], effect_outcome="not_started")
        self.policy = None

    # 函数用途: 原件不在了，而它那一天早过了收走的天数，就是清理（old_work）收走的，不是漏读：签收，不天天再找、再报错。
    def cleared(self, path):
        from ..memory_store.retention_scan import _load_policy

        if self.policy is None:
            self.policy = _load_policy(self.home.owner_retention_json)
        policy, error = self.policy
        return error is None and policy.past_unused_task_days(
            path.relative_to(self.owner_root).parts[1], date.fromtimestamp(self.request.now))

    # 函数用途: 至少前进一行或一个日期，避免冷开连接用完第一拍后原地打转。
    def spent(self):
        items, size = self.result["items"], self.result["bytes"]
        return items >= self.limit or size >= self.byte_limit or (bool(items) and self.budget.exhausted(items, size))

    # 函数用途: 有界回执记录具体坏行或失效的来源，只跳过这一项。
    def error(self, code, offset, reason=""):
        from ..contracts.storage_lane_budget import STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT

        errors = self.result["errors"]
        if len(errors) < STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT:
            errors.append(dict(code=code, phase=self.cursor["phase"], offset=offset, reason=reason))

    # 函数用途: 仅解析归属、主键和分组，不访问其它用户的工作区。
    def reference(self, phase, generation, position, raw):
        row = json.loads(raw)
        owner = row["owner_id"]
        entity = row["task_id" if phase == 0 else "run_id"]
        if not isinstance(owner, str) or not owner or not isinstance(entity, str) or not entity:
            raise ValueError("invalid_index_key")
        owner_root = self.home.root / "owners" / owner
        location = _workspace_source(owner_root, phase, row)
        day = _workspace_day(owner_root, location)
        (owner + entity + day).encode()
        return (phase, generation, owner, entity, day, position, len(raw), raw)

    # 函数用途: 全宿主沿同一字节位置读新行。撕裂尾行不签收，超长坏行只丢到换行。
    def ingest(self, source, generation, position, discard, end):
        rows = []
        tail = 0
        source.seek(position)
        while position < end and not self.spent():
            available = self.byte_limit - self.result["bytes"]
            raw = source.readline(min(available, end - position))
            if not raw:
                raise EOFError("index shortened")
            self.result["bytes"] += len(raw)
            if not raw.endswith(b"\n") and not discard:
                if position + len(raw) == end:
                    self.error("INDEX_TAIL_INCOMPLETE", position)
                    self.result["items"] += 1
                    tail = end
                    break
                if position + len(raw) < end and self.result["items"]:
                    break
                discard = True
                self.error("INDEX_ROW_EXCEEDS_SLICE", position)
            position += len(raw)
            self.result["items"] += 1
            if discard:
                discard = not raw.endswith(b"\n")
                continue
            try:
                rows.append(self.reference(self.cursor["phase"], generation, position, raw))
            # keep: 记录坏行起点和类型，原行留在共享文件里，后续正常行继续入库。
            except (KeyError, TypeError, ValueError, RecursionError) as exc:
                self.error("INVALID_INDEX_ROW", position - len(raw), type(exc).__name__)
        return rows, position, discard, tail

    # 函数用途: 固定本轮终点。外部追加不掀掉本轮进度，压缩、原地截短和换库都重新绑定。
    def sync(self, conn, source, path, info):
        phase = self.cursor["phase"]
        stamp = cache_freshness.cache_stat_signature(info)
        fresh = cache_freshness.cache_entry_trustworthy(max(stamp[3:]))
        previous = home_indexes.workspace_source(conn, phase)
        reset = previous is None
        if previous:
            generation, token, saved, position, anchor, discard, tail = previous
            try:
                old, trusted = json.loads(saved)
                if (not isinstance(old, list) or len(old) != len(stamp) or not all(type(n) is int for n in old)
                        or type(trusted) is not bool or type(position) is not int or not 0 <= position <= old[2]
                        or type(tail) is not int or not 0 <= tail <= old[2]):
                    raise ValueError("invalid_source_stamp")
                reset = (old[:2] != list(stamp[:2]) or stamp[2] < old[2]
                         or (stamp[2] == old[2] and list(stamp) != old))
            # keep: 派生进度损坏只重建这一份位置表，两个共享源文件都不修改。
            except (TypeError, ValueError, RecursionError) as exc:
                self.error("INVALID_SOURCE_STAMP", 0, type(exc).__name__)
                reset = True
            if not reset and (not trusted or not fresh or list(stamp) != old):
                reset = _prefix_anchor(source, position) != anchor
        if reset:
            if previous:
                self.error("INDEX_SOURCE_CHANGED", previous[3])
            generation = previous[0] + 1 if previous else 1
            token, position, discard, tail = os.urandom(16).hex(), 0, False, 0
        if self.cursor.get("token") != token:
            self.cursor = dict(owner=self.owner, phase=phase, token=token, end=info.st_size, after="")
        end = self.cursor["end"]
        if end > info.st_size:
            raise EOFError("index shortened")
        if reset or max(position, tail) < end:
            rows, position, discard, tail = self.ingest(source, generation, position, discard, end)
            current = generation, token, json.dumps((stamp, fresh)), position, _prefix_anchor(source, position), discard, tail
            if _held_source_changed(source.fileno(), list(stamp[:2]), end, published=path):
                raise EOFError("index replaced")
            if not self.request.run_write(lambda: home_indexes.save_workspace_source(conn, phase, previous, current, rows)):
                raise EOFError("shared cursor advanced")
        self.cursor["indexed"] = max(position, tail)
        return phase, generation, self.owner

    # 函数用途: 未确认项保留在待核索引。终态只留位置和下次复核日。
    def check_row(self, source, group, row, updates):
        phase, _, owner, day = group
        position, length, pending = row
        remaining = self.byte_limit - self.result["bytes"]
        if length > remaining and self.result["items"]:
            return False
        self.result["items"] += 1
        if length > remaining or length <= 0 or length > position:
            self.error("INDEX_ROW_EXCEEDS_SLICE", position)
            return True
        raw = pending
        if raw is None:
            source.seek(position - length)
            raw = source.read(length)
            if len(raw) != length:
                raise EOFError("index shortened")
        self.result["bytes"] += length
        try:
            ref = json.loads(raw)
            if ref["owner_id"] != owner:
                raise ValueError("owner_mismatch")
            key = ref["task_id" if phase == 0 else "run_id"].encode()
            location = _workspace_source(self.owner_root, phase, ref)
            if _workspace_day(self.owner_root, location) != day:
                raise ValueError("day_mismatch")
            path = location.path
            # 旧写者可能在同页两条引用之间替换原件，签收终态也必须认当前代次。
            try:
                info = path.lstat()
                version = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
            except FileNotFoundError:  # absent: 散件缺失时仍由下方从打包快照核对
                version = None
            state_raw = step_looks.file_look(path, ("工作区状态", version), lambda: read_bytes_beneath(
                self.home.root, path.relative_to(self.home.root).parts, max_bytes=remaining - length))
            if state_raw is not None and len(state_raw) > remaining - length:
                raise ManagedFileReadLimitExceeded(remaining - length, len(state_raw))
            if state_raw is None and day.startswith("runs/"):
                # 首个缺散件的运行才请外层借快照，同页所有打包状态只开一次库。
                if self.packed is False:
                    self.packed = yield None
                if self.packed is not None:
                    state_raw = self.packed.get(path)
                    if isinstance(state_raw, OSError):
                        raise state_raw
                    if state_raw is not None and len(state_raw) > remaining - length:
                        raise ManagedFileReadLimitExceeded(remaining - length, len(state_raw))
            if state_raw and len(state_raw) * 2 > remaining - length and self.result["items"] > 1:
                # 状态发布需要锁内重读一次。前片只剩零头时，原位置交给下片。
                self.result["bytes"] += len(state_raw)
                return False
            done = (state_raw is None and self.cleared(path)) or _check_workspace(
                self.home, phase, ref, location, state_raw, self.budget, self.result, True, self.request.run_write)
        except ManagedFileReadLimitExceeded as exc:
            self.result["bytes"] += remaining - length
            if self.result["items"] > 1:
                return False
            self.error("CANONICAL_STATE_EXCEEDS_BUDGET", position - length, str(exc.observed_bytes))
            done = False
        # keep: 读取或身份核验失败记入回执，保留引用待下轮复核，不能推断为删除。
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
            self.error("CANONICAL_INDEX_SOURCE_UNAVAILABLE", position - length, type(exc).__name__)
            done = False
        if done != (pending is None):
            updates.append((None if done else raw, *group, position))
        if done:
            # 首次签收分散到不同日。同一键的排期不随进程、索引压缩或目录改动漂移。
            tomorrow = self.cursor["review_day"] + 1
            due = tomorrow + (zlib.crc32(key) - tomorrow) % _WORKSPACE_REVIEW_DAYS
            self.reviews.append((due, *group, position))
        return True

    # 函数用途: 日期戳在整段续片中冻结。中途目录变化不倒退位置，下轮按原戳发现变化。
    def check_days(self, conn, scope, source, updates, days):
        progress = self.cursor
        progress.setdefault("review_day", int(self.request.now // DAY_SECONDS))
        self.packed = False
        while not self.spent():
            found = home_indexes.next_workspace_day(conn, scope, progress["after"])
            if not found:
                break
            day, = found
            group = (*scope, day)
            saved = home_indexes.workspace_day_check(conn, group)
            if day != progress.get("day") or "reviewed" not in progress:
                try:
                    stamp = _day_stamp(self.owner_root, day, self.cleared)
                # keep: 原件不动，回执报日期不可核验，本轮也不复用该日签收。
                except (OSError, ValueError) as exc:
                    self.error("INDEX_DAY_UNAVAILABLE", 0, type(exc).__name__)
                    stamp = ""
                checked = saved[1] if stamp and saved and stamp == saved[0] else 0
                progress.update(day=day, stamp=stamp, checked=checked, position=0, due=0, reviewed=0)
            rows = home_indexes.workspace_day_rows(conn, group, progress["position"], progress["checked"],
                                                   progress["end"], self.limit - self.result["items"])
            visited = paused = False
            for row in rows:
                if self.spent() or not (yield from self.check_row(source, group, row, updates)):
                    paused = True
                    break
                visited = True
                progress["position"] = row[0]
            checked = max(progress["checked"], progress["position"])
            if visited and saved != (progress["stamp"], checked):
                days.append((*group, progress["stamp"], checked))
            # 先处理未结和新行。只复核进入该组时就已签收的前缀，目录变动时本轮已经重查。
            if progress["checked"] and progress["stamp"] != _CLEARED_DAY and not paused and not self.spent():
                # 超长坏行仍留在原排期，续片用到期日和偏移越过它，不能卡住后面的行。
                due_rows = home_indexes.due_workspace_rows(
                    conn, group, progress["review_day"], (progress["due"], progress["reviewed"]),
                    min(progress["checked"], progress["end"]), self.limit - self.result["items"],
                )
                for due, position, length, pending in due_rows:
                    row = position, length, pending
                    if self.spent() or not (yield from self.check_row(source, group, row, updates)):
                        paused = True
                        break
                    visited = True
                    progress.update(due=due, reviewed=position)
            if paused or self.spent():
                yield False
                return
            if not visited:
                self.result["items"] += 1
            progress["after"] = day
        yield not self.spent()

    # 函数用途: 通过包的公开分页读口借用整户快照。普通页直接返回布尔值，缺散件的页只在快照内继续一次。
    def read_page(self, page):
        from . import packed_run_tool_output_index_paths

        result = next(page)
        if result is not None:
            return result
        try:
            return packed_run_tool_output_index_paths(self.owner_root, read_page=page.send)
        except OSError as exc:
            if self.packed is not False:
                raise
            self.error("INDEX_PACK_UNAVAILABLE", 0, type(exc).__name__)
            return page.send(None)

    # 函数用途: 每份索引分片读写。源文件和当前路径在提交覆盖前必须仍指向同一个文件。
    def phase(self, conn, path):
        with _open_index_source(path) as (source, opened):
            scope = self.sync(conn, source, path, opened)
            if self.cursor["indexed"] < self.cursor["end"] or self.spent():
                return False
            if scope[1] > 1 and home_indexes.outdated_workspace_checks(conn, *scope[:2]):
                removed = self.request.run_write(lambda: home_indexes.retire_workspace_checks(
                    conn, *scope[:2], self.limit - self.result["items"],
                ))
                if removed:
                    self.result["items"] += removed
                    self.cursor["retired"] = self.cursor.get("retired", 0) + removed
                    if self.spent():
                        return False
            updates, days = [], []
            self.reviews = []
            with closing(self.check_days(conn, scope, source, updates, days)) as page:
                complete = self.read_page(page)
            if _held_source_changed(source.fileno(), [opened.st_dev, opened.st_ino], self.cursor["end"], published=path):
                raise EOFError("index changed during check")
            if (updates or days or self.reviews) and not self.request.run_write(
                    lambda: home_indexes.save_workspace_checks(conn, scope, self.cursor["token"], updates, days,
                                                               self.reviews)):
                raise EOFError("index generation changed")
            return complete

    # 函数用途: 换代和坏行只影响其所在的文件，写锁正忙交还原维护通道。
    def run(self):
        from .owner_resolver import canonical_owner_home_ref

        paths = (self.home.global_index_active_tasks_jsonl, self.home.global_index_active_runs_jsonl)
        phase = self.cursor.get("phase", 0)
        try:
            if canonical_owner_home_ref(self.home.root, self.owner_root) != "owners/" + self.owner:
                raise ValueError("invalid_owner")
            if ((self.cursor and self.cursor.get("owner") != self.owner) or type(phase) is not int or phase not in (0, 1)
                    or any(type(self.cursor[k]) is not int or not 0 <= self.cursor[k] <= 2**63 - 1
                           for k in ("end", "checked", "position", "retired", "review_day", "due", "reviewed")
                           if k in self.cursor)
                    or any(not isinstance(self.cursor[k], str) for k in ("token", "day", "stamp", "after") if k in self.cursor)
                    or ("token" in self.cursor and not {"end", "after"} <= self.cursor.keys())
                    or ("day" in self.cursor and not {"stamp", "checked", "position"} <= self.cursor.keys())
                    or (("due" in self.cursor or "reviewed" in self.cursor)
                        and not {"review_day", "due", "reviewed"} <= self.cursor.keys())):
                raise ValueError("invalid_index_cursor")
        except ValueError as exc:
            return dict(cursor={}, complete=True, items=0, bytes=0, errors=[dict(code="INVALID_INDEX_CURSOR", reason=str(exc))])
        # 已有投影仍须识别截短、换代并回收旧行。只有从未建库的首轮可以省掉空写。
        if (not self.cursor and not os.path.lexists(home_indexes.workspace_checks_path(self.home))
                and _empty_workspace_sources(self.home.root, paths)):
            return dict(cursor={}, complete=True, items=0, bytes=0, protected=0, errors=[])
        self.cursor.update(phase=phase, owner=self.owner)
        with home_indexes.workspace_checks(self.request) as conn:
            while phase < len(paths) and not self.spent():
                try:
                    if not self.phase(conn, paths[phase]):
                        break
                except EOFError as exc:
                    self.error("INDEX_SOURCE_CHANGED", 0, str(exc))
                    self.cursor = dict(owner=self.owner, phase=phase)
                    break
                # absent: 共享源不存在时报告缺失，不清除旧引用，也不妨碍另一份索引。
                except FileNotFoundError:
                    self.error("INDEX_SOURCE_MISSING", 0)
                # keep: 原件和未确认位置仍在，返回原因供下一轮重新检查本文件。
                except (OSError, ValueError) as exc:
                    self.error("INDEX_SOURCE_UNREADABLE", 0, type(exc).__name__)
                phase += 1
                self.cursor = dict(owner=self.owner, phase=phase)
        return dict(cursor=self.cursor if phase < len(paths) else {}, complete=phase == len(paths),
                    items=self.result["items"], bytes=self.result["bytes"],
                    protected=self.result["protected"], errors=self.result["errors"])


# LLM: 本通道只做本 owner 的位置引用对账，对账走完即本轮完成。四份共享文件的物理压缩改由宿主级唯一通道
#   home_index_compact.run_global_index_compaction_slice 承担：各 owner 不再各开分拍暂存、各自全量扫并替换同一份共享文件。
#   升级前留下的压缩游标（{'compact': ..., 'file': 0|1}，只在对账走完后才会出现）按本轮已完成收尾；它引用的暂存组由宿主通道
#   沿原锁+年龄双门清扫。旧对账游标（{'page': ...}）原样续扫。
def maintain_home_indexes_lane(request) -> dict:
    """协调器沿原提交门处理当前 owner；不枚举其它 owner 或启动 Agent。"""
    if request.kind != 'global_indexes' or request.include_global_indexes is not True:
        return dict(cursor=request.cursor, complete=False, items=0, bytes=0,
                    deferred_reason='global_indexes_not_enabled')
    if 'compact' in request.cursor:
        return dict(cursor={}, complete=True, items=0, bytes=0)
    if "page" not in request.cursor:
        from ..io.sqlite_scope import DamagedProjection

        checks = _WorkspaceChecks(request)
        try:
            return checks.run()
        except (sqlite3.Error, OSError, ValueError) as exc:
            code = "INDEX_PROJECTION_REBUILT" if isinstance(exc, DamagedProjection) else "INDEX_PROJECTION_UNAVAILABLE"
            if home_indexes.is_sqlite_busy(exc):
                code = "INDEX_PROJECTION_BUSY"
            checks.error(code, 0, str(exc))
            return dict(cursor=request.cursor, complete=False, items=checks.result["items"], bytes=checks.result["bytes"],
                        errors=checks.result["errors"], deferred_reason=code)
    report = reconcile_home_index_page(
        request.home, owner_id=request.home.owner_id, apply=True,
        cursor=str(request.cursor.get('page') or ''), budget=request.budget,
        commit_transition=request.run_write,
    )
    return dict(cursor={'page': report['next_cursor']} if report['next_cursor'] else {},
                complete=not report['next_cursor'], items=report['items'], bytes=report['bytes'],
                protected=report['protected'], errors=report['errors'])


def _index_source_stamp(path):
    try:
        st = path.stat(follow_symlinks=False)
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    except FileNotFoundError:
        return None


# LLM: 只做 fstat 与已发布路径 stat，不重新打开或读取；已持有 FD 与已发布路径的 (st_dev, st_ino) 都须等于本页记入游标的身份，
#   FD 实际长度不得小于冻结 end。rename 原子，单次 stat 即为线性化点，不需要再拿发布锁；此后的替换由下一页开头的身份核对接住。
# 函数用途: 判断本页索引源在推进前是否已被截短、身份不符或被原子替换/删除，供完成证明绑定已发布文件身份。
def _held_source_changed(fd: int, identity: list[int], end: int, *, published: Path) -> bool:
    st = os.fstat(fd)
    if [st.st_dev, st.st_ino] != identity or st.st_size < end or st.st_nlink != 1:
        return True
    try:
        current = published.stat(follow_symlinks=False)
    except FileNotFoundError:
        return True
    return [current.st_dev, current.st_ino] != identity or not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
