# LLM: 普通 shell 关闭宿主 stdin，交互归独立 PTY；命令长度不是权限边界，宿主凭据请求仅提示转 web_fetch，不新增执行硬门。
# 捕获全文与模型预览分离，展示归档不得拿裁剪预览充全文；修改执行入口需联测参数、危险命令和 owner 沙箱。
# 输出行数按采集正文的 LF 分隔计算，模型回执、截断说明与展示事实必须共用口径。
# 后台访问身份由 process_scope 规范，不能拿其会话回退值推断任务执行归属。
# 前台从启动保留出生身份，普通退出先清理原组再回收组长；命令结果和清理未知分开，不影响显式后台。
# 模块用途: 在用户权限内执行命令并说明凭据请求边界，收回前台资源、整理输出及产物记录，保留原退出码和真实清理缺口。
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol

from agent_py_agent.agent.artifacts.shell_operation_journal import operation_manifest_ref
from agent_py_agent.agent.artifacts.shell_protection import (
    complete_shell_artifact_operation,
    mark_shell_artifact_operation_executing,
    reconcile_shell_artifact_operation,
    reconcile_shell_artifact_operation_items,
    release_shell_artifact_operation,
    settle_shell_artifact_operation,
    shell_artifact_protection_note,
    snapshot_ready_artifacts,
)
from agent_py_agent.agent.common.json_io import append_private_jsonl_capped
from agent_py_agent.agent.common.runtime_manifest import GATEWAY_ONLY_MALLOC_ENV_VARS
from agent_py_agent.agent.concurrency.interrupt import is_interrupted
from agent_py_agent.agent.contracts.gates.command_policy import (
    analyze_command,
    evaluate_command_policy,
)
from agent_py_agent.agent.path_access_policy import (
    PathAccessPolicy,
    agent_home_root_for_owner,
    owner_home_containing,
)

from ..attempt.sandbox import SandboxFactory, SandboxHostPolicy, sandbox_hides_host_paths
from ..common.cancellation import (
    ToolCancelled,
    cancellation_requested,
    register_cancellation_callback,
)
from ..common.nofollow_fs import ensure_private_dir
from ..common.process_spawn import SpawnPopen, spawn_popen
from ..common.step_looks import step_real_path
from ..common.subprocess_admission import (
    SubprocessAdmissionTimeout,
    global_subprocess_admission,
    record_lease_process_exit,
)
from .background_process_launch import (
    BACKGROUND_START_SETTLE_SECONDS,
    BackgroundLaunchError,
    BackgroundLaunchRequest,
    BackgroundProcessLauncher,
    start_background_process,
    validate_launch_owner_scopes,
)
from .listen_scope import DEFAULT_LISTEN_SCOPE, LISTEN_SCOPES, normalize_listen_scope
from .filesystem_path_recovery import locate_path_hint
from .models import (
    ApprovalPolicy,
    BaseTool,
    CommandInputPolicy,
    EffectResolverPolicy,
    IdempotencyPolicy,
    OutputPolicy,
    ResourceScopePolicy,
    SandboxPolicy,
    TimeoutPolicy,
    ToolAvailability,
    ToolHandlerOutcome,
    ToolInputPolicy,
    ToolInvocationContext,
    ToolModelHints,
    ToolModelSpec,
    ToolOperationReconciliation,
    ToolOperationReconciliationContext,
    ToolOperationSettlementContext,
    ToolRuntimePolicy,
    TrustedParameterBinding,
)
from .process_output_capture import ProcessOutputCapture
from .process_registry import (
    BackgroundProcess,
    ProcessTerminationReceipt,
    _process_instance_terminated,
    capture_process_birth_token,
    finish_foreground_process,
    process_registry,
    renice_process_tree,
    terminate_process_tree,
)
from .process_scope import (
    ProcessAccessScope,
    ProcessExecutionScope,
    exact_process_read_scope,
    process_access_scope,
)
from .process_session_store import ProcessSessionStore, process_session_store_root
from .sandbox import SandboxUnavailable, prune_transient_bwrap_sidecar_mounts
from .shell_syntax import contains_unmanaged_background_operator
from .write_boundary import SandboxWriteProtection

# shell 命令输出默认最多回 12000 字符：防超长输出撑爆工具结果。
_DEFAULT_MAX_OUTPUT_CHARS = 12_000
_DEFAULT_ACCESS_MODE = "workspace-write"
# 运行数据宽根的只读递归搜索单独退避，不占满普通命令可能长达数分钟的超时。
_RUNTIME_SEARCH_MAX_SECONDS = 15
_ShellSandboxRoots = tuple[
    tuple[Path, ...] | None,
    tuple[Path, ...] | None,
    tuple[Path, ...] | None,
]
_ACCESS_MODES = frozenset({"restricted", "workspace-write", "full-access"})
# owner 隔离 Shell 以非零码退出时给模型的下一步建议码（结构化，顺序即推荐顺序）：缩到允许目录、申请能力、告诉用户。
_SANDBOX_BOUNDARY_ACTIONS = ("limit_to_allowed_roots", "request_capability", "ask_user")
# owner 隔离时 run_command 说明里的静态边界提示（不含具体路径）；具体允许目录在失败结果的 [runtime-sandbox-facts] 里。
_OWNER_SANDBOX_BOUNDARY_HINT = (
    "Owner 隔离沙箱：命令只能写本任务允许的写根，读不到 my-agent 数据目录里本 owner 以外的部分（开了家目录隔离时还有用户家目录里"
    "的其它内容）。命令以非零码退出时结果里的 [runtime-sandbox-facts] 会列出 allowed_roots：先把操作范围缩到这些目录；确需越界时，"
    "子代理用 capability_request 申请，主代理直接告诉用户需要什么访问权限。不要原样重试同一条越界命令。"
)
_ACCESS_MODE_RANK = {"restricted": 0, "workspace-write": 1, "full-access": 2}
_TOOL_DEADLINE_UNIX_ENV = "MY_AGENT_TOOL_DEADLINE_UNIX"
_TOOL_DEADLINE_MARGIN_SECONDS_ENV = "MY_AGENT_TOOL_DEADLINE_MARGIN_SECONDS"
_WORK_AGENTS_RE = re.compile(r"work/agents(?:/|\b)", re.I)
_TASKS_DIR_RE = re.compile(r"(?:^|(?<=[/'\";|&]))tasks/", re.I)
_INTERNAL_AGENT_RUN_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?P<run_id>(?:subagent|run)-[A-Za-z0-9_-]+)"
)


# LLM: Shell 的宿主选项只能由 registry 装配；凭据来源是擦洗上界，不得从模型调用参数恢复或透传。
# 类用途: 保存命令执行的权限、输出和宿主环境边界，前台、后台与 PTY 共用这些事实。
@dataclass(frozen=True)
class ShellToolOptions:
    workspace_roots: list[Path] | None = None
    path_access_mode: str = "normal"
    path_dangerous_roots: list[str] | None = None
    owner_scope_root: str = ""  # 多用户隔离:per-user owner home;空=不隔离
    protected_persona_root: str = ""
    artifact_backup_root: Path | None = None
    access_mode: str = _DEFAULT_ACCESS_MODE
    default_timeout: int = 30
    # 宿主数值部署项；低层直接调用默认不降权，正式装配读取AgentConfig的1秒默认。
    demote_after_seconds: int = 0
    demoted_nice: int = 15
    max_output_chars: int = _DEFAULT_MAX_OUTPUT_CHARS
    # 后台服务声明 loopback 却绑到局域网地址时是否由 host 回收；False 只记 listener_warning。来自配置 background_process_listen_scope_enforce。
    listen_scope_enforce: bool = True
    # owner 隔离时沙箱要拒读的宿主根（my-agent 家目录根，开关打开时对非本机管理员还有用户家目录），其中本 owner 的可见范围
    # 仍放行；full access 不生效。空=不加读拒绝。HOME 落在这些根里时，子进程 HOME 改指到 owner home。
    host_private_roots: tuple[str, ...] = ()
    full_access_other_owner_homes: str = "read_only"
    host_credential_env_names: frozenset[str] = field(default_factory=frozenset, repr=False)
    # 来自配置 shell_sandbox_boundary_facts：owner 隔离时命令以非零码退出，结果附带沙箱边界事实，说明里多一条边界提示。
    sandbox_boundary_facts: bool = True
    # 仅宿主装配PTY空闲分钟数；None供直接调用继承注册表默认，0仅关闭本工具新建会话的空闲回收。
    pty_session_idle_timeout_minutes: float | None = None
    pty_max_sessions: int | None = None
    pty_max_sessions_per_owner: int | None = None
    host_exclusive_paths: tuple[Path, ...] = field(default=(), kw_only=True, repr=False)


# LLM: This immutable request carries the exact ActionPolicy operation decision into shell recovery;
# it prevents read-only/direct calls from waiting for a settlement notification that will not exist.
# 类用途: 汇总一次前台命令的执行边界、恢复身份及是否由通用副作用账本接管终态。
@dataclass(frozen=True)
class _ShellArtifactExecutionRequest:
    """Host-only inputs for one foreground shell operation."""

    tool: ShellTool
    command: str
    target: Path
    timeout: int
    sandbox_roots: _ShellSandboxRoots
    effective_access_mode: str
    run_scope: object
    tool_call_id: str
    operation_id: str
    operation_managed: bool
    # H3：registry 给的本任务核验记录保护状态（protected / no_task_root），原样进回执；没经 registry 时为空、回执不加这一项。
    task_records: str = ""
    artifact_registry_root: Path | None = None


@dataclass(frozen=True)
class ShellCommandRequest:
    """宿主已校验命令并完成沙箱包装、环境擦洗；执行器必须遵守期限与取消。"""

    command: str
    argv: list[str]
    cwd: Path
    timeout: float
    env: dict[str, str] = field(repr=False)
    shell: bool = False


class ShellCommandExecutor(Protocol):
    """可信宿主执行已审计 argv，须遵守取消/期限并携原清理事实。

    不接管权限、产物保护或结果裁决；不透明异常没有未启动证明。
    """

    def run(self, request: ShellCommandRequest) -> subprocess.CompletedProcess[str]: ...


# LLM: Prepared state binds snapshots to one stable private operation key and must not be rebuilt
# from the post-command filesystem.
# 类用途: 保存命令启动前已经落盘的产物前像及恢复清单引用，供退出后复核与结算。
@dataclass(frozen=True)
class _ShellArtifactExecutionState:
    """Prepared owner-private artifact state surrounding one shell process."""

    snapshots: list[object]
    source_roots: tuple[Path, ...] | None
    summary: dict[str, Any]
    operation_key: str
    operation_ref: str


def _is_dangerous_command(command: str) -> bool:
    return not evaluate_command_policy(command, allow_shell_operators=True).allowed


class CommandInterruptedError(RuntimeError):
    """保留原命令的物理清理证据；取消不代表外部业务效果已回滚。

    not_started=True 只给前台子进程准入排队中的取消用：命令没有启动，没有进程需要清理（T7-09）。
    """

    def __init__(self, command: str, *, termination: ProcessTerminationReceipt | None = None,
                 pid: int = 0, birth_token: str = "", not_started: bool = False) -> None:
        super().__init__(command)
        self.termination = termination
        self.pid = pid
        self.birth_token = birth_token
        self.not_started = not_started


# LLM: 仅本地进程执行器构造该异常；普通 TimeoutExpired 不含终止证明，不能降级 UNKNOWN。
# 类用途: 将前台命令超时前输出和真实进程回收记录一并交回工具结果层。
class CommandTimeoutError(subprocess.TimeoutExpired):
    # LLM: 构造只携带已发生的执行事实，不执行命令或替模型决定重试。
    # 函数用途: 保存超时、输出、终止回执和管道是否已关闭，供主代理与恢复使用同一结果。
    def __init__(
        self, command: str, timeout: int, stdout: str, stderr: str,
        termination: ProcessTerminationReceipt, pipes_drained: bool,
    ) -> None:
        super().__init__(command, timeout, output=stdout, stderr=stderr)
        self.termination: ProcessTerminationReceipt = termination
        self.pipes_drained: bool = pipes_drained


# LLM: 仅校验非空文本，不按字符数量猜合法性；完整命令仍必须通过原安全策略和执行沙箱。
# 函数用途: 保留真实脚本文本并拒绝空输入，避免人工长度限制迫使模型重复拆改合法命令。
def _validate_command(command: str) -> str:
    if not command:
        raise ValueError("command 不能为空")
    text = command.strip()
    if not text:
        raise ValueError("command 不能为空或仅包含空白字符")
    return text


# LLM: 普通 Shell 与 PTY 共用此解析合同，修改时同步两个工具的测试；这里只转换空输入错误，
# 不执行命令、不截断或代写脚本，后续策略仍校验完整文本。
# 函数用途: 为普通命令和交互终端提供同一输入校验入口，缺少命令时返回明确参数问题。
def parse_shell_command(tool_name: str, raw_command: object) -> str | ToolHandlerOutcome:
    try:
        return _validate_command(str(raw_command or ""))
    except ValueError as exc:
        return ToolHandlerOutcome(tool_name, False, str(exc), error_code="TOOL_INVALID_ARGUMENTS",
                                  effect_outcome="not_started")


# LLM: shell 不能成为读取子代理内部状态的旁路；命中时只返回事件等待与交付
# refs 提示，不暴露模型轮询工具。
# 函数用途: 识别并拒绝通过命令行窥探 work/agents 内部状态文件的操作。
def _internal_agent_status_command(command: str) -> dict[str, object] | None:
    normalized = command.replace("\\", "/")
    if not any(_names_work_agents(word) for word in normalized.split()):
        return None
    run_match = _INTERNAL_AGENT_RUN_RE.search(normalized)
    run_id = run_match.group("run_id") if run_match else ""
    return {
        "ok": False,
        "error": "internal_agent_status_ref",
        "message": "Shell commands must not inspect internal work/agents status files. Wait for the direct-child lifecycle event, then read child_result_index.read_order or declared output files for child results.",
        "run_id": run_id,
        "next_action": "await_direct_child_lifecycle_event",
        "result_fields_to_read": [
            "child_result_index.read_order",
            "child_result_index.expected_outputs",
        ],
    }


# LLM: 命令里可能整份带着文件正文（here-document 写 JSON），一个不含空白的词就有几百 KB。只取词里第一个 tasks/ 和之后的
#   work/agents 各找一遍；从每个引号、竖线重新扫到词尾会让 100 KB 的命令算五秒多，全网关一起等。
# 函数用途: 判断命令里的一个词是不是指向 work/agents 状态目录：直接以它开头，或位于某个 tasks/<任务>/ 之下。
def _names_work_agents(word: str) -> bool:
    places = [found.start() for found in _WORK_AGENTS_RE.finditer(word)]
    tasks = _TASKS_DIR_RE.search(word) if places else None
    for start in places:
        if start == 0 or word[start - 1] in "'\";|&":
            return True
        # tasks/ 与 /work/agents 之间至少隔着一个字符的任务名。
        if word[start - 1] == "/" and tasks is not None and tasks.end() < start - 1:
            return True
    return False


def _timeout_from_params(params: dict[str, Any], default_timeout: int) -> int:
    raw_timeout = params.get("timeout")
    if raw_timeout is None:
        timeout = default_timeout
    else:
        try:
            timeout = int(raw_timeout)
        except (ValueError, TypeError):
            timeout = default_timeout
    return _apply_tool_deadline(timeout if timeout > 0 else default_timeout)


def _apply_tool_deadline(timeout: int) -> int:
    deadline = _float_env(_TOOL_DEADLINE_UNIX_ENV)
    if deadline <= 0:
        return timeout
    remaining = deadline - time.time() - _tool_deadline_margin_seconds()
    if remaining <= 0:
        return 0
    return min(timeout, max(1, int(remaining)))


def _tool_deadline_margin_seconds() -> float:
    margin = _float_env(_TOOL_DEADLINE_MARGIN_SECONDS_ENV)
    return margin if margin >= 0 else 10.0


# LLM: HB-2：命令自身的运行超时从子进程真正启动时起算，排队等准入名额不再吃掉它；准入等待仍以本次调用的超时为界
#   （_timeout_from_params 已并入既有调用截止）。启动前只再按既有调用截止（MY_AGENT_TOOL_DEADLINE_UNIX 减余量）封顶，
#   未设置调用截止时不封顶；调用截止在排队中耗尽时返回 0，由调用方按未启动报准入超时。
# 函数用途: 返回准入之后、启动之前本次命令可用的运行超时秒数。
def _run_timeout_after_admission(budget: float) -> float:
    run_timeout = max(0.0, float(budget))
    deadline = _float_env(_TOOL_DEADLINE_UNIX_ENV)
    if deadline > 0:
        run_timeout = min(run_timeout, max(0.0, deadline - time.time() - _tool_deadline_margin_seconds()))
    return run_timeout


# LLM: Q09：明确设置的宿主截止（MY_AGENT_TOOL_DEADLINE_UNIX 减余量）在每个前台启动边界最后检查、紧贴派发：本次命令预算
#   为正而截止已耗尽即抛既有准入超时（结果层按未启动上报），与准入租约状态（active/nested/unhosted）及是否注入执行器
#   无关；截止未设置（或为 0）或预算本身为 0 时不检查，原语义不变。仍有余量时命令运行超时照旧按准入完成时算出的值。
# 函数用途: 显式宿主截止在派发前已耗尽时拒绝启动前台命令。
def _refuse_launch_after_host_deadline(budget: float) -> None:
    deadline = _float_env(_TOOL_DEADLINE_UNIX_ENV)
    if budget > 0 and deadline > 0 and deadline - time.time() - _tool_deadline_margin_seconds() <= 0:
        raise SubprocessAdmissionTimeout("Host tool deadline exhausted before launch")


def _float_env(name: str) -> float:
    try:
        return float(os.environ.get(name, "0") or 0)
    except (ValueError, TypeError):
        return 0.0


def _normalize_access_mode(access_mode: str) -> str:
    mode = str(access_mode or "").strip().lower().replace("_", "-")
    return mode if mode in _ACCESS_MODES else _DEFAULT_ACCESS_MODE


def _effective_access_mode(configured: str, override: object = "") -> str:
    configured_mode = _normalize_access_mode(configured)
    override_text = str(override or "").strip()
    if not override_text:
        return configured_mode
    override_mode = _normalize_access_mode(override_text)
    if _ACCESS_MODE_RANK[override_mode] < _ACCESS_MODE_RANK[configured_mode]:
        return override_mode
    return configured_mode


def _path_inside_any_root(path: Path, roots: list[Path]) -> bool:
    resolved = path.expanduser().resolve()
    for root in roots:
        try:
            resolved.relative_to(root.expanduser().resolve())
            return True
        except ValueError:
            continue
    return False


# LLM: Relative cwd values resolve against the canonical workspace, never process cwd. Owner scope
# is checked before command access mode, and a per-turn root may only narrow—not widen—that scope.
# 函数用途: 裁决命令实际工作目录，阻止普通用户或子代理借 working_dir 跳出自己的工作区。
def _working_dir_from_params(
    params: dict[str, Any],
    workspace_root: Path,
    *,
    workspace_roots: list[Path] | None = None,
    path_access_policy: PathAccessPolicy | None = None,
    access_mode: str = _DEFAULT_ACCESS_MODE,
    granted_external_roots: tuple[Path, ...] | None = None,
) -> Path | ToolHandlerOutcome:
    working_dir = str(params.get("working_dir", "")).strip()
    target = Path(working_dir).expanduser() if working_dir else workspace_root
    if not target.is_absolute():
        target = workspace_root / target
    target = target.resolve(strict=False)
    if not target.is_dir():
        field = "working_dir" if working_dir else "workspace_root"
        return ToolHandlerOutcome(
            "run_command",
            False,
            f"COMMAND_ACCESS_DENIED: {field} does not exist or is not a directory: {target}",
            error_code="PATH_NOT_FOUND", next_action=locate_path_hint(),
            effect_outcome="not_started",
        )
    mode = _normalize_access_mode(access_mode)
    # owner wall is stronger than both a model-provided working_dir and a per-turn workspace
    # projection. A normal user cannot turn full-access text or an injected root into host access.
    if path_access_policy is not None and path_access_policy.owner_scope_root is not None:
        decision = path_access_policy.check(target)
        if not decision.allowed and _path_inside_any_root(target, granted_external_roots or ()):
            # LLM: 用户显式声明的工作目录（宿主写进 write_boundary 的墙外授权根）和文件工具
            #   走同一条逃生规则：危险目录、凭据文件、跨 owner 仍由无墙策略继续拦。
            # 人类: 少了这一步，子代理在用户指定的项目目录里连 pwd/ls 都跑不了。
            decision = PathAccessPolicy.from_values(
                mode=path_access_policy.mode,
                dangerous_roots=path_access_policy.dangerous_roots,
                agent_home_root=path_access_policy.agent_home_root,
            ).check(target)
        roots = workspace_roots or [workspace_root]
        if not decision.allowed or not _path_inside_any_root(target, roots):
            return ToolHandlerOutcome(
                "run_command",
                False,
                "COMMAND_ACCESS_DENIED: working_dir 超出当前 owner 的 WorkspaceOnly 范围；命令尚未启动。"
                "请改用当前工作区目录，不要原样重试越界目录。",
                error_code=decision.code or "PATH_OUTSIDE_WORKSPACE",
                effect_outcome="not_started",
            )
        return target
    if mode == "full-access":
        return target
    roots = workspace_roots or [workspace_root]
    if _path_inside_any_root(target, roots):
        return target.resolve()
    if mode == "workspace-write":
        policy = path_access_policy or PathAccessPolicy.from_values()
        decision = policy.check(target)
        if decision.allowed:
            return target.resolve()
        return ToolHandlerOutcome(
            "run_command",
            False,
            f"COMMAND_ACCESS_DENIED: {decision.message}",
            error_code=decision.code or "PATH_ACCESS_DENIED",
            effect_outcome="not_started",
        )
    return ToolHandlerOutcome(
        "run_command",
        False,
        (
            f"COMMAND_ACCESS_DENIED: access_mode={mode} 只允许在配置的工作区内执行命令。"
            " 如确实需要访问系统其他目录，请把 access_mode 显式改为 full-access。"
        ),
        error_code="PATH_OUTSIDE_WORKSPACE",
        effect_outcome="not_started",
    )


# LLM: 只统计已采集文本，不从预览或业务文件推断；末尾 LF 结束现有行，不新增空行，裸 CR 仍是同一行。
# 函数用途: 给模型回执、截断说明和展示记录提供一致行数；空输出为零，未换行的尾段算一行。
def _captured_line_count(text: str) -> int:
    return text.count("\n") + int(bool(text) and not text.endswith("\n"))


# LLM: 只裁剪模型预览；说明使用原采集文本的行数，归档仍由 _command_display 保留原文。
# 函数用途: 输出超限时保留开头和结尾，避免丢掉构建或测试在尾部给出的结论。
def _bounded_output(text: str, max_chars: int) -> tuple[str, bool]:
    """超限时保留头部+尾部、省略中段（构建/测试输出的结论通常在尾部）。"""
    if max_chars <= 0:
        return "", bool(text)
    if len(text) <= max_chars:
        return text, False
    head_chars = max(1, int(max_chars * 0.6))
    tail_chars = max(1, max_chars - head_chars)
    omitted = len(text) - head_chars - tail_chars
    marker = f"\n...[中段省略 {omitted} 字符，完整输出共 {len(text)} 字符 / {_captured_line_count(text)} 行]...\n"
    return text[:head_chars] + marker + text[-tail_chars:], True


# LLM: 模型正文的计数必须基于 CompletedProcess 原采集文本，与展示层同源；不能把预览截断当实际输出丢失。
# 函数用途: 生成有界命令回执，保留退出码、实际采集长度和行数，不修改进程输出。
def _format_process_result(result: subprocess.CompletedProcess[str], max_output_chars: int) -> str:
    stdout = result.stdout if result.stdout else ""
    stderr = result.stderr if result.stderr else ""
    stdout_preview, stdout_truncated = _bounded_output(stdout, max_output_chars)
    stderr_preview, stderr_truncated = _bounded_output(stderr, max_output_chars)
    return (
        f"return_code={result.returncode}\n"
        f"stdout_chars={len(stdout)} stdout_lines={_captured_line_count(stdout)} "
        f"stdout_preview_chars={len(stdout_preview)} "
        f"stdout_truncated={stdout_truncated}\n"
        f"stdout={stdout_preview}\n"
        f"stderr_chars={len(stderr)} stderr_preview_chars={len(stderr_preview)} "
        f"stderr_truncated={stderr_truncated}\n"
        f"stderr={stderr_preview}"
    )


# LLM: 保存当次 CompletedProcess 的采集全文，供统一 owner/thread archive 在事件预览前冻结；模型正文仍由 _format_process_result 限额，两者使用同一行数口径。
# 函数用途: 保留命令原始标准/错误输出和采集缺口；不能重读业务文件，也不能把采集上限外的字节称为已保存。
def _command_display(result: subprocess.CompletedProcess[str]) -> dict[str, object]:
    stdout = str(result.stdout or "")
    stderr = str(result.stderr or "")
    capture = getattr(result, "capture", {})
    capture = capture if isinstance(capture, dict) else {}
    seen, retained = capture.get("bytes_seen", {}), capture.get("bytes_retained", {})
    return {
        "kind": "command",
        "return_code": int(result.returncode) if result.returncode is not None else None,
        "stdout": stdout,
        "stderr": stderr,
        "stdout_lines": _captured_line_count(stdout),
        "stderr_lines": _captured_line_count(stderr),
        "stdout_truncated": seen.get("stdout", 0) > retained.get("stdout", 0),
        "stderr_truncated": seen.get("stderr", 0) > retained.get("stderr", 0),
        "capture_complete": capture.get("complete") is not False,
    }


# LLM: owner-scoped 子进程的 home 是只读底图；标准临时目录和 XDG cache 必须显式指向
# 沙箱内 /tmp。npm 是已验证会忽略 XDG 并写 ``$HOME/.npm`` 的标准工具例外，因此只覆盖其官方
# cache 变量；未知工具仍使用开放世界的 TMPDIR/XDG 路径。凭据擦洗仍先执行，不能因此恢复 secret。
# hidden_roots 是沙箱拒读的宿主根：宿主 HOME 落在其中时改指到 owner home（见 _redirected_home）。
# sandboxed=True（只给真的进了 attempt 沙箱的命令：前台、后台、PTY）时设 H3 的“宿主状态只读”标记，否则去掉继承来的同名变量。
# 凭据擦洗对所有权限档生效；宿主来源名不是模型参数，full-access 的文件访问范围保持原合同。
# 函数用途: 构造子进程环境，剥离Gateway分配器调优并把缓存安全地放进任务持久临时区。
def _subprocess_text_env(
    owner_home: object = None, *, hidden_roots: tuple[str, ...] = (), sandboxed: bool = False,
    host_credential_env_names: frozenset[str] = frozenset(),
    foreground_admin_full_access: bool = False,
) -> dict[str, str]:
    from ..path_access_policy import HOST_STATE_READ_ONLY_ENV

    env = dict(os.environ)
    for name in GATEWAY_ONLY_MALLOC_ENV_VARS:
        env.pop(name, None)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    # ptyleak 根因（2026-10-05）：PTY 里 git 等命令看到 TTY 就起分页器等按键，命令永不退出、
    # 会话永不被回收（真机实锤：git grep 挂 9 小时）。这里默认禁用分页；宿主环境已显式设置的
    # PAGER/GIT_PAGER 保持不动（用户自己配的分页器优先）。
    env.setdefault("PAGER", "cat")
    env.setdefault("GIT_PAGER", "cat")
    # H3：沙箱里宿主状态只读，告诉命令里的 my-agent CLI（cli/host_state_guard）；只有宿主能设，不进沙箱的命令不带它。
    env.pop(HOST_STATE_READ_ONLY_ENV, None)
    if sandboxed and foreground_admin_full_access is not True:
        env[HOST_STATE_READ_ONLY_ENV] = "1"
    _apply_owner_scoped_pip_env(env, owner_home)
    from ._subprocess_env_scrub import scrub_subprocess_env

    env = scrub_subprocess_env(env, host_credential_env_names=host_credential_env_names)
    if str(owner_home or "").strip():
        env["TMPDIR"] = "/tmp"
        env["XDG_CACHE_HOME"] = "/tmp/.cache"
        env["NPM_CONFIG_CACHE"] = "/tmp/.cache/npm"
        if home := _redirected_home(env.get("HOME"), owner_home, hidden_roots):
            env["HOME"] = home
    return env


# LLM: 只按路径事实判断：宿主 HOME 就是某个拒读根或落在其中时，git 等工具读 ~/.gitconfig 会拿到 EPERM 并直接退出
#   （git 只容忍 ENOENT/EACCES），所以改指到本 owner 的家目录（沙箱放行）；否则保持宿主 HOME。不看命令文本。
#   Shell 回执的 home 说明也用它判断，两处必须同源。
# 函数用途: 算出 owner 隔离子进程应使用的 HOME；返回空串表示不改。
def _redirected_home(home: object, owner_home: object, hidden_roots: tuple[str, ...]) -> str:
    if not str(home or "").strip() or not str(owner_home or "").strip():
        return ""
    current = Path(str(home)).expanduser().resolve(strict=False)
    hidden = (Path(str(root)).expanduser().resolve(strict=False) for root in hidden_roots)
    if any(current == root or root in current.parents for root in hidden):
        return str(Path(str(owner_home)).expanduser().resolve(strict=False))
    return ""


def _apply_owner_scoped_pip_env(env: dict[str, str], owner_home: object) -> None:
    """owner-scoped(降权)时把 Python 用户级安装/导入目录定向到 owner home 下的 .local(F11⑤)。

    PYTHONUSERBASE 既决定 ``pip install --user`` 装到哪、也决定 Python 的 user-site 从哪导入,
    所以普通用户装的依赖落在自己家、装完能直接 import,且不写系统站点。非 venv 时顺带 PIP_USER=1
    让 pip 默认走 --user(venv 内不设——venv 里 pip 会拒绝 --user;装进 venv 本就隔离)。
    owner_home 空(admin 提权/单租户)= 不动,保持全局/默认行为(可全局装)。"""
    text = str(owner_home or "").strip()
    if not text:
        return
    try:
        user_base = Path(text).expanduser().resolve(strict=False) / ".local"
    except (OSError, RuntimeError):
        return
    env["PYTHONUSERBASE"] = str(user_base)
    if sys.prefix == sys.base_prefix:  # 非 venv:让 pip 默认 --user,避免污染系统站点
        env["PIP_USER"] = "1"


logger = logging.getLogger(__name__)

# 后台进程日志文件上限 1 GiB：防止日志无限增长写满磁盘。
_MAX_BG_LOG_BYTES = (
    1_000_000_000  # 后台命令日志字节上限(1GB);超限杀进程组,防失控/恶意命令写满磁盘(审计 #16)
)
# 模型起的后台命令默认最长运行小时数，到点由后台宿主停掉。
BACKGROUND_DEFAULT_HOURS = 2
# 后台命令最长运行小时数上限：用户明确要更久时也不超过它。
BACKGROUND_MAX_HOURS = 72
# 一个用户同时在跑的后台命令上限，与终端会话的 32 个同数：每条都要一个常驻宿主进程，不设上限时模型一次回答就能占满整台机器。
# measured: 12-22 Linux 上每条 39 MB；一次回答里的 200 条全部启动，79 条时已占 3.1 GB，200 条约 7.8 GB。
_MAX_BACKGROUND_COMMAND_COUNT = 32
# 进程管道排空超时 2 秒：收尾时防止子进程输出把管道堵死。
_PROCESS_PIPE_DRAIN_SECONDS = 2.0
# EOF后的退出复探从2ms指数退避到50ms，既不盲等短命令，也不忙轮询长存活父进程。
_FOREGROUND_EXIT_PROBE_SECONDS = 0.05
# 前台命令启动后首次探测快速退出的等待时间。
_FOREGROUND_EXIT_PROBE_INITIAL_SECONDS = 0.002


# LLM: 前台和后台共用原终止实现；前台传入启动时冻结的出生身份，不能凭旧 PID 或函数被调用就宣称清理成功。
# 函数用途: 终止指定命令的可观察进程树，并把身份与退出核对信息交回取消/超时路径。
def _kill_process_group(proc: subprocess.Popen, expected_birth_token: str | None = None) -> ProcessTerminationReceipt:
    return terminate_process_tree(proc.pid, proc, expected_birth_token=expected_birth_token)


# LLM: subprocess 的 TimeoutExpired 在 text 模式也可能携带 bytes；此处仅做展示解码。
# 函数用途: 将已捕获的输出统一为文本，保留中文并避免 None 或 bytes 破坏结果格式化。
def _process_output_text(value: str | bytes | None) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value or "")


# LLM: 前台宿主与沙箱共用采集和终止；从启动冻结出生身份，管道 EOF 后也不能先 poll，必须先清理可验证的原组。
# EOF后从2ms指数退避至50ms；generation在检查前采样，取消回调唤醒等待，不能将EOF视为进程退出。
# 降权只在原启动身份仍已知的T/2T各尝试一次；0保留原等待路径，不影响后台或PTY。
# 函数用途: 等待命令与管道完成并收回前台后代；保留原退出码、有限输出及独立清理回执，联测 foreground/orphan cleanup。
def _communicate_process(
    proc: subprocess.Popen[str],
    *,
    command: str,
    timeout: int,
    demote_after_seconds: int = 0,
    demoted_nice: int = 15,
    host_output_redaction: object | None = None,
) -> subprocess.CompletedProcess[str]:
    started_at = time.monotonic()
    deadline = started_at + max(0.0, float(timeout))
    birth_token = capture_process_birth_token(proc.pid) if os.name != "nt" else None
    capture = _start_foreground_capture(proc, birth_token, host_output_redaction=host_output_redaction)
    next_exit_probe = 0.0
    probe_interval = _FOREGROUND_EXIT_PROBE_INITIAL_SECONDS
    demotions = 0
    stop_lock = threading.Lock()
    stop_receipt = None

    def cancel_process():
        nonlocal stop_receipt
        # 回调和等待线程可能同时取消；保留首次原树快照，不能用后来的already_gone覆盖它。
        with stop_lock:
            if stop_receipt is None:
                stop_receipt = _kill_process_group(proc, birth_token)
            return stop_receipt

    def cancel_wait():
        try:
            cancel_process()
        finally:
            capture.wake()

    with register_cancellation_callback(cancel_wait):
        try:
            while True:
                generation = getattr(capture, "generation", 0)
                if is_interrupted() or cancellation_requested():
                    termination = cancel_process()
                    capture.finish(_PROCESS_PIPE_DRAIN_SECONDS)
                    raise CommandInterruptedError(command, termination=termination, pid=proc.pid, birth_token=birth_token or "")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    termination = _kill_process_group(proc, birth_token)
                    drained = capture.finish(_PROCESS_PIPE_DRAIN_SECONDS)
                    out, err, facts = capture.result()
                    error = CommandTimeoutError(command, timeout, out, err, termination, drained)
                    error.capture = facts
                    raise error
                code, termination = None, None
                done = capture.done()
                if done and time.monotonic() >= next_exit_probe:
                    code, termination = finish_foreground_process(proc, expected_birth_token=birth_token)
                    next_exit_probe = time.monotonic() + probe_interval
                    probe_interval = min(_FOREGROUND_EXIT_PROBE_SECONDS, probe_interval * 2)
                if code is not None:
                    out, err, facts = capture.result()
                    if cancellation_requested():
                        raise CommandInterruptedError(command, termination=stop_receipt or termination, pid=proc.pid, birth_token=birth_token or "")
                    result = subprocess.CompletedProcess(command, code, out, err)
                    result.capture = facts
                    result.termination = termination
                    return result
                next_demote = (started_at + demote_after_seconds * (demotions + 1)
                               if demote_after_seconds > 0 and birth_token and demotions < 2 else None)
                if next_demote is not None and time.monotonic() >= next_demote:
                    renice_process_tree(proc.pid, birth_token, demoted_nice)
                    demotions += 1
                    next_demote = started_at + demote_after_seconds * 2 if demotions < 2 else None
                wait = max(0.0, next_exit_probe - time.monotonic()) if done else 0.1
                wait_step = min(remaining, wait, 0.02 if done else 0.1)
                if next_demote is not None:
                    wait_step = min(wait_step, max(0.0, next_demote - time.monotonic()))
                if not done and hasattr(capture, "wait_changed"):
                    capture.wait_changed(wait_step, generation=generation)
                else:
                    time.sleep(wait_step)
        except (CommandInterruptedError, CommandTimeoutError):
            raise
        except BaseException:
            cancel_process()
            capture.finish(_PROCESS_PIPE_DRAIN_SECONDS)
            _close_foreground_pipes(proc)
            raise


# LLM: capture初始化可能申请FD/线程失败，业务进程已存在；必须用原出生身份清理，保留首个异常对象。
# 函数用途: 启动前台采集器，失败也不让命令静默脱离清理范围。
def _start_foreground_capture(proc, birth_token: str | None, *, host_output_redaction=None) -> ProcessOutputCapture:
    try:
        return ProcessOutputCapture(proc, **({"host_output_redaction": host_output_redaction} if host_output_redaction is not None else {}))
    except BaseException:
        try:
            _kill_process_group(proc, birth_token)
        except BaseException:
            logger.warning("foreground capture initialization cleanup failed", exc_info=True)
        _close_foreground_pipes(proc)
        raise


# LLM: 只释放当前Popen的输出端；不能让关闭错误替换capture初始化主异常。
# 函数用途: 关闭未成功交给采集线程的管道。
def _close_foreground_pipes(proc) -> None:
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except (OSError, ValueError):
                logger.warning("foreground pipe cleanup failed", exc_info=True)


# 函数用途: 判断 run_command 是否请求后台模式(布尔或 "true"/"1"/"yes" 字符串)。
def _wants_background(params: dict[str, Any]) -> bool:
    value = params.get("run_in_background")
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"true", "1", "yes"}


# LLM: schema 已把取值限定在 LISTEN_SCOPES；这里只做缺省与规范化，未知值仍由 normalize 拒绝而不是静默放宽。
# 函数用途: 读出这次后台启动声明的监听范围，缺省 loopback。
# LLM: 后台命令默认 2 小时后由宿主停掉（12-11 用户：模型起的常驻进程对话结束后没人收，鹈鹕网页服务跑了 5 天多）；
#   只有用户明确要更久时才传更大的值。值的范围由工具 Schema 校验，这里不再改写。
# 函数用途: 返回本次后台命令的最长运行小时数。
def _background_hours(params: dict[str, Any]) -> float:
    value = params.get("background_hours")
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else float(BACKGROUND_DEFAULT_HOURS)


def _background_listen_scope(params: dict[str, Any]) -> str:
    return normalize_listen_scope(params.get("background_listen_scope") or DEFAULT_LISTEN_SCOPE)


# LLM: 错误正文只解释如何改成唯一受管形态，控制流仍由已注册 error_code 和
#   effect_outcome=not_started 决定；不要在 ShellTool.execute 内复制这份合同。
# 函数用途: 返回“未启动且应改用结构化后台参数”的标准工具结果。
def _unmanaged_background_result(tool_name: str) -> ToolHandlerOutcome:
    payload = {
        "ok": False,
        "error": "background_process_mode_required",
        "message": (
            "系统没有启动该命令。shell 的 '&' 会绕开后台会话管理；"
            "请删除 '&'（通常也不需要 nohup），用原前台命令重新调用 "
            "run_command，并设置 run_in_background=true。"
        ),
        "required_call_shape": {
            "tool": "run_command",
            "command": "不含 shell '&' 的前台命令",
            "run_in_background": True,
        },
    }
    return ToolHandlerOutcome(
        tool_name,
        False,
        json.dumps(payload, ensure_ascii=False),
        result_envelope=payload,
        error_code="BACKGROUND_PROCESS_MODE_REQUIRED",
        effect_outcome="not_started",
    )


def _sandbox_write_roots(params: dict[str, Any]) -> tuple[Path, ...] | None:
    """Return the per-invocation shell write roots carried by the structured boundary."""
    return _sandbox_roots(params, "__sandbox_write_roots")


def _sandbox_read_roots(params: dict[str, Any]) -> tuple[Path, ...] | None:
    """Return the per-invocation read-only roots carried by the structured boundary."""
    return _sandbox_roots(params, "__sandbox_read_roots")


# LLM: These roots are host-authored deny overlays, not model arguments. Process sandboxes apply
# them after broader writable roots so owner control metadata cannot be changed indirectly.
# 函数用途: 读取当前命令必须保持只读的 owner 控制面路径。
def _sandbox_protected_write_paths(params: dict[str, Any]) -> tuple[Path, ...] | None:
    return _sandbox_roots(params, "__sandbox_protected_write_paths")


def _sandbox_roots(
    params: dict[str, Any],
    key: str,
) -> tuple[Path, ...] | None:
    if key not in params:
        return None
    raw = params.get(key)
    if not isinstance(raw, (list, tuple)):
        return ()
    roots: list[Path] = []
    for item in raw:
        text = str(item or "").strip()
        if not text:
            continue
        try:
            root = Path(text).expanduser().resolve(strict=False)
        except (OSError, RuntimeError):
            continue
        if root not in roots:
            roots.append(root)
    return tuple(roots)


# LLM: 这是所有生产 shell spawn 的唯一隔离门（G6）：owner-scoped 与单租户
#   都经 AttemptExecutionSandbox 网关（Linux bwrap / macOS Seatbelt），只能
#   返回沙箱 argv(shell=False)或抛 SandboxUnavailable，禁止恢复宿主 shell
#   fallback（3.txt E.6/E.7）。单租户走 full_access 档：文件语义不变，网关
#   统一 + 进程隔离 + readiness 检查仍生效（E.8 不取消 sandbox）。宿主清单已锚定真实Owner，缺失项不重复realpath；任务保护仍完整解析，Seatbelt正则仅macOS生成。
# 函数用途: 为命令选择跨平台 attempt 沙箱执行参数；普通范围按最具体路径生效，精确保护最后覆盖，返回 (argv, shell=False)。
# LLM: Layer 3：每次启动前按宿主下发的 owner 出站记录（registry 写在请求副本 _sandbox_network_egress 上）做一次出站规划。
#   无记录或策略不收窄时 network_access 原样、route=None，argv 逐字节不变；需要强制但做不到时断网运行。结论写回同一请求
#   副本的 _sandbox_egress_fact，供结果信封与输出如实说明（模型能看到本次是经代理、还是因无法强制而断网）。
# 函数用途: 为本次命令计算出站规划并记录出站事实。
def _sandbox_network_plan(tool: object) -> Any:
    from ..attempt.egress_broker import plan_sandbox_egress

    plan = plan_sandbox_egress(getattr(tool, "_sandbox_network_egress", None),
                               network_access=getattr(tool, "_sandbox_network_access", True))
    with contextlib.suppress(AttributeError):
        tool._sandbox_egress_fact = plan.fact  # type: ignore[attr-defined]
    return plan


def _sandbox_exec(
    command: str,
    target: Path,
    owner_home: object,
    protected_persona_root: object = None,
    write_roots: tuple[Path, ...] | None = None,
    read_roots: tuple[Path, ...] | None = None,
    write_protection: SandboxWriteProtection | None = None,
    *,
    host_policy: SandboxHostPolicy | None = None,
    sandbox_factory: SandboxFactory | None = None,
    credential_file: Any | None = None,
) -> tuple[Any, bool]:
    """把命令包进 attempt 沙箱（G6 接线）。

    owner-scoped（owner_home 非空）：attempt_view=任务工作目录（本 attempt
    可写工作区）、staging_root=同任务目录（publish 棒接入前 staging 语义由
    任务目录承担）、shared_workspace=owner home（只读底图）。
    单租户（owner_home 空）：full_access 档（bwrap 整根 bind / Seatbelt 不
    deny file-write），文件权限语义与宿主一致，隔离=网关统一+进程隔离。
    protected_persona_root 只形成更精确的只读覆盖；它不会把已解除 owner 墙的
    Full Access 降回 WorkspaceOnly。H3：宿主托管文件（配置、运行状态、本任务核验记录）总是并进只读覆盖（任何模式）。
    """
    from ..attempt.sandbox import (
        AttemptExecutionSandbox,
        AttemptSandboxSpec,
        gateway_bound_ports,
        system_read_roots_for_platform,
    )
    from .sandbox import allowlisted_directory, strict_posix_shell_argv

    host_policy = host_policy or SandboxHostPolicy()
    protection = write_protection or SandboxWriteProtection()
    owner_text = str(owner_home or "").strip()
    persona_text = str(protected_persona_root or "").strip()
    anchor_text = owner_text or persona_text
    if anchor_text and agent_home_root_for_owner(anchor_text) is not None:
        from ..path_access_policy import PRIVATE_INTERACTIONS_OWNER_PARTS

        anchor = Path(anchor_text).expanduser().absolute()
        if anchor.is_dir():
            # 先恢复原声明的私有挂载点，再取按存在性过滤的隐藏投影；内部链接仍须拒绝。
            ensure_private_dir(anchor.joinpath(*PRIVATE_INTERACTIONS_OWNER_PARTS), canonical_root=anchor)
    # 携卡及精确读合同仍需要完整的只读底图，只有真正的 Full Access 才能使用布局规则。
    full_access = not owner_text and credential_file is None
    layout_access = full_access and not host_policy.exact_read_scope
    grant = host_policy.foreground_admin_full_access is True and layout_access
    host_paths = _host_sandbox_paths_for(owner_text, persona_text, full_access=layout_access,
                                         foreground_admin_full_access=grant)
    if full_access:
        from ..user_space.owner_access import apply_other_owner_home_policy

        host_paths = apply_other_owner_home_policy(host_paths, persona_text, host_policy.full_access_other_owner_homes)
    if owner_text:
        owner = Path(owner_text).expanduser().resolve(strict=False)
        shared = owner
        base = owner
    elif persona_text:
        # Full Access 仍需要一个稳定字段承载 persona 精确只读覆盖；这不是 owner 墙。
        owner = Path(persona_text).expanduser().resolve(strict=False)
        shared = owner
        base = Path(persona_text).expanduser().resolve(strict=False)
    else:
        shared = Path(target).expanduser().resolve(strict=False)
        base = shared
    spec = AttemptSandboxSpec(
        attempt_view=Path(target).expanduser().resolve(strict=False),
        staging_root=Path(target).expanduser().resolve(strict=False),
        shared_workspace=shared,
        owner_home=base,
        protected_persona_root=(
            Path(persona_text).expanduser().resolve(strict=False)
            if persona_text
            else None
        ),
        extra_write_roots=tuple(Path(r).expanduser().resolve(strict=False) for r in (write_roots or ())),
        public_read_roots=tuple(Path(r).expanduser().resolve(strict=False) for r in (read_roots or ())),
        protected_write_paths=tuple(
            Path(r).expanduser().resolve(strict=False)
            for r in protection.absolute_paths
        ) + tuple(path.resolve(strict=False) if os.path.lexists(path) else path for path in host_paths.readonly),
        write_scope_denied_roots=protection.denied_roots,
        implicit_attempt_write_roots=write_roots is None and not host_policy.exact_read_scope,
        full_access=layout_access,
        foreground_admin_full_access=grant,
        # 精确读合同必须进入平台沙箱；不能因本地管理员或宽 cwd 退回 owner 全读。
        read_only_root=host_policy.exact_read_scope,
        read_mode="allowlist" if host_policy.exact_read_scope else None,
        system_read_roots=system_read_roots_for_platform() if host_policy.exact_read_scope else (),
        network_access=host_policy.network_access,
        egress_route=host_policy.egress_route if host_policy.network_access else None,
        netns_egress_plan=host_policy.netns_egress_plan if host_policy.network_access else None,
        host_credential_env_names=host_policy.host_credential_env_names,
        # 只在 owner 隔离或携卡私有隔离时生效：普通 Full Access 没有 owner 墙，也就没有私有目录读拒绝。
        private_read_roots=tuple(
            Path(str(root)).expanduser().resolve(strict=False) for root in host_policy.private_roots if str(root or "").strip()
        ) if (owner_text or credential_file is not None) else (),
        hidden_paths=tuple(dict.fromkeys((*host_paths.hidden, *(getattr(host_policy, "host_exclusive_paths", ()) or ())))),
        protected_write_patterns=host_paths.patterns,
        protected_directory_write_patterns=host_paths.directory_write_patterns,
        protected_directory_unlink_patterns=host_paths.directory_unlink_patterns,
        # G4：拒绝模型命令连本机 Gateway 的实际绑定端口（回环）。端口由 Gateway 启动时登记在进程内注册表；
        # 不在 Gateway 进程里（CLI run、测试）注册表为空，不加规则。full_access 也带（这一档只剩第 (1) 层）。
        deny_gateway_ports=() if grant else gateway_bound_ports(),
        credential_file=credential_file,
    )
    # Shell 自行启动 argv，须复用与 sandbox.run 相同的cwd准入；授权文件的祖先仅作cwd，不加回内容白名单。
    if host_policy.exact_read_scope and not allowlisted_directory(
        spec.attempt_view, (*spec.system_read_roots, *spec.public_read_roots, *spec.extra_write_roots),
        metadata_ancestor=True,
    ):
        raise SandboxUnavailable("SANDBOX_UNAVAILABLE: RESTRICTED_CWD_NOT_ALLOWLISTED")
    sandbox = (AttemptExecutionSandbox if sandbox_factory is None else sandbox_factory)(spec)
    if credential_file is not None and getattr(sandbox, "supports_credential_file", False) is not True:
        raise SandboxUnavailable("SANDBOX_UNAVAILABLE: CREDENTIAL_FD_ISOLATION_UNPROVEN")
    if sandbox_factory is not None:
        sandbox.require_ready()
    # Attempt 网关的 SandboxUnavailableError 继承 SandboxUnavailable，
    # 生产既有 except SandboxUnavailable → SANDBOX_UNAVAILABLE 捕获链直接生效。
    argv = sandbox.build_argv(strict_posix_shell_argv(command))
    return argv, False


# LLM: 只从规范owner锚点推导数据根；非规范布局沿旧语义返回空集合，不增加_sandbox_exec参数。
# 函数用途: 一次准备获取全部宿主路径保护。
def _host_sandbox_paths_for(owner_text: str, persona_text: str, *, full_access: bool, foreground_admin_full_access: bool):
    from ..path_access_policy import HostSandboxPaths, agent_home_root_for_owner, host_sandbox_paths

    if (
        host_readonly_paths_for is not _DEFAULT_HOST_READONLY_PATHS_FOR
        or host_readonly_patterns_for is not _DEFAULT_HOST_READONLY_PATTERNS_FOR
        or _host_managed_hidden_paths is not _DEFAULT_HOST_MANAGED_HIDDEN_PATHS
    ):
        is_darwin = sys.platform == "darwin"
        return HostSandboxPaths(
            hidden=_host_managed_hidden_paths(owner_text, persona_text),
            readonly=host_readonly_paths_for(owner_text, persona_text),
            patterns=host_readonly_patterns_for(owner_text, persona_text) if is_darwin else (),
            directory_write_patterns=(
                host_readonly_patterns_for(owner_text, persona_text, directory_operation="write") if is_darwin else ()
            ),
            directory_unlink_patterns=(
                host_readonly_patterns_for(owner_text, persona_text, directory_operation="unlink") if is_darwin else ()
            ),
        )
    anchor = owner_text or persona_text
    agent_home = agent_home_root_for_owner(anchor) if anchor else None
    if agent_home is None:
        return HostSandboxPaths()
    owner = Path(owner_text).expanduser().resolve(strict=False) if owner_text else None
    return host_sandbox_paths(agent_home, owner, system=sys.platform, compact=full_access,
                              foreground_admin_full_access=foreground_admin_full_access, own_home=Path(anchor))


# LLM: H2：模型命令看不到宿主托管存储（唯一声明 path_access_policy.HOST_MANAGED_OWNER_STORE_PARTS）。owner 隔离时只盖本 owner 的
#   （其它 owner 的家 Linux 不挂载、macOS 已整体拒读，不能为隐藏去新建挂载点暴露它们的路径）；Full Access 没有 owner 墙，盖数据根下
#   全部 owner 的。数据根只从规范 owner home 反推，推不出（非规范布局）时不隐藏任何目录。只读目录元数据。
# 函数用途: 计算本次模型命令要隐藏的宿主托管存储目录。
def _host_managed_hidden_paths(owner_text: str, persona_text: str) -> tuple[Path, ...]:
    from ..path_access_policy import agent_home_root_for_owner, host_managed_store_dirs

    anchor = owner_text or persona_text
    agent_home = agent_home_root_for_owner(anchor) if anchor else None
    if agent_home is None:
        return ()
    owner = Path(owner_text).expanduser().resolve(strict=False) if owner_text else None
    return host_managed_store_dirs(agent_home, owner)


# LLM: H3：宿主托管文件对模型命令只读（唯一声明 path_access_policy 的 HOST_CONFIG_* / HOST_STATE_*，列法见 host_readonly_paths）。
#   owner 隔离时只盖本 owner 的（数据根的配置在 owner 墙外，Linux 不挂载、macOS 写入本来就只落写根）；Full Access 盖数据根的
#   配置和全部 owner 的。本任务的核验记录不在这里：registry_invoke 按写边界的 task_root 放进 __sandbox_protected_write_paths
#   （3a 定：不从工作目录或写根反推）。数据根只从规范 owner home 反推，推不出时不加覆盖（与 H2 同口径）。只拒写不拒读
#   （读取不在 H3 范围）。注意：my-agent CLI 每条命令都要构造完整 SimpleAgent、启动时写 workspace/runtime 下的本地库，所以在
#   模型命令里跑会失败（隔离 owner 原来就这样），模型应改用内置工具（3a 最终裁定，台账有后续项）。只读元数据。
# 函数用途: 计算本次模型命令要设成只读的 owner 级宿主托管路径。
def host_readonly_paths_for(owner_text: str, persona_text: str) -> tuple[Path, ...]:
    from ..path_access_policy import agent_home_root_for_owner, host_readonly_paths

    anchor = owner_text or persona_text
    agent_home = agent_home_root_for_owner(anchor) if anchor else None
    if agent_home is None:
        return ()
    owner = Path(owner_text).expanduser().resolve(strict=False) if owner_text else None
    return host_readonly_paths(agent_home, owner)


# LLM: H3：同一组 owner 的全部任务核验记录按正则只读（path_access_policy.host_readonly_patterns；只有 macOS 生效）。本任务的记录
#   另由 registry 按 task_root 精确给出（两个平台都生效）。数据根推不出时不加。只做路径运算。
# 目录保护操作沿原布局声明区分宿主任务根与业务目录，实际 vnode 类型由沙箱过滤。
# 函数用途: 计算本次模型命令的核验记录拒写或目录保护范围，不授予任何额外业务写根。
def host_readonly_patterns_for(owner_text: str, persona_text: str, *, directory_operation: str = "") -> tuple[str, ...]:
    from ..path_access_policy import agent_home_root_for_owner, host_readonly_patterns

    anchor = owner_text or persona_text
    agent_home = agent_home_root_for_owner(anchor) if anchor else None
    if agent_home is None:
        return ()
    owner = Path(owner_text).expanduser().resolve(strict=False) if owner_text else None
    return host_readonly_patterns(agent_home, owner, directory_operation=directory_operation)


_DEFAULT_HOST_MANAGED_HIDDEN_PATHS = _host_managed_hidden_paths
_DEFAULT_HOST_READONLY_PATHS_FOR = host_readonly_paths_for
_DEFAULT_HOST_READONLY_PATTERNS_FOR = host_readonly_patterns_for


# LLM: 显式后台命令使用前台相同的已校验路径优先级与沙箱 argv；保留 bwrap die-with-parent，实际父进程为独立 host。
# 函数用途: 构造后台命令的系统执行参数，此处不启动进程或登记状态。
def _background_command_argv(
    command: str, target: Path, owner_home: object, protected_persona_root: object,
    write_roots: tuple[Path, ...] | None, read_roots: tuple[Path, ...] | None,
    write_protection: SandboxWriteProtection | None, *, host_policy: SandboxHostPolicy | None = None,
    sandbox_factory: SandboxFactory | None = None,
) -> list[str]:
    host_policy = host_policy or SandboxHostPolicy()
    if owner_home or protected_persona_root or os.name == "posix" or host_policy.exact_read_scope:
        argv, use_shell = _sandbox_exec(command, target, owner_home, protected_persona_root,
                                        write_roots, read_roots, write_protection, host_policy=host_policy,
                                        **({"sandbox_factory": sandbox_factory} if sandbox_factory is not None else {}))
        if use_shell or not isinstance(argv, list):
            raise OSError("managed background sandbox must provide argv execution")
        return argv
    if os.name == "nt":
        return ["powershell.exe", "-NoProfile", "-Command", command]
    from .sandbox import strict_posix_shell_argv

    return strict_posix_shell_argv(command)


# background_jobs 登记台账上限:后台任务每启一个登记一条,原裸 append 永不回收 → 长跑无界增长
# (审计 #16)。有界 append 只留最近 N 条(纯观测/孤儿排查用,丢最旧可接受),磁盘恒定。
_MAX_BACKGROUND_JOB_RECORD_COUNT = 1000


# 函数用途: 把后台任务登记到 .background_jobs/registry.jsonl(供观测/孤儿排查;
#   纯辅助,登记失败不影响进程已启动的事实)。
def _record_background_job(
    jobs_dir: Path,
    pid: int,
    command: str,
    log_path: Path,
    *,
    session_id: str = "",
    process_pid: int = 0,
) -> None:
    record = {
        "pid": pid,
        "command": command[:200],
        "output_file": str(log_path),
        "session_id": str(session_id or ""),
        "process_pid": max(0, int(process_pid or 0)),
    }
    try:
        append_private_jsonl_capped(
            jobs_dir / "registry.jsonl", record, max_records=_MAX_BACKGROUND_JOB_RECORD_COUNT, segmented=True
        )
    except OSError:
        pass


# LLM: 模型与执行使用同一 Schema；持久进程走结构化 run_in_background，宿主凭据 HTTP 软提示走 web_fetch，不改执行策略。
# 安全策略、后台归属和时间预算各自保持，修改时联测模型快照与真实执行入口。
#   owner_sandbox_hint 只在 owner 隔离且开关 shell_sandbox_boundary_facts 打开时为真：多一条静态的沙箱边界提示（不含具体路径，
#   具体允许目录只在失败结果的 [runtime-sandbox-facts] 里给）。
# 函数用途: 描述 Shell 参数及使用边界，保留合法长脚本，并提示宿主凭据请求不能由占位账号 curl/shell 替代。
def _build_shell_tool_model_spec(
    access_mode: str, default_timeout: int, max_output_chars: int, owner_sandbox_hint: bool = False,
) -> ToolModelSpec:
    return ToolModelSpec(
        name="run_command",
        description=(
            "在授权目录执行命令，交互用 terminal_session。长任务设 run_in_background=true，禁用 &。"
            "已启动凭 session_id 用 process_session 续查，勿重启。凭据仅限前台，勿写明文。"
            "搜索用 search_text 或 find_files，勿在 ~/.my-agent 或 owner_home 用 grep -r 全扫归档，宽根搜索限 15 秒。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "minLength": 1,
                    "description": "前台写法，已返回退出码。测试单跑或用 &&，勿接 tail 或 echo 掩盖失败",
                },
                "timeout": {
                    "type": "integer",
                    "minimum": 0,
                    "description": f"超时秒数，默认 {default_timeout}",
                },
                "working_dir": {
                    "type": "string",
                    "description": "默认本轮工作目录",
                },
                "run_in_background": {
                    "type": "boolean",
                    "description": "托管后台运行。started 续查，exited 看 exit_code 和 output_tail",
                },
                "background_hours": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "maximum": BACKGROUND_MAX_HOURS,
                    "description": f"后台到时停止，默认 {BACKGROUND_DEFAULT_HOURS} 小时，仅按用户明确要求延长",
                },
                "background_listen_scope": {
                    "type": "string",
                    "enum": list(LISTEN_SCOPES),
                    "description": "后台默认仅回环，越界会回收。用户明确要局域网访问才选 lan，首次须确认",
                },
                "credential_ref": {
                    "type": "string",
                    "pattern": "^cred_[0-9a-f]{32}$",
                    "description": "宿主引用，和 credential_target 二选一，脚本读 MY_AGENT_CREDENTIAL_FILE",
                },
                "credential_target": {
                    "type": "string",
                    "minLength": 1,
                    "description": "本空间系统 URL 或别名，缺凭据即拒绝",
                },
            },
            "required": ["command"],
            "additionalProperties": False,
        },
        hints=ToolModelHints(
            category="shell",
            use_cases=(
                "Run a project build script such as make or npm run.",
                "Inspect processes, ports, network state, or other system information.",
                "Execute a one-off script or command-line tool.",
                "子进程不继承本代理模型或网关密钥。脚本需要独立外部服务时，使用用户为该用途显式配置的凭据；不要假设 AGENT_API_KEY 可用，也不要读取宿主私有配置。",
            ),
            avoid_when=(
                "Use read_file / write_file when only file IO is needed.",
                "本地搜索优先 search_text / find_files：它们默认排除 runs、compact、memory_archive、blobs、.background_jobs、releases 和代码缓存，并返回扫描预算事实。",
                "Avoid for interactive terminal workflows.",
                "Never append shell '&' or use 'nohup ... &' for a service; remove those wrappers, set run_in_background=true, then use process_session to wait, inspect, or stop it.",
                "Do not append '; echo $?' or another successful command to inspect status; run_command already reports the final return_code, and such suffixes hide earlier failures.",
                "Prefer write_file for file changes instead of shell redirection.", "需要宿主凭据（credential_ref）的标准 HTTP/API 请求优先使用 web_fetch；需同步脚本自定义协议时通过 run_command(credential_ref=...) 读取 MY_AGENT_CREDENTIAL_FILE（单次打开读入内存，因 /dev/fd 描述符共享偏移量，勿重复 open 读取），禁止在命令文本中拼接明文或占位账号，也禁止后台携卡运行。",
                "Do not use rm/rmdir/unlink. Delete one text file with apply_patch; route directory or bulk deletion through task_trash.",
                "Files written under /tmp inside the owner-scoped sandbox are kept in the task workspace .sandbox-tmp directory and survive across tool calls and requests; still keep final deliverables in the selected workspace, not in /tmp.",
                "Do not run sleep or polling commands for subagent progress; end the turn and let the host lifecycle event resume the direct parent.",
                *((_OWNER_SANDBOX_BOUNDARY_HINT,) if owner_sandbox_hint else ()),
            ),
            keywords=("shell", "command", "terminal", "bash", "cmd", "script"),
            examples=(
                '{"tool": "run_command", "command": "ls -la"}',
                '{"tool": "run_command", "command": "python --version", "working_dir": "."}',
                '{"tool": "run_command", "command": "make build", "timeout": 60}',
                '{"tool": "run_command", "command": "python download_all.py", "run_in_background": true}',
            ),
        ),
    )


# LLM: shell 的 effect、sandbox、幂等、资源和补参必须由这一个 policy 工厂同步声明。
# 前台和 managed background 都由同一 owner-scoped sandbox argv 启动；后台只改变
# 生命周期/返回 session 的方式，不能再声明为 uncontained 而制造虚假授权。
# 函数用途: 构造 run_command 的唯一运行时策略；后台命令也保留完整沙箱和危险命令拦截。
def _build_shell_runtime_policy(default_timeout: int) -> ToolRuntimePolicy:
    command_input = CommandInputPolicy("command", "working_dir")
    return ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy(
            default_effect="dangerous",
            strategy="command",
            command_parameter=command_input.command_parameter,
            by_parameter=(("run_in_background", (("true", "dangerous"),)),),
        ),
        # 开放局域网是可被用户长期允许的一类操作：审批面板多出"长期允许"，自主模式不擅自放行未授权的 lan。
        approval_policy=ApprovalPolicy(owner_grant_parameters=(("background_listen_scope", ("lan",)),)),
        sandbox_policy=SandboxPolicy("required"),
        idempotency_policy=IdempotencyPolicy("operation"),
        timeout_policy=TimeoutPolicy(default_timeout),
        resource_scopes=ResourceScopePolicy(parameter_names=("working_dir",)),
        output_policy=OutputPolicy(trust="external_data"),
        input_policy=ToolInputPolicy(
            internal_parameters=(
                "__sandbox_write_roots",
                "__sandbox_read_roots",
                "__sandbox_protected_write_paths",
                "__sandbox_task_records",
                "__access_mode",
                "__run_scope",
                "__artifact_registry_root",
                "__process_completion_target",
                "__tool_call_id",
                "__operation_id",
                "__operation_managed",
            ),
            safe_parameter_defaults=(
                ("timeout", default_timeout),
                ("run_in_background", False),
            ),
            trusted_parameter_bindings=(
                (
                    "working_dir",
                    TrustedParameterBinding(source_refs=("registry.effective_cwd",)),
                ),
            ),
        ),
        promotes_task=True,
        mutates_workspace=True,
        command_input=command_input,
    )


# LLM: ShellTool 是命令执行的唯一注册入口；后台参数必须在 runtime policy 中声明为 dangerous。
# 类用途: 在工作区内执行一次性命令，或启动可查看、可停止的受管后台进程。
class ShellTool(BaseTool):
    # LLM: model spec、effect、sandbox、幂等和受信补参必须同源；凭据来源仅由 options 保存，旧 options 缺降权字段时沿用禁用默认。
    # 函数用途: 按工作区和访问选项初始化 shell 工具的展示 schema 与执行边界。
    def __init__(
        self,
        workspace_root: Path,
        *,
        options: ShellToolOptions | None = None,
        executor: ShellCommandExecutor | None = None,
        sandbox_factory: SandboxFactory | None = None,
        launcher: BackgroundProcessLauncher | None = None,
    ):
        options = options or ShellToolOptions()
        self.executor, self.sandbox_factory, self.launcher = executor, sandbox_factory, launcher
        self.workspace_root = step_real_path(workspace_root)
        self.workspace_roots = [
            step_real_path(root) for root in (options.workspace_roots or [self.workspace_root])
        ]
        # LLM: owner 墙的逃生口只认宿主逐次下发的"墙外已授权工作根"（registry 从
        #   write_boundary 派生），不认 workspace_roots 这种可变列表；默认空 = 完全保持
        #   WorkspaceOnly 语义。
        # 人类: 用户显式 --workspace 声明到 owner home 之外的目录时，命令才能在那里执行。
        self.granted_external_roots: tuple[Path, ...] = ()
        # 数据根取宿主解析出的 owner home（H3 二审：不能只看环境变量 MY_AGENT_HOME）。
        self.path_access_policy = PathAccessPolicy.from_values(
            mode=options.path_access_mode,
            dangerous_roots=options.path_dangerous_roots,
            owner_scope_root=options.owner_scope_root,
            agent_home_root=agent_home_root_for_owner(options.owner_scope_root or options.protected_persona_root),
        )
        self.access_mode = _normalize_access_mode(options.access_mode)
        self.protected_persona_root = str(options.protected_persona_root or "")
        self.host_private_roots = tuple(str(root) for root in options.host_private_roots if str(root or "").strip())
        self.full_access_other_owner_homes = options.full_access_other_owner_homes
        self.host_credential_env_names = frozenset(options.host_credential_env_names)
        self.host_exclusive_paths = tuple(step_real_path(Path(path).expanduser()) for path in options.host_exclusive_paths)
        self.artifact_backup_root = (
            step_real_path(Path(options.artifact_backup_root).expanduser())
            if options.artifact_backup_root is not None
            else None
        )
        self.default_timeout = options.default_timeout
        self.demote_after_seconds = getattr(options, "demote_after_seconds", 0)
        self.demoted_nice = getattr(options, "demoted_nice", 15)
        self.max_output_chars = max(0, int(options.max_output_chars))
        self.listen_scope_enforce = bool(options.listen_scope_enforce)
        self.sandbox_boundary_facts = bool(options.sandbox_boundary_facts)
        self.pty_session_idle_timeout_seconds = None
        if options.pty_session_idle_timeout_minutes is not None:
            try:
                self.pty_session_idle_timeout_seconds = max(0.0, float(options.pty_session_idle_timeout_minutes)) * 60.0
            except (TypeError, ValueError):
                self.pty_session_idle_timeout_seconds = 0.0
        raw_pty_max_sessions = getattr(options, "pty_max_sessions", None)
        if raw_pty_max_sessions is None or isinstance(raw_pty_max_sessions, bool):
            self.pty_max_sessions = None
        else:
            try:
                self.pty_max_sessions = max(0, int(raw_pty_max_sessions))
            except (TypeError, ValueError):
                self.pty_max_sessions = None
        raw_pty_max_per_owner = getattr(options, "pty_max_sessions_per_owner", None)
        if raw_pty_max_per_owner is None or isinstance(raw_pty_max_per_owner, bool):
            self.pty_max_sessions_per_owner = None
        else:
            try:
                self.pty_max_sessions_per_owner = max(0, int(raw_pty_max_per_owner))
            except (TypeError, ValueError):
                self.pty_max_sessions_per_owner = None
        self.model_spec = _build_shell_tool_model_spec(
            self.access_mode, self.default_timeout, self.max_output_chars,
            owner_sandbox_hint=self.sandbox_boundary_facts and self.path_access_policy.owner_scope_root is not None,
        )
        self.runtime_policy = _build_shell_runtime_policy(self.default_timeout)

    # seq 253 #5：bwrap 沙箱允许写全部 allowed_write_roots，执行写根不在
    # working_dir 参数里——经 effective_write_roots 协议结构化声明（与写边界
    # 校验同一 resolved_write_roots 解析器），operation lock 全量覆盖。
    def effective_write_roots(
        self,
        arguments: dict[str, Any],
        write_boundary: dict[str, Any] | None,
        workspace_root: Path,
    ) -> tuple[str, ...]:
        _ = (arguments, workspace_root)
        from .write_boundary import resolved_write_roots

        return tuple(str(p) for p in resolved_write_roots(write_boundary, workspace_root))

    # LLM: attempt 沙箱不可用时必须在本轮工具快照阶段消失；最终执行仍会二次
    # 复检并 fail-closed，不能把 availability 当作权限或安全替代品。
    # 函数用途: 防止模型看到当前节点必然无法启动的 run_command，再反复尝试同一失败。
    # G6：跨平台探测（Linux bwrap / macOS Seatbelt binary-only；单租户 POSIX 也
    # 要求沙箱 E.8）；Windows 单租户保留宿主 powershell，owner-scoped 由执行期 fail-closed。
    def availability(self) -> ToolAvailability:
        if os.name == "nt":
            if not self.path_access_policy.owner_scope_root:
                return ToolAvailability.ready()
            return ToolAvailability.unavailable(
                "owner-scoped run_command 要求当前执行节点提供 attempt 沙箱（Windows 不支持）",
                error_code="SANDBOX_UNAVAILABLE",
            )
        from ..attempt.sandbox import AttemptExecutionSandbox, AttemptSandboxSpec

        target = self.workspace_root
        owner_text = str(self.path_access_policy.owner_scope_root or "").strip()
        spec = AttemptSandboxSpec(
            attempt_view=target,
            staging_root=target,
            shared_workspace=Path(owner_text or target),
            owner_home=Path(owner_text or target),
            protected_persona_root=(
                step_real_path(Path(self.protected_persona_root).expanduser())
                if self.protected_persona_root
                else None
            ),
            full_access=not bool(owner_text),
        )
        report = (AttemptExecutionSandbox if self.sandbox_factory is None else self.sandbox_factory)(spec).probe(binary_only=True)
        if report.ready:
            return ToolAvailability.ready()
        return ToolAvailability.unavailable(
            f"run_command 要求当前执行节点提供 attempt 沙箱（{report.detail}）",
            error_code="SANDBOX_UNAVAILABLE",
        )

    def validate_invocation(
        self,
        params: dict[str, Any],
        context: ToolInvocationContext | None = None,
    ) -> ToolHandlerOutcome | None:
        _ = context
        if params.get("background_hours") is not None and not _wants_background(params):
            return ToolHandlerOutcome(
                self.model_spec.name, False,
                "background_hours 只配合 run_in_background=true 使用，未启动子进程。前台命令去掉 background_hours；"
                "要后台运行就同时传 run_in_background=true。",
                error_code="TOOL_INVALID_ARGUMENTS", effect_outcome="not_started")
        target = params.get("credential_target")
        if target is not None:
            if not isinstance(target, str) or not target.strip() or params.get("credential_ref") is not None:
                return _shell_credential_prestart_error(
                    self.model_spec.name,
                    error_code="TOOL_INVALID_ARGUMENTS",
                    failure_stage="validation",
                    message="credential_target 必须是非空的系统 URL 或别名，且不能与 credential_ref 同时使用；未启动子进程。",
                    next_action='请只传一个：run_command(command="python3 query.py", credential_target="https://系统地址或别名")。',
                    field_name="credential_target",
                )
            if _wants_background(params):
                return _shell_credential_prestart_error(
                    self.model_spec.name,
                    error_code="TOOL_INVALID_ARGUMENTS",
                    failure_stage="validation",
                    message="run_command 携卡执行不支持 run_in_background=true 后台会话，未解密且未启动子进程。",
                    next_action="请移除 run_in_background 参数，以前台同步方式携 credential_target 调用。",
                    field_name="run_in_background",
                )
        if "credential_ref" not in params or params.get("credential_ref") is None:
            return None
        from ..user_space.task_credential_material import is_valid_credential_ref

        raw_ref = params.get("credential_ref")
        if not is_valid_credential_ref(raw_ref):
            return _shell_credential_prestart_error(
                self.model_spec.name,
                error_code="TOOL_INVALID_ARGUMENTS",
                failure_stage="validation",
                message="credential_ref 参数无效：必须为形如 cred_<32位小写十六进制> 的宿主凭据引用，未启动子进程。",
                next_action=(
                    '请改用有效的宿主凭据引用，例如 run_command(command="python3 query.py", '
                    'credential_ref="cred_0123456789abcdef0123456789abcdef")；无需携卡时请省略 credential_ref。'
                ),
                field_name="credential_ref",
            )
        if _wants_background(params):
            return _shell_credential_prestart_error(
                self.model_spec.name,
                error_code="TOOL_INVALID_ARGUMENTS",
                failure_stage="validation",
                message="run_command 携卡执行不支持 run_in_background=true 后台会话，未解密且未启动子进程。",
                next_action=(
                    f'请移除 run_in_background 参数，以前台同步方式调用 run_command(command="python3 query.py", credential_ref="{raw_ref}")。'
                ),
                field_name="run_in_background",
            )
        return None

    # LLM: callback 属于当前不可变调用上下文，不能写共享 handler 或注入模型参数。
    # 函数用途: 将原执行权限复查交给后台启动，在预留和交接时重新确认当前调用仍有效。
    def execute_scoped(self, params: dict[str, Any], context: ToolInvocationContext) -> ToolHandlerOutcome:
        return self.execute(params, context=context)

    # LLM: shell 自带 & 不得进入执行；deadline 已过等前置拒绝必须声明 not_started，不能遗留 UNKNOWN。
    # 函数用途: 校验并执行命令，未启动与执行后失败分账；长期进程统一登记为受管后台会话。
    def execute(self, params: dict[str, Any], *, context: ToolInvocationContext | None = None) -> ToolHandlerOutcome:
        invalid_cred = self.validate_invocation(params, context)
        if invalid_cred is not None:
            return invalid_cred
        command_result = parse_shell_command(self.model_spec.name, params.get("command", ""))
        if isinstance(command_result, ToolHandlerOutcome):
            return command_result
        command = command_result
        command_policy = evaluate_command_policy(command, allow_shell_operators=True)
        if not command_policy.allowed:
            return ToolHandlerOutcome(
                self.model_spec.name,
                False,
                (
                    "危险命令被系统拒绝: "
                    f"codes={','.join(command_policy.finding_codes)} command={command[:80]}..."
                ),
                error_code="COMMAND_POLICY_BLOCKED",
                effect_outcome="not_started",
            )
        if contains_unmanaged_background_operator(command):
            return _unmanaged_background_result(self.model_spec.name)
        internal_status_ref = _internal_agent_status_command(command)
        if internal_status_ref is not None:
            return ToolHandlerOutcome(
                self.model_spec.name,
                False,
                json.dumps(internal_status_ref, ensure_ascii=False, indent=2),
                error_code="WRONG_STATUS_SURFACE",
                effect_outcome="not_started",
            )
        timeout = _timeout_from_params(params, self.default_timeout)
        if timeout <= 0:
            return _tool_deadline_exceeded_outcome(self.model_spec.name)
        sandbox_write_roots = _sandbox_write_roots(params)
        sandbox_read_roots = _sandbox_read_roots(params)
        sandbox_protected_paths = _sandbox_protected_write_paths(params)
        target = self._execution_target(params, command)
        if isinstance(target, ToolHandlerOutcome):
            return target
        if _wants_background(params):
            return self._start_background_command(
                command,
                target,
                (sandbox_write_roots, sandbox_read_roots, sandbox_protected_paths),
                process_access_scope(
                    params.get("__run_scope"),
                    self.path_access_policy.owner_scope_root,
                ),
                completion_target=params.get("__process_completion_target"),
                execution_scope=ProcessExecutionScope.from_run_scope(params.get("__run_scope"), self.path_access_policy.owner_scope_root),
                context=context,
                listen_scope=_background_listen_scope(params),
                launch_deadline=time.monotonic() + timeout,
                lifetime_hours=_background_hours(params),
            )
        resolved = _resolve_shell_space_credential(self, params, command, context)
        if isinstance(resolved, ToolHandlerOutcome):
            return resolved
        resolution_facts = None
        if resolved is not None:
            params, resolution_facts = {**params, "credential_ref": resolved[0]}, resolved[1]
        if params.get("credential_ref") is not None:
            outcome = _execute_credentialed_shell_command(
                tool=self,
                params=params,
                command=command,
                target=target,
                timeout=timeout,
                sandbox_roots=(sandbox_write_roots, sandbox_read_roots, sandbox_protected_paths),
                context=context,
            )
            return _record_shell_credential_use(outcome, params, resolution_facts, context)
        return _execute_with_artifact_protection(
            _ShellArtifactExecutionRequest(
                tool=self,
                command=command,
                target=target,
                timeout=timeout,
                sandbox_roots=(
                    sandbox_write_roots,
                    sandbox_read_roots,
                    sandbox_protected_paths,
                ),
                effective_access_mode=_effective_access_mode(
                    self.access_mode,
                    params.get("__access_mode"),
                ),
                artifact_registry_root=(Path(params["__artifact_registry_root"])
                    if params.get("__artifact_registry_root") else self.workspace_root),
                run_scope=params.get("__run_scope"),
                tool_call_id=str(params.get("__tool_call_id") or ""),
                operation_id=str(params.get("__operation_id") or ""),
                operation_managed=params.get("__operation_managed") is True,
                task_records=str(params.get("__sandbox_task_records") or ""),
            )
        )

    def _execution_target(
        self,
        params: dict[str, Any],
        command: str,
    ) -> Path | ToolHandlerOutcome:
        # LLM: Keep PTY and shell on the same structured cwd resolution helper.
        # 函数用途: 按本轮工作区和访问模式解析命令实际执行目录。
        _ = command
        return _shell_execution_target(self, params)

    @staticmethod
    def _failure_effect_outcome(
        command: str,
        ok: bool,
        error_code: str,
        output: str = "",
        process_facts: dict[str, object] | None = None,
    ) -> str:
        # LLM: Keep this stable seam for callers/tests while the classifier remains one helper.
        # 函数用途: 按结构化退出事实判断失败是否可安全重试或副作用是否未知。
        return _shell_failure_effect_outcome(
            command,
            ok,
            error_code,
            output,
            process_facts,
        )

    # LLM: Generic ToolOperation recovery delegates to the owner-private artifact manifest keyed by
    # the canonical operation_id. It never re-executes command text when the manifest says executing.
    # 函数用途: Gateway 重启或 shell 结果未知后核对同一操作的产物前像和已持久结果。
    def reconcile_operation(
        self,
        params: dict[str, Any],
        context: ToolOperationReconciliationContext,
    ) -> ToolOperationReconciliation:
        _ = params
        if self.artifact_backup_root is None:
            return ToolOperationReconciliation(
                outcome="unknown",
                reason="artifact_backup_store_unavailable",
            )
        try:
            facts = reconcile_shell_artifact_operation(
                self.artifact_backup_root,
                run_scope={
                    "owner_id": context.owner_id,
                    "run_id": context.run_id,
                    "task_id": context.task_id,
                },
                operation_id=context.operation_id,
            )
            payload = facts.get("result")
            result = (
                _shell_outcome_from_manifest(payload)
                if isinstance(payload, dict)
                else None
            )
            return ToolOperationReconciliation(
                outcome=str(facts.get("outcome") or "unknown"),
                source_ref=str(facts.get("source_ref") or ""),
                result=result,
                reason=str(facts.get("reason") or ""),
            )
        except (OSError, TypeError, ValueError):
            logger.exception("shell artifact operation reconciliation failed")
            return ToolOperationReconciliation(
                outcome="unknown",
                reason="artifact_operation_reconciliation_failed",
            )

    # LLM: Generic ToolOperation settlement is the authority that closes this manifest's crash
    # window. Preserve changed preimage blobs; remove only the now-redundant operation journal.
    # 函数用途: 在 run_command 的权威成功/失败终态落库后回收 owner 私有 shell 恢复清单。
    def on_operation_settled(
        self,
        params: dict[str, Any],
        context: ToolOperationSettlementContext,
    ) -> None:
        _ = params
        if self.artifact_backup_root is None:
            return
        settle_shell_artifact_operation(
            self.artifact_backup_root,
            run_scope={
                "owner_id": context.owner_id,
                "run_id": context.run_id,
                "task_id": context.task_id,
            },
            operation_id=context.operation_id,
        )

    # LLM: 正常退出必须同时返回结构化 process facts 和 `_display` 暂存；异常分支保持原错误合同，不能伪造 stdout/stderr。
    # 函数用途: 运行前台命令并将退出事实、模型文本和终端预览一次性整理出来。
    def _run_process_text(
        self,
        command: str,
        target: Path,
        timeout: int,
        sandbox_write_roots: tuple[Path, ...] | None,
        sandbox_read_roots: tuple[Path, ...] | None,
        sandbox_protected_paths: tuple[Path, ...] | None,
    ) -> tuple[str, bool, str, dict[str, object]]:
        return _run_shell_process_text(
            self,
            command,
            target,
            timeout,
            sandbox_write_roots,
            sandbox_read_roots,
            sandbox_protected_paths,
        )

    # LLM: 先纯校验新启动owner再建日志/预留；spawn带原宿主擦洗上界，取消只影响交接前，资源仍由host独占。
    # 函数用途: 启动可跨工作片管理的后台命令，返回稳定句柄及真实启动或清理结果。
    def _start_background_command(
        self, command: str, target: Path, sandbox_roots: _ShellSandboxRoots,
        access_scope: ProcessAccessScope, completion_target: dict[str, str] | None = None,
        *, execution_scope: ProcessExecutionScope | None = None, context: ToolInvocationContext | None = None,
        listen_scope: str = DEFAULT_LISTEN_SCOPE, launch_deadline: float | None = None,
        lifetime_hours: float = 0.0,
    ) -> ToolHandlerOutcome:
        egress = None
        log_path: Path | None = None
        try:
            execution_scope = execution_scope or ProcessExecutionScope(owner_home=access_scope.owner_home)
            validate_launch_owner_scopes(access_scope, execution_scope)
            if launch_deadline is not None and launch_deadline - time.monotonic() <= 0:
                return _tool_deadline_exceeded_outcome(self.model_spec.name)
            session_root = process_session_store_root(self.workspace_root, access_scope.owner_home)
            running = _running_background_command_count(session_root)
            if running >= _MAX_BACKGROUND_COMMAND_COUNT:
                return _background_limit_outcome(self.model_spec.name, running)
            egress = _sandbox_network_plan(self)
            try:
                egress.provision_netns()
            except Exception as exc:
                from ..attempt.netns_egress import NetnsEgressError

                if isinstance(exc, NetnsEgressError):
                    raise SandboxUnavailable(f"SANDBOX_UNAVAILABLE: {exc.code}") from exc
                raise
            argv = _background_command_argv(command, target, self.path_access_policy.owner_scope_root,
                                            self.protected_persona_root, *sandbox_roots[:2],
                                            SandboxWriteProtection(tuple(sandbox_roots[2] or ()), getattr(self, "_sandbox_forbidden_write_roots", ())),
                                            host_policy=SandboxHostPolicy(self.host_private_roots, egress.network_access,
                                                                          self.host_credential_env_names,
                                                                          full_access_other_owner_homes=self.full_access_other_owner_homes,
                                                                          host_exclusive_paths=self.host_exclusive_paths,
                                                                          exact_read_scope=getattr(self, "_sandbox_exact_read_scope", False),
                                                                          foreground_admin_full_access=self.path_access_policy.foreground_admin_full_access,
                                                                          egress_route=egress.route,
                                                                          netns_egress_plan=egress.effective_netns_plan()),
                                            **({"sandbox_factory": self.sandbox_factory} if self.sandbox_factory is not None else {}))
            jobs_dir = self.workspace_root / ".background_jobs"
            ensure_private_dir(jobs_dir)
            # 日志与持久执行身份同属宿主权威目录，外部工作区不能使只读观察越过 owner 边界。
            log_dir = session_root / ".background_jobs"
            ensure_private_dir(log_dir)
            log_path = log_dir / f"job-{time.time_ns()}.log"
            log_path.touch(exist_ok=False)
            request = BackgroundLaunchRequest(
                argv=argv, command=command, cwd=target, log_path=log_path,
                host_output_redaction=getattr(self, "_host_output_redaction", None),
                env=_subprocess_text_env(self.path_access_policy.owner_scope_root, hidden_roots=self.host_private_roots,
                                         sandboxed=True, host_credential_env_names=self.host_credential_env_names,
                                         foreground_admin_full_access=self.path_access_policy.foreground_admin_full_access),
                max_log_bytes=_MAX_BG_LOG_BYTES,
                store_root=session_root,
                access_scope=access_scope, execution_scope=execution_scope or ProcessExecutionScope(owner_home=access_scope.owner_home),
                completion_target=dict(completion_target or {}), authority_check=context.execution_authority_check if context else None,
                listen_scope=listen_scope, listen_scope_enforce=self.listen_scope_enforce,
                deadline_monotonic=time.monotonic() + lifetime_hours * 3600 if lifetime_hours > 0 else 0.0,
                exact_read_scope=(exact_process_read_scope(context.workspace_read_context, tuple(sandbox_roots[1]))
                    if getattr(self, '_sandbox_exact_read_scope', False) and context is not None
                    and context.workspace_read_context is not None and sandbox_roots[1] is not None
                    and all((execution_scope.owner_home, execution_scope.thread_id, execution_scope.root_task_id,
                             execution_scope.run_id, execution_scope.attempt_id)) else None),
            )
            # 等宿主交接的上限取本次调用的真实剩余预算（已并入宿主截止），不用固定 3 秒；预算耗尽则拒绝启动宿主。
            if launch_deadline is None:
                startup = {}
            else:
                remaining = launch_deadline - time.monotonic()
                if remaining <= 0:
                    if egress is not None:
                        egress.release()
                    if log_path is not None:
                        try:
                            log_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                    return _tool_deadline_exceeded_outcome(self.model_spec.name)
                startup = {"startup_timeout_seconds": remaining}
            hosted = start_background_process(request, **startup,
                                              **({"launcher": self.launcher} if self.launcher is not None else {}))
        except BackgroundLaunchError as exc:
            if egress is not None:
                if exc.cleanup_confirmed or egress.netns_handle is None:
                    egress.release()
                else:
                    process_registry.retain_managed_egress(exc.record, exc.process, egress)
            return _background_launch_failure(self.model_spec.name, exc)
        except (OSError, TypeError, ValueError, SandboxUnavailable) as exc:
            if egress is not None:
                egress.release()
            detail = (str(exc) if isinstance(exc, SandboxUnavailable) else "") or type(exc).__name__
            return ToolHandlerOutcome(self.model_spec.name, False, f"后台命令未启动：{detail}",
                                      error_code="SANDBOX_UNAVAILABLE" if isinstance(exc, SandboxUnavailable) else "COMMAND_FAILED",
                                      effect_outcome="not_started")
        except BaseException:
            if egress is not None:
                egress.release()
            raise
        # 交接回执已提交；即使后续登记失败，同一物理代的资源仍由回收线程接手。
        process_registry.retain_managed_egress(hosted.record, hosted.process, egress)
        egress.bind_process(hosted.process)
        try:
            record = process_registry.attach(hosted.record, hosted.process, hosted.store_root)
            _record_background_job(jobs_dir, record.pid, command, log_path, session_id=record.session_id, process_pid=record.child_pid)
            return _background_start_outcome(tool_name=self.model_spec.name, record=record, log_path=log_path,
                                             listen_scope=listen_scope, lifetime_hours=lifetime_hours)
        except (OSError, RuntimeError, ValueError) as exc:
            # 已交接资源仍归持久 session，查询故障不能把它当未启动或回滚。
            return ToolHandlerOutcome(self.model_spec.name, False,
                                      json.dumps({"status": "unknown", "session_id": hosted.record["session_id"], "error_type": type(exc).__name__}),
                                      error_code="TOOL_OPERATION_OUTCOME_UNKNOWN", effect_outcome="unknown",
                                      reported_error_code="BACKGROUND_SESSION_ATTACH_UNCONFIRMED")


    def _run_command(
        self,
        command: str,
        target: Path,
        timeout: int,
        sandbox_write_roots: tuple[Path, ...] | None = None,
        sandbox_read_roots: tuple[Path, ...] | None = None,
        sandbox_protected_paths: tuple[Path, ...] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return _run_shell_command(
            self,
            command,
            target,
            timeout,
            sandbox_write_roots,
            sandbox_read_roots,
            sandbox_protected_paths,
        )


# LLM: Artifact manifests store the exact handler-level outcome needed by generic ToolOperation
# reconciliation. Only explicit ToolHandlerOutcome fields are serialized; runtime store facts remain external.
# 函数用途: 把 shell handler 结果转换为 owner 私有恢复清单中的纯数据。
def _shell_outcome_payload(outcome: ToolHandlerOutcome) -> dict[str, object]:
    return {
        "tool": outcome.tool,
        "ok": outcome.ok,
        "output": outcome.output,
        "call_id": outcome.call_id,
        "result_envelope": dict(outcome.result_envelope or {}),
        "error_code": outcome.error_code,
        "reported_error_code": outcome.reported_error_code,
        "effect_outcome": outcome.effect_outcome,
        "effect_source_ref": outcome.effect_source_ref,
        "handler_executed": outcome.handler_executed,
        "failure_stage": outcome.failure_stage,
        "duration_ms": outcome.duration_ms,
    }


# LLM: Rehydration is strict data construction; manifest prose cannot select a class, callback, or path.
# 函数用途: 从已校验的私有恢复清单重建一次 shell handler 结果。
def _shell_outcome_from_manifest(payload: dict[str, object]) -> ToolHandlerOutcome:
    if str(payload.get("tool") or "") != "run_command" or not isinstance(
        payload.get("result_envelope"),
        dict,
    ):
        raise ValueError("shell operation result manifest is invalid")
    return ToolHandlerOutcome(
        tool="run_command",
        ok=payload.get("ok") is True,
        output=str(payload.get("output") or ""),
        call_id=str(payload.get("call_id") or ""),
        result_envelope=dict(payload.get("result_envelope") or {}),
        error_code=str(payload.get("error_code") or ""),
        reported_error_code=str(payload.get("reported_error_code") or ""),
        effect_outcome=str(payload.get("effect_outcome") or ""),
        effect_source_ref=str(payload.get("effect_source_ref") or ""),
        handler_executed=payload.get("handler_executed") is True,
        failure_stage=str(payload.get("failure_stage") or ""),
        duration_ms=int(payload.get("duration_ms") or 0),
    )


# LLM: This foreground wrapper is outside ShellTool to keep the tool class below its size gate.
# It must preserve process facts and the exact owner-store artifact lifecycle in one outcome.
# 函数用途: 执行前后保护已登记产物，并把命令输出、沙箱范围和终端展示数据整理成一次结果。
def _execute_with_artifact_protection(
    request: _ShellArtifactExecutionRequest,
) -> ToolHandlerOutcome:
    prepared = _prepare_shell_artifact_execution(request)
    if isinstance(prepared, ToolHandlerOutcome):
        return prepared
    write_roots, read_roots, protected_paths = request.sandbox_roots
    try:
        output, ok, error_code, process_facts = request.tool._run_process_text(
            request.command,
            request.target,
            request.timeout,
            write_roots,
            read_roots,
            protected_paths,
        )
    except BaseException:
        release_shell_artifact_operation(prepared.operation_key)
        raise
    display = process_facts.pop("_display", None)
    output, artifact_summary, postcheck_failed = _postcheck_shell_artifacts(
        request,
        prepared,
        output,
    )
    outcome = _build_protected_shell_outcome(
        request,
        prepared,
        output=output,
        ok=ok,
        error_code=error_code,
        process_facts=process_facts,
        display=display,
        artifact_summary=artifact_summary,
        postcheck_failed=postcheck_failed,
    )
    return _commit_protected_shell_outcome(request, prepared, outcome)


# LLM: 当前可保护产物的前像和 prepared 必须先落盘；历史缺失/越界引用只带计数，不能扩大读取权限或阻断无关命令。
# 函数用途: 为一次前台 shell 准备安全范围内的产物前像，保留备份失败关闭和私有恢复清单。
def _prepare_shell_artifact_execution(
    request: _ShellArtifactExecutionRequest,
) -> _ShellArtifactExecutionState | ToolHandlerOutcome:
    tool = request.tool
    write_roots, read_roots, _protected_paths = request.sandbox_roots
    source_roots = _artifact_source_roots(
        tool,
        write_roots,
        read_roots,
        effective_access_mode=request.effective_access_mode,
    )
    selection_counts: dict[str, int] = {}
    try:
        artifact_snapshots = snapshot_ready_artifacts(
            request.artifact_registry_root or tool.workspace_root,
            tool.artifact_backup_root,
            source_roots=source_roots,
            run_scope=request.run_scope,
            tool_call_id=request.tool_call_id,
            operation_id=request.operation_id,
            selection_counts=selection_counts,
        )
    except (OSError, ValueError):
        logger.exception("artifact pre-backup failed before shell start")
        return ToolHandlerOutcome(
            tool.model_spec.name,
            False,
            "ARTIFACT_BACKUP_FAILED: shell 执行前无法安全备份已登记产物；命令未启动。",
            error_code="ARTIFACT_BACKUP_FAILED",
            effect_outcome="not_started",
        )
    summary: dict[str, Any] = {
        "snapshots": len(artifact_snapshots),
        "changed": [],
        "invalid": [],
        "cleanup_deferred": [],
        "skipped_sources": selection_counts,
    }
    if not artifact_snapshots:
        return _ShellArtifactExecutionState([], source_roots, summary, "", "")
    operation_key = artifact_snapshots[0].operation_key
    operation_ref = operation_manifest_ref(operation_key)
    try:
        if tool.artifact_backup_root is None:
            raise OSError("canonical owner artifact backup root is unavailable")
        mark_shell_artifact_operation_executing(
            tool.artifact_backup_root,
            artifact_snapshots,
        )
    except (OSError, ValueError):
        logger.exception("artifact operation could not enter executing state")
        return ToolHandlerOutcome(
            tool.model_spec.name,
            False,
            "ARTIFACT_BACKUP_FAILED: 产物恢复清单无法安全落盘；命令未启动。",
            error_code="ARTIFACT_BACKUP_FAILED",
            effect_outcome="not_started",
            effect_source_ref=operation_ref,
        )
    return _ShellArtifactExecutionState(
        artifact_snapshots,
        source_roots,
        summary,
        operation_key,
        operation_ref,
    )


# LLM: 退出后只复核本次实际快照；保留选择计数，不能把跳过的历史引用算为已保护或当前命令破坏。
# 函数用途: 复核命令涉及的受保护产物并保留过时引用诊断；真正复核失败仍报告效果未知。
def _postcheck_shell_artifacts(
    request: _ShellArtifactExecutionRequest,
    prepared: _ShellArtifactExecutionState,
    output: str,
) -> tuple[str, dict[str, Any], bool]:
    summary = prepared.summary
    if prepared.snapshots:
        try:
            if request.tool.artifact_backup_root is None:
                raise OSError("canonical owner artifact backup root is unavailable")
            summary = reconcile_shell_artifact_operation_items(
                request.artifact_registry_root or request.tool.workspace_root,
                prepared.snapshots,
                backup_store_root=request.tool.artifact_backup_root,
                source_roots=prepared.source_roots,
            )
            summary["skipped_sources"] = prepared.summary.get("skipped_sources", {})
        except (OSError, ValueError):
            logger.exception("artifact postcheck failed after shell exit")
            output = (
                f"{output}\nARTIFACT_POSTCHECK_FAILED: "
                "shell 已执行，但无法安全复核已登记产物；结果状态未知，需要人工检查。"
            )
            return output, summary, True
    protection_note = shell_artifact_protection_note(summary)
    if protection_note:
        output = f"{output}\n{protection_note}"
    if skipped := summary.get("skipped_sources"):
        output += (
            f"\n[artifact_protection] skipped_sources={json.dumps(skipped, sort_keys=True)}; "
            "旧引用缺失或不在本次读取范围，未读取或修改这些路径；仅保护当前范围内实际存在的产物。"
        )
    return output, summary, False


# LLM: 回执文本与 result_envelope.sandbox 必须同源（hidden 来自 sandbox_hides_host_paths），不能一处说隐藏、另一处说可读。
#   macOS 版如实说明宿主路径读得到，同时写明工作区外的路径不在本任务授权内，不给读取背书。
# 函数用途: 生成 owner 隔离模式下 Shell 输出末尾的沙箱范围说明。
def _sandbox_scope_notice(hidden: bool, *, private_hidden: bool = False, home_hidden: bool = False) -> str:
    if hidden:
        return (
            "[sandbox_scope] file_scope=owner_workspace_only "
            "external_host_paths_hidden=true host_path_absence_proven=false\n"
            "当前命令只在本 owner 的隔离视图内运行；其中的 uid=0、/root 或其它绝对"
            "路径都不代表宿主权限，只有结构化授权写根内的结果会持久化到宿主。未挂载"
            "路径的不存在、拒绝或沙箱内成功都不能证明宿主路径状态。"
        )
    return (
        "[sandbox_scope] file_scope=owner_workspace_only "
        "external_host_paths_hidden=false host_path_absence_proven=false\n"
        "当前平台的沙箱只限制写入，不隐藏宿主上的一般路径"
        + ("；my-agent 数据目录中本 owner 以外的部分（其它 owner、配置、发布记录）读不到" if private_hidden else "")
        + ("；用户家目录中本 owner 可见范围以外的内容（如 ~/.ssh、其它项目）也读不到，HOME 指向本 owner 的家目录"
           if home_hidden else "")
        + "。只有结构化授权写根内的写入会生效并持久化。"
        "能读到工作区以外的路径不代表获得了授权，这些路径不在本任务范围内，不要读取或依赖它们。"
    )


# LLM: 边界事实只来自本次启动沙箱用的同一份根（request.sandbox_roots 与 owner home），不读 stderr、不猜原因：
#   写根为 None 时沙箱把本次工作目录当可写根（implicit_attempt_write_roots），这里同样投影；owner home 与授权读根只读。
#   boundary_hint 只在命令真的在沙箱里跑起来并以非零码退出时给（COMMAND_FAILED + status=exited + return_code），超时、取消、
#   沙箱不可用都不给；它只说"可能"，由模型结合输出自己判断。拒读根（my-agent 数据根、用户家目录）不列出，不把宿主结构交给模型。
#   渲染见 tooling/runtime_facts 的 [runtime-sandbox-facts]；改字段要同步那里与 test_shell_sandbox_boundary_facts.py。
#   H3：本 owner 的宿主托管文件（config/、runtime.db 等）和本次的受保护路径（含 registry 按 task_root 给的本任务核验记录）即使
#   落在可写根里也只读；只把落在 read_write 根里的那些列进 read_only（不在可写根里的本来就只读，不多列）。
# 函数用途: 生成 owner 隔离 Shell 的沙箱边界事实：本次允许读写的目录，以及失败时"可能越界"的结构化提示和下一步建议。
def _sandbox_boundary_facts(
    request: _ShellArtifactExecutionRequest, error_code: str, process_facts: dict[str, Any],
) -> dict[str, object]:
    write_roots, read_roots, protected = request.sandbox_roots
    read_write = tuple(write_roots) if write_roots is not None else (request.target,)
    owner_text = str(request.tool.path_access_policy.owner_scope_root or "")
    host_files = (*host_readonly_paths_for(owner_text, ""),
                  *(Path(str(path)).expanduser().resolve(strict=False) for path in (protected or ())))
    writable = tuple(Path(str(root)).expanduser().resolve(strict=False) for root in read_write)
    owner_read = () if getattr(request.tool, "_sandbox_exact_read_scope", False) else (request.tool.path_access_policy.owner_scope_root,)
    read_only = (*owner_read, *(read_roots or ()),
                 *(path for path in host_files if any(path.is_relative_to(root) for root in writable)))
    facts: dict[str, object] = {
        "sandbox_active": True,
        "allowed_roots": {"read_write": _distinct_root_texts(read_write), "read_only": _distinct_root_texts(read_only)},
    }
    exited_nonzero = (
        error_code == "COMMAND_FAILED"
        and process_facts.get("status") == "exited"
        and process_facts.get("return_code") is not None
    )
    if exited_nonzero:
        facts["boundary_hint"] = {
            "may_be_sandbox_boundary": True,
            "suggested_actions": list(_SANDBOX_BOUNDARY_ACTIONS),
        }
    return facts


# 函数用途: 把一组根目录规范成去重、保序的绝对路径文本，空值跳过。
def _distinct_root_texts(roots: tuple[object, ...]) -> list[str]:
    texts: list[str] = []
    for root in roots:
        if root is None or not str(root).strip():
            continue
        text = str(Path(str(root)).expanduser().resolve(strict=False))
        if text not in texts:
            texts.append(text)
    return texts


# LLM: The result envelope exposes process and sandbox facts but never owner-private backup paths.
# Artifact postcheck failure overrides provider success and stays UNKNOWN for durable reconciliation.
# 函数用途: 把 shell 进程、沙箱和产物复核事实组装成统一工具结果。
# LLM: 出站事实只有两类：经代理（给出模式，说明拒绝时会收到带原因码的 403）或无法强制（已断网，给出原因与下一步）。
# 函数用途: 生成追加在命令输出末尾的出站说明行。
def _sandbox_egress_notice(fact: str) -> str:
    if fact.startswith("unavailable:"):
        return (f"[sandbox_network] egress={fact}；owner 出站策略要求经宿主出站代理，但本机当前无法强制执行，本次命令已断网运行。"
                "请把原因码告知宿主管理员（检查 /status 的 egress 字段），不要尝试绕过。")
    if fact.startswith("netns:"):
        return (f"[sandbox_network] egress={fact}；本次命令的网络经隔离命名空间与 nftables 策略（default-deny inbound）控制。"
                "被策略拒绝的目标会返回连接拒绝或不可达，原因码记录在出站审计台账中。")
    return (f"[sandbox_network] egress={fact}；本次命令的网络只经宿主出站代理（HTTP(S)_PROXY 已注入）。被策略拒绝的目标会"
            "返回 HTTP 403，原因码在 X-My-Agent-Egress 头与响应正文中；不支持代理的程序无法联网。")


def _build_protected_shell_outcome(
    request: _ShellArtifactExecutionRequest,
    prepared: _ShellArtifactExecutionState,
    *,
    output: str,
    ok: bool,
    error_code: str,
    process_facts: dict[str, Any],
    display: object,
    artifact_summary: dict[str, Any],
    postcheck_failed: bool,
) -> ToolHandlerOutcome:
    tool = request.tool
    owner_scoped = tool.path_access_policy.owner_scope_root is not None
    exact_read = getattr(tool, "_sandbox_exact_read_scope", False)
    # 只读隔离按平台沙箱的结构化事实如实投影：Linux 隐藏未挂载路径，macOS 只限写。
    hidden = owner_scoped and sandbox_hides_host_paths()
    if exact_read:
        output += "\n[sandbox_scope] read_scope=exact；命令仅可读取结构化授权的输入、写根及运行所需系统文件；未授权路径拒绝读取。"
    elif owner_scoped:
        home_hidden = bool(_redirected_home(os.environ.get("HOME"), tool.path_access_policy.owner_scope_root,
                                            tool.host_private_roots))
        notice = _sandbox_scope_notice(hidden, private_hidden=bool(tool.host_private_roots), home_hidden=home_hidden)
        output = f"{output}\n{notice}"
    sandbox: dict[str, object] = {
        "file_scope": "exact" if exact_read else "owner_workspace_only" if owner_scoped else "full_access",
        "external_host_paths_hidden": hidden,
        "host_path_absence_proven": False,
    }
    if exact_read:
        sandbox["read_scope_enforced"] = process_facts.get("status") != "not_started"
    egress_fact = str(getattr(tool, "_sandbox_egress_fact", "") or "")
    if egress_fact:
        sandbox["egress"] = egress_fact
        output = f"{output}\n{_sandbox_egress_notice(egress_fact)}"
    if owner_scoped and tool.sandbox_boundary_facts:
        sandbox.update(_sandbox_boundary_facts(request, error_code, process_facts))
    if request.task_records:
        sandbox["task_records"] = request.task_records
    result_envelope: dict[str, object] = {
        "artifact_protection": artifact_summary,
        "process": process_facts,
        "sandbox": sandbox,
    }
    if isinstance(display, dict):
        result_envelope["display"] = display
    outcome = ToolHandlerOutcome(
        tool.model_spec.name,
        ok and not postcheck_failed,
        output,
        result_envelope=result_envelope,
        error_code=(
            "ARTIFACT_POSTCHECK_FAILED"
            if postcheck_failed
            else ("" if ok else error_code)
        ),
        effect_outcome=(
            "unknown"
            if postcheck_failed
            else tool._failure_effect_outcome(
                request.command, ok, error_code, output, process_facts
            )
        ),
        effect_source_ref=prepared.operation_ref,
    )
    if outcome.error_code == "TOOL_TIMEOUT" and outcome.effect_outcome == "unknown":
        termination = process_facts.get("termination") or {}
        logger.warning(
            "shell timeout outcome unknown: method=%s confirmed=%s return_code=%s unresolved_pids=%d pipes_drained=%s",
            termination.get("method"),
            termination.get("confirmed"),
            termination.get("return_code"),
            len(termination.get("unresolved_pids") or ()),
            process_facts.get("pipes_drained"),
        )
    return outcome


# LLM: The completed manifest closes the crash window before generic ToolOperation settlement.
# Unknown postcheck leaves the executing manifest intact and only releases the live-process marker.
# 函数用途: 持久化确定的 shell 结果，失败时保守返回未知并保留恢复材料。
def _commit_protected_shell_outcome(
    request: _ShellArtifactExecutionRequest,
    prepared: _ShellArtifactExecutionState,
    outcome: ToolHandlerOutcome,
) -> ToolHandlerOutcome:
    if not prepared.snapshots or request.tool.artifact_backup_root is None:
        return outcome
    if outcome.effect_outcome == "unknown":
        release_shell_artifact_operation(prepared.operation_key)
        return outcome
    try:
        complete_shell_artifact_operation(
            request.tool.artifact_backup_root,
            prepared.snapshots,
            _shell_outcome_payload(outcome),
        )
    except (OSError, TypeError, ValueError):
        logger.exception("artifact operation result could not be committed")
        release_shell_artifact_operation(prepared.operation_key)
        return ToolHandlerOutcome(
            request.tool.model_spec.name,
            False,
            f"{outcome.output}\nARTIFACT_POSTCHECK_FAILED: shell 已执行并完成产物复核，"
            "但恢复终态无法安全落盘；结果状态未知，需要人工检查。",
            result_envelope=outcome.result_envelope,
            error_code="ARTIFACT_POSTCHECK_FAILED",
            effect_outcome="unknown",
            effect_source_ref=prepared.operation_ref,
        )
    if not request.operation_managed:
        try:
            settle_shell_artifact_operation(
                request.tool.artifact_backup_root,
                run_scope=request.run_scope,
                operation_id=request.operation_id,
                operation_key=prepared.operation_key,
            )
        except (OSError, TypeError, ValueError):
            logger.warning("unmanaged shell artifact cleanup deferred", exc_info=True)
    return outcome


# LLM: Source roots come only from the immutable runtime boundary. Owner-scoped runs use the
# explicit sandbox read/write view; admin Full Access with no write restriction keeps its
# unrestricted sentinel even when the registry projects an empty supplemental read-root list.
# 函数用途: 计算 shell 前后允许宿主读取并保护的产物范围，阻止注册表伪造路径越权。
def _artifact_source_roots(
    tool: ShellTool,
    sandbox_write_roots: tuple[Path, ...] | None,
    sandbox_read_roots: tuple[Path, ...] | None,
    *,
    effective_access_mode: str,
) -> tuple[Path, ...] | None:
    owner_root = getattr(tool.path_access_policy, "owner_scope_root", None)
    boundary_supplied = sandbox_write_roots is not None or sandbox_read_roots is not None
    if (
        not owner_root
        and effective_access_mode == "full-access"
        and sandbox_write_roots is None
        and not sandbox_read_roots
    ):
        return None
    roots: list[Path] = []
    for value in (
        *(sandbox_write_roots or ()),
        *(sandbox_read_roots or ()),
    ):
        resolved = Path(value).expanduser().resolve(strict=False)
        if resolved not in roots:
            roots.append(resolved)
    if boundary_supplied:
        return tuple(roots)
    if owner_root:
        roots.append(Path(owner_root).expanduser().resolve(strict=False))
    if not roots:
        roots.extend(tool.workspace_roots or [tool.workspace_root])
    return tuple(roots)


# LLM: Shell and PTY must resolve the same trusted cwd and access override; command text never
# grants a directory or participates in containment decisions.
# 函数用途: 根据结构化工作目录参数和当前访问策略返回命令的规范执行目录。
def _shell_execution_target(
    tool: ShellTool,
    params: dict[str, Any],
) -> Path | ToolHandlerOutcome:
    effective_access_mode = _effective_access_mode(
        tool.access_mode,
        params.get("__access_mode"),
    )
    return _working_dir_from_params(
        params,
        tool.workspace_root,
        workspace_roots=tool.workspace_roots,
        path_access_policy=tool.path_access_policy,
        access_mode=effective_access_mode,
        granted_external_roots=tuple(getattr(tool, "granted_external_roots", ()) or ()),
    )


# LLM: 只读取执行器的进程状态、退出码和终止回执；超时后终止未确认才是真正的结果未知。
#   普通退出（退出码已知）后清理未确认由调用方按真实结果返回、另附 cleanup_confirmed=False，不在这里升级成 unknown。
# 函数用途: 区分未启动、已终止的失败与未知执行；命令失败仍可能有部分写入，不等同于可自动重放。
def _shell_failure_effect_outcome(
    command: str,
    ok: bool,
    error_code: str,
    output: str = "",
    process_facts: dict[str, object] | None = None,
) -> str:
    _ = command, output
    if ok or not error_code:
        return ""
    if isinstance(process_facts, dict) and process_facts.get("status") == "not_started":
        return "not_started"
    if error_code == "TOOL_OPERATION_OUTCOME_UNKNOWN":
        return "unknown"
    if error_code == "TOOL_TIMEOUT":
        facts = process_facts or {}
        termination = facts.get("termination")
        if (
            facts.get("status") == "timed_out"
            and isinstance(termination, dict)
            and termination.get("confirmed") is True
            and termination.get("return_code") is not None
        ):
            return "failed"
        return "unknown"
    if error_code != "COMMAND_FAILED":
        return ""
    if (
        isinstance(process_facts, dict)
        and str(process_facts.get("status") or "") == "exited"
        and process_facts.get("return_code") is not None
    ):
        return "failed"
    return ""


# 终止入口在这两种核对结果下一个信号都没发：启动时没取到出生标识，或标识对不上。后代进程完全没被碰过。
_CLEANUP_NOT_ATTEMPTED_METHODS = frozenset({"identity_unavailable", "identity_changed"})
# 清理没做成时正文最多列这么多个进程号，让“核对”能落地又不撑爆输出；完整列表在 termination 回执里。
_CLEANUP_WARNING_PID_LIMIT_COUNT = 8


# LLM: 按 termination.method 区分两种说法：没发任何信号（_CLEANUP_NOT_ATTEMPTED_METHODS）时写明“无法核对进程身份，
#   没有尝试结束”，并列出有上限的进程号；发过信号但没确认退出时保持“尚未确认已结束”的原措辞。只读回执字段，不查进程。
# 函数用途: 生成前台命令退出后、清理没做成时附在正文末尾的告警。
def _cleanup_warning_text(return_code: object, termination: object) -> str:
    if getattr(termination, "method", "") not in _CLEANUP_NOT_ATTEMPTED_METHODS:
        return (f"\n[进程清理未确认] 命令已退出（退出码 {return_code}），上面就是它的执行结果；"
                "但它启动的部分进程尚未确认已结束，可能仍在运行。需要时核对这些进程，不要为此重跑命令。")
    pids = tuple(getattr(termination, "unresolved_pids", ()) or ())
    listed = "、".join(str(pid) for pid in pids[:_CLEANUP_WARNING_PID_LIMIT_COUNT])
    more = "等" if len(pids) > _CLEANUP_WARNING_PID_LIMIT_COUNT else ""
    where = f"（相关进程号 / 进程组：{listed}{more}）" if listed else ""
    return (f"\n[进程清理未尝试] 命令已退出（退出码 {return_code}），上面就是它的执行结果；"
            f"但无法核对进程身份，没有尝试结束它启动的进程，它们可能仍在运行{where}。"
            "需要时按进程号核对，不要为此重跑命令。")


# LLM: 命令退出码、成功标志与清理回执分开。命令已退出、退出码已知时如实返回执行结果（成功或 COMMAND_FAILED）；
#   后代进程清理未确认只作为结构化告警附上（process.cleanup_confirmed=False + termination 回执 + 正文提示），
#   不报成副作用未知、不叫停整轮（2026-09-29：高负载下清理确认超时把正常跑完的前台命令报成未知，连带定时任务停摆）。
#   超时、取消等退出码拿不到的路径不在这里，仍按原合同报 TOOL_TIMEOUT/unknown。改动时联查 test_shell_foreground_cleanup。
# 函数用途: 运行前台命令并保留预览与有界采集原文；命令成功也要明确报告未收回的进程资源。
def _search_command_targets(executable: str, args: tuple[str, ...]) -> list[str] | None:
    """只解释顶层搜索命令的目标位置，查询文本、选项值和 find 执行动作不能冒充路径。"""
    if executable == 'find':
        targets = []
        for arg in args:
            if arg in {'-H', '-L', '-P'} or re.fullmatch(r'-O[0-3]', arg):
                continue
            if arg.startswith('-') or arg in {'(', '!', ')'}:
                break
            targets.append(arg)
        return targets
    if executable not in {'grep', 'rg'}:
        return None
    if executable == 'rg' and any(arg == '--pre' or arg.startswith('--pre=') for arg in args):
        return None
    if executable == 'grep' and not any(
        arg in {'--recursive', '--dereference-recursive', '--directories=recurse'}
        or (re.fullmatch(r'-[a-zA-Z]+', arg) and ('r' in arg or 'R' in arg)) for arg in args
    ):
        return None
    values = {'-e', '--regexp', '-f', '--file', '-A', '-B', '-C', '-m', '--after-context',
              '--before-context', '--context', '--max-count', '--include', '--exclude', '--exclude-dir'}
    if executable == 'rg':
        values |= {'-g', '--glob', '--iglob', '-t', '-T', '--type', '--type-not', '--max-depth',
                   '--ignore-file', '-E', '--encoding', '--engine'}
    targets = []
    skip, explicit_pattern, literal_args = False, False, False
    for arg in args:
        if skip:
            skip = False
            continue
        if arg == '--' and not literal_args:
            literal_args = True
            continue
        if arg.startswith('-') and not literal_args:
            flag = arg.split('=', 1)[0]
            if flag in {'-e', '--regexp', '-f', '--file'} or arg.startswith(('-e', '-f')):
                explicit_pattern = True
            skip = arg in values
            continue
        targets.append(arg)
    return targets if explicit_pattern or (executable == 'rg' and '--files' in args) else targets[1:]


def _runtime_search_backoff(tool, command: str, target: Path, timeout: int) -> dict[str, object] | None:
    """预算只收窄已判只读的单条搜索；沿宿主路径事实识别宽根，不改写命令或推导权限。"""
    analysis = analyze_command(command)
    if analysis.classification != 'read_only' or len(analysis.segments) != 1:
        return None
    segment = analysis.segments[0]
    targets = _search_command_targets(segment.executable, segment.argv[1:])
    if targets is None:
        return None
    policy = tool.path_access_policy
    data_root = policy.agent_home_root
    roots = {root for root in (data_root, policy.owner_scope_root) if root is not None}
    if tool.protected_persona_root:
        roots.add(Path(tool.protected_persona_root).expanduser().resolve(strict=False))
    broad = {}
    for raw in targets or ['.']:
        try:
            expanded = os.path.expandvars(raw)
            redirected = _redirected_home(os.environ.get('HOME'), policy.owner_scope_root, tool.host_private_roots)
            if redirected and (expanded == '~' or expanded.startswith('~/')):
                expanded = redirected + expanded[1:]
            path = Path(expanded).expanduser()
            path = (target / path).resolve(strict=False) if not path.is_absolute() else path.resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            continue
        if path in roots or (data_root is not None and owner_home_containing(path, data_root) == path):
            broad[str(path)] = None
    if not broad:
        return None
    from ._filesystem_read import _COMMON_FILE_DISCOVERY_IGNORES

    return {
        'reason': 'runtime_root_search_budget',
        'target_paths': list(broad),
        'budget_seconds': min(timeout, _RUNTIME_SEARCH_MAX_SECONDS),
        'requested_timeout_seconds': timeout,
        'excluded_directories_hint': sorted(_COMMON_FILE_DISCOVERY_IGNORES),
        'suggested_actions': ['use_search_text', 'use_find_files', 'narrow_path', 'exclude_runtime_directories'],
    }


def _run_shell_process_text(
    tool: ShellTool,
    command: str,
    target: Path,
    timeout: int,
    sandbox_write_roots: tuple[Path, ...] | None,
    sandbox_read_roots: tuple[Path, ...] | None,
    sandbox_protected_paths: tuple[Path, ...] | None,
) -> tuple[str, bool, str, dict[str, object]]:
    search_backoff = _runtime_search_backoff(tool, command, target, timeout)
    if search_backoff is not None:
        timeout = min(timeout, _RUNTIME_SEARCH_MAX_SECONDS)
    try:
        result = tool._run_command(
            command,
            target,
            timeout,
            sandbox_write_roots,
            sandbox_read_roots,
            sandbox_protected_paths,
        )
        output = _format_process_result(result, tool.max_output_chars)
        capture = getattr(result, "capture", {})
        if capture and not capture.get("complete", True):
            output += "\n[输出不完整] 管道采集达到保留上限或读取失败；如需完整内容，请将命令输出重定向到文件后分页读取。"
        command_succeeded = result.returncode == 0
        termination = getattr(result, "termination", None)
        cleanup_confirmed = termination is None or termination.confirmed
        if not command_succeeded:
            output += (
                f"\n[note] 退出码 {result.returncode} 非零"
                "(测试失败/grep无匹配/diff有差异等常见,非命令本身故障);"
                "看上方 stdout/stderr 定位修正,勿当工具不可用。"
            )
        if not cleanup_confirmed:
            output += _cleanup_warning_text(result.returncode, termination)
        stderr = str(getattr(result, "stderr", "") or "")
        # G5：模型命令沙箱的 Landlock 启动器 fail-closed（Gateway 端口隔离没施加上、命令没跑）要能被机器识别，
        # 不和命令自己的非零退出码混淆。启动器退出码 + stderr 首行结构化标记映射成宿主错误码。
        from ..attempt.landlock_launcher import APPLY_FAILED_ERROR_CODE, is_apply_failed

        isolation_error = APPLY_FAILED_ERROR_CODE if is_apply_failed(int(result.returncode), stderr) else ""
        return (
            output,
            command_succeeded and not isolation_error,
            isolation_error or ("" if command_succeeded else "COMMAND_FAILED"),
            {
                "status": "exited",
                "return_code": int(result.returncode),
                "command_succeeded": command_succeeded,
                **({"termination": asdict(termination)} if termination is not None else {}),
                **({} if cleanup_confirmed else {"cleanup_confirmed": False}),
                "stderr_chars": len(stderr),
                "capture": capture,
                "stderr_head": stderr[:80],
                "_display": _command_display(result),
            },
        )
    except subprocess.TimeoutExpired as exc:
        output, facts = _shell_timeout_result(exc, command, timeout, tool.max_output_chars)
        if search_backoff is not None:
            facts['search_backoff'] = search_backoff
            output += ('\n[搜索退避] 运行数据根的递归搜索已达到短预算；已保留采集到的部分输出。'
                       '请改用 search_text / find_files 并缩小 path，或显式排除 runs、compact 等归档目录；不要原样重试。'
                       '\nsearch_backoff=' + json.dumps(search_backoff, ensure_ascii=False))
        return output, False, "TOOL_TIMEOUT", facts
    except CommandInterruptedError as exc:
        if getattr(exc, "not_started", False):
            return (
                "CANCELLED: 当前任务已停止；命令没有启动，无需清理。",
                False,
                "CANCELLED",
                {"status": "cancelled", "cleanup_confirmed": True, "reason": "cancelled_before_launch"},
            )
        termination = exc.termination
        confirmed = termination is not None and termination.confirmed
        return (
            ("CANCELLED: 当前任务已停止，前台命令及其子进程已终止。" if confirmed else
             "CANCELLED: 当前任务已停止；前台命令进程树退出尚未确认，请核对原执行清理回执，禁止原样重跑。"),
            False,
            "CANCELLED",
            {"status": "cancelled", "cleanup_confirmed": confirmed,
             **({"cleanup_schema": "foreground-process-cleanup.v1", "termination": asdict(termination), "pid": exc.pid, "birth_token": exc.birth_token}
                if termination is not None else {})},
        )
    except SandboxUnavailable as exc:
        return (
            f"SANDBOX_UNAVAILABLE: {exc}",
            False,
            "SANDBOX_UNAVAILABLE",
            {"status": "not_started", "reason": "sandbox_unavailable"},
        )
    except SubprocessAdmissionTimeout as exc:
        # T7-09：准入排队耗尽期限时命令没有启动，不能按"可能改了文件、不要重放"的超时上报。
        return (
            f"TOOL_TIMEOUT: 等前台子进程名额超时（{timeout}s），命令没有启动，可稍后重试。\n{exc}",
            False,
            "TOOL_TIMEOUT",
            {"status": "not_started", "reason": "admission_timeout", "timeout_seconds": timeout},
        )
    except OSError as exc:
        if getattr(tool, "executor", None) is not None:
            return ("自定义执行器失败，执行或清理结果未确认。", False,
                    "TOOL_OPERATION_OUTCOME_UNKNOWN", {"status": "unknown", "reason": type(exc).__name__})
        return (
            f"COMMAND_FAILED: 命令执行失败: {exc}",
            False,
            "COMMAND_FAILED",
            {"status": "not_started", "reason": type(exc).__name__},
        )


# LLM: 只有 CommandTimeoutError 的回执证明终止；所有 timeout 保留已采集display，未确认排空必须标记不完整。
# 函数用途: 超时后保存当次输出供展开排查，仍保持模型预览限额与未知终止事实，不重跑命令。
def _shell_timeout_result(exc, command: str, timeout: int, max_output_chars: int) -> tuple[str, dict]:
    facts: dict[str, object] = {"status": "timed_out", "timeout_seconds": timeout}
    code = None
    if isinstance(exc, CommandTimeoutError):
        facts.update(termination=asdict(exc.termination), pipes_drained=exc.pipes_drained)
        code = exc.termination.return_code
    result = subprocess.CompletedProcess(
        command, code, _process_output_text(exc.output), _process_output_text(exc.stderr)
    )
    result.capture = dict(getattr(exc, "capture", None) or {})
    if not isinstance(exc, CommandTimeoutError) or not exc.pipes_drained:
        result.capture["complete"] = False
    facts["capture"] = result.capture
    facts["_display"] = _command_display(result)
    output = f"TOOL_TIMEOUT: 命令执行超时 timeout ({timeout}s)\n"
    output += _format_process_result(result, max_output_chars)
    output += "\n[note] 超时不是成功；命令可能已经改动部分文件，请根据输出与现有结果排查，不自动重放。"
    return output, facts


# LLM: 启动方已完成观察和交接，这里只读当前事实；运行态公开原绑定的唤醒能力，不将绑定冒充完成或服务就绪。
# 函数用途: 返回稳定后台句柄、真实短命令退出码或未知结果，不把句柄等同服务就绪。
def _background_start_outcome(
    *,
    tool_name: str,
    record: BackgroundProcess,
    log_path: Path,
    listen_scope: str = DEFAULT_LISTEN_SCOPE,
    lifetime_hours: float = 0.0,
) -> ToolHandlerOutcome:
    settled = process_registry.status(record.session_id, record.access_scope, record.store_root)
    state = dict(settled or {})
    status = str(state.get("status") or "unknown")
    if status == "running":
        from .process_registry import completion_wake_facts

        wake = completion_wake_facts(record)
        payload = {
            "status": "started",
            "session_id": record.session_id,
            "output_file": str(log_path),
            "listen_scope": listen_scope,
            "startup_observation_seconds": BACKGROUND_START_SETTLE_SECONDS,
            "hint": _background_session_hint(running=True),
            "completion_wake": wake,
        }
        if lifetime_hours > 0:
            stops_at = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() + lifetime_hours * 3600))
            payload["stops_at"] = stops_at
            payload["hint"] += (f" 宿主会在 {stops_at} 自动停掉它，告诉用户一声；用户明确要它更久时，停掉后用更大的 background_hours"
                                f"（最多 {BACKGROUND_MAX_HOURS}）重新启动。")
        if wake["yield_supported"]:
            payload["hint"] += " 已绑定完成唤醒；可先推进独立工作，无其他可推进工作时结束本轮等待完成事件，无需密集查询。"
        return ToolHandlerOutcome(tool_name, True, json.dumps(payload, ensure_ascii=False), result_envelope={"completion_wake": wake})

    if status not in {"exited", "killed"} or type(state.get("exit_code")) is not int:
        payload = {"status": status, "session_id": record.session_id, "output_file": str(log_path)}
        return ToolHandlerOutcome(tool_name, False, json.dumps(payload, ensure_ascii=False),
                                  error_code="TOOL_OPERATION_OUTCOME_UNKNOWN", effect_outcome="unknown",
                                  reported_error_code="BACKGROUND_SESSION_STATUS_UNCONFIRMED",
                                  result_envelope={"process": payload})
    exit_code = state["exit_code"]
    payload = {
        "status": status,
        "session_id": record.session_id,
        "exit_code": exit_code,
        "output_tail": str(state.get("output_tail") or ""),
        "output_file": str(log_path),
        "startup_observation_seconds": BACKGROUND_START_SETTLE_SECONDS,
        "hint": _background_session_hint(running=False),
    }
    # host 自己结清的终态带结构化原因；监听范围越界另给稳定错误码，让模型知道该改绑定地址还是走 lan 授权。
    for key in ("reason", "listen_scope", "listener_violation"):
        if state.get(key):
            payload[key] = state[key]
    if status == "exited" and exit_code == 0:
        return ToolHandlerOutcome(tool_name, True, json.dumps(payload, ensure_ascii=False))
    violated = status == "killed" and state.get("reason") == "listen_scope_violation"
    return ToolHandlerOutcome(
        tool_name,
        False,
        json.dumps(payload, ensure_ascii=False),
        error_code="BACKGROUND_LISTEN_SCOPE_VIOLATION" if violated else "COMMAND_FAILED",
        effect_outcome="failed",
    )


def _tool_deadline_exceeded_outcome(tool_name: str) -> ToolHandlerOutcome:
    return ToolHandlerOutcome(
        tool_name,
        False,
        "TOOL_DEADLINE_EXCEEDED: 外层任务剩余时间不足，系统没有启动新的 shell 命令。",
        error_code="TOOL_TIMEOUT",
        effect_outcome="not_started",
        result_envelope={"process": {"status": "not_started", "reason": "deadline_exceeded"}},
    )


# LLM: 只数宿主进程此刻确实活着的命令；机器重启后留下的旧记录和插件 MCP 服务不占名额。记录读不出时不在这里拦，
#   随后的预留走同一个 Store，会报它自己的错误。
# 函数用途: 返回这个用户正在运行的后台命令条数。
def _running_background_command_count(store_root: Path) -> int:
    records, _errors = ProcessSessionStore(store_root).list_records(active_only=True)
    return sum(record["status"] == "running" and record.get("activation_scope") is None
               and not _process_instance_terminated(record["pid"], record["pid_birth_token"]) for record in records)


# 函数用途: 告诉模型后台命令已到上限、为什么有上限、怎样腾出名额；没有启动任何进程。
def _background_limit_outcome(tool_name: str, running: int) -> ToolHandlerOutcome:
    return ToolHandlerOutcome(
        tool_name, False,
        f"后台命令未启动：这个用户已有 {running} 条后台命令在运行，上限是 {_MAX_BACKGROUND_COMMAND_COUNT} 条。每条后台命令都常驻一个进程，"
        "不限条数会占满整台机器的内存，影响所有用户。请先用 process_session(action='list') 查看，用 "
        "process_session(action='stop', session_id=...) 停掉不再需要的；或把多件事写进一个脚本，用一条后台命令运行。",
        error_code="BACKGROUND_COMMAND_LIMIT", effect_outcome="not_started",
        result_envelope={"process": {"status": "not_started", "reason": "background_command_limit",
                                     "running": running, "limit": _MAX_BACKGROUND_COMMAND_COUNT}},
    )


# LLM: 业务创建标记和终态决定副作用结果，不能因异常或清理完成就假装没有启动。
# 函数用途: 将启动失败映射为工具回执，保留原句柄、取消类型和清理是否确认。
def _background_launch_failure(tool_name: str, error: BackgroundLaunchError) -> ToolHandlerOutcome:
    record = error.record
    status = str(record.get("status") or "unknown")
    effect = "unknown"
    if error.cleanup_confirmed:
        effect = "not_started" if not record.get("child_launch_started") else "failed" if status in {"killed", "exited"} else "unknown"
    if effect in {"unknown", "not_started"}:
        status = effect
    code = "CANCELLED" if isinstance(error.cause, ToolCancelled) else "TOOL_OPERATION_OUTCOME_UNKNOWN" if effect == "unknown" else "COMMAND_FAILED"
    payload = {"session_id": record.get("session_id"), "status": status,
               "cleanup_confirmed": error.cleanup_confirmed, "error_type": type(error.cause).__name__}
    if not record.get("revision"):
        payload.pop("session_id", None)
    if error.cleanup_error:
        payload["cleanup_error"] = error.cleanup_error
    reported = "BACKGROUND_LAUNCH_CLEANUP_UNCONFIRMED" if code == "TOOL_OPERATION_OUTCOME_UNKNOWN" else ""
    return ToolHandlerOutcome(tool_name, False, json.dumps(payload, ensure_ascii=False), error_code=code,
                              effect_outcome=effect, result_envelope={"process": payload}, reported_error_code=reported)


# LLM: Guidance explains the stable session handle without claiming port or network readiness.
# It is model context only and never participates in lifecycle or completion decisions.
# 函数用途: 给模型说明后台命令仍运行或已经退出时应该怎样汇报和继续核对。
def _background_session_hint(*, running: bool) -> str:
    if not running:
        return (
            "命令在启动观察期内已经退出；请按 exit_code 和 output_tail 如实汇报，"
            "不要说服务已启动。session_id 只用于追溯这次受管执行。"
        )
    return (
        "命令在启动观察期后仍在后台运行。session_id 是唯一稳定的管理标识；"
        "用 process_session 的 status/wait/list/stop 动作管理，不要猜测或操作系统 PID；"
        "需要结果时用 wait 有界等待，不要运行 sleep 轮询。"
        "也可以用 read_file 读取 output_file 的完整日志。"
        "如果这是网络服务，用 process_session network_status 核对真实监听 PID 和防火墙；"
        "进程仍运行不等于端口已监听，本机监听也不能证明局域网可达。"
    )


# LLM: 未见退出时留下退出探针，准入槽归还后由闸门的后台确证线程在子进程物理退出时归还名额（T7-02）。
# 函数用途: 在前台子进程准入槽释放前根据物理回收结果记录 exit_confirmed；未启动或无 poll 替身视为已确认。
def _record_foreground_lease_exit(lease: object, proc: object | None) -> None:
    record_lease_process_exit(lease, proc)


# LLM: 前台不继承宿主输入；两平台环境擦除准确宿主来源，权限不变；旧 tool 缺降权字段时保持原等待调用形状。
#   S7-3: Windows 宿主流也在最底层 Popen+wait 处接入前台子进程准入闸门（仅 Gateway 托管生效），
#   准入超时原样抛 SubprocessAdmissionTimeout、排队中取消标 not_started，由结果层按未启动上报（T7-09）；
#   退出前按 proc.poll() 标记租约退出确证，未见退出时留探针交闸门后台确证。
# 函数用途: 选择平台执行路径并等待命令完成；管道和重定向由命令自身提供输入，人工交互使用 PTY 会话。
def _run_shell_command(
    tool: ShellTool,
    command: str,
    target: Path,
    timeout: int,
    sandbox_write_roots: tuple[Path, ...] | None,
    sandbox_read_roots: tuple[Path, ...] | None,
    sandbox_protected_paths: tuple[Path, ...] | None,
) -> subprocess.CompletedProcess[str]:
    # G6：POSIX（macOS/Linux）一律经 attempt 沙箱路径（单租户=full_access 档）；
    # Windows 单租户保留宿主 powershell（Attempt 网关不支持该平台，owner-scoped
    # 的 Windows 由沙箱路径 fail-closed）。
    if (
        tool.path_access_policy.owner_scope_root
        or tool.protected_persona_root
        or os.name == "posix"
        or getattr(tool, "_sandbox_exact_read_scope", False)
    ):
        return _run_attempt_sandboxed_shell_command(
            tool,
            command,
            target,
            timeout,
            sandbox_write_roots,
            sandbox_read_roots,
            sandbox_protected_paths,
        )
    if os.name == "nt":
        if getattr(tool, "executor", None) is not None:
            if is_interrupted() or cancellation_requested():
                raise CommandInterruptedError(command)
            _refuse_launch_after_host_deadline(timeout)
            return getattr(tool, "executor", None).run(ShellCommandRequest(command, ["powershell.exe", "-NoProfile", "-Command", command],
                target, timeout, _subprocess_text_env(tool.path_access_policy.owner_scope_root,
                                                    host_credential_env_names=tool.host_credential_env_names,
                                         foreground_admin_full_access=tool.path_access_policy.foreground_admin_full_access)))
        from ..user_space.managed_owner_generation import foreground_admission_owner_key

        owner_key = foreground_admission_owner_key(tool.path_access_policy.owner_scope_root)

        def _check_win_cancelled() -> None:
            if is_interrupted() or cancellation_requested():
                raise CommandInterruptedError(command, not_started=True)

        with global_subprocess_admission().slot(
            owner_key=owner_key,
            kind="shell",
            timeout_seconds=timeout,
            check_cancelled=_check_win_cancelled,
        ) as lease:
            proc = None
            try:
                run_timeout = _run_timeout_after_admission(timeout)
                _refuse_launch_after_host_deadline(timeout)
                popen = spawn_popen if subprocess.Popen is SpawnPopen.__base__ else subprocess.Popen
                proc = popen(
                    ["powershell.exe", "-NoProfile", "-Command", command],
                    cwd=str(target),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=_subprocess_text_env(tool.path_access_policy.owner_scope_root,
                                             host_credential_env_names=tool.host_credential_env_names,
                                                 foreground_admin_full_access=tool.path_access_policy.foreground_admin_full_access),
                    creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
                )
                return _communicate_process(proc, command=command, timeout=run_timeout, host_output_redaction=getattr(tool, "_host_output_redaction", None), **({
                    "demote_after_seconds": getattr(tool, "demote_after_seconds", 0), "demoted_nice": getattr(tool, "demoted_nice", 15),
                } if getattr(tool, "demote_after_seconds", 0) else {}))
            finally:
                _record_foreground_lease_exit(lease, proc)
    raise SandboxUnavailable(
        "SANDBOX_UNAVAILABLE: 当前平台无 attempt 沙箱实现（POSIX 之外仅支持 Windows 单租户宿主路径）"
    )


# LLM: 前台只吃attempt argv；瞬时侧车失败最多裁剪重试三次，无独立pre-exec证据不重放持久挂载；缺降权字段默认禁用，共用原期限/取消/回收，不回退宿主shell。
#   S7-3: 仅在每次单次 spawn+wait 外层申请前台子进程准入名额（不包重试循环），使用剩余期限作为准入超时；
#   准入超时原样抛 SubprocessAdmissionTimeout、排队中取消标 not_started，由结果层按未启动上报（T7-09）；
#   退出前按 proc.poll() 设置 exit_confirmed，未见退出时留探针交闸门后台确证。
# 函数用途: 在 attempt 沙箱内运行非交互命令并等待完成；无显式输入时得到 EOF，而不是白等宿主终端四分钟。
def _run_attempt_sandboxed_shell_command(
    tool: ShellTool,
    command: str,
    target: Path,
    timeout: int,
    sandbox_write_roots: tuple[Path, ...] | None,
    sandbox_read_roots: tuple[Path, ...] | None,
    sandbox_protected_paths: tuple[Path, ...] | None,
) -> subprocess.CompletedProcess[str]:
    from ..user_space.managed_owner_generation import foreground_admission_owner_key

    owner_home = tool.path_access_policy.owner_scope_root
    owner_key = foreground_admission_owner_key(owner_home)
    cred_runtime: _ShellCredentialRuntime | None = getattr(tool, "_credential_runtime", None)
    egress = _sandbox_network_plan(tool)
    try:
        egress.provision_netns()
    except Exception as exc:
        egress.release()
        from ..attempt.netns_egress import NetnsEgressError

        if isinstance(exc, NetnsEgressError):
            raise SandboxUnavailable(f"SANDBOX_UNAVAILABLE: {exc.code}") from exc
        raise
    try:
        exec_arg, use_shell = _sandbox_exec(
            command,
            target,
            owner_home,
            tool.protected_persona_root,
            sandbox_write_roots,
            sandbox_read_roots,
            SandboxWriteProtection(tuple(sandbox_protected_paths or ()), getattr(tool, "_sandbox_forbidden_write_roots", ())),
            host_policy=SandboxHostPolicy(tool.host_private_roots, egress.network_access, tool.host_credential_env_names,
                                          full_access_other_owner_homes=getattr(tool, "full_access_other_owner_homes", "read_only"),
                                          host_exclusive_paths=getattr(tool, 'host_exclusive_paths', ()),
                                          exact_read_scope=getattr(tool, "_sandbox_exact_read_scope", False),
                                          foreground_admin_full_access=tool.path_access_policy.foreground_admin_full_access,
                                          egress_route=egress.route,
                                          netns_egress_plan=egress.effective_netns_plan()),
            credential_file=cred_runtime.cred_file if cred_runtime is not None else None,
            **({"sandbox_factory": getattr(tool, "sandbox_factory", None)} if getattr(tool, "sandbox_factory", None) is not None else {}),
        )
        # 运行预算在首个子进程启动（或执行器首次运行）时起算，bwrap 挂载重试共用同一预算；准入排队不计入。
        deadline = None
        completed = None

        def _check_shell_cancelled() -> None:
            if is_interrupted() or cancellation_requested():
                raise CommandInterruptedError(command, not_started=True)

        for attempt in range(4):
            # 重试只发生在 bwrap 挂载准备失败（命令本身没跑、该次进程已正常退出）之后，所以这里取消时命令都没启动。
            if is_interrupted() or cancellation_requested():
                raise CommandInterruptedError(command, not_started=True)
            if attempt > 0 and cred_runtime is not None:
                cred_runtime.cred_file.rewind()
            remaining = timeout if deadline is None else max(0.0, deadline - time.monotonic())
            if completed is not None and remaining <= 0:
                return completed
            if getattr(tool, "executor", None) is not None:
                if cred_runtime is not None:
                    raise SandboxUnavailable("SANDBOX_UNAVAILABLE: CREDENTIAL_EXECUTOR_UNSUPPORTED")
                if deadline is None:
                    deadline = time.monotonic() + max(0.0, float(timeout))
                _refuse_launch_after_host_deadline(remaining)
                completed = getattr(tool, "executor", None).run(ShellCommandRequest(command, exec_arg, target, remaining,
                    _subprocess_text_env(owner_home, hidden_roots=tool.host_private_roots, sandboxed=True,
                                         host_credential_env_names=tool.host_credential_env_names,
                                             foreground_admin_full_access=tool.path_access_policy.foreground_admin_full_access), use_shell))
            else:
                with global_subprocess_admission().slot(
                    owner_key=owner_key,
                    kind="shell",
                    timeout_seconds=remaining,
                    check_cancelled=_check_shell_cancelled,
                ) as lease:
                    proc = None
                    try:
                        if deadline is None:
                            deadline = time.monotonic() + max(0.0, float(timeout))
                            run_timeout = _run_timeout_after_admission(timeout)
                        else:
                            run_timeout = _run_timeout_after_admission(deadline - time.monotonic())
                        if lease.state == "active" and remaining > 0 and run_timeout <= 0:
                            raise SubprocessAdmissionTimeout("Subprocess admission deadline exhausted before launch")
                        if cred_runtime is not None:
                            _recheck_credential_before_launch(cred_runtime)
                        _refuse_launch_after_host_deadline(remaining)
                        proc = _start_attempt_shell_process(exec_arg, use_shell, target, tool, cred_runtime=cred_runtime)
                        completed = _communicate_process(proc, command=command, timeout=run_timeout, host_output_redaction=getattr(tool, "_host_output_redaction", None), **({
                            "demote_after_seconds": getattr(tool, "demote_after_seconds", 0), "demoted_nice": getattr(tool, "demoted_nice", 15),
                        } if getattr(tool, "demote_after_seconds", 0) else {}))
                    finally:
                        _record_foreground_lease_exit(lease, proc)
            if not use_shell and isinstance(exec_arg, list) and completed.returncode != 0 and not completed.stdout and attempt < 3:
                pruned = prune_transient_bwrap_sidecar_mounts(exec_arg, completed.stderr or '')
                if pruned is not None:
                    exec_arg = pruned
                    continue
            return completed
    finally:
        egress.release()


# LLM: 前台spawn单独采用预建Landlock fd，只传给可信helper并由其exec前关闭；原argv供裁剪重试，保持权限/session/env及错误映射。
# 函数用途: 以关闭stdin和捕获管道的方式启动本次attempt命令。
def _start_attempt_shell_process(
    exec_arg,
    use_shell: bool,
    target: Path,
    tool: ShellTool,
    *,
    cred_runtime: _ShellCredentialRuntime | None = None,
) -> subprocess.Popen:
    from ..attempt.sandbox import adopt_prebuilt_landlock_ruleset

    exec_arg, pass_fds = adopt_prebuilt_landlock_ruleset(exec_arg) if isinstance(exec_arg, list) else (exec_arg, ())
    env = _subprocess_text_env(
        tool.path_access_policy.owner_scope_root,
        hidden_roots=tool.host_private_roots,
        sandboxed=True,
        host_credential_env_names=tool.host_credential_env_names,
        foreground_admin_full_access=tool.path_access_policy.foreground_admin_full_access,
    )
    if cred_runtime is not None:
        if use_shell or not isinstance(exec_arg, list):
            raise SandboxUnavailable("SANDBOX_UNAVAILABLE: CREDENTIAL_SHELL_ARGV_REQUIRED")
        scratch_str = str(cred_runtime.scratch_dir)
        env = {
            **env,
            "MY_AGENT_CREDENTIAL_FILE": str(cred_runtime.cred_file.env_path),
            "TMPDIR": scratch_str,
            "TMP": scratch_str,
            "TEMP": scratch_str,
        }
        pass_fds = tuple(dict.fromkeys((*pass_fds, int(cred_runtime.cred_file.read_fd))))
    # 调用方若已替换标准库构造器，保留该绑定；原生构造器复用统一的 POSIX 派生。
    popen = spawn_popen if subprocess.Popen is SpawnPopen.__base__ else subprocess.Popen
    try:
        return popen(
            exec_arg,
            shell=use_shell,
            cwd=str(target),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            start_new_session=True,
            **({"pass_fds": pass_fds} if pass_fds else {}),
        )
    except OSError as exc:
        raise SandboxUnavailable(f"BWRAP_EXEC_FAILED:{exc}") from exc


@dataclass(frozen=True)
class _ShellCredentialRuntime:
    cred_file: Any
    scratch_dir: Path
    reverify: Callable[[], None]


# 类用途: 携卡命令在名额内、启动前复核凭据与调用权未通过；命令没有启动，原复核错误挂在 __cause__ 上。
class _CredentialRecheckRefused(Exception):
    pass


# LLM: 显式 credential_target 或“命令声明读取 MY_AGENT_CREDENTIAL_FILE 且URL/监控目标唯一命中本空间池”时才解析；
#   每次执行重新解析（轮换零改动）；缺失/歧义在启动前结构化失败，未解密、未启动。
# 函数用途: 为 run_command 解析本次应携带的空间凭据，返回 (credential_ref, facts)、None 或前置失败回执。
def _resolve_shell_space_credential(tool, params, command, context):
    if params.get("credential_ref") is not None or _wants_background(params):
        return None
    from ..user_space.task_credential_groups import resolve_execution_credential
    from ..user_space.task_credential_material import CREDENTIAL_FILE_ENV
    from ..user_space.task_credential_storage import CredentialInputError

    explicit = params.get("credential_target")
    declared = CREDENTIAL_FILE_ENV in command
    if explicit is None and not declared:
        return None
    cred_use = getattr(context, "credential_use", None) if context is not None else None
    if cred_use is None or not callable(getattr(cred_use, "resolve_space_target", None)):
        if explicit is None:
            return None
        return _shell_credential_prestart_error(
            tool.model_spec.name, error_code="CREDENTIAL_NOT_AUTHORIZED", failure_stage="authorization",
            message="当前调用缺少宿主授权凭据上下文，未解析 credential_target、未启动子进程。",
            next_action="请通过标准已授权会话工具链调用 run_command。")
    try:
        selection, facts = resolve_execution_credential(
            cred_use, explicit_target=explicit, texts=(command,), consumption_declared=declared, consumer="shell")
    except CredentialInputError as exc:
        return _shell_credential_prestart_error(
            tool.model_spec.name, error_code=exc.code,
            failure_stage="validation" if exc.code == "TOOL_INVALID_ARGUMENTS" else "authorization",
            message=str(exc), next_action=exc.diagnostic.get("next_action") or exc.diagnostic.get("card_guidance") or str(exc),
            credential_space=exc.diagnostic,
            field_name="credential_target")
    if selection is None:
        return None
    return selection.credential_ref, facts


# LLM: 只补充不含秘密的解析事实并记有界使用轨迹（task/job、ref、origin、结果）；不改变原执行结果。
# 函数用途: 记录一次携卡 run_command 的空间凭据使用。
def _record_shell_credential_use(outcome, params, facts, context):
    telemetry = outcome.result_envelope.get("credential_execution") if isinstance(outcome.result_envelope, dict) else None
    if facts is not None:
        outcome.result_envelope["credential_resolution"] = facts
    cred_use = getattr(context, "credential_use", None) if context is not None else None
    agent = getattr(cred_use, "_agent", None)
    if agent is None or not isinstance(telemetry, dict) or not telemetry.get("effective_credential_ref"):
        return outcome
    from ..user_space.task_credential_verification import record_credential_usage

    with contextlib.suppress(Exception):
        bind = getattr(cred_use, "_bound_run_params", None)
        with (bind() if callable(bind) else contextlib.nullcontext()):
            record_credential_usage(
                agent, credential_ref=telemetry["effective_credential_ref"], origin=telemetry.get("origin", ""),
                outcome=("succeeded" if outcome.ok else "not_started" if outcome.effect_outcome == "not_started" else "failed"),
                consumer="run_command")
    return outcome


# LLM: T7-11：凭据与调用权在排队等名额之前核过一次，等待期间可能被撤销、过期、轮换，任务也可能已失效。
#   每次真正启动（含 bwrap 侧车重试）前都在名额内再核一次；不通过就不启动，交携卡入口按未启动上报。
# 函数用途: 在名额内、启动子进程之前复核携卡命令的凭据与调用权。
def _recheck_credential_before_launch(cred_runtime: _ShellCredentialRuntime) -> None:
    try:
        cred_runtime.reverify()
    except Exception as exc:
        raise _CredentialRecheckRefused("credential recheck refused before launch") from exc


def _shell_credential_prestart_error(
    tool_name: str,
    *,
    error_code: str,
    failure_stage: str,
    message: str,
    next_action: str,
    field_name: str = "",
    credential_ref: str = "",
    credential_space: dict | None = None,
) -> ToolHandlerOutcome:
    from ..user_space.task_credential_material import build_credential_telemetry

    err_payload: dict[str, object] = {
        "error_code": error_code,
        "failure_stage": failure_stage,
        "effect_outcome": "not_started",
        "message": message,
        "next_action": next_action,
    }
    if field_name:
        err_payload["field"] = field_name
    envelope: dict[str, object] = {
        "credential_error": err_payload,
        "credential_execution": build_credential_telemetry(
            credential_ref=credential_ref,
            status_code=error_code,
            failure_stage=failure_stage,
            effect_outcome="not_started",
            fd_closed=True,
            scratch_cleaned=True,
            process_tree_reaped=True,
        ),
        "process": {"status": "not_started", "reason": error_code.lower()},
    }
    if credential_space and credential_space.get("reason"):
        envelope["credential_space"] = {**credential_space, "message": message}
        if credential_space["reason"] in {"target_not_granted", "binding_invalid"}:
            err_payload["credential_space"] = envelope["credential_space"]
    return ToolHandlerOutcome(
        tool_name,
        False,
        json.dumps(err_payload, ensure_ascii=False),
        result_envelope=envelope,
        error_code=error_code,
        effect_outcome="not_started",
        failure_stage=failure_stage,
        next_action=next_action,
    )


def _preflight_credential_shell_sandbox(tool: ShellTool, target: Path) -> None:
    import platform as _platform

    from ..attempt.sandbox import AttemptExecutionSandbox, AttemptSandboxSpec
    from .sandbox import require_bwrap_credential_support

    if os.name != "posix":
        raise SandboxUnavailable("SANDBOX_UNAVAILABLE: CREDENTIAL_POSIX_REQUIRED")
    if getattr(tool, "executor", None) is not None:
        raise SandboxUnavailable("SANDBOX_UNAVAILABLE: CREDENTIAL_CUSTOM_EXECUTOR_UNSUPPORTED")
    sys_name = _platform.system()
    if sys_name not in {"Darwin", "Linux"}:
        raise SandboxUnavailable(f"SANDBOX_UNAVAILABLE: CREDENTIAL_PLATFORM_UNSUPPORTED:{sys_name}")
    owner_text = str(tool.path_access_policy.owner_scope_root or "").strip()
    base = Path(owner_text or target).expanduser().resolve(strict=False)
    spec = AttemptSandboxSpec(
        attempt_view=target,
        staging_root=target,
        shared_workspace=base,
        owner_home=base,
        protected_persona_root=(
            Path(tool.protected_persona_root).expanduser().resolve(strict=False)
            if tool.protected_persona_root
            else None
        ),
        full_access=False,
        network_access=getattr(tool, "_sandbox_network_access", True),
    )
    sbx = (AttemptExecutionSandbox if tool.sandbox_factory is None else tool.sandbox_factory)(spec)
    if getattr(sbx, "supports_credential_file", False) is not True:
        raise SandboxUnavailable("SANDBOX_UNAVAILABLE: CREDENTIAL_SANDBOX_FACTORY_UNPROVEN")
    sbx.require_ready()
    if sys_name == "Linux":
        require_bwrap_credential_support(sbx.spec.bwrap_path)


def _execute_credentialed_shell_command(
    *,
    tool: ShellTool,
    params: dict[str, Any],
    command: str,
    target: Path,
    timeout: int,
    sandbox_roots: _ShellSandboxRoots,
    context: ToolInvocationContext | None,
) -> ToolHandlerOutcome:
    import copy as _copy
    import platform as _platform

    from ..user_space.task_credential_material import (
        build_credential_telemetry,
        classify_credential_exception,
        credential_file_for_child,
        credential_scratch_dir,
        credential_scratch_parent,
        credential_staging_root,
    )
    from .host_output_redaction import redact_host_tool_outcome

    cred_ref = str(params.get("credential_ref") or "")
    tool_call_id = str(params.get("__tool_call_id") or "")
    run_scope = params.get("__run_scope") if isinstance(params.get("__run_scope"), dict) else {}
    req_id = str((run_scope or {}).get("request_id") or (run_scope or {}).get("run_id") or "")

    if is_interrupted() or cancellation_requested():
        return _shell_credential_prestart_error(
            tool.model_spec.name,
            error_code="CANCELLED",
            failure_stage="runtime_gate",
            message="任务已取消，携卡命令未解密且未启动。",
            next_action="停止派发新命令并保留已有结构化结果。",
            credential_ref=cred_ref,
        )
    if context is None or context.credential_use is None:
        return _shell_credential_prestart_error(
            tool.model_spec.name,
            error_code="CREDENTIAL_NOT_AUTHORIZED",
            failure_stage="authorization",
            message="当前调用缺少宿主授权凭据上下文，拒绝在未受控入口解密凭据。",
            next_action="请通过标准已授权会话工具链调用 run_command，禁止直接构造未授权处理器调用。",
            credential_ref=cred_ref,
        )
    try:
        if callable(context.execution_authority_check):
            context.execution_authority_check()
        _preflight_credential_shell_sandbox(tool, target)
    except BaseException as pre_exc:
        if isinstance(pre_exc, (KeyboardInterrupt, SystemExit)):
            raise
        if is_interrupted() or cancellation_requested():
            return _shell_credential_prestart_error(
                tool.model_spec.name,
                error_code="CANCELLED",
                failure_stage="runtime_gate",
                message="任务已取消，携卡命令未解密且未启动。",
                next_action="停止派发新命令并保留已有结构化结果。",
                credential_ref=cred_ref,
            )
        classified = classify_credential_exception(
            pre_exc,
            tool_name=tool.model_spec.name,
            credential_ref=cred_ref,
            default_stage="runtime_gate",
            effect_outcome="not_started",
        )
        return _shell_credential_prestart_error(
            tool.model_spec.name,
            error_code=classified["error_code"],
            failure_stage=classified["failure_stage"],
            message=classified["message"],
            next_action=classified["next_action"],
            credential_ref=cred_ref,
        )

    cred_use = context.credential_use
    try:
        cm = cred_use(cred_ref, consumer="shell")
        material_stack = contextlib.ExitStack()
        material = material_stack.enter_context(cm)
    except BaseException as auth_exc:
        if isinstance(auth_exc, (KeyboardInterrupt, SystemExit)):
            raise
        from ..user_space.task_credential_storage import CredentialInputError

        classified = classify_credential_exception(
            auth_exc,
            tool_name=tool.model_spec.name,
            credential_ref=cred_ref,
            default_stage="authorization",
            effect_outcome="not_started",
        )
        return _shell_credential_prestart_error(
            tool.model_spec.name,
            error_code=classified["error_code"],
            failure_stage=classified["failure_stage"],
            message=classified["message"],
            next_action=classified["next_action"],
            credential_ref=cred_ref,
            credential_space=auth_exc.diagnostic if isinstance(auth_exc, CredentialInputError) else None,
        )

    sandbox_write_roots, sandbox_read_roots, sandbox_protected_paths = sandbox_roots
    fd_closed = False
    scratch_cleaned = False
    entered_execution = False
    inside_scratch_body = False
    outcome: ToolHandlerOutcome | None = None
    cred_file_ref: Any = None
    scratch_state_ref: dict[str, bool] | None = None
    post_exec_exc: BaseException | None = None
    try:
        with material_stack:
            with credential_scratch_dir() as (cred_scratch, scratch_state):
                scratch_state_ref = scratch_state
                inside_scratch_body = True
                with credential_file_for_child(material, sandbox_backend=_platform.system()) as cred_file:
                    cred_file_ref = cred_file
                    def _reverify_before_retry() -> None:
                        if callable(context.execution_authority_check):
                            context.execution_authority_check()
                        verify_fn = getattr(cred_use, "verify_execution_current", None)
                        if callable(verify_fn):
                            verify_fn(
                                credential_ref=str(getattr(material, "credential_ref", "") or cred_ref),
                                expected_generation=int(getattr(material, "generation", 1)),
                            )

                    cred_tool = _copy.copy(tool)
                    cred_tool._host_output_redaction = getattr(cred_use, "redaction", getattr(tool, "_host_output_redaction", None))
                    cred_tool.path_access_policy = replace(cred_tool.path_access_policy, foreground_admin_full_access=False)
                    cred_tool.host_exclusive_paths = tuple(
                        dict.fromkeys((*cred_tool.host_exclusive_paths, credential_staging_root()))
                    )
                    cred_tool.host_private_roots = tuple(
                        dict.fromkeys((*cred_tool.host_private_roots, str(credential_scratch_parent())))
                    )
                    cred_tool._credential_runtime = _ShellCredentialRuntime(
                        cred_file=cred_file,
                        scratch_dir=cred_scratch,
                        reverify=_reverify_before_retry,
                    )
                    ro_inputs = tuple(
                        dict.fromkeys(
                            Path(p).expanduser().resolve(strict=False)
                            for p in (
                                target,
                                tool.workspace_root,
                                *(tool.workspace_roots or ()),
                                *(sandbox_read_roots or ()),
                                *(sandbox_write_roots or ()),
                            )
                        )
                    )
                    entered_execution = True
                    outcome = _execute_with_artifact_protection(
                        _ShellArtifactExecutionRequest(
                            tool=cred_tool,
                            command=command,
                            target=target,
                            timeout=timeout,
                            sandbox_roots=((cred_scratch,), ro_inputs, sandbox_protected_paths),
                            effective_access_mode=_effective_access_mode(
                                cred_tool.access_mode,
                                params.get("__access_mode"),
                            ),
                            artifact_registry_root=(
                                Path(params["__artifact_registry_root"])
                                if params.get("__artifact_registry_root")
                                else cred_tool.workspace_root
                            ),
                            run_scope=params.get("__run_scope"),
                            tool_call_id=tool_call_id,
                            operation_id=str(params.get("__operation_id") or ""),
                            operation_managed=params.get("__operation_managed") is True,
                            task_records=str(params.get("__sandbox_task_records") or ""),
                        )
                    )
                fd_closed = bool(cred_file.fd_closed)
                inside_scratch_body = False
            scratch_cleaned = bool(scratch_state.get("scratch_cleaned", False))
    except BaseException as run_exc:
        if isinstance(run_exc, (KeyboardInterrupt, SystemExit)):
            raise
        # T7-11：名额内启动前复核未通过时命令没有启动，按未启动的凭据错误上报，而不是"结果未知"。
        refused = run_exc.__cause__ if isinstance(run_exc, _CredentialRecheckRefused) else None
        if refused is not None or (not entered_execution and outcome is None):
            classified = classify_credential_exception(
                refused if refused is not None else run_exc,
                tool_name=tool.model_spec.name,
                credential_ref=cred_ref,
                default_stage="runtime_gate",
                effect_outcome="not_started",
            )
            return _shell_credential_prestart_error(
                tool.model_spec.name,
                error_code=classified["error_code"],
                failure_stage=classified["failure_stage"],
                message=classified["message"],
                next_action=classified["next_action"],
                credential_ref=cred_ref,
            )
        post_exec_exc = run_exc
        if not fd_closed and cred_file_ref is not None:
            fd_closed = bool(cred_file_ref.fd_closed)
        if inside_scratch_body and not scratch_cleaned and scratch_state_ref is not None:
            scratch_cleaned = bool(scratch_state_ref.get("scratch_cleaned", False))
        if outcome is not None:
            logger.warning(
                "credentialed shell post-execution cleanup failed (%s)",
                type(run_exc).__name__,
            )

    if outcome is None:
        reason_name = type(post_exec_exc).__name__ if post_exec_exc is not None else "missing_outcome"
        err_payload: dict[str, object] = {
            "error_code": "TOOL_OPERATION_OUTCOME_UNKNOWN",
            "failure_stage": "execution",
            "effect_outcome": "unknown",
            "message": (
                f"携卡子进程已进入执行阶段，但宿主未取得确定结果（{reason_name}），"
                "外部登录或业务请求是否已生效未知；请先核实远端状态，禁止盲目自动重放。"
            ),
            "next_action": (
                "携卡子进程可能已发出请求，结果状态未知；请先通过只读查询核实远端业务状态，不要原样盲目重跑非幂等命令。"
            ),
        }
        outcome = ToolHandlerOutcome(
            tool.model_spec.name,
            False,
            json.dumps(err_payload, ensure_ascii=False),
            result_envelope={
                "credential_error": err_payload,
                "process": {
                    "status": "unknown",
                    "reason": reason_name,
                    "cleanup_confirmed": False,
                },
            },
            error_code="TOOL_OPERATION_OUTCOME_UNKNOWN",
            effect_outcome="unknown",
            failure_stage="execution",
            next_action=str(err_payload["next_action"]),
        )

    active_redaction = getattr(cred_use, "redaction", None)
    if active_redaction is not None:
        outcome = redact_host_tool_outcome(
            outcome,
            snapshot=active_redaction.snapshot,
            force_default=active_redaction.force_default,
        )
    process_facts = outcome.result_envelope.get("process")
    reaped = not (isinstance(process_facts, dict) and process_facts.get("cleanup_confirmed") is False)
    if not outcome.ok:
        if not outcome.failure_stage:
            outcome.failure_stage = "runtime_gate" if outcome.effect_outcome == "not_started" else "execution"
        if not outcome.next_action:
            outcome.next_action = (
                "携卡命令未启动，外部请求未发出；请修正隔离或参数问题后再试。"
                if outcome.effect_outcome == "not_started"
                else "携卡子进程已启动并结束（或超时中止），登录或业务请求可能已发出；请先根据已净化输出核实远端状态，禁止盲目重放非幂等 POST 请求。"
            )
    outcome.result_envelope["credential_execution"] = build_credential_telemetry(
        request_id=req_id,
        call_id=tool_call_id,
        credential_ref=cred_ref,
        effective_credential_ref=str(getattr(material, "credential_ref", "") or cred_ref),
        generation=int(getattr(material, "generation", 1)),
        access_scope=str(getattr(material, "access_scope", "") or ""),
        origin=str(getattr(material, "origin", "") or ""),
        status_code="OK" if outcome.ok else str(outcome.error_code or "COMMAND_FAILED"),
        failure_stage="" if outcome.ok else str(outcome.failure_stage or "execution"),
        effect_outcome="succeeded" if outcome.ok else str(outcome.effect_outcome or "failed"),
        fd_closed=fd_closed,
        scratch_cleaned=scratch_cleaned,
        process_tree_reaped=reaped,
    )
    return outcome
