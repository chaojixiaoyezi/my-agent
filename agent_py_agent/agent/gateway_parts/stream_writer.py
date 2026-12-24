# LLM: Gateway 流出口组合请求缓冲、公开投影、审批和等待 mixin；执行权及最终结果由调用方提交，等待关闭只拦展示。
# 事件先写原chunk再投影；仅显式 stream 订阅保留有界且可撤回的安全候选，权威正文仍来自原sealed-call commit。
# 思考首块即时发布，其后有界字符/时间合批，跨块重新净化且在任何非思考事件前排空。
# 模块用途: 将模型、工具、思考与控制过程有序写给客户端，合批高频思考并保留脱敏和迟到读取边界。
from __future__ import annotations

import json
import os
import stat
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from ..common.agent_time import now as display_now

# 进度正文与代次凭据在同一原文件锁下发表。
from ..common.json_io import append_private_text_unlocked as append_private_text
from ..common.json_io import locked_json_path, path_thread_lock
from ..common.nofollow_fs import (
    ensure_private_dir,
    file_descriptor_change_ns,
    file_identity_snapshot,
    open_private_lock_beneath,
)
from ..conversation.channels import (
    project_host_paths_for_channel,
    redact_structured_identifiers,
)
from ..conversation.compact_progress import normalize_conversation_compact_progress
from ..conversation.context_usage import public_context_usage_identity
from ..conversation.tool_input_progress import public_tool_input_progress
from ..tooling.host_output_redaction import TurnHoldingHandle
from .approval_session import ToolApprovalSessionCache
from .progress_text_delta import TextDeltaBuffer
from .stream_approval import StreamApproval, StreamApprovalRequestOptions
from .stream_events import (
    active_turn_input_event,
    begin_thinking_flush,
    claim_deferred_closeout,
    close_writer_sinks_now,
    complete_thinking_flush,
    drain_orphaned_deferred_events,
    drain_thinking_delta_text,
    incomplete_display_snapshot,
    provider_retry_event,
    public_context_compaction_payload,
    public_context_usage_payload,
    schedule_thinking_flush_timer,
    thinking_event,
    wait_thinking_flush_idle,
)
from .stream_liveness import StreamLiveness

# 分块流刷新间隔 0.08 秒：输出攒够 128 字符或超时即推给对端。
_CHUNK_STREAM_FLUSH_INTERVAL_SECONDS = 0.08
# 分块流攒满 128 字符即刷新：低延迟又不至于每字一包。
_CHUNK_STREAM_FLUSH_CHARS = 128


def chunk_file_stamp(fd, info):
    return _chunk_stamp(info, file_descriptor_change_ns(fd, info))


def _chunk_stamp(info, change_ns):
    if change_ns is None or info.st_nlink != 1:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mode, info.st_mtime_ns, change_ns)


def _chunk_stamp_for_append(path):
    try:
        return _chunk_stamp(*file_identity_snapshot(path))
    except OSError:
        return None


def _publish_chunk_witness(path, before, after, length):
    from .progress_reader import progress_append_generation, progress_append_witness_bytes

    if after is None or (before is None and after[2] != length) or (
        before is not None and (before[:2] != after[:2] or before[2] + length != after[2])
    ):
        return
    generation = progress_append_generation(path, before) or uuid.uuid4().hex
    record = progress_append_witness_bytes(generation, after)
    # 复用随原流退役的私有锁文件。保留 Windows 锁定的第一个字节，不替换锁 inode。
    fd = open_private_lock_beneath(path.parent, (path.name + ".lock",))
    if hasattr(os, "pwrite"):
        # 固定偏移覆盖，不为每条凭据构造可读写缓冲区或移动文件游标。
        try:
            written = 0
            while written < len(record):
                step = os.pwrite(fd, record[written:], 1 + written)
                if not step:
                    raise OSError("流式追加凭据写入未前进，读取时需复核原文")
                written += step
            os.ftruncate(fd, 1 + written)
        finally:
            os.close(fd)
        return
    with os.fdopen(fd, "r+b") as handle:
        handle.seek(1)
        handle.write(record)
        handle.truncate()


def _append_chunk_with_witness(path, line, still_current):
    ensure_private_dir(path.parent)
    with locked_json_path(path):
        if still_current is not None and not still_current():
            return
        before = _chunk_stamp_for_append(path)
        append_private_text(path, line)
        after = _chunk_stamp_for_append(path)
        try:
            _publish_chunk_witness(path, before, after, len(line.replace("\n", os.linesep).encode("utf-8")))
        except OSError:
            # 正文已提交；提示仍应发送，读方在缺少匹配凭据时核原字节。
            pass


# LLM: Gateway execution 只调用 writer 的显式 typed 接口；普通 callable/IM sink 没有该能力时保持静默而不写自然语言 fallback。
# 函数用途: 将 canonical compact generation 前进投影到支持该事件的客户端流。
def publish_gateway_compact_boundary(on_chunk: object, generation: int) -> None:
    writer = getattr(on_chunk, "write_compact_boundary", None)
    if callable(writer):
        writer(generation)


# 活跃请求流描述符表：路径 -> (fd, byte_offset, st_dev, st_ino, generation)，由各自 path_thread_lock 互斥。
_OPEN_CHUNK_STREAMS: dict[str, tuple[int, int, int, int, str]] = {}


def _is_kept_processing_chunk_path(chunk_path: Path) -> bool:
    if not chunk_path.name.endswith(".chunks.jsonl"):
        return False
    parent = chunk_path.parent
    if parent.name != "processing" or parent.parent.name != "requests":
        return False
    from ..user_space import kept_files

    gw_root = parent.parent.parent
    if not kept_files.is_enabled(gw_root, scope="gateway"):
        return False
    kept_files.register_close_hook(close_all_chunk_streams)
    return True


def active_chunk_generation(path: Path, stamp: tuple[object, ...] | None) -> str | None:
    if stamp is None or len(stamp) < 3:
        return None
    entry = _OPEN_CHUNK_STREAMS.get(os.path.abspath(os.fspath(path)))
    if entry is None:
        return None
    _fd, offset, dev, ino, generation = entry
    if (stamp[0], stamp[1]) == (dev, ino) and int(stamp[2]) <= offset:
        return generation
    return None


def _open_held_chunk_fd_unlocked(chunk_path: Path) -> tuple[int, int, int, int, str]:
    flags = (
        os.O_WRONLY
        | os.O_APPEND
        | os.O_CREAT
        | (os.__dict__.get("O_NOFOLLOW") or 0)
        | (os.__dict__.get("O_BINARY") or 0)
    )
    try:
        fd = os.open(chunk_path, flags, 0o600)
    except FileNotFoundError:
        ensure_private_dir(chunk_path.parent)
        fd = os.open(chunk_path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("chunk stream must be a regular file")
        if os.name != "nt" and stat.S_IMODE(info.st_mode) & 0o077:
            try:
                os.fchmod(fd, 0o600)
            except OSError:  # keep: append still proceeds when existing owner cannot fchmod
                pass
    except BaseException:
        os.close(fd)
        raise
    return fd, int(info.st_size), int(info.st_dev), int(info.st_ino), uuid.uuid4().hex


def _write_held_chunk_line_unlocked(chunk_path: Path, raw: bytes) -> int:
    key = os.path.abspath(os.fspath(chunk_path))
    entry = _OPEN_CHUNK_STREAMS.get(key)
    if entry is None:
        entry = _open_held_chunk_fd_unlocked(chunk_path)
        _OPEN_CHUNK_STREAMS[key] = entry
    fd, offset, dev, ino, generation = entry
    try:
        written = 0
        while written < len(raw):
            step = os.write(fd, raw[written:])
            if step <= 0:
                raise OSError("chunk stream write made no progress")
            written += step
    except BaseException:
        _OPEN_CHUNK_STREAMS.pop(key, None)
        try:
            os.close(fd)
        except OSError:  # keep: preserve original write error during broken fd teardown
            pass
        raise
    new_offset = offset + len(raw)
    _OPEN_CHUNK_STREAMS[key] = (fd, new_offset, dev, ino, generation)
    return new_offset


def close_chunk_stream(chunk_path: Path) -> None:
    from ..concurrency.lock_order import category_for_path, ordered_lock

    key = os.path.abspath(os.fspath(chunk_path))
    if key not in _OPEN_CHUNK_STREAMS:
        return
    handle = path_thread_lock(chunk_path)
    with ordered_lock(category_for_path(chunk_path, None), handle.lock, observed_path=chunk_path):
        entry = _OPEN_CHUNK_STREAMS.pop(key, None)
    if entry is not None:
        try:
            os.close(entry[0])
        except OSError:  # absent: fd already closed during teardown
            pass


def close_all_chunk_streams(gw_root: Path | None = None) -> None:
    prefix = os.path.abspath(os.fspath(gw_root)) + os.sep if gw_root is not None else ""
    targets = [Path(k) for k in list(_OPEN_CHUNK_STREAMS) if not prefix or k.startswith(prefix)]
    for target in targets:
        close_chunk_stream(target)


# LLM: 仅准备原请求的 chunk 目录；事件文件由首次追加创建，回答期间持续持有句柄，终态收口时写入 kept_files 后删除。
#   目录缺失时经统一私有原语逐级按 0700 新建（pbfix 口径：中间层同样 0700）；已存在的目录一律不动。
# 函数用途: 建立流文件所在目录并返回既有路径和创建时刻。
def open_chunk_stream(chunk_path: Path) -> tuple[Path, float]:
    ensure_private_dir(chunk_path.parent)
    return chunk_path, time.time()


# LLM: 公开流事件先经共用凭据净化再落盘，kind/数字/操作身份保持；客户端不得再解析正文猜状态。
#   kept 模式下在 requests/processing/<id>.chunks.jsonl 持有单一追加句柄，每事件一次 write，无 .lock、无每次 stat。
# 函数用途: 追加 typed 流事件；可选谓词在原文件锁后复核，展示故障不改变请求结果。
def write_chunk_event(chunk_path: Path, payload: dict[str, object], *, still_current: Callable[[], bool] | None = None) -> None:
    from ..common.log_redaction import redact_sensitive_value
    from ..concurrency.lock_order import category_for_path, ordered_lock

    try:
        line = json.dumps(redact_sensitive_value({"t": time.time(), **payload}), ensure_ascii=False)
        if _is_kept_processing_chunk_path(chunk_path):
            handle = path_thread_lock(chunk_path)
            with ordered_lock(category_for_path(chunk_path, None), handle.lock, observed_path=chunk_path):
                if still_current is not None and not still_current():
                    return
                new_offset = _write_held_chunk_line_unlocked(chunk_path, (line + "\n").encode("utf-8"))
        else:
            committed = [still_current is None]

            # LLM: Mirror the original predicate result under the private append lock; the hub is only touched after append exits.
            # 函数用途: 记住原落盘末门是否通过，拒绝的迟到事件不发送唤醒。
            def current():
                committed[0] = bool(still_current())
                return committed[0]

            _append_chunk_with_witness(chunk_path, line + "\n", current if still_current is not None else None)
            if not committed[0]:
                return
            new_offset = None
        if payload.get("kind") in {"permission_requested", "permission_resolved"}:
            from ..local_storage.owner_read_index import note_pending_projection_dirty

            note_pending_projection_dirty(chunk_path.parent, "processing_approvals")
        from .request_event_hub import hub_for_paths, notify_chunk_written
        if hub_for_paths(chunk_path) is not None:
            notify_chunk_written(
                chunk_path,
                offset=chunk_path.stat().st_size if new_offset is None else new_offset,
                attempt_id=str(payload.get("execution_attempt_id") or ""),
            )
    except OSError:  # keep: display stream I/O failure never aborts canonical turn execution
        pass


# LLM: 排队复用原 writer 的脱敏出口与关闭谓词；落盘/投影前重核，不能复活已关闭的等待展示。
# 函数用途: 白名单化并发布仍有效的排队通知，关闭后的迟到通知不再写原流。
def _write_provider_queue_event(writer, value: object) -> None:
    from .stream_events import provider_queue_event

    # LLM: 仅展示资格，不改变队列/调用生命周期，原文件锁内还会复核同一谓词。
    # 函数用途: 在每次落盘或投影之前读取原 writer 的关闭状态。
    def current() -> bool:
        return not getattr(writer, "_liveness_closed", False)

    if payload := provider_queue_event(value):
        writer._write_event(payload, still_current=current)


# LLM: BufferedChunkStreamWriter 是 Gateway run 的公开事件出口；审批与富 transcript 必须分别来自显式客户端能力，普通客户端不得收到思考或大段工具展示数据。
# 公开事件先沿原chunk落盘再投影sink；thinking首块即时、后续合批并在原事件边界排空，显示故障不能中止请求。
# 类用途: 缓冲宿主事件与思考增量，提交完整模型公开正文；显式绑定的 stream 候选独立可撤回，不向默认轮询公开。
@dataclass
class BufferedChunkStreamWriter(StreamLiveness):
    """Persist committed model replies and typed host/tool events."""

    chunk_path: Path
    flush_interval_seconds: float = _CHUNK_STREAM_FLUSH_INTERVAL_SECONDS
    flush_chars: int = _CHUNK_STREAM_FLUSH_CHARS
    _buffer: list[str] = field(default_factory=list)
    _buffer_chars: int = 0
    _last_flush_at: float = field(default_factory=time.monotonic)
    _verbose_level: str = "off"
    _final_only: bool = field(default=False, init=False)
    # LLM: 非rich设置行延到本writer首个实际发布事件之前补写（MSG-023 B）：纯final-only短受理轮/零事件writer不落chunk；
    #   首发之后的档位变化仍即时写出。两标志只在_commit_lock内与补写配对，不建立第二条发送路径。
    _settings_pending: bool = field(default=False, init=False, repr=False)
    _published_any: bool = field(default=False, init=False, repr=False)
    _im_preview_max_chars: int = 100
    _display_timezone: str = ""
    im_approval_agent: object | None = field(default=None, repr=False)
    _committed_model_calls: set[str] = field(default_factory=set)
    _commit_lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)
    _commentary_emitted: bool = False
    _committed_commentary: list[str] = field(default_factory=list)
    _tool_input_active: bool = False
    _identifier_redactions: tuple[tuple[object, str], ...] = ()
    _observed_tool_rounds: int = 0
    # LLM: 此通道字段保持交付/审批路由事实；完整路径展示另读服务端请求级标志，
    #   未获例外的外部/未知通道仍收敛成 basename，不得从正文判断或整体取消脱敏。
    delivery_channel: str = ""
    # 服务端请求级展示资格与路由分离；关键字字段不挤占既有位置参数。
    preserve_host_paths: bool = field(default=False, kw_only=True)
    # 每个工具开始之前调用：回合要继续跑下去了，把攒着没写的先写掉。
    before_tool: Callable[[], object] = field(default=lambda: None, kw_only=True, repr=False)
    interactive_approvals: bool = False
    rich_transcript: bool = False
    main_activity_sink: object | None = field(default=None, repr=False)
    transcript_sink: object | None = field(default=None, repr=False)
    _approval: StreamApproval = field(init=False, repr=False)
    approval_mode_decision_provider: Callable | None = field(default=None, repr=False)
    thinking_flush_chars: int = 256
    thinking_flush_interval_seconds: float = 0.25
    _thinking_buffer: list[str] = field(default_factory=list, init=False, repr=False)
    _thinking_pending_final: bool = field(default=False, init=False, repr=False)
    _thinking_pending_nonfinal: bool = field(default=False, init=False, repr=False)
    _thinking_publishing_tid: int | None = field(default=None, init=False, repr=False)
    _thinking_cond: threading.Condition = field(init=False, repr=False)
    _defer_close_sinks: bool = field(default=False, init=False, repr=False)
    _defer_prepare_final: bool = field(default=False, init=False, repr=False)
    # LLM: 记录当前正在锁外执行延后prepare_final收口的活跃线程tid，使并发close/prepare_display_history托管至该线程收尾。
    _closeout_running_tid: int | None = field(default=None, init=False, repr=False)
    _deferred_after_thinking: list[tuple[dict[str, object], Callable[[], bool] | None]] = field(default_factory=list, init=False, repr=False)
    _thinking_buffer_chars: int = field(default=0, init=False)
    _last_thinking_flush_at: float = field(default=0.0, init=False)
    _thinking_emitted: bool = field(default=False, init=False)
    text_delta_holdback_chars: int = 256
    _text_delta: TextDeltaBuffer = field(init=False, repr=False)
    conversation_thread_id: str = field(default="", init=False)
    _conversation_identity: dict[str, object] = field(default_factory=dict, init=False, repr=False)
    _turn_credential_redaction: object | None = field(default=None, init=False, repr=False)
    _turn_credential_lease_release: Callable[[], None] | None = field(default=None, init=False, repr=False)
    _credential_output_closed: bool = field(default=False, init=False, repr=False)
    _model_credential_filters: dict[str, object] = field(default_factory=dict, init=False, repr=False)
    _thinking_credential_filter: object | None = field(default=None, init=False, repr=False)

    # LLM: 审批组件只持有同请求的路径和同步输出回调；不会建立新线程、缓存或持久账本。
    # 函数用途: 连接审批交互与本请求的流式发布和刷新边界。
    def __post_init__(self) -> None:
        self._thinking_cond = threading.Condition(self._commit_lock)
        self._approval = StreamApproval(self.chunk_path, self._write_event, self._prepare_permission_request)
        self._text_delta = TextDeltaBuffer(holdback_chars=self.text_delta_holdback_chars,
                                          project=self._project_stream_text)

    def bind_turn_holding_handle(self, handle: TurnHoldingHandle) -> None:
        self.bind_credential_redaction(handle.redaction, holding_handle=handle)

    def bind_credential_redaction(self, turn_redaction: object, *,
                                  holding_handle: TurnHoldingHandle | None = None) -> None:
        """持有跨模型片的脱敏状态，同一回合的重复绑定不产生额外租约。"""
        with self._commit_lock:
            if getattr(self, "_liveness_closed", False) or self._turn_credential_redaction is turn_redaction:
                return
            if holding_handle is not None:
                lease = holding_handle.acquire(self)
                new_release = partial(holding_handle.release, lease) if lease is not None else None
            else:
                attach = getattr(turn_redaction, "_attach_holder_if_managed", None)
                new_release = attach(self) if callable(attach) else None
            old_release = self._turn_credential_lease_release
            self._turn_credential_lease_release = new_release
            self._discard_credential_filters_unlocked()
            if self._thinking_credential_filter is not None:
                self._thinking_credential_filter.discard()
                self._thinking_credential_filter = None
            self._turn_credential_redaction = turn_redaction
        if old_release is not None:
            old_release()

    def _release_credential_turn(self) -> None:
        with self._commit_lock:
            release = self._turn_credential_lease_release
            self._turn_credential_lease_release = None
            self._credential_output_closed = self._turn_credential_redaction is not None
        if release is not None:
            release()

    def _credential_filter_for_call(self, model_call_id: str):
        turn_red = self._turn_credential_redaction
        if turn_red is None or not getattr(turn_red, "active", False):
            return None
        flt = self._model_credential_filters.get(model_call_id)
        if flt is None:
            while len(self._model_credential_filters) >= 32:
                _, evicted = next(iter(self._model_credential_filters.items()))
                self._model_credential_filters.pop(next(iter(self._model_credential_filters)), None)
                discard_fn = getattr(evicted, "discard", None)
                if callable(discard_fn):
                    discard_fn()
            flt = turn_red.new_stream_filter()
            self._model_credential_filters[model_call_id] = flt
        return flt

    def _discard_credential_filters_unlocked(self, model_call_id: str = "") -> None:
        if model_call_id:
            flt = self._model_credential_filters.pop(model_call_id, None)
            if flt is not None and callable(getattr(flt, "discard", None)):
                flt.discard()
            return
        for flt in self._model_credential_filters.values():
            if callable(getattr(flt, "discard", None)):
                flt.discard()
        self._model_credential_filters.clear()

    # LLM: 真实等待前按原次序刷新宿主进度；模型说明已由原工具准入前sealed-call hook提交，不从审批边界确认raw。
    # 函数用途: 在审批请求发布之前排空宿主缓冲，使客户端保持原事件顺序。
    def _prepare_permission_request(self) -> None:
        self.flush()

    # LLM: Gateway writer 的 callable 接口沿 write 的原缓冲，不建立另一条发送路径。
    # 函数用途: 让既有文本回调调用者继续使用同一流出口。
    def __call__(self, text: str) -> None:
        self.write(text)

    # LLM: 非thinking事件先排空已闭合思考缓冲（保留未闭合脱敏前缀）并在思考发布期间排队，防止普通事件越序。
    # 函数用途: 保思考先于后续事件发布，再共用原脱敏、落盘与实时展示出口。
    def _write_event(self, event: dict[str, object], *, still_current: Callable[[], bool] | None = None) -> None:
        if event.get("kind") != "thinking_delta":
            self.flush_thinking_delta(final=False)
            with self._commit_lock:
                if self._thinking_publishing_tid is not None and self._thinking_publishing_tid != threading.get_ident():
                    self._deferred_after_thinking.append((dict(event), still_current))
                    return
        _publish_writer_event(self, event, still_current=still_current)

    # LLM: 默认回调仍丢弃 raw；只有 stream 档位且显式绑定同调用编号时才进入可撤回候选，不改变 sealed commit 或 result。
    # 函数用途: 接收已绑定调用的真实增量，按安全尾部和序号写入订阅流。
    def write_model(self, text: str, *, model_call_id: str = "") -> None:
        with self._commit_lock:
            if self._verbose_level != "stream" or getattr(self, "_liveness_closed", False) or not model_call_id:
                return
            flt = self._credential_filter_for_call(model_call_id)
            if flt is not None:
                text = flt.feed_text(text, final=False)
                if not text:
                    return
            self._text_delta.identifiers = self._identifier_redactions
            self._write_text_events(self._text_delta.append(text, model_call_id=model_call_id))

    # LLM: 生成层须在创建真实调用编号后、发请求前取得此闭包；旧闭包永远携带旧编号，不能跟随当前 writer 身份。
    # 函数用途: 冻结模型调用身份，交给原生成回调使用。
    def bind_model_call(self, model_call_id: str) -> Callable[[str], None]:
        with self._commit_lock:
            if self._verbose_level == "stream" and not getattr(self, "_liveness_closed", False):
                self._write_text_events(self._text_delta.begin(model_call_id))

        def write_bound(text: str) -> None:
            self.write_model(text, model_call_id=model_call_id)

        return write_bound

    # LLM: 只撤销当前或明确指定的同调用候选；非 stream 时也清内存，但不持久化新 kind。
    # 函数用途: 在重试、取消和工具边界收起失效正文。
    def reset_model_text(self, reason: str, *, model_call_id: str = "") -> None:
        with self._commit_lock:
            self._discard_credential_filters_unlocked(model_call_id)
            self._write_text_events(self._text_delta.reset(reason, model_call_id=model_call_id))

    def _write_text_events(self, events: list[dict[str, object]]) -> None:
        if self._verbose_level == "stream":
            for event in events:
                self._write_event({**event, "verbose_level": "stream"})

    # LLM: 只消费本请求冻结标志；正文与标识净化保留，不在增量热路径查询认证。
    # 函数用途: 为原模型增量缓冲生成本查看者的安全文本。
    def _project_stream_text(self, text: str) -> str:
        from ..conversation.channels import project_user_reply

        turn_red = self._turn_credential_redaction
        if turn_red is not None and getattr(turn_red, "active", False):
            text = turn_red.public_text(text)
        return redact_structured_identifiers(
            project_host_paths_for_channel(project_user_reply(text).content, self.delivery_channel,
                preserve_host_paths=self.preserve_host_paths),
            self._identifier_redactions, channel=self.delivery_channel,
            preserve_host_paths=self.preserve_host_paths,
        )

    # LLM: 原已采纳响应先排空本段思考并重开首块额度；call幂等、关闭门、IM档位和final-only沿原提交核心。
    # 函数用途: 结束思考流再提交完整模型公开说明，不让缓冲尾部跑到正文后面。
    def commit_model_response(self, payload: dict) -> None:
        self.flush_thinking_delta()
        self._thinking_emitted = False
        _commit_model_response(self, payload)

    # LLM: 详细级别及字符上限消费本请求有效配置，只投影展示，不裁剪内部候选、工具正文或最终结果。
    #   首发前的设置只登记待补写，由首个实际发布事件之前按当时档位写一行；首发之后的变化即时写出。
    # 函数用途: 固定本请求的过程档位、短窗口上限和用户时区，随事件传给 IM 投递端。
    def set_verbose_level(self, level: str, *, preview_max_chars: int = 100, timezone: str = "") -> None:
        normalized = str(level or "off").strip().lower()
        if self._verbose_level == "stream" and normalized != "stream":
            self.reset_model_text("superseded")
        self._verbose_level = normalized if normalized in {"off", "on", "full", "stream"} else "off"
        self._im_preview_max_chars = max(1, min(8000, int(preview_max_chars)))
        self._display_timezone = timezone
        if not self.rich_transcript:
            with self._commit_lock:
                deferred = not self._published_any
                self._settings_pending = self._settings_pending or deferred
            if not deferred:
                self._write_event({'kind': 'process_settings', 'verbose_level': self._verbose_level})

    # LLM: 只由原宿主派工确认后设置；仅普通IM候选/进度静默，不改变rich记录、模型或最终response事实。
    # 函数用途: 让短受理轮只由原最终回复watcher外送一次。
    def set_final_only(self) -> None:
        self._final_only = True

    # LLM: Binding happens only after canonical owner/thread/cwd resolution and before the model
    # can call tools. Request payload prose or tool arguments must never choose this scope.
    #   grant_recorder 由宿主（request_execution）注入：用户选 approved_owner 时把 binding.grant_key 写进 owner 策略文件；
    #   None 表示本请求不支持长期授权，面板照常只提供一次/本会话/拒绝。
    # 函数用途: 把当前请求接到真实会话级审批缓存和长期授权记录器，供后续同类调用复用授权。
    def configure_approval_session(
        self,
        cache: ToolApprovalSessionCache,
        scope_provider: Callable[[], str],
        grant_recorder: Callable[[str], None] | None = None,
    ) -> None:
        self._approval.configure(cache, scope_provider, grant_recorder)


    # LLM: steering重开普通客户端首段额度，显示sink在同一typed边界清当前公开段；writer不再保未确认raw。
    # 函数用途: 补充输入进入活动回合后建立新分段，不让旧半句混入后续回答。
    def begin_active_turn_input(self, client_message_ids: tuple[str, ...]) -> None:
        """Allow one new model-authored commentary after live user steering.

        Ordinary tool rounds remain suppressed after the first commentary.  A
        real user message arriving during the active turn opens exactly one new
        segment so the same run can answer without waiting for final closeout.
        """
        self.reset_model_text("superseded")
        self._commentary_emitted = False
        begin = getattr(self.transcript_sink, "begin_active_turn_input", None)
        if callable(begin):
            try:
                begin(client_message_ids)
            except (OSError, RuntimeError, TypeError, ValueError):
                pass

    # LLM: 与 consumed 严格区分:本事件只证明"这批补充输入已经进入这一次提供方调用的 prompt"
    # (ConversationStore 已 committed submitted、后端调用即将发出),不证明模型处理过、不结算回复
    # 欠账、也不清任何 pending 回执。发布它是为了让客户端在慢流/失败时也能立刻按真实位置看到
    # 用户消息,而不是等整次响应返回后才由 consumed 补上。
    # 函数用途: 在提供方调用发出前，向富客户端发布可重放的"已提交"用户消息事件。
    def submit_active_turn_input(
        self,
        client_message_ids: tuple[str, ...],
        *,
        provider_call_id: str = "",
        client_messages: tuple[tuple[str, str], ...] = (),
    ) -> None:
        if not self.rich_transcript:
            return
        payload = active_turn_input_event("active_turn_input_submitted", client_message_ids,
                                          client_messages=client_messages, provider_call_id=provider_call_id)
        if payload:
            self.flush()
            self._write_event(payload)

    # LLM: This event is emitted only after ConversationStore committed consumed at the
    # provider-accepted prompt boundary. Text lets reconnecting clients replay the committed
    # user row, while ids remain the sole pending-receipt correlation authority.
    # 函数用途: 在模型确认收到补充消息后，向富客户端发布可重放的已消费用户消息事件。
    def complete_active_turn_input(
        self,
        client_message_ids: tuple[str, ...],
        *,
        client_messages: tuple[tuple[str, str], ...] = (),
    ) -> None:
        if not self.rich_transcript:
            return
        payload = active_turn_input_event("active_turn_input_consumed", client_message_ids,
                                          client_messages=client_messages)
        if payload:
            self.flush()
            self._write_event(payload)

    # LLM: 脱敏编号由宿主身份绑定；修改时同步路径保留和外部通道隐藏回归。
    # 函数用途: 在发布正文前安装可信标识替换表。
    def set_identifier_redactions(
        self,
        identifiers: tuple[tuple[object, str], ...],
    ) -> None:
        """Install exact trusted identifiers before any model commentary is published."""
        self._identifier_redactions = tuple(identifiers)

    # LLM: 运行进度与模型候选分开缓冲，达到原阈值才向 chunk 写事件。
    # 函数用途: 缓存运行过程文本，必要时刷新到客户端。
    def write(self, text: str) -> None:
        if not text:
            return
        self._buffer.append(text)
        self._buffer_chars += len(text)
        if _stream_flush_due(text, self._buffer_chars, self._last_flush_at, self.flush_chars, self.flush_interval_seconds):
            self.flush()

    # LLM: 无宿主文本也须排空已闭合思考；正文仍由同call commit提交，flush不授raw正文公开资格。
    # 函数用途: 先排空思考再刷新运行过程，保证工具/审批边界不漏已闭合思考且不提前拆碎脱敏前缀。
    def flush(self) -> None:
        self.flush_thinking_delta(final=False)
        if not self._buffer:
            return
        text, _ = "".join(self._buffer), self._buffer.clear()
        self._buffer_chars, self._last_flush_at = 0, time.monotonic()
        self._write_event({"kind": "runtime_progress", "text": text, "verbose_level": self._verbose_level})

    # LLM: rich transcript 可保留已脱敏的 output/display；真实 tool start 先
    # 清 provider 参数临时行。普通客户端继续按 verbose 合同裁剪，display 一律不外发。
    # 函数用途: 在工具边界收起参数进度并发布原结构化状态，模型说明沿此前的sealed-call提交。
    def write_progress(self, event: dict[str, object], legacy_text: str) -> None:
        try:
            self._observed_tool_rounds = max(self._observed_tool_rounds, int(event.get("round") or 0))
        except (TypeError, ValueError):
            pass
        self.flush()
        if event.get("phase") == "started":
            self.before_tool()
            self._reset_tool_input_progress()
            self.reset_model_text("tool_call")
        progress = dict(event)
        if self.delivery_channel == "feishu" and self._verbose_level != "off":
            from ..delivery.execution_view import step_display_text

            inputs = progress.get("input")
            if isinstance(inputs, dict):
                # 公开卡片只接收既有输入投影的有界摘要，原参数及结果正文仍按档位隔离。
                summary = next((inputs[key] for key in ("command", "path", "url", "query")
                                if isinstance(inputs.get(key), str) and inputs[key].strip()), "")
                if summary:
                    # 标签路径展示只读本请求冻结的 preserve_host_paths（S12），凭据遮蔽照常。
                    progress["label"] = step_display_text(summary, max_chars=240,
                                                          preserve_host_paths=self.preserve_host_paths)
        if self._verbose_level != "full":
            progress.pop("input", None)
            progress.pop("input_truncated", None)
        if not self.rich_transcript:
            progress.pop("display", None)
        if not self.rich_transcript and self._verbose_level != "full":
            progress.pop("output", None)
        self._write_event({"kind": "tool_progress", "text": legacy_text, "verbose_level": self._verbose_level, "progress": progress})

    # LLM: 完整思考先排空增量并重置分段首块；全量净化及owner/thread归档沿原thinking_event，不改变模型状态。
    # 函数用途: 排空流式思考后发布完整公开思考和引用，不丢尾部或改变原预览限制。
    def write_thinking(self, text: str, *, duration_seconds: float = 0.0) -> None:
        self.flush_thinking_delta()
        self._thinking_emitted = False
        if not self.rich_transcript:
            return
        turn_red = self._turn_credential_redaction
        if turn_red is not None and getattr(turn_red, "active", False):
            text = turn_red.public_text(text)
        payload = thinking_event(text, duration_seconds=duration_seconds, delivery_channel=self.delivery_channel,
                                 identifiers=self._identifier_redactions, transcript_sink=self.transcript_sink,
                                 preserve_host_paths=self.preserve_host_paths)
        if payload:
            self._write_event(payload)

    # LLM: rich首个非空增量立即净化发布，其后保raw片段以便跨块脱敏，按独立字符/单调时钟阈值合批。
    #   不走终稿投影，canonical assistant_thinking仍全量净化；非rich从不保存或发布思考。
    # 函数用途: 保首token反馈并合批后续高频思考增量，减少JSONL写入。
    def write_thinking_delta(self, text: str) -> None:
        if not self.rich_transcript:
            return
        raw = str(text or "")
        content = redact_structured_identifiers(
            project_host_paths_for_channel(raw, self.delivery_channel, preserve_host_paths=self.preserve_host_paths),
            self._identifier_redactions, channel=self.delivery_channel,
            preserve_host_paths=self.preserve_host_paths,
        )
        with self._commit_lock:
            if not content and not self._thinking_buffer:
                return
            self._thinking_buffer.append(raw)
            self._thinking_buffer_chars += len(content)
            flush_now = not self._thinking_emitted or _stream_flush_due(
                content, self._thinking_buffer_chars, self._last_thinking_flush_at,
                self.thinking_flush_chars, self.thinking_flush_interval_seconds,
            )
        if flush_now:
            self.flush_thinking_delta(final=False)
        else:
            schedule_thinking_flush_timer(
                self, lambda: _stream_flush_due("", self._thinking_buffer_chars, self._last_thinking_flush_at,
                                                self.thinking_flush_chars, self.thinking_flush_interval_seconds))

    # LLM: 锁内原子摘取待发批次并置发布标识（在途重入仅登记待补刷标记，无思考缓冲时排空残留延迟事件），避免并发丢字、重复或越序。
    # 函数用途: 将待发思考合成一条安全增量，经原chunk和sink出口按序发布。
    def flush_thinking_delta(self, *, final: bool = True) -> None:
        batch = begin_thinking_flush(self, time.monotonic(), final=final)
        turn_red = self._turn_credential_redaction
        cred_active = turn_red is not None and getattr(turn_red, "active", False)
        if not batch and not (final and cred_active and self._thinking_credential_filter is not None):
            drain_orphaned_deferred_events(self, _publish_writer_event)
            return
        try:
            raw_joined, _ = "".join(batch), batch.clear()
            if cred_active:
                with self._commit_lock:
                    if self._thinking_credential_filter is None:
                        self._thinking_credential_filter = turn_red.new_stream_filter()
                    t_flt = self._thinking_credential_filter
                raw_joined = t_flt.feed_text(raw_joined, final=final)
                if final:
                    t_flt.discard()
            if content := drain_thinking_delta_text(self, raw_joined, final=final):
                self._thinking_emitted = True
                self._write_event({"kind": "thinking_delta", "text": content})
        finally:
            complete_thinking_flush(self, _publish_writer_event)

    # LLM: 该出口只接受共享白名单后的累计字符计数；raw partial JSON、路径、
    # 命令和凭据不得写入 chunk 文件，普通非 rich 客户端保持完全不可见。
    # 函数用途: 向真实 TUI 流式发送“模型正在准备工具参数”的临时进度。
    def write_tool_input_progress(self, value: object) -> bool:
        if not self.rich_transcript:
            return False
        public = public_tool_input_progress(value)
        if not public:
            return False
        self._write_event(
            {
                "kind": "tool_input_progress",
                "progress": public,
            },
        )
        self._tool_input_active = str(public.get("phase") or "") != "ready"
        return True

    # LLM: reset 只能在当前 writer 确实公开过未闭合参数块时发送，避免普通
    # retry/tool 事件多出无意义行；该布尔仍只是易失显示状态。
    # 函数用途: 收起当前 TUI 的工具参数临时行，并清除 writer 本地标记。
    def _reset_tool_input_progress(self) -> bool:
        if not self.rich_transcript or not self._tool_input_active:
            return False
        self._tool_input_active = False
        self._write_event({"kind": "tool_input_reset"})
        return True

    # LLM: provider retry 对所有客户端（含 non-rich IM/Feishu）发布仅含白名单字段的结构化事件；
    #   原始异常、HTML 与 endpoint 绝不进入公开 chunk，非私有通道会在 /progress 投影重建安全中文提示。
    #   params 是可选收口参数包（{"final": True, "error_code": ...}），原样交给 provider_retry_event 投影。
    # 函数用途: 在传输层或模型回合退避期间立即显示重连次数和等待秒数；到上限时显示收口提示。
    def write_provider_retry(
        self,
        *,
        scope: str,
        attempt: int,
        total: int,
        delay_seconds: float,
        error_type: str,
        params: dict | None = None,
    ) -> bool:
        self.reset_model_text("retry")
        payload = provider_retry_event(scope=scope, attempt=attempt, total=total,
                                       delay_seconds=delay_seconds, error_type=error_type,
                                       params=params)
        self.flush()
        self._reset_tool_input_progress()
        self._write_event(payload)
        return True

    # LLM: 排队事件只沿原 _write_event 的脱敏与生命周期发布，不写执行状态或模型正文。
    # 函数用途: 将本请求的排队和解除进度交给 TUI 与通道状态消费者。
    write_provider_queue = _write_provider_queue_event

    # LLM: 数字/阶段遥测统一经过显式客户端能力和独立白名单投影，再按原 flush -> event 顺序发布。
    # 函数用途: 共用富客户端遥测的清洗与发布边界，空投影不刷新，不将正文写入统计事件。
    def _write_rich_projection(self, kind: str, field_name: str, value: object, project: Callable) -> bool:
        if not self.rich_transcript:
            return False
        public = project(value)
        if not public:
            return False
        self.flush()
        self._write_event({"kind": kind, field_name: public})
        return True

    # LLM: 统计事件只输出白名单数字，进入已有有序 chunk 流，不额外扫描账本或写模型消息。
    # 函数用途: 将模型开始、结算、工具解析后的统计快照传给前台 TUI。
    def write_model_metrics(self, metrics: dict[str, object]) -> bool:
        from ..conversation.model_metrics import public_model_metrics

        return self._write_rich_projection("model_metrics_updated", "model_metrics", metrics, public_model_metrics)

    # LLM: Context usage is a rich-client-only numeric projection. The writer must whitelist
    # fields and must never serialize prompt, message, guidance, or tool-schema content.
    # 函数用途: 把每次模型调用前的上下文总量和分类估算实时写入 TUI 事件流。
    def write_context_usage(self, usage: dict[str, object]) -> bool:
        identity = public_context_usage_identity(usage)
        if identity.get("thread_id") == self.conversation_thread_id:
            public = public_context_usage_payload(usage)
            self._conversation_identity.update({**identity, "model_name": public["model_name"],
                                                "reasoning_level": public["reasoning_level"]})
        return self._write_rich_projection("context_usage_updated", "context_usage", usage, public_context_usage_payload)

    # LLM: 只在Gateway解析原会话后绑定；同一个出口不能被其它线程的事件重定向，模型标签允许沿自己的实际采样刷新。
    # 函数用途: 保存请求流自己的会话身份，为首次发送前压缩和代次边界提供同源标签。
    def bind_conversation_identity(self, thread_id: str, *, producer: dict | None = None,
                                   model_name: str = "", reasoning_level: str = "") -> None:
        public = public_context_usage_payload({"schema": "model_visible_context_usage.v1", "thread_id": thread_id,
            "producer": producer, "model_name": model_name, "reasoning_level": reasoning_level})
        canonical = public.get("thread_id", "")
        if not canonical or (self.conversation_thread_id and self.conversation_thread_id != canonical):
            return
        self.conversation_thread_id = canonical
        self._conversation_identity.update(public_context_usage_identity(public))
        for key in ("model_name", "reasoning_level"):
            if public[key]:
                self._conversation_identity[key] = public[key]

    # LLM: 只返回本出口绑定的公开字段副本，调用方不能通过返回值改写流归属。
    # 函数用途: 供压缩进度和完成边界复用同一会话身份。
    @property
    def context_usage_identity(self) -> dict[str, object]:
        return {**self._conversation_identity, "thread_id": self.conversation_thread_id}

    # LLM: Native IR compaction is distinct from durable conversation compact. Only its bounded
    # counters may enter rich chunks; summary text, archived calls, and prompts remain private.
    # 函数用途: 公布活动回合内一次真实工具历史裁剪，供 TUI 留下可审计提示。
    def write_context_compaction(self, value: dict[str, object]) -> bool:
        return self._write_rich_projection("context_window_compacted", "context_compaction", value, public_context_compaction_payload)

    # LLM: durable conversation compact 进度只允许冻结 schema 中的阶段/计数进入 rich chunk，摘要与原始消息永不外发。
    # 函数用途: 把持久会话 Compact 的真实处理阶段流式发给 TUI。
    def write_conversation_compact_progress(self, value: dict[str, object]) -> bool:
        # 归一器仍决定原阶段/数值字段；身份在发布点补回，不能为保留身份而绕过原白名单。
        # LLM: 原normalizer继续控制阶段数值，新增字段只走公开身份白名单。
        # 函数用途: 为有效压缩进度附上会话及模型标签。
        def project(payload):
            normalized = normalize_conversation_compact_progress(payload)
            if not normalized:
                return {}
            public = public_context_usage_payload({**payload, "schema": "model_visible_context_usage.v1"})
            return {**normalized, **public_context_usage_identity(public),
                    "model_name": public["model_name"], "reasoning_level": public["reasoning_level"]}

        return self._write_rich_projection("conversation_compaction_progress", "compact_progress", value, project)

    # LLM: 固定审批选项来自owner控制面；插件强制确认先守门，普通请求可随自主切换续跑，不接受模型参数。
    # 函数用途: 向客户端发布审批并等待决定或自主模式切换；取消保持优先。
    def request_permission(
        self,
        request_value: dict[str, object],
        *,
        cancellation_token: object | None = None,
    ) -> dict[str, object]:
        return request_stream_permission(self, request_value, cancellation_token)

    # LLM: compact boundary只由canonical generation前进触发；刷新宿主事件但不确认raw，不复制摘要或建立第二会话状态。
    # 函数用途: 在同一 Gateway chunk 流中公布一次上下文压缩代际边界。
    def write_compact_boundary(self, generation: int) -> None:
        normalized_generation = max(0, int(generation or 0))
        if normalized_generation <= 0:
            return
        self.flush()
        self._write_event(
            {
                "kind": "conversation_compacted",
                "compact_generation": normalized_generation,
                **self.context_usage_identity,
            },
        )

    # LLM: 续跑边界只由宿主在同一请求重新执行、写任何本代事件之前调用一次；只带 recovery 标记里的结构化 cause，
    #   不写正文，也不代表恢复核对已经通过。客户端据此收口上一执行代次的显示，未知 kind 的旧客户端会忽略它。
    # 函数用途: 在原 chunk 流里标出“这一轮被打断后重新开始执行”，让 TUI 关掉旧确认框、旧动画和运行中的旧工具卡。
    def write_turn_resumed(self, cause: str, *, silent: bool = False) -> None:
        self.flush()
        self._write_event({"kind": "turn_resumed", "cause": str(cause or "").strip(),
                           **({"silent": True} if silent else {})})

    def write_runtime_wait(self, text: str) -> None:
        """普通窗口也可见的单行进度；不改变详细模式，不冒充模型答复。"""
        self.flush()
        self._write_event({"kind": "runtime_progress", "text": text, "verbose_level": "normal"},
                          still_current=lambda: not getattr(self, "_liveness_closed", False))

    write_compact_wait = write_runtime_wait

    def write_runtime_notice(
        self,
        *,
        level: str = "warning",
        notice_kind: str = "warning",
        error_code: str = "",
        text: str = "",
    ) -> bool:
        if not self.rich_transcript or not str(text or "").strip():
            return False
        self.flush()
        self._write_event(
            {
                "kind": "runtime_notice",
                "runtime_notice": {
                    "level": str(level or "warning"),
                    "notice_kind": str(notice_kind or "warning"),
                    "error_code": str(error_code or ""),
                    "text": str(text).strip()[:240],
                },
            }
        )
        return True

    # LLM: 工具轮数来自结构化 progress，不能从输出文本或动画推断。
    # 函数用途: 返回当前请求已经观察到的最大工具轮号。
    @property
    def observed_tool_rounds(self) -> int:
        """Return exact structured progress observed during this request."""
        return self._observed_tool_rounds

    # LLM: 先拒绝等待新发布，再刷新非等待宿主事件并等待在途思考落盘；若跨线程活跃发布或延后prepare_final仍在途则将sink关闭移交收尾。
    # 函数用途: 收口显示并拒绝迟到等待事件，异常时仍确保关闭sink，不把流关闭当作工具或任务成功。
    def close(self) -> None:
        with self._commit_lock:
            self._liveness_closed = True
            self.reset_model_text("cancel")
        self._approval.close()
        try:
            self.flush_thinking_delta(final=True)
            self.flush()
            wait_thinking_flush_idle(self, _publish_writer_event)
        finally:
            with self._commit_lock:
                self._discard_credential_filters_unlocked()
                if self._thinking_credential_filter is not None and callable(getattr(self._thinking_credential_filter, "discard", None)):
                    self._thinking_credential_filter.discard()
            if not claim_deferred_closeout(self, close_sinks=True):
                close_writer_sinks_now(self)
                close_chunk_stream(self.chunk_path)

    # LLM: 在final持久化前刷新宿主事件、等待在途思考落盘并准备已确认显示快照；若跨线程活跃发布或延后收口仍在途则延后prepare_final并在锁外返回complete=False。
    # 函数用途: 给正常提交和延迟补交提供完整过程快照，候选块由最终消息按编号接替，不在在途发布未完时宣称快照complete。
    def prepare_display_history(self) -> dict:
        self.flush_thinking_delta(final=True)
        self.flush()
        wait_thinking_flush_idle(self, _publish_writer_event)
        if claim_deferred_closeout(self, close_sinks=False):
            return incomplete_display_snapshot(self)
        prepare = getattr(self.transcript_sink, "prepare_final", None)
        if not callable(prepare):
            return {}
        try:
            return prepare()
        except (OSError, RuntimeError, TypeError, ValueError):
            return {}

    # LLM: The returned copy contains only tool-boundary-confirmed assistant messages. It is
    # the typed handoff into ConversationStore and never includes an uncommitted final candidate.
    # 函数用途: 返回本轮已经确认的过程回复，供最终收口按原顺序持久化到长期会话。
    def assistant_commentary_messages(self) -> tuple[str, ...]:
        return tuple(self._committed_commentary)




# LLM: 短接单轮仍不向普通IM发过程；正文已由原commit门提交，退休raw kind无producer，其余事件净化落原chunk/sink并逐出口核still_current。
#   待补写的设置行在锁内先于首个实际发布事件落盘，发布完成才清标志，并发首发者等锁后按序写在其后。
# 函数用途: 发布 writer 的安全事件与展示时刻，sink 故障不改变任务结果，不创建第二发送路径。
def _publish_writer_event(writer: BufferedChunkStreamWriter, event: dict[str, object], *, still_current: Callable[[], bool] | None = None) -> None:
    from ..common.log_redaction import redact_sensitive_value

    if writer._credential_output_closed or (still_current is not None and not still_current()):
        return
    if writer._final_only and not writer.rich_transcript and event.get("kind") in {
        "runtime_progress", "tool_progress", "assistant_commentary", "model_liveness", "tool_liveness",
    }:
        return
    if writer._settings_pending and event.get("kind") != "process_settings":
        with writer._commit_lock:
            if writer._settings_pending:
                _publish_writer_event(writer, {"kind": "process_settings", "verbose_level": writer._verbose_level})
                writer._settings_pending = False
    writer._published_any = True
    turn_red = writer._turn_credential_redaction
    if turn_red is not None and getattr(turn_red, "active", False):
        event = turn_red.redact_value(event)
    event = redact_sensitive_value(event)
    if writer._verbose_level == "stream" and not writer.rich_transcript:
        event = {**event, "preview_max_chars": writer._im_preview_max_chars}
    if not writer.rich_transcript and event.get("kind") in {"tool_progress", "assistant_commentary", "model_liveness"}:
        event = {**event, "updated_at": display_now(writer._display_timezone).isoformat(timespec="seconds")}
    if still_current is None:
        write_chunk_event(writer.chunk_path, event)
    else:
        write_chunk_event(writer.chunk_path, event, still_current=still_current)
    for sink in (writer.main_activity_sink, writer.transcript_sink):
        if still_current is not None and not still_current():
            return
        if not callable(sink):
            continue
        try:
            sink(event)
        except (OSError, RuntimeError, TypeError, ValueError):
            pass


# LLM: 模型增量与运行进度使用同一刷新公式，各自传入独立计数/时钟；不读或改变任务状态。
# 函数用途: 判断字符量、换行或单调时钟是否达到原发送阈值，避免两种缓冲各维护一套规则。
def _stream_flush_due(latest_text: str, chars: int, last_flush_at: float, flush_chars: int, interval: float) -> bool:
    if chars >= max(1, int(flush_chars)) or latest_text.endswith("\n"):
        return True
    return time.monotonic() - last_flush_at >= max(0.0, float(interval))


# LLM: 宿主提示只由 Gateway 在用户消息落账后、模型执行前调用一次（request_execution._publish_gateway_host_notices）；事件只带
#   HostNotice 的公开字段。IM /progress 不转发这种 kind（飞书从最终回复正文前拿），TUI 画成灰色系统行，同会话窗口经
#   transcript sink 同步并进入最终快照。写在类外是尺寸治理（BufferedChunkStreamWriter 已接近上限）：只调用同模块的事件出口，
#   不另建发送路径。副作用：追加 chunk 流事件。
# 函数用途: 在前台流里发布本轮要告诉用户的宿主提示。
def write_host_notice_events(writer: BufferedChunkStreamWriter, notices: Iterable[object]) -> None:
    writer.flush()
    for notice in notices:
        writer._write_event({"kind": "host_notice", "notice": notice.to_dict()})






# LLM: 私人卡只用于宿主准确 feishu 渠道；恢复标记不是渠道授权，TUI 是否交互仍认原 client capability，不从展示支持猜 IM。
# 函数用途: 把飞书确认交原私人卡桥，其它客户端沿原 stream 审批，安全恢复不丢失原交互能力。
def request_stream_permission(writer,request,cancellation_token):
    if writer.im_approval_agent is not None and not writer.rich_transcript and writer.delivery_channel == "feishu":
        from ..conversation.im_tool_approval import request_foreground_im_permission
        return request_foreground_im_permission(writer.im_approval_agent,request,cancellation_token=cancellation_token)
    return writer._approval.request(request,options=StreamApprovalRequestOptions(
        writer.interactive_approvals,writer.approval_mode_decision_provider,cancellation_token))


# LLM: 只由原sink完整响应提交调用，保原call幂等和显示档位；合法空投影也须收口同调用候选，非法信封不产生状态变化。
# 函数用途: 将已净化的完整响应提交到原显示段，丢弃旧候选并保留原final-only/通道策略。
def _commit_model_response(writer: BufferedChunkStreamWriter, payload: dict) -> None:
    from .stream_events import committed_model_call_id, committed_model_events

    call_id = committed_model_call_id(payload)
    if not call_id:
        return
    turn_red = writer._turn_credential_redaction
    if turn_red is not None and getattr(turn_red, "active", False):
        payload = turn_red.redact_value(dict(payload))
    events = committed_model_events(payload, delivery_channel=writer.delivery_channel, identifiers=writer._identifier_redactions,
                                    preserve_host_paths=writer.preserve_host_paths)
    with writer._commit_lock:
        if call_id in writer._committed_model_calls or getattr(writer, "_liveness_closed", False):
            return
        writer._committed_model_calls.add(call_id)
        if writer._text_delta.model_call_id == call_id:
            if payload.get("boundary") == "tools":
                writer.reset_model_text("tool_call", model_call_id=call_id)
            else:
                flt = writer._model_credential_filters.pop(call_id, None)
                if flt is not None and callable(getattr(flt, "discard", None)):
                    flt.discard()
                writer._write_text_events(writer._text_delta.finish(call_id, text=str(payload.get("final_text") or "")))
        else:
            writer._discard_credential_filters_unlocked(call_id)
        for event in events:
            if event["kind"] == "assistant_commentary":
                if not event.get("canonical_message_id"):
                    writer._committed_commentary.append(event["text"])
                if writer._commentary_emitted and not writer.rich_transcript and writer._verbose_level != "stream":
                    continue
                writer._commentary_emitted = True
                writer._write_event(event)
            elif writer.rich_transcript:
                writer._write_event(event)
