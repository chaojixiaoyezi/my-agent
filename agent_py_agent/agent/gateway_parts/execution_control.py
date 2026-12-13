# LLM: 本模块只适配原控制服务和执行投影；认证 scope、会话 claim、请求/task 原账保持唯一权威。
# 模块用途: 将 TUI 和 IM 的插话、停止定位到实际执行者，并核对客户端携回的原绑定。
from __future__ import annotations

from contextlib import contextmanager

from ..common.fast_dataclass import fast_replace
from .execution_target import (
    GatewayExecutionTarget,
    execution_target_guard,
    execution_target_matches,
    read_gateway_execution_target,
)
from .io import GatewayJsonReadReport, read_json_file_report


def read_control_execution_target(paths, store, thread_id):
    from .stop_convergence import allowed_stop_request_ids

    frozen = allowed_stop_request_ids()
    if frozen is None:
        return read_gateway_execution_target(paths, store, thread_id)

    # 前台 claim 可以在冻结后换人，解析原停止的依据时不得读取后来回合的正文。
    def read_frozen_request(path, *, context):
        if path.stem not in frozen:
            return GatewayJsonReadReport({})
        return read_json_file_report(path, context=context)

    return read_gateway_execution_target(paths, store, thread_id, _request_reader=read_frozen_request)


# LLM: 不创建线程或 owner；无执行权返回空，调用者区分空闲任务控制与活动回合控制。
# 函数用途: 解析当前认证会话的真实执行快照和对应控制记录。
def resolve_execution_control(base_agent, paths, scope):
    from .control_service import (
        _active_conversation_task,
        _control_stop_thread,
        _GatewayRequestRecord,
        _linked_active_task_record,
        _linked_conversation_task_id,
        _request_agent_for_scope,
        _request_matches_scope,
    )

    owner_agent = _request_agent_for_scope(base_agent, scope)
    store = owner_agent.conversation_store
    thread = _control_stop_thread(store, scope)
    target = read_control_execution_target(paths, store, thread.thread_id) if thread else None
    if target is None:
        return None, None
    if target.kind == "task":
        active = _active_conversation_task(base_agent, scope, task_id=target.task_id, ordinary_only=True)
        if active is not None:
            active = fast_replace(active, payload={**active.payload, "execution_turn_id": target.turn_id})
        return target, active
    path = paths.processing / f"{target.turn_id}.json"
    report = read_json_file_report(path, context="gateway.execution_control.request")
    if report.load_error or not _request_matches_scope(report.payload, scope):
        return None, None
    processing = _GatewayRequestRecord(path, report.payload)
    task_id = _linked_conversation_task_id(processing)
    active = _linked_active_task_record(base_agent, processing, scope, task_id) if task_id else None
    return target, active or processing


# LLM: expected_execution 出现但损坏必须拒绝；旧客户端只带 expected_turn_id 时仍绑定本次服务器选出的真实 claim。
# 函数用途: 固定一次活动输入或控制的目标，迟到操作不能自动改投其他轮。
def bind_execution_scope(scope, target):
    expected_id = str(scope.metadata.get("expected_turn_id") or "")
    if expected_id and expected_id != target.turn_id:
        return None
    if "expected_execution" in scope.metadata:
        expected = GatewayExecutionTarget.from_dict(scope.metadata["expected_execution"])
        if expected is None or not execution_target_matches(expected, target):
            return None
    return fast_replace(scope, metadata={
        **scope.metadata, "expected_turn_id": target.turn_id,
        "expected_execution": target.to_dict(),
    })


# LLM: 调用方已持 T，以及需要的 guidance/task 锁；C 放在最后且锁内不调用 claim 写入口。
#   没有客户端快照只供明确的空闲任务控制；普通活动输入必须先经过 bind_execution_scope。
# 函数用途: 提交前固定同一执行代次，返回空快照兼容入口或精确比较结果。
@contextmanager
def execution_scope_guard(paths, store, scope):
    if "expected_execution" not in scope.metadata:
        yield True
        return
    expected = GatewayExecutionTarget.from_dict(scope.metadata["expected_execution"])
    if expected is None:
        yield False
        return
    with execution_target_guard(paths, store, expected) as matches:
        yield matches


# LLM: 已关闭的前台请求沿 _fresh_stop_runtime_binding 核对 RuntimeDB 代次；后台在 task 锁内最后持 C 核对。
# 函数用途: 冻结后台任务资源前复核原车道，防止迟到停止打中同任务的新工作片。
@contextmanager
def background_stop_guard(store, scope):
    raw = scope.metadata.get("expected_execution")
    expected = GatewayExecutionTarget.from_dict(raw)
    if raw is None or (expected is not None and expected.kind == "request"):
        yield True
        return
    with execution_scope_guard(None, store, scope) as matches:
        yield matches


# LLM: 60-TUI 2.9：前台请求被重排（供应商瞬时失败让出执行槽、租约回收）后，同一请求会以新 claim/attempt 重新认领。
#   用户对原请求发出的停止仍指向这个请求本身：只在两侧都是前台请求、同线程、同请求号时改绑到当前代次，
#   并留下原快照供诊断；请求号不同（下一回合）或后台任务的新工作片仍按原规则拒绝，绝不改投。插话与中断不走此路。
# 函数用途: 把停止绑定到原请求跨重排的当前代次，返回改绑后的作用域或空。
def rebind_stop_to_original_request(scope, target):
    expected = GatewayExecutionTarget.from_dict(scope.metadata.get("expected_execution"))
    if expected is None or expected.kind != "request" or target.kind != "request":
        return None
    if (expected.thread_id, expected.turn_id) != (target.thread_id, target.turn_id):
        return None
    if str(scope.metadata.get("expected_turn_id") or expected.turn_id) != target.turn_id:
        return None
    return fast_replace(scope, metadata={
        **scope.metadata, "expected_turn_id": target.turn_id, "expected_execution": target.to_dict(),
        "original_expected_execution": expected.to_dict(),
    })


# LLM: 优先实际执行者；旧客户端显式指定等待请求仍由原 request 取消入口处理，不传播到后台任务。
# 函数用途: 选择真实前台/后台进行停止，无执行者时返回空交给原空闲任务与遗留资源控制。
def execute_running_stop(agent, paths, scope, command):
    from .control_service import (
        _execution_changed_result,
        _stop_active_task,
        _stop_live_window_request,
    )

    target, active = resolve_execution_control(agent, paths, scope)
    if target is None or active is None:
        if "expected_execution" not in scope.metadata:
            return None
        ended = _stop_ended_snapshot_turn(agent, paths, scope) if command.operation != "interrupt" else None
        if ended is not None:
            return ended
        return _execution_changed_result("stop", str(scope.metadata.get("expected_turn_id") or ""))
    bound = bind_execution_scope(scope, target)
    if bound is None and command.operation != "interrupt":
        bound = rebind_stop_to_original_request(scope, target)
    if bound is None:
        if "expected_execution" in scope.metadata:
            # 快照回合已结束而线程另有执行者（如后台任务接过认领）：同样先停快照回合的重排件或冻结的同号根，与只带回合号的客户端一致。
            ended = _stop_ended_snapshot_turn(agent, paths, scope) if command.operation != "interrupt" else None
            if ended is not None:
                return ended
            return _execution_changed_result("stop", str(scope.metadata.get("expected_turn_id") or ""))
        return None
    if target.kind == "request":
        return _stop_live_window_request(
            agent, paths, active.linked_request or active, bound, interrupt_only=command.operation == "interrupt",
        )
    return _stop_active_task(agent, active, bound, interrupt_only=command.operation == "interrupt")


# LLM: 用户快照里的回合已不是线程当前执行者时：它可能刚被租约回收重排（精确命中才停），或已在首送前结束而冻结的同号根
#   仍 active。两者都不触碰线程上的其它执行者；都不命中时返回空，由调用方保持原拒绝。
# 函数用途: 停止快照回合的重排件或其冻结的同号根，不命中返回空。
def _stop_ended_snapshot_turn(agent, paths, scope):
    from .control_service import _request_agent_for_scope, _stop_requeued_exact_turn

    owner = _request_agent_for_scope(agent, scope)
    requeued = _stop_requeued_exact_turn(paths, scope, conversation_store=getattr(owner, "conversation_store", None))
    if requeued is not None:
        return requeued
    return _stop_frozen_root_of_ended_request(agent, scope)


# LLM: 负载下围栏先发表，原前台请求在首送前于工具边界自行结束；它的同号根链接仍 active，原代次可被唤醒续跑。
#   首次受理时随该请求冻结的同号根仍须收到同一停止：沿无快照停止的根任务入口关闭链接与执行权。
#   TUI 与飞书同一路径：运行绑定只取首次受理冻结的请求代次，不取客户端快照。只带执行快照、不带 expected_turn_id 的
#   客户端按快照里的请求回合号认目标（与冻结、重排停止同一口径）。原代次已换且不是后台续跑（新回合接管）时这里直接
#   返回空、按原规则拒绝，不进入关权路径：那条路径会把代次不符记成部分停止，让本可确认的回执永远停在未确认。
# 函数用途: 停止已结束前台请求在冻结清单里的同号根任务；不在冻结范围、无冻结代次、代次已换或链接已不活动时返回空。
def _stop_frozen_root_of_ended_request(agent, scope):
    from .control_service import (
        _active_conversation_task,
        _is_background_rotated_attempt,
        _request_agent_for_scope,
        _steer_expected_turn_id,
        _stop_active_task,
    )
    from .stop_convergence import frozen_stop_request_generation, stop_target_allowed

    expected = GatewayExecutionTarget.from_dict(scope.metadata.get("expected_execution"))
    request_id = _steer_expected_turn_id(scope) or (
        expected.turn_id if expected is not None and expected.kind == "request" else "")
    generation = frozen_stop_request_generation(request_id)
    if not generation or not generation[2] or not stop_target_allowed("roots", request_id):
        return None
    task = _active_conversation_task(agent, scope, task_id=request_id, ordinary_only=True)
    if task is None:
        return None
    repo = _request_agent_for_scope(agent, scope).subagents.runtime_db
    run = repo.main_agent_run_for_task(request_id)
    if run is None or run["agent_run_id"] != generation[2]:
        return None
    current = str(run["current_attempt_id"] or "")
    if current != generation[3] and not _is_background_rotated_attempt(repo, generation[2], generation[3], current):
        return None
    authority = {"task_id": request_id, "run_id": str(run["run_id"]), "agent_run_id": generation[2],
                 "attempt_id": generation[3]}
    return _stop_active_task(agent, fast_replace(task, payload={**task.payload, "stop_runtime_authority": authority}), scope)


__all__ = [
    "resolve_execution_control", "bind_execution_scope", "execution_scope_guard",
    "background_stop_guard", "execute_running_stop", "rebind_stop_to_original_request",
]
