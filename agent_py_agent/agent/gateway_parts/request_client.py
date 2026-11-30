# LLM: 本模块是Gateway ask共用提交合同；正式本地调用显式交HTTP callable，host owner只由宿主准备。受控内部队列不作网络失败fallback；导入不加载worker/Agent/模型。
# 模块用途: 保存轻量管理上下文并统一请求快照、显示登记与原队列写入；本地CLI/TUI经认证HTTP，保留同ID观察未知结果。

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..conversation.channels import (
    LOCAL_AGENT_USER_ID,
    LOCAL_CHAT_CHANNEL,
    LOCAL_CHAT_SOURCE,
)
from ..conversation.chat_style import CHAT_RESPONSE_STYLE_INJECT
from .io import gateway_response_path, new_gateway_request_id, write_gateway_request
from .paths import GatewayPaths

if TYPE_CHECKING:
    from ..core import SimpleAgent
    from ..user_space.runtime_paths import RuntimePathResolution


# LLM: 构造时仅承载配置/owner/路径，无模型、工具、记忆及凭据预检；原CLI日志首次使用才缓存派生索引，workspace为原有效工作区。
# 类用途: 为管理客户端保留服务定位信息，不初始化第二个完整智能体。
@dataclass(frozen=True, repr=False)
class GatewayClientContext:
    config: object
    root: Path
    workspace_roots: list[Path]
    home_paths: object
    workspace: Path
    runtime_path_resolution: RuntimePathResolution

    @property
    def runtime_paths(self) -> dict[str, Path]:
        return self.runtime_path_resolution.paths

    # LLM: 沿原路径函数派生服务地址，不创建目录或以路径授予执行权限。
    # 函数用途: 返回管理上下文对应的规范Gateway路径。
    @property
    def paths(self) -> GatewayPaths:
        from .paths import gateway_paths

        return gateway_paths(self)

    # LLM: 只有原日志调用才走同一owner LocalStore构造叶，保持路径/FTS与原派生镜像副作用，不创建记忆、策展或执行服务。
    # 函数用途: 按需缓存原CLI索引库，避免超时和显式事件镜像丢失记录；普通路径解析不建库。
    @cached_property
    def local_store(self):
        from ..memory_store.owner_resources import build_owner_local_store

        return build_owner_local_store(
            self.config, self.runtime_path_resolution, owner_home_dir=self.home_paths.owner_home_dir,
        )


_SEALED_CHUNK_REPLAY_PROTOCOL = "sealed_v1"


def _project_cli_inject(inject: tuple[str, ...] | list[str] | None, *, cli_chat_style: bool) -> list[str]:
    items = list(inject or ())
    if cli_chat_style is True:
        items.append(CHAT_RESPONSE_STYLE_INJECT)
    return items


def supports_sealed_chunk_replay(payload: object) -> bool:
    """核实请求提交方是否声明可从封存重读原流。"""
    capabilities = payload.get("client_capabilities") if isinstance(payload, dict) else None
    return (isinstance(capabilities, dict)
            and capabilities.get("chunk_replay_protocol") == _SEALED_CHUNK_REPLAY_PROTOCOL)


# LLM: GatewayAskExecutionOptions is the immutable, transport-neutral execution option set for one
# ordinary ask including immutable media refs. Active-turn fallback must persist this snapshot before POST so a later queued turn
# has exactly the same inject/files/save/resume/client-capability semantics as direct submission.
# 类用途: 保存一次普通请求会改变模型执行方式的选项，并在 TUI、HTTP 和队列请求之间无损转换。
@dataclass(frozen=True)
class GatewayAskExecutionOptions:
    inject: tuple[str, ...] = ()
    prompt_files: tuple[str, ...] = ()
    save: bool = True
    include_prompt: bool = False
    resume_context: bool | None = None
    tool_approval: bool = False
    rich_transcript: bool = False
    input_media: tuple[dict, ...] = ()
    tui_streaming: bool = False
    sealed_chunk_replay: bool = False
    cli_chat_style: bool = False
    cli_chat_style_projection_valid: bool = True

    # LLM: Serialization emits explicit defaults so idempotency digests cover behavior rather than
    # whichever client happened to omit a false/default field.
    # 函数用途: 转成 Gateway `/ask` 可直接传输和持久化的结构化字段；附件只传 refs。
    def to_payload(self, *, include_chunk_replay: bool = True) -> dict[str, object]:
        capabilities: dict[str, object] = {
            "tool_approval": self.tool_approval,
            "rich_transcript": self.rich_transcript,
            **({"tui_streaming": True} if self.tui_streaming else {}),
        }
        if self.cli_chat_style is True:
            capabilities["cli_chat_style"] = True
        elif not self.cli_chat_style_projection_valid:
            # 保留无效来源，重复归一化不能将它变成可直接插话的默认请求。
            capabilities["cli_chat_style"] = None
        if include_chunk_replay and self.sealed_chunk_replay is True:
            capabilities["chunk_replay_protocol"] = _SEALED_CHUNK_REPLAY_PROTOCOL
        payload: dict[str, object] = {
            "inject": _project_cli_inject(
                self.inject, cli_chat_style=self.cli_chat_style is True and self.cli_chat_style_projection_valid,
            ),
            "prompt_files": list(self.prompt_files),
            "input_media": list(self.input_media),
            "save": self.save,
            "include_prompt": self.include_prompt,
            "client_capabilities": capabilities,
        }
        if self.resume_context is not None:
            payload["resume_context"] = self.resume_context
        return payload

    # LLM: Only the public allowlist is accepted. Invalid open-world body values fall back to the
    # same execution defaults used by Gateway workers; arbitrary metadata is never copied through.
    # 函数用途: 规范化执行选项；媒体仍由 worker 按认证 owner 校验，不能在这里信任路径。
    @classmethod
    def from_payload(cls, payload: object) -> GatewayAskExecutionOptions:
        raw = payload if isinstance(payload, dict) else {}
        capabilities = raw.get("client_capabilities")
        capabilities = capabilities if isinstance(capabilities, dict) else {}
        raw_resume = raw.get("resume_context")
        resume_context = raw_resume if isinstance(raw_resume, bool) else None
        inject = _string_tuple(raw.get("inject"))
        marker = capabilities.get("cli_chat_style", False)
        # 来源由显式标记声明；固定尾项只核对旧宿主也会收到的投影，显式同文项原样保留。
        cli_chat_style = marker is True and inject[-1:] == (CHAT_RESPONSE_STYLE_INJECT,)
        return cls(
            inject=inject[:-1] if cli_chat_style else inject,
            prompt_files=_string_tuple(raw.get("prompt_files")),
            input_media=_media_tuple(raw.get("input_media")),
            save=raw.get("save") if isinstance(raw.get("save"), bool) else True,
            include_prompt=(
                raw.get("include_prompt")
                if isinstance(raw.get("include_prompt"), bool)
                else False
            ),
            resume_context=resume_context,
            tool_approval=capabilities.get("tool_approval") is True,
            rich_transcript=capabilities.get("rich_transcript") is True,
            tui_streaming=capabilities.get("tui_streaming") is True,
            sealed_chunk_replay=supports_sealed_chunk_replay(raw),
            cli_chat_style=marker is True,
            cli_chat_style_projection_valid=marker is False or cli_chat_style,
        )


# LLM: List normalization is shared by persisted outbox and HTTP bodies; non-list values cannot
# smuggle a string as character-by-character inject entries.
# 函数用途: 将注入或文件列表规范化成不可变字符串元组。
def _string_tuple(value: Any) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(str(item) for item in value)


# LLM: 无效媒体载荷必须显式失败，不能丢附件后继续发送文字；磁盘与 owner 校验留给 worker。
# 函数用途: 在 HTTP/outbox 反序列化时检查附件引用数组的形状。
def _media_tuple(value: object) -> tuple[dict, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, dict) for item in value):
        from ..conversation.input_media import InputMediaError

        raise InputMediaError("input_media 必须是附件引用对象数组。")
    return tuple(dict(item) for item in value)


# LLM: 参数保存执行快照和原用户输入运输事实；original_prompt必须与既有typed任务匹配，client_message_id只作幂等，不授owner/路由权。审批和富transcript仍显式opt-in。
# 类用途: 描述一次请求及原始命令、会话、附件引用和交互能力，避免UI剥slash后丢失任务语义。
@dataclass
class GatewayAskParams:
    prompt: str
    inject: list[str] | None = None
    prompt_files: list[str] | None = None
    save: bool = True
    include_prompt: bool = False
    resume_context: bool | None = None
    chat_session_id: str = ""
    channel: str = LOCAL_CHAT_CHANNEL
    channel_user_id: str = LOCAL_AGENT_USER_ID
    canonical_user_id: str = LOCAL_AGENT_USER_ID
    channel_chat_type: str = ""
    channel_chat_id: str = ""
    agent: SimpleAgent | None = field(default=None, repr=False)
    system_task: dict[str, object] | None = None
    interactive_approvals: bool = False
    rich_transcript: bool = False
    input_media: tuple[dict, ...] = ()
    workspace_root: str = ""
    workspace_roots: list[str] | None = None
    original_prompt: str | None = None
    client_message_id: str = ""
    tui_streaming: bool = False
    sealed_chunk_replay: bool = False
    cli_chat_style: bool = False


_DEFAULT_GATEWAY_CLI_SESSION_ID = "default"


# LLM: 显式submit_request走原认证HTTP，callback取得与宿主公式相同ID且先于POST；异常零POST，未知不改走文件。未给callable仅供原受控内部队列，执行权仍归admission。
# 函数用途: 校验请求快照后先登记显示，再沿调用方明确的原提交入口写入；不由agent有无或自然语言猜运输方式。
def submit_gateway_ask(
    paths: GatewayPaths,
    *,
    params: GatewayAskParams,
    on_request_allocated: Callable[[str], None] | None = None,
    submit_request: Callable[[dict], tuple[int, dict]] | None = None,
) -> tuple[str, Path, Path]:
    if submit_request is not None:
        from .request_http_client import submit_authenticated_ask

        return submit_authenticated_ask(paths, params, submit_request, on_request_allocated)
    prompt, system_task = _normalized_gateway_prompt(params)
    request_id = new_gateway_request_id()
    payload = {
        "id": request_id,
        "kind": "ask",
        "prompt": prompt,
        "inject": _project_cli_inject(params.inject, cli_chat_style=params.cli_chat_style),
        "prompt_files": params.prompt_files or [],
        "input_media": list(params.input_media),
        "save": params.save,
        "include_prompt": params.include_prompt,
        "created_at": time.time(),
        "client_pid": 0,
        "status": "pending",
        "priority": "interactive",
        "source": LOCAL_CHAT_SOURCE if params.chat_session_id else "cli_gateway",
        "attempts": 0,
        "client_capabilities": {
            "tool_approval": bool(params.interactive_approvals),
            "rich_transcript": bool(params.rich_transcript),
            **({"tui_streaming": True} if params.tui_streaming else {}),
            **({"cli_chat_style": True} if params.cli_chat_style is True else {}),
            **({"chunk_replay_protocol": _SEALED_CHUNK_REPLAY_PROTOCOL}
               if params.sealed_chunk_replay is True else {}),
        },
    }
    if params.resume_context is not None:
        payload["resume_context"] = bool(params.resume_context)
    if system_task:
        payload["system_task"] = system_task
    workspace = gateway_request_workspace_payload(
        params.workspace_root,
        params.workspace_roots,
    )
    if workspace:
        payload["workspace"] = workspace
    conversation = _gateway_conversation_payload(params)
    payload["conversation"] = conversation
    # File-queue clients do not have HTTP headers, so the same structured ingress identity must
    # travel in the canonical request body. Owner routing reads these fields, never prompt text.
    payload["user_id"] = str(params.canonical_user_id or params.channel_user_id)
    payload["metadata"] = _gateway_identity_metadata(params, conversation)
    if on_request_allocated is not None:
        on_request_allocated(request_id)
    request_path = write_gateway_request(paths, payload)
    response_path = gateway_response_path(paths, request_id)
    if params.agent is not None:
        from .audit_service import audit_request_queued

        audit_request_queued(
            params.agent,
            {**payload, "status": "queued", "ok": False},
            request_path,
            response_path,
        )
    return request_id, request_path, response_path


# LLM: 普通自然语言不加载控制运行时；显式 slash 按公共判据校验，插件命名空间不能写入普通队列。
# 函数用途: 规范正文及既有持续任务载荷，在创建请求前拒绝必须经命令入口处理的输入。
def _normalized_gateway_prompt(params: GatewayAskParams) -> tuple[str, dict[str, object]]:
    prompt = str(params.prompt or "").strip()
    system_task = dict(params.system_task or {})
    if not prompt.startswith("/"):
        return prompt, system_task
    from ..command_catalog import system_slash_command_name
    from ..conversation.control_commands import parse_conversation_task_command

    if not system_task:
        task_command = parse_conversation_task_command(prompt)
        if task_command is not None:
            if not task_command.valid:
                raise ValueError(task_command.usage)
            prompt = task_command.prompt
            system_task = task_command.to_request_payload()
    if system_slash_command_name(prompt):
        raise ValueError("系统命令不能作为普通 Gateway 请求提交，请使用对应控制入口")
    return prompt, system_task


# LLM: 会话路由只读取 typed 参数和共享通道常量；session id 不得从 prompt 或 UI 文案推断。
# 函数用途: 构造 Gateway 请求中的本地聊天会话身份。
def _gateway_conversation_payload(params: GatewayAskParams) -> dict[str, str]:
    session_id = str(params.chat_session_id or _DEFAULT_GATEWAY_CLI_SESSION_ID)
    return {
        "channel": (
            str(params.channel or LOCAL_CHAT_CHANNEL)
            if params.chat_session_id
            else "gateway-cli"
        ),
        "channel_conversation_id": session_id,
        "channel_user_id": str(params.channel_user_id or LOCAL_AGENT_USER_ID),
        "canonical_user_id": str(params.canonical_user_id or LOCAL_AGENT_USER_ID),
    }


# LLM: Owner routing for queued asks must use the same typed metadata as HTTP admission. Group
# discriminators remain explicit provider facts and are never inferred from a conversation id.
# 函数用途: 构造文件队列请求的可信通道身份，供单 Gateway 选择正确用户或群工作区。
def _gateway_identity_metadata(
    params: GatewayAskParams,
    conversation: dict[str, str],
) -> dict[str, str]:
    metadata = {"channel": str(conversation.get("channel") or "gateway-cli")}
    chat_type = str(params.channel_chat_type or "").strip().lower()
    chat_id = str(params.channel_chat_id or "").strip()
    if chat_type and chat_id:
        metadata.update(
            {
                "channel_chat_type": chat_type,
                "channel_chat_id": chat_id,
            }
        )
    return metadata


# LLM: Client cwd is a typed per-thread execution setting, separate from the owner-level Gateway
# queue. Only absolute normalized paths are serialized; the Gateway validates existence, locality,
# and owner scope again before persisting them on the conversation thread.
# 函数用途: 把当前 TUI/CLI 的工作目录整理成可随请求发送的结构化 workspace 字段。
def gateway_request_workspace_payload(
    workspace_root: object,
    workspace_roots: object = None,
) -> dict[str, object]:
    cwd = _absolute_workspace_path(workspace_root)
    if not cwd:
        return {}
    raw_roots = workspace_roots if isinstance(workspace_roots, (list, tuple)) else []
    roots: list[str] = []
    for value in [cwd, *raw_roots]:
        path = _absolute_workspace_path(value)
        if path and path not in roots:
            roots.append(path)
    return {"cwd": cwd, "roots": roots or [cwd]}


# LLM: This helper normalizes syntax only; server-side request execution remains the authority for
# directory existence and permission scope so HTTP and file-queue callers share one hard gate.
# 函数用途: 将一个可能的路径值规范化成绝对路径文本，非法或相对路径返回空。
def _absolute_workspace_path(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    path = Path(text).expanduser()
    if not path.is_absolute():
        return ""
    try:
        return str(path.resolve(strict=False))
    except (OSError, RuntimeError, ValueError):
        return ""


__all__ = [
    "GatewayAskExecutionOptions",
    "GatewayAskParams",
    "GatewayClientContext",
    "gateway_request_workspace_payload",
    "submit_gateway_ask",
]
