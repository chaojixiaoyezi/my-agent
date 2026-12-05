# LLM: 审批模式变更必须经过现有 HTTP 认证与 owner 解析；正文 owner/path/自然语言无授权效力，冷用户不初始化完整 Agent。
# 模块用途: 为 TUI 提供当前用户审批模式读写入口，不进入聊天、LLM 或任务队列。

from __future__ import annotations

import json
import logging

from ..contracts.owner_access import is_permission_admin
from ..settings.owner_permission_config import APPROVAL_MODES
from ..user_space.approval_mode import ApprovalModeError, execute_approval_mode_operation
from ..user_space.group_authorization import GroupAuthorizationError
from ..user_space.owner_resolver import home_paths_with_owner, resolve_owner_home
from .control_service import resolve_gateway_scope_owner
from .io import GatewayLockDeadlineExpired, gateway_request_effect_started

_LOGGER = logging.getLogger(__name__)


class _InvalidApprovalModeRequest(ValueError):
    pass


def _send_approval_error(
    handler,
    status: int,
    code: str,
    message: str,
    next_action: str,
    *,
    uncertain: bool = False,
    retryable: bool | None = None,
) -> None:
    if uncertain:
        next_action = '请先向 status_path 发送同一会话的 POST 请求，设置 operation 为 "get"，核对当前模式后再决定是否重试。'
    payload: dict[str, object] = {
        "ok": False,
        "error_code": code,
        "effect_outcome": "unknown" if uncertain else "not_started",
        "message": message,
        "next_action": next_action,
    }
    if retryable is not None:
        payload["retryable"] = retryable
    if uncertain:
        payload["status_path"] = "/client/permissions"
    handler._send_json(status, payload)


# LLM: 复用可信源与原冷 host 绑定真实群 actor；唯一策略写入口持群能力锁复核，禁止客户端改禁用表或其它用户。
# 函数用途: 读取或原子保存本用户审批模式，配置错误明确失败且不泄漏策略正文。
def handle_client_approval_mode(handler, server) -> None:
    from .http_handlers import (
        _gateway_control_scope,
        _http_conversation_id,
        _request_channel,
        native_control_scope,
        require_trusted_source,
    )

    if require_trusted_source(handler):
        return
    if server is None or server.agent is None:
        _send_approval_error(handler, 503, "GATEWAY_NOT_READY", "Gateway 尚未就绪。", "请等待 Gateway 就绪后重试。")
        return
    try:
        body = handler._read_json()
    except json.JSONDecodeError:
        _send_approval_error(handler, 400, "APPROVAL_MODE_INVALID_REQUEST", "审批请求格式错误。",
                             "请提供带会话编号的 JSON 对象，operation 使用 get 或 set。")
        return

    executing_operation = None
    try:
        if not isinstance(body, dict):
            raise _InvalidApprovalModeRequest("请求的 JSON 根须为对象。")
        with native_control_scope(handler, body, lambda: body.get("operation") == "get") as allowed:
            if not allowed:
                return
            if not _http_conversation_id(body):
                raise _InvalidApprovalModeRequest("缺少会话编号。")
            user_id, channel = _request_channel(handler)
            scope = _gateway_control_scope(handler, body, user_id=user_id, channel=channel)
            owner = resolve_gateway_scope_owner(server.agent, scope)
            base = server.agent.home_paths
            home = home_paths_with_owner(base, resolve_owner_home(base.root, owner))
            from .model_profile_service import _scoped_model_host

            operation = str(body.get("operation") or "")
            host = None
            if home.owner_kind == "group" and operation == "set":
                host, _thread = _scoped_model_host(server.agent, scope)
            mode = body.get("mode")
            # 策略服务还会对其它入口复核。HTTP 先区分请求校验与写入后回读这两个故障阶段。
            if operation not in {"get", "set"}:
                raise _InvalidApprovalModeRequest("不支持的审批配置操作。")
            if operation == "set":
                if not isinstance(mode, str) or mode not in APPROVAL_MODES:
                    raise _InvalidApprovalModeRequest("模式必须为 ask、auto 或 full-access。")
                if mode == "full-access" and not is_permission_admin(home):
                    raise _InvalidApprovalModeRequest("Full Access 仅本机管理员可用。")
            # 原子替换之后仍会 chmod 并回读配置，异常不足以证明保存未发生。
            executing_operation = operation
            result = execute_approval_mode_operation(home, operation, mode, authorization_host=host)
    except GatewayLockDeadlineExpired as exc:
        uncertain = exc.effect_outcome != "not_started" or gateway_request_effect_started()
        _send_approval_error(handler, 503, exc.error_code, "Gateway 审批配置锁等待超时。",
                             "请稍后用同一请求重试。", uncertain=uncertain, retryable=not uncertain)
        return
    except _InvalidApprovalModeRequest as exc:
        _send_approval_error(handler, 400, "APPROVAL_MODE_INVALID_REQUEST", str(exc),
                             "请提供带会话编号的 JSON 对象，operation 使用 get 或 set。设置时请提供当前身份可用的 mode。",
                             uncertain=gateway_request_effect_started())
        return
    except GroupAuthorizationError as exc:
        _send_approval_error(handler, 400, exc.error_code, str(exc),
                             "请从当前群使用 /group 核对群授权与发起人身份后重试。",
                             uncertain=gateway_request_effect_started())
        return
    except ApprovalModeError as exc:
        _send_approval_error(handler, 400, "APPROVAL_MODE_POLICY_INVALID", str(exc),
                             "请让管理员检查当前审批配置的格式与访问权限后重试。",
                             uncertain=executing_operation == "set" or gateway_request_effect_started())
        return
    except OSError:
        code, message = {
            None: ("APPROVAL_MODE_SCOPE_FAILED", "解析审批会话范围时发生文件系统错误。"),
            "get": ("APPROVAL_MODE_READ_FAILED", "读取审批配置时发生文件系统错误。"),
            "set": ("APPROVAL_MODE_PERSISTENCE_FAILED", "保存审批配置时发生文件系统错误。"),
        }[executing_operation]
        _send_approval_error(handler, 500, code, message,
                             "请让管理员检查 Gateway 的文件访问权限与磁盘状态后重试。",
                             uncertain=executing_operation == "set" or gateway_request_effect_started())
        return
    except Exception as exc:  # noqa: BLE001 审批错误回执与日志均不包含私有异常正文
        code, message = {
            None: ("APPROVAL_MODE_SCOPE_ERROR", "准备审批操作时发生未预期错误。"),
            "get": ("APPROVAL_MODE_QUERY_ERROR", "读取审批配置时发生未预期错误。"),
            "set": ("APPROVAL_MODE_SAVE_ERROR", "保存审批配置时发生未预期错误。"),
        }[executing_operation]
        _LOGGER.error("审批接口错误 %s，异常类型 %s", code, type(exc).__name__)
        _send_approval_error(handler, 500, code, message,
                             f"请让管理员在 Gateway 运行日志中查找 {code}，修复后重试。",
                             uncertain=executing_operation == "set" or gateway_request_effect_started())
        return
    handler._send_json(200, result)
