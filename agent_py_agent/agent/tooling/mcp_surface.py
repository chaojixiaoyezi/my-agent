# LLM: 接入面只是宿主冻结的目录可见性输入：只能隐藏工具或让已授权工具首轮直出，不授予执行、RBAC、owner 或审批。
#   主运行由 Gateway 按受信入口声明绑定（进出成对复位）；子孙运行按 canonical 任务记录以 run_id 为键补绑，键不符即不采用。
# 模块用途: 校验接入面标识与 MCP 服务的接入面策略，并为一次运行解析宿主绑定的接入面。
from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

# 接入面标识：小写字母开头，仅含小写字母、数字、下划线或连字符，总长 1-64；不做大小写或空白归一。
SURFACE_IDENTIFIER = re.compile(r"[a-z][a-z0-9_-]{0,63}")
# 单个 MCP 服务的 allowed_surfaces / eager_surfaces 列表最多声明的接入面个数（配置格式上限）。
MCP_SURFACE_LIST_MAX_COUNT = 32
# 宿主把创建回合的冻结接入面写进工作记录 metadata（如持续目标）时用的键；只由宿主写入，模型参数与请求体不能设置。
HOST_TOOL_SURFACE_KEY = "host_tool_surface.v1"


# 类用途: 表示接入面标识或接入面策略不合法；调用方转成各自既有的配置或请求错误码。
class SurfaceIdentifierError(ValueError):
    pass


# LLM: 严格校验，不 strip、不改大小写；非字符串、空串、越界字符或超长一律拒绝，不能把拼写错误静默变成另一个接入面。
# 函数用途: 校验并返回一个接入面标识。
def validated_surface(value: object) -> str:
    if type(value) is not str or not SURFACE_IDENTIFIER.fullmatch(value):
        raise SurfaceIdentifierError("接入面标识必须是 1-64 位、小写字母开头的小写字母、数字、下划线或连字符")
    return value


# LLM: 缺省（None）表示未声明；声明后必须是有界、无重复的标识列表。裸字符串不当列表逐字拆开。
# 函数用途: 校验一个接入面列表配置，返回不可变元组；未声明返回 None。
def validated_surface_list(value: object, *, field_name: str) -> tuple[str, ...] | None:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        raise SurfaceIdentifierError(f"{field_name} 必须是接入面标识列表")
    if len(value) > MCP_SURFACE_LIST_MAX_COUNT:
        raise SurfaceIdentifierError(f"{field_name} 最多声明 {MCP_SURFACE_LIST_MAX_COUNT} 个接入面")
    surfaces = tuple(validated_surface(item) for item in value)
    if len(set(surfaces)) != len(surfaces):
        raise SurfaceIdentifierError(f"{field_name} 不能重复声明同一接入面")
    return surfaces


# LLM: allowed 显式为空会让服务在所有接入面都不可见，按配置错误拒绝；eager 必须是 allowed 的子集，避免“首轮直出却不可见”的矛盾。
# 函数用途: 校验一对接入面策略字段并返回 (allowed, eager)。
def validated_surface_policy(allowed: object, eager: object) -> tuple[tuple[str, ...] | None, tuple[str, ...]]:
    allowed_surfaces = validated_surface_list(allowed, field_name="allowed_surfaces")
    eager_surfaces = validated_surface_list(eager, field_name="eager_surfaces") or ()
    if allowed_surfaces is not None and not allowed_surfaces:
        raise SurfaceIdentifierError("allowed_surfaces 不能为空列表；不限制时请省略该字段")
    if allowed_surfaces is not None and not set(eager_surfaces).issubset(allowed_surfaces):
        raise SurfaceIdentifierError("eager_surfaces 必须是 allowed_surfaces 的子集")
    return allowed_surfaces, eager_surfaces


# LLM: 落盘或宿主转交的接入面只作收窄输入：不合法即视为通用接入面（只会更窄），不抛错打断恢复或派工。
# 函数用途: 把宿主记录中的接入面值规范成合法标识或空串（通用接入面）。
def recorded_surface(value: object) -> str:
    return value if type(value) is str and SURFACE_IDENTIFIER.fullmatch(value) else ""


# 类用途: 一次运行上下文里的宿主接入面绑定；children 是本上下文内联执行的子代理祖先链 (run_id, 接入面)。
@dataclass(frozen=True, slots=True)
class _RunSurfaceBinding:
    surface: str | None
    children: tuple[tuple[str, str], ...] = ()


_RUN_SURFACE: ContextVar[_RunSurfaceBinding | None] = ContextVar("mcp_run_tool_surface", default=None)


# LLM: 只由宿主在已校验的请求快照上调用，进出成对复位；作用域内补绑的子运行链随复位一并丢弃，不会漏到下一请求。
# 函数用途: 在一次主运行期间绑定宿主冻结的接入面（空串表示通用接入面）。
@contextmanager
def bound_run_tool_surface(surface: str) -> Iterator[None]:
    token = _RUN_SURFACE.set(_RunSurfaceBinding(surface=validated_surface(surface) if surface else ""))
    try:
        yield
    finally:
        _RUN_SURFACE.reset(token)


# LLM: 子运行起点按 canonical 记录补绑。链只保留到直接父运行为止的祖先再追加本运行：同一线程内联执行的孙代理结束后，
#   父运行仍按自己的记录解析；父不在链上（线程池新起点）则从本运行重新开始。链长受委托深度约束，不随运行次数增长。
# 函数用途: 记录当前上下文里某个子代理运行及其直接父运行的接入面关系。
def note_child_run_tool_surface(run_id: str, parent_run_id: str, surface: str) -> None:
    key = str(run_id or "").strip()
    if not key:
        return
    current = _RUN_SURFACE.get()
    chain = current.children if current is not None else ()
    ids = [item[0] for item in chain]
    parent = str(parent_run_id or "").strip()
    kept = chain[:ids.index(parent) + 1] if parent and parent in ids else ()
    _RUN_SURFACE.set(_RunSurfaceBinding(
        surface=current.surface if current is not None else None,
        children=(*(item for item in kept if item[0] != key), (key, recorded_surface(surface)))))


# LLM: 未绑定即通用接入面（空串）：受限服务隐藏、无首轮直出，只会更窄，不会因缺失绑定而放宽。
# 函数用途: 返回指定 run 在当前上下文下的接入面。
def resolve_run_tool_surface(run_id: str) -> str:
    current = _RUN_SURFACE.get()
    if current is None:
        return ""
    key = str(run_id or "").strip()
    if key:
        for child_id, child_surface in reversed(current.children):
            if child_id == key:
                return child_surface
    return current.surface or ""


# LLM: 策略只读部署配置（MCPServerConfig 上的已校验字段）；没有策略字段的对象按“未声明”处理，行为与旧版逐字节一致。
# 函数用途: 判断某个 MCP 服务配置在给定接入面上是否可见、是否首轮直出。
def surface_policy_for(config: object, surface: str) -> tuple[bool, bool]:
    allowed = getattr(config, "allowed_surfaces", None)
    eager = getattr(config, "eager_surfaces", ())
    allowed = allowed if isinstance(allowed, (tuple, list, frozenset)) else None
    eager = eager if isinstance(eager, (tuple, list, frozenset)) else ()
    visible = allowed is None or surface in allowed
    return visible, bool(visible and surface and surface in eager)
