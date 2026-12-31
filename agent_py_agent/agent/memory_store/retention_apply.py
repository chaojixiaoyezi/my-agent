# LLM: 只执行同锁生成的类型化留存动作，逐目标复核策略、法律保留、引用、指纹、状态与截止时间；原短提交门的执行未知不能洗成动作失败。
# 模块用途: 执行候选及文件留存清理，记录可恢复回收与无正文审计，并保护快照清单引用及目标 CAS。
from __future__ import annotations

"""Memory v2 retention 计划的重验证与执行。"""

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import stat
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any

from ..audit.paths import audit_segment_day, audit_segment_matches
from ..audit.query import _audit_append_lock, _audit_lock_key_path, _audit_parent_current
from ..backends.bounded_call import BoundedCallExitUnconfirmedError
from ..common.json_io import (
    append_private_jsonl_records,
    locked_json_path,
    path_thread_lock,
    read_json_object_report,
    workspace_pin_commit,
    workspace_pin_revision,
    write_private_json_file_atomic,
    write_private_text_file_atomic_unlocked,
)
from ..common.nofollow_fs import (
    NoFollowPathError,
    ensure_private_dir,
    open_directory_beneath,
    private_directory,
    read_bytes_beneath,
)
from ..common.owner_write_errors import ToolWriteContextUnavailable
from ..conversation.immutable_node_store import DATABASE_NAME as NODE_DATABASE_NAME
from ..conversation.models import ConversationThread
from ..conversation.thread_ledger_segments import archive_dir_for
from ..conversation.transcript_position_index import quiesce_transcript_derived
from ..conversation.usage_index import UsageIndex
from ..gateway_parts.io import (
    _cleanup_orphan_lock_at,
    locked_file_transition,
    update_json_file_atomic,
)
from ..io.sqlite_probe import require_plain_sqlite_files, sqlite_connections_locked_out
from ..runtime_db.recovery_guard import runtime_db_generation_guard
from ..user_space.storage_lanes import STORAGE_LANE_SLICE_BYTES
from .candidate_models import MemoryCandidate
from .candidates import (
    RETENTION_ELIGIBLE_CANDIDATE_STATUSES,
    CandidateService,
    candidate_retention_eligible,
)
from .reference_pins import ReferencePinScanPending, ReferencePinSnapshot
from .retention_models import (
    TASK_TERMINAL_STATUSES,
    MemoryRetentionAction,
    MemoryRetentionError,
    MemoryRetentionReport,
)
from .retention_scan import (
    _DAY_SECONDS,
    _TRASH_COMMIT_PENDING,
    _TRASH_PURGE_PAYLOAD,
    _conversation_ledger_active_paths,
    _conversation_ledger_member_paths,
    _conversation_related_paths,
    _curator_restore_started,
    _curator_source_current,
    _load_policy,
    _retired_conversation_matches,
    _runtime_unlocked,
    _snapshot_lock_digest,
    _snapshot_lock_parent,
    _snapshot_lock_proof,
    _subagent_run_settled,
    _subagent_state_path,
    _timestamp,
    _trash_curator_dependency,
    _trash_transaction_pending,
    _WakeFamilyIndex,
    _walk_files,
    completed_task_children_allow,
    completed_task_run_pinned,
    completed_task_tree_protected,
    conversation_extraction_proof_current,
    curator_dependency_proof_current,
    current_retention_pins,
    current_tool_manifest_references,
    file_fingerprint,
    paths_fingerprint,
    read_live_extraction_switch,
    runtime_terminal,
    scratch_inventory,
    scratch_tree_pinned,
    security_audit_content,
    security_audit_paths,
    security_audit_prefix_fingerprint,
    security_audit_segment_fingerprint,
    subagent_scratch_child_protected,
    subagent_scratch_currently_protected,
    subagent_scratch_parent_pinned,
    subagent_scratch_parent_terminal,
    subagent_scratch_paths,
    subagent_scratch_trash_identity,
    task_children_generation,
    task_scratch_unlocked,
    trash_payload_pinned,
    tree_fingerprint,
    valid_fingerprint,
)
from .retention_transition import RetentionPolicyChangedError
from .retired_thread_journal import append_retired_thread


# LLM: None保原executor；callback按原候选批次/单动作/审计短提交，扫描引用门外，四实际类型优先。
#   candidate 必须一次批量删除；清单阶段只扫描一次当前引用，快照动作失败或变化时保护仍被引用的清单。
#   报告的 errors 只含执行期错误；计划带来的 isolated_errors（apply 隔离掉的扫描期路径级错误）原样带进报告和审计。
# LLM: 仅已通过策略/法律保留的executor追加tmp/cache空目录清扫；扫描门外，每次rmdir仍沿原transition核权。
# LLM: now沿候选phase/actions透传，config只传原引用快照；冷归档时钟、CAS及原短门保持。
# LLM: 每动作执行前lstat目标身份交删除登记；非来源成员的删除同样只按父来源目录的精确差分接受，不放宽批内提交扫。
# 函数用途: 统一执行保留计划；同阶段引用视图按源代次复核后复用，保留原动作状态与错误。
def execute_retention_plan(
    *,
    home: object,
    candidates: CandidateService,
    plan: MemoryRetentionReport,
    now: datetime,
    allowed_external_roots: tuple[Path, ...] = (),
    commit_transition=None,
    audit_transition=None,
    config: object = None,
) -> MemoryRetentionReport:
    # 直接路径没有逐步短提交门；规划后新写入的法律保留或策略变化必须在候选阶段和每个动作前拦下。
    stopped = commit_transition is None and not _policy_unchanged(home, plan)
    if stopped:
        results = [replace(action, status="not_started", reason=_POLICY_CHANGED_REASON)
                   for action in plan.actions if action.operation == "candidate_delete"]
        errors = []
    else:
        results, errors = _commit_step(lambda: _apply_candidate_phase(candidates, plan, now=now), commit_transition)
    manifest_references = None
    scan_partial = plan.scan_partial or stopped
    # 每次执行调用一个批令牌：首个引用动作全量核验并提交扫，同批后续动作删除前只做stat提交扫。
    pin_snapshot = ReferencePinSnapshot(home, allowed_external_roots, now, partial(current_retention_pins, batch=object()),
                                        config=config, resumable=True)
    # 同一执行轮按会话根共享唤醒目录列举；每次查询仍先核目录代次，执行动作移走文件后自动重列。
    wake_indexes: dict[Path, _WakeFamilyIndex] = {}
    for action in plan.actions:
        if action.operation == "candidate_delete":
            continue
        if stopped or commit_transition is None and not _policy_unchanged(home, plan):
            stopped = True
            results.append(replace(action, status="not_started", reason=_POLICY_CHANGED_REASON))
            scan_partial = True
            break
        # 执行前目标的lstat身份：删除成功后据此把本身不是引用来源的成员（任务根、回收容器）记入其父来源目录的精确差分。
        member = _member_identity(action.path)
        try:
            if action.category == "tool_manifest" and manifest_references is None:
                manifest_references = current_tool_manifest_references(home)
            result = _commit_step(lambda: _apply_action(
                home=home,
                action=action,
                now=now,
                allowed_external_roots=allowed_external_roots,
                manifest_references=manifest_references,
                pin_snapshot=pin_snapshot,
                config=config,
                wake_indexes=wake_indexes,
            ), commit_transition)
        except (
                ToolWriteContextUnavailable, BoundedCallExitUnconfirmedError, RetentionPolicyChangedError):
            raise
        except ReferencePinScanPending as exc:
            # 未删除的动作下片复核。只有来源真坏时才带回原诊断，正常分片没有错误。
            errors.extend(exc.errors)
            results.append(replace(action, status="not_started", reason=str(exc)))
            scan_partial = True
            if exc.errors:
                continue
            break
        except Exception as exc:  # noqa: BLE001 - one failed target is reported without hiding later independent targets.
            result = replace(
                action,
                status="failed",
                reason=f"{action.reason}; {type(exc).__name__}: {exc}",
            )
            errors.append(
                MemoryRetentionError(
                    "MEMORY_RETENTION_ACTION_FAILED",
                    str(action.path),
                    f"{type(exc).__name__}: {exc}",
                )
            )
        if result.status == "state_changed":
            errors.append(
                MemoryRetentionError(
                    "MEMORY_RETENTION_STATE_CHANGED",
                    str(action.path),
                    "target changed after planning; deletion skipped",
                )
            )
        from .retention_scan import record_retention_removals

        record_retention_removals(home, action, result, member=member)
        results.append(result)
    from .retention_scan import retain_execution_actions

    repairs = plan.workspace_repairs
    if repairs:
        plan = replace(plan, workspace_repairs=())
    scan_cursor, pending_execution = retain_execution_actions(home, plan, results,
        roots=allowed_external_roots, config=config)
    scan_partial |= pending_execution
    # 双轨审查 D-P1-6：法律保留或策略变化让执行停下后，tmp/cache 的空目录清扫同样不做。直接路径没有逐步短门，
    #   每次 rmdir 前重查一次策略，变了就停在原处，本轮记 partial、下一片重新规划；短门路径由各步原 transition 核权。
    direct_check = None if commit_transition is not None else partial(_policy_unchanged, home, plan)
    for path, task_id, run_id in repairs:
        if stopped or (direct_check is not None and not direct_check()):
            stopped = True
            break
        _commit_step(partial(_repair_seen_state, Path(home.owner_home_dir), path, task_id, run_id, errors),
                     commit_transition)
    if not stopped and not plan.scan_partial:
        for root in (home.owner_tmp_dir, home.owner_cache_dir):
            _prune_empty_ephemeral_dirs(Path(root), now=now.timestamp(), commit_transition=commit_transition,
                                        allowed=direct_check)
        stopped = direct_check is not None and not direct_check()
    scan_partial |= stopped
    held_conversations = plan.held_conversations.copy()
    for outcome in results:
        if outcome.preservation_reason:
            reason = outcome.preservation_reason
            held_conversations[reason] = held_conversations.get(reason, 0) + 1
    report = MemoryRetentionReport(
        applied=True,
        actions=tuple(results),
        errors=tuple(errors),
        policy_fingerprint=plan.policy_fingerprint,
        isolated_errors=plan.isolated_errors,
        scan_partial=scan_partial,
        scan_cursor=scan_cursor,
        uncurated_threads=plan.uncurated_threads,
        held_conversations=held_conversations,
        curator_switch=plan.curator_switch,
    )
    _commit_step(lambda: _append_retention_audit(home, report=report, now=now), audit_transition)
    return report


def _repair_seen_state(owner, path, task_id, run_id, errors):
    from ..common.json_io import workspace_pin_owner
    from ..user_space.run_workspace import repair_empty_workspace_state

    if workspace_pin_owner(path) != owner:
        return
    try:
        repair_empty_workspace_state(path, owner, task_id=task_id, empty_run_id=run_id)
    # keep: 单项原件不可核实或正被占用，留下路径和错误，交给下一轮维护。
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, RecursionError) as exc:
        errors.append(MemoryRetentionError("MEMORY_RETENTION_STATE_REPAIR_FAILED", str(path),
                                           f"{type(exc).__name__}: {exc}"))


# LLM: 只lstat不跟随链接，任何读取失败按未知（None）处理，绝不据此扩大登记；仅供删除成功后的差分登记。
# 函数用途: 返回动作执行前目标路径的(名字, inode)身份。
def _member_identity(path):
    from ..user_space import kept_files

    if kept_files.active_ref(path) is not None:
        try:
            return path.name, kept_files.stat(path).revision
        except OSError:  # absent: kept_files 记录缺失或不可读时返回未知身份
            return None
    try:
        return path.name, path.lstat().st_ino
    except OSError:
        return None


# 直接路径因规划后策略变化而未开始的动作原因；动作留待下一维护片重新规划。
_POLICY_CHANGED_REASON = (RetentionPolicyChangedError.error_code
                          + ": not_started; retention policy changed after planning, re-plan next maintenance slice")


# LLM: 有规划指纹时任何策略字节变化都停；手工构造无指纹的计划至少重读策略，法律保留或读不出即停。
# 函数用途: 判断直接执行路径的策略与规划时一致且没有新的法律保留。
def _policy_unchanged(home, plan):
    path = Path(home.owner_retention_json)
    if plan.policy_fingerprint:
        return file_fingerprint(path) == plan.policy_fingerprint
    policy, error = _load_policy(path)
    return error is None and policy is not None and not policy.legal_hold


# LLM: None直接原调用不增I/O；实际callback只运输原短门，不能替代policy/目标CAS或延后借权。
# 函数用途: 同步执行一个原保留步骤并返回原对象。
def _commit_step(operation, transition):
    return operation() if transition is None else transition(operation)


# LLM: 计划里的 candidate_delete 动作必须一次批量删除（见 _apply_candidate_actions），不能与其它动作逐条交错；
#   没有候选动作时返回两个空列表。从 execute_retention_plan 抽出只为控制函数长度，语义不变。
# LLM: 可选now保持原内部两参数调用兼容；真实executor必须透传运行时钟，不能因抽层丢失。
# 函数用途: 按同一次保留时钟执行候选清理批次，返回动作结果与结构化错误。
def _apply_candidate_phase(
    candidates: CandidateService,
    plan: MemoryRetentionReport,
    *,
    now: datetime | None = None,
) -> tuple[list[MemoryRetentionAction], list[MemoryRetentionError]]:
    candidate_actions = tuple(
        action for action in plan.actions if action.operation == "candidate_delete"
    )
    if not candidate_actions:
        return [], []
    candidate_results, candidate_errors = _apply_candidate_actions(candidates, candidate_actions, now=now)
    return list(candidate_results), list(candidate_errors)


# LLM: policy/legal-hold 阶段未进入 action executor 时，仍通过同一无正文审计格式记录安全停止。
# 函数用途: 记录一份未执行的 retention 报告。
def record_retention_report(
    *,
    home: object,
    report: MemoryRetentionReport,
    now: datetime,
) -> None:
    _append_retention_audit(home, report=report, now=now)


# LLM: 每批一次摘要/只读借用，原cutoff/CAS保持；传入now给删除提交，避免顺手归档使用另一时钟。
# 函数用途: 按本次时钟清理过期未晋升候选，坏摘要或锁前变化单列state_changed。
def _apply_candidate_actions(
    candidates: CandidateService,
    actions: tuple[MemoryRetentionAction, ...],
    *,
    now: datetime | None = None,
) -> tuple[list[MemoryRetentionAction], list[MemoryRetentionError]]:
    errors: list[MemoryRetentionError] = []
    observed_fingerprint = file_fingerprint(candidates.path)
    if any(not _fingerprint_matches(action.authority_fingerprint, observed_fingerprint) for action in actions):
        return (
            [replace(action, status="state_changed") for action in actions],
            [
                MemoryRetentionError(
                    "MEMORY_RETENTION_STATE_CHANGED",
                    str(candidates.path),
                    "candidate ledger changed after planning; deletion skipped",
                )
            ],
        )
    try:
        records = getattr(candidates, "readonly_rows", candidates.list)(statuses=RETENTION_ELIGIBLE_CANDIDATE_STATUSES)
        by_id = {record.candidate_id: record for record in records}
    except Exception as exc:  # noqa: BLE001 - repository corruption becomes one stable apply error.
        return (
            [replace(action, status="failed") for action in actions],
            [
                MemoryRetentionError(
                    "MEMORY_RETENTION_CANDIDATES_UNREADABLE",
                    str(candidates.path),
                    f"{type(exc).__name__}: {exc}",
                )
            ],
        )
    selected: list[str] = []
    expected_snapshots: dict[str, MemoryCandidate] = {}
    results: list[MemoryRetentionAction] = []
    for action in actions:
        record = by_id.get(action.record_id)
        if record is None:
            results.append(replace(action, status="missing"))
            continue
        from .candidates import candidate_retention_time

        updated = _timestamp(candidate_retention_time(record))
        eligible = bool(
            candidate_retention_eligible(record)
            and updated is not None
            and action.cutoff_timestamp is not None
            and updated < action.cutoff_timestamp
        )
        if not eligible:
            results.append(replace(action, status="state_changed"))
            errors.append(
                MemoryRetentionError(
                    "MEMORY_RETENTION_STATE_CHANGED",
                    str(candidates.path),
                    f"candidate {action.record_id} is no longer eligible",
                )
            )
            continue
        selected.append(action.record_id)
        expected_snapshots[action.record_id] = record
    locked_changed: set[str] = set()
    if selected:
        candidates.delete_terminal(selected, expected_snapshots=expected_snapshots, skipped_state_changed=locked_changed, now=now)
    for action in actions:
        if action.record_id in locked_changed:
            results.append(replace(action, status="state_changed"))
            errors.append(MemoryRetentionError("MEMORY_RETENTION_STATE_CHANGED", str(candidates.path),
                f"candidate {action.record_id} changed before locked deletion"))
    selected_ids = set(selected) - locked_changed
    results.extend(
        replace(action, status="deleted")
        for action in actions
        if action.record_id in selected_ids
    )
    order = {action.action_id: index for index, action in enumerate(actions)}
    results.sort(key=lambda action: order[action.action_id])
    return results, errors


# LLM: 永久资产路径和旧记忆/Compact类别独立拒绝；其余动作仍校验摘要、引用及目标状态。
#   operation是宿主枚举；清单仍复核快照阶段后的引用，不信旧规划。
# LLM: tmp/cache文件确已删除才按同一action cutoff清空过期祖先，沿规范根的nofollow目录句柄rmdir，不删根或跨链接。
# 函数用途: 分派动作并复核当前源代次；安全审计仅按原追加锁整理记录，不用旧规划替代执行检查。
def _apply_action(
    *,
    home: object,
    action: MemoryRetentionAction,
    now: datetime,
    allowed_external_roots: tuple[Path, ...],
    manifest_references: tuple[frozenset[str], bool] | None = None,
    pin_snapshot: ReferencePinSnapshot | None = None,
    config: object = None,
    wake_indexes: dict[Path, _WakeFamilyIndex] | None = None,
) -> MemoryRetentionAction:
    allowed_roots = (Path(home.owner_home_dir), *allowed_external_roots)
    _assert_safe_target(action.path, allowed_roots)
    if _permanent_asset_target(home, action.path) or action.category in {"daily", "compact", "curator_run"}:
        return replace(action, status="state_changed")
    if not valid_fingerprint(action.source_fingerprint):
        return replace(action, status="state_changed")
    if action.operation == "scratch_clear":
        return _clear_scratch(home, action, now, allowed_external_roots=allowed_external_roots,
                              pin_snapshot=pin_snapshot)
    if action.operation == "security_audit_compact":
        if action.path not in security_audit_paths(home) or action.cutoff_timestamp is None:
            return replace(action, status="state_changed")
        root = Path(home.owner_home_dir)
        handle = path_thread_lock(_audit_lock_key_path(action.path, root))
        with handle.lock, _audit_append_lock(
            None, action.path.name, path=action.path, trusted_root=root,
        ) as (parent, trusted_root):
            if (action.path.stat(follow_symlinks=False).st_size >= STORAGE_LANE_SLICE_BYTES
                    or security_audit_prefix_fingerprint(action.path) != action.source_fingerprint):
                return replace(action, status="state_changed")
            content, removed = security_audit_content(action.path, action.cutoff_timestamp)
            if security_audit_prefix_fingerprint(action.path) != action.source_fingerprint:
                return replace(action, status="state_changed")
            if removed:
                _audit_parent_current(action.path, trusted_root, parent)
                write_private_text_file_atomic_unlocked(action.path, content)
        return replace(action, status="compacted" if removed else "state_changed")
    if action.category in {"completed_task", "tool_output", "subagent_scratch"} and not _authority_still_eligible(action):
        return replace(action, status="state_changed")
    pins = None
    workspace_revision = None
    if action.operation in {"trash_tree", "delete_tree"}:
        try:
            workspace_revision = workspace_pin_revision(Path(home.owner_home_dir))
        except BlockingIOError:
            return replace(action, status="state_changed")
    if action.category in {"daily", "compact", "curator_run", "trash", "conversation", "completed_task", "tool_output", "subagent_scratch"}:
        pin_errors: list[MemoryRetentionError] = []
        pins, complete = (pin_snapshot.current(pin_errors, target=action.path if action.category == "trash" else None) if pin_snapshot is not None else
                          current_retention_pins(home, allowed_external_roots, pin_errors, now=now))
        if action.category == "trash" and not complete:
            complete = pins.complete_for(action.path, pin_errors)
        if not complete:
            raise OSError("MEMORY_RETENTION_PIN_SOURCE_UNREADABLE")
        if action.operation == "conversation_restore":
            return _restore_curator_conversation(home, action, pins, config=config)
        protected = ((action.record_id in pins.ids or action.path.name in pins.ids
                      or action.category == "conversation" and action.record_id in pins.curator_threads
                      or any(pins.paths.overlaps(path.resolve(strict=False))
                             for path in (action.path, *action.related_paths)))
                     if action.category in {"conversation", "completed_task", "tool_output", "subagent_scratch"} else
                     False if action.category == "trash"
                     else pins.protects(action.path, pin_errors))
        if protected or (action.category in {"completed_task", "tool_output"}
                         and not _authority_still_eligible(action, completed_task_pinned_ids=pins.ids)):
            return replace(action, status="state_changed")
    if action.operation == "delete_file":
        if action.category == "context_bundle_snapshot":
            # 不走普通文件 unlink。竞争、代次变化或正文重现都留给下一轮，不阻塞本轮游标。
            retired = _retire_snapshot_lock(home, action.path, action.source_fingerprint, now)
            return replace(action, status="deleted" if retired else "skipped")
        if action.category == "security_audit" and not any(
            audit_segment_matches(path, action.path) for path in security_audit_paths(home)
        ):
            return replace(action, status="state_changed")
        result = _delete_file(action)
        if result.status == "deleted" and action.category in {"tmp", "cache"}:
            root = Path(home.owner_tmp_dir if action.category == "tmp" else home.owner_cache_dir)
            _prune_ephemeral_parents(root, action.path.parent, cutoff=action.cutoff_timestamp)
        return result
    if action.operation == "trash_tree":
        return _trash_tree(home=home, action=action, now=now, task_pins=pins,
                           pinned_ids=pins.ids if pins is not None else None, workspace_revision=workspace_revision)
    if action.operation == "trash_file":
        if action.category == "tool_manifest":
            referenced, complete = manifest_references or current_tool_manifest_references(home)
            if not complete or action.path.stem in referenced:
                return replace(action, status="state_changed")
        if not action.path.exists():
            from ..user_space import kept_files
            from ..user_space.kept_file_families import resolve_kept_path

            kept_ref = resolve_kept_path(action.path)
            if kept_ref is not None and kept_files.is_family_marked(kept_ref.root, kept_ref.family):
                return _trash_kept_file(home=home, action=action, now=now)
        return _trash_file(home=home, action=action, now=now)
    if action.operation == "delete_tree":
        return _delete_tree(action, home=home, pins=pins, config=config, workspace_revision=workspace_revision)
    if action.operation == "conversation_trash":
        return _trash_conversation(home=home, action=action, now=now,
                                   scan_budget=pin_snapshot.scan_budget if pin_snapshot is not None else None,
                                   config=config, pins=pins, wake_indexes=wake_indexes)
    raise ValueError(f"unsupported retention operation: {action.operation}")


# LLM: 每个动作仅重核一次全源代次；坏源、所属身份或任一子证据命中均保护整棵，不放宽完整性门。
# 函数用途: 为本次scratch动作检查同规划口径的完整证据保护。
def _scratch_is_unpinned(home, action, now, roots, snapshot, members, task, state):
    errors = []
    pins, complete = (snapshot.current(errors, target=action.path) if snapshot is not None else
                      current_retention_pins(home, roots, errors, now=now))
    if not complete:
        complete = pins.complete_for(action.path, errors)
    return complete and not scratch_tree_pinned(pins, action.path, members, errors, task_root=task, state=state)


# LLM: 重新从owner逐段nofollow定位父链，对比已开FD与当前位置inode；只能缩小竞态窗口，不授予发布互斥锁。
# 函数用途: 防止拿到目录句柄后目录已被移出scratch，仍沿旧FD删除output文件。
def _scratch_directory_still_at(owner, parts, descriptor):
    current = open_directory_beneath(owner, parts, require_dir_fd=True)
    try:
        before, after = os.fstat(descriptor), os.fstat(current)
        return stat.S_ISDIR(before.st_mode) and (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino)
    finally:
        os.close(current)


# LLM: scratch按动作复核策略/状态/指纹及pin代次，每次实际删除仍重核FD当前位置；不声称跨进程发表原子性。
# 函数用途: 只删已验证且无引用的旧普通文件和空子目录，保留output/inputs和新证据。
def _clear_scratch(home, action, now, *, allowed_external_roots=(), pin_snapshot=None):
    if action.cutoff_timestamp is None:
        return replace(action, status="state_changed")
    policy, error = _load_policy(Path(home.owner_retention_json))
    if error is not None or policy is None or policy.legal_hold or not _runtime_unlocked(home, now):
        return replace(action, status="state_changed")
    if action.category == "task_tmp":
        try:
            parts = action.path.relative_to(Path(home.owner_tasks_dir)).parts
        except ValueError:
            return replace(action, status="state_changed")
        if (len(parts) != 3 or parts[-1] != "tmp" or policy.task_tmp_idle_days <= 0
                or not task_scratch_unlocked(home, action.path.parent, policy.legal_hold_task_ids, now)):
            return replace(action, status="state_changed")
        task = action.path.parent
        authority = task / "work/state.json"
        report = read_json_object_report(authority, context="memory_retention.task_scratch") if authority.exists() else None
        if report is not None and report.load_error:
            return replace(action, status="state_changed")
        state = report.payload if report is not None else {}
    elif action.category == "run_scratch":
        authority = action.authority_path
        if authority is None or file_fingerprint(authority) != action.authority_fingerprint:
            return replace(action, status="state_changed")
        task = authority.parent.parent
        runs = Path(home.owner_home_dir) / "runs"
        relative = task.relative_to(runs)
        if len(relative.parts) not in {1, 2} or action.path not in {task / "tmp", task / "work/tmp", task / "work/blobs/tool_outputs"}:
            return replace(action, status="state_changed")
        report = read_json_object_report(authority, context="memory_retention.run_scratch")
        if report.load_error or report.payload.get("task_id") in policy.legal_hold_task_ids or policy.tmp_days <= 0:
            return replace(action, status="state_changed")
        state = report.payload
        status = str(state.get("status") or "").upper()
        terminal = ((status, _timestamp(state.get("updated_at"))) if status in TASK_TERMINAL_STATUSES
                    else runtime_terminal(home, task, state, now) if status == "RUNNING" else None)
        if terminal is None or terminal[1] is None or terminal[1] >= action.cutoff_timestamp:
            return replace(action, status="state_changed")
    else:
        return replace(action, status="state_changed")
    try:
        digest, members = scratch_inventory(action.path, action.cutoff_timestamp)
        if digest != action.source_fingerprint:
            return replace(action, status="state_changed")
        if not _scratch_is_unpinned(home, action, now, allowed_external_roots, pin_snapshot, members, task, state):
            return replace(action, status="state_changed")
        # 从owner根逐段nofollow打开，避免中间目录被换成链接后误删兄弟输入/输出。
        root_parts = action.path.relative_to(Path(home.owner_home_dir)).parts
        fd = open_directory_beneath(Path(home.owner_home_dir), root_parts, require_dir_fd=True)
        os.close(fd)
        for relative, expected in members:
            parts = Path(relative).parts
            if stat.S_ISDIR(expected[-1]):
                continue
            descriptor = open_directory_beneath(Path(home.owner_home_dir), root_parts + parts[:-1], require_dir_fd=True)
            try:
                observed = os.stat(parts[-1], dir_fd=descriptor, follow_symlinks=False)
                from .retention_scan import _file_identity

                if _file_identity(observed) != expected:
                    return replace(action, status="state_changed")
                if not _scratch_directory_still_at(Path(home.owner_home_dir), root_parts + parts[:-1], descriptor):
                    return replace(action, status="state_changed")
                os.unlink(parts[-1], dir_fd=descriptor)
            finally:
                os.close(descriptor)
        for relative, expected in sorted(members, key=lambda item: len(Path(item[0]).parts), reverse=True):
            if stat.S_ISDIR(expected[-1]):
                parts = Path(relative).parts
                descriptor = open_directory_beneath(Path(home.owner_home_dir), root_parts + parts[:-1], require_dir_fd=True)
                try:
                    observed = os.stat(parts[-1], dir_fd=descriptor, follow_symlinks=False)
                    if not stat.S_ISDIR(observed.st_mode) or (observed.st_dev, observed.st_ino) != expected[:2]:
                        return replace(action, status="state_changed")
                    if not _scratch_directory_still_at(Path(home.owner_home_dir), root_parts + parts[:-1], descriptor):
                        return replace(action, status="state_changed")
                    os.rmdir(parts[-1], dir_fd=descriptor)
                finally:
                    os.close(descriptor)
        return replace(action, status="deleted")
    except ReferencePinScanPending:
        # 本片的引用复核尚未结束，交给执行器保留当前动作及余下的队列。
        raise
    except (OSError, NoFollowPathError):
        return replace(action, status="state_changed")


# LLM: 只有计划和当前摘要均合法且相等才允许unlink；mtime仍须早于cutoff。临时目录是命令写得到的：摘要按路径读，只用来比对；
#   删除落在先打开的文件夹里，删前再核对名字还是同一个文件、文件夹还在原处。
# 函数用途: 删除一个通过指纹安全门的过期文件。
def _delete_file(action: MemoryRetentionAction) -> MemoryRetentionAction:
    from .retention_scan import _file_identity

    path, cutoff = action.path, action.cutoff_timestamp
    segment_day = audit_segment_day(path) if action.category == "security_audit" else None
    fingerprint = security_audit_segment_fingerprint if segment_day is not None else file_fingerprint
    try:
        with private_directory(path.parent) as folder:
            name = path if folder is None else path.name
            before = os.stat(name, dir_fd=folder, follow_symlinks=False)
            if (
                not stat.S_ISREG(before.st_mode)
                or not _fingerprint_matches(action.source_fingerprint, fingerprint(path))
                or cutoff is None
                or (segment_day >= datetime.fromtimestamp(cutoff, tz=timezone.utc).date().isoformat()
                    if segment_day is not None else before.st_mtime >= cutoff)
                or _file_identity(os.stat(name, dir_fd=folder, follow_symlinks=False)) != _file_identity(before)
                or folder is not None and not os.path.samestat(os.fstat(folder), os.stat(path.parent))
            ):
                return replace(action, status="state_changed")
            os.unlink(name, dir_fd=folder)
    except FileNotFoundError:
        return replace(action, status="missing")
    return replace(action, status="deleted")


# LLM: 首墓碑只清理本次mkdir成功的空容器；已有目录或并发出现的文件必须保留。
# 函数用途: 建立moving记录，首次写入失败时只尝试原子rmdir，不递归删除。
def _begin_trash(destination, *, action, payload, now):
    ensure_private_dir(destination.parent)
    destination.mkdir(mode=0o700)
    try:
        _write_tombstone(destination, action=action, payload=payload, now=now, status="moving")
    except Exception:
        _prune_empty_directory(destination)
        raise
    # 在移动任何源数据之前耐久留下保护；之后即使trashed已发布但fsync报错也不能被清理。
    write_private_text_file_atomic_unlocked(destination / _TRASH_COMMIT_PENDING, action.action_id + "\n")


# LLM: final墓碑写入成功且确认返回后才移除保护；unlink最后执行，失败保守进入补偿，崩溃残留只会多保留。
# 函数用途: 完成本次回收提交，不把墓碑replace后的异常误当成仍保留旧moving。
class _ConversationProofChanged(Exception):
    pass


def _commit_trash(destination, *, action, payload, now, confirm=None, members=None, workspace_identity=None,
                  usage_rows=None):
    if confirm is not None and not confirm():
        raise _ConversationProofChanged
    options = {"workspace_identity": workspace_identity} if workspace_identity is not None else {}
    if usage_rows is not None:
        options["usage_rows"] = usage_rows
    _write_tombstone(destination, action=action, payload=payload, now=now, status="trashed", members=members, **options)
    if confirm is not None and not confirm():
        raise _ConversationProofChanged
    (destination / _TRASH_COMMIT_PENDING).unlink()


def _retention_path_exists(path: Path) -> bool:
    from ..user_space import kept_files

    return kept_files.exists(path) if kept_files.active_ref(path) is not None else path.exists()


# LLM: 两头的文件夹各自从个人目录逐级打开，改名只在这两个句柄之间；命令中途把上级换成链接就不动。跨卷（EXDEV）报错，源不变。
# 函数用途: 搬移回收payload或补偿原件，不启用跨卷复制模式。
def _move_retention_payload(source, target):
    from ..common.json_io import write_private_bytes_file_atomic
    from ..user_space import kept_files

    src_path, dst_path = Path(source), Path(target)
    src_kept = kept_files.active_ref(src_path) is not None
    dst_kept = kept_files.active_ref(dst_path) is not None
    if src_kept and not dst_kept:
        found = kept_files.read_with_stat(src_path)
        if found is None:
            raise FileNotFoundError(str(src_path))
        write_private_bytes_file_atomic(dst_path, found[0])
        os.utime(dst_path, ns=(found[1].st_mtime_ns, found[1].st_mtime_ns))
        kept_files.remove(src_path, missing_ok=False)
        return
    if dst_kept and not src_kept:
        st = src_path.lstat()
        raw = src_path.read_bytes()
        kept_files.write(dst_path, raw, mtime_ns=int(st.st_mtime_ns))
        src_path.unlink()
        return
    with private_directory(src_path.parent) as here, private_directory(dst_path.parent, ensure_private_dir) as there:
        os.rename(src_path if here is None else src_path.name, dst_path if there is None else dst_path.name,
                  src_dir_fd=here, dst_dir_fd=there)


def _workspace_pin_move(owner: Path, revision: bytes | None, source: Path, target: Path, *, confirm=None) -> bool:
    try:
        with workspace_pin_commit(owner, revision) as current:
            if not current or confirm is not None and not confirm():
                return False
            _move_retention_payload(source, target)
    except BlockingIOError:
        return False
    return True


# LLM: 补偿不能覆盖重新出现的源路径；逐件尽力恢复，任何失败都保留目标副本和未完成状态。
# 函数用途: 逆序还原本次确已原子移走的文件，返回是否全部补偿成功。
def _rollback_retention_moves(moved):
    restored = True
    for source, target in reversed(moved):
        try:
            src_path, dst_path = Path(source), Path(target)
            if not _retention_path_exists(dst_path):
                restored = restored and _retention_path_exists(src_path)
                continue
            if _retention_path_exists(src_path):
                restored = False
                continue
            _move_retention_payload(dst_path, src_path)
        except (OSError, ValueError, sqlite3.Error):  # keep: retention_rollback_failed preserves partial trash payload and marks restored=False
            restored = False
    return restored


# LLM: 仅全部补偿成功才移除自有容器；补偿失败保留payload和pending，即使墓碑仍为trashed也不能清理。
# 函数用途: 收口失败事务，留下不会被按龄清理的可恢复材料。
def _finish_failed_trash(destination, *, action, payload, now, restored):
    if restored:
        shutil.rmtree(destination, ignore_errors=True)
        return
    try:
        _write_tombstone(destination, action=action, payload=payload, now=now, status="recovery_required")
    except Exception:
        pass


def _subagent_scratch_state_paths(home, action) -> tuple[Path, Path] | None:
    authority = action.authority_path
    if authority is None:
        return None
    paths = subagent_scratch_paths(Path(home.owner_home_dir), action.path)
    if paths is None:
        return None
    parent, run = paths
    return (parent, authority) if _subagent_state_path(run) == authority else None


def _subagent_scratch_unpinned(home, action, pinned_ids, state_paths) -> bool:
    if pinned_ids is None or _subagent_scratch_state_paths(home, action) != state_paths:
        return False
    parent_path, authority = state_paths
    owner = Path(home.owner_home_dir)
    try:
        parent_bytes = read_bytes_beneath(owner, parent_path.relative_to(owner).parts,
                                          max_bytes=STORAGE_LANE_SLICE_BYTES)
        if parent_bytes is None:
            return False
        parent = json.loads(parent_bytes)
        if (not isinstance(parent, dict) or not subagent_scratch_parent_terminal(parent)
                or subagent_scratch_parent_pinned(parent, pinned_ids)):
            return False
        child_bytes = read_bytes_beneath(owner, authority.relative_to(owner).parts, max_bytes=STORAGE_LANE_SLICE_BYTES)
        if child_bytes is None or not _fingerprint_matches(
            action.authority_fingerprint, hashlib.sha256(child_bytes).hexdigest(),
        ):
            return False
        child = json.loads(child_bytes)
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(child, dict) and bool(child) and not subagent_scratch_child_protected(child, authority, pinned_ids)


# LLM: task/tool/subagent的权威状态、目录及摘要均须不变；同卷原子移动，EXDEV拒绝且补偿失败保留payload。
# 函数用途: 将一棵过期目录连同 tombstone 安全移动。
def _trash_tree(
    *,
    home: object,
    action: MemoryRetentionAction,
    now: datetime,
    pinned_ids=None,
    task_pins=None,
    workspace_revision=None,
) -> MemoryRetentionAction:
    if not action.path.exists():
        return replace(action, status="missing")
    completed_pins = pinned_ids if action.category == "completed_task" else None
    if (not _authority_still_eligible(action, completed_task_pinned_ids=completed_pins)
            or not _fingerprint_matches(action.source_fingerprint, tree_fingerprint(action.path))):
        return replace(action, status="state_changed")
    with ExitStack() as locks:
        completed_children = None
        completed_ids = None
        scratch_paths = None
        if action.category == "completed_task":
            try:
                locks.enter_context(locked_json_path(action.authority_path, blocking=False))
            except BlockingIOError:
                return replace(action, status="state_changed")
            if task_pins is None or not _authority_still_eligible(action, completed_task_pinned_ids=pinned_ids):
                return replace(action, status="state_changed")
            row = read_json_object_report(action.authority_path, context="memory_retention.task_commit").payload
            if not row or not completed_task_children_allow(task_pins, action.path, task_pins.held_task_ids):
                return replace(action, status="state_changed")
            completed_children = task_pins.completed_task_children[action.path]
            completed_ids = set(completed_children[1])
            completed_ids.update(row.get("child_run_ids", ()))
            completed_ids.update(value.strip() for name in ("task_id", "run_id", "primary_run_id")
                                 if isinstance(value := row.get(name), str) and value.strip())
        if action.category == "subagent_scratch":
            state_paths = _subagent_scratch_state_paths(home, action)
            if state_paths is None:
                return replace(action, status="state_changed")
            parent, authority = state_paths
            scratch_paths = (parent, authority.parent)
            # 父→canonical→legacy；旧状态在役时也阻止 canonical 在移动前接管。
            try:
                for path in dict.fromkeys((parent, authority.with_name("canonical_state.json"), authority)):
                    locks.enter_context(locked_json_path(path, blocking=False))
            except BlockingIOError:
                return replace(action, status="state_changed")
            if not _subagent_scratch_unpinned(home, action, pinned_ids, state_paths):
                return replace(action, status="state_changed")
        if action.category == "tool_output" and (
            action.authority_path is None or action.path != action.authority_path.parent / "blobs/tool_outputs"
        ):
            owner = Path(home.owner_home_dir)
            paths = subagent_scratch_paths(owner, action.path)
            if paths is None:
                return replace(action, status="state_changed")
            parent, run = paths
            scratch_paths = paths
            try:
                for path in (parent, run / "canonical_state.json", run / "state.json"):
                    locks.enter_context(locked_json_path(path, blocking=False))
            except BlockingIOError:
                return replace(action, status="state_changed")
            if (parent != action.authority_path or pinned_ids is None
                    or not _authority_still_eligible(action, completed_task_pinned_ids=pinned_ids)
                    or subagent_scratch_currently_protected(owner, paths, pinned_ids)):
                return replace(action, status="state_changed")
        workspace_identity = (subagent_scratch_trash_identity(Path(home.owner_home_dir), scratch_paths)
                              if scratch_paths is not None else None)
        if completed_children is not None:
            workspace_identity = {
                "schema": "completed-task-children.v1",
                "ids": sorted(completed_ids),
                "agents_generation": list(completed_children[0]) if completed_children[0] is not None else None,
            }
        destination = _validated_destination(home, action)
        payload = destination / "payload"
        _begin_trash(destination, action=action, payload=payload, now=now)
        moved = []
        try:
            if completed_children is not None:
                moved_current = _workspace_pin_move(
                    Path(home.owner_home_dir), workspace_revision, action.path, payload,
                    confirm=lambda: task_children_generation(action.path) == completed_children[0],
                )
            else:
                moved_current = _workspace_pin_move(Path(home.owner_home_dir), workspace_revision, action.path, payload)
            if not moved_current:
                _finish_failed_trash(destination, action=action, payload=payload, now=now, restored=True)
                return replace(action, status="state_changed")
            moved.append((action.path, payload))
            options = {"workspace_identity": workspace_identity} if workspace_identity is not None else {}
            _commit_trash(destination, action=action, payload=payload, now=now, **options)
        except Exception:
            _finish_failed_trash(destination, action=action, payload=payload, now=now,
                                 restored=_rollback_retention_moves(moved))
            raise
        return replace(action, status="trashed")


def _retire_snapshot_lock(home, lock, proof, now):
    """提交后只试原路径、原代次的一把现存孤锁；不创建父目录或新锁。"""
    try:
        descriptor, identities = _snapshot_lock_parent(home, lock)
        try:
            def confirm(info):
                if _snapshot_lock_digest(identities, lock.name, info) != proof:
                    return False
                checked, current = _snapshot_lock_parent(home, lock)
                os.close(checked)
                return current == identities

            return _cleanup_orphan_lock_at(descriptor, lock.name, current=now.timestamp(), confirm=confirm)
        finally:
            os.close(descriptor)
    except (OSError, ValueError, RuntimeError):  # keep: skipped is this action's recorded status; after a committed move the lock stays and the next scan plans it again
        return False


def _trash_kept_file(
    *,
    home: object,
    action: MemoryRetentionAction,
    now: datetime,
) -> MemoryRetentionAction:
    from ..user_space import kept_files

    try:
        with locked_json_path(action.path, blocking=False):
            hit = kept_files.read_with_stat(action.path)
            if hit is None:
                return replace(action, status="missing")
            raw, kstat = hit
            digest = hashlib.sha256(raw).hexdigest()
            if (
                not _fingerprint_matches(action.source_fingerprint, digest)
                or action.cutoff_timestamp is None
                or (kstat.st_mtime_ns / 1_000_000_000) >= action.cutoff_timestamp
            ):
                return replace(action, status="state_changed")
            destination = _validated_destination(home, action)
            payload = destination / "payload"
            _begin_trash(destination, action=action, payload=payload, now=now)
            removed_from_db = False
            try:
                ensure_private_dir(payload.parent)
                fd = os.open(payload, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(raw)
                    handle.flush()
                    os.fsync(handle.fileno())
                kept_files.remove(action.path)
                removed_from_db = True
                _commit_trash(destination, action=action, payload=payload, now=now)
            except BaseException:
                restored = not removed_from_db
                if removed_from_db:
                    kept_files.write(action.path, raw, mtime_ns=kstat.st_mtime_ns)
                    restored = True
                try:
                    payload.unlink()
                except FileNotFoundError:  # absent: trash payload file was not created before failure
                    pass
                _finish_failed_trash(destination, action=action, payload=payload, now=now, restored=restored)
                raise
            return replace(action, status="trashed")
    except BlockingIOError:  # keep: state_changed is this action's status when a concurrent writer holds the kept row
        return replace(action, status="state_changed")


# LLM: 单文件摘要必须合法且相等；首次墓碑失败只删自有空目录，移动不复制，补偿失败保留payload。
#   没有authority状态文件可核对，按"计划时字节指纹 + cutoff"重验证；
#   文件在 plan 之后被改过或变新都跳过（state_changed）。移走最后一个文件后顺手删空的父目录
#   （仅空目录，沿用 home_layout._remove_dir_if_empty 的口径），例如快照的日期目录。
# 函数用途: 把一个过期单文件（快照 / 工具清单）连同 tombstone 安全移入可恢复回收站。
def _trash_file(
    *,
    home: object,
    action: MemoryRetentionAction,
    now: datetime,
) -> MemoryRetentionAction:
    if not action.path.exists():
        return replace(action, status="missing")
    if (
        action.path.is_symlink()
        or not _fingerprint_matches(action.source_fingerprint, file_fingerprint(action.path))
        or action.cutoff_timestamp is None
        or action.path.stat().st_mtime >= action.cutoff_timestamp
    ):
        return replace(action, status="state_changed")
    destination = _validated_destination(home, action)
    payload = destination / "payload"
    lock = action.path.with_name(action.path.name + ".lock")
    proof = (_snapshot_lock_proof(home, lock, now.timestamp(), moving=True)
             if action.category == "context_bundle_snapshot" else "")
    _begin_trash(destination, action=action, payload=payload, now=now)
    moved = []
    try:
        _move_retention_payload(action.path, payload)
        moved.append((action.path, payload))
        _prune_empty_directory(action.path.parent)
        _commit_trash(destination, action=action, payload=payload, now=now)
    except Exception:
        _finish_failed_trash(destination, action=action, payload=payload, now=now,
                             restored=_rollback_retention_moves(moved))
        raise
    # 必须在提交及其补偿区间之外：退锁失败绝不能撤销已经落稳的墓碑。
    if proof:
        _retire_snapshot_lock(home, lock, proof, now)
    return replace(action, status="trashed")


# LLM: 仅删除已经空掉的直接父目录；rmdir 原子拒绝有新内容的目录，绝不递归删除未规划的子目录或链接。
# 函数用途: 文件回收后尝试移除空日期目录，失败不改变已完成的回收结果。
def _prune_empty_directory(directory: Path) -> None:
    try:
        with private_directory(directory.parent) as folder:
            os.rmdir(directory if folder is None else directory.name, dir_fd=folder)
    except OSError:
        pass


# LLM: 调用方负责捕获OSError/NoFollowPathError；仅打开root以下祖先FD作年龄观察，每个FD原栈关闭，不执行删除。
# 函数用途: 核对目标的所有中间祖先都不新于cutoff，根目录不参与年龄判断。
def _ephemeral_ancestors_expired(root: Path, parts: tuple[str, ...], cutoff: float) -> bool:
    for depth in range(1, len(parts)):
        ancestor = open_directory_beneath(root, parts[:depth], require_dir_fd=True)
        try:
            if os.fstat(ancestor).st_mtime > cutoff:
                return False
        finally:
            os.close(ancestor)
    return True


# LLM: 只接受根以下相对目录；有cutoff时逐段nofollow打开并核验所有祖先FD的mtime，根不参与年龄判断且始终不删。
#   目标也核验mtime<=cutoff；dirfd rmdir原子拒绝非空，链接和文件系统竞争只跳过，不声称mtime是原子CAS。
# 函数用途: 删除一个过期空临时目录；任何新鲜祖先都保护整条分支，不跨链接或删根。
def _remove_empty_ephemeral_dir(root: Path, parts: tuple[str, ...], *, before: float | None = None) -> bool:
    if not parts:
        return False
    try:
        if before is not None and not _ephemeral_ancestors_expired(root, parts, before):
            return False
        descriptor = open_directory_beneath(root, parts[:-1], require_dir_fd=True)
        try:
            info = os.stat(parts[-1], dir_fd=descriptor, follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode) or (before is not None and info.st_mtime > before):
                return False
            os.rmdir(parts[-1], dir_fd=descriptor)
            return True
        finally:
            os.close(descriptor)
    except (OSError, NoFollowPathError):
        return False


# LLM: 文件删除收尾传入action cutoff；无cutoff保持原内部调用口径，非空/新鲜/链接/越界即停，不删除规范根。
# 函数用途: 向上清理过期且已空的祖先；unlink刷新mtime后保守保留父目录，失败不影响已完成的文件删除。
def _prune_ephemeral_parents(root: Path, directory: Path, *, cutoff: float | None = None) -> None:
    try:
        parts = directory.relative_to(root).parts
    except ValueError:
        return
    while parts and _remove_empty_ephemeral_dir(root, parts, before=cutoff):
        parts = parts[:-1]


# LLM: 只扫描既有普通根，自底向上不跟随链接；每个目录共用同一cutoff并由删除函数重核整条祖先链。
#   扫描在门外、rmdir逐次入原短门；不额外回溯删除，以保留逐目录removed计数及短门边界。
# 函数用途: 回收至少闲置一小时且祖先也过期的空子目录，不创建或删除根目录。
def _prune_empty_ephemeral_dirs(root: Path, *, now: float, min_age_seconds: float = 3600.0,
                                 commit_transition=None, allowed=None) -> int:
    try:
        descriptor = open_directory_beneath(root, (), require_dir_fd=True)
    except (OSError, NoFollowPathError):
        return 0
    removed = 0
    cutoff = now - min_age_seconds
    try:
        for directory, _dirs, _files, _fd in os.fwalk(".", topdown=False, follow_symlinks=False, dir_fd=descriptor):
            parts = Path(directory).parts
            if not parts:
                continue
            if allowed is not None and not allowed():
                break  # 调用方的删除许可已撤（如直接路径上新写入的法律保留）：剩余目录一个都不再碰。
            # LLM: 绑定本次相对目录，真实年龄和空目录仍由原写步骤重新验证。
            # 函数用途: 对本次枚举目录执行一个有界rmdir步骤。
            def operation(parts=parts):
                return _remove_empty_ephemeral_dir(root, parts, before=cutoff)
            removed += bool(_commit_step(operation, commit_transition))
    except OSError:
        pass
    finally:
        os.close(descriptor)
    return removed


# LLM: trash purge须核对合法tombstone和整棵容器摘要，任何坏成员拒绝永久删除。
# 函数用途: 永久删除超过 trash_days 的 retention 容器。
def _delete_tree(action: MemoryRetentionAction, *, home=None, pins=None, config=None,
                 workspace_revision=None) -> MemoryRetentionAction:
    from .conversation_rows import ConversationHold, finish_usage_purge, usage_purge_case

    if not action.path.exists():
        return replace(action, status="missing")
    if not _authority_still_eligible(action) or not _fingerprint_matches(action.source_fingerprint, tree_fingerprint(action.path)):
        return replace(action, status="state_changed")
    if pins is None or trash_payload_pinned(pins, action.path, []):
        return replace(action, status="state_changed")
    tombstone = read_json_object_report(action.path / "tombstone.json", context="memory_retention.trash")
    if tombstone.load_error is not None:
        return replace(action, status="state_changed")
    usage_case = None
    with ExitStack() as locks:
        if tombstone.payload.get("category") == "conversation":
            if not curator_dependency_proof_current(pins, read_live_extraction_switch(home, config)):
                return replace(action, status="state_changed")
            source = tombstone.payload.get("source_path")
            if not isinstance(source, str):
                return replace(action, status="state_changed")
            thread = Path(source)
            if thread.suffix != ".json" or thread.parent.name != "threads" or thread.stem in {"", ".", ".."}:
                return replace(action, status="state_changed")
            owner = Path(home.owner_home_dir)
            if thread.is_relative_to(owner):
                hot = thread.parent.parent / "messages" / thread.with_suffix(".jsonl").name
                _assert_safe_target(hot, (owner,))
                locks.enter_context(locked_json_path(hot, blocking=False))
                locks.enter_context(locked_file_transition(thread, blocking=False))
            archived = action.path / "payload" / "messages" / thread.with_suffix(".jsonl").name
            _assert_safe_target(archived, (action.path,))
            locks.enter_context(quiesce_transcript_derived(archived))
            if not _authority_still_eligible(action):
                return replace(action, status="state_changed")
            try:
                usage_case = usage_purge_case(home, action.path, tombstone.payload, thread)
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RuntimeError) as exc:  # keep: 不可确认同行恢复与属主时不授予删行权，记录种类。
                usage_case = ConversationHold("retirement_row_proof_unreadable", type(exc).__name__)
        completed_proof = tombstone.payload.get("workspace_identity")
        if (tombstone.payload.get("category") in {"subagent_scratch", "tool_output"}
                or tombstone.payload.get("category") == "completed_task"
                and isinstance(completed_proof, dict) and completed_proof.get("schema") == "completed-task-children.v1"):
            owner = Path(home.owner_home_dir)
            payload = action.path / "payload"
            detached = action.path / _TRASH_PURGE_PAYLOAD
            if detached.exists():
                if payload.exists() or detached.is_symlink() or not detached.is_dir():
                    return replace(action, status="state_changed")
            elif payload.exists() and not _workspace_pin_move(owner, workspace_revision, payload, detached):
                return replace(action, status="state_changed")
            # 墓碑保留到最后。途中退出时下轮仍可用原来源身份和现有容器摘要继续核验。
            if detached.exists():
                shutil.rmtree(detached)
        shutil.rmtree(action.path)
        if usage_case is not None:
            try:
                count, hold = finish_usage_purge(home, usage_case)
            except (OSError, sqlite3.Error, ValueError, TypeError, RuntimeError) as exc:  # keep: 文件容器已清，但未提交的用量事务不等于成功；单独保留计数。
                count, hold = 0, ConversationHold("usage_transaction_not_confirmed", type(exc).__name__)
            return replace(action, status="deleted", removed_usage_rows=count, preservation_reason=hold.code,
                           reason=f"{action.reason}; {hold.detail}" if hold.detail else action.reason)
    return replace(action, status="deleted")


# LLM: 回调锁内暂存删除增量，原子更新确认返回才进入已提交补偿日志；未知提交不能自动复活并发删除。
# 函数用途: 删除指向被回收会话的索引项，并留下本事务的增量补偿日志。
def _remove_conversation_index(path, thread_id, removed):
    pending = {}

    def remove(current):
        pending.update({key: value for key, value in current.items() if str(value) == thread_id})
        return {key: value for key, value in current.items() if str(value) != thread_id}

    update_json_file_atomic(path, remove)
    removed.update(pending)


# LLM: 在原索引原子回调内只补缺失键；并发新增项与重新绑定的同名键均保留。
# 函数用途: 用删除增量恢复会话路由，不覆盖任何并发索引更新。
def _restore_conversation_index(path, removed):
    if not removed:
        return

    def restore(current):
        return {**{key: value for key, value in removed.items() if key not in current}, **current}

    update_json_file_atomic(path, restore)


# LLM: 规范账本原锁保护线程；共享库只修改当前线程的行，旧文件须另证无活跃 SQLite 句柄。
# 函数用途: 按固定顺序锁定用量投影，并保护仍需搬移的旧数据库家族。
def _lock_usage_projections(locks, index, *, payload=None):
    legacy = index.legacy_path
    archived = payload / "model_usage" / legacy.name if payload is not None else legacy
    present = {path for path in (legacy, archived) if path.exists() or path.is_symlink()}
    for path in sorted((index.path, legacy) if present else (index.path,)):
        locks.enter_context(locked_json_path(path))
    if present:
        # 代次沿规范路径；回收容器中不创建新的锁侧车或改变成员清单。
        locks.enter_context(runtime_db_generation_guard(legacy, exclusive=True, create_intent=False))
    for path in sorted(present):
        require_plain_sqlite_files(path)
        locks.enter_context(sqlite_connections_locked_out(path))


# LLM: 节点库的每条连接都持有代次共享锁直到关闭，EX 门证明本进程和别的进程都没有连接：此后读它的正文、搬走它都碰不到
#   别人的 SQLite 锁。有人正在读这个会话时抛 RuntimeDatabaseDeferred，本次不动，下一轮再来。回收容器里不建锁侧车。
# 函数用途: 会话有转写节点库时（原处或回收容器里），在整个事务期间排空并排除它的连接。
def _drain_node_store(locks, messages, *, payload=None):
    nodes = messages.parent / "archive" / messages.stem / "index" / NODE_DATABASE_NAME
    copies = [nodes] if payload is None else [nodes, payload / nodes.relative_to(messages.parent.parent)]
    if any(os.path.lexists(path) for path in copies):
        locks.enter_context(runtime_db_generation_guard(nodes, exclusive=True, create_intent=False))


# LLM: 与消息writer同锁序；锁内重验摘要、绑定、active task、cutoff及快路投影，提交后才追加退休证明。
#   并重新枚举热/清单/暂存/冷段/索引完整成员；集合或指纹与规划不一致就放弃本轮，绝不搬半套或漏下冷段。
#   保持消息 -> 线程次序，再依原用量 append-once -> JSON -> SQLite 投影锁取锁，最后取观察 JSON 锁；
#   观察写者释放 JSON 锁后才更新线程，不把持有 SQLite 连接的文件移入回收站。
#   移动及索引增量独立补偿，失败保留副本；提交后只rmdir本线程已空的冷目录，不碰*.lock侧车与共享archive根。
# 函数用途: 将过期线程及其完整转写本、观察/用量家族、附属文件移入同一回收容器。
def _trash_conversation(
    *,
    home: object,
    action: MemoryRetentionAction,
    now: datetime,
    scan_budget=None,
    config: object = None,
    pins=None,
    wake_indexes: dict[Path, _WakeFamilyIndex] | None = None,
) -> MemoryRetentionAction:
    from ..conversation.store import ConversationStore
    from ..user_space import kept_files
    from .conversation_rows import conversation_hold, open_session_task_parties, usage_at_retirement

    action_is_kept = kept_files.active_ref(action.path) is not None
    if not (kept_files.exists(action.path) if action_is_kept else action.path.exists()):
        return replace(action, status="missing")
    root = action.path.parent.parent
    if action.path.parent.name != "threads" or action.path.name != f"{action.record_id}.json":
        return replace(action, status="state_changed")
    messages = root / "messages" / f"{action.record_id}.jsonl"
    with ExitStack() as locks:
        locks.enter_context(locked_json_path(messages))
        locks.enter_context(locked_file_transition(action.path))
        try:
            raw_thread = (
                kept_files.read(action.path).decode("utf-8")
                if action_is_kept
                else action.path.read_text(encoding="utf-8")
            )
            payload = json.loads(raw_thread)
            thread = ConversationThread.from_dict(payload)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
            return replace(action, status="state_changed")
        if (
            thread.thread_id != action.record_id
            or thread.active_task_ids
            or action.cutoff_timestamp is None
            or thread.updated_at >= action.cutoff_timestamp
        ):
            return replace(action, status="state_changed")
        store = ConversationStore(root, initialize=False)
        hold = conversation_hold(store, thread, lambda: open_session_task_parties(store))
        if hold is not None:
            return replace(action, status="state_changed", preservation_reason=hold.code,
                           reason=hold.detail or hold.code)
        if thread.metadata.get("thread_kind") == "scheduled":
            from ..conversation.thread_read_index import scheduled_thread_terminal_proof

            if scan_budget is not None and scan_budget.exhausted():
                raise ReferencePinScanPending()
            proof = scheduled_thread_terminal_proof(home, thread, action.cutoff_timestamp, scan_budget=scan_budget)
            if proof.get("status") != "settled":
                return replace(action, status="state_changed")
        # 先拒绝已知不安全的家族目录，避免为外部链接目标创建锁侧车；取得原写锁后再完整复读。
        observation, usage = _conversation_ledger_active_paths(root, thread.thread_id)
        member_errors = []
        for active in (observation, usage):
            _conversation_ledger_member_paths(active, member_errors, "MEMORY_RETENTION_CONVERSATION_LEDGER_UNREADABLE")
        if member_errors:
            return replace(action, status="state_changed")
        locks.enter_context(locked_file_transition(usage.with_name(f".{usage.name}.append-once")))
        locks.enter_context(locked_json_path(usage))
        usage_index = UsageIndex(usage, thread.thread_id)
        _lock_usage_projections(locks, usage_index)
        locks.enter_context(locked_json_path(observation))
        wake_index = None if wake_indexes is None else wake_indexes.setdefault(root, _WakeFamilyIndex(root / "wake_queue"))
        members, member_errors = _conversation_related_paths(root, thread, wake_index=wake_index)
        if thread.thread_id.startswith("thread-subagent-"):
            policy, policy_error = _load_policy(Path(home.owner_retention_json))
            if policy_error is not None or policy is None:
                return replace(action, status="state_changed")
            normal_cutoff = now.timestamp() - policy.conversation_days * _DAY_SECONDS
            if action.cutoff_timestamp > normal_cutoff and (
                policy.subagent_thread_days <= 0
                or not _subagent_run_settled(home, thread.thread_id[len("thread-"):], action.cutoff_timestamp)
            ):
                return replace(action, status="state_changed")
        if (
            member_errors
            or set(members) != set(action.related_paths)
        ):
            return replace(action, status="state_changed")
        for path in action.related_paths:
            _assert_safe_target(path, (root,))
        _drain_node_store(locks, messages)
        locks.enter_context(quiesce_transcript_derived(messages))
        bindings_path = root / "channel_bindings.json"
        latest_path = root / "user_latest_threads.json"
        bindings = _read_index(bindings_path)
        latest = _read_index(latest_path)
        if thread.thread_id in bindings.values() or thread.thread_id in latest.values():
            return replace(action, status="state_changed")
        generation = action.curator_switch or read_live_extraction_switch(home, config)

        def still_current():
            current = read_live_extraction_switch(home, config)
            return (current == generation and current.state != "unknown"
                    and (pins is None or curator_dependency_proof_current(pins, current)))

        removed_bindings, removed_latest = {}, {}
        index_update_pending = False
        destination = _validated_destination(home, action)
        payload_root = destination / "payload"
        moved: list[tuple[Path, Path]] = []
        moved_kept: list[tuple[Path, Path, bytes, int]] = []
        try:
            usage_rows = usage_at_retirement(home, root, thread.thread_id)
        except (OSError, sqlite3.Error, ValueError, TypeError, RuntimeError) as exc:  # keep: 用量权威读错时保持原线程，不把空见证写入墓碑。
            return replace(action, status="state_changed", preservation_reason="usage_witness_unreadable",
                           reason=type(exc).__name__)
        _begin_trash(destination, action=action, payload=payload_root, now=now)
        try:
            fingerprints = {}
            auth_fp = file_fingerprint(action.path)
            if action_is_kept and not valid_fingerprint(auth_fp):
                auth_fp = hashlib.sha256(kept_files.read(action.path)).hexdigest()
            source_fp = paths_fingerprint(action.related_paths, member_fingerprints=fingerprints)
            if not valid_fingerprint(source_fp) and any(kept_files.active_ref(p) is not None for p in action.related_paths):
                fingerprints.clear()
                mat = []
                for item_path in sorted(action.related_paths, key=str):
                    if kept_files.active_ref(item_path) is not None:
                        item_digest = hashlib.sha256(kept_files.read(item_path)).hexdigest()
                    else:
                        item_digest = file_fingerprint(item_path)
                    if not valid_fingerprint(item_digest):
                        source_fp = "unreadable"
                        break
                    fingerprints[item_path] = item_digest
                    mat.append(f"{item_path}:{item_digest}")
                else:
                    source_fp = hashlib.sha256("\n".join(mat).encode("utf-8")).hexdigest()
            if (not _fingerprint_matches(action.authority_fingerprint, auth_fp)
                    or not _fingerprint_matches(action.source_fingerprint, source_fp)
                    or not conversation_extraction_proof_current(home, config, action, root, thread,
                                                                  budget=scan_budget, pins=pins)):
                raise _ConversationProofChanged
            for source in action.related_paths:
                relative = source.relative_to(root)
                target = payload_root / relative
                ensure_private_dir(target.parent)
                if kept_files.active_ref(source) is not None:
                    found_kept = kept_files.read_with_stat(source)
                    if found_kept is None:
                        raise FileNotFoundError(source)
                    raw_kept, st_kept = found_kept
                    write_private_text_file_atomic_unlocked(target, raw_kept.decode("utf-8"))
                    os.utime(target, ns=(st_kept.st_mtime_ns, st_kept.st_mtime_ns))
                    kept_files.remove(source)
                    moved_kept.append((source, target, raw_kept, st_kept.st_mtime_ns))
                    if source == action.path:
                        from ..conversation.store_layout import ConversationStorage
                        from ..conversation.store_threads import (
                            ThreadStore,
                            _drop_cached_thread,
                            _drop_thread_overlay,
                        )
                        from ..conversation.thread_read_index import publish_thread

                        _drop_thread_overlay(source)
                        _drop_cached_thread(source)
                        publish_thread(ThreadStore(ConversationStorage(root, initialize=False)), source)
                else:
                    _move_retention_payload(source, target)
                    moved.append((source, target))
            index_update_pending = True
            _remove_conversation_index(bindings_path, thread.thread_id, removed_bindings)
            _remove_conversation_index(latest_path, thread.thread_id, removed_latest)
            index_update_pending = False
            members = {str(source.relative_to(root)): digest for source, digest in fingerprints.items()}
            _commit_trash(destination, action=action, payload=payload_root, now=now, confirm=still_current,
                          members=members, usage_rows=usage_rows)
        except Exception as exc:
            restored = _rollback_retention_moves(moved)
            for source, target, raw_kept, mtime_ns in reversed(moved_kept):
                try:
                    if not kept_files.exists(source):
                        kept_files.write(source, raw_kept, mtime_ns=mtime_ns)
                    if target.exists():
                        target.unlink()
                except (OSError, sqlite3.Error):  # keep: 回滚恢复失败标记 restored=False 进入显式恢复状态
                    restored = False
            restored = restored and not index_update_pending
            for index_path, removed in ((bindings_path, removed_bindings), (latest_path, removed_latest)):
                try:
                    _restore_conversation_index(index_path, removed)
                except Exception:
                    restored = False
            _finish_failed_trash(destination, action=action, payload=payload_root, now=now, restored=restored)
            if isinstance(exc, _ConversationProofChanged):
                if restored:
                    return replace(action, status="state_changed")
                raise OSError("CURATOR_RETENTION_MOVE_RECOVERY_REQUIRED") from exc
            raise
        for archive in (root / "messages" / "archive" / thread.thread_id,
                        archive_dir_for(observation), archive_dir_for(usage)):
            _prune_transcript_archive_dirs(archive, moved)
        # 只有所有者内已提交的回收可成为退休证明；追加失败不得触发上面的移动回滚。
        if root.is_relative_to(Path(home.owner_home_dir)):
            try:
                append_retired_thread(home, thread_id=thread.thread_id, conversation_root=root,
                    action_id=action.action_id, trash_container=destination, retired_at=now.timestamp())
            except OSError:
                logging.getLogger(__name__).warning("RETIRED_THREAD_JOURNAL_APPEND_FAILED %s", thread.thread_id)
    return replace(action, status="trashed")


def _restore_curator_conversation(home, action, pins, *, config):
    from ..user_space import kept_files

    owner = Path(home.owner_home_dir)
    row = pins.curator_retirements.get(action.path)
    if row is None:
        return replace(action, status="state_changed")
    root = owner / row["conversation_root"]
    trash = Path(home.owner_trash_dir) / "retention" / "conversation"
    if action.path.parent != trash or action.destination != root or action.record_id != row["thread_id"]:
        return replace(action, status="state_changed")
    _assert_safe_target(root, (owner,))
    thread = Path("threads") / f"{action.record_id}.json"
    payload = action.path / "payload"
    if kept_files.open_transaction(kept_files.db_path_for_root(owner, "user")) is not None:
        raise _restore_unresolved("outer owner transaction has not committed")
    with ExitStack() as locks:
        hot = root / "messages" / f"{action.record_id}.jsonl"
        locks.enter_context(locked_json_path(hot))
        locks.enter_context(locked_file_transition(root / thread))
        locks.enter_context(quiesce_transcript_derived(hot, payload / "messages" / hot.name))
        tombstone = action.path / "tombstone.json"
        report = read_json_object_report(tombstone, context="memory_retention.curator_restore")
        current = read_live_extraction_switch(home, config)
        meta = report.payload
        if (report.load_error is not None or action.curator_switch != current
                or not curator_dependency_proof_current(pins, current)
                or not _retired_conversation_matches(owner, row, action.path, meta)
                or not _fingerprint_matches(action.authority_fingerprint, file_fingerprint(tombstone))
                or not _fingerprint_matches(action.source_fingerprint, tree_fingerprint(action.path))):
            return replace(action, status="state_changed")
        started = _curator_restore_started(action.path, row, meta)
        if not started and _trash_curator_dependency(pins, action.path, meta, config) != "needed":
            return replace(action, status="state_changed")
        intent = meta.get("restore")
        members = meta.get("members")
        if "restore" in meta:
            if not isinstance(intent, dict) or intent.get("action_id") != action.action_id:
                raise _restore_unresolved("restore intent does not match the recovery action")
            members = intent.get("members")
        observation, usage = _conversation_ledger_active_paths(root, action.record_id)
        for active in (observation, usage):
            if active.resolve(strict=False) != active:
                raise _restore_unresolved(f"ledger path is redirected at {active.relative_to(root)}")
        locks.enter_context(locked_file_transition(usage.with_name(f".{usage.name}.append-once")))
        locks.enter_context(locked_json_path(usage))
        _lock_usage_projections(locks, UsageIndex(usage, action.record_id), payload=payload)
        locks.enter_context(locked_json_path(observation))
        _drain_node_store(locks, hot, payload=payload)
        if intent is None and "members" not in meta:
            members = _legacy_restore_members(payload, root, thread, started)
        transfers = _curator_restore_transfers(payload, root, thread, members, started, has_intent=intent is not None)
        if action.path in pins.curator_unpublished and pins.curator_journal_source is not None:
            # Reuse the bounded journal scan under the append lock. A lost acknowledgment
            # changes the stamp, so the next pass sees the existing row instead of duplicating it.
            try:
                append_retired_thread(home, thread_id=action.record_id, conversation_root=root,
                    action_id=row["action_id"], trash_container=action.path, retired_at=row["retired_at"],
                    confirm=lambda: _curator_source_current(*pins.curator_journal_source))
            except OSError:
                logging.getLogger(__name__).warning("RETIRED_THREAD_JOURNAL_REPAIR_FAILED %s", action.record_id)
        if intent is None:
            meta["restore"] = {"action_id": action.action_id, "members": members}
            write_private_json_file_atomic(tombstone, meta)

        moved = []
        moved_kept_restore: list[tuple[Path, Path, bytes, int]] = []
        try:
            for source, target in transfers:
                if file_fingerprint(target) != "missing":
                    raise _restore_unresolved(f"destination appeared at {target.relative_to(root)}")
                if kept_files.active_ref(target) is not None:
                    raw_source = source.read_bytes()
                    st_source = source.stat(follow_symlinks=False)
                    kept_files.write(target, raw_source, mtime_ns=st_source.st_mtime_ns)
                    source.unlink()
                    moved_kept_restore.append((source, target, raw_source, st_source.st_mtime_ns))
                else:
                    ensure_private_dir(target.parent)
                    _move_retention_payload(source, target)
                    moved.append((source, target))
        except Exception:
            # A move can raise after publishing metadata. Never undo its prerequisites.
            if file_fingerprint(root / thread) == "missing":
                _rollback_retention_moves(moved)
                for source, target, raw_source, mtime_ns in reversed(moved_kept_restore):
                    ensure_private_dir(source.parent)
                    write_private_text_file_atomic_unlocked(source, raw_source.decode("utf-8"))
                    os.utime(source, ns=(mtime_ns, mtime_ns))
                    kept_files.remove(target)
            raise

        # Keep the intent until all canonical files are verified and trash cleanup is done.
        if _curator_restore_transfers(payload, root, thread, members, True, has_intent=True):
            raise _restore_unresolved("the canonical family is incomplete after moving")
        if kept_files.active_ref(root / thread) is not None:
            from ..conversation.store_layout import ConversationStorage
            from ..conversation.store_threads import ThreadStore, _drop_cached_thread
            from ..conversation.thread_read_index import publish_thread

            _drop_cached_thread(root / thread)
            publish_thread(ThreadStore(ConversationStorage(root, initialize=False)), root / thread)
        lock = tombstone.with_suffix(tombstone.suffix + ".lock")
        marker = action.path / _TRASH_COMMIT_PENDING
        if any(path not in {tombstone, lock, marker, payload} for path in action.path.iterdir()):
            raise _restore_unresolved("the trash container contains unexpected recovery data")
        if payload.exists():
            shutil.rmtree(payload)
        marker.unlink(missing_ok=True)
        # Only this thread-locked transaction writes the tombstone in this container.
        lock.unlink(missing_ok=True)
        tombstone.unlink()
        action.path.rmdir()
    return replace(action, status="restored")


def _restore_unresolved(reason):
    return OSError(
        f"CURATOR_RETENTION_RESTORE_UNRESOLVED: {reason}. "
        "Recovery data was retained. Verify the canonical and trash copies before retrying."
    )


def _legacy_restore_members(payload, root, thread_path, started):
    from ..user_space import kept_files

    source = payload / thread_path
    if file_fingerprint(source) == "missing" and started:
        source = root / thread_path
    if not valid_fingerprint(file_fingerprint(source)):
        raise _restore_unresolved("thread metadata is unavailable")
    raw_thread = (
        kept_files.read(source).decode("utf-8")
        if kept_files.active_ref(source) is not None
        else source.read_text(encoding="utf-8")
    )
    thread = ConversationThread.from_dict(json.loads(raw_thread))
    if thread.thread_id != thread_path.stem:
        raise _restore_unresolved("thread metadata belongs to another thread")
    trashed, errors = _conversation_related_paths(payload, thread)
    live, live_errors = _conversation_related_paths(root, thread) if started else ((), [])
    members = {str(path.relative_to(payload)): file_fingerprint(path) for path in trashed}
    if errors or live_errors or set(trashed) != set(_walk_files(payload)):
        raise _restore_unresolved("legacy payload does not match the verified thread family")
    if live:
        # The old restore wrote members in lexical order with metadata last.
        last_live = max((path == root / thread_path, str(path.relative_to(root))) for path in live)
        if trashed and last_live >= min(
            (path == payload / thread_path, str(path.relative_to(payload))) for path in trashed
        ):
            raise _restore_unresolved("legacy members do not match the original transfer order")
    for path in live:
        relative = path.relative_to(root)
        if str(relative) in members:
            raise _restore_unresolved(f"both copies exist at {relative}")
        members[str(relative)] = file_fingerprint(path)
    return members


def _curator_restore_transfers(payload, root, thread, members, started, *, has_intent):
    from ..user_space import kept_files

    if not isinstance(members, dict) or str(thread) not in members:
        raise _restore_unresolved("member manifest does not contain the thread metadata")
    remaining, transfers = set(), []
    # Metadata is the publication point, including on retries.
    for name, digest in sorted(members.items(), key=lambda item: (item[0] == str(thread), item[0])):
        relative = Path(name)
        if (relative.is_absolute() or not relative.parts or ".." in relative.parts
                or str(relative) != name or not valid_fingerprint(digest)):
            raise _restore_unresolved("invalid member identity")
        source, target = payload / relative, root / relative
        _assert_safe_target(source, (payload,))
        _assert_safe_target(target, (root,))
        if source.resolve(strict=False) != source or target.resolve(strict=False) != target:
            raise _restore_unresolved(f"member path is redirected at {relative}")
        old, new = file_fingerprint(source), file_fingerprint(target)
        if old == digest and new == "missing":
            remaining.add(source)
            transfers.append((source, target))
        elif has_intent and old == digest and new == digest and kept_files.active_ref(target) is not None:
            # The committed copy arrived. Keep its verified archive twin until final container cleanup.
            remaining.add(source)
        elif not (started and old == "missing" and new == digest):
            raise _restore_unresolved(f"member is missing, changed or duplicated at {relative}")
    if remaining != set(_walk_files(payload)):
        raise _restore_unresolved("trash contains files outside the member manifest")
    if transfers and file_fingerprint(root / thread) != "missing":
        raise _restore_unresolved("canonical metadata was published before every member arrived")
    return transfers


# LLM: 仅在回收已提交后调用；自底向上只rmdir本线程冷目录内已被本次搬空的子目录，rmdir原子拒绝非空，
#   不递归删除、不碰共享archive根；失败只多留空目录，不影响已提交的回收结果。
# 函数用途: 清掉被整体移走的线程冷归档留下的空目录。
def _prune_transcript_archive_dirs(archive: Path, moved: list[tuple[Path, Path]]) -> None:
    directories = {parent for source, _target in moved for parent in source.parents
                   if parent == archive or archive in parent.parents}
    for directory in sorted(directories, key=lambda item: len(item.parts), reverse=True):
        _prune_empty_directory(directory)


# LLM: 权威文件必须有合法不变摘要；旧记忆/Compact副本、moving/recovery_required永不按龄放行。
# 函数用途: 重验证 task/subagent/tombstone 权威状态。
def _authority_still_eligible(action: MemoryRetentionAction, *, completed_task_pinned_ids=None) -> bool:
    authority = action.authority_path
    if authority is None or not authority.is_file():
        return False
    if not _fingerprint_matches(action.authority_fingerprint, file_fingerprint(authority)):
        return False
    report = read_json_object_report(authority, context="memory_retention.apply_authority")
    if report.load_error is not None:
        return False
    if completed_task_pinned_ids is not None:
        protected = completed_task_tree_protected if action.category == "completed_task" else completed_task_run_pinned
        if protected(report.payload, completed_task_pinned_ids):
            return False
    if action.category == "trash":
        if report.payload.get("category") in {"daily", "curator_run", "compact"}:
            return False
        if "restore" in report.payload or _trash_transaction_pending(action.path):
            return False
        timestamp = _timestamp(report.payload.get("moved_at"))
        return bool(
            report.payload.get("status") == "trashed"
            and timestamp is not None
            and action.cutoff_timestamp is not None
            and timestamp < action.cutoff_timestamp
        )
    status = str(report.payload.get("status") or "").strip().upper()
    timestamp = _timestamp(report.payload.get("updated_at"))
    return bool(
        status == action.authority_status
        and status in TASK_TERMINAL_STATUSES
        and timestamp is not None
        and action.cutoff_timestamp is not None
        and timestamp < action.cutoff_timestamp
    )


# LLM: 只有两个有效SHA256相等才通过，不允许哨兵值相等授权破坏操作。
# 函数用途: 统一执行端的指纹合法性与相等检查。
def _fingerprint_matches(expected: object, observed: object) -> bool:
    return valid_fingerprint(expected) and valid_fingerprint(observed) and expected == observed


# LLM: index 损坏会让 conversation apply 整体回滚，不能删除原文后留下无法解析的共享路由。
# 函数用途: 读取 ConversationStore 的共享索引。
def _read_index(path: Path) -> dict[str, Any]:
    report = read_json_object_report(path, context="memory_retention.conversation_index")
    if report.load_error is not None:
        raise RuntimeError(f"conversation index is unreadable: {path.name}")
    return report.payload


# LLM: 回收目标必须存在于当前 owner trash/retention 下且不能等于 retention 根。
# 函数用途: 校验 action 预先生成的可恢复目标目录。
def _validated_destination(home: object, action: MemoryRetentionAction) -> Path:
    destination = action.destination
    if destination is None:
        raise ValueError("retention trash destination is missing")
    root = (Path(home.owner_trash_dir) / "retention").resolve(strict=False)
    resolved = destination.resolve(strict=False)
    try:
        relative = resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError("retention trash destination escaped owner trash") from exc
    if len(relative.parts) < 2:
        raise ValueError("retention trash destination is too broad")
    return resolved


# LLM: 类别名不能授权删除永久资产；同时保护其祖先，避免宽目录动作绕过子树保护。
# 函数用途: 判断动作是否会触碰正式记忆、人设、技能或Compact资产。
def _permanent_asset_target(home: object, path: Path) -> bool:
    owner = Path(home.owner_home_dir)
    target = path.resolve(strict=False)
    assets = (owner / "memory", owner / "skills", Path(home.owner_compact_dir),
              *(owner / name for name in ("SOUL.md", "USER.md", "AGENTS.md")))
    return any(target == asset or asset in target.parents or target in asset.parents for asset in assets)


# LLM: delete/move 源必须严格位于 owner 或显式 conversation root 内，且不能是根或 symlink。
# 函数用途: 防止 retention action 路径逃逸和过宽递归删除。
def _assert_safe_target(path: Path, roots: tuple[Path, ...]) -> None:
    if path.is_symlink():
        raise ValueError("retention never follows symbolic links")
    resolved = path.resolve(strict=False)
    for root in roots:
        resolved_root = Path(root).resolve(strict=False)
        try:
            relative = resolved.relative_to(resolved_root)
        except ValueError:
            continue
        if relative.parts:
            return
    raise ValueError("retention target escaped allowed roots or equals a root")


# LLM: tombstone 不保存被删正文，只记录结构化来源、权威状态和恢复位置。
# 函数用途: 写入 moving/trashed 两阶段回收记录。
def _write_tombstone(
    destination: Path,
    *,
    action: MemoryRetentionAction,
    payload: Path,
    now: datetime,
    status: str,
    members: dict[str, str] | None = None,
    workspace_identity: dict | None = None,
    usage_rows: dict | None = None,
) -> None:
    # 回收墓碑属宿主运行数据：私有原子写（0600/0700）；内容逐字节不变。
    write_private_json_file_atomic(
        destination / "tombstone.json",
        {
            "schema_version": "my-agent.memory-retention-tombstone.v2",
            "action_id": action.action_id,
            "category": action.category,
            "source_path": str(action.path),
            "payload_path": str(payload),
            "reason": action.reason,
            "authority_path": str(action.authority_path or ""),
            "authority_status": action.authority_status,
            "moved_at": now.isoformat(),
            "status": status,
            **({"members": members} if members is not None else {}),
            **({"workspace_identity": workspace_identity} if workspace_identity is not None else {}),
            **({"usage_rows": usage_rows} if usage_rows is not None else {}),
        },
    )


# LLM: 审计只写动作元数据和错误码，不复制候选、对话、工具输出或长期记忆正文。被隔离的路径级错误只记条数与按码计数
#   （isolated_error_count / isolated_error_codes，新增键，旧读取方忽略即可），不重复写路径。
# 函数用途: 通过现有 owner audit ledger 记录一轮 retention 结果。
def _append_retention_audit(
    home: object,
    *,
    report: MemoryRetentionReport,
    now: datetime,
) -> None:
    # owner 审计账属宿主运行数据：私有追加（0600/0700），存量宽权限账本下次写入即收紧；内容逐字节不变。
    append_private_jsonl_records(
        Path(home.owner_audit_log_jsonl),
        [{
            "schema_version": "owner-audit.v1",
            "event_type": "owner_retention_applied",
            "owner_id": str(getattr(home, "owner_id", "") or ""),
            "applied": report.applied,
            "ok": report.ok,
            "legal_hold": report.legal_hold,
            "errors": [error.to_dict() for error in report.errors],
            "actions": [action.to_dict() for action in report.actions],
            # 执行了、但有路径级错误被隔离时，审计不能看起来"全干净"：记条数与按码计数，不记路径。
            "isolated_error_count": len(report.isolated_errors),
            "isolated_error_codes": _error_code_counts(report.isolated_errors),
            "updated_at": now.isoformat(),
        }],
        sort_keys=True,
    )


# LLM: 只数结构化 error_code，不读 message 或路径；键按字母序，便于审计比对。
# 函数用途: 把一组保留错误按错误码计数。
def _error_code_counts(errors: tuple[MemoryRetentionError, ...]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for error in errors:
        counts[error.error_code] = counts.get(error.error_code, 0) + 1
    return dict(sorted(counts.items()))


__all__ = ["execute_retention_plan", "record_retention_report"]
