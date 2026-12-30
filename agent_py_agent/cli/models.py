# LLM: background_shutdown默认对象仅运输同代原supervisor/片观察，无I/O、任务状态或执行权限。
# LLM: CLI DTO 只表达边界输入，后台身份与展示备注分离，修改须核对解析和业务适配。
# 模块用途: 保存命令行请求的具名字段，方便发现遗漏或错误运输。
from __future__ import annotations

"""defines small CLI DTOs for daemon options, and CLI request bundles.

给人看的解释：
这个文件只放命令行运行时用的小数据结构。
daemon/gateway 的调度参数用 DaemonOptions。
子代理命令先把 argparse namespace 收成这里的 options，再调用业务层。
"""

from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..agent.conversation.background_shutdown import BackgroundShutdown
    from ..agent.gateway_parts.recovery import ProcessingRecoveryScan
    from ..agent.observability.gateway_exec_stall import ExecStallWatch
from ..agent.gateway_parts.status_rendering import GatewayReadiness as _GatewayReadiness

# 启动和运行共用同一心跳节奏，短于进程心跳的十五秒存活观察窗。
GATEWAY_HEARTBEAT_INTERVAL_SECONDS = 10.0


@dataclass(frozen=True)
class GatewayReadiness(_GatewayReadiness):
    """沿原就绪观察增量承运重启结果，不重建生命周期或推断排空成功。"""

    restart_request_id: str = field(default="", kw_only=True)
    expected_generation: object = field(default=None, kw_only=True)
    observed_generation: object = field(default=None, kw_only=True)
    ready_observation: dict[str, Any] | None = field(default=None, kw_only=True)
    cleanup_result: dict[str, Any] | None = field(default=None, kw_only=True)
    forced_after_drain_timeout: bool = field(default=False, kw_only=True)
    unresolved_operation_refs: tuple[str, ...] = field(default=(), kw_only=True)
    notification_results: tuple[dict[str, Any], ...] = field(default=(), kw_only=True)



@dataclass
class DaemonOptions:

    mutate_state: bool
    start_runners: bool
    planner: bool
    interval: float
    max_runners: int
    limit: int
    max_cycles: int
    max_cards: int
    reviewer: str
    instruction: str
    probe: bool
    note: str
    take_over_by: str
    locked_files: list[str]
    force_lock: bool


@dataclass(frozen=True)
class GatewayStartOptions:

    config: Path
    workspace_root: str = ""


# 函数用途: 只在 Gateway 真正构造运行上下文时才加载后台停机观察（TUI 只用 ChatJob，不应加载 runtime_db/scheduler）。
def _new_background_shutdown() -> BackgroundShutdown:
    from ..agent.conversation.background_shutdown import BackgroundShutdown

    return BackgroundShutdown()


@dataclass(slots=True)
class GatewayExecDiagnostics:
    """该代 Gateway 实际执行池装配后才有停滞观察者。"""
    watch: ExecStallWatch | None = None

    def public_status(self) -> dict:
        watch = self.watch
        return watch.public_status() if watch is not None else {}


@dataclass
class GatewayStartupRecovery:
    """同代启动恢复的游标和进度，由 setup 交给唯一恢复车道。"""

    scan: ProcessingRecoveryScan
    planned_restart: bool = False
    pending: bool = False
    requeued: int = 0
    failed: int = 0
    ready_callback: Future[Callable[[], None]] = field(default_factory=Future, repr=False)
    launch: Any = field(default=None, repr=False, compare=False)


# LLM: This immutable value follows one exact Gateway process generation from setup through
# cleanup. Identity/start time scope stop markers; the log byte offset scopes diagnostics.
#   background_shutdown只持原进程内片观察，不成为任务状态/执行许可，cleanup必须核原future和claim。
# 类用途: 保存一次Gateway身份、配置和可选原资源观察，避免清理丢掉实际责任。
@dataclass(frozen=True)
class GatewayRunContext:

    agent: Any
    paths: Any
    config_path: Path
    log_start_offset_bytes: int = 0
    process_identity: dict[str, object] = field(default_factory=dict)
    process_started_at: float = 0.0
    background_shutdown: BackgroundShutdown = field(default_factory=_new_background_shutdown)

    exec_diagnostics: GatewayExecDiagnostics = field(default_factory=GatewayExecDiagnostics, compare=False, repr=False)
    # 仅运送本代监听器的提交函数。禁用 HTTP 或停止车道时保留独立的原关闭维护车道。
    stop_lane_binding: Future = field(default_factory=Future, compare=False, repr=False)
    startup_recovery: GatewayStartupRecovery | None = field(default=None, compare=False, repr=False)

    @property
    def config(self):
        return self.agent.config

    # 升级以后替大家转旧数据：开门以前做一段，剩下的开门以后接着做，两段是同一个对象。每个阶段在日志里写一行。
    @cached_property
    def older_data(self):
        from ..agent.gateway_parts.older_data_pass import OlderDataPass

        home = self.agent.home_paths
        return OlderDataPass(self.paths.root, home.owners_dir, home.owner_home_dir,
                             lambda line: print(f"[gateway-older-data] {line}", flush=True))



# 同一次启动的 HTTP 监听、请求与后台线程参数。
@dataclass(frozen=True)
class GatewayThreadsRequest:

    context: GatewayRunContext
    requeued: int
    failed: int
    http_port: int
    http_server: Any | None = None


# 清理时使用本次运行的线程、HTTP 资源和停止事件。
@dataclass(frozen=True)
class GatewayRunCleanupRequest:

    context: GatewayRunContext
    pid: int
    stop_event: Any
    heartbeat_thread: Any
    request_thread: Any
    background_thread: Any
    http_server: Any | None
    termination_status: str = "stopped"
    termination_reason: str = ""


@dataclass(frozen=True)
class AdapterOptions:

    root: Path | None
    inbox: Path | None
    outbox: Path | None
    timeout: float | None
    limit: int
    once: bool
    watch: bool
    poll_interval: float
    no_start_gateway: bool
    channel: str
    pid_file: Path | None
    daemon: bool
    stop_timeout: float


# LLM: expected_attempt_ids 运输两种模式的非空原身份，运行模式与最终接纳仍由宿主验证。
# 类用途: 将一次派工的命令行选项收成具名字段，保持排队身份不丢失。
@dataclass(frozen=True)
class SubagentsDispatchOptions:

    mutate_state: bool
    start_runners: bool
    planner: bool
    max_runners: int
    limit: int
    reviewer: str
    note: str
    instruction: str
    max_cards: int
    probe: bool
    take_over_by: str
    locked_files: list[str]
    interval: float
    max_cycles: int
    advance: bool
    force_lock: bool
    watch: bool
    run_ids: list[str]
    background_launch_id: str = ""
    expected_attempt_ids: dict[str, str] | None = None


@dataclass(frozen=True)
class SubagentsDueCheckOptions:

    all: bool
    limit: int
    root_id: str = ""


@dataclass(frozen=True)
class SubagentsPlanActionsOptions:

    all: bool
    limit: int
    root_id: str = ""


@dataclass(frozen=True)
class SubagentsProbeOptions:

    run_ids: list[str] | None
    limit: int


@dataclass(frozen=True)
class SubagentContextOptions:

    run_id: str
    max_cards: int


@dataclass(frozen=True)
class SubagentsCapabilityRouteOptions:

    apply: bool
    run_ids: list[str] | None
    limit: int


@dataclass(frozen=True)
class TimelineOptions:

    limit: int
    source_type: str | None
    event_type: str | None
    json: bool
    details: bool


@dataclass(frozen=True)
class LocalSearchOptions:

    query: str
    limit: int
    source_type: str | None
    visibility: str | None
    preview_chars: int


@dataclass(frozen=True)
class LocalDoctorOptions:

    repair: bool
    limit: int
    json: bool


@dataclass(frozen=True)
class LocalRebuildOptions:

    sources: set[str]
    reset: bool


@dataclass(frozen=True)
class TaskListOptions:

    config: str
    user_id: str | None
    status: str | None
    limit: int


@dataclass(frozen=True)
class TaskIdOptions:

    config: str
    task_id: str


@dataclass(frozen=True)
class TaskSearchOptions:

    config: str
    query: str


@dataclass(frozen=True)
class SubagentsTestsOptions:

    run_id: str
    re_run: bool
    timeout: float
