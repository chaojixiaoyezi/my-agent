"""受托会话的只读上界由宿主传入，沿当前工具调用和嵌套派发收窄。"""
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from .action_policy import ActionDecision
from .models import EffectResolverPolicy, ToolRuntimePolicy, tool_effect_for_runtime_policy

# 仅覆盖当前派发上下文。长期 worker 复用时由宿主显式传递本次约束。
_delegated_read_only: ContextVar[bool] = ContextVar("delegated_read_only", default=False)


def is_delegated_read_only(enabled: object = False) -> bool:
    return enabled is True or _delegated_read_only.get()


@contextmanager
def delegated_read_only_scope(enabled: bool) -> Iterator[None]:
    """已在只读调用内时，内层托管调用不能把约束降回常规权限。"""
    if enabled is not True or _delegated_read_only.get():
        yield
        return
    token = _delegated_read_only.set(True)
    try:
        yield
    finally:
        _delegated_read_only.reset(token)


def delegated_tool_denial(runtime: object, arguments: object) -> ActionDecision | None:
    """只读判定复用 ActionPolicy 的冻结工具效果解析，不从调用参数获取授权。"""
    policy = getattr(runtime, "runtime_policy", None)
    effect = None
    mutates_workspace = None
    reason = "当前冻结快照缺少完整工具效果声明。"
    if isinstance(policy, ToolRuntimePolicy) and isinstance(policy.effect_resolver, EffectResolverPolicy):
        mutates_workspace = policy.mutates_workspace
        try:
            effect = tool_effect_for_runtime_policy(policy, arguments)
        except (KeyError, TypeError, ValueError):
            pass
        if effect == "read_only" and mutates_workspace is False:
            return None
        if effect in {"read_only", "mutating", "dangerous"} and type(mutates_workspace) is bool:
            reason = f"受托只读范围拒绝本工具效果（effect={effect}, mutates_workspace={mutates_workspace}）。"
    next_action = "请选择当前快照声明为只读且不修改工作区的工具；需要写入时由原宿主另行授权发起请求。"
    return ActionDecision("deny", ("DELEGATED_SCOPE_DENIED",), {
        "failure_stage": "authorization",
        "delegated_read_only": True,
        "delegated_effect": effect,
        "mutates_workspace": mutates_workspace,
        "boundary_error": reason + next_action,
        "next_action": next_action,
    })
