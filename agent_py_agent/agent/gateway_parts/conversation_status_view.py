"""会话状态控制只消费已发布的视图，原队列、线程和租约仍是事实源。"""
from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial

from ..command_catalog import COMMAND_INDEX, CommandAccessContext, command_access_error
from ..common.capacity_profile import (
    capacity_floor,
    capacity_profile_status,
    recorded_capacity_value,
)
from ..common.opaque_id import is_opaque_id
from ..conversation.channels import supports_transcript_delivery
from ..runtime_errors import DataCorruptionError
from ..settings.defaults import conversation_status_snapshot_wait_seconds
from ..settings.model_scope import active_thread_model_name
from ..user_space.owner_resolver import OwnerIdentity
from . import bounded_http_server, request_worker
from .control_service import (
    GatewayControlScope,
    _scope_request_payload,
    build_gateway_status_snapshot,
)
from .http_lanes import http_admission
from .read_views import (
    ReadView,
    directory_stamp,
    get_gateway_read_view,
    register_gateway_read_view,
)
from .request_owner_binding import frozen_request_owner
from .request_worker import _admin_channel_identity_enabled_for_config, private_channel_identity

_VIEW_INIT_LOCK = threading.Lock()
# 会话状态、通知与绑定读取视图的刷新间隔。
_VIEW_INTERVAL_SECONDS = 2.0
_ACCEPTED_INPUT_REFERENCE_PREFIX = "input:"
_STATUS_INPUT_POINT_READ_MAX_ENTRIES = 8


def _status_wait_seconds(config: object) -> float:
    from ..settings.live_switches import refresh_live_switches

    try:
        refresh_live_switches(config)
    except (OSError, ValueError):
        # 文件代次暂时无法采用时，继续使用已加载的等待预算。
        pass
    return conversation_status_snapshot_wait_seconds(config)


def is_snapshot_conversation_control(command) -> bool:
    # 同名子操作属于不同领域，不能跳过它们原有的权限与写入门。
    return command.valid and (command.kind, command.operation) == ("status", "")


def _http_request_workers(server) -> int:
    """读取当前 Gateway HTTP 请求处理并发预算（与现有配置/容量画像一致，零写死常数）。"""
    transport = getattr(server, "server", None)
    workers = getattr(transport, "max_request_workers", None)
    if type(workers) is int and workers > 0:
        return workers
    config = getattr(getattr(server, "agent", None), "config", None)
    workers = getattr(config, "gateway_http_max_request_workers", None)
    if type(workers) is int and workers > 0:
        return workers
    return int(recorded_capacity_value(
        "gateway_http_max_request_workers",
        default=int(capacity_floor("gateway_http_max_request_workers")),
    ))


def _conversation_status_read_workers(server) -> int:
    """从现有 HTTP 容量配置与容量画像派生 conversation_status 并发读工位数（零写死常数）。"""
    transport = getattr(server, "server", None)
    deferred = getattr(transport, "_deferred", None)
    resume_capacity = getattr(deferred, "resume_capacity", None)
    if type(resume_capacity) is int and resume_capacity > 0:
        http_budget = resume_capacity
    else:
        http_budget = max(1, _http_request_workers(server) // 4)
    return _ready_read_worker_cap(http_budget)


def _ready_read_worker_cap(http_budget: int) -> int:
    profile = capacity_profile_status()
    ready_entry = ((profile or {}).get("derived") or {}).get("gateway_ready_workers")
    ready_cap = ready_entry.get("value") if isinstance(ready_entry, dict) else None
    if type(ready_cap) is int and ready_cap > 0:
        return max(1, min(http_budget, ready_cap))
    return http_budget


def _notice_page_read_workers(server) -> int:
    """每个通知视图独享工位，上界取 HTTP 分配和服务启动时的读取容量画像。"""
    return _ready_read_worker_cap(max(1, _http_request_workers(server) // 2))


def _view(server):
    if (view := getattr(server, "conversation_status_read_view", None)) is not None:
        return view
    with _VIEW_INIT_LOCK:
        view = getattr(server, "conversation_status_read_view", None)
        if view is None:
            view = register_gateway_read_view(server.paths, ReadView(
                "conversation_status",
                refresh_interval_seconds=_VIEW_INTERVAL_SECONDS,
                max_workers=_conversation_status_read_workers(server),
            ))
            server.conversation_status_read_view = view
        return view


def notice_page_read_view(server, *, immediate: bool = False) -> ReadView:
    """为 /client/notices 提供独立于 conversation_status 的读取视图，且 wait=0 与长轮询互不阻塞。"""
    attr = "notice_page_immediate_read_view" if immediate else "notice_page_read_view"
    name = "notice_page_immediate" if immediate else "notice_page"
    if (view := getattr(server, attr, None)) is not None:
        return view
    with _VIEW_INIT_LOCK:
        view = getattr(server, attr, None)
        if view is None:
            view = ReadView(
                name,
                refresh_interval_seconds=_VIEW_INTERVAL_SECONDS,
                max_workers=_notice_page_read_workers(server),
            )
            if getattr(server, "paths", None) is not None:
                view = register_gateway_read_view(server.paths, view)
            setattr(server, attr, view)
        return view


def admin_binding_read_view(server) -> ReadView:
    """仅负责共享绑定快照刷新；逐 socket 终验与回写由 HTTP 并发恢复工位承担。"""
    view = getattr(server, "_admin_binding_refresh_view", None)
    if view is None:
        with _VIEW_INIT_LOCK:
            view = getattr(server, "_admin_binding_refresh_view", None)
            if view is None:
                view = server._admin_binding_refresh_view = ReadView(
                    "admin_binding", refresh_interval_seconds=_VIEW_INTERVAL_SECONDS,
                )
    return view


def request_admin_binding_refresh(server):
    """绑定改写或初启只安排一份身份源刷新。"""
    publication = server.admin_binding_publication
    view = admin_binding_read_view(server)

    def refresh():
        binding = publication.refresh()
        return binding.version if binding is not None else None, "complete" if binding is not None else "unknown"

    return view.request_published("admin_binding", refresh, owner="gateway", stamp=None,
                                  requested_after=time.monotonic())


def _scope_key(scope, owner):
    owner_key = json.dumps((owner.provider, owner.owner_kind, owner.owner_id), ensure_ascii=False)
    return owner_key, json.dumps((owner_key, scope.channel, scope.user_id, scope.conversation_id), ensure_ascii=False)


def _private_scope_key(scope):
    owner_key = json.dumps(("private_identity", scope.channel, scope.user_id), ensure_ascii=False)
    return owner_key, json.dumps((owner_key, scope.conversation_id), ensure_ascii=False)


def _note_status_write(view, scope, owner, *, private, reference):
    owner_key, key = _scope_key(scope, owner)
    # 私聊入口按认证主体排队。唤醒该投影时仍以原 owner 的引用和构建期绑定复核为准。
    related_scopes = (_private_scope_key(scope)[1],) if private else ()
    view.note_scope_write(key, owner=owner_key, reference=reference, related_scopes=related_scopes)


def note_conversation_status_write(paths, scope, *, reference: str = "") -> None:
    """原停止或换绑提交只推进已有快照的写序号，不新建视图或访问持久存储。"""
    if scope.resolved_owner is None:
        return
    view = get_gateway_read_view(paths, "conversation_status")
    if view is not None:
        private = private_channel_identity(_scope_request_payload(scope)) is not None
        _note_status_write(view, scope, scope.resolved_owner, private=private, reference=reference)


def note_accepted_conversation_status_input(server, payload: dict) -> None:
    """原输入写端确认排队后，只记可复核的原请求引用；不启动代写或加载 owner。"""
    request_id = payload.get("id")
    conversation = payload.get("conversation")
    if payload.get("kind") != "ask" or not is_opaque_id(request_id, kind="request_id") or type(conversation) is not dict:
        return
    channel, actor, session = (conversation.get(field) for field in (
        "channel", "channel_user_id", "channel_conversation_id",
    ))
    if not all(type(item) is str and item for item in (channel, actor, session)) or payload.get("user_id") != actor:
        return
    try:
        owner = frozen_request_owner(payload)
    except (DataCorruptionError, ValueError):
        return
    if owner is not None:
        private = private_channel_identity(payload) is not None
        _note_status_write(_view(server), GatewayControlScope(actor, channel, session), owner, private=private,
                           reference=_ACCEPTED_INPUT_REFERENCE_PREFIX + request_id)


@dataclass(eq=False)
class _StatusWatch:
    key: str
    entry: object
    view: ReadView
    since: float
    required: int
    binding_version: str | None = None
    binding_publication: object | None = None
    binding_delivery_view: ReadView | None = None
    _wake: Callable | None = field(default=None, init=False, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)
    _scope_replaced: bool = field(default=False, init=False, repr=False)

    def start(self, wake):
        self._wake = wake
        self._scope_replaced = not self.view.subscribe_published(self.entry, wake)
        # 补上交接至订阅前已发表的帧；已断开的连接立即解除登记。
        if self._closed:
            self.entry.unsubscribe_published(wake)
            self._wake = None
        elif self.changed(self.read_stamp()):
            wake(None)

    def cancel_pending(self):
        self._closed = True
        wake, self._wake = self._wake, None
        if wake is not None:
            self.entry.unsubscribe_published(wake)

    @property
    def source_key(self):
        return ("conversation_status", self.key, id(self.entry))

    def read_stamp(self):
        snapshot = self.entry.snapshot
        return snapshot, self.entry.last_error

    def changed(self, stamp):
        snapshot, error = stamp
        return self._scope_replaced or bool(error) or (snapshot is not None
            and snapshot.built_monotonic >= self.since and snapshot.applied_seq >= self.required)


def read_snapshot_conversation_control(server, scope, *, handler=None, body=None) -> dict | None:
    """热读只返回该身份已发表快照；冷读可让原连接等待后台首次采集。"""

    if not (scope.user_id and scope.channel and scope.conversation_id):
        return _unavailable("CONVERSATION_STATUS_SCOPE_REQUIRED", "请使用已认证的当前会话编号重新查询。")
    agent = server.agent
    config = getattr(agent, "config", None)
    home_root = getattr(getattr(agent, "home_paths", None), "root", None)
    if config is None or home_root is None:
        return _unavailable("CONVERSATION_STATUS_HOST_UNAVAILABLE", "宿主状态来源尚未就绪，稍后重新查询。")
    payload = _scope_request_payload(scope)
    private = private_channel_identity(payload) is not None
    dynamic = (private and getattr(config, "gateway_per_user_owner_scoping", False)
               and _admin_channel_identity_enabled_for_config(config))
    owner = None
    publication = getattr(server, "admin_binding_publication", None) if dynamic else None
    if dynamic and publication is None:
        return _scope_unavailable()
    binding = publication.current() if publication is not None else None
    if dynamic:
        # 此键仅用于认证主体公平排队；每帧另绑定已核实的原 owner 和绑定版本。
        owner_key, key = _private_scope_key(scope)
    else:
        try:
            owner = scope.resolved_owner or request_worker._resolve_request_owner_from_config(config, payload, home_root)
        except (OSError, TypeError, ValueError, RuntimeError, DataCorruptionError):
            return _scope_unavailable()
        owner_key, key = _scope_key(scope, owner)
    previous = bounded_http_server.current_deferred_watch()
    if previous is not None and (not isinstance(previous, _StatusWatch) or previous.key != key):
        return _scope_unavailable()
    if previous is not None and previous.binding_version is not None and publication is not None:
        if publication.supports_hot_reads and (binding is None or binding.version != previous.binding_version):
            if binding is None:
                request_admin_binding_refresh(server)
            return _scope_unavailable()
    now = time.monotonic()
    view = _view(server)
    cached = view.peek_published(key) if dynamic else None
    previous_page = cached.data if cached is not None else {}
    writer = previous_page.get("writer")
    needs_binding = dynamic and (binding is None or binding.version != previous_page.get("binding_version"))
    needs_writer = writer and writer[2] < view.published_sequence(writer[0], writer[1])
    since = previous.since if previous is not None else now if needs_binding or needs_writer else float("-inf")
    if publication is not None and binding is None and publication.supports_hot_reads:
        request_admin_binding_refresh(server)
    paths = server.paths
    def active_model_name(actual_owner, thread_id):
        from .my_permissions_http import _resident_owner_agent

        loaded = _resident_owner_agent(agent, actual_owner)
        return active_thread_model_name(loaded, thread_id) if loaded is not None else ""

    view_scope = GatewayControlScope(
        scope.user_id, scope.channel, scope.conversation_id, active_model_name=active_model_name,
    )

    def build():
        observed = None
        if publication is not None:
            observed = publication.current() or publication.refresh()
            if observed is None:
                return {"result": _scope_unavailable()}, "unknown"
        try:
            actual = owner or request_worker._resolve_request_owner_from_config(config, payload, home_root, binding_snapshot=observed)
        except (OSError, TypeError, ValueError, RuntimeError, DataCorruptionError):
            return {"result": _scope_unavailable()}, "unknown"
        access = CommandAccessContext(
            surface="local" if supports_transcript_delivery(scope.channel) else "im",
            is_admin=actual == OwnerIdentity.local_main(), private_chat=private,
        )
        if error := command_access_error(COMMAND_INDEX["status"], access, ""):
            return {"result": _unavailable(error, "当前身份或入口不能使用此命令。输入 /help 查看可用命令。")}, "unknown"
        actual_owner, actual_key = _scope_key(scope, actual)
        seq, refs = view.write_references(actual_owner, actual_key)
        if observed is not None and not publication.supports_hot_reads:
            # 已重新核对本票据的 owner，只复用相同版本、写水位与原业务采集期限内的帧。
            retained = view.peek_published(key)
            page = retained.data if retained is not None else {}
            published_writer = page.get("writer")
            if (published_writer and page.get("binding_version") == observed.version
                    and tuple(published_writer[:2]) == (actual_owner, actual_key) and published_writer[2] >= seq
                    and time.monotonic() - page["sampled"] < view.refresh_interval_seconds):
                return page, retained.coverage
        request_ids = tuple(ref.removeprefix(_ACCEPTED_INPUT_REFERENCE_PREFIX)
                            for ref in refs if ref.startswith(_ACCEPTED_INPUT_REFERENCE_PREFIX))
        result, coverage = build_gateway_status_snapshot(
            paths, view_scope, config, home_root, actual, request_ids[-_STATUS_INPUT_POINT_READ_MAX_ENTRIES:],
        )
        page = {"result": result, "writer": (actual_owner, actual_key, seq)}
        if observed is not None:
            page.update(binding_version=observed.version, sampled=time.monotonic(), captured_at=time.time())
        return page, coverage

    stamp = partial(directory_stamp, (paths.inbox, paths.processing))
    entry = view.request_published(key, build, owner=owner_key, stamp=stamp, requested_after=since)
    if (entry is None and previous is None and writer and not needs_writer and not publication.supports_hot_reads
            and now - previous_page["sampled"] < view.refresh_interval_seconds):
        # 同时刷新抢不到队列时可选原业务帧。每个 socket 仍须独自核对绑定；真实写水位仍优先。
        since = cached.built_monotonic
        entry = view.request_published(key, build, owner=owner_key, stamp=stamp, requested_after=since)
    if entry is None:
        required = view.published_sequence(owner_key, key)
        return _snapshot_pending(write=bool(required or needs_writer), snapshot=None if dynamic else view.peek_published(key))
    snapshot = entry.snapshot
    required = max(entry.write_seq, view.published_sequence(owner_key, key))
    can_deliver = publication is None or publication.supports_hot_reads or previous is not None
    if snapshot is not None and snapshot.built_monotonic >= since and can_deliver:
        data = previous_page if snapshot is cached else snapshot.data
        writer = data.get("writer")
        writer_required = view.published_sequence(writer[0], writer[1]) if writer else 0
        required = max(required, writer_required)
        if snapshot.applied_seq >= required and (not writer or writer[2] >= writer_required):
            current = (not entry.last_error and snapshot.coverage == "complete"
                       and now - data.get("sampled", snapshot.published_monotonic) < view.refresh_interval_seconds)
            state = "ready" if current else "stale"
            meta = _snapshot_meta(snapshot, state)
            if "captured_at" in data:
                meta["captured_at"] = data["captured_at"]
            result = {**data["result"], "read_view": meta}
            if dynamic and writer:
                expected = data["binding_version"]
                if not publication.supports_hot_reads:

                    def deliver(binding):
                        accepted = binding is not None and binding.version == expected
                        handler._send_json(200, result if accepted else _scope_unavailable())

                    if previous is not None and bounded_http_server.schedule_deferred_binding_delivery(
                        handler, previous, publication, expected, deliver,
                    ):
                        return None
                    return _scope_unavailable()
                valid = (bounded_http_server.verified_delivery_binding(previous, publication, expected)
                         if previous is not None else publication.current())
                if valid is None or valid.version != expected:
                    return _scope_unavailable()
            return result
    defer = getattr(getattr(handler, "server", None), "defer_http_response", None)
    if entry.last_error and not required:
        result = _unavailable("CONVERSATION_STATUS_SNAPSHOT_PENDING",
                              f"会话状态来源暂不可用（{entry.last_error}），请稍后重新查询同一会话。")
        return {**result, "read_view": _snapshot_meta(None, "unavailable")}
    if previous is None and callable(defer) and not entry.last_error:
        # 首次原件探测可能把卷判为不可观察；原票据保留通道，恢复时按并发恢复工位决定是否逐连接重验。
        watch = _StatusWatch(key, entry, view, since, required, binding.version if binding is not None else None,
                             publication)
        wait = _status_wait_seconds(config)
        admission = http_admission.get()
        if defer(handler, body, owner_id=owner_key, scope_key=(key,), watch=watch, seconds=wait,
                 start_at=admission.enqueued_at if admission else None):
            return None
    return _snapshot_pending(write=bool(required), snapshot=snapshot)


def _scope_unavailable():
    return _unavailable("CONVERSATION_STATUS_SCOPE_UNAVAILABLE", "无法核验当前身份的会话范围，请刷新授权后重新查询。")


def _snapshot_meta(snapshot, state):
    if snapshot is None:
        return {"generation": 0, "version": 0, "applied_seq": 0, "captured_at": 0.0, "published_at": 0.0,
                "coverage": "unknown", "state": state}
    return {**snapshot.meta(state), "version": snapshot.generation, "captured_at": snapshot.published_at}


def _snapshot_pending(*, write, snapshot):
    if write:
        result = _unavailable("CONVERSATION_STATUS_WRITE_PENDING",
                              "本会话已有确认提交，状态快照尚待刷新。请重新查询同一会话。")
    else:
        result = _unavailable("CONVERSATION_STATUS_SNAPSHOT_PENDING", "当前会话状态尚未发布，稍后重新查询。")
    return {**result, "read_view": _snapshot_meta(snapshot, "initializing")}


def _unavailable(code: str, message: str) -> dict:
    return {
        "kind": "status", "status": "control", "disposition": "system_command",
        "ok": False, "request_id": "", "message": message, "error_code": code,
        "effect_outcome": "not_started",
    }
