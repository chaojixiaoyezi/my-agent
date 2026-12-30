from __future__ import annotations

# LLM: Gateway 的 alive / starting / ready / failed 判据只有一份实现，就在本模块的
#   gateway_readiness() 与 wait_for_gateway_readiness()：readiness 的唯一来源是
#   _gateway_record_facts()——先按 pid + 代际（started_at）过滤，再按 _record_precedence
#   的显式优先级选出一条本代权威记录；只有它 status=running 才算 ready，且 state 已越过
#   starting 占位阶段后不允许被后台 heartbeat 的周期 running 覆盖（否则 state 已 failed
#   仍会被误判 ready）。
#   CLI gateway start、CLI 等待、TUI preflight 都必须调用它，任何调用方都不允许再写
#   "PID 活就算就绪"。判据只读结构化字段（PID 记录代际锚点、state/heartbeat 的
#   pid/status/started_at），不读文案、不看文件 mtime。等待使用单调时钟有界预算，
#   墙钟跳变不能延长或缩短配置的时间上限。
# 模块用途: 提供 Gateway 存活、启动阶段与就绪的统一判据，以及状态展示；交互界面通过这里
#   判断是否可以开始发送请求，启动失败时靠结构化 state/reason 分型而不是靠文案。
#   native日志只作有界安全观察，不能反向修改上述健康判据、权限或任务终态。

"""Gateway status and liveness rendering helpers."""

import base64
import hashlib
import json
import math
import os
import re
import shutil
import stat
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from ..common import hot_json
from ..common.display_width import display_width, truncate_display
from ..common.fast_dataclass import fast_frozen
from ..common.log_redaction import redact_sensitive_text
from ..common.step_looks import step_real_path
from ..conversation.channels import redact_host_absolute_paths
from ..path_access_policy import owner_home_by_layout
from ..runtime_errors import runtime_error_report
from .daemon_control import (
    RunningPidReport,
    check_running_pid_record,
    get_running_pid_report,
    read_pid_record_report,
)
from .daemon_metadata import (
    _process_start_observation,
    complete_process_identity,
    process_host_id,
)
from .io import GatewayJsonReadReport, gateway_request_counts, read_json_snapshot
from .paths import GatewayPaths, gateway_chunk_path
from .process_control import is_pid_alive

if TYPE_CHECKING:
    from ...core import SimpleAgent

# 参数减量第 3 批 B 组（2026-09-27）：活着的 Gateway 心跳多少秒没更新就判成 stale，不再是配置项 gateway_stale_seconds；
# 状态载荷的 stale_after_seconds 与 cli/local_commands 的 status 判定都从这里 import。
GATEWAY_STALE_SECONDS = 120


@fast_frozen
@dataclass(frozen=True, slots=True)
class GatewayRunningReport:
    pid: int | None
    alive: bool
    load_error: dict | None = None


@fast_frozen
@dataclass(frozen=True, slots=True)
class GatewayHeartbeatFacts:
    updated_at: float
    age_seconds: float


@fast_frozen
@dataclass(frozen=True, slots=True)
class GatewayStatusRenderContext:
    paths: GatewayPaths
    running_report: GatewayRunningReport
    status: str
    heartbeat_at: float
    heartbeat_age_seconds: float


# LLM: 观测状态只有这四种，调用方按 state 分派，不允许再自己组合 PID/state 文件得到第五种说法。
GATEWAY_READINESS_READY = "ready"
GATEWAY_READINESS_STARTING = "starting"
GATEWAY_READINESS_FAILED = "failed"
GATEWAY_READINESS_STOPPED = "stopped"

# LLM: 有界等待的结局状态：ready / failed（真失败）/ timeout（预算耗尽，可能是仍在启动）。
GATEWAY_WAIT_READY = "ready"
GATEWAY_WAIT_FAILED = "failed"
GATEWAY_WAIT_TIMEOUT = "timeout"

# LLM: reason 是可直接展示和断言的稳定错误码，覆盖"等待超时 / 服务真失败 / 仍在启动 / 从未启动"
#   四种结局；调用方不得从文案或异常正文反推分型。
REASON_GATEWAY_READY = "GATEWAY_READY"
REASON_GATEWAY_STARTING = "GATEWAY_STARTING"
REASON_GATEWAY_START_FAILED = "GATEWAY_START_FAILED"
REASON_GATEWAY_PROCESS_EXITED = "GATEWAY_PROCESS_EXITED"
REASON_GATEWAY_START_TIMEOUT = "GATEWAY_START_TIMEOUT"
REASON_GATEWAY_NOT_READY = "GATEWAY_NOT_READY"

_GATEWAY_RUNNING_STATUS = "running"
# LLM: state 还停在 starting 只说明"生命周期所有者尚未发布 running"，不代表失败；它是唯一允许被
#   heartbeat 的 running 覆盖的占位状态（发布顺序 HTTP bind → heartbeat → state）。
_GATEWAY_STARTING_STATUS = "starting"
# LLM: 这几个状态表示"本代已经不可能再提供服务"：failed/interrupted 由生命周期所有者在服务循环结束后
#   写入（gateway_process.py 的终止/失败记录），http_server_error 由 HTTP 服务线程崩溃时写入
#   （http_service.py 的 _record_serve_error）。三者都必须按失败暴露，不能被后台 heartbeat 的
#   周期 running 掩盖——否则调用方会对着一个不会再响应的网关继续放行请求。
_GATEWAY_FAILED_STATUSES = ("failed", "interrupted", "http_server_error")
_GATEWAY_SOURCE_STATE = "state"
_GATEWAY_SOURCE_HEARTBEAT = "heartbeat"
# 就绪状态轮询间隔 0.2 秒：重启后尽快显示新状态。
_GATEWAY_READY_POLL_SECONDS = 0.2


def starting_sample(record, state, heartbeat, identity):
    """只认存活的本代。父进程的占位给出初始窗口，交接期间旧 state 仍归前任。"""
    if not identity or (record and record.get("kind") != "my-agent-gateway"):
        return {}
    for row in (heartbeat, state):
        if (row.get("status") == "starting" and row.get("pid") == identity["pid"]
                and row.get("process_identity") == identity):
            return {key: row.get(key) for key in (
                "process_identity", "starting_step", "starting_note", "cpu_seconds", "read_blocks", "updated_at")}
    if record.get("status") == "starting" and complete_process_identity(record) == identity:
        return {"process_identity": identity}
    return {}


@dataclass
class StartupWatch:
    """同一代只按工作量续期，心跳时间和展示文字都不能续期。"""

    movement: tuple = ()
    deadline: float = 0.
    step_at: float = 0.

    def observe(self, sample, now):
        identity, step = sample["process_identity"], sample.get("starting_step")
        if not self.movement or self.movement[0] != identity:
            self.step_at, self.movement = 0., ()
        old = self.movement or (identity, None, 0, 0)
        updated = _float_value(sample.get("updated_at"))
        cpu, blocks = (_float_value(sample.get(k)) for k in ("cpu_seconds", "read_blocks"))
        # 心跳损坏时读到的 state 可能更早。不能用旧步骤或回退后重现的累计数续期。
        if not step or updated < self.step_at or cpu < old[2] or blocks < old[3]:
            step = old[1]
        self.step_at = max(self.step_at, updated)
        movement = (identity, step, max(old[2], cpu), max(old[3], blocks))
        if movement != self.movement:
            self.movement = movement
            self.deadline = now + GATEWAY_STALE_SECONDS
        return self.deadline


def starting_line(sample, elapsed, columns=None):
    step = sample.get("starting_step") or sample.get("starting_note") or "加载网关"
    prefix, duration = "网关正在启动：", f"，已 {int(elapsed)} 秒"
    if columns is not None:
        # 留出末列，避免自动折行后向上擦除只能清掉半句。
        room = columns - 1 - display_width(duration)
        prefix = truncate_display(prefix, room)
        step = truncate_display(" ".join(str(step).splitlines()), room - display_width(prefix))
    return f"{prefix}{step}{duration}"


class StartupProgress:
    """在终端原行刷新，重定向时每个步骤只报一次，标准输出留给命令结果。"""

    def __init__(self):
        self.started = time.monotonic()
        self.shown = ""

    def show(self, sample):
        if not sample or (self.shown and not (sample.get("starting_step") or sample.get("starting_note"))):
            return
        tty = sys.stderr.isatty()
        line = starting_line(sample, time.monotonic() - self.started, shutil.get_terminal_size().columns if tty else None)
        key = line if tty else starting_line(sample, 0)
        if self.shown != key:
            print(("\033[1A\r\033[K" if tty and self.shown else "") + line, file=sys.stderr, flush=True)
            self.shown = key


# LLM: 一次就绪观测的结构化结果，是 CLI/TUI 唯一可以据此分支的事实；ready 只可能来自本模块判据。
# 类用途: 描述某个 PID 在当前代次下的存活、阶段、就绪与否以及代际记录来源，供启动等待分型。
@fast_frozen
@dataclass(frozen=True, slots=True)
class GatewayReadiness:
    state: str
    reason: str
    pid: int | None
    process_alive: bool
    ready: bool
    status: str
    source: str
    started_at: float
    observed_at: float
    load_errors: dict[str, dict] = field(default_factory=dict)
    ready_observation: dict[str, object] = field(default_factory=dict)
    cleanup_result: dict[str, object] = field(default_factory=dict)
    starting: dict = field(default_factory=dict)


# LLM: 有界等待的结构化结局；last 保留最后一次观测，timeout 时用 last.state 区分"仍在启动"与
#   "从未启动"，失败时用 reason 区分"进程消退"与"服务自身失败"。
# 类用途: 描述一次启动等待的结局、耗时、最后观察到的 PID 和最后一次真实观测。
@fast_frozen
@dataclass(frozen=True, slots=True)
class GatewayReadinessWait:
    state: str
    reason: str
    ready: bool
    pid: int | None
    elapsed_seconds: float
    polls: int
    observed_alive: bool
    last: GatewayReadiness


# LLM: 记录层事实是本模块内部唯一允许解读 state/heartbeat 的地方；ready 的唯一定义就是
#   status == "running"，其他函数只能读它，不能另写比较。
@fast_frozen
@dataclass(frozen=True, slots=True)
class _GatewayRecordFacts:
    status: str = ""
    source: str = ""
    started_at: float = 0.0
    ready: bool = False
    generation: object = None
    restart_request_id: str = ""
    cleanup_result: dict[str, object] = field(default_factory=dict)


# 日志采样最多 64 KiB：状态面板预览够用，避免整份日志进渲染。
_GATEWAY_LOG_SAMPLE_MAX_BYTES = 64 * 1024
# Gateway权威状态回执中单份日志尾部最多采样的字节数。
_GATEWAY_LOG_TAIL_MAX_BYTES = 32768
_EXCEPTION_SIGNATURE_RE = re.compile(
    r"^(?:[A-Za-z_][A-Za-z0-9_.]*\.)?([A-Za-z_][A-Za-z0-9_]*(?:Error|Exception|Interrupt)):\s*"
)


def snapshot_status_model_name(config, home, thread) -> str | None:
    """只读当前会话选档，空引用沿 owner 默认；仅读模型名称写入状态回执。"""
    from ..settings.model_profiles import ModelProfileError, selected_model_config_for_resources

    try:
        selected = selected_model_config_for_resources(
            config, home, profile_id=(thread.model_profile_id or None) if thread is not None else None,
        )
    except (ModelProfileError, OSError, TypeError, ValueError):
        return None
    return str(selected.model_name or "")


def read_startup_snapshot(path: Path, *, context: str) -> GatewayJsonReadReport:
    # 外层配置目录可经链接到达。从个人目录起及状态文件本身仍逐段拒绝链接。
    owner = owner_home_by_layout(path)
    outer = owner.parent if owner else path.parent
    trusted = step_real_path(outer)
    return read_json_snapshot(trusted / path.relative_to(outer), trusted_root=trusted, context=context)


def _status_record_reports(
    paths: GatewayPaths, *, context: str,
) -> tuple[GatewayJsonReadReport, GatewayJsonReadReport]:
    return (
        read_startup_snapshot(paths.state, context=f"{context}.state.read"),
        read_startup_snapshot(paths.heartbeat, context=f"{context}.heartbeat.read"),
    )


# LLM: 健康只读原PID/state/heartbeat/queue；默认日志摘要不变，显式tail才附有界脱敏文本，不能授ready/权限/终态。
# 函数用途: 从规范Gateway生成健康事实、默认安全摘要及可选双日志尾采样，不遍历全日志。
def gateway_runtime_snapshot(
    agent: SimpleAgent,
    paths: GatewayPaths,
    *,
    include_log_diagnostics: bool = False,
    include_log_tail: bool = False,
    log_tail_lines: int = 80,
    log_source: str = "gateway",
    log_scope: str = "current_lifecycle",
    log_query: str = "",
    include_queue_entries: bool = False,
    queue_limit: int = 20,
    queue_cursor: str = "",
    queue_scope: str = "owner",
    include_quarantined_wakes: bool = False,
    quarantined_limit: int = 20,
    quarantined_cursor: str = "",
    log_offset_bytes: int | None = None,
    log_since: float | None = None,
    log_until: float | None = None,
    log_cursor: str = "",
) -> dict[str, object]:
    if include_queue_entries and (queue_scope not in ("owner", "all_owners") or type(queue_limit) is not int or not 1 <= queue_limit <= 100):
        raise ValueError("queue_scope requires owner/all_owners; queue_limit requires integer 1..100")
    running = gateway_running_report(paths)
    state_report, heartbeat_report = _status_record_reports(paths, context="gateway.runtime_snapshot")
    state = state_report.payload
    heartbeat = heartbeat_report.payload
    heartbeat_at = _float_value(heartbeat.get("updated_at"))
    heartbeat_facts = GatewayHeartbeatFacts(
        heartbeat_at,
        max(0.0, time.time() - heartbeat_at) if heartbeat_at else 0.0,
    )
    status = _gateway_status(agent, running, state, heartbeat_facts)
    snapshot = _gateway_runtime_base_snapshot(
        agent,
        paths,
        running=running,
        state=state,
        heartbeat=heartbeat,
        heartbeat_facts=heartbeat_facts,
        status=status,
    )
    pid_record = read_pid_record_report(paths.pid)
    identity = snapshot.get("identity")
    if isinstance(identity, dict):
        identity["process_start_time"] = (
            (pid_record.payload or {}).get("start_time") if pid_record.payload else None
        )
    load_errors = {
        name: report
        for name, report in (
            ("pid", running.load_error or pid_record.load_error),
            ("state", state_report.load_error),
            ("heartbeat", heartbeat_report.load_error),
        )
        if report is not None
    }
    if load_errors:
        snapshot["load_errors"] = load_errors
    if include_log_diagnostics:
        snapshot["log_diagnostics"] = gateway_log_diagnostics(
            paths.log,
            start_offset_bytes=_int_value(state.get("log_start_offset_bytes")),
        )
    if include_queue_entries:
        snapshot["queue_entries"] = _queue_entries(agent, paths, queue_scope, queue_limit, queue_cursor)
    if include_quarantined_wakes:
        snapshot["quarantined_wake_entries"] = agent.conversation_store.wakes.attempts.quarantined_page(
            limit=quarantined_limit, cursor=quarantined_cursor)
    if log_offset_bytes is not None or log_since is not None or log_until is not None or log_cursor:
        snapshot["log_pages"] = gateway_log_page(paths, state, log_source=log_source, log_scope=log_scope,
            log_query=log_query, log_offset_bytes=log_offset_bytes, log_since=log_since,
            log_until=log_until, log_cursor=log_cursor, line_limit=log_tail_lines)
    elif include_log_tail:
        diagnostics = snapshot.setdefault("log_diagnostics", {})
        diagnostics["raw_log_included"] = True
        diagnostics["log_tail"] = _gateway_log_tails(paths, state, log_source=log_source,
            log_scope=log_scope, log_tail_lines=log_tail_lines, log_query=log_query)
    return snapshot



def _queue_entries(agent, paths, scope: str, limit: int, cursor: str) -> dict:
    """复用原审计授权；新页只读请求索引，不列举历史线程。"""
    from ..user_space.owner_admin_controls import (
        cross_owner_audit_allowed,
        read_owner_admin_controls,
    )
    from .request_audit_records import OutcomeQuery, request_queue_records

    home = agent.home_paths
    if not read_owner_admin_controls(home)["audit_allowed"] or (scope == "all_owners" and not cross_owner_audit_allowed(home)):
        return {"available": False, "error_code": "AUDIT_ACCESS_DENIED", "effect_outcome": "not_started",
                "next_action": "请在 admin_controls 核验 audit_allowed 与跨用户审计授权。"}
    allowed = None if scope == "all_owners" else frozenset({str(home.owner_id or "local/main")})
    try:
        return request_queue_records(paths, OutcomeQuery(allowed, {}, "", 0.0, limit, cursor=cursor))
    except (OSError, ValueError) as error:
        return {"available": False, "error_code": "QUEUE_PAGE_CURSOR_INVALID" if isinstance(error, ValueError) else "QUEUE_PAGE_UNAVAILABLE",
                "field": "queue_cursor" if isinstance(error, ValueError) else "queue_source",
                "cause": type(error).__name__, "coverage": "unavailable", "effect_outcome": "not_started",
                "next_action": "保持原范围并清空 queue_cursor 重新开始；若源仍不可读，请核验规范请求目录，不要据此结清或重放请求。"}

# LLM: Gateway服务多owner；只增加规范supervisor日志定位，不添读取或模型权威，caller模型仍由执行快照提供。
# 函数用途: 组装原健康事实及两个服务日志位置，不新增I/O或推断实际外部可达性。
def _gateway_runtime_base_snapshot(
    agent: SimpleAgent,
    paths: GatewayPaths,
    *,
    running: GatewayRunningReport,
    state: dict[str, object],
    heartbeat: dict[str, object],
    heartbeat_facts: GatewayHeartbeatFacts,
    status: str,
) -> dict[str, object]:
    config = getattr(agent, "config", None)
    bind_host = str(
        state.get("http_bind_host")
        or getattr(config, "gateway_bind_host", "127.0.0.1")
        or "127.0.0.1"
    ).strip()
    port = _int_value(state.get("http_port") or getattr(config, "gateway_port", 0))
    started_at = _float_value(state.get("started_at"))
    queue_counts = gateway_request_counts(paths, include_archives=False)
    return {
        "schema": "gateway_runtime_snapshot.v2",
        "identity": {
            "pid": running.pid,
            "process_start_time": None,
            "config_path": str(
                state.get("config_path") or getattr(config, "config_path", "") or ""
            ),
        },
        "status": status,
        "alive": running.alive,
        "uptime_seconds": round(max(0.0, time.time() - started_at), 3) if started_at else None,
        "heartbeat": {
            "updated_at": heartbeat_facts.updated_at or None,
            "age_seconds": round(heartbeat_facts.age_seconds, 3),
            "stale_after_seconds": GATEWAY_STALE_SECONDS,
        },
        "http": {
            "bind_host": bind_host,
            "port": port,
            "base_url": f"http://{bind_host}:{port}" if bind_host and port else "",
            "status_path": "/status",
            "metrics_path": "/metrics",
        },
        "queue": {
            **queue_counts,
            "oldest_pending_age_seconds": _float_value(
                (heartbeat.get("queue_ages") or {}).get("oldest_pending_age_seconds")
                if isinstance(heartbeat.get("queue_ages"), dict)
                else 0
            ),
            "oldest_processing_age_seconds": _float_value(
                (heartbeat.get("queue_ages") or {}).get("oldest_processing_age_seconds")
                if isinstance(heartbeat.get("queue_ages"), dict)
                else 0
            ),
            "inflight": (
                dict(heartbeat.get("inflight") or {})
                if isinstance(heartbeat.get("inflight"), dict)
                else {}
            ),
        },
        "runtime": {
            "gateway_workspace": str(paths.root),
            "log_path": str(paths.log),
            "supervisor_log_path": str(paths.root / "supervisor.log"),
        },
        "authority": {
            "process": "validated_gateway_pid_record",
            "health": "gateway_state_and_heartbeat",
            "endpoint": "gateway_process_state_with_config_fallback",
            "log_diagnostics": "observational_only",
        },
    }


def _gateway_log_sources(log_source: str, log_scope: str) -> tuple[str, ...]:
    if log_source not in ("gateway", "supervisor", "both") or log_scope not in ("current_lifecycle", "full_file"):
        raise ValueError("日志来源或范围无效")
    return ("gateway", "supervisor") if log_source == "both" else (log_source,)


# LLM: 仅原规范两日志名；来源共用32KiB采样/返文字节，行数每源1..200，查询只覆盖有界尾窗，不修改状态。
# 函数用途: 为显式请求生成gateway/supervisor脱敏日志尾，不把full_file误当整文件遍历。
def _gateway_log_tails(paths: GatewayPaths, state: dict, *, log_source: str, log_scope: str,
                       log_tail_lines: int, log_query: str) -> dict:
    sources = _gateway_log_sources(log_source, log_scope)
    limit = max(1, min(200, int(log_tail_lines)))
    byte_limit = _GATEWAY_LOG_TAIL_MAX_BYTES // len(sources)
    return {source: _service_log_tail(paths.log if source == "gateway" else paths.root / "supervisor.log",
        source, state, scope=log_scope, line_limit=limit, byte_limit=byte_limit, query=log_query) for source in sources}



def _log_cursor_encode(payload: dict) -> str:
    return base64.urlsafe_b64encode(hot_json.dumps(payload, compact=True).encode()).decode()


def gateway_log_page(paths: GatewayPaths, state: dict[str, object], *, log_source: str = "gateway",
                     log_scope: str = "current_lifecycle", log_query: str = "",
                     log_offset_bytes: int | None = None, log_since: float | None = None,
                     log_until: float | None = None, log_cursor: str = "", line_limit: int = 80,
                     byte_limit: int = _GATEWAY_LOG_TAIL_MAX_BYTES) -> dict[str, object]:
    """按真实字节推进有界页；游标仅携带已校验来源、代次、过滤器及固定窗口。"""
    sources = _gateway_log_sources(log_source, log_scope)
    budget = max(1, min(_GATEWAY_LOG_TAIL_MAX_BYTES, int(byte_limit)))
    if budget < len(sources):
        raise ValueError("log_byte_budget_requires_at_least_one_byte_per_source")
    binding = hashlib.sha256(hot_json.dumps([log_source, log_scope, log_query, log_since, log_until,
        state.get("started_at") if log_scope == "current_lifecycle" else None,
        state.get("log_start_offset_bytes") if log_scope == "current_lifecycle" else None]).encode()).hexdigest()
    previous = {}
    if log_cursor:
        try:
            if len(log_cursor) > 8192:
                raise ValueError("cursor_too_large")
            previous = json.loads(base64.urlsafe_b64decode(log_cursor.encode()))
            if not isinstance(previous, dict) or previous.get("binding") != binding or not isinstance(previous.get("sources"), dict):
                raise ValueError("cursor_filter_changed")
            if any(not isinstance(value, dict) for value in previous["sources"].values()):
                raise ValueError("cursor_source_requires_object")
        except (ValueError, TypeError, KeyError) as error:
            return {"status": "invalid_cursor", "error_code": "LOG_CURSOR_INVALID", "lines": [],
                    "next_action": "保留原过滤参数续页，或清空 log_cursor 开始新窗口。", "cause": type(error).__name__}
    pages, continuation = {}, {}
    for source in sources:
        path = paths.log if source == "gateway" else paths.root / "supervisor.log"
        page, next_state = _forward_log_source(path, source, state, scope=log_scope, query=log_query,
            offset=log_offset_bytes, since=log_since, until=log_until,
            previous=previous.get("sources", {}).get(source), line_limit=max(1, min(200, line_limit)),
            byte_limit=budget // len(sources))
        pages[source] = page
        continuation[source] = next_state
    pending = any(page.get("truncated") for page in pages.values())
    return {"sources": pages, "sampled_bytes": sum(page.get("sampled_bytes", 0) for page in pages.values()),
            "byte_limit": budget, "truncated": pending,
            "next_cursor": _log_cursor_encode({"binding": binding, "sources": continuation}) if pending else "",
            "coverage": "partial" if pending or any(page.get("coverage") != "complete" for page in pages.values()) else "complete"}


def _forward_log_source(path, source, state, *, scope, query, offset, since, until, previous, line_limit, byte_limit):
    result = {"lines": [], "sampled_bytes": 0, "next_offset_bytes": None, "truncated": False,
              "rotated": False, "coverage": "partial", "omitted_lines": 0, "ambiguous_lines": 0}
    start = 0
    if scope == "current_lifecycle" and source == "gateway":
        start = state.get("log_start_offset_bytes")
        if type(start) is not int or start < 0:
            return {**result, "status": "lifecycle_unconfirmed"}, {}
    if scope == "current_lifecycle" and source == "supervisor" and _float_value(state.get("started_at")) <= 0:
        return {**result, "status": "lifecycle_unconfirmed"}, {}
    try:
        with _open_service_log(path) as (descriptor, opened):
            generation = [opened.st_dev, opened.st_ino]
            if previous:
                if (previous.get("generation") != generation or type(previous.get("end")) is not int
                        or opened.st_size < previous["end"]):
                    return {**result, "status": "source_rotated", "rotated": True,
                            "error_code": "LOG_SOURCE_CHANGED", "next_action": "清空游标重新选择窗口；旧偏移未应用到新日志。"}, {}
                end, position = previous["end"], previous.get("offset")
                if type(position) is not int or not start <= position <= end <= opened.st_size:
                    raise ValueError("invalid_log_cursor_range")
                if any(type(previous.get(key, 0)) is not int or previous.get(key, 0) < 0 for key in ("omitted", "ambiguous")):
                    raise ValueError("invalid_log_cursor_coverage")
                dropping = previous.get("dropping") is True
                pem = previous.get("pem") is True
                anchor = previous.get("anchor")
                if (not isinstance(anchor, dict) or type(anchor.get("offset")) is not int
                        or type(anchor.get("length")) is not int or not 0 <= anchor["length"] <= min(32, byte_limit // 8)
                        or not 0 <= anchor["offset"] <= end - anchor["length"]):
                    raise ValueError("invalid_log_cursor_anchor")
                os.lseek(descriptor, anchor["offset"], os.SEEK_SET)
                checked = os.read(descriptor, anchor["length"])
                result["sampled_bytes"] += len(checked)
                if hashlib.sha256(checked).hexdigest() != anchor.get("sha256"):
                    return {**result, "status": "source_rotated", "rotated": True,
                            "error_code": "LOG_SOURCE_CHANGED", "next_action": "清空游标重新选择窗口；原内容锚点已改变。"}, {}
            else:
                end, position = opened.st_size, max(start, offset if offset is not None else start)
                if position > end:
                    return {**result, "status": "offset_outside_source", "rotated": True}, {}
                dropping, pem = False, False
                if position > start and byte_limit > 1:
                    os.lseek(descriptor, position - 1, os.SEEK_SET)
                    dropping = os.read(descriptor, 1) != b"\n"
                    result["sampled_bytes"] = 1
            os.lseek(descriptor, position, os.SEEK_SET)
            raw = os.read(descriptor, max(0, min(byte_limit - result["sampled_bytes"], end - position)))
            if not previous:
                sample = raw[:min(32, byte_limit // 8)]
                anchor = {"offset": position, "length": len(sample), "sha256": hashlib.sha256(sample).hexdigest()}
            _require_same_log_file(opened, os.fstat(descriptor), path.lstat())
            if os.fstat(descriptor).st_size < end:
                raise OSError("service_log_truncated_during_read")
        result["sampled_bytes"] += len(raw)
        consumed, used = 0, 0
        for chunk in raw.splitlines(keepends=True):
            complete = chunk.endswith(b"\n") or position + consumed + len(chunk) == end
            text = chunk.decode("utf-8", "replace")
            began, ended = "-----BEGIN " in text and "PRIVATE KEY-----" in text, "-----END " in text and "PRIVATE KEY-----" in text
            if not complete:
                if consumed:
                    break
                # 超长/截断行整段丢弃并续记丢弃态，绝不回传无标签后半段。
                consumed += len(chunk)
                dropping = True
                pem = (pem or began or text.lstrip().startswith("-----")) and not ended
                result["omitted_lines"] += 1
                break
            if dropping:
                dropping = False
                consumed += len(chunk)
                pem = (pem or began) and not ended
                result["omitted_lines"] += 1
                continue
            scrubbed = ["<redacted-private-key>"] if pem or began or ended else _scrub_log_tail(chunk)
            line = "\n".join(scrubbed)
            timestamp = _log_line_timestamp(line)
            lower = max(since or 0, _float_value(state.get("started_at")) if source == "supervisor" and scope == "current_lifecycle" else 0)
            uncertain = (lower > 0 or until is not None) and timestamp is None
            match = not uncertain and (not lower or timestamp is not None and timestamp >= lower) and (until is None or timestamp is not None and timestamp <= until)
            match = match and (not query or query.casefold() in line.casefold())
            size = len(line.encode()) + bool(result["lines"])
            if match and size > byte_limit:
                consumed += len(chunk)
                result["omitted_lines"] += 1
                pem = (pem or began) and not ended
                continue
            if match and (len(result["lines"]) >= line_limit or used + size > byte_limit):
                break
            consumed += len(chunk)
            pem = (pem or began) and not ended
            if uncertain:
                result["ambiguous_lines"] += 1
            if match:
                result["lines"].append(line)
                used += size
        next_offset = position + consumed
        omitted = (previous.get("omitted", 0) if previous else 0) + result["omitted_lines"]
        ambiguous = (previous.get("ambiguous", 0) if previous else 0) + result["ambiguous_lines"]
        next_state = {"generation": generation, "end": end, "offset": next_offset, "dropping": dropping,
                      "pem": pem, "anchor": anchor, "omitted": omitted, "ambiguous": ambiguous}
        result.update(status="ok", source_generation=generation, source_segment="active",
                      evidence_scope="bounded_retained_window_not_full_file_search", window_end_offset_bytes=end,
                      sample_start_offset_bytes=position, next_offset_bytes=next_offset,
                      truncated=next_offset < end,
                      coverage="complete" if next_offset == end and not ambiguous and not omitted else "partial",
                      omitted_lines_in_window=omitted, ambiguous_lines_in_window=ambiguous,
                      timestamp_coverage="partial" if ambiguous else "observed_lines_only")
        return result, next_state
    except (OSError, ValueError, TypeError) as error:
        return {**result, "status": "unavailable", "load_error": runtime_error_report(error, context="gateway.log_page.read")}, {}


def _log_line_timestamp(line: str) -> float | None:
    match = re.match(r"^\[?(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)", line)
    if match:
        try:
            return datetime.fromisoformat(match[1].replace("Z", "+00:00")).timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    return None

@contextmanager
def _open_service_log(path: Path) -> Iterator[tuple[int, os.stat_result]]:
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise OSError("service_log_not_single_regular_file")
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        opened = os.fstat(descriptor)
        _require_same_log_file(before, opened, path.lstat())
        yield descriptor, opened
    finally:
        os.close(descriptor)


# LLM: 原FD前后核单链接regular叶；截窗时从同一预算预留1字节确认行界，不额外超读，也不以叶检查冒充祖先全链保护。
# 函数用途: 有界读原日志，保留已确认完整的首行，丢弃失去凭据标签的首段；不创建或替换文件。
def _read_log_tail_sample(path: Path, offset: int, limit: int) -> tuple[bytes, dict]:
    with _open_service_log(path) as (descriptor, opened):
        size = opened.st_size
        lifecycle_start = offset if offset <= size else 0
        probe_bytes = int(size - lifecycle_start > limit)
        sample_start = max(lifecycle_start, size - limit + probe_bytes)
        read_start = sample_start - probe_bytes
        os.lseek(descriptor, read_start, os.SEEK_SET)
        raw = os.read(descriptor, min(limit, max(0, size - read_start)))
        _require_same_log_file(opened, os.fstat(descriptor), path.lstat())
    metadata = {"current_size_bytes": size, "lifecycle_start_offset_bytes": lifecycle_start,
        "sample_start_offset_bytes": sample_start, "sampled_bytes": len(raw), "boundary_probe_bytes": probe_bytes,
        "sample_truncated": sample_start > lifecycle_start, "rotation_detected": offset > size}
    if probe_bytes:
        boundary, raw = raw[:1], raw[1:]
        if boundary != b"\n":
            newline = raw.find(b"\n")
            raw = raw[newline + 1:] if newline >= 0 else b""
    return raw, metadata


# LLM: 只核设备/inode及类型/链接数，正常追加允许；读内容前后均复核，任何替换不输出已读文本。
# 函数用途: 拒绝将符号链接、硬链接或并发换叶冒充原日志。
def _require_same_log_file(original, opened, current) -> None:
    for info in (original, opened, current):
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or (info.st_dev, info.st_ino) != (original.st_dev, original.st_ino)):
            raise OSError("service_log_identity_changed")


# LLM: 共用原脱敏器；截窗PEM和无标签长Base64整行均保守遮蔽，可能同时隐藏opaque ID/hash；查询只看脱敏结果。
# 函数用途: 隐藏明确凭据及失去PEM边界的高熵正文，不把采样中部的私钥行当普通日志返出。
def _scrub_log_tail(raw: bytes) -> list[str]:
    text = redact_sensitive_text(raw.decode("utf-8", "replace"))
    text = re.sub(r"\A.*?-----END [A-Z0-9 ]*PRIVATE KEY-----", "<redacted-private-key>", text, flags=re.DOTALL)
    text = re.sub(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*\Z", "<redacted-private-key>", text, flags=re.DOTALL)
    text = re.sub(r"^[ \t]*[A-Za-z0-9+/]{32,}={0,2}[ \t\r]*$", "<redacted-opaque-line>", text, flags=re.MULTILINE)
    return [redact_sensitive_text(line) for line in text.splitlines()]


# LLM: 只按原本地秒级时间观察；启动当秒先后不可证，保守排除并计歧义，调用方须标部分，不以取整混入上一代。
# 函数用途: 保留确认属于本代的监护事件及续行，同时暴露时间精度造成的缺口。
def _supervisor_lifecycle_lines(lines: list[str], started_at: float) -> tuple[list[str], int]:
    result, current, ambiguous = [], False, False
    ambiguous_lines = 0
    for line in lines:
        match = re.match(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]", line)
        if match:
            try:
                stamp = datetime.fromisoformat(match[1]).timestamp()
                current = stamp >= started_at
                ambiguous = 0 < started_at - stamp < 1
            except (ValueError, OverflowError, OSError):
                current, ambiguous = False, False
        if current:
            result.append(line)
        elif ambiguous:
            ambiguous_lines += 1
    return result, ambiguous_lines


# LLM: 以完整已脱敏行取尾，不能靠截掉凭据标签满足字节预算；统计仅限采样窗，不声称全文件匹配数。
# 函数用途: 在关键词过滤之后同时收紧行数和UTF-8返文字节。
def _bounded_log_lines(lines: list[str], query: str, line_limit: int, byte_limit: int) -> tuple[list[str], int]:
    needle = query.casefold()
    matched = [line for line in lines if not needle or needle in line.casefold()]
    selected, used = [], 0
    for line in reversed(matched):
        size = len(line.encode("utf-8")) + bool(selected)
        if size + used <= byte_limit:
            selected.append(line)
            used += size
        if len(selected) >= line_limit:
            break
    return list(reversed(selected)), len(matched)


# LLM: 缺本代锚点或秒级边界歧义须明确报告；错误分源呈现，不降级跟随链接、扫历史或回显查询凭据。
# 函数用途: 组装单份日志的有界脱敏观察及明确不可读/代次未知信息。
def _service_log_tail(path: Path, source: str, state: dict, *, scope: str, line_limit: int,
                      byte_limit: int, query: str) -> dict:
    result = {"path": str(path), "scope": scope, "lines": [], "line_limit": line_limit,
              "byte_limit": byte_limit, "query_applied": bool(query),
              "evidence_scope": "bounded_file_tail_not_full_file_search"}
    offset, started_at = 0, _float_value(state.get("started_at"))
    if scope == "current_lifecycle":
        offset = state.get("log_start_offset_bytes", 0) if source == "gateway" else 0
        if ((source == "gateway" and ("log_start_offset_bytes" not in state or type(offset) is not int or offset < 0))
                or (source == "supervisor" and (not math.isfinite(started_at) or started_at <= 0))):
            return {**result, "status": "lifecycle_unconfirmed"}
    try:
        raw, metadata = _read_log_tail_sample(path, offset, byte_limit)
    except OSError as error:
        return {**result, "status": "unavailable", "load_error": runtime_error_report(
            error, context="gateway.runtime_snapshot.log_tail.read")}
    lines, status = _scrub_log_tail(raw), "ok"
    if source == "supervisor" and scope == "current_lifecycle":
        lines, ambiguous = _supervisor_lifecycle_lines(lines, started_at)
        result.update({"lifecycle_timestamp_precision": "seconds", "lifecycle_boundary_ambiguous_lines": ambiguous})
        if ambiguous:
            status = "lifecycle_boundary_ambiguous"
    selected, matched = _bounded_log_lines(lines, query, line_limit, byte_limit)
    return {**result, **metadata, "status": status, "lines": selected,
            "matched_lines_in_sample": matched, "lines_omitted_in_sample": matched - len(selected)}


# LLM: 原生命周期与64KiB尾读不扩大；native仅展示严格schema六项有限字段，最多末8条，不返回raw/ID/owner或授予跨owner权限。
# 函数用途: 统计本代日志噪声并公开原native安全机器诊断，不从日志改变健康、执行或权限事实。
def gateway_log_diagnostics(
    path: Path,
    *,
    start_offset_bytes: int = 0,
    sample_max_bytes: int = _GATEWAY_LOG_SAMPLE_MAX_BYTES,
) -> dict[str, object]:
    offset = max(0, int(start_offset_bytes or 0))
    limit = max(1, int(sample_max_bytes or _GATEWAY_LOG_SAMPLE_MAX_BYTES))
    try:
        size = max(0, int(path.stat().st_size))
        rotated = offset > size
        lifecycle_start = 0 if rotated else offset
        sample_start = max(lifecycle_start, size - limit)
        with path.open("rb") as stream:
            stream.seek(sample_start)
            raw = stream.read(limit)
    except OSError as exc:
        return {
            "status": "unavailable",
            "path": str(path),
            "load_error": runtime_error_report(
                exc,
                context="gateway.runtime_snapshot.log.read",
            ),
        }
    if sample_start > lifecycle_start:
        newline = raw.find(b"\n")
        raw = raw[newline + 1 :] if newline >= 0 else b""
    lines = [
        line.strip()
        for line in raw.decode("utf-8", "replace").splitlines()
        if line.strip()
    ]
    exception_counts: dict[str, int] = {}
    traceback_count = 0
    loop_error_count = 0
    for line in lines:
        if line.startswith("Traceback (most recent call last)"):
            traceback_count += 1
        match = _EXCEPTION_SIGNATURE_RE.match(line)
        if match:
            key = match.group(1)
            exception_counts[key] = exception_counts.get(key, 0) + 1
        if line.startswith("[gateway-loop-error]"):
            loop_error_count += 1
    signature_total = sum(exception_counts.values()) + loop_error_count
    lifecycle_bytes = max(0, size - lifecycle_start)
    if signature_total or traceback_count:
        status = "noise_observed"
    elif lifecycle_bytes == 0:
        status = "no_new_log_bytes"
    else:
        status = "quiet"
    return {
        "status": status,
        "evidence_scope": "current_lifecycle_bounded_file_tail",
        "path": str(path),
        "lifecycle_start_offset_bytes": lifecycle_start,
        "current_size_bytes": size,
        "current_lifecycle_bytes": lifecycle_bytes,
        "sampled_bytes": len(raw),
        "sample_truncated": sample_start > lifecycle_start,
        "rotation_detected": rotated,
        "nonempty_line_count": len(lines),
        "traceback_count": traceback_count,
        "gateway_loop_error_count": loop_error_count,
        "exception_counts": dict(sorted(exception_counts.items())),
        "raw_log_included": False,
    }


def _pid_generation_anchor(record: dict) -> float:
    """只有无出生身份及数值锚点的旧 PID 写入时间才参与兼容判断。"""
    for key in ("started_at", "spawned_at"):
        value = _numeric_generation_time(record.get(key))
        if value > 0:
            return value
    if "process_identity" in record or record.get("host_id"):
        return 0.0
    return _iso_timestamp(record.get("updated_at"))


def _numeric_generation_time(value: object) -> float:
    if type(value) not in (int, float):
        return 0.0
    try:
        epoch = float(value)
    except OverflowError:
        return 0.0
    return epoch if math.isfinite(epoch) and epoch > 0 else 0.0


# LLM: ISO 字段可能来自旧版本或本机时钟；解析失败返回 0.0 而不是抛异常，无时区信息按 UTC 解释，
#   保证跨平台、跨时区结果稳定且可测试。
# 函数用途: 把 PID 记录里的 ISO 时间字段转成 epoch 秒，解析不了返回 0.0。
def _iso_timestamp(value: object) -> float:
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


# LLM: 判定只读结构化时间字段；缺字段的旧格式按"无法证明是旧代"处理（保持向后兼容，不用自然语言或
# 文件 mtime 猜）。容差覆盖父子进程写盘时差，避免把刚发布的这一代误判成陈旧。
# 函数用途: 判断一条 running 记录是否由本次启动之后的那一代进程写出。
def _record_is_current_generation(payload: dict, not_before: float, *, tolerance: float = 2.0) -> bool:
    started_at = payload.get("started_at")
    try:
        started = float(started_at or 0.0)
    except (TypeError, ValueError, OverflowError):
        return True
    if started <= 0.0:
        return True
    return started >= not_before - max(0.0, tolerance)


# LLM: 只读 state/heartbeat 的结构化字段（pid/status/started_at）：先按 pid + 代际字段过滤掉别人的记录，
#   再按 _record_precedence 的显式优先级选出本代权威状态。ready 的唯一定义仍是"权威记录 status=running"。
#   heartbeat 的 started_at 由写入方补齐（gateway_loops 的 _write_gateway_heartbeat），这样 heartbeat
#   分支也能做代际校验；旧格式（无 started_at）按"无法证明陈旧"接受，保持向后兼容。
#   本函数不写文件、不改发布顺序。
# 函数用途: 汇总某个 PID 在当前代次下的 Gateway 状态记录事实，供就绪判据与启动诊断复用。
def _gateway_record_facts(
    records: tuple[tuple[str, dict], ...], pid: int, not_before: float, *,
    observed_identity: dict | None = None, recorded_started_at: float = 0.0,
    recorded_unobserved_identity: dict | None = None,
    expected_generation: object = None, restart_request_id: str | None = None,
) -> _GatewayRecordFacts:
    facts = _GatewayRecordFacts()
    for source, payload in records:
        if pid <= 0 or type(payload.get("pid")) is not int or payload["pid"] != pid:
            continue
        identity = complete_process_identity(payload.get("process_identity"))
        if identity is not None:
            if identity != observed_identity:
                continue
        elif "process_identity" in payload and (
            recorded_unobserved_identity is None
            or payload["process_identity"] != recorded_unobserved_identity
            or type(payload["process_identity"]["pid"]) is not int
            or _numeric_generation_time(payload.get("started_at")) != recorded_started_at
        ):
            continue
        elif recorded_started_at > 0:
            if _numeric_generation_time(payload.get("started_at")) != recorded_started_at:
                continue
        elif not_before > 0 and not _record_is_current_generation(payload, not_before):
            continue
        # 严格接班不兼容猜代次：沿原 process_identity / c_run_id / started_at 比对，缺引用也拒绝。
        generation = payload.get("process_identity", payload.get("c_run_id", payload.get("started_at")))
        if expected_generation is not None and generation != expected_generation:
            continue
        if restart_request_id is not None and payload.get("restart_request_id") != restart_request_id:
            continue
        status = str(payload.get("status") or "")
        if facts.source and not _record_replaces(source, status, facts.source, facts.status):
            continue
        facts = _GatewayRecordFacts(
            status=status,
            source=source,
            started_at=_numeric_generation_time(payload.get("started_at")),
            ready=status == _GATEWAY_RUNNING_STATUS,
            generation=generation,
            restart_request_id=str(payload.get("restart_request_id") or ""),
            cleanup_result=dict(payload["cleanup_result"]) if isinstance(payload.get("cleanup_result"), dict) else {},
        )
    return facts


# LLM: state/heartbeat 交叉时的代际优先级，显式写在这里，不依赖读取顺序、不依赖状态枚举的巧合：
#   3 = state 已越过 starting 占位阶段：生命周期所有者（setup → 发布 → 终止/失败）的结论是权威，
#       后台 heartbeat 的周期 running 不允许把它改写成 ready。GW-01 残留就出在这里：state 已写
#       failed（gateway_process.py:762/771）而 heartbeat 还留着最后一次 running（gateway_loops.py:1567，
#       心跳线程要到 _cmd_gateway_run_cleanup 才停），旧判据用 running 覆盖 failed → 误 ready。
#   2 = 任一来源的 running：发布顺序是 HTTP bind → heartbeat running → state running
#       （gateway_process.py:405-409），所以 state 还停在 starting 时 heartbeat 的 running 必须能胜出。
#   1 = 其余（state 的 starting 占位、空/未知状态、heartbeat 的失败或未知）：只作诊断事实。
# 函数用途: 返回一条记录在代际优先级中的档位，数字越大越能代表本代状态。
def _record_precedence(source: str, status: str) -> int:
    if source == _GATEWAY_SOURCE_STATE and status and status != _GATEWAY_STARTING_STATUS:
        return 3
    if status == _GATEWAY_RUNNING_STATUS:
        return 2
    return 1


# LLM: 同级时生命周期所有者（state）优先；同源不会同时有两条记录。只比较两条已经过 pid+代际过滤的记录，
#   不看文件名、不看文件 mtime、不看读取顺序。
# 函数用途: 判断候选记录是否应当替换当前记录。
def _record_replaces(
    candidate_source: str,
    candidate_status: str,
    current_source: str,
    current_status: str,
) -> bool:
    candidate_rank = _record_precedence(candidate_source, candidate_status)
    current_rank = _record_precedence(current_source, current_status)
    if candidate_rank != current_rank:
        return candidate_rank > current_rank
    return current_source != _GATEWAY_SOURCE_STATE and candidate_source == _GATEWAY_SOURCE_STATE


# LLM: 兼容投影：只回答"本代是否已发布 running 记录"，进程存活由调用方（spawn 方 poll()）提供，
#   因此这里不做存活探测。gateway_process 从本模块导入同名函数，禁止再写第二套代际判定。
# 函数用途: 判断某个 PID 的记录层是否已就绪（cmd_gateway_start 的历史入口）。
def _gateway_ready_for_pid(paths: GatewayPaths, pid: int, *, not_before: float = 0.0) -> bool:
    record = read_pid_record_report(paths.pid).payload or {}
    _, _, identity = _resolve_readiness_process(record, int(pid), True)
    state_report, heartbeat_report = _status_record_reports(paths, context="gateway.readiness")
    records = ((_GATEWAY_SOURCE_STATE, state_report.payload), (_GATEWAY_SOURCE_HEARTBEAT, heartbeat_report.payload))
    return _gateway_record_facts(records, int(pid), float(not_before or 0.0), observed_identity=identity).ready


# LLM: process_alive 是调用方提供的存活事实（spawn 方用 Popen.poll()，比 is_pid_alive 更早看到僵尸
#   子进程）；不传时才回落到 PID 记录 + start_time 校验，绝不把"看不见"当成"已死"。
# 函数用途: 解析本次判据要观察的 PID 与进程存活事实。
def _resolve_readiness_process(
    record: dict, pid: int | None, process_alive: bool | None,
) -> tuple[int | None, bool, dict | None]:
    if pid is None and process_alive is None:
        report = check_running_pid_record(record)
        return report.pid, report.pid is not None, report.process_identity
    target = int(pid) if pid else None
    alive = bool(target and (process_alive if process_alive is not None else is_pid_alive(target)))
    recorded_start = record.get("start_time") if record.get("pid") == target else None
    identity = complete_process_identity({
        "host_id": process_host_id(), "pid": target,
        "start_time": _process_start_observation(target, recorded_start),
    }) if alive else None
    return target, alive, identity


# LLM: 只做状态归类，不改写记录事实；failed/interrupted/http_server_error 记录在进程还活着时也按
#   failed 暴露，避免把服务自身失败当成"仍在启动"骗用户继续等。
# 函数用途: 把进程存活事实与记录事实归成四态之一及对应结构化 reason。
def _readiness_state(alive: bool, facts: _GatewayRecordFacts) -> tuple[str, str]:
    if alive and facts.ready:
        return GATEWAY_READINESS_READY, REASON_GATEWAY_READY
    if facts.status in _GATEWAY_FAILED_STATUSES:
        return GATEWAY_READINESS_FAILED, REASON_GATEWAY_START_FAILED
    if alive:
        return GATEWAY_READINESS_STARTING, REASON_GATEWAY_STARTING
    return GATEWAY_READINESS_STOPPED, REASON_GATEWAY_NOT_READY


# LLM: 这是 alive / starting / ready / failed 的唯一权威判据。ready 的唯一定义在
#   _gateway_record_facts（本代记录 status=running）；本函数只负责把它与进程存活事实拼成结构化
#   四态。调用方不得再自行比较 PID 存活或解读 state 文件。
# 函数用途: 观测一次 Gateway 状态：进程是否存活、是否仍在启动、是否已就绪、是否已明确失败。
def gateway_readiness(
    paths: GatewayPaths,
    *,
    pid: int | None = None,
    not_before: float = 0.0,
    process_alive: bool | None = None,
    expected_generation: object = None,
    restart_request_id: str | None = None,
) -> GatewayReadiness:
    record = read_pid_record_report(paths.pid).payload or {}
    resolved_pid, alive, identity = _resolve_readiness_process(record, pid, process_alive)
    state_report, heartbeat_report = _status_record_reports(paths, context="gateway.readiness")
    load_errors = {source: report.load_error for source, report in (
        (_GATEWAY_SOURCE_STATE, state_report), (_GATEWAY_SOURCE_HEARTBEAT, heartbeat_report),
    ) if report.load_error is not None}
    return _evaluate_gateway_snapshots(
        record, state_report.payload, heartbeat_report.payload, resolved_pid, alive, identity,
        not_before=not_before, expected_generation=expected_generation, restart_request_id=restart_request_id,
        load_errors=load_errors,
    )


def gateway_snapshot_readiness(
    pid_record: dict, state: dict, heartbeat: dict, *, pid_observation: RunningPidReport,
) -> GatewayReadiness:
    """用已经读取的文件与已核验的 PID 观察得出相同的就绪判断。"""
    return _evaluate_gateway_snapshots(
        pid_record, state, heartbeat, pid_observation.pid, pid_observation.pid is not None,
        pid_observation.process_identity,
    )


def _evaluate_gateway_snapshots(
    record: dict, state_payload: dict, heartbeat_payload: dict,
    resolved_pid: int | None, alive: bool, identity: dict | None, *,
    not_before: float = 0.0, expected_generation: object = None, restart_request_id: str | None = None,
    load_errors: dict | None = None,
) -> GatewayReadiness:
    anchor = float(not_before or 0.0)
    recorded_started_at = 0.0
    recorded_unobserved_identity = None
    if resolved_pid and _int_value(record.get("pid")) == resolved_pid:
        recorded_identity = complete_process_identity(record)
        if not alive and identity is None:
            identity = recorded_identity
        if recorded_identity is None or recorded_identity == identity:
            anchor = max(anchor, _pid_generation_anchor(record))
            recorded_started_at = _numeric_generation_time(record.get("started_at"))
            if (identity is None and recorded_started_at > 0 and isinstance(record.get("host_id"), str) and record["host_id"]
                    and type(record.get("pid")) is int and record.get("start_time") is None):
                # 保留系统不提供出生标识时的旧支路。现代记录必须精确复用 PID 文件的数值锚点。
                recorded_unobserved_identity = {
                    "host_id": record["host_id"], "pid": resolved_pid, "start_time": None,
                }
    records = ((_GATEWAY_SOURCE_STATE, state_payload), (_GATEWAY_SOURCE_HEARTBEAT, heartbeat_payload))
    facts = _gateway_record_facts(records, resolved_pid or 0, anchor, observed_identity=identity,
        recorded_started_at=recorded_started_at, recorded_unobserved_identity=recorded_unobserved_identity,
        expected_generation=expected_generation, restart_request_id=restart_request_id)
    state, reason = _readiness_state(alive, facts)
    return GatewayReadiness(
        state=state,
        reason=reason,
        pid=resolved_pid,
        process_alive=alive,
        ready=state == GATEWAY_READINESS_READY,
        status=facts.status,
        source=facts.source,
        started_at=facts.started_at,
        observed_at=time.time(),
        load_errors=load_errors or {},
        ready_observation={"state": state, "reason": reason, "pid": resolved_pid,
            "generation": facts.generation, "restart_request_id": facts.restart_request_id,
            "source": facts.source, "started_at": facts.started_at},
        cleanup_result=dict(facts.cleanup_result),
        starting=starting_sample(record, state_payload, heartbeat_payload, identity or recorded_unobserved_identity)
        if state == GATEWAY_READINESS_STARTING else {},
    )


# LLM: spawn 方传入 process 时，子进程存活事实来自 poll()；没有 process 时只有"曾经观察到存活、
#   之后又消失"才算进程消退，避免把"还没起来"误判成"起来了又死"。
# 函数用途: 判断本次观测是否已经可以定性为进程消失的真失败。
def _process_gone(process: object | None, last: GatewayReadiness, observed_alive: bool) -> bool:
    if process is not None:
        return not last.process_alive
    return observed_alive and not last.process_alive


# LLM: 存活探测只在 spawn 方提供 process 时存在；形状不合法（测试替身/旧调用）时返回 None，
#   让判据回落到 PID 记录，而不是猜一个存活结论。
# 函数用途: 读取调用方子进程对象当前的存活事实，无法判断时返回 None。
def _process_alive_probe(process: object | None) -> bool | None:
    poll = getattr(process, "poll", None)
    if process is None or not callable(poll):
        return None
    return poll() is None


# LLM: 有界等待必须复用同一个判据；结局用结构化 state+reason 分型（timeout 可能是"仍在启动"也可能是
#   "从未启动"，failed 区分"进程消退"与"服务自身失败"），调用方不得靠文案判断。预算用单调时钟，
#   超时后不再做无界重试。
# 函数用途: 在给定预算内轮询统一就绪判据，返回带分型的等待结局与最后一次观测。
def wait_for_gateway_readiness(
    paths: GatewayPaths,
    timeout: float = 3.0,
    *,
    process: object | None = None,
    not_before: float = 0.0,
    on_observation: Callable[[GatewayReadiness], None] | None = None,
    poll_interval: float = _GATEWAY_READY_POLL_SECONDS,
    follow_startup: bool = False,
) -> GatewayReadinessWait:
    started = time.monotonic()
    deadline = started + max(0.0, timeout)
    interval = max(0.01, float(poll_interval or _GATEWAY_READY_POLL_SECONDS))
    watch_pid = _int_value(getattr(process, "pid", 0)) if process is not None else 0
    observed_pid: int | None = None
    observed_alive = False
    watch = StartupWatch()
    polls = 0

    # LLM: 每次观测都必须重新读取 spawn 方的存活事实（poll 会随子进程状态变化），否则首次观测会
    #   回落到本进程的 PID 记录并把已退出的子进程误判成就绪。
    # 函数用途: 用同一判据和当前存活事实观测一次 Gateway 状态。
    def _observe() -> GatewayReadiness:
        return gateway_readiness(
            paths,
            pid=watch_pid or None,
            not_before=not_before,
            process_alive=_process_alive_probe(process),
        )

    last = _observe()

    # LLM: 结局只在循环内构造，闭包读取当前观测值，避免把中间态复制成第二份事实源。
    # 函数用途: 汇总当前观测为结构化等待结局。
    def _outcome(state: str, reason: str) -> GatewayReadinessWait:
        return GatewayReadinessWait(
            state=state,
            reason=reason,
            ready=state == GATEWAY_WAIT_READY,
            pid=observed_pid,
            elapsed_seconds=round(time.monotonic() - started, 3),
            polls=polls,
            observed_alive=observed_alive,
            last=last,
        )

    while True:
        polls += 1
        observed_alive = observed_alive or last.process_alive
        observed_pid = last.pid or observed_pid
        if on_observation is not None:
            on_observation(last)
        if last.ready:
            return _outcome(GATEWAY_WAIT_READY, last.reason)
        if _process_gone(process, last, observed_alive):
            return _outcome(GATEWAY_WAIT_FAILED, REASON_GATEWAY_PROCESS_EXITED)
        if last.state == GATEWAY_READINESS_FAILED:
            return _outcome(GATEWAY_WAIT_FAILED, last.reason)
        now = time.monotonic()
        if follow_startup and last.starting:
            deadline = watch.observe(last.starting, now)
        remaining = deadline - now
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))
        last = _observe()
    reason = (
        REASON_GATEWAY_START_TIMEOUT
        if last.state == GATEWAY_READINESS_STARTING
        else REASON_GATEWAY_NOT_READY
    )
    return _outcome(GATEWAY_WAIT_TIMEOUT, reason)


# LLM: 兼容投影：(pid, alive)。alive 现在来自统一判据里的进程存活事实（含 PID 记录 start_time
#   校验），本函数不再自己算 bool(pid)；需要"已就绪"的调用方必须用 gateway_readiness。
# 函数用途: 返回当前 Gateway 进程 PID 与存活状态，供 status/supervisor 等诊断展示复用。
def gateway_running(paths: GatewayPaths) -> tuple[int, bool]:
    readiness = gateway_readiness(paths)
    return readiness.pid, readiness.process_alive


# LLM: 这是 CLI 普通聊天、gateway ask、TUI preflight 共用的有界等待；布尔值语义已从"PID 活"改为
#   "已就绪"，因为旧语义会在 HTTP 未 bind 时放行请求。就绪判定仍只有一处实现。
# 函数用途: 在给定秒数内等待 Gateway 真正就绪，返回最后观察到的 PID 和是否已就绪。
def wait_for_gateway_running(paths: GatewayPaths, timeout: float = 3.0) -> tuple[int, bool]:
    progress = StartupProgress()
    outcome = wait_for_gateway_readiness(paths, timeout, follow_startup=True,
                                         on_observation=lambda view: progress.show(view.starting))
    if outcome.ready:
        return outcome.pid, True
    return outcome.pid or 0, False


# LLM: PID 记录的存活投影给展示层用（含 load_error），不参与 ready 判定；ready 只走 gateway_readiness。
# 函数用途: 返回 PID 记录解析出的运行报告，供状态渲染显示诊断信息。
def gateway_running_report(paths: GatewayPaths) -> GatewayRunningReport:
    pid_report = get_running_pid_report(paths.pid)
    return GatewayRunningReport(pid_report.pid, bool(pid_report.pid), pid_report.load_error)


def render_gateway_status(agent: SimpleAgent, paths: GatewayPaths) -> list[str]:
    running_report = gateway_running_report(paths)
    state_report, heartbeat_report = _status_record_reports(paths, context="gateway.status")
    heartbeat = heartbeat_report.payload
    heartbeat_at = float(heartbeat.get("updated_at", 0) or 0)
    heartbeat_facts = GatewayHeartbeatFacts(heartbeat_at, time.time() - heartbeat_at if heartbeat_at else 0)
    status = _gateway_status(agent, running_report, state_report.payload, heartbeat_facts)
    lines = _base_status_lines(
        GatewayStatusRenderContext(
            paths,
            running_report,
            status,
            heartbeat_facts.updated_at,
            heartbeat_facts.age_seconds,
        )
    )
    _append_status_load_errors(lines, running_report, state_report.load_error, heartbeat_report.load_error)
    _append_unidentified_stale_attempts(lines, state_report.payload)
    return lines


def render_drain_progress(phase: str | None = None) -> str:
    """按本代排空阶段展示恢复范围，不公开其他会话的身份或执行引用。"""
    if phase is None:
        from .restart_service import restart_phase

        phase = restart_phase()["phase"]
    stage = {"turn_wait": "正在等待当前回合和后台任务收尾", "tool_drain": "正在等待工具写入完成",
             "exiting": "正在核对后台任务和写入结果"}.get(phase)
    if not stage:
        return ""
    return (f"网关{stage}。若取消排空，原进程会继续处理记忆整理和可恢复任务。"
            "若完成交接，启动后会自动续办。结果不明的操作不会自动重做。")


def render_background_roots(rows: list[dict[str, object]], *, preserve_host_paths: bool = False) -> list[str]:
    """把已授权的后台根投影为单行条目，供会话状态文本和终端共用。"""
    lines = []
    for row in rows:
        thread_id, kind = row.get("thread_id"), row.get("kind")
        if not isinstance(thread_id, str) or not thread_id or not thread_id.isprintable() or kind not in (
            "main", "wake", "dispatch", "process",
        ):
            continue
        title = str(row.get("title") or "未命名")
        title = redact_sensitive_text("".join(c if c.isprintable() else " " for c in title))
        if not preserve_host_paths:
            title = redact_host_absolute_paths(title)
        started = row.get("started_at")
        timestamp = "未知"
        if type(started) in (int, float) and started > 0:
            try:
                timestamp = datetime.fromtimestamp(started, tz=timezone.utc).isoformat(timespec="seconds")
            except (ValueError, OverflowError, OSError):
                pass
        lines.append(f"后台任务：{thread_id} · {title} · {kind} · 开始 {timestamp}")
    if lines:
        lines.append("使用 /stop all 停止本会话所有线程，或 /stop thread <线程编号> 停止指定线程。")
    return lines


# LLM: 只读结构化事实：进程活着但心跳超过 GATEWAY_STALE_SECONDS 没更新才是 stale；不看文案、不读文件 mtime。
# 函数用途: 把存活报告、state 与心跳年龄合成一个状态词（running / stale / 记录里的状态）。
def _gateway_status(
    agent: SimpleAgent,
    running_report: GatewayRunningReport,
    state: dict,
    heartbeat: GatewayHeartbeatFacts,
) -> str:
    status = "running" if running_report.alive else state.get("status", "stopped")
    if running_report.alive and heartbeat.updated_at and heartbeat.age_seconds > GATEWAY_STALE_SECONDS:
        return "stale"
    return status


def _base_status_lines(context: GatewayStatusRenderContext) -> list[str]:
    now = time.time()
    lines = [
        f"gateway status={context.status} "
        f"pid={context.running_report.pid if context.running_report.pid else '-'} "
        f"alive={context.running_report.alive}",
        "gateway requests="
        + hot_json.dumps(gateway_request_counts(context.paths, include_archives=True), ensure_ascii=False, sort_keys=True),
    ]
    if context.heartbeat_at:
        lines.append(f"gateway heartbeat_age_seconds={context.heartbeat_age_seconds:.1f}")
    _append_processing_request_lines(lines, context.paths, now)
    return lines


def _append_processing_request_lines(lines: list[str], paths: GatewayPaths, now: float) -> None:
    active_requests, load_errors, omitted_count = _processing_request_facts(paths, now)
    if active_requests:
        lines.append("gateway active_requests=" + _json_list(active_requests))
    if omitted_count:
        lines.append(f"gateway active_requests_omitted={omitted_count}")
    for load_error in load_errors:
        lines.append("gateway processing_load_error=" + _json(load_error))


def _processing_request_facts(paths: GatewayPaths, now: float) -> tuple[list[dict], list[dict], int]:
    from ..user_space import kept_files

    active_requests: list[dict] = []
    load_errors: list[dict] = []
    if kept_files.active_dir(paths.processing) is not None:
        request_paths = [paths.processing / name for name in kept_files.listing(paths.processing, "*.json")]
    else:
        request_paths = sorted(paths.processing.glob("*.json"))
    for request_path in request_paths[:5]:
        report = read_json_snapshot(request_path, context="gateway.status.processing.read")
        if report.load_error:
            load_errors.append(report.load_error)
            continue
        active_requests.append(_processing_request_row(paths, request_path.stem, report.payload, now))
    return active_requests, load_errors, max(0, len(request_paths) - 5)


def _processing_request_row(
    paths: GatewayPaths,
    request_id: str,
    payload: dict,
    now: float,
) -> dict:
    resolved_id = str(payload.get("id") or request_id)
    row = {
        "id": resolved_id,
        "status": str(payload.get("status") or ""),
        "lease_owner": str(payload.get("lease_owner") or ""),
        "attempts": _int_value(payload.get("attempts")),
    }
    _add_age(row, "lease_age_seconds", payload.get("lease_started_at"), now)
    _add_age(row, "lease_heartbeat_age_seconds", payload.get("lease_heartbeat_at"), now)
    _add_age(row, "updated_age_seconds", payload.get("updated_at"), now)
    chunk_path = gateway_chunk_path(paths, resolved_id)
    if chunk_path.exists():
        row["chunk_stream_path"] = str(chunk_path)
    return row


def _add_age(row: dict, key: str, timestamp: object, now: float) -> None:
    timestamp_value = _float_value(timestamp)
    if timestamp_value:
        row[key] = round(max(0.0, now - timestamp_value), 1)


def _float_value(value: object) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _int_value(value: object) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _append_status_load_errors(
    lines: list[str],
    running_report: GatewayRunningReport,
    state_load_error: dict | None,
    heartbeat_load_error: dict | None,
) -> None:
    if state_load_error:
        lines.append("gateway state_load_error=" + _json(state_load_error))
    if heartbeat_load_error:
        lines.append("gateway heartbeat_load_error=" + _json(heartbeat_load_error))
    if running_report.load_error:
        lines.append("gateway pid_load_error=" + _json(running_report.load_error))


# LLM: 只投影 Gateway 启动时写进 state.json 的 unidentified_stale_attempts 计数；0、缺失或非法不出行，
#   不查 runtime.db、不自动结清（管理员在对话里用 runtime_governance settle_stale_attempts 结清）。
# 函数用途: 在 gateway status 里提醒还有多少条没有进程身份的悬挂运行轮等用户处理。
def _append_unidentified_stale_attempts(lines: list[str], state: object) -> None:
    count = _int_value(state.get("unidentified_stale_attempts")) if isinstance(state, dict) else 0
    if count > 0:
        lines.append(f"gateway unidentified_stale_attempts={count}")


def _json(payload: dict) -> str:
    return hot_json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _json_list(payload: list[dict]) -> str:
    return hot_json.dumps(payload, ensure_ascii=False, sort_keys=True)
