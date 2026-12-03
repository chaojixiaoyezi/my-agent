"""会话模型执行的依赖绑定、状态投影及认证后的模型控制。"""

from __future__ import annotations

import time
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

from ..settings.model_profiles import ModelProfileError, selected_model_config
from ..settings.model_scope import (
    ModelScopedAttribute,
    active_thread_model_selection,
    bound_model_thread_id,
    model_dependencies_scope,
    model_selection_snapshot,
    prepare_model_dependencies,
)
from ..user_space.group_authorization_context import group_configuration_guard

_DECISION_SETTINGS_OPERATIONS = {
    "decision_read": "read",
    "decision_patch": "patch",
    "decision_reset": "reset",
}

# LLM: 执行默认沿原模型迁移；initialize_thread=False只读旧空选择并借默认模型，不写线程或宣称已采用版本。
# 函数用途: 绑定同源模型/压缩快照；只读维护可先核容量，退出恢复依赖，不新建MCP。
@contextmanager
def selected_model_scope(agent: object, *, inherited: bool = False, thread_id: str = "", active: bool = True,
                         initialize_thread: bool = True):
    bound_thread_id = bound_model_thread_id(agent)
    # 隐式依赖读取和同线程重入保留冻结对象；显式跨线程重新绑定依赖。
    if (not isinstance(getattr(type(agent), "config", None), ModelScopedAttribute)
            or bound_thread_id is not None and (not thread_id or bound_thread_id == thread_id)):
        yield
        return
    from ..settings.thread_model_selection import (
        _require_owner,
        default_model_profile_id,
        thread_model_profile_id,
    )

    selection = None
    if thread_id and not inherited:
        if initialize_thread:
            thread_model_profile_id(agent, thread_id)
        thread = agent.conversation_store.threads.load(thread_id)
        if thread is None:
            raise ModelProfileError("当前模型选择所属会话已不存在。")
        _require_owner(agent, thread)
        model_config = selected_model_config(agent, profile_id=thread.model_profile_id or default_model_profile_id(agent))
        if thread.model_profile_id:
            selection = model_selection_snapshot(thread, model_config)
    else:
        model_config = agent.config if inherited else selected_model_config(agent)
    dependencies = prepare_model_dependencies(agent, model_config, inherited=inherited)
    assert dependencies is not None
    dependencies = replace(dependencies, selection=selection)
    with model_dependencies_scope(agent, dependencies, thread_id=thread_id, active=active), ExitStack() as stack:
        if selection is not None:
            from .compact_threshold_policy import compact_policy_scope

            stack.enter_context(compact_policy_scope(agent, thread))
        yield


# LLM: 状态只投影 canonical 选择与活动依赖；定时继承读原会话，固定策略不等待会话选模，实际请求版本仍在调用账。
# 函数用途: 展示执行来源、绑定模型与待采用版本；跨线程读取不改配置，bound 不声称供应商已收到。
def thread_model_execution_status(agent: object, thread_id: str) -> dict:
    from ..settings.model_selection_status import latest_thread_model_call
    from ..settings.thread_model_selection import _require_owner
    from .agent_activity import main_activity_metadata

    thread = agent.conversation_store.threads.load(thread_id)
    if thread is None:
        return {"state": "unavailable", "reason_code": "THREAD_NOT_FOUND"}
    _require_owner(agent, thread)
    bound = active_thread_model_selection(agent, thread_id)
    selected = {"profile_id": thread.model_profile_id, "revision": thread.model_selection_revision,
                "source": thread.model_selection_source, "selected_at": thread.model_selection_selected_at}
    pending = None
    if bound is not None and bound.get("selection_source") == "scheduler_fixed":
        selected = {"profile_id": bound["profile_id"], "revision": bound["selection_revision"],
                    "source": "scheduler_fixed", "selected_at": None}
        pending = False
    elif bound is not None and bound["explicit_revision"] is not None:
        source_id = bound.get("selection_thread_id") or thread_id
        source = thread if source_id == thread_id else agent.conversation_store.threads.load(source_id)
        if source is not None:
            _require_owner(agent, source)
            selected = {"profile_id": source.model_profile_id, "revision": source.model_selection_revision,
                        "source": source.model_selection_source, "selected_at": source.model_selection_selected_at}
            pending = source.model_selection_last_explicit_revision > bound["explicit_revision"]
    last_request = latest_thread_model_call(agent, thread_id)
    activity = main_activity_metadata(agent, thread_id, task_id=str((last_request or {}).get("task_id") or ""),
                                     bound_at=float((bound or {}).get("adopted_at") or 0)) if bound else {}
    return {
        "thread_id": thread_id,
        "selected": selected,
        "bound": bound,
        "pending": pending,
        "pending_reason": "next_request_boundary" if pending else "",
        "activity": activity,
        "last_request": last_request,
    }


# LLM: 本地 TUI 复用 chat/local-agent 正式身份；只有查看附带执行状态，保存回执不依赖该慢观察。
#   向量模型三个操作（embedding_list/select/off）是全局设置，不属于会话，交给 settings.embedding_selection，与 Gateway 同一入口。
# 函数用途: 用本地 session_id 进入与 Gateway 相同的会话模型管理逻辑。
def execute_local_model_operation(agent: object, session_id: str, operation: str, payload: dict) -> dict:
    from ..contracts.local_channel import LOCAL_AGENT_USER_ID, LOCAL_CHAT_CHANNEL
    from ..settings.auxiliary_model_selection import (
        AUXILIARY_MODEL_OPERATIONS,
        execute_auxiliary_model_operation,
    )
    from ..settings.embedding_selection import EMBEDDING_OPERATIONS, execute_embedding_operation

    if operation in EMBEDDING_OPERATIONS:
        return execute_embedding_operation(agent, operation, payload)
    if operation in AUXILIARY_MODEL_OPERATIONS:
        return execute_auxiliary_model_operation(agent, operation, payload)
    store = getattr(agent, "conversation_store", None)
    if store is None or not str(session_id).strip():
        raise ModelProfileError("模型选择需要可用的本地会话存储与会话编号。")
    home = agent.home_paths
    thread = store.threads.get_or_create({
        "canonical_user_id": LOCAL_AGENT_USER_ID, "channel": LOCAL_CHAT_CHANNEL,
        "channel_conversation_id": session_id, "channel_user_id": LOCAL_AGENT_USER_ID,
        "owner_id": getattr(home, "owner_id", ""),
        "owner_home": str(getattr(home, "owner_home_dir", "")), "title": "会话设置",
    })
    result = execute_conversation_model_operation(agent, operation, payload, thread_id=thread.thread_id)
    if operation == "list":
        result["model_execution"] = thread_model_execution_status(agent, thread.thread_id)
    if operation == "select":
        result.update(adoption_status="pending")
    return result


def manage_decision_settings(
    agent: object, operation: str, payload: dict, *, thread_id: str = "",
    blocking: bool = True, model_origin: bool = False,
) -> dict:
    """注册本进程的设置变更回调，在原事务和记账成功后核对在途决策。"""
    from ..settings.decision_settings import execute_decision_settings_operation

    on_commit = None
    if operation != "read":
        from . import decision_policy

        on_commit = decision_policy.notify_decision_settings_changed
    return execute_decision_settings_operation(
        agent, operation, payload, thread_id=thread_id, blocking=blocking, model_origin=model_origin,
        on_commit=on_commit, configuration_guard=group_configuration_guard,
    )


def execute_conversation_model_operation(
    agent: object, operation: str, payload: dict, *, thread_id: str = "",
    blocking: bool = True, read_only: bool = False,
) -> dict:
    """执行认证会话的模型操作，并为决策菜单补充诊断和探测。"""
    if operation in _DECISION_SETTINGS_OPERATIONS or operation == "decision_probe":
        if read_only and operation != "decision_read":
            raise ModelProfileError("当前模型入口只接受只读查询。")
        if operation == "decision_probe":
            return probe_decision_model(agent, payload, thread_id=thread_id)
        result = manage_decision_settings(
            agent, _DECISION_SETTINGS_OPERATIONS[operation], payload.get("decision", {}),
            thread_id=thread_id, blocking=not read_only,
        )
        return _with_point_diagnostics(agent, result) if operation == "decision_read" else result
    from ..settings.model_profiles import execute_model_profile_operation

    return execute_model_profile_operation(
        agent, operation, payload, thread_id=thread_id, blocking=blocking, read_only=read_only,
        configuration_guard=group_configuration_guard,
    )


# LLM: 只给 decision_read（本地与 Gateway TUI 的决策菜单）附加近 24 小时的点位诊断；模型侧（含飞书等 IM 对话）
#   看 audit_records topic=decision 的同一份 point_diagnostics。begin_decision_stage 与 user_config 的设置读取不走这里，
#   决策热路径不多读文件。诊断只读 decision_reach_counts 与决策结果日志的同窗口行，读不到 effective 视图时原样返回。
#   结果类别计数取 decision_outcome_summary 的 result_categories_by_point（按 24 小时窗口全部行逐点归，含 dropped 补充行），
#   与审计诊断共用同一来源，不再由本文件按 recent 行自归。
# 函数用途: 在决策设置读取结果上附加每个点位“最近检查几次、调用几次、为什么没触发、结果是什么类别”。
def _with_point_diagnostics(agent: object, result: dict) -> dict:
    if not isinstance(result, dict) or not isinstance(result.get("effective"), dict):
        return result
    from ..settings.decision_settings_schema import POINTS
    from .decision_outcome_log import decision_outcome_summary
    from .decision_reach_counts import (
        decision_point_diagnostics,
        decision_reach_summary,
    )

    since = time.time() - 86400
    home_paths = getattr(agent, "home_paths", None)
    reach = decision_reach_summary(home_paths, since=since)
    outcomes = decision_outcome_summary(home_paths, since=since, thread_ids=None)
    categories = outcomes.get("result_categories_by_point") or {}
    modes = {point: row.get("effective_mode") for point, row in (result["effective"].get("points") or {}).items()}
    return {**result, "point_diagnostics": decision_point_diagnostics(POINTS, modes, reach, categories),
            "diagnostics_window_hours": 24}


# LLM: 秒数为显式用户输入，整次网络共用准备前 deadline；当前线程由认证宿主传入，payload 不可指定 owner/run/thread。
#   管理员禁用本 owner 的 Jev 时由调用边界硬门拒绝（不联网），这里给出明确说明而不是通用失败。
# 函数用途: 发一次无聊天材料的原生选择题；成功清除此连接冷却，返回诊断/用量并沿原独立调用入口结算。
def probe_decision_model(agent: object, payload: dict, *, thread_id: str = "") -> dict:
    from ..backends.decision_protocol import DecisionBinding, DecisionRequest
    from ..backends.typesafe_decision import decision_backend_from_profile
    from ..common.cancellation import ToolCancelled
    from ..settings.decision_settings import execute_decision_settings_operation
    from ..settings.decision_settings_projection import decision_profile
    from ..settings.decision_settings_schema import positive_seconds, profile_reference
    from ..settings.model_profiles import model_profiles_path, read_model_profiles
    from .auxiliary_model_call import settle_standalone_model_usage
    from .decision_model_call import DecisionModelDisallowed, invoke_decision_model_call
    from .decision_policy import connection_revision, cooldown_state, decision_owner_ref

    started = time.monotonic()
    deadline = started + positive_seconds(payload.get("timeout_seconds", 4.0))
    profile_id = profile_reference(payload.get("profile_id", ""))
    request_id = "decision-probe:" + uuid4().hex
    params = SimpleNamespace(request_id=request_id, run_id="", task_id="", thread_id=thread_id,
        task_attributes={"conversation_thread_id": thread_id}, live_archive_state={})
    result = {"ok": False, "profile_id": profile_id, "model_name": "", "elapsed_seconds": 0.0,
              "usage": {"input_tokens": None}, "error_type": "", "message": ""}
    authorized = False
    try:
        # 只做原身份/设置读取，不沿普通模型选择初始化；锁忙立即失败，也不要求已启用决策。
        execute_decision_settings_operation(agent, "read", {}, thread_id=thread_id, blocking=False)
        authorized = True
        config = decision_profile(agent, read_model_profiles(model_profiles_path(agent.home_paths)), profile_id)
        result["model_name"] = config["model_name"]
        owner, revision = decision_owner_ref(agent), connection_revision(config)
        backend = decision_backend_from_profile(config)
        request = DecisionRequest(DecisionBinding("connection_probe", owner, request_id, revision, "probe.v1", thread_id=thread_id),
            {"purpose": "explicit_connection_test", "value": "ready"},
            {"connection": {"type": "choice", "instructions": "选择与 state.value 一致的选项。", "criteria": {
                "ready": "值为 ready", "unknown": "无法判断"}}})
        response = invoke_decision_model_call(agent, params, request, backend, deadline=deadline,
            resource_key=("decision_probe", owner, thread_id, profile_id, revision))
        answer = response.answers[0]
        ok = not answer.error_code and answer.kind == "choice" and answer.value == "ready"
        if ok:
            cooldown_state((owner, profile_id, revision), revision, retry=True)
        result.update(ok=ok, usage={"input_tokens": None, **response.usage},
            error_type="" if ok else "DecisionProbeAnswerInvalid",
            message="原生接口测试通过；仅验证本次连接与协议，不代表任务判断质量。" if ok else "请求已返回，但测试题未得到有效答案。")
    except (InterruptedError, ToolCancelled):
        raise
    except DecisionModelDisallowed as exc:
        result.update(error_type=type(exc).__name__, message="管理员已关闭当前用户的决策模型使用权，未发起连接。原设置未修改。")
    except Exception as exc:
        result.update(error_type=type(exc).__name__, message="决策连接测试失败；请检查可用配置、服务状态和等待时间。原设置未修改。")
    finally:
        result["elapsed_seconds"] = round(time.monotonic() - started, 3)
        if authorized and thread_id:
            store = agent.conversation_store
            settle_standalone_model_usage(SimpleNamespace(agent=agent, store=store,
                thread=SimpleNamespace(thread_id=thread_id), request_id=request_id, run_id="", task_id=""),
                source="decision_probe", usage_only=True)
    return result
