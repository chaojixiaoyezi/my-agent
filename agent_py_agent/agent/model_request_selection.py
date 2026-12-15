# LLM: 请求宿主只能在原渲染与发送安全点提供回调；ContextVar 不授予权限，不保存身份或模型目录，默认路径零额外 I/O。
# 模块用途: 让宿主选模和完整压缩恢复共用主生成安全点，原身份和提交仍由各宿主负责。
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from threading import get_ident
from time import monotonic_ns

_HOST: ContextVar[object | None] = ContextVar("model_request_selection_host", default=None)
_DETAIL: ContextVar[tuple | None] = ContextVar("first_model_detail", default=None)


def first_model_checkpoint(agent, request_id, stage):
    timing = getattr(_HOST.get(), "model_request_stage_timing", None)
    if timing is not None:
        timing.checkpoint(agent, request_id, stage)


@contextmanager
def first_model_detail_scope(agent, request_id):
    """只计入本线程的同步准备；发现线程继承上下文也不能把异步工作加进主路径。"""
    timing = getattr(_HOST.get(), "model_request_stage_timing", None)
    # 即使 Context 被线程继承，也不额外持有 Agent、宿主或请求。
    totals = {}
    token = _DETAIL.set((get_ident(), totals) if timing is not None else None)
    try:
        yield
    finally:
        _DETAIL.reset(token)
        for name, (count, elapsed_ns) in totals.items():
            timing.detail(agent, request_id, name, count, elapsed_ns)


@contextmanager
def measure_first_model_detail(name):
    active = _DETAIL.get()
    if active is None or active[0] != get_ident():
        yield
        return
    _, totals = active
    started = monotonic_ns()
    try:
        yield
    finally:
        count, elapsed = totals.get(name, (0, 0))
        totals[name] = count + 1, elapsed + monotonic_ns() - started


# LLM: 仅宿主确认尚未进入 provider 时可抛此类型；普通 HTTP/模型错误不得转换成它，避免重复发送。
# 类用途: 通知原调用者撤销临时候选并且只恢复一次原模型。
class ModelRequestSelectionRejected(RuntimeError):
    pass


# LLM: 绑定对象来自内部入口；finally 清理，复制上下文的原生成 worker 可读取同一对象但不能关闭 caller 的绑定。
# 函数用途: 在一个原请求的完整生命周期内安装可选采用回调。
@contextmanager
def model_request_selection_scope(host: object):
    token = _HOST.set(host)
    try:
        yield
    finally:
        _HOST.reset(token)


# LLM: 共用真实渲染安全点绑定已提交线程人格事实；候选投影复制request，不从候选状态刷新快照。
# 函数用途: 主/子/后台同源冻结人格，再允许宿主保留实际材料，无线程保持旧行为。
def render_selected_request(agent: object, params: object, request: object) -> str:
    from .agent_core.subagent.model_selection import render_first_request_prompt
    from .prompting_parts.thread_persona import thread_persona_scope

    request.thread_persona = thread_persona_scope(agent, params)
    host = _HOST.get()
    rendered = host.render(agent, params, request) if host is not None else None
    return rendered if rendered is not None else render_first_request_prompt(agent, params, request)


# LLM: 只在真实业务请求选模前调用；先确定上下文，再保存模型拒绝回退基线，不重新准备提示。
# 函数用途: 让宿主在首次选模之前完成同次输入的自动压缩或恢复。
def prepare_request_context(agent: object, params: object, prompt: str) -> tuple[object, str]:
    callback = getattr(_HOST.get(), "prepare_request", None)
    return callback(agent, params, prompt) if callback is not None else (params, prompt)


# LLM: 宿主已为同一次模型请求提交恢复候选时交回（参数, prompt），否则 None；按对象身份匹配，不读 I/O、不跨请求。
# 函数用途: 让瞬断重试复用已提交的恢复请求，而不是在旧参数上重建压缩前的请求。
def committed_request_selection(agent: object, params: object) -> tuple[object, str] | None:
    callback = getattr(_HOST.get(), "committed_selection", None)
    return callback(agent, params) if callback is not None else None


# LLM: 只把原完整模型参数交给请求宿主；无作用域时返回同一对象和同一字节，不改变子代理采用策略。
# 函数用途: 在首请求完整准备后选定本工作片依赖，工具后续轮次保持已采用配置。
def select_request_model(agent: object, params: object, prompt: str) -> tuple[object, str]:
    host = _HOST.get()
    return host.select(agent, params, prompt) if host is not None else (params, prompt)


# LLM: 回调位于原 provider observer/准入内、实际网络前；宿主不得在这里生成模型回复或重新调用 Jev。
# 恢复专用宿主没有发送前事务，不能为适配接口另造空事务。
# 函数用途: 对提供此回调的宿主执行最终发送检查。
def before_model_request_send(backend: object, prompt: str, state: object) -> None:
    host = _HOST.get()
    callback = getattr(host, "before_send", None)
    if callback is not None:
        callback(backend, prompt, state)


# LLM: 只在 caller 处理明确的发送前拒绝，ContextVar token 在创建它的线程退出；不得吞取消或 HTTP 错误。
# 函数用途: 撤销尚未提交的临时候选，随后原生成入口可沿原模型执行一次。
def reject_request_selection(agent: object, params: object) -> None:
    host = _HOST.get()
    if host is None:
        raise RuntimeError("缺少模型请求宿主。")
    host.reject(agent, params)


# LLM: 仅内部恢复宿主可领取本次Compact时点；没有该方法的正常选模宿主不改变原自动回收。
# 函数用途: 在完整恢复捕获前暂缓自动压缩，避免同来源先被另一路提交。
def request_owns_compact(agent: object, params: object) -> bool:
    host = _HOST.get()
    callback = getattr(host, "owns_compact", None)
    return callback is not None and callback(agent, params) is True


def supply_turn(agent, params):
    turn = getattr(_HOST.get(), "supply", None)
    return turn if turn is not None and turn.eligible(agent, params) else None


def record_background_success(agent, params):
    if getattr(params, "source", "") == "background_main_agent":
        from .conversation.background_supply_backoff import observe_background_sample

        observe_background_sample(agent)


def record_background_outage(agent, params, error):
    # 只在实际探针或主采样仍绑定原模型时记录；不用后来重读的线程猜测失败线路。
    if getattr(params, "source", "") == "background_main_agent":
        bind_background_failure(agent, error)


def bind_background_failure(agent, error):
    from .conversation.background_supply_backoff import (
        is_supply_outage,
        supply_binding_key,
        supply_route_key,
    )
    from .conversation.compact_guard import is_provider_quota_failure
    from .settings.model_scope import provider_availability_key

    if not getattr(error, "supply_route_key", "") and (is_supply_outage(error) or is_provider_quota_failure(error)):
        error.supply_provider_key = provider_availability_key(agent, getattr(agent, "config", None))
        error.supply_route_key = supply_route_key(agent)
        error.supply_binding_key = supply_binding_key(agent)
