"""会话模型执行的依赖绑定、状态投影和本地控制入口。"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import replace

from ..settings.model_profiles import ModelProfileError, selected_model_config
from ..settings.model_scope import (
    ModelScopedAttribute,
    active_thread_model_selection,
    bound_model_thread_id,
    model_dependencies_scope,
    model_selection_snapshot,
    prepare_model_dependencies,
)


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
    from ..settings.model_profiles import execute_model_profile_operation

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
    result = execute_model_profile_operation(agent, operation, payload, thread_id=thread.thread_id)
    if operation == "list":
        result["model_execution"] = thread_model_execution_status(agent, thread.thread_id)
    if operation == "select":
        result.update(adoption_status="pending")
    return result
