"""会话状态控制只消费已发布的视图，原队列、线程和租约仍是事实源。"""
from __future__ import annotations

import json
import threading
from functools import partial

from ..command_catalog import COMMAND_INDEX, CommandAccessContext, command_access_error
from ..conversation.channels import supports_transcript_delivery
from ..runtime_errors import DataCorruptionError
from ..user_space.owner_resolver import OwnerIdentity
from .control_service import (
    GatewayControlScope,
    _scope_request_payload,
    build_gateway_status_snapshot,
)
from .read_views import ReadView, directory_stamp, get_gateway_read_view, register_gateway_read_view
from .request_worker import _resolve_request_owner_from_config, private_channel_identity

_VIEW_INIT_LOCK = threading.Lock()
_VIEW_INTERVAL_SECONDS = 2.0


def is_snapshot_conversation_control(command) -> bool:
    # 同名子操作属于不同领域，不能跳过它们原有的权限与写入门。
    return command.valid and (command.kind, command.operation) == ("status", "")


def _view(server):
    with _VIEW_INIT_LOCK:
        view = getattr(server, "conversation_status_read_view", None)
        if view is None:
            view = register_gateway_read_view(server.paths, ReadView(
                "conversation_status", refresh_interval_seconds=_VIEW_INTERVAL_SECONDS,
            ))
            server.conversation_status_read_view = view
        return view


def _scope_key(scope, owner):
    owner_key = json.dumps((owner.provider, owner.owner_kind, owner.owner_id), ensure_ascii=False)
    return owner_key, json.dumps((owner_key, scope.channel, scope.user_id, scope.conversation_id), ensure_ascii=False)


def note_conversation_status_stop(paths, scope, *, reference: str = "") -> None:
    """原停止提交只推进已有快照的写序号，不新建视图或访问持久存储。"""
    if scope.resolved_owner is None:
        return
    view = get_gateway_read_view(paths, "conversation_status")
    if view is not None:
        owner_key, key = _scope_key(scope, scope.resolved_owner)
        if not reference:
            view.note_write(key, writer=key, owner=owner_key)
            return
        # 同一回执可能由 POST 重放和 GET 并发观察。共享 Gate 使查重与记忆发表相邻。
        with _VIEW_INIT_LOCK:
            if reference not in view.write_references(owner_key, key)[1]:
                view.note_write(key, writer=key, owner=owner_key, reference=reference)


def note_completed_conversation_status_stop(paths, receipt) -> None:
    """已鉴权的原控制回执将 Worker 的终态发布折入当前 Gateway 视图。"""
    if (receipt.command_kind != "stop" or receipt.state != "completed" or receipt.result.get("ok") is not True
            or receipt.result.get("delivery_status") in ("unknown", "rejected")):
        return
    from .control_operation_service import _receipt_scope

    note_conversation_status_stop(paths, _receipt_scope(receipt), reference=receipt.operation_id)


def read_snapshot_conversation_control(server, scope) -> dict:
    """认证入口已冻结通道范围；这里重新核对原 owner 规则并只消费其会话视图。"""
    if not (scope.user_id and scope.channel and scope.conversation_id):
        return _unavailable("CONVERSATION_STATUS_SCOPE_REQUIRED", "请使用已认证的当前会话编号重新查询。")
    host = getattr(server, "control_plane", None)
    if host is None:
        agent = server.agent
        config = getattr(agent, "config", None)
        home_root = getattr(getattr(agent, "home_paths", None), "root", None)
    else:
        config, home_root = host.config, host.home_root
    if config is None or home_root is None:
        return _unavailable("CONVERSATION_STATUS_HOST_UNAVAILABLE", "宿主状态来源尚未就绪，稍后重新查询。")
    payload = _scope_request_payload(scope)
    try:
        owner = _resolve_request_owner_from_config(config, payload, home_root)
    except (OSError, TypeError, ValueError, RuntimeError, DataCorruptionError):
        return _unavailable("CONVERSATION_STATUS_SCOPE_UNAVAILABLE", "无法核验当前身份的会话范围，请刷新授权后重新查询。")
    access = CommandAccessContext(
        surface="local" if supports_transcript_delivery(scope.channel) else "im",
        is_admin=owner == OwnerIdentity.local_main(),
        private_chat=private_channel_identity(payload) is not None,
    )
    if error := command_access_error(COMMAND_INDEX["status"], access, ""):
        return _unavailable(error, "当前身份或入口不能使用此命令。输入 /help 查看可用命令。")
    owner_key, key = _scope_key(scope, owner)
    paths = server.paths
    view_scope = GatewayControlScope(scope.user_id, scope.channel, scope.conversation_id)
    view = _view(server)
    snapshot, meta = view.read(
        key, partial(build_gateway_status_snapshot, paths, view_scope, config, home_root, owner),
        stamp=partial(directory_stamp, paths.inbox, paths.processing), owner=owner_key, reader=key,
    )
    if snapshot is None:
        result = _unavailable(
            "CONVERSATION_STATUS_SNAPSHOT_PENDING", "当前会话状态尚未发布，稍后重新查询。",
        )
    elif snapshot.applied_seq < view.write_references(owner_key, key)[0]:
        result = _unavailable(
            "CONVERSATION_STATUS_WRITE_PENDING", "本会话的停止已记录，状态快照尚待刷新，请重新查询。",
        )
    else:
        result = snapshot.data
    # 构造器及其异常不把根目录或存储异常原文暴露给轮询者。
    return {**result, "read_view": {k: v for k, v in meta.items() if k != "error"}}


def _unavailable(code: str, message: str) -> dict:
    return {
        "kind": "status", "status": "control", "disposition": "system_command",
        "ok": False, "request_id": "", "message": message, "error_code": code,
        "effect_outcome": "not_started",
    }
