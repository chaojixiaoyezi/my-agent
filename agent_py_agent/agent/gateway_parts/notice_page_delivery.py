"""在已准入的同一停泊连接内生成一次通知页，仅原认证路由可取走结果。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial

from ..common import hot_json
from .request_event_hub import bind_notice_target, notice_hint_source

_REUSE_NEEDS_BINDING_RECHECK = object()
_REUSE_BINDING_DENIED = object()


@dataclass(frozen=True)
class NoticePage:
    payload: bytes
    owner_id: str
    thread_id: str
    watch: object
    idle: bool
    binding: tuple | None
    reuse_check: Callable[[], bool] | None = None
    reuse_binding: tuple | None = None
    reuse_watermark_check: Callable[[], bool] | None = None

    @classmethod
    def freeze(
        cls,
        page,
        *,
        owner_id,
        watch,
        options,
        binding,
        reuse_check=None,
        reuse_binding=None,
        reuse_watermark_check=None,
    ):
        idle = (page.get("ok") and page.get("binding_state") == "confirmed"
                and page.get("cursor") == options["after"] and page.get("event_cursor") == options["event_after"]
                and page.get("event_stream_id") == options["event_stream_id"]
                and not any(page.get(key) for key in ("notices", "transcript_events", "agent_permission_requests",
                                                      "cursor_reset", "events_truncated")))
        return cls(hot_json.dumps(page, ensure_ascii=False).encode("utf-8"), owner_id,
                   page.get("thread_id", ""), watch, bool(idle), binding,
                   reuse_check if idle else None, reuse_binding if idle else None,
                   reuse_watermark_check if idle else None)


class NoticePageDelivery:
    def __init__(self, *, scope, owner_key, owner, publication, binding_version, resolve_binding,
                 shared_refresh, binding_view, view, build, seconds, source_timeout, hub):
        self.scope = scope
        self._owner = owner_key
        self.owner_identity = owner
        self._publication = publication
        self.binding_delivery_view = binding_view
        self._rechecking_binding = False
        self.binding_version = binding_version
        self.awaiting_owner = owner is None
        self.claim_owner = None
        self._resolve_binding = resolve_binding
        self._shared_refresh = shared_refresh
        self._binding_entry = None
        self._view = view
        self._build = build
        self._immediate = seconds <= 0
        self._waiting = seconds > 0
        self._source_timeout = source_timeout
        self._hub = hub
        self._page = None
        self.source_key = ('notice_page', scope.channel, scope.user_id, scope.conversation_id)
        self.notice_source = None
        self._watch = None
        self._wake = None
        self._future = None
        self._result = None
        self._expired = False

    @property
    def binding_publication(self):
        # 未取得业务页的拒绝/截止无需再排进可能仍阻塞于首次授权的读取工位。
        return self._publication if self._result is not None and isinstance(self._result[1], NoticePage) else None

    def start(self, wake):
        """预留的原 socket 已加入 reactor 后才申请读作业，断开可撤销排队项。"""
        self._wake = wake
        if self.awaiting_owner and self._publication.supports_hot_reads:
            self._binding_entry = self._shared_refresh()
        else:
            self._start_read()

    def _start_read(self, *, refresh_binding=False):
        self._watch = None
        self._rechecking_binding = (refresh_binding and self._publication is not None
                                    and not self._publication.supports_hot_reads)
        try:
            if self.awaiting_owner or self._rechecking_binding:
                view, read = self.binding_delivery_view, self._publication.refresh
            else:
                view, read = self._view, partial(self._build, self.owner_identity, self.binding_version)
            self._future = view.submit_owner_read(self._owner, read)
        except (RuntimeError, OSError) as exc:
            self._result = (503, {'ok': False, 'error_code': 'GATEWAY_HTTP_PARK_UNAVAILABLE',
                                  'message': f'通知读取工作无法启动（{type(exc).__name__}），请保留游标重连。',
                                  'effect': 'not_started'})
        else:
            if self._future is None:
                self._result = (503, {'ok': False, 'error_code': 'GATEWAY_HTTP_PARK_UNAVAILABLE',
                                      'message': '通知读取工作队列暂忙，请保留游标重连。',
                                      'effect': 'not_started'})
                return
            self._future.add_done_callback(self._wake)

    def cancel_pending(self):
        if self._future is not None:
            future, self._future = self._future, None
            future.cancel()
        self._wake = None
        self._build = self.claim_owner = self._resolve_binding = self._shared_refresh = None

    def read_stamp(self):
        # 同 owner/会话的一批连接共用此临时表，每个实际绑定源只观察一次。
        return {}

    def changed(self, stamps):
        if self._result is not None:
            return True
        if self.awaiting_owner and self._future is None:
            current = self._publication.current()
            if current is not None:
                return self._accept_owner(current)
            if not self._publication.supports_hot_reads:
                self._start_read()
            elif self._binding_entry is None or self._binding_entry.last_error or (
                    self._binding_entry.attempts and not self._binding_entry.building and not self._binding_entry.queued):
                return self._accept_owner(None)
            return self._result is not None
        if self._future is not None and self._future.done():
            try:
                value = self._future.result()
            except Exception as exc:
                self._result = (503, {"ok": False, "error_code": "GATEWAY_HTTP_PARK_UNAVAILABLE",
                                      "message": f"通知来源作业未能发表（{type(exc).__name__}），请用原游标重读。",
                                      "effect": "not_started"})
                return True
            self._future = None
            if self.awaiting_owner:
                return self._accept_owner(value)
            if self._rechecking_binding:
                if value is None or value.version != self.binding_version:
                    self._result = self.binding_denied()
                    return True
                self._start_read()
                return self._result is not None
            if value is _REUSE_BINDING_DENIED:
                self._result = self.binding_denied()
                return True
            if value is _REUSE_NEEDS_BINDING_RECHECK:
                self._start_read(refresh_binding=True)
                return self._result is not None
            page = value
            self._page = page
            if not (self._waiting and not self._expired and page.idle and page.watch is not None):
                self._result = (200, page)
                return True
            root = page.watch.source_key[0]
            bind_notice_target(root, self._hub, page.owner_id)
            if page.thread_id:
                self.notice_source = notice_hint_source(root, page.thread_id)
            self._watch = page.watch
        if self._watch is not None:
            if not self._expired:
                key = (self._watch.source_key, self._page.thread_id)
                if key not in stamps:
                    stamps[key] = self._watch.read_stamp()
                if not self._watch.changed(stamps[key]):
                    return False
                self._waiting = False
                self._start_read(refresh_binding=True)
                return self._result is not None
            # 到期路径在共享停泊 reactor 上严禁做任何阻塞 os.stat：仅做纯内存水位/热绑定预筛，
            # 路径 stamp 核验与条件回退全读一律提交到已有并发 ReadView("conversation_status") 工位。
            self._waiting = False
            if self._can_attempt_reuse_in_memory():
                self._start_expiry_reuse_or_rebuild()
            else:
                self._start_read(refresh_binding=True)
        return self._result is not None

    @staticmethod
    def _watch_strictly_unchanged(watch, stamp) -> bool:
        if watch is None or not isinstance(stamp, tuple) or len(stamp) != 2:
            return False
        before = getattr(watch, "_before", None)
        if not isinstance(before, tuple) or len(before) != 2:
            return False
        previous_source, previous_transcript = before
        source, transcript = stamp
        if previous_source is None or source is None or previous_transcript is None or transcript is None:
            return False
        return source == previous_source and transcript == previous_transcript and not watch.changed(stamp)

    def _can_attempt_reuse_in_memory(self) -> bool:
        """仅检查纯内存状态（零文件系统 syscall），避免在共享停泊 reactor 上阻塞其他 owner。"""
        page = self._page
        if (page is None or not page.idle or not page.thread_id or not page.owner_id
                or page.reuse_check is None or self.awaiting_owner or self.owner_identity is None
                or self._view is None or self._build is None):
            return False
        if self._publication is not None and self._publication.supports_hot_reads:
            current = self._publication.current()
            if current is None or current.version != self.binding_version:
                return False
        if page.reuse_watermark_check is not None:
            try:
                if not page.reuse_watermark_check():
                    return False
            except Exception:
                return False
        return True

    def _start_expiry_reuse_or_rebuild(self) -> None:
        watch = self._watch
        page = self._page
        build = self._build
        owner_identity = self.owner_identity
        binding_version = self.binding_version
        publication = self._publication
        resolve_binding = self._resolve_binding
        self._watch = None
        self._rechecking_binding = False

        def verify_or_rebuild():
            unchanged = False
            try:
                stamp = watch.read_stamp()
                unchanged = self._watch_strictly_unchanged(watch, stamp)
            except Exception:
                unchanged = False
            if unchanged and publication is not None and publication.supports_hot_reads:
                current = publication.current()
                if current is None or current.version != binding_version:
                    return _REUSE_BINDING_DENIED
                try:
                    if resolve_binding(current)[0] != owner_identity:
                        return _REUSE_BINDING_DENIED
                except (OSError, TypeError, ValueError, RuntimeError):
                    return _REUSE_BINDING_DENIED
            if unchanged:
                try:
                    unchanged = bool(page.reuse_check())
                except Exception:
                    unchanged = False
            if unchanged:
                return replace(
                    page,
                    binding=page.binding or page.reuse_binding,
                    reuse_check=None,
                    reuse_binding=None,
                    reuse_watermark_check=None,
                )
            if publication is not None:
                if not publication.supports_hot_reads:
                    return _REUSE_NEEDS_BINDING_RECHECK
                current = publication.current()
                if current is None or current.version != binding_version:
                    return _REUSE_BINDING_DENIED
            return build(owner_identity, binding_version)

        try:
            self._future = self._view.submit_owner_read(self._owner, verify_or_rebuild)
        except (RuntimeError, OSError) as exc:
            self._result = (503, {'ok': False, 'error_code': 'GATEWAY_HTTP_PARK_UNAVAILABLE',
                                  'message': f'通知读取工作无法启动（{type(exc).__name__}），请保留游标重连。',
                                  'effect': 'not_started'})
        else:
            if self._future is None:
                self._result = (503, {'ok': False, 'error_code': 'GATEWAY_HTTP_PARK_UNAVAILABLE',
                                      'message': '通知读取工作队列暂忙，请保留游标重连。',
                                      'effect': 'not_started'})
                return
            self._future.add_done_callback(self._wake)

    def _accept_owner(self, snapshot):
        if snapshot is None:
            self._result = self.binding_denied()
            return True
        try:
            owner, key = self._resolve_binding(snapshot)
        except (OSError, TypeError, ValueError, RuntimeError) as exc:
            self._result = self.binding_denied(type(exc).__name__)
            return True
        if not self.claim_owner(key):
            self._result = (503, {"ok": False, "error_code": "GATEWAY_HTTP_PARK_LIMIT",
                                  "message": "当前通知所有者的等候名额已满，请保留游标稍后重新查询。",
                                  "effect": "not_started"})
            return True
        self.owner_identity, self._owner, self.binding_version = owner, key, snapshot.version
        self.awaiting_owner = False
        self._start_read()
        return self._result is not None

    @staticmethod
    def binding_denied(reason="绑定已更改或权威不可用"):
        return 403, {"ok": False, "error_code": "NOTICE_WAIT_OWNER_UNAVAILABLE",
                     "message": f"本次通知归属无法核验（{reason}），请保留游标重新连接。", "effect": "not_started"}

    def source_deadline(self, now):
        """长询到点时，不管一直没变化还是刚看到变化正在重读，都只再给一次来源预算；wait=0 的预算开头已给过，不再给。"""
        if self.awaiting_owner:
            return None
        if self._immediate or self._expired:
            self.changed({})
            return None
        self._expired = True
        return None if self.changed({}) else now + self._source_timeout

    def response(self, scope):
        if self.scope != scope:
            return self.binding_denied("认证范围已变更")
        if self._result is not None:
            return self._result
        return 503, {'ok': False, 'error_code': 'GATEWAY_HTTP_RESUME_UNAVAILABLE',
                     'message': '在本次来源读取期限内未取得通知页，请保留游标重读。', 'effect': 'not_started'}
