"""共享 Agent 的临时执行身份、属性与显式跨线程交接。"""

from __future__ import annotations

import threading
import weakref
from contextlib import contextmanager
from contextvars import Context, ContextVar, Token, copy_context
from dataclasses import dataclass, replace
from pathlib import Path

from .action_protocol import RunScope
from .contracts.runtime_ports import OwnerHomePort

_LOCAL = threading.local()
_STEP_CONTEXT: ContextVar[bool] = ContextVar("runtime_step_context")
_RUN_BINDINGS: ContextVar[dict[int, _RunBinding] | None] = ContextVar("run_scope", default=None)


@dataclass(frozen=True, slots=True)
class RunScopeBinding:
    """结构化身份与 runner 临时任务属性，供执行线程之间显式交接。"""

    scope: RunScope
    is_subagent: bool = False
    task_attributes: dict[str, object] | None = None


@dataclass(slots=True)
class _RunBinding:
    agent_reference: weakref.ReferenceType[object] | object | None
    owner: weakref.ReferenceType[threading.Thread | RuntimeStepScope]
    state: RunScopeBinding | None

    def agent(self) -> object | None:
        value = self.agent_reference
        return value() if isinstance(value, weakref.ReferenceType) else value

    def retire(self) -> None:
        # 复制出去的 Context 可能活得更长。退出后立即解除原身份和任务属性的引用。
        self.agent_reference = None
        self.state = None


@dataclass(frozen=True, slots=True)
class _RunScopeToken:
    binding: _RunBinding
    token: Token[dict[int, _RunBinding] | None]


class RuntimeStepScope:
    """独占一轮可恢复执行的临时属性。仅在实际执行该步的线程绑定。"""

    def __init__(self, agent):
        self.agent = agent
        self.attributes = {}
        self._inherited: _RunBinding | None = None

    def capture_context(self) -> Context:
        """只把创建时的同一 Agent 身份显式交给可停泊的执行步。"""
        context = copy_context()
        snapshot = snapshot_run_scope(self.agent)
        self._inherited = context.run(_set_run_binding, self.agent, snapshot, self).binding
        return context

    def close(self) -> None:
        if self._inherited is not None:
            self._inherited.retire()
            self._inherited = None

    @contextmanager
    def activate(self):
        previous = getattr(_LOCAL, "step_scope", None)
        attachment = [self, _STEP_CONTEXT.set(True)]
        _LOCAL.step_scope = attachment
        try:
            yield
        finally:
            _LOCAL.step_scope = previous
            _STEP_CONTEXT.reset(attachment[1])


def active_runtime_step_scope(agent):
    attachment = getattr(_LOCAL, "step_scope", None)
    if attachment is None or attachment[0].agent is not agent:
        return None
    return attachment[0]


def owns_runtime_step_context(scope: RuntimeStepScope) -> bool:
    """复制的 Context 继承读取值，但不能取得原执行步的写权限。"""
    attachment = getattr(_LOCAL, "step_scope", None)
    if attachment is None or attachment[0] is not scope:
        return False
    try:
        _STEP_CONTEXT.reset(attachment[1])
    except ValueError:
        return False
    attachment[1] = _STEP_CONTEXT.set(True)
    return True


# LLM: SimpleAgent is shared by gateway workers, so transient run attributes must be isolated per OS thread.
# 类用途: 让现有 getattr/setattr/delattr 调用继续工作，同时避免前台聊天和后台任务互相覆盖当前运行状态。
class ThreadLocalAgentAttribute:
    """Descriptor storing one transient attribute per agent and worker thread."""

    # LLM: Each descriptor owns an independent thread-local weak map keyed by Agent identity.
    # 函数用途: 初始化一个与原 Agent 属性同名的线程本地描述符。
    def __init__(self, name: str) -> None:
        self.name = str(name)
        self._local = threading.local()

    # LLM: Weak keys prevent destroyed agents from leaking stale values into a later object-id reuse.
    # 函数用途: 取得当前线程的弱引用属性表，对象销毁时自动清理。
    def _values(self) -> weakref.WeakKeyDictionary:
        values = getattr(self._local, "values", None)
        if not isinstance(values, weakref.WeakKeyDictionary):
            values = weakref.WeakKeyDictionary()
            self._local.values = values
        return values

    def _storage(self, instance):
        scope = active_runtime_step_scope(instance)
        if scope is not None:
            return scope.attributes, self
        return self._values(), instance

    # LLM: Raising AttributeError preserves hasattr/getattr(default) behavior used by runtime scopes.
    # 函数用途: 读取当前线程中该 agent 的临时值；未设置时表现得像普通属性不存在。
    def __get__(self, instance, owner=None):
        if instance is None:
            return self
        values, key = self._storage(instance)
        if key not in values:
            raise AttributeError(self.name)
        return values[key]

    # LLM: Values are keyed by agent identity because one worker may nest calls across scoped agents.
    # 函数用途: 只给当前线程的当前 agent 写临时运行值。
    def __set__(self, instance, value) -> None:
        values, key = self._storage(instance)
        values[key] = value

    # LLM: Scope cleanup must not affect another worker currently using the same SimpleAgent.
    # 函数用途: 删除当前线程的值，用于 run/tool scope 的 finally 恢复。
    def __delete__(self, instance) -> None:
        values, key = self._storage(instance)
        if key not in values:
            raise AttributeError(self.name)
        values.pop(key, None)


def _binding_owner(agent: object) -> threading.Thread | RuntimeStepScope:
    return active_runtime_step_scope(agent) or threading.current_thread()


def _set_run_binding(
    agent: object,
    state: RunScopeBinding | None,
    owner: threading.Thread | RuntimeStepScope,
) -> _RunScopeToken:
    bindings = {
        key: binding for key, binding in (_RUN_BINDINGS.get() or {}).items()
        if binding.agent() is not None and binding.owner() is not None
    }
    try:
        reference = weakref.ref(agent)
    except TypeError:
        reference = agent
    binding = _RunBinding(reference, weakref.ref(owner), state)
    bindings[id(agent)] = binding
    return _RunScopeToken(binding, _RUN_BINDINGS.set(bindings))


def _current_run_state(agent: object) -> RunScopeBinding | None:
    bindings = _RUN_BINDINGS.get()
    binding = bindings.get(id(agent)) if bindings is not None else None
    # 3.14t 默认把 Context 复制给新线程。继承来的一行只有原执行线程或显式恢复的执行步可读。
    if binding is not None and binding.owner() is _binding_owner(agent) and binding.agent() is agent:
        return binding.state
    return None


def current_run_scope(agent: object) -> RunScope | None:
    """返回当前实际执行切片绑定的身份。"""
    state = _current_run_state(agent)
    return state.scope if state is not None else None


@contextmanager
def bind_run_scope(agent: object, state: RunScopeBinding | None):
    """临时安装当前身份，并在正常返回、异常或取消时恢复外层。"""
    previous = _set_run_binding(agent, state, _binding_owner(agent))
    try:
        yield
    finally:
        _restore_run_binding(previous)


def run_scope_for_owner(agent: OwnerHomePort, scope: RunScope) -> RunScope:
    """将当前 Agent 的规范 owner 布局带入临时执行身份。"""
    home = getattr(agent, "home_paths", None)
    return replace(
        scope,
        owner_type=_text_run_id(getattr(home, "owner_kind", "")),
        owner_id=_text_run_id(getattr(home, "owner_id", "")),
    )


def snapshot_run_scope(agent: object) -> RunScopeBinding | None:
    """为跨线程边界显式冻结身份及任务属性快照。"""
    state = _current_run_state(agent)
    if state is not None and state.task_attributes is not None:
        return replace(state, task_attributes=dict(state.task_attributes))
    return state


def _restore_run_binding(previous: _RunScopeToken) -> None:
    _RUN_BINDINGS.reset(previous.token)
    previous.binding.retire()


def set_current_subagent_context(
    agent: OwnerHomePort,
    *,
    run_id: str,
    attempt_id: str = "",
    task_attributes: dict[str, object] | None = None,
) -> _RunScopeToken:
    """为既有调用者显式绑定 runner，新入口可用 bind_run_scope 自动清理。"""
    scope = RunScope(run_id=_text_run_id(run_id), attempt_id=_text_run_id(attempt_id))
    state = RunScopeBinding(run_scope_for_owner(agent, scope), True, task_attributes)
    return _set_run_binding(agent, state, _binding_owner(agent))


def restore_current_subagent_context(agent: object, previous: _RunScopeToken) -> None:
    """恢复当前 Agent 的 runner 身份。"""
    if previous.binding.agent() is not agent:
        raise ValueError("当前 Agent 与 runner 绑定的 Agent 不一致。")
    _restore_run_binding(previous)


def current_subagent_run_id(agent: object) -> str:
    state = _current_run_state(agent)
    return state.scope.run_id if state is not None and state.is_subagent else ""


def is_main_agent_run(agent: object, params: object) -> bool:
    """CLI 与会话主轮分别用 default 和 conversation。无父边的派工仍绑定子运行。"""
    scope = str(getattr(params, "context_scope", "default") or "default").strip().lower()
    return scope in {"default", "conversation"} and not current_subagent_run_id(agent)


def current_subagent_attempt_id(agent: object) -> str:
    state = _current_run_state(agent)
    return state.scope.attempt_id if state is not None and state.is_subagent else ""


def compact_attempt_id(agent: object, attempt_id: str = "") -> str:
    """在停泊或切换线程前固定实际执行轮；不以会话、请求号或压缩计量号推断身份。"""
    runner = current_subagent_attempt_id(agent)
    if runner or attempt_id:
        return runner or attempt_id
    scope = current_run_scope(agent)
    return scope.attempt_id if scope else ""


def current_task_attributes(agent: object) -> dict[str, object] | None:
    state = _current_run_state(agent)
    if state is not None and state.is_subagent:
        return state.task_attributes
    value = getattr(agent, "_current_task_attributes", None)
    return value if isinstance(value, dict) else None


# LLM: This is the single in-process seam for the active canonical task root.
# A typed subagent runner context outranks the legacy transient main-turn field.
# 函数用途: 返回当前主代理或任意层级子代理真正绑定的任务目录。
def current_task_root(agent) -> str:
    attrs = current_task_attributes(agent)
    workspace = attrs.get("run_workspace") if isinstance(attrs, dict) else None
    runner_root = workspace.get("task_root") if isinstance(workspace, dict) else ""
    if isinstance(runner_root, str | Path) and str(runner_root).strip():
        return str(runner_root).strip()
    raw = getattr(agent, "_current_run_task_workspace", "")
    return str(raw).strip() if isinstance(raw, str | Path) else ""


# LLM: Runtime IDs accept only explicit strings so arbitrary objects cannot become authority keys.
# 函数用途: 把 runner 身份字段安全收紧为去空白字符串。
def _text_run_id(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()


def current_conversation_task_attributes(agent: object) -> dict[str, object]:
    """Return the current structured task scope for a main or delegated turn."""

    current = getattr(agent, "_current_run_params", None)
    attributes = getattr(current, "task_attributes", None)
    if isinstance(attributes, dict):
        return attributes
    try:
        delegated = current_task_attributes(agent)
    except (AttributeError, ImportError, RuntimeError):
        delegated = None
    return delegated if isinstance(delegated, dict) else {}


__all__ = [
    "current_conversation_task_attributes",
    "RunScopeBinding",
    "ThreadLocalAgentAttribute",
    "bind_run_scope",
    "current_run_scope",
    "compact_attempt_id",
    "current_subagent_attempt_id",
    "current_subagent_run_id",
    "is_main_agent_run",
    "current_task_attributes",
    "restore_current_subagent_context",
    "run_scope_for_owner",
    "set_current_subagent_context",
    "snapshot_run_scope",
]
