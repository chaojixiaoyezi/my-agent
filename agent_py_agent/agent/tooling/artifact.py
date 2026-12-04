# LLM: 归档读取以host身份和逻辑ref为权限源；全读有效预算只准备一次，有限读先预留，所有已预留分支finally结算。
# 模块用途: 分页读取大工具输出，避免预算二次查找，并限制同run的并发读取总量。
from __future__ import annotations

"""tool implementation for explicit externalized artifact reads."""

import json
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..memory_archive.artifact.read_modes import ARTIFACT_DEFAULT_READ_CHARS
from ..memory_archive.artifact.reader import (
    PreparedToolOutputArtifactRead,
    ReadToolOutputArtifactRequest,
    estimate_tool_output_artifact_size,
    prepare_tool_output_artifact_read,
    read_tool_output_artifact,
)
from ..settings.defaults import default_config_int
from .models import (
    BaseTool,
    ConcurrencyPolicy,
    EffectResolverPolicy,
    OutputPolicy,
    ResourceScopePolicy,
    ToolHandlerOutcome,
    ToolInputPolicy,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
    TrustedParameterBinding,
)
from .result_display import artifact_read_display

# artifact 正文读取预算的固定滚动窗口（10 分钟）；额度只由 tool_artifact_read_budget_max_chars 决定（原窗口配置已并入）。
_ARTIFACT_READ_BUDGET_WINDOW_SECONDS = 600


@dataclass(frozen=True)
class ArtifactReadBudgetRequest:
    run_id: str
    requested_chars: int
    now: float | None = None


# LLM: pending 预留与已消费账共用一把短锁；读盘在锁外，失败必须释放预留。
# 类用途: 防止同一 run 的并发读取都通过检查而合计超预算。
class ArtifactReadBudget:
    # LLM: 容量 0 保持不限制；记录只保留计费窗口和正在读取的请求。
    # 函数用途: 初始化进程内读取配额，不读写用户记忆。
    def __init__(self, *, window_seconds: int, max_chars: int) -> None:
        self.window_seconds = max(0, int(window_seconds or 0))
        self.max_chars = max(0, int(max_chars or 0))
        self._events_by_run: dict[str, deque[tuple[float, int]]] = {}
        self._used_by_run: dict[str, int] = {}
        self._pending_by_run: dict[str, int] = {}
        self._pending: dict[object, tuple[str, int]] = {}
        # 仅是事件队列的清理游标：每个run最多一个索引，不另存收费事实。
        self._maintenance_runs: OrderedDict[str, None] = OrderedDict()
        self._lock = threading.Lock()

    # LLM: 检查和记 pending 不能分离；返回 token 只能由同一预算对象结算一次。
    # 函数用途: 为即将读取的正文原子预留额度，拒绝时不发生读盘。
    def reserve(self, request: ArtifactReadBudgetRequest) -> tuple[object | None, str]:
        run_id = str(request.run_id or "").strip()
        if not run_id or self.window_seconds <= 0 or self.max_chars <= 0:
            return None, ""
        requested = max(0, int(request.requested_chars))
        if requested <= 0:
            return None, ""
        now = float(time.monotonic() if request.now is None else request.now)
        with self._lock:
            self._expire_run(run_id, now)
            self._maintain_idle_runs(now)
            used = self._used_by_run.get(run_id, 0) + self._pending_by_run.get(run_id, 0)
            if used + requested > self.max_chars:
                return None, _budget_error(run_id, self.max_chars, self.window_seconds,
                                           f"已用和预留 {used} 字符，本次请求 {requested} 字符")
            token = object()
            self._pending[token] = (run_id, requested)
            self._pending_by_run[run_id] = self._pending_by_run.get(run_id, 0) + requested
            return token, ""

    # LLM: 只结算已登记 token；异常/取消传 0 释放预留，不能为失败读取扣成功额度。
    # 函数用途: 读盘结束后按实际返回字符结算，并移除在途额度。
    def settle(self, token: object | None, chars: int) -> None:
        with self._lock:
            entry = self._pending.pop(token, None)
            now = time.monotonic()
            if entry is not None:
                run_id, reserved = entry
                pending = self._pending_by_run[run_id] - reserved
                if pending:
                    self._pending_by_run[run_id] = pending
                else:
                    del self._pending_by_run[run_id]
                self._expire_run(run_id, now)
                charged = max(0, int(chars))
                if charged:
                    events = self._events_by_run.setdefault(run_id, deque())
                    # 完全相同到期时刻才合并，不用近似桶，也不丢仍有效事件。
                    if events and events[-1][0] == now:
                        events[-1] = (now, events[-1][1] + charged)
                    else:
                        events.append((now, charged))
                    self._used_by_run[run_id] = self._used_by_run.get(run_id, 0) + charged
                    self._maintenance_runs.setdefault(run_id, None)
            self._maintain_idle_runs(now)

    def _expire_run(self, run_id: str, now: float, *, limit: int | None = None) -> None:
        """在原锁下弹过期头并同步减总量；本run精确清理，其它run只做有限维护。"""
        events = self._events_by_run.get(run_id)
        if events is None:
            return
        expired, count = 0, 0
        cutoff = now - self.window_seconds
        while events and events[0][0] <= cutoff and (limit is None or count < limit):
            expired += events.popleft()[1]
            count += 1
        if events:
            self._used_by_run[run_id] -= expired
        else:
            del self._events_by_run[run_id]
            self._used_by_run.pop(run_id, None)
            self._maintenance_runs.pop(run_id, None)

    def _maintain_idle_runs(self, now: float) -> None:
        """每次至多8个run、每run8个事件；无后台线程，闲置历史随后续操作收敛。"""
        for _ in range(min(8, len(self._maintenance_runs))):
            run_id, _ = self._maintenance_runs.popitem(last=False)
            self._expire_run(run_id, now, limit=8)
            if run_id in self._events_by_run:
                self._maintenance_runs[run_id] = None


# 常量用途: read_artifact 的 run/task/request 身份只绑定宿主 run_scope 的同名字段，模型参数不能覆盖。
_READ_ARTIFACT_TRUSTED_BINDINGS = tuple(
    (name, TrustedParameterBinding(source_refs=(f"run_scope.{name}",), authority="host_authoritative"))
    for name in ("run_id", "task_id", "request_id")
)


# LLM: 只读、可并行、按逻辑 artifact_ref 声明资源域；身份字段只由宿主绑定，默认读取长度随工具实例传入。
#   改动时联查 ReadArtifactTool 与归档读取测试，不能放宽 internal_parameters 或可信绑定。
# 函数用途: 构造 read_artifact 的唯一运行时策略。
def _read_artifact_runtime_policy(default_read_chars: int) -> ToolRuntimePolicy:
    return ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy("read_only"),
        concurrency_policy=ConcurrencyPolicy("parallel_safe"),
        resource_scopes=ResourceScopePolicy(
            parameter_names=("artifact_ref",),
            parameter_kinds={"artifact_ref": "logical"},
        ),
        output_policy=OutputPolicy(trust="external_data"),
        input_policy=ToolInputPolicy(
            internal_parameters=("__artifact_read_scope_mode", "run_id", "task_id", "request_id"),
            safe_parameter_defaults=(("offset", 0), ("mode", "slice"), ("max_chars", default_read_chars)),
            trusted_parameter_bindings=_READ_ARTIFACT_TRUSTED_BINDINGS,
        ),
    )


# LLM: 唯一模型归档读取入口；请求局部prepared只在宿主预算/read之间共享，路径和身份不进入模型投影或Schema。
# 类用途: 按稳定引用分段读取大输出，保留预算预留/结算和安全续读合同。
class ReadArtifactTool(BaseTool):
    model_spec = ToolModelSpec(
        name="read_artifact",
        description="显式读取已外置 tool-output artifact 的正文切片；不能读取任意文件路径。",
        input_schema={
            "type": "object",
            "properties": {
                "artifact_ref": {
                    "type": "string",
                    "description": "工具结果给出的逻辑 artifact_ref（优先 scoped_call_id）；不要填写或猜内部文件路径。",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "mode=slice 时从正文第几个字符开始读取，默认 0；head/tail/search 会忽略它。",
                },
                "max_chars": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "最多读取多少字符；0 表示读取全部。",
                },
                "mode": {
                    "type": "string",
                    "enum": ["slice", "head", "tail", "search"],
                    "description": "读取模式，默认 slice；tail 直接返回真实末尾且不再需要向后续读。",
                },
                "query": {"type": "string", "description": "mode=search 时要搜索的关键词。"},
            },
            "required": ["artifact_ref"],
            "additionalProperties": False,
        },
        hints=ToolModelHints(
            category="memory",
            use_cases=(
                "memory archive resume 只给出 artifact path/hash/size 后，需要显式查看正文片段",
                "接管或救援时核对大工具输出的具体内容",
            ),
            avoid_when=(
                "只是要看普通工作区文件时使用 read_file",
                "artifact ref 没有来自 tool output index、manifest 或恢复包",
            ),
            keywords=("artifact", "tool_output", "externalized", "read_artifact", "checkpoint"),
            examples=(
                '{"tool": "read_artifact", "artifact_ref": "run-123:2-1", "offset": 0, "max_chars": 4000}',
                '{"tool": "read_artifact", "artifact_ref": "run-123:2-1", "mode": "tail", "max_chars": 1000}',
            ),
        ),
    )

    # LLM: 读取额度窗口固定 10 分钟，额度字符数来自 tool_artifact_read_budget_max_chars（0 = 不限制）；只建对象，不读盘。
    # 函数用途: 创建归档正文读取工具，绑定归档根目录、默认读取长度和按 run 计的读取额度。
    def __init__(
        self,
        root: Path,
        *,
        artifact_read_budget_max_chars: int | None = None,
        default_read_chars: int | None = None,
        index_lookup_timeout_ms: int | None = None,
    ):
        self.root = Path(root)
        self.default_read_chars = _artifact_read_chars(default_read_chars)
        self.index_lookup_timeout_ms = _config_int(
            "tool_artifact_index_lookup_timeout_ms", index_lookup_timeout_ms
        )
        self.runtime_policy = _read_artifact_runtime_policy(self.default_read_chars)
        self.read_budget = ArtifactReadBudget(
            window_seconds=_ARTIFACT_READ_BUDGET_WINDOW_SECONDS,
            max_chars=_config_int(
                "tool_artifact_read_budget_max_chars", artifact_read_budget_max_chars
            ),
        )

    # LLM: 有限读先reserve；全读仅有效预算prepare一次供估算/read复用；宿主prepared不进入Schema，finally释放pending。
    # 函数用途: 单次查找读取归档并结算实际字符，只向模型投影逻辑引用和窗口。
    def execute(self, params: dict[str, Any]) -> ToolHandlerOutcome:
        request = _read_request_from_params(
            self.root, params, default_read_chars=self.default_read_chars,
            index_lookup_timeout_ms=self.index_lookup_timeout_ms,
        )
        prepared = None
        if request.max_chars <= 0 and self.read_budget.max_chars > 0 and str(request.run_id or "").strip():
            prepared = prepare_tool_output_artifact_read(request)
        reservation, budget_error = self.read_budget.reserve(
            ArtifactReadBudgetRequest(
                run_id=request.run_id,
                requested_chars=_budget_requested_chars(request, prepared=prepared),
            )
        )
        if budget_error:
            return ToolHandlerOutcome(
                self.model_spec.name, False, budget_error, error_code="QUOTA_EXCEEDED"
            )
        charged = 0
        try:
            payload = read_tool_output_artifact(request, prepared=prepared) if prepared is not None else read_tool_output_artifact(request)
            ok = payload.get("ok") is True
            if ok:
                charged = int(payload.get("content_chars") or 0)
        finally:
            self.read_budget.settle(reservation, charged)
        model_payload = _model_visible_read_payload(payload)
        return ToolHandlerOutcome(
            self.model_spec.name,
            ok,
            json.dumps(model_payload, ensure_ascii=False),
            error_code=(
                "" if ok else str(payload.get("error_code") or "TOOL_EXECUTION_FAILED").upper()
            ),
            result_envelope={'display': artifact_read_display(model_payload)},
        )


# LLM: Never copy artifact_path/request_id/run_id/task_id from the host reader into model output.
# Continuation must reuse the canonical logical ref and only the public slice parameters.
# 函数用途: 把完整读取事实裁成模型可安全照抄的分页结果。
def _model_visible_read_payload(payload: dict[str, Any]) -> dict[str, Any]:
    allowed = (
        "ok",
        "kind",
        "tool",
        "call_id",
        "sha256",
        "size_bytes",
        "content_hash_verified",
        "reads_artifact_body",
        "read_mode",
        "content_offset",
        "content_max_chars",
        "content_chars",
        "total_chars",
        "window_start",
        "window_end",
        "has_more_before",
        "has_more_after",
        "next_offset",
        "truncated",
        "search_query",
        "match_count",
        "search_truncated",
        "content",
        "error_code",
        "message",
        "index_state",
        "retry_after_ms",
    )
    projected = {key: payload[key] for key in allowed if key in payload}
    logical_ref = str(
        payload.get("canonical_artifact_ref")
        or payload.get("artifact_ref")
        or ""
    ).strip()
    if logical_ref:
        projected["artifact_ref"] = logical_ref
    if payload.get("ok") is not True:
        return projected
    has_more_after = payload.get("has_more_after") is True
    if has_more_after and logical_ref:
        projected["next_read"] = {
            "artifact_ref": logical_ref,
            "mode": "slice",
            "offset": int(payload.get("next_offset") or 0),
            "max_chars": int(payload.get("content_max_chars") or 0),
        }
    else:
        projected["at_end"] = payload.get("read_mode") != "search"
    return projected


def _read_request_from_params(
    root: Path,
    params: dict[str, Any],
    *,
    default_read_chars: int,
    index_lookup_timeout_ms: int,
) -> ReadToolOutputArtifactRequest:
    return ReadToolOutputArtifactRequest(
        root=_artifact_read_root(root, params),
        index_lookup_timeout_ms=index_lookup_timeout_ms,
        artifact_ref=str(params.get("artifact_ref") or ""),
        offset=int(params.get("offset", 0) or 0),
        max_chars=int(params.get("max_chars", default_read_chars) or 0),
        mode=str(params.get("mode") or "slice"),
        query=str(params.get("query") or ""),
        run_id=str(params.get("run_id") or ""),
        task_id=str(params.get("task_id") or ""),
        request_id=str(params.get("request_id") or ""),
        scope_mode=str(params.get("__artifact_read_scope_mode") or ""),
    )


# LLM: 宿主内部根参数是认证边界，保留原路径给nofollow；规范化只在reader的定位投影中进行，不能提前resolve链接目标。
# 函数用途: 选择宿主指定的归档根，并保留根symlink的可检测性。
def _artifact_read_root(root: Path, params: dict[str, Any]) -> Path:
    artifact_root = str(
        params.get("__artifact_read_root") or params.get("__task_work_dir") or ""
    ).strip()
    if not artifact_root:
        return root
    try:
        return Path(artifact_root).expanduser()
    except OSError:
        return root


# LLM: artifact 正文默认读取预算的唯一来源是 read_modes.ARTIFACT_DEFAULT_READ_CHARS（2026-09-28 参数减量 C 组）；
#   这里只做“调用方显式值优先、非法值回落常量”的归一化，不要再退回读配置。
# 函数用途: 决定一次 artifact 正文读取在调用方没给预算时读多少字符。
def _artifact_read_chars(value: int | None) -> int:
    if value is not None:
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            pass
    return ARTIFACT_DEFAULT_READ_CHARS


def _config_int(key: str, value: int | None) -> int:
    if value is not None:
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            pass
    return default_config_int(key, minimum=0)


# LLM: 无prepared的全读代表无有效计费预算，不能为reserve(0)额外查索引；有限读始终按指定字符预留。
# 函数用途: 在不增加查找的前提下计算预留字符数，真正费用在finally按返回字符结算。
def _budget_requested_chars(request: ReadToolOutputArtifactRequest, *, prepared: PreparedToolOutputArtifactRead | None = None) -> int:
    requested = max(0, int(request.max_chars or 0))
    if requested > 0:
        return requested
    if prepared is None:
        return 0
    estimated = estimate_tool_output_artifact_size(request, prepared=prepared)
    return 0 if estimated is None else estimated


def _budget_error(run_id: str, max_chars: int, window_seconds: int, detail: str) -> str:
    return (
        f"artifact 读取预算已达到：run_id={run_id} 最近 {window_seconds} 秒最多读取 {max_chars} 字符。"
        f"原因：{detail}。请改用 mode=search/head/tail 或更小 max_chars 读取窄片段；"
        "如果仍缺证据，请向父级上报需要继续读取或提高预算。"
    )
