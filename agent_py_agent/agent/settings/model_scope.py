# LLM: 原工作片与宿主显式候选共用依赖冻结；只绑定 ContextVar，不热改 Agent/存储，权限仍由 owner_access 唯一裁决。
# 模块用途: 绑定模型、提示和工具权限视图；存储、会话、MCP 连接仍使用原权威，离开时恢复。

from __future__ import annotations

import hashlib
import json
import threading
import time
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from copy import copy
from dataclasses import asdict, dataclass, field
from typing import TypedDict

from .defaults import config_value_or_default
from .owner_permission_config import permission_config

_BINDINGS: ContextVar[dict | None] = ContextVar("model_profile_bindings", default=None)
_CACHE_LOCK = threading.Lock()
_LIFETIMES: ContextVar[tuple] = ContextVar("model_dependency_lifetimes", default=())


# LLM: 这是进程内显示投影，不存密钥或路由权威；真实请求仍只消费 ContextVar 中的不可变工作片。
# 函数用途: /status 在用户提前切模型时仍显示进行中工作片实际使用的模型。
def active_thread_model_name(agent: object, thread_id: str) -> str:
    with _CACHE_LOCK:
        rows = getattr(agent, "_model_profile_live_names", {}).get(thread_id, {})
        return next(reversed(rows.values()), "") if rows else ""


class ActiveModelSelection(TypedDict):
    model_name: str
    backend: str
    profile_id: str
    selection_revision: int | None
    explicit_revision: int | None
    adopted_at: float | None
    selection_source: str | None
    selection_thread_id: str
    scheduler_run_id: str | None


def active_thread_model_selection(agent: object, thread_id: str) -> ActiveModelSelection | None:
    """复制最近仍在活动的会话绑定，用于状态投影。"""
    with _CACHE_LOCK:
        rows: dict[object, ActiveModelSelection] = getattr(agent, "_model_profile_live_selections", {}).get(thread_id, {})
        return next(reversed(rows.values())).copy() if rows else None


def bound_model_thread_id(agent: object) -> str | None:
    """读取当前执行上下文的绑定线程。空串表示已绑定但未指定会话。"""
    row = (_BINDINGS.get() or {}).get(id(agent))
    return row[3] if row is not None and row[0] is agent else None


# LLM: 未进入作用域时保持原 instance 属性语义；作用域只覆盖工作片依赖，不替换存储和执行身份。
# 类用途: 让同一用户不同会话切模型、权限后安全并行，不互相覆盖配置、后端、提示或工具视图。
class ModelScopedAttribute:
    # LLM: 属性名由宿主类声明，不接收用户内容。
    # 函数用途: 绑定一个可被执行作用域临时覆盖的依赖。
    def __init__(self, name: str) -> None:
        self.name = name

    # LLM: 对象身份必须精确匹配，避免 id 重用；类级访问仍返回 descriptor。
    # 函数用途: 读取当前执行快照，没有快照时读取初始化依赖。
    def __get__(self, instance, owner=None):
        if instance is None:
            return self
        row = (_BINDINGS.get() or {}).get(id(instance))
        if row is not None and row[0] is instance and self.name in row[1]:
            return row[1][self.name]
        try:
            return instance.__dict__[self.name]
        except KeyError as exc:
            raise AttributeError(self.name) from exc

    # LLM: 正常初始化/测试注入沿用底层默认依赖；菜单绝不通过 setattr 热改它们。
    # 函数用途: 保存 Agent 的部署默认依赖。
    def __set__(self, instance, value) -> None:
        instance.__dict__[self.name] = value


# LLM: 原部署配置是新档案未声明字段的唯一默认值；不能把当前作用域模型的覆盖当部署默认，读取不修改绑定。
# 函数用途: 在模型切换或候选准备时读取 Agent 初始化的配置，防止旧模型参数串到新模型。
def deployment_model_config(agent: object):
    if isinstance(getattr(type(agent), "config", None), ModelScopedAttribute):
        return agent.__dict__["config"]
    return agent.config


# LLM: 缓存键含 OAuth 引用代次而非 token 与思考控制方式；刷新不换模型，退出/重登录不能复用原身份。
# 函数用途: 切换模型、采样或思考控制配置时创建对应后端，相同快照复用连接与探针缓存。
def _profile_backend(agent: object, config: object):
    from ..backends import get_backend

    values = [getattr(config, key) for key in (
        "model_backend", "model_name", "api_base", "api_key", "model_context_window_tokens", "max_tokens",
        "model_custom_headers", "model_session_header", "model_auth_ref",
        "temperature", "top_p", "stream_enabled", "anthropic_prompt_cache_enabled", "request_timeout",
        "model_reasoning_control", "model_reasoning_levels", "model_structured_output", "model_reasoning_update_items",
    )]
    sources = config_value_or_default(config, "config_sources") or {}
    values.extend((getattr(config, "my_agent_owner_provider", ""), getattr(config, "my_agent_owner_id", ""),
                   sources.get("model_name", {})))
    key = hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()
    with _CACHE_LOCK:
        cache = getattr(agent, "_model_profile_backends", None)
        if cache is None:
            cache = {}
            agent._model_profile_backends = cache
        if key not in cache:
            if len(cache) >= 16:
                cache.pop(next(iter(cache)))
            cache[key] = get_backend(config.model_backend, config)
        return cache[key]


# LLM: 载体属于一个精确 Agent，仅保存本进程依赖；不是持久配置、授权结果或模型选择权威，禁止序列化。
# 类用途: 把原 config/backend/prompts/tools 视图放在一起，让候选验证和实际执行绑定同一批对象。
@dataclass(frozen=True)
class ModelScopeDependencies:
    agent: object = field(repr=False)
    values: tuple[tuple[str, object], ...] = field(repr=False)
    selection: ModelSelectionSnapshot | None = None

    # LLM: 配置来自原 permission_config，不重新解析 profile 或读取变化中的 owner 设置。
    # 函数用途: 读取这批依赖已冻结的配置对象。
    @property
    def config(self):
        return dict(self.values)["config"]


# LLM: 这是请求依赖的只读来源快照，选择权威仍是 canonical thread；时间表示本地绑定，不证明 HTTP 送达。
# 类用途: 关联实际依赖与当时采用的模型选择版本，不保存连接地址或凭据。
@dataclass(frozen=True)
class ModelSelectionSnapshot:
    thread_id: str
    profile_id: str
    resolved_profile_id: str
    revision: int
    explicit_revision: int
    selected_at: float | None
    adopted_at: float
    selection_thread_id: str = ""
    selection_source: str = "thread"
    scheduler_run_id: str = ""


# LLM: 仅返回当前 ContextVar 的来源；无 descriptor/作用域时保持未知，不能读取 owner 默认冒充当前请求。
# 函数用途: 为安全点和模型调用账提供同一次依赖的选择版本。
def current_model_selection(agent: object) -> ModelSelectionSnapshot | None:
    row = (_BINDINGS.get() or {}).get(id(agent))
    return row[2] if row is not None and row[0] is agent else None


# LLM: thread 必须已由原 owner 校验；普通请求明确记同一选择来源线程，调度可替换来源，不重新选模或写状态。
# 函数用途: 从已读取的会话选择建立请求采用快照，避免实际请求账留下可确定却空白的来源。
def model_selection_snapshot(thread: object, config: object) -> ModelSelectionSnapshot:
    source = (config_value_or_default(config, "config_sources") or {}).get("model_name", {})
    return ModelSelectionSnapshot(
        thread.thread_id, thread.model_profile_id, str(source.get("profile_id") or "default"), thread.model_selection_revision,
        thread.model_selection_last_explicit_revision, thread.model_selection_selected_at, time.time(),
        selection_thread_id=thread.thread_id,
    )


# LLM: 原模型调用账可保存这个白名单；自动候选未带快照时不把旧 profile 的版本归到新模型。
# 函数用途: 给实际调用输出无正文、地址和密钥的模型选择来源。
def model_selection_metadata(agent: object) -> dict:
    selection = current_model_selection(agent)
    config = getattr(agent, "config", None)
    source = (config_value_or_default(config, "config_sources") or {}).get("model_name", {})
    if selection is None or selection.resolved_profile_id != str(source.get("profile_id") or "default"):
        return {}
    return asdict(selection)


def _raw_instance_backend(agent: object):
    # 活动作用域的投影不是显式注入；读取实例原值，普通替身仍沿属性协议。
    if isinstance(getattr(type(agent), "backend", None), ModelScopedAttribute):
        return agent.__dict__.get("backend")
    return getattr(agent, "backend", None)


# LLM: 使用原后端缓存和权限视图构造依赖；可以读宿主设置并创建连接对象，但不探针、不发网络、不准备工具或改变 Agent。
# 函数用途: 为当前模型或一个明确候选准备同源依赖；不支持 descriptor 的适配器保持未知。
def prepare_model_dependencies(agent: object, model_config: object, *, inherited: bool = False) -> ModelScopeDependencies | None:
    if not isinstance(getattr(type(agent), "config", None), ModelScopedAttribute):
        return None
    config = permission_config(model_config, agent.home_paths, inherited=inherited)
    prompts = copy(agent.prompts)
    prompts.config = config
    default_backend = getattr(agent, "_default_constructed_backend", None)
    raw_backend = _raw_instance_backend(agent)
    preserve_injected_backend = (
        getattr(model_config, "model_backend", "") in ("", "unconfigured")
        and default_backend is not None
        and raw_backend is not None
        and raw_backend is not default_backend
    )
    values = {
        "config": config,
        "backend": (
            raw_backend if preserve_injected_backend
            else agent.backend if model_config is agent.config
            else _profile_backend(agent, config)
        ),
        "prompts": prompts,
    }
    return _with_tool_view(agent, values)


def prepare_host_tool_dependencies(agent: object, tool: str, action: str) -> ModelScopeDependencies:
    """无模型的宿主片仍按本次 owner 权限装配同一工具视图，不构造模型、选档或提示。"""
    from .owner_permission_config import host_tool_config

    config = host_tool_config(deployment_model_config(agent), agent.home_paths, tool, action)
    return _with_tool_view(agent, {"config": config})


def _with_tool_view(agent, values):
    config = values["config"]
    if isinstance(getattr(type(agent), "tools", None), ModelScopedAttribute):
        from ..contracts.owner_access import resolve_owner_scope_and_access

        owner_root, access = resolve_owner_scope_and_access(agent.home_paths, config, getattr(agent, "owner_policy", None))
        values["tools"] = agent.tools.with_access_policy(
            access_mode=access, path_access_mode="full" if not owner_root else config.path_access_mode,
            owner_scope_root=owner_root,
        )
    return ModelScopeDependencies(agent, tuple(values.items()))


# LLM: 显式宿主作用域允许候选暂时覆盖原工作片；必须是同一 Agent 的准备对象，ContextVar token 按嵌套次序恢复，不修改共享默认。
# 函数用途: 为验证或已提交执行绑定一批依赖；退出及异常均恢复原模型、提示和工具视图。
@contextmanager
def model_dependencies_scope(agent: object, dependencies: ModelScopeDependencies, *, thread_id: str = "", active: bool = False):
    if not isinstance(dependencies, ModelScopeDependencies) or dependencies.agent is not agent:
        raise ValueError("模型依赖不能绑定其他 Agent。")
    bindings = _BINDINGS.get() or {}
    previous = bindings.get(id(agent))
    previous_thread_id = previous[3] if previous is not None and previous[0] is agent else ""
    bound_thread_id = thread_id or (dependencies.selection.thread_id if dependencies.selection else previous_thread_id)
    # 无选择快照的继承工作片也有线程身份；跨线程不能借用外层的选择来源。
    selection = dependencies.selection
    if selection is None and bound_thread_id == previous_thread_id:
        selection = current_model_selection(agent)
    token = _BINDINGS.set({**bindings, id(agent): (agent, dict(dependencies.values), selection, bound_thread_id)})
    display_key = object()
    if thread_id and active:
        with _CACHE_LOCK:
            names = getattr(agent, "_model_profile_live_names", None)
            if names is None:
                names = agent._model_profile_live_names = {}
            names.setdefault(thread_id, {})[display_key] = str(dependencies.config.model_name)
            projections = getattr(agent, "_model_profile_live_selections", None)
            if projections is None:
                projections = agent._model_profile_live_selections = {}
            facts = model_selection_metadata(agent)
            source = (config_value_or_default(dependencies.config, "config_sources") or {}).get("model_name", {})
            projections.setdefault(thread_id, {})[display_key] = {
                "model_name": dependencies.config.model_name,
                "backend": dependencies.config.model_backend,
                "profile_id": facts.get("profile_id", str(source.get("profile_id") or "default")),
                "selection_revision": facts.get("revision"),
                "explicit_revision": selection.explicit_revision if selection else None,
                "adopted_at": facts.get("adopted_at"),
                "selection_source": facts.get("selection_source"),
                "selection_thread_id": facts.get("selection_thread_id") or thread_id,
                "scheduler_run_id": facts.get("scheduler_run_id"),
            }
    try:
        yield
    finally:
        if thread_id and active:
            with _CACHE_LOCK:
                names = agent._model_profile_live_names
                names.get(thread_id, {}).pop(display_key, None)
                if not names.get(thread_id):
                    names.pop(thread_id, None)
                projections = agent._model_profile_live_selections
                projections.get(thread_id, {}).pop(display_key, None)
                if not projections.get(thread_id):
                    projections.pop(thread_id, None)
        _BINDINGS.reset(token)


# LLM: 仅原执行线程可延长绑定；复制到模型 I/O 线程的上下文只读，不能把 ContextVar token 留给另一线程退出。
# 类用途: 让本片采用后的依赖持续到原 finalization，按后进先出清理，不修改共享 Agent。
@dataclass
class _ModelDependencyLifetime:
    agent: object
    thread_id: int
    stack: ExitStack
    step_scope: object | None


# LLM: 放在 selected_model_scope 内、真实执行/收口外；不选模型、不读取目录、不写持久状态，异常也按嵌套次序恢复。
# 函数用途: 为同一执行片中经宿主验证的模型依赖保留一个清理边界。
@contextmanager
def model_dependency_lifetime(agent: object):
    from ..runtime_context import active_runtime_step_scope

    with ExitStack() as stack:
        lifetime = _ModelDependencyLifetime(agent, threading.get_ident(), stack, active_runtime_step_scope(agent))
        token = _LIFETIMES.set((*_LIFETIMES.get(), lifetime))
        try:
            yield
        finally:
            try:
                stack.close()
            finally:
                _LIFETIMES.reset(token)


# LLM: 只有当前线程的原执行范围可以接纳依赖；这只证明绑定位置可用，不证明候选授权、首请求资格或 CAS 成功。
# 函数用途: 在持久采用前检查本片能否继续使用同一批冻结依赖。
def _owns_lifetime(row: _ModelDependencyLifetime, agent: object) -> bool:
    from ..runtime_context import owns_runtime_step_context

    if row.agent is not agent:
        return False
    if row.step_scope is not None:
        return owns_runtime_step_context(row.step_scope)
    return row.thread_id == threading.get_ident()


def model_dependency_lifetime_active(agent: object) -> bool:
    return any(_owns_lifetime(row, agent) for row in reversed(_LIFETIMES.get()))


# LLM: 调用者必须完成原线程 CAS；此入口只绑定准备对象，不写选择、不探针，失败不能伪称候选已经执行。
# 函数用途: 把已采用的 config/backend/prompt/tools 及端点占用保持到当前片收尾，退出后恢复默认。
def activate_model_dependencies(agent: object, dependencies: ModelScopeDependencies, *, thread_id: str = "") -> None:
    from ..backends.request_scope import foreground_model_scope

    lifetime = next((row for row in reversed(_LIFETIMES.get())
                     if _owns_lifetime(row, agent)), None)
    if lifetime is None:
        raise RuntimeError("当前执行片没有可绑定的模型依赖范围。")
    lifetime.stack.enter_context(model_dependencies_scope(agent, dependencies, thread_id=thread_id, active=True))
    lifetime.stack.enter_context(foreground_model_scope(agent.backend))


def provider_availability_key(agent, config):
    """Only resolved, authorized profile projections participate. Never join on endpoint alone."""
    from ..contracts.owner_access import is_permission_admin
    from .connection_revision import connection_revision
    from .shared_model_catalog import shared_profile_key
    from .thread_model_selection import _FINGERPRINT_CONNECTION_FIELDS

    home = getattr(agent, "home_paths", None)
    source = (getattr(config, "config_sources", None) or {}).get("model_name", {})
    profile = source.get("profile_id") if source.get("source") == "owner_model_profile" else ""
    if not profile or not getattr(home, "config_dir", None) or not getattr(config, "model_backend", ""):
        return ""
    shared = shared_profile_key(profile)
    if shared or is_permission_admin(home):
        owner = ("local", "main")
    else:
        owner = tuple(getattr(home, field, "") for field in ("owner_provider", "owner_kind", "owner_id"))
        if not all(owner):
            return ""
    return connection_revision({
        "catalog": str(home.config_dir), "owner": owner, "profile": shared or profile,
        "connection": {field: getattr(config, field, None) for field in _FINGERPRINT_CONNECTION_FIELDS},
    })
