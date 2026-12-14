# LLM: 本模块是 prompt queue 到本地/Gateway 执行路径的唯一 TUI worker；所有用户可见状态必须经 TuiRuntime typed event 发布。
# 模块用途: 串行消费聊天任务、维护运行快照、汇总回合终态并更新会话历史。

from __future__ import annotations

import queue
import time
from dataclasses import dataclass, field
from typing import Any

from .chat_style import CHAT_RESPONSE_STYLE_INJECT
from .history import ConversationTurn, append_conversation_turn, chat_history_max_turns
from .tui_runtime import TuiRuntime, TuiTurnEventAdapter, TuiTurnSummary


# LLM: worker 与 UI 共用 queue/history/control refs；direct local_run_ref 只保存本 job 的控制句柄。
# 类用途: 汇总后台 worker 执行聊天任务需要的共享依赖。
@dataclass
class TuiWorkerConfig:
    jobs: Any
    state_lock: Any
    is_running_ref: list
    pending_jobs_ref: list
    running_prompt_ref: list
    running_request_id_ref: list
    running_started_at_ref: list
    agent: Any
    args: Any
    paths: Any
    use_gateway: bool
    conversation_history: list[tuple[str, str]]
    history_lock: Any
    build_history_context: Any
    assistant_outputs: list[str]
    last_token_estimate_ref: list
    stop_event: Any
    current_session_id: str = ""
    tui_runtime: Any | None = None
    local_run_ref: list = field(default_factory=lambda: [None])

    # LLM: 注册原worker内存历史的同一引用，不另建历史源；reset只清会话上下文，不取消工作。
    # 函数用途: 让Direct/new可以立即清空下一轮会读取的历史。
    def __post_init__(self):
        if self.tui_runtime is not None:
            self.tui_runtime.bind_conversation_history(self.conversation_history, self.history_lock, self.assistant_outputs)


# LLM: WorkerPathContext 把一个 job 与唯一 turn adapter 绑定；两条执行路径不得自行创建或 finalize adapter。
# 类用途: 向本地或 Gateway 路径传递回合依赖和注入内容。
@dataclass(frozen=True)
class WorkerPathContext:
    cfg: TuiWorkerConfig
    job: Any
    turn_inject: list[str]
    turn_adapter: TuiTurnEventAdapter


# LLM: Gateway 只发布 durable turn id；direct 在同一锁内发布消息和独立句柄，真实身份等待 core 回调。
# 函数用途: 标记聊天任务开始运行，并在 Gateway 提交完成前把精确回合 ID 保持为空。
def _tui_update_running_state(cfg: TuiWorkerConfig, job: Any) -> None:
    with cfg.state_lock:
        cfg.pending_jobs_ref[0] = max(0, int(cfg.pending_jobs_ref[0]) - 1)
        cfg.is_running_ref[0] = True
        cfg.running_prompt_ref[0] = job.user
        cfg.running_request_id_ref[0] = (
            str(getattr(job, "gateway_request_id", "") or "")
            if cfg.use_gateway
            else job.request_id
        )
        cfg.running_started_at_ref[0] = time.perf_counter()
        if not cfg.use_gateway:
            from ...agent.conversation.local_run_control import LocalRunControl

            cfg.local_run_ref[0] = LocalRunControl(job.request_id)


# LLM: cleanup 只登记最终正文并复位 worker refs；回合显示终态必须在调用它之前由 runtime 完成。
# 函数用途: 保存助手回复/会话历史、复位运行状态并确认队列任务完成。
def _tui_cleanup_after_job(
    cfg: TuiWorkerConfig,
    job: Any,
    agent_response_text: str,
    response_recorded: bool,
) -> None:
    try:
        if agent_response_text:
            if not response_recorded:
                runtime = getattr(cfg, "tui_runtime", None)
                if isinstance(runtime, TuiRuntime):
                    with runtime._lock:
                        cfg.assistant_outputs.append(agent_response_text)
                        limit = max(1, int(runtime.store.reducer.max_stable_blocks))
                        overflow = max(0, len(cfg.assistant_outputs) - limit)
                        if overflow > 0:
                            del cfg.assistant_outputs[:overflow]
                            runtime._assistant_reply_first_number += overflow
                else:
                    cfg.assistant_outputs.append(agent_response_text)
            append_conversation_turn(
                cfg.conversation_history,
                cfg.history_lock,
                ConversationTurn(job.user, agent_response_text),
                max_turns=chat_history_max_turns(cfg.agent.config),
            )
    finally:
        try:
            _reset_worker_refs(cfg)
        finally:
            cfg.jobs.task_done()


# LLM: reset 先结束旧句柄再清运行 refs；不会结算执行权或清理独立资源，不触碰下一条 job。
# 函数用途: 把 worker 快照恢复为空闲状态。
def _reset_worker_refs(cfg: TuiWorkerConfig) -> None:
    with cfg.state_lock:
        if cfg.local_run_ref[0] is not None:
            cfg.local_run_ref[0].finish()
        cfg.local_run_ref[0] = None
        cfg.is_running_ref[0] = False
        cfg.running_prompt_ref[0] = ""
        cfg.running_request_id_ref[0] = ""
        cfg.running_started_at_ref[0] = 0.0


# LLM: path只由use_gateway选择；线程内console绑定原adapter，两条路径仍返回同一text/recorded/summary合同。
# 函数用途: 组装本轮注入并执行本地或 Gateway 聊天路径。
def _tui_process_job(
    cfg: TuiWorkerConfig,
    job: Any,
    turn_adapter: TuiTurnEventAdapter,
) -> tuple[str, bool, TuiTurnSummary]:
    path_ctx = WorkerPathContext(
        cfg=cfg,
        job=job,
        turn_inject=_worker_turn_inject(cfg, job),
        turn_adapter=turn_adapter,
    )
    with _required_runtime(cfg).turn_console_output(turn_adapter):
        if cfg.use_gateway:
            # Gateway薄客户端不能提前加载本地agent/model/tool服务。
            from .tui_worker_paths import _worker_gateway_path

            return _worker_gateway_path(path_ctx)
        from .tui_worker_local import _worker_local_path

        return _worker_local_path(path_ctx)


# LLM: Gateway 已从 ConversationStore 读取同一 thread 的权威历史，客户端不得再次注入内存副本；direct 路径才使用本进程历史上下文。
# 函数用途: 按明确执行路径决定本轮是否需要附加 CLI 内存历史。
def _worker_history_context(cfg: TuiWorkerConfig) -> str:
    return "" if cfg.use_gateway else str(cfg.build_history_context() or "")


def _worker_turn_inject(cfg: TuiWorkerConfig, job: Any) -> list[str]:
    # 新任务由实际执行模型的一端展开样式；旧快照保留原来的注入次序。
    if getattr(job, "cli_chat_style", False) is True:
        inject_complete = cfg.use_gateway
    else:
        inject_complete = bool(getattr(job, "inject_complete", False))
    return _build_turn_inject(job.inject, _worker_history_context(cfg), inject_complete=inject_complete)


# LLM: style 注入与 history context 各追加一次且次序固定；不得把 UI 文案注入模型来控制显示状态。
# 函数用途: 构造当前模型回合的附加上下文。
def _build_turn_inject(
    job_inject: list[str],
    history_ctx: str,
    *,
    inject_complete: bool = False,
) -> list[str]:
    turn_inject = list(job_inject)
    if not inject_complete:
        turn_inject.append(CHAT_RESPONSE_STYLE_INJECT)
    if history_ctx:
        turn_inject.append(history_ctx)
    return turn_inject


# LLM: 新请求先 durable submit；已有 exact Gateway job 不再次入队，但同样登记本页显示去重，不据此取得执行权。
# 函数用途: 在发布运行快照前准备真实请求编号，避免已接回的请求被通知与本地流重复显示。
def _tui_prepare_gateway_job(cfg: TuiWorkerConfig, job: Any) -> None:
    if not cfg.use_gateway:
        return
    if request_id := str(getattr(job, "gateway_request_id", "") or "").strip():
        register = getattr(getattr(cfg, "tui_runtime", None), "register_gateway_request", None)
        if callable(register):
            register(request_id)
        return
    from .tui_worker_paths import _submit_new_gateway_job

    _submit_new_gateway_job(cfg, job, _worker_turn_inject(cfg, job))


# LLM: 每个 dequeue 精确 begin/finalize 一次；Gateway 观察退出/运输超时只记 unknown，本地确认中断才收口。
# show-prompt 在 begin 声明延迟回答，其余轮仍逐 token 显示。
# stop_event 只在任务之间检查，不能唤醒空闲的 get()；退出还必须调用 jobs.shutdown()。
# 函数用途: 后台循环串行处理聊天任务，必要时保证完整 prompt 先于最终回答显示。
def _tui_worker_body(cfg: TuiWorkerConfig) -> None:
    from ...agent.gateway_parts.request_http_client import (
        GatewayAskSubmissionRejected,
        GatewayAskSubmissionUnconfirmed,
    )
    from .tui_worker_paths import _ConfirmationDenied, _recheck_submission, _rejection_reason

    runtime = _required_runtime(cfg)
    while not cfg.stop_event.is_set():
        try:
            job = cfg.jobs.get()
        except queue.ShutDown:
            return
        prepare_error: Exception | None = None
        try:
            _tui_prepare_gateway_job(cfg, job)
        except Exception as exc:  # noqa: BLE001 - submission failure still closes this queued turn.
            prepare_error = exc
        _tui_update_running_state(cfg, job)
        reserved = isinstance(prepare_error, (GatewayAskSubmissionRejected, GatewayAskSubmissionUnconfirmed, _ConfirmationDenied))
        with runtime._lock:
            generation = runtime.conversation_reset_generation
            turn_adapter = runtime.begin_turn(
                job.request_id,
                task_progress_generation_id=(
                    str(getattr(job, "gateway_request_id", "") or "").strip()
                    or (prepare_error.request_id if reserved else "")
                    or job.request_id
                ),
                defer_assistant_display=bool(getattr(job, "show_prompt", False)),
            )
        agent_response_text = ""
        response_recorded = False
        summary = TuiTurnSummary(ok=False, error="TUI worker did not produce a result")
        try:
            if isinstance(prepare_error, GatewayAskSubmissionUnconfirmed):
                _recheck_submission(cfg, job, prepare_error)
            elif prepare_error is not None:
                raise prepare_error
            agent_response_text, response_recorded, summary = _tui_process_job(
                cfg,
                job,
                turn_adapter,
            )
        except _ConfirmationDenied as exc:
            summary = TuiTurnSummary(ok=False, error=str(exc))
        except GatewayAskSubmissionRejected as exc:
            summary = TuiTurnSummary(ok=False, error=_rejection_reason(exc))
        except InterruptedError:
            remote = bool(getattr(cfg, "use_gateway", False))
            summary = TuiTurnSummary(ok=False, interrupted=not remote, outcome_unknown=remote)
        except TimeoutError as exc:
            detail = str(exc).strip() or f"请求等待超时（{type(exc).__name__}）"
            summary = TuiTurnSummary(ok=False, error=detail, outcome_unknown=bool(getattr(cfg, "use_gateway", False)))
        except Exception as exc:  # noqa: BLE001 worker 必须把任意执行异常收口为 typed failed turn
            from ...agent.common.log_redaction import redact_sensitive_text

            errno_part = f" errno={exc.errno}" if isinstance(exc, OSError) and exc.errno is not None else ""
            raw = redact_sensitive_text(str(exc)).strip()
            empty_oserror = isinstance(exc, OSError) and not (exc.strerror or "").strip()
            detail = "" if empty_oserror else raw
            if exc is prepare_error and cfg.use_gateway and isinstance(exc, PermissionError):
                detail = "没有权限发送这条消息，系统没有接收。"
            elif exc is prepare_error and cfg.use_gateway and isinstance(exc, ConnectionError):
                detail = "暂时连不上服务，这条消息没有送达。"
            elif not detail:
                detail = f"执行异常（{type(exc).__name__}{errno_part}），请稍后重试或查看运行日志。"
            summary = TuiTurnSummary(ok=False, error=detail)
        finally:
            try:
                runtime.complete_turn(job.request_id, summary)
            finally:
                # 与reset共锁检查并追加，不能在检查通过后又把旧正文写入新历史。
                with runtime._lock:
                    if generation != runtime.conversation_reset_generation:
                        agent_response_text = ""
                    _tui_cleanup_after_job(cfg, job, agent_response_text, response_recorded)


# LLM: runtime 缺失说明组装错误，禁止新建第二 store 或回退 stdout worker。
# 函数用途: 校验 worker 使用的 TuiRuntime。
def _required_runtime(cfg: TuiWorkerConfig) -> TuiRuntime:
    if not isinstance(cfg.tui_runtime, TuiRuntime):
        raise TypeError("TuiWorkerConfig.tui_runtime must be TuiRuntime")
    return cfg.tui_runtime


__all__ = [
    "TuiWorkerConfig",
    "WorkerPathContext",
    "_tui_prepare_gateway_job",
    "_tui_worker_body",
]
