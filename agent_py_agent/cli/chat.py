

from __future__ import annotations

import os
import queue
import sys
import threading

# Public symbols used by chat CLI tests and helpers. Import the renderer leaf directly; importing
# chat_parts.__init__ would eagerly load Gateway adapters and duplicate the TUI/plain runtime.
from .chat_parts.renderer import (
    COLLAPSE_PREVIEW_CHARS as COLLAPSE_PREVIEW_CHARS,
)
from .chat_parts.renderer import (
    COLLAPSE_PREVIEW_LINE_COUNT as COLLAPSE_PREVIEW_LINE_COUNT,
)
from .chat_parts.renderer import (
    collapse_response_text as collapse_response_text,
)
from .chat_parts.renderer import (
    progress_bar as progress_bar,
)
from .chat_parts.renderer import (
    startup_banner as startup_banner,
)
from .chat_parts.renderer import (
    terminal_rule as terminal_rule,
)

# LLM: Keep module import lightweight. Every helper below preserves the former public patch point
# while importing its implementation only when that path is actually used.
# 模块用途: 编排聊天会话；Gateway TUI 使用轻量客户端快速首屏，普通终端和 direct 模式仍按需
# 加载完整智能体。

PLAIN_CHAT_PROMPT = "user> "

# Chat response style injected into CLI sessions.
_CHAT_RESPONSE_STYLE_INJECT = (
    "这是 CLI 聊天界面。回答风格要求："
    "1. 不要用模板化欢迎词；"
    "2. 不要在结尾主动列出'你可以问我这三个问题'这类建议问题；"
    "3. 直接围绕用户当前输入回答，除非用户要求，否则不要做教学式铺垫；"
    "4. 除非用户明确要求，不要先介绍你会什么、不要先列能力清单；"
    "5. 默认优先用简短自然语言回答，不要动不动列 1、2、3。"
)


# LLM: Tests and non-interactive commands may patch this public function. The structured marker is
# set only after TTY/gateway routing is decided and never from natural-language input.
# 函数用途: 按聊天入口类型创建轻量 Gateway 客户端或完整智能体。
def make_agent(args):
    if getattr(args, "_gateway_client_mode", False) is True:
        from .chat_client_context import make_gateway_chat_client

        return make_gateway_chat_client(args)
    from .common import make_agent as _make_agent

    return _make_agent(args)


# LLM: Lazy wrapper preserves the historic chat module symbol without importing Gateway runtime
# during CLI argument parsing or the immediate boot frame.
# 函数用途: 根据轻量客户端或完整智能体计算 Gateway 文件协议路径。
def gateway_paths(agent):
    from ..agent.gateway_parts.paths import gateway_paths as _gateway_paths

    return _gateway_paths(agent)


# LLM: Status rendering remains owned by gateway_parts; this wrapper is compatibility-only.
# 函数用途: 按需加载并展示 Gateway 状态。
def render_gateway_status(agent, paths):
    from ..agent.gateway_parts.status_rendering import render_gateway_status as _render

    return _render(agent, paths)


# LLM: Readiness remains the canonical monotonic Gateway wait; wrapper keeps startup imports small.
# 函数用途: 按需等待 Gateway 在限定时间内就绪。
def wait_for_gateway_running(paths, timeout: float = 3.0):
    from ..agent.gateway_parts.status_rendering import wait_for_gateway_running as _wait

    return _wait(paths, timeout=timeout)


# LLM: Factory-shaped compatibility symbol allows existing tests to patch SessionManager while
# avoiding session/runtime-error imports before the TUI route is selected.
# 函数用途: 按需创建当前配置对应的会话管理器。
def SessionManager(config):  # noqa: N802 - compatibility with the former imported class
    from ..agent.session.manager import SessionManager as _SessionManager

    return _SessionManager(config)


# LLM: History helpers stay canonical in chat_parts.history and are loaded only after client setup.
# 函数用途: 按配置构造本地 direct 模式的最近对话上下文。
def build_history_context(
    conversation_history: list[tuple[str, str]],
    history_lock: threading.Lock,
    *,
    max_turns: int = 20,
    assistant_preview_chars: int = 500,
) -> str:
    from .chat_parts.history import build_history_context as _build

    return _build(
        conversation_history,
        history_lock,
        max_turns=max_turns,
        assistant_preview_chars=assistant_preview_chars,
    )


# LLM: Compatibility wrapper for config-derived history limits.
# 函数用途: 读取当前聊天最多保留多少轮历史。
def chat_history_max_turns(config) -> int:
    from .chat_parts.history import chat_history_max_turns as _limit

    return _limit(config)


# LLM: 兼容包装；预览字数自参数减量第 3 批起是 chat_parts.history 的常量，不再读配置。
# 函数用途: 读取历史上下文中助手回复的最大预览字符数。
def chat_assistant_preview_chars() -> int:
    from .chat_parts.history import chat_assistant_preview_chars as _limit

    return _limit()


# LLM: Explicit resume alone loads the ConversationStore history projection; new sessions skip it.
# 函数用途: 按需恢复指定 Gateway 会话的完整问答历史。
def load_gateway_chat_history(
    agent: object,
    session_id: str,
    *,
    max_turns: int,
):
    from .chat_parts.history import load_gateway_chat_history as _load

    return _load(agent, session_id, max_turns=max_turns)


# LLM: Plain and TUI runners stay patchable at this module boundary for focused tests.
# 函数用途: 按需加载并运行普通终端聊天循环。
def run_plain(config):
    from .chat_parts.plain import run_plain as _run_plain

    return _run_plain(config)


# LLM: TUI imports occur only after lightweight config/session setup and remain on the main thread.
# 函数用途: 按需加载并运行 prompt_toolkit 全屏聊天界面。
def run_tui(*, params):
    from .chat_parts.tui import run_tui as _run_tui

    return _run_tui(params=params)


# LLM: Full-agent close semantics retain the canonical memory API; lightweight clients use the
# Gateway lifecycle contract in _request_chat_session_close instead.
# 函数用途: 为完整智能体的会话关闭登记一次 best-effort 记忆策展请求。
def request_memory_curator_for_session_best_effort(agent, *, event: str) -> bool:
    from ..agent.memory_api import request_memory_curator_for_session_best_effort as _request

    return _request(agent, event=event)


# LLM: Preserve the common CLI helper without importing SimpleAgent at chat module load time.
# 函数用途: 读取命令参数中是否临时覆盖恢复上下文开关。
def resume_context_override(args) -> bool | None:
    return getattr(args, "resume_context", None)


def _setup_session(args, session_manager) -> str:
    """入口会话选择(双席 seq1968 技术项): 所有显式指定 session 的入口对
    不存在/跨用户 ID fail-closed——显式指定且不可恢复 → 返回 "" 表示失败
    (cmd_chat 据此退出非 0), 绝不静默创建新会话; 未指定才创建新随机会话。"""
    if hasattr(args, "session_id") and args.session_id:
        session = session_manager.load_session(args.session_id)
        if session is None:
            print(
                f"会话 {args.session_id} 不存在; 显式指定会话必须已存在"
                f"(不带 --session-id 启动会创建新会话)",
                file=sys.stderr,
            )
            return ""
        current_user = str(
            getattr(getattr(session_manager, "config", None), "user_id", "") or ""
        )
        if current_user and session.user_id and session.user_id != current_user:
            print(
                f"会话 {args.session_id} 属于其他用户({session.user_id}), 无权恢复",
                file=sys.stderr,
            )
            return ""
        session_manager.touch_session(session.session_id, channel="chat")
        print(f"已恢复会话: {session.session_id}")
        return session.session_id
    session = session_manager.create_session(channel="chat")
    print(f"新会话: {session.session_id}")
    return session.session_id


class ChatQueueFull(queue.Full):
    code = "CHAT_QUEUE_FULL"
    side_effects = "not_started"

    def __init__(self, *, oversized=False):
        advice = "请缩短正文或减少附件后重新发送。" if oversized else "请等一条任务开始执行后重新发送。"
        super().__init__(f"{self.code}：本地聊天队列容量不足，本条消息未入队。{advice}")


def _chat_item_size(value):
    size = sys.getsizeof(value)
    if isinstance(value, dict):
        return size + sum(_chat_item_size(key) + _chat_item_size(item) for key, item in value.items())
    if isinstance(value, (tuple, list)):
        return size + sum(map(_chat_item_size, value))
    return size


class _ChatJobQueue(queue.Queue):
    """使用原 Queue 的出队和取回合同，字节账只保留有界的排队项。"""

    def __init__(self, *, maxsize=32, max_bytes=4 << 20):
        super().__init__(maxsize)
        self.max_bytes = max_bytes
        self._sizes = {}

    def put(self, job, block=True, timeout=None):
        self.put_with_receipt(job)

    def put_with_receipt(self, job, receipt=None):
        size = sys.getsizeof(job) + sum(_chat_item_size(getattr(job, name)) for name in job.__slots__)
        if size > self.max_bytes:
            raise ChatQueueFull(oversized=True)
        with self.not_full:
            # 原取回入口可在同一 mutex 内删任意作业；从仍在队中的至多 maxsize 条重算。
            self._sizes = {id(item): self._sizes[id(item)] for item in self.queue}
            if len(self.queue) >= self.maxsize or sum(self._sizes[id(item)] for item in self.queue) + size > self.max_bytes:
                raise ChatQueueFull()
            if receipt is not None:
                receipt()
            self._sizes[id(job)] = size
            self._put(job)
            self.unfinished_tasks += 1
            self.not_empty.notify()


def _init_chat_state(agent):
    conversation_history: list[tuple[str, str]] = []
    history_lock = threading.Lock()
    state = dict(
        conversation_history=conversation_history,
        history_lock=history_lock,
        jobs=_ChatJobQueue(),
        state_lock=threading.Lock(),
        is_running=False,
        pending_jobs=0,
        shutting_down=False,
        running_prompt="",
        running_request_id="",
        running_started_at=0.0,
        last_token_estimate=0,
    )

    def _build_history_context() -> str:
        return build_history_context(
            conversation_history,
            history_lock,
            max_turns=chat_history_max_turns(agent.config),
            assistant_preview_chars=chat_assistant_preview_chars(),
        )

    return state, _build_history_context


def _has_prompt_toolkit() -> bool:
    try:
        from prompt_toolkit import PromptSession
        return PromptSession is not None and sys.stdin.isatty() and sys.stdout.isatty()
    except ImportError:
        return False


# 参数减量第 3 批：chat 默认带入的记忆条数不再是配置项，--memory-limit 仍优先。
_CLI_CHAT_MEMORY_COUNT = 5


# 函数用途: 没给 --memory-limit 时补上代码默认条数。
def _ensure_chat_memory_limit(args) -> None:
    if getattr(args, "memory_limit", None) is None:
        args.memory_limit = _CLI_CHAT_MEMORY_COUNT


# LLM: Only canonical chat/local-agent bindings can identify a recoverable session; read failures are fail-closed and never fall back to request text.
# 函数用途: 从当前 Agent 的持久会话库按精确通道绑定读取 thread。
def _find_session_recovery_thread(agent, session_id: str, *, store=None):
    from ..agent.conversation.channels import LOCAL_AGENT_USER_ID, LOCAL_CHAT_CHANNEL

    if store is None:
        store = getattr(agent, "conversation_store", None)
    resolver = getattr(getattr(store, "threads", None), "resolve_report", None)
    if not callable(resolver):
        return None
    try:
        thread, error = resolver(
            channel=LOCAL_CHAT_CHANNEL,
            channel_conversation_id=session_id,
            channel_user_id=LOCAL_AGENT_USER_ID,
        )
    except Exception:
        return None
    return thread if error is None else None


# LLM: Rebuild is authorized only by exact binding and the same frozen owner identity and home; missing legacy facts remain denied.
# 函数用途: 校验 thread 绑定和 owner 身份，避免跨用户恢复。
def _session_thread_matches_owner(agent, session_id: str, thread) -> bool:
    from pathlib import Path

    from ..agent.conversation.channels import LOCAL_AGENT_USER_ID, LOCAL_CHAT_CHANNEL

    owner = getattr(agent, "home_paths", None)
    owner_id = str(getattr(owner, "owner_id", "") or "").strip()
    owner_home = str(getattr(owner, "owner_home_dir", "") or "").strip()
    bindings = getattr(thread, "channel_bindings", ())
    if not owner_id or not owner_home or not isinstance(bindings, (list, tuple)):
        return False
    if str(getattr(thread, "owner_id", "") or "").strip() != owner_id:
        return False
    if not str(getattr(thread, "thread_id", "") or "").strip():
        return False
    if not any(
        item.channel == LOCAL_CHAT_CHANNEL
        and item.channel_conversation_id == session_id
        and item.channel_user_id == LOCAL_AGENT_USER_ID
        for item in bindings
    ):
        return False
    recorded_home = str(getattr(thread, "owner_home", "") or "").strip()
    if not recorded_home:
        return False
    try:
        return Path(owner_home).expanduser().resolve() == Path(recorded_home).expanduser().resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        return False


# LLM: Restore audit must be durable and enabled before writing the local session projection; details contain identity refs only, never transcript.
# 函数用途: 记录恢复登记的授权审计，不写入会话正文。
def _audit_session_registration_restore(agent, session_id: str, thread) -> bool:
    from ..agent.audit.logger import AuditLogger
    from ..agent.audit.records import AuditStatus, LogParams
    from ..agent.conversation.channels import LOCAL_CHAT_CHANNEL

    config = getattr(agent, "config", None)
    user_id = str(getattr(config, "user_id", "") or "").strip()
    owner_id = str(getattr(thread, "owner_id", "") or "").strip()
    thread_id = str(getattr(thread, "thread_id", "") or "").strip()
    if not config or not user_id or not owner_id or not thread_id:
        return False
    try:
        audit = AuditLogger(config)
        if not audit.enabled:
            return False
        audit.log(LogParams(
            action="SESSION_REGISTRY_RESTORE_AUTHORIZED",
            user_id=user_id,
            channel=LOCAL_CHAT_CHANNEL,
            target_type="session",
            target_id=session_id,
            status=AuditStatus.SUCCESS,
            details={
                "decision": "restore_registration",
                "source": "conversation_thread",
                "owner_id": owner_id,
                "thread_id": thread_id,
            },
        ))
    except (OSError, TypeError, ValueError):
        return False
    return True


# LLM: Missing registration alone lazily opens the same resolved conversation root read-only; canonical owner/binding/audit checks still precede registry writes.
# 函数用途: 用同一 owner 的持久 Gateway thread 恢复丢失的本地会话登记。
def _restore_missing_session_registration(agent, manager, session_id: str) -> bool:
    from ..agent.conversation.channels import LOCAL_CHAT_CHANNEL
    from ..agent.session.models import Session

    store = getattr(agent, "conversation_store", None)
    if store is None:
        root = getattr(agent, "root", None)
        home = getattr(agent, "home_paths", None)
        if root is None or home is None:
            return False
        from ..agent.conversation.store import ConversationStore
        from ..agent.user_space.runtime_paths import resolve_runtime_paths_for_agent

        try:
            paths = resolve_runtime_paths_for_agent(agent.config, root, home).paths
            store = ConversationStore(root=paths["conversation_workspace"], initialize=False)
        except (OSError, RuntimeError, TypeError, ValueError):
            return False
    thread = _find_session_recovery_thread(agent, session_id, store=store)
    if thread is None or not _session_thread_matches_owner(agent, session_id, thread):
        return False
    if manager.session_exists(session_id):
        return True
    if not _audit_session_registration_restore(agent, session_id, thread):
        return False
    user_id = str(getattr(agent.config, "user_id", "") or "").strip()
    try:
        created_at = float(getattr(thread, "created_at", 0.0) or 0.0)
        updated_at = float(getattr(thread, "updated_at", 0.0) or created_at)
        saved = manager.save_session(Session(
            session_id=session_id,
            user_id=user_id,
            created_at=created_at,
            updated_at=updated_at,
            last_active_channel=LOCAL_CHAT_CHANNEL,
            metadata={
                "restored_from": "conversation_thread",
                "thread_id": str(thread.thread_id),
            },
        ))
    except (OSError, TypeError, ValueError):
        return False
    return saved or manager.session_exists(session_id)


# LLM: Both chat/resume decide the route before construction and before handoff redirects terminal output; MCP policy stays at the owning entrypoint.
#   plain 终端连 Gateway 时与 TUI 一样只用瘦客户端：回合提交/轮询、斜杠命令与控制都走 TUI 已用的同一 Gateway 入口，完整智能体只留给 direct 聊天。
# 函数用途: 用同一判据选择轻量Gateway界面，不改变普通direct聊天的构造策略。
def _select_chat_client_mode(args) -> tuple[bool, bool]:
    use_gateway = bool(getattr(args, "gateway", False))
    use_tui = _has_prompt_toolkit() and not bool(getattr(args, "plain", False))
    args._gateway_client_mode = use_gateway
    return use_gateway, use_tui


# LLM: Only the temporary precheck owns these clients; thin clients have no tools and are never promoted to a full agent for cleanup.
# 函数用途: 关闭临时resume预检代理的MCP，避免交接或拒绝恢复时泄漏子进程。
def _close_resume_precheck(agent) -> None:
    close = getattr(getattr(agent, "tools", None), "close_mcp_clients", None)
    if callable(close):
        close()


# LLM: 显式 resume <session_id> 只连接指定会话(owner seq1943 语义③ +
# 双席 seq1958 fail-closed): session 不存在/无效 → 报错退出(非 0), 绝不
# 静默创建新会话或回退到其他历史；仅同 owner 的精确 Gateway thread 可触发登记恢复。session/task/run/attempt 四层保持分开——
# 本命令只决定"接哪条会话", 会话下的任务续跑仍由共享权威(runtime.db)驱动。
# 函数用途: 轻量预检精确会话，收尾并恢复调用者MCP策略，交接聊天前释放预检代理和manager。
def cmd_resume(args) -> int:
    from ..agent.session.manager import SessionManager
    from .chat_parts.tui_upgrade_follow import HANDOFF_ENV

    session_id = str(getattr(args, "session_id", "") or "").strip()
    if session_id and os.environ.get(HANDOFF_ENV):
        # 原地切换来的新进程：上一代刚在用这个会话，cmd_chat 的 _setup_session 仍会做存在性与归属校验（fail-closed）；
        # 这里跳过重复的完整 agent 构建，旧画面停留时间更短，也不会有初始化输出画到旧画面上。
        return cmd_chat(args)
    if not session_id:
        print(
            "用法: my-agent resume <session_id>  (会话不存在时不创建新会话)",
            file=sys.stderr,
        )
        return 3
    defer_configured = hasattr(args, "_defer_mcp_connect")
    original_defer = getattr(args, "_defer_mcp_connect", None)
    _select_chat_client_mode(args)
    if not args._gateway_client_mode:
        args._defer_mcp_connect = True
    agent = None
    try:
        try:
            agent = make_agent(args)
            manager = SessionManager(agent.config)
        except Exception as exc:  # noqa: BLE001 初始化失败 fail-closed
            print(f"初始化失败: {exc}", file=sys.stderr)
            return 3
        if not manager.session_exists(session_id):
            if not _restore_missing_session_registration(agent, manager, session_id):
                print(
                    f"会话 {session_id} 不存在; resume 只连接已存在的会话"
                    f"(用 my-agent chat 创建新会话)",
                    file=sys.stderr,
                )
                return 3
        # Session归属仍由原user_id校验，不因轻量客户端或恢复登记而放宽。
        current_user = str(getattr(agent.config, "user_id", "") or "")
        session = manager.load_session(session_id)
        if session is not None and session.user_id and current_user \
                and session.user_id != current_user:
            print(
                f"会话 {session_id} 属于其他用户({session.user_id}), 无权恢复",
                file=sys.stderr,
            )
            return 3
    finally:
        try:
            _close_resume_precheck(agent)
        finally:
            if defer_configured:
                args._defer_mcp_connect = original_defer
            elif hasattr(args, "_defer_mcp_connect"):
                del args._defer_mcp_connect
    # cmd_chat整个TUI生命周期内resume栈帧仍在，不能把预检对象留在该帧。
    del agent
    del manager
    return cmd_chat(args)


# LLM: 显式恢复只读canonical history；网络plain/handoff沿实例已绑定HTTP readiness，本机默认不变。
# Gateway TUI将历史读取交给既有preflight，不能在readiness前读取历史或以空历史启动worker。
# 函数用途: 启动或恢复聊天，本地直接读历史，薄客户端先显示连接界面；正常关闭后登记统一会话提炼请求。
def cmd_chat(args) -> int:
    from .chat_parts.tui_upgrade_follow import (
        adopt_handoff,
        drop_handoff_screen,
        hold_setup_output,
        release_quiet_streams,
    )

    # 原地切换来的新进程接着用上一代的会话；普通启动只记下终端设置，供以后切换时带过去。
    handoff = adopt_handoff()
    if handoff.child and not str(getattr(args, "session_id", "") or "").strip():
        args.session_id = handoff.session_id
    use_gateway, use_tui = _select_chat_client_mode(args)
    if use_gateway and not use_tui:
        args._defer_mcp_connect = True
    if handoff.child:
        # 先用真实 stdout 判断完是不是终端，再暂存启动输出（旧画面还在屏幕上）；不能用 TUI 就立刻把终端还给 shell。
        if use_tui:
            hold_setup_output()
        else:
            drop_handoff_screen()
    agent = make_agent(args)
    _ensure_chat_memory_limit(args)
    paths = gateway_paths(agent)
    if use_gateway and not use_tui:
        timeout = float(getattr(agent.config, "gateway_ready_timeout_seconds", 3) or 3)
        network_wait = getattr(agent, "wait_for_gateway_readiness", None)
        if callable(network_wait):
            alive = network_wait(paths, timeout=timeout).ready
        else:
            _, alive = wait_for_gateway_running(paths, timeout=timeout)
        if not alive:
            print("gateway 未在运行。请先执行: my-agent gateway start", file=sys.stderr)
            return 2

    session_manager = SessionManager(agent.config)
    current_session_id = _setup_session(args, session_manager)
    if not current_session_id:
        # 显式指定 session 不存在/跨用户(fail-closed, 双席 seq1968)——已
        # 报错, 不进入交互循环。
        return 3
    state, build_history_context = _init_chat_state(agent)
    recovered_display_events = None
    recovered_message_cursor = 0
    recovered_before_message_cursor = 0
    resume_session = bool(str(getattr(args, "session_id", "") or "").strip())
    # 原地切换时旧画面还留在屏幕上：先同步确认 Gateway 就绪并读好历史，新界面首帧就是同一段对话；没就绪才退回可见的连接流程。
    handoff_ready = bool(handoff.child and use_gateway and use_tui and _handoff_gateway_ready(agent, paths))
    deferred_history = bool(resume_session and use_gateway and use_tui and not handoff_ready)
    if resume_session and not deferred_history:
        restored = load_gateway_chat_history(
            agent,
            current_session_id,
            max_turns=chat_history_max_turns(agent.config),
        )
        if restored.load_errors:
            print("会话历史读取失败，未进入聊天。", file=sys.stderr)
            return 3
        state["conversation_history"].extend(restored.turns)
        recovered_display_events = restored.display_events
        recovered_message_cursor = restored.message_cursor
        recovered_before_message_cursor = restored.before_message_cursor
    runtime_inject: list[str] = args.inject or []
    prompt_files: list[str] = args.prompt_file or []

    if use_tui:
        from .chat_parts.tui_params import TuiRunParams

        release_quiet_streams()
        result = run_tui(params=TuiRunParams(
            agent=agent, args=args, use_gateway=use_gateway, paths=paths,
            runtime_inject=runtime_inject, prompt_files=prompt_files,
            conversation_history=state["conversation_history"],
            history_lock=state["history_lock"],
            jobs=state["jobs"], state_lock=state["state_lock"],
            is_running_ref=[state["is_running"]],
            pending_jobs_ref=[state["pending_jobs"]],
            shutting_down_ref=[state["shutting_down"]],
            running_prompt_ref=[state["running_prompt"]],
            running_request_id_ref=[state["running_request_id"]],
            running_started_at_ref=[state["running_started_at"]],
            last_token_estimate_ref=[state["last_token_estimate"]],
            build_history_context=build_history_context,
            session_manager=session_manager,
            current_session_id=current_session_id,
            recovered_display_events=recovered_display_events,
            recovered_message_cursor=recovered_message_cursor,
            recovered_before_message_cursor=recovered_before_message_cursor,
            restore_session_history=deferred_history,
            handoff=handoff_ready,
        ))
    else:
        from .chat_parts.plain_state import RunPlainConfig

        result = run_plain(RunPlainConfig(
            agent=agent, args=args, use_gateway=use_gateway, paths=paths,
            runtime_inject=runtime_inject, prompt_files=prompt_files,
            conversation_history=state["conversation_history"],
            history_lock=state["history_lock"],
            jobs=state["jobs"], state_lock=state["state_lock"],
            build_history_context=build_history_context,
            session_manager=session_manager,
            current_session_id=current_session_id,
        ))
    _request_chat_session_close(agent, current_session_id)
    return result


# LLM: 只给原地切换用：沿实例网络adapter或原本机判据读取Gateway就绪事实；不看文案。未就绪返回False，调用方退回可见连接流程。
# 函数用途: 原地切换的新进程在首帧之前确认 Gateway 已可用。
def _handoff_gateway_ready(agent, paths) -> bool:
    from .chat_parts.tui_preflight import wait_for_gateway_readiness

    try:
        wait = getattr(agent, "wait_for_gateway_readiness", None) or wait_for_gateway_readiness
        outcome = wait(
            paths, timeout=float(getattr(agent.config, "gateway_ready_timeout_seconds", 3) or 3),
        )
    except (OSError, ValueError, TypeError):
        return False
    return bool(getattr(outcome, "ready", False))


# LLM: Lightweight clients must signal the already-running Gateway rather than promoting to a full
# local agent during exit; full/direct clients retain the existing Memory API call.
# 函数用途: 在退出聊天后登记会话关闭，轻量和完整客户端各走其唯一权威入口。
def _request_chat_session_close(agent, session_id: str) -> bool:
    if getattr(agent, "gateway_client_only", False) is True:
        return bool(agent.request_session_lifecycle(session_id, event="close"))
    return request_memory_curator_for_session_best_effort(agent, event="close")
