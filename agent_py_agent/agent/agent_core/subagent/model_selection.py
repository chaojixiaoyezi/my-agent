# LLM: 原首请求标记供包入口和可选 Jev 共用，只由真实 attempt 领取一次；选模仍须 advice，原 CAS/探针和发送栅栏保持。
# 模块用途: 共用首次请求准备和实际请求捕获，包用途不选模型；旧 pending/空历史不是首次证明，发送前持久化意图。

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
from types import SimpleNamespace

from ...capability.subagent_entry_authority import PACKAGE_ENTRY_PURPOSE
from ...concurrency.interrupt import is_interrupted
from ...conversation.agent_thread_store import SUBAGENT_FIRST_REQUEST_KEY
from ...prompting_parts.builder import (
    PromptBuilder,
    PromptBuildRequest,
    PromptRenderInput,
    render_prepared_prompt,
)
from ...settings.thread_model_selection import SUBAGENT_MODEL_ADVICE_KEY
from ...subagents.runner_control import runner_attempt_cancelled
from ..tool_request_projection import ToolLoopRequestInput

_PREPARATION: ContextVar[SubagentFirstRequestPreparation | None] = ContextVar("subagent_first_request_preparation", default=None)


# LLM: 原 preparing 状态是唯一资格；临时载体分开包准备和可选选模，不从空历史判断首次，也不保存第二份采用账。
# 类用途: 在精确 attempt 内传递宿主准备事实，跨模型工作线程复制上下文时保持同一对象，退出即失效。
@dataclass
class SubagentFirstRequestPreparation:
    agent: object = field(repr=False)
    run_id: str
    attempt_id: str
    prompt_input: PromptRenderInput | None = field(default=None, repr=False)
    request_input: ToolLoopRequestInput | None = field(default=None, repr=False)
    prompt_request: object | None = field(default=None, repr=False)
    selection_reason: str = "request_validation_unavailable"
    selection_details: dict = field(default_factory=dict)
    selection_checked: bool = False
    submitted: bool = False
    has_model_advice: bool = True
    package_entries_prepared: bool = False


# LLM: 仅原 marker 能证明首次；pending advice 只控制 Jev 采用。原线程 CAS 领取资格，取消/写失败传播，旧线程不补资格。
# 函数用途: 复核首请求身份并持久化本轮领取；无资格或 CAS 失败返回 None，包读取仍须另过原权限门。
def _claim_first_request_preparation(agent: object, run_id: str, attempt_id: str) -> SubagentFirstRequestPreparation | None:
    from ...capability.subagent_package_entries import subagent_entries_enabled

    manager = getattr(agent, "subagents", None)
    store = getattr(manager, "conversation_store", None)
    if store is None:
        return None
    task = manager.load(run_id)
    thread = store.threads.load(str(task.agent_thread_id or ""))
    marker, advice = _first_request_records(thread)
    if (marker is None or marker.get("schema") != SUBAGENT_FIRST_REQUEST_KEY
            or marker.get("status") != "unsubmitted"
            or marker.get("child_run_id") != run_id or marker.get("child_thread_id") != task.agent_thread_id):
        return None
    has_model_advice = advice is not None and marker.get("operation_id") == advice.get("operation_id")
    package_eligible = subagent_entries_enabled(agent) and (
        marker.get("purpose") == PACKAGE_ENTRY_PURPOSE
        or isinstance(marker.get("operation_id"), str) and bool(marker["operation_id"])
    )
    if not has_model_advice and not package_eligible:
        return None
    won = False
    with manager.creation_guard():
        _require_current_attempt(manager, SimpleNamespace(attempt_id=attempt_id), run_id)
        # LLM: marker CAS 仍是唯一领取权威；建议并发改变只取消自动采用，不取消开启的包准备，关闭则保持原 advice CAS。
        # 函数用途: 原子保存本轮准备归属，尊重显式选模并防止另一个启动者重复消费首请求。
        def claim(latest):
            nonlocal won, has_model_advice
            latest_marker, latest_advice = _first_request_records(latest)
            if latest_marker != marker or (latest_advice != advice and not package_eligible):
                return latest
            has_model_advice = has_model_advice and latest_advice == advice
            won = True
            return replace(latest, metadata={**latest.metadata, SUBAGENT_FIRST_REQUEST_KEY: {
                **marker, "status": "preparing", "attempt_id": attempt_id,
            }})

        store.threads.update_atomic(task.agent_thread_id, claim)
    return SubagentFirstRequestPreparation(agent, run_id, attempt_id, has_model_advice=has_model_advice) if won else None


# LLM: 只承接原一次领取结果与 ContextVar 生命周期；不另建资格或恢复入口，领取异常先于进入 scope 传播。
# 函数用途: 将同一 attempt 的首请求准备供原模型/包入口共用，并在退出时恢复之前的执行上下文。
@contextmanager
def subagent_first_request_scope(agent: object, run_id: str, attempt_id: str):
    preparation = _claim_first_request_preparation(agent, run_id, attempt_id)
    token = _PREPARATION.set(preparation)
    try:
        yield preparation
    finally:
        _PREPARATION.reset(token)


# LLM: 进程内准备只给同一 Agent/run/attempt 使用；没有原范围、已发送或身份冲突时始终 unknown，不从 task attrs 重建。
# 函数用途: 为原 prompt 和生成入口找到自己的临时准备对象。
def first_request_preparation(agent: object, params: object) -> SubagentFirstRequestPreparation | None:
    preparation = _PREPARATION.get()
    if (preparation is None or preparation.agent is not agent or preparation.submitted
            or preparation.run_id != getattr(params, "run_id", None)
            or preparation.attempt_id != getattr(params, "attempt_id", None)):
        return None
    return preparation


# LLM: 首次请求只记原run/attempt同次冻结提示与可重渲染请求；不重新读取 Goal、文件或 Skill，也不创建资格。
# 函数用途: 将公共Compact宿主已冻结的提示材料交给子代理首次选模，供原候选配置纯重渲染。
def record_first_request_prompt(agent: object, params: object, request: PromptBuildRequest, prompt_input: PromptRenderInput) -> None:
    preparation = first_request_preparation(agent, params)
    if preparation is None:
        return
    if not isinstance(request, PromptBuildRequest) or not isinstance(prompt_input, PromptRenderInput):
        preparation.selection_reason = "request_facts_unknown"
        return
    preparation.prompt_input = prompt_input
    preparation.prompt_request = deepcopy(request)
    preparation.request_input = None


# LLM: Compact获选输入只覆盖原注入与工具上下文，其余原请求字段逐值保留；缺冻结事实时首选按unknown保留原模型。
# 函数用途: 将同次已验候选提示更新到首次选模载体，不再次运行宿主准备或改变首请求资格。
def refresh_first_request_prompt(agent: object, params: object, prepared_input: ToolLoopRequestInput) -> None:
    preparation = first_request_preparation(agent, params)
    if preparation is None:
        return
    if (not isinstance(prepared_input, ToolLoopRequestInput)
            or not isinstance(prepared_input.prompt_input, PromptRenderInput)
            or not isinstance(preparation.prompt_request, PromptBuildRequest)):
        preparation.prompt_input = None
        preparation.request_input = None
        preparation.selection_reason = "request_facts_unknown"
        return
    request = deepcopy(preparation.prompt_request)
    request.inject = list(prepared_input.prompt_input.injection_fragments)
    if request.tools is None:
        if prepared_input.tool_context:
            preparation.prompt_input = None
            preparation.request_input = None
            preparation.selection_reason = "request_facts_unknown"
            return
    else:
        request.tools.tool_context = list(prepared_input.tool_context or ())
    preparation.prompt_request = request
    preparation.prompt_input = prepared_input.prompt_input
    preparation.request_input = None


# LLM: 原 PromptBuilder 接完整request（含线程人格事实）；首请求记录仍只对原资格生效，自定义renderer保持旧调用。
# 函数用途: 用真实准备层冻结主/子/后台人格，首请求可选留档，不重复采集 Goal/文件/Skill。
def render_first_request_prompt(agent: object, params: object, request: object) -> str:
    preparation = first_request_preparation(agent, params)
    builder = agent.prompts
    if not isinstance(builder, PromptBuilder) or type(builder).build is not PromptBuilder.build:
        return builder.build(request.user_prompt, request.memories, inject=request.inject,
                             prompt_files=request.prompt_files, tools=request.tools,
                             system_prompt_override=request.system_prompt_override, context_scope=request.context_scope,
                             workspace_context_override=request.workspace_context_override)
    prepared = builder.prepare_render_input(request)
    record_first_request_prompt(agent, params, request, prepared)
    return render_prepared_prompt(prepared)


# LLM: 本层复用tool_request_capture读取实际child准备事实；不填占位历史或借父快照，捕获失败保留unknown。
# 函数用途: 在原生成入口提交 IR 前冻结完整请求材料；缺原规范历史时保持 unknown，取消原样传播。
def capture_first_request_input(agent: object, params: object, prompt: str) -> None:
    preparation = first_request_preparation(agent, params)
    if preparation is None or preparation.prompt_input is None:
        return
    from ...common.cancellation import ToolCancelled
    from ..tool_request_capture import capture_tool_loop_request

    preparation.request_input = None
    try:
        if render_prepared_prompt(preparation.prompt_input) != prompt:
            return
        preparation.request_input = capture_tool_loop_request(agent, params, preparation.prompt_input)
    except (InterruptedError, ToolCancelled):
        raise
    except Exception:
        preparation.request_input = None


# LLM: task_local 也可用于未注册子代理的普通局部运行；仅已登记的 canonical child 才有首次发送栅栏，不信任 task attrs。
# 函数用途: 在真实子代理模型触网前核对当前执行轮，把首次发送意图与自动保留结果写入同一个原子线程更新。
def mark_subagent_business_request_submitted(agent: object, params: object, *, provider_call_id: str) -> None:
    if getattr(params, "context_scope", "") != "task_local":
        return
    manager = getattr(agent, "subagents", None)
    store = getattr(manager, "conversation_store", None)
    run_id = str(getattr(params, "run_id", "") or "")
    if store is None or not run_id:
        return
    try:
        task = manager.load(run_id)
    except FileNotFoundError:
        # 普通 task_local 运行没有子代理记录；它也没有建议/标记可提交。
        return
    thread_id = str(task.agent_thread_id or "")
    if not thread_id:
        return
    thread = store.threads.require(thread_id)
    marker, advice = _first_request_records(thread)
    if advice is None and (marker is None or marker.get("status") not in {"unsubmitted", "preparing", "reserved"}):
        return
    if store is not getattr(agent, "conversation_store", None):
        raise RuntimeError("子代理首请求不能使用其他会话存储。")
    with manager.creation_guard():
        attempt_id = _require_current_attempt(manager, params, run_id)

        # LLM: 原线程锁内复读资格与建议；提交前错误不发请求，提交后崩溃/重试不恢复首次选择资格。
        # 函数用途: 保存本次首次发送意图，保留并发显式选择和所有其它线程状态。
        def update(latest):
            metadata = dict(latest.metadata)
            current_marker, current_advice = _first_request_records(latest)
            if latest.thread_id != thread_id or metadata.get("agent_run_id") != run_id:
                raise RuntimeError("子代理首请求线程身份冲突。")
            if current_marker is not None and current_marker.get("status") in {"unsubmitted", "preparing", "reserved"}:
                if (current_marker.get("schema") != SUBAGENT_FIRST_REQUEST_KEY
                        or current_marker.get("child_run_id") != run_id
                        or current_marker.get("child_thread_id") != thread_id
                        or not provider_call_id):
                    raise RuntimeError("子代理首请求资格损坏。")
                metadata[SUBAGENT_FIRST_REQUEST_KEY] = {
                    **current_marker, "status": "submitted", "attempt_id": attempt_id,
                    "provider_call_id": provider_call_id,
                }
            if current_advice is not None and current_advice.get("status") == "pending":
                preparation = first_request_preparation(agent, params)
                retained = {
                    **current_advice, "status": "retained",
                    "reason": (preparation.selection_reason if preparation is not None else
                               "request_validation_unavailable" if current_marker is not None else "first_request_unproven"),
                }
                if preparation is not None and preparation.selection_details:
                    retained["input_modality"] = deepcopy(preparation.selection_details)
                metadata[SUBAGENT_MODEL_ADVICE_KEY] = retained
            return replace(latest, metadata=metadata) if metadata != latest.metadata else latest

        store.threads.update_atomic(thread_id, update)
        preparation = first_request_preparation(agent, params)
        if preparation is not None:
            preparation.submitted = True


# LLM: 这里只取原 schema 字段，不从正文、任务属性或模型返回重建资格；无标记的旧线程不获得新资格。
# 函数用途: 读取宿主首请求标记及仍待验证的建议，调用方必须在原子更新里再次读取。
def _first_request_records(thread: object) -> tuple[dict | None, dict | None]:
    metadata = getattr(thread, "metadata", {})
    marker = metadata.get(SUBAGENT_FIRST_REQUEST_KEY)
    advice = metadata.get(SUBAGENT_MODEL_ADVICE_KEY)
    return (marker if isinstance(marker, dict) else None,
            advice if isinstance(advice, dict) and advice.get("status") == "pending" else None)


# LLM: 原创建锁内校验 canonical RUNNING 与精确 attempt，并复用原 DB/control 判据；不手填状态或从线程标记推断 lease。
# 函数用途: 拒绝停止、换轮或无执行凭证的发送；中断按原异常传播，不自动恢复旧任务。
def _require_current_attempt(manager: object, params: object, run_id: str) -> str:
    attempt_id = str(getattr(params, "attempt_id", "") or "")
    token = getattr(params, "cancellation_token", None)
    if is_interrupted() or bool(getattr(token, "cancelled", False)):
        raise InterruptedError("子代理首请求已停止。")
    task = manager.load(run_id)
    if (not attempt_id or task.status != "RUNNING" or task.runner_active_attempt_id != attempt_id
            or runner_attempt_cancelled(manager, run_id, attempt_id)):
        raise InterruptedError("子代理首请求执行轮已失效。")
    return attempt_id


# LLM: 仅有原 advice 才进入选模；包用途只共用首请求栅栏，不读取模型目录/决策设置或新增探针。原校验/CAS/取消保持。
# 函数用途: 自动把一条 pending 建议变成经过完整请求验证的当前模型，或继续原模型；不向用户请求逐 child 操作。
def select_first_request_model(agent: object, params: object, prompt: str) -> tuple[object, str]:
    from ...backends.bounded_call import BoundedCallTimeoutError
    from ...common.cancellation import ToolCancelled
    from ...settings.model_scope import (
        activate_model_dependencies,
        model_dependency_lifetime_active,
    )
    from ..native_tool_protocol import ToolProtocolSelectionError

    preparation = first_request_preparation(agent, params)
    if preparation is None or not preparation.has_model_advice or preparation.selection_checked:
        return params, prompt
    preparation.selection_checked = True
    capture_first_request_input(agent, params, prompt)
    if preparation.request_input is None or preparation.prompt_request is None or not model_dependency_lifetime_active(agent):
        return params, prompt
    try:
        candidate = _prepare_candidate(agent, params, preparation)
        if candidate is None:
            return params, prompt
    except (InterruptedError, ToolCancelled):
        raise
    except _CandidateUnavailable as exc:
        preparation.selection_reason = exc.reason
        preparation.selection_details = exc.details
        return params, prompt
    except ToolProtocolSelectionError:
        preparation.selection_reason = "provider_tool_support_unknown"
        return params, prompt
    except (BoundedCallTimeoutError, TimeoutError):
        preparation.selection_reason = "candidate_validation_deadline"
        return params, prompt
    except Exception:
        preparation.selection_reason = "candidate_validation_unavailable"
        return params, prompt
    try:
        conflict = _commit_candidate(agent, params, candidate)
    except BlockingIOError:
        conflict = "commit_lock_busy"
    if conflict:
        preparation.selection_reason = conflict
        return params, prompt
    # 已提交后绑定错误必须沿原失败路径传播，不能发一枪与 canonical profile 不同的继承模型。
    activate_model_dependencies(agent, candidate.dependencies, thread_id=candidate.thread.thread_id)
    preparation.prompt_input = candidate.request_input.prompt_input
    preparation.request_input = candidate.request_input
    return candidate.params, render_prepared_prompt(candidate.request_input.prompt_input)


# LLM: 本进程候选载体仅组合原事实，不持有授权；实际使用前须以原目录代次、设置、task 和 thread CAS 全部复核。
# 类用途: 在锁外准备与锁内采用之间传递同一模型依赖、完整输入和原身份，不落盘敏感请求内容。
@dataclass(frozen=True)
class _CandidateRequest:
    thread: object
    advice: dict
    generation: object
    task_fingerprint: str
    dependencies: object = field(repr=False)
    params: object = field(repr=False)
    request_input: ToolLoopRequestInput = field(repr=False)
    validation: dict
    deadline: float


# LLM: 候选依赖和绝对期限必须成对传入同一个有界探针，收成值对象避免继续扩张首请求验证函数参数。
# 类用途: 保存一次候选探针的运行边界，不承担采用或持久化。
@dataclass(frozen=True)
class _CandidateProbe:
    dependencies: object = field(repr=False)
    params: object = field(repr=False)
    deadline: float


# LLM: 完整投影只在候选依赖作用域内使用；载体不落盘，也不把协议或模态判定当成采用授权。
# 类用途: 把候选 payload 构造所需的同源对象交给容量检查，避免长返回元组。
@dataclass(frozen=True)
class _CandidateProjection:
    params: object = field(repr=False)
    request_input: ToolLoopRequestInput = field(repr=False)
    projected: object = field(repr=False)
    tools: object = field(repr=False)
    protocol: object = field(repr=False)
    modality: object = field(repr=False)


# LLM: 仅传递宿主客观验证原因，不承载原响应/连接/授权；外层将其落为 retained，不能从异常正文决定权限。
# 类用途: 区分完整输入未知与容量超限，让保留结果可以核对。
class _CandidateUnavailable(ValueError):
    # LLM: 原因必须由本模块固定调用点给出，不保存 provider 原文。
    # 函数用途: 保存不包含秘密的客观缺口代码。
    def __init__(self, reason: str, details: dict | None = None):
        self.reason = reason
        self.details = deepcopy(details or {})
        super().__init__(reason)


# LLM: 建议只接受同代目录记录；缺失或变化都要先写固定保留原因，不能进入候选依赖或探针。
# 函数用途: 从待采用建议恢复并复核候选模型代次。
def _candidate_generation(agent: object, preparation: SubagentFirstRequestPreparation, advice: dict) -> object | None:
    from ...settings.model_profiles import model_profile_generation
    from ...settings.model_provider_schema import ModelProfileGeneration

    if advice.get("source_model_generation") is None:
        preparation.selection_reason = "model_catalog_generation_unknown"
        return None
    generation = ModelProfileGeneration.from_dict(advice["source_model_generation"])
    if generation.profile_id != advice.get("profile_id") or model_profile_generation(agent, generation.profile_id) != generation:
        preparation.selection_reason = "model_catalog_changed"
        return None
    return generation


# LLM: 验证顺序固定为版本→原配置→原依赖→候选真实探针→同源 payload；没有版本/完整窗口/出站上限则自动保留，不使用父快照。
# 函数用途: 在原宿主线程准备一个候选，并有界等待锁外工具探针；任何迟到结果都没有提交权。
def _prepare_candidate(agent: object, params: object, preparation: SubagentFirstRequestPreparation) -> _CandidateRequest | None:
    import time

    from ...backends.bounded_call import call_with_deadline
    from ...settings.decision_settings import execute_decision_settings_operation
    from ...settings.model_profiles import (
        _child_model_scope,
        model_profiles_path,
        read_model_profiles,
        selected_model_config,
    )
    from ...settings.model_scope import prepare_model_dependencies
    from ...settings.services.runtime_config_task import project_task_runtime_config_overlay
    from ..orchestration.decision_subagent import SubagentModelInput, _child_fingerprint

    manager = agent.subagents
    task = manager.load(preparation.run_id)
    thread = agent.conversation_store.threads.require(task.agent_thread_id)
    marker, advice = _first_request_records(thread)
    if (advice is None or marker is None or marker.get("status") != "preparing"
            or marker.get("attempt_id") != preparation.attempt_id
            or thread.model_selection_source != "inherited" or thread.model_selection_last_explicit_revision):
        preparation.selection_reason = "first_request_unproven"
        return None
    generation = _candidate_generation(agent, preparation, advice)
    if generation is None:
        return None
    settings = execute_decision_settings_operation(agent, "read", {}, thread_id=advice["source_thread_id"], blocking=False)
    source_id = advice["source_thread_id"]
    if not _advice_settings_current(agent, thread, advice, settings):
        preparation.selection_reason = "settings_changed"
        return None
    data = read_model_profiles(model_profiles_path(agent.home_paths))
    scope = _child_model_scope(agent, data, parent_thread_id=source_id, child_task=task)
    if scope is not None and generation.profile_id not in scope:
        preparation.selection_reason = "settings_changed"
        return None
    seconds = settings["effective"]["points"]["subagent_model"]["max_request_seconds"]
    deadline = time.monotonic() + seconds
    config = project_task_runtime_config_overlay(selected_model_config(agent, profile_id=generation.profile_id), task,
                                                  workspace_root=manager.workspace_root)
    dependencies = prepare_model_dependencies(agent, config, inherited=True)
    if dependencies is None:
        return None
    with manager.creation_guard():
        _require_current_attempt(manager, params, preparation.run_id)
    # 原有界 worker 只处理纯依赖和原探针，返回后仍在宿主执行 CAS；超时 worker 不能晚提交。
    probe = _CandidateProbe(dependencies, params, deadline)
    candidate_params, request_input, validation = call_with_deadline(
        lambda: _candidate_request_input(agent, preparation, probe),
        purpose="model", deadline=deadline, resource_key=("subagent_model_probe", advice["source_owner_ref"], generation.profile_id,
                                         generation.catalog_generation, generation.shared_generation), optional=True,
    )
    return _CandidateRequest(thread, advice, generation, _child_fingerprint(SubagentModelInput({}, task)),
                             dependencies, candidate_params, request_input, validation, deadline)


# LLM: 同一 child 冻结输入先核对跨模型内容可移植性；原 builder、协议和模态判定必须在候选依赖作用域内同源准备。
# 函数用途: 构造候选完整请求投影并保留模态回执，未知媒体、签名或请求面直接拒绝。
def _candidate_projection(agent: object, preparation: SubagentFirstRequestPreparation,
                          probe: _CandidateProbe) -> _CandidateProjection:
    from ...model_guidance import provider_system_instruction
    from ..native_tool_protocol import (
        model_turn_tool_choice,
        resolve_native_tools,
        select_tool_protocol,
    )
    from ..tool_request_projection import (
        candidate_input_modality_decision,
        project_tool_loop_request,
    )

    dependencies, params = probe.dependencies, probe.params
    modality = candidate_input_modality_decision(
        preparation.request_input, dependencies.config.model_input_modalities,
    )
    if modality.status != "applicable":
        raise _CandidateUnavailable(modality.reason_code, modality.as_dict())
    protocol = select_tool_protocol(agent, run_id=params.run_id, request_id=getattr(params, "request_id", ""))
    candidate_params = replace(params, tool_protocol_snapshot=protocol)
    prompt_input = agent.prompts.prepare_render_input(preparation.prompt_request)
    tools = resolve_native_tools(agent, candidate_params)
    request_input = replace(preparation.request_input, prompt_input=prompt_input,
                            tool_protocol_snapshot=protocol, native_tools=tuple(tools or ()),
                            tool_choice=model_turn_tool_choice(candidate_params, tools),
                            system_instruction=provider_system_instruction(agent.backend))
    projected = project_tool_loop_request(request_input)
    if projected.status != "ready" or not callable(getattr(agent.backend, "project_generate_payload", None)):
        raise _CandidateUnavailable("provider_request_surface_unknown")
    projected_modality = candidate_input_modality_decision(
        replace(request_input, tool_ir_history=(), provider_history_messages=tuple(projected.messages or ())),
        dependencies.config.model_input_modalities,
    )
    if projected_modality.status != "applicable":
        raise _CandidateUnavailable(projected_modality.reason_code, projected_modality.as_dict())
    return _CandidateProjection(candidate_params, request_input, projected, tools, protocol, projected_modality)


# LLM: 候选探针有界，payload 共用实际 builder；容量与原 Compact 预检仍消费同一完整投影，不另算媒体字节。
# 函数用途: 在候选依赖中核对 native 工具支持及输入加真实输出上限，返回后续工具轮直接使用的完整参数。
def _candidate_request_input(agent: object, preparation: SubagentFirstRequestPreparation,
                             probe: _CandidateProbe) -> tuple[object, ToolLoopRequestInput, dict]:
    import time

    from ...backends.base import ProviderRequestOptions
    from ...backends.request_scope import provider_request_budget
    from ...memory_archive import estimate_tokens
    from ...settings.model_scope import model_dependencies_scope
    from ...settings.reasoning_effort import request_reasoning_options
    from ..model.context_pressure import preflight_context_pressure_response
    from ..tool_model_generation import ModelGenerateParams

    dependencies, params = probe.dependencies, probe.params
    with model_dependencies_scope(agent, dependencies), provider_request_budget(probe.deadline - time.monotonic()):
        candidate = _candidate_projection(agent, preparation, probe)
        # 和真实生成包装一样，原工具参数决定 choice/thinking，智能程度与真实发送同一函数计算；
        # 筛选后空 schema 不代表原参数缺失。
        forced = candidate.tools is not None and candidate.projected.tool_choice.mode != "auto"
        thinking_disabled, effort = request_reasoning_options(agent, candidate.params, agent.backend, forced=forced)
        payload = agent.backend.project_generate_payload(
            candidate.projected.provider_prompt, tools=candidate.tools,
            tool_choice=candidate.projected.tool_choice if candidate.tools is not None else None,
            messages=candidate.projected.messages, request_options=ProviderRequestOptions(
                                system_instruction=candidate.projected.system_instruction,
                                thinking_disabled=thinking_disabled, reasoning_effort=effort,
                            ))
        config = dependencies.config
        window = config.model_context_window_tokens
        cap = payload.get("max_tokens") if isinstance(payload, dict) else None
        estimated = estimate_tokens(payload) if isinstance(payload, dict) else None
        # 窗口只认显式填写的正整数（留空 = None = 容量未知）；原 model_context_window_explicit 已并入。
        if (type(window) is not int or window <= 0
                or type(cap) is not int or cap <= 0 or estimated is None):
            raise _CandidateUnavailable("request_capacity_unknown")
        if estimated + cap >= window:
            raise _CandidateUnavailable("request_capacity_exceeded")
        if preflight_context_pressure_response(ModelGenerateParams(agent, candidate.params, candidate.projected.prompt,
                                                                   params.tool_rounds)):
            raise _CandidateUnavailable("original_context_preflight_rejected")
        return candidate.params, candidate.request_input, {
            "input_tokens_estimate": estimated, "output_cap_tokens": cap, "context_window_tokens": window,
            "provider_tool_support": candidate.protocol.capability.evidence,
            "input_modality": candidate.modality.as_dict(),
        }


# LLM: 源设置只来自可信 owner 与原父线程；pending 身份、来源修订、当前 apply 和候选范围一起核对，不因语义建议扩大授权。
# 函数用途: 判断创建时建议在当前配置与父子关联下仍有效；关闭、范围变更或来源撤销自动保留。
def _advice_settings_current(agent: object, thread: object, advice: dict, settings: dict) -> bool:
    from ...conversation.decision_policy import decision_owner_ref

    point = settings["effective"]["points"]["subagent_model"]
    allowed = point["candidate_profile_ids"]
    return (advice.get("schema") == SUBAGENT_MODEL_ADVICE_KEY and advice.get("status") == "pending"
            and advice.get("source_owner_ref") == decision_owner_ref(agent)
            and advice.get("source_thread_id") == thread.metadata.get("parent_agent_thread_id")
            and advice.get("child_thread_id") == thread.thread_id
            and advice.get("child_run_id") == thread.metadata.get("agent_run_id")
            and settings["revision"] == {"owner": advice.get("source_owner_revision"), "thread": advice.get("source_thread_revision")}
            and point["effective_mode"] == "apply" and point["connection"]["configured"]
            and (not allowed or advice.get("profile_id") in allowed))


# LLM: 配置→父线程→creation→child 锁序；锁内只读原配置并 CAS，无网络；模型、版本、建议终态和发送预留同次写入唯一 thread。
# 只把两把非阻塞锁的获取包进 BlockingIOError 分支，锁内逻辑的异常照原样传播；每个复核失败点返回自己的原因码，
# 让 retained 建议记录准确的提交阶段原因（此前全部记成 selection_changed，真实样本无法归因）。
# 函数用途: 最后复核权限、设置、原 attempt 与 pending，再原子采用；返回空串表示已采用，否则返回保留原因码，原模型和其它线程字段均保留。
def _commit_candidate(agent: object, params: object, candidate: _CandidateRequest) -> str:
    from contextlib import ExitStack

    from ...common.json_io import locked_json_path
    from ...settings.model_profiles import model_profile_generation_guard

    source_id = candidate.advice["source_thread_id"]
    if source_id == candidate.thread.thread_id:
        return "advice_source_is_child"
    with ExitStack() as stack:
        try:
            current = stack.enter_context(model_profile_generation_guard(agent, candidate.generation, blocking=False))
        except BlockingIOError:
            return "model_catalog_busy"
        if not current:
            return "model_catalog_changed"
        try:
            stack.enter_context(locked_json_path(agent.conversation_store.threads.storage.thread_path(source_id), blocking=False))
        except BlockingIOError:
            return "source_thread_busy"

        return _commit_locked_candidate(agent, params, candidate)


# LLM: 调用方已持有目录代次与父线程锁；这里仍按原顺序复核父线程归属、设置、task 指纹、权限视图和期限，再进 creation 锁 CAS。
# 函数用途: 在两把锁内完成其余复核与原子采用，返回空串或保留原因码。
def _commit_locked_candidate(agent: object, params: object, candidate: _CandidateRequest) -> str:
    import time

    from ...settings.decision_settings_projection import decision_settings_projection
    from ...settings.model_profiles import (
        _child_model_scope,
        model_profiles_path,
        read_model_profiles,
        selected_model_config,
    )
    from ...settings.services.runtime_config_task import project_task_runtime_config_overlay
    from ...settings.thread_model_selection import _require_owner
    from ...user_space.approval_mode import permission_config
    from ..orchestration.decision_subagent import SubagentModelInput, _child_fingerprint

    manager = agent.subagents
    source = agent.conversation_store.threads.load(candidate.advice["source_thread_id"])
    if source is None:
        return "source_thread_missing"
    _require_owner(agent, source)
    data = read_model_profiles(model_profiles_path(agent.home_paths))
    settings = decision_settings_projection(agent, data, source)
    if not _advice_settings_current(agent, candidate.thread, candidate.advice, settings):
        return "settings_changed"
    with manager.creation_guard():
        _require_current_attempt(manager, params, params.run_id)
        task = manager.load(params.run_id)
        if _child_fingerprint(SubagentModelInput({}, task)) != candidate.task_fingerprint:
            return "task_changed"
        # 祖先决策设置与该提交共用宿主的模型目录锁，直至采用完成。
        scope = _child_model_scope(agent, data, parent_thread_id=source.thread_id, child_task=task)
        if scope is not None and candidate.generation.profile_id not in scope:
            return "settings_changed"
        config = project_task_runtime_config_overlay(selected_model_config(agent, profile_id=candidate.generation.profile_id),
                                                     task, workspace_root=manager.workspace_root)
        if permission_config(config, agent.home_paths, inherited=True) != candidate.dependencies.config:
            return "permission_changed"
        if time.monotonic() >= candidate.deadline:
            return "commit_deadline"
        return _adopt_thread(agent, candidate, params)


# LLM: 原 child update_atomic 同时提交选择与一次发送意图；显式同值选择也会让 revision/pending 比较失败，不擦除其它状态或修改已落盘 task。
# 函数用途: 保存已验证候选；返回空串表示已采用，否则返回锁内最新线程上的冲突原因码。reserved 不代表网络已成功，真正 provider 边界另记 submitted 与调用编号。
def _adopt_thread(agent: object, candidate: _CandidateRequest, params: object) -> str:
    conflict = "thread_update_skipped"

    # LLM: updater 必须使用锁内最新值；旧建议、旧 revision 或首资格已消费都不覆盖当前会话；重试时以最后一次判定为准。
    # 函数用途: 以原单调选择版本保存一次自动采用，保持显式事件版本和其余元数据。
    def update(latest):
        nonlocal conflict
        _require_current_attempt(agent.subagents, params, params.run_id)
        conflict = _adoption_conflict(latest, candidate, params.attempt_id)
        if conflict:
            return latest
        marker, advice = _first_request_records(latest)
        return replace(latest, model_profile_id=candidate.generation.profile_id,
                       model_selection_revision=latest.model_selection_revision + 1, model_selection_source="automatic",
                       provider_context_observation={}, model_context_usage={}, metadata={
                           **latest.metadata,
                           SUBAGENT_MODEL_ADVICE_KEY: {**advice, "status": "adopted", "reason": "first_request_validated",
                                                      "validation": candidate.validation},
                           SUBAGENT_FIRST_REQUEST_KEY: {**marker, "status": "reserved"},
                       })

    agent.conversation_store.threads.update_atomic(candidate.thread.thread_id, update)
    return conflict


# LLM: 只比较锁内最新 child 线程的结构化字段；判定顺序固定（期限→建议→首请求资格→选择版本），同一线程状态总得同一个原因码。
# 函数用途: 判断候选还能否写入这个 child 线程，能写返回空串。
def _adoption_conflict(latest: object, candidate: _CandidateRequest, attempt_id: str) -> str:
    import time

    marker, advice = _first_request_records(latest)
    if time.monotonic() >= candidate.deadline:
        return "commit_deadline"
    if advice != candidate.advice:
        return "advice_changed"
    if (marker is None or marker.get("status") != "preparing" or marker.get("attempt_id") != attempt_id
            or marker.get("operation_id") != advice.get("operation_id")):
        return "first_request_consumed"
    if (latest.model_profile_id, latest.model_selection_revision) != (
            candidate.thread.model_profile_id, candidate.thread.model_selection_revision):
        return "selection_revision_changed"
    return ""


# LLM: 新工作片/Compact 只解析 canonical child 已生效选择，不读取旧建议或重跑决策；继承也要覆盖父片依赖，失败沿配置错误传播。
# 函数用途: 让自动采用后的 Goal 续轮、恢复及压缩读取同一有效模型，进入/退出仍只绑定原 ContextVar。
@contextmanager
def canonical_subagent_model_scope(agent: object, run_id: str, *, task_local: bool = True):
    from ...backends.request_scope import foreground_model_scope
    from ...settings.model_profiles import _default_for_owner, inherited_model_config
    from ...settings.model_scope import model_dependencies_scope, prepare_model_dependencies
    from ...settings.services.runtime_config_task import project_task_runtime_config_overlay

    manager = getattr(agent, "subagents", None)
    task = None
    if task_local and manager is not None and run_id:
        try:
            task = manager.load(run_id)
        except FileNotFoundError:
            pass
    store = getattr(manager, "conversation_store", None)
    thread = store.threads.load(task.agent_thread_id) if task is not None and store is not None else None
    if thread is None or thread.model_selection_source not in {"inherited", "automatic", "explicit"}:
        yield
        return
    sources = getattr(getattr(agent, "config", None), "config_sources", {})
    source = sources.get("model_name", {}) if isinstance(sources, dict) else {}
    if (
        thread.model_selection_source == "inherited"
        and thread.model_profile_id == "default"
        and _default_for_owner(agent) == "default"
        and source.get("source") != "owner_model_profile"
    ):
        yield
        return
    config = project_task_runtime_config_overlay(inherited_model_config(agent, task), task, workspace_root=manager.workspace_root)
    dependencies = prepare_model_dependencies(agent, config, inherited=True)
    if dependencies is None:
        raise RuntimeError("子代理选定模型缺少原依赖作用域。")
    with model_dependencies_scope(agent, dependencies, thread_id=thread.thread_id, active=True), foreground_model_scope(dict(dependencies.values)["backend"]):
        yield
