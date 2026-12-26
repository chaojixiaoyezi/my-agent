# LLM: 输入取消仅消费原冻结attempt定位真实执行，审批task编号不当DB run；最终原SQL/树/UNKNOWN与持久TaskLink边界不变。
# LLM: 会话层是执行TaskRun收口的唯一领域判据。普通完成仍需根终态、TaskLink终态或确实缺失、原树CAS；输入静默退休例外复读准确行/等待结束事实，并在新SQL最终事务拒全树活动/UNKNOWN。
# 模块用途: 结束有证据的执行账，不把输入取消或本次执行结束变成长久TaskLink终态；callback和原完成边共同防race。
from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import Any

from ..io.sqlite_scope import SQLiteCommitDurability, sqlite_commit_durability
from ..runtime_db.operations import AGENT_RUN_TERMINAL_STATUSES
from .task_state import conversation_task_link_is_terminal


# LLM: A TaskRun spans every foreground/background slice and descendant of one conversation task. The durable link—not a
# turn-local flag or model prose—authorizes closeout, while RuntimeDB proves the exact agent tree terminal. run_id locates the
# run whose edge fired; with an empty run_id the root main run of task_id is used (the /recover child branch). A TaskRun whose
# task id has no link file at all is governed only by its own agent tree (operator agent-runtime, reason no_conversation_task).
# Only a real absence counts: missing store, empty task id, an unreadable link (DataCorruptionError) or a non-terminal link keep
# it open. Unknown attempts still block via the repository's tree rule. Side effect: may write task_run.closed.
# 函数用途: 在代理执行收口或显式恢复之后核对会话任务状态，并幂等关闭整棵任务执行总账；没有会话任务的请求在代理树结束后同样关闭。
def settle_terminal_task_run(repo: Any, store: Any, *, run_id: str = "", task_id: str = "", _task_guard_held: bool = False,
                             _held_guard: tuple[str, Any] | None = None, _report: dict[str, object] | None = None) -> None:
    if repo is None or store is None:
        return
    run_id = str(run_id or "").strip()
    task_id = str(task_id or "").strip()
    try:
        row = repo.agent_run_for_run_id(run_id) if run_id else None
        if row is None and task_id:
            row = repo.main_agent_run_for_task(task_id)
        if row is None and task_id:
            list_runs = getattr(repo, "task_runs_for_task", None)
            list_agents = getattr(repo, "agent_runs_for_task_run", None)
            if callable(list_runs) and callable(list_agents):
                for tr in reversed(list_runs(task_id)):
                    if float(tr["closed_at"] or 0.0) > 0:
                        continue
                    agents = list_agents(str(tr["task_run_id"] or ""))
                    roots = [item for item in agents if not str(item["parent_agent_run_id"] or "")]
                    if len(roots) == 1:
                        row = roots[0]
                        break
        if row is None or str(row["status"] or "") not in AGENT_RUN_TERMINAL_STATUSES:
            return
        task_run_id = str(row["task_run_id"] or "").strip()
        task_run = repo.get_task_run(task_run_id)
        if task_run is None:
            return
        outcome = reconcile_task_run_closeout(repo, store, task_run_id=task_run_id, apply=True,
                                              _task_guard_held=_task_guard_held, _held_guard=_held_guard)
        if _report is not None:
            _report.update(outcome)
    except Exception:  # noqa: BLE001 审计投影失败不反噬已完成的用户任务
        return


_OTHER_TASK_GUARD = "other_task_guard_required"


# LLM: 一轮正常结束要记两笔账：本轮运行、整棵任务。挨着分开写时，后一笔把前一笔刚改过的事件页全部再写一遍。
#   先拿任务换代锁再开写事务，次序与别处一致；两笔各立自己的保存点，一笔失败只撤自己的。
# 函数用途: 把本轮运行的收口和整棵任务的收口写成一次提交。返回 False 表示没有写成，调用方照旧分两笔写（两笔都以第一次为准）。
def settle_run_and_task_together(
    settle_run: Callable[[], None], repo: Any, store: Any, *, run_id: str, task_id: str,
) -> bool:
    task_id, report = task_id or run_id, {}
    if repo is None or store is None or not task_id:
        return False
    try:
        # 网关接下来可发布终答，先把本人的运行事实和本轮结算一起同步。
        with (store.tasks.transition_guard(task_id) as transition,
              sqlite_commit_durability(SQLiteCommitDurability.PRE_EFFECT), repo.transaction()):
            settle_run()
            settle_terminal_task_run(repo, store, run_id=run_id, task_id=task_id,
                                     _held_guard=(task_id, transition), _report=report)
    except (OSError, sqlite3.Error, RuntimeError, ValueError):  # keep: 合成一笔没写成，调用方按原来的两笔重写，不丢账
        return False
    return report.get("reason_code") != _OTHER_TASK_GUARD


def reconcile_task_run_closeout(repo, store, *, task_run_id: str, apply: bool = False,
                               commit_transition=None, empty_reference_guard=None, _task_guard_held: bool = False,
                               _held_guard: tuple[str, Any] | None = None) -> dict[str, object]:
    """精确执行账预览/收口；读取失败保留保护，写入在任务锁内复核。"""
    result = {"task_run_id": task_run_id, "task_id": "", "decision": "protected",
              "reason_code": "proof_unavailable", "applied": False, "effect_outcome": "not_started"}
    if repo is None or store is None:
        return result

    def assess():
        row = repo.get_task_run(task_run_id)
        if row is None:
            return {**result, "reason_code": "no_such_task_run"}
        task_id = str(row["task_id"] or "")
        result["task_id"] = task_id
        if not task_id:
            return {**result, "reason_code": "missing_task_id"}
        if float(row["closed_at"] or 0) > 0:
            return {**result, "decision": "already_terminal", "reason_code": "already_terminal"}
        reason = _task_run_closeout_reason(store.tasks.load(task_id))
        if reason is None:
            return {**result, "reason_code": "durable_task_active"}
        proof = repo.preview_task_run_agent_tree(task_run_id=task_run_id)
        if not proof["eligible"]:
            if proof["reason"] != "no_agent_runs_reference_proof_required" or empty_reference_guard is None:
                return {**result, "reason_code": proof["reason"]}
            # 调用方持有所有引用创建门到最终SQL；preview必须使用不建锁、不写文件的只读分支。
            with empty_reference_guard(dict(row), apply=apply) as absence:
                expected = {"created_at": row["created_at"], "updated_at": row["updated_at"]}
                valid = (isinstance(absence, dict)
                         and absence.get("schema") == "task-run-empty-reference-proof.v1"
                         and absence.get("task_run_id") == task_run_id
                         and absence.get("task_id") == task_id
                         and absence.get("generation") == expected
                         and all(absence.get(key) is True for key in
                                 ("coverage_complete", "references_absent", "execution_absent")))
                if not valid:
                    return {**result, "reason_code": "empty_reference_coverage_incomplete"}
                if not apply:
                    return {**result, "decision": "eligible", "reason_code": "unstarted_no_references"}
                def close_empty():
                    return repo.settle_empty_task_run(task_run_id=task_run_id, task_id=task_id,
                                                      generation=expected)
                closed = commit_transition(close_empty) if commit_transition else close_empty()
                success = bool(closed.get("settled"))
                return {**result, "decision": "eligible" if success else "protected", "applied": success,
                        "reason_code": "unstarted_no_references" if success else closed["reason"],
                        "effect_outcome": "succeeded" if success else "not_started"}
        if not apply:
            return {**result, "decision": "eligible", "reason_code": reason[1]}
        def commit():
            return repo.settle_task_run_if_agent_tree_terminal(
                task_run_id=task_run_id, task_id=task_id, operator=reason[0], reason=reason[1])
        settled = commit_transition(commit) if commit_transition is not None else commit()
        success = bool(settled.get("settled"))
        return {**result, "decision": "eligible" if success else "protected",
                "reason_code": reason[1] if success else settled.get("reason", "tree_changed"),
                "applied": success, "effect_outcome": "succeeded" if success else "not_started"}
    try:
        if not apply:
            return assess()
        row = repo.get_task_run(task_run_id)
        if row is None:
            return {**result, "reason_code": "no_such_task_run"}
        if _task_guard_held:
            return assess()
        if _held_guard is not None:
            held_task_id, transition = _held_guard
            if held_task_id != str(row["task_id"] or ""):
                return {**result, "reason_code": _OTHER_TASK_GUARD}
            outcome = assess()
            if outcome["applied"]:
                transition.finished()
            return outcome
        with store.tasks.transition_guard(str(row["task_id"] or "")) as transition:
            outcome = assess()
            if outcome["applied"]:
                transition.finished()
            return outcome
    except Exception as exc:  # noqa: BLE001 不将读取失败当作不存在
        from ..backends.bounded_call import BoundedCallExitUnconfirmedError
        from ..common.owner_write_errors import ToolWriteContextUnavailable

        if isinstance(exc, (ToolWriteContextUnavailable, BoundedCallExitUnconfirmedError)):
            raise
        return {**result, "decision": "unknown", "reason_code": "proof_read_failed",
                "error_type": type(exc).__name__, "effect_outcome": "unknown" if apply else "not_started",
                "next_action": "核对该 task_run_id 的规范 TaskLink 与执行树读取错误；保持保护，不按缺失盲目关闭"}


# LLM: Pure decision for settle_terminal_task_run. `link` is the result of
# ConversationStore.tasks.load: None means the link file is truly absent (D3: the request never
# promoted a conversation task, so its own agent tree governs closeout); a loaded link must be
# terminal per conversation_task_link_is_terminal. Returns (operator, reason) for the tree CAS or
# None to keep the TaskRun open. Callers must never pass None for an unreadable link — load raises
# DataCorruptionError there and the caller's except keeps the TaskRun open.
# 函数用途: 根据会话任务关联文件决定能否关闭任务执行总账，并给出关闭人和原因；返回 None 表示继续保持打开。
def _task_run_closeout_reason(link: object) -> tuple[str, str] | None:
    if link is None:
        # 没有会话任务关联文件：这条执行总账只归本次请求的代理树管，树结束即可关（D3）。
        return "agent-runtime", "no_conversation_task"
    link_status = str(getattr(link, "status", "") or "").strip().lower()
    if not conversation_task_link_is_terminal(link_status):
        return None
    return "conversation-runtime", f"conversation_task_{link_status}"


# LLM: callback与等待片完成边共用；archive ID只是lookup，quota→task锁内复读canonical原输入/refs，最终SQL再核current和全树UNKNOWN。
# 函数用途: 精确输入静默退休后结束已完成的等待执行账，不发Wake、不结束TaskLink。
def settle_retired_input_run(inputs, repo, input_id, *, run_id='', attempt_id=''):
    if repo is None or inputs.runtime_db is not repo:
        return False

    # LLM: 逐次消费原owner短门，quota先于task/输入/SQL；不缓存授权或无锁收口。
    # 函数用途: 为同一次原来源完成精确取消核验。
    def settle():
        with inputs.quota.admission(blocking=inputs.blocking):
            return _settle_retired_input_locked(inputs,repo,input_id,run_id,attempt_id)
    return inputs.perform(settle)


# LLM: 调用方已持quota；先以输入冻结attempt核真实run，再于原TaskStore锁内复读准确输入归属/有界refs并持锁到最终SQL，不允许新输入在判空后挤入。
# 函数用途: 区分原审批任务编号与执行编号，核验输入及剩余引用后调用唯一执行账SQL收口。
def _settle_retired_input_locked(inputs,repo,input_id,run_id,attempt_id):
    from ..common.json_io import locked_json_path

    try:
        row = inputs.read(input_id)
    except ValueError:
        return False
    scope = row['scope']
    if row['status'] != 'cancelled' or row.get('resolution_delivery') != 'retire':
        return False
    selected_run = _retired_input_runtime_run(inputs,repo,scope,run_id,attempt_id)
    selected_attempt = scope.get('execution_attempt_id')
    if selected_run is None:
        return False
    task_id = scope['root_task_id']
    with locked_json_path(inputs.store.tasks.storage.task_path(task_id),blocking=inputs.blocking):
        link,error = inputs.store.tasks.load_report(task_id)
        if error or link is None or link.status != 'active':
            return False
        if not _retired_input_thread_matches(inputs,scope,link):
            return False
        if not _retired_input_refs_settled(inputs,link):
            return False
        return repo.settle_retired_input_execution(task_id=task_id,run_id=selected_run,attempt_id=selected_attempt)


# LLM: 仅从输入已冻结非空attempt反向定位原run，DB current只核相等不补空；main审批run语义仍是task，child仍核原canonical run/attempt，最终SQL原CAS不变。
# 函数用途: 区分审批任务编号与实际执行编号，防同任务不同运行名使准确取消永久悬挂。
def _retired_input_runtime_run(inputs, repo, scope, callback_run, callback_attempt):
    from pathlib import Path

    from ..user_space.owner_resolver import _owner_home_result

    selected = scope.get('execution_attempt_id')
    if not isinstance(selected,str) or not selected or (callback_attempt and callback_attempt != selected):
        return None
    attempt = repo.get_attempt(selected)
    run = repo.get_agent_run(attempt['agent_run_id']) if attempt is not None else None
    task_run = repo.get_task_run(run['task_run_id']) if run is not None else None
    task = repo.get_task(scope['root_task_id'])
    thread,error = inputs.store.threads.load_report(scope['thread_id'])
    owner_id = _owner_home_result(Path('/'),inputs.owner,Path('/')).owner_id
    if (run is None or task_run is None or task is None or error or thread is None
            or run['current_attempt_id'] != selected
            or attempt['attempt_generation'] != run['current_attempt_generation']
            or task_run['task_id'] != scope['root_task_id'] or task['owner_id'] != owner_id
            or thread.owner_id != owner_id
            or (callback_run and callback_run != run['run_id'])):
        return None
    if scope['agent_kind'] == 'main':
        if (scope['run_id'] != scope['root_task_id'] or task['thread_id'] != scope['thread_id']
                or run['role'] != 'main' or run['parent_agent_run_id']):
            return None
    elif scope['agent_kind'] == 'subagent' and inputs.load_child is not None:
        if run['run_id'] != scope['run_id']:
            return None
        child = inputs.load_child(scope['run_id'])
        if (child.id != run['run_id']
                or child.root_id != scope['root_task_id'] or child.agent_thread_id != scope['thread_id']
                or child.runner_active_attempt_id != selected):
            return None
    else:
        return None
    return run['run_id']


# LLM: 主片绑定原TaskLink线程，子片只读原canonical child谱系；错误来源不能借根任务取消父/兄弟。
# 函数用途: 核对输入所属的准确执行线程。
def _retired_input_thread_matches(inputs,scope,link):
    if scope['agent_kind'] == 'main':
        return link.thread_id == scope['thread_id']
    if scope['agent_kind'] != 'subagent' or inputs.load_child is None:
        return False
    child = inputs.load_child(scope['run_id'])
    return child.root_id == scope['root_task_id'] and child.agent_thread_id == scope['thread_id']


# LLM: refs只作有界查找，所有行仍核schema/id/owner/root和已知状态；未知或pending都阻断，不把读错变空。
# 函数用途: 判断本任务是否确实没有其它待填必要输入。
def _retired_input_refs_settled(inputs,link):
    for ref in link.input_dependency_refs:
        try:
            candidate = inputs.read(ref,task_id=link.task_id)
        except ValueError:
            return False
        if candidate['status'] == 'pending':
            return False
    return True
