"""原工具仍在原worker执行；主runner仅在等候安全点答复已认证的新输入。"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import time
from collections import OrderedDict
from concurrent.futures import Future
from contextlib import ExitStack
from contextvars import Context
from dataclasses import dataclass, is_dataclass
from stat import S_IFMT
from threading import Event, Lock

from ...backends.tool_ir import RuntimeFactsTurn
from ...common.fast_dataclass import fast_replace
from ...common.step_looks import after_external_change, external_result
from ...concurrency.daemon_executor import RUNTIME_DEADLINES, DeferredCall, SharedDeferredCalls
from ...concurrency.interrupt import is_interrupted, register_interrupt_wakeup
from ...concurrency.work_item_pool import TOOL_WAIT_POOL, ParkedFutureGroup
from ...conversation.active_turn_input import merge_active_turn_user_inputs
from ...conversation.auxiliary_model_call import (
    AuxiliaryModelCallRequest,
    generate_auxiliary_model_response,
)
from ...conversation.guidance_reply_obligations import pending, settle
from ...conversation.observation_index import (
    ConvDbWatermark,
    conv_db_watermark_for_storage,
    conv_db_watermark_stamp,
)
from ...conversation.user_visible_text import sanitize_user_visible_text
from ...io.sqlite_scope import release_idle_scope_connections
from ...user_space import kept_files
from ..model.call_runtime import model_call_ledger
from ..model.response_provenance import stamp_response_provenance
from ..model.visible_response import commit_visible_response
from ..native_tool_protocol import native_tool_use_active
from ..runtime.guidance import (
    _thread_id_for_task,
    acknowledge_injected_turn_input,
    approval_watermarks,
    has_pending_turn_input,
    inject_pending_turn_input,
    mark_injected_turn_input_submitted,
    restore_turn_input_after_failed_provider_call,
    review_pending_capabilities,
)
from ..runtime.task_identity import durable_task_id
from ..tool_ir_history import native_tool_ir_history, record_user_turn_ir

_LOG = logging.getLogger(__name__)


# 工具首次等候输入后安排补查的延时。
_INITIAL_RECHECK_SECONDS = 0.1
# 空闲工具输入订阅的常规水位核对间隔。
_WATERMARK_INTERVAL = 0.5
# 一轮水位核对出队处理的订阅上限。
_WATERMARK_BATCH = 64
# 订阅仍有积压时安排下一批水位核对的最长间隔。
_WATERMARK_BATCH_DELAY = 0.05


def _stamp(path):
    if isinstance(path, ConvDbWatermark):
        return conv_db_watermark_stamp(path)
    try:
        stat = kept_files.stat_file(path) if kept_files.active_ref(path) is not None else path.lstat()
    except OSError as error:
        return error.errno
    return stat.st_dev, stat.st_ino, S_IFMT(stat.st_mode), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _input_watermark_paths(request):
    """定位已有的请求、任务和线程邮箱，不读取正文或取得消费权。"""
    agent, params = request.agent, request.params
    store = getattr(agent, "conversation_store", None)
    guidance_path = getattr(getattr(store, "storage", None), "guidance_path", None)
    request_id = str(getattr(params, "request_id", "") or "").strip()
    run_id = str(getattr(params, "run_id", "") or "").strip()
    child = getattr(params, "context_scope", "") == "task_local"
    task_id = run_id if child else durable_task_id(params)
    attributes = getattr(params, "task_attributes", None) or {}
    paths = []
    if callable(guidance_path) and (run_id or not child):
        db_watermark = conv_db_watermark_for_storage(store.storage)
        if db_watermark is not None:
            paths.append(db_watermark)
        else:
            thread_id = (attributes.get("agent_thread_id") if child else
                         _thread_id_for_task(store, task_id)[0] or attributes.get("conversation_thread_id"))
            targets = (("request", request_id), ("request", task_id if not child else ""),
                       ("agent_run", run_id), ("task", task_id), ("thread", thread_id))
            paths.extend(guidance_path(kind, target) for kind, target in targets if target)
    paths.extend(approval_watermarks(agent, params))
    return tuple(dict.fromkeys(paths))


@dataclass(slots=True)
class _WatchedWatermark:
    stamps: tuple
    wake: object
    interval: float
    due: float


class _InputWatermarks:
    """一条共享定时队列，每拍只观察有限的活跃邮箱元数据。"""

    def __init__(self):
        self._lock = Lock()
        self._pending = OrderedDict()
        self._scheduled = None
        self._interval = _WATERMARK_INTERVAL
        self._scheduler = SharedDeferredCalls("tool-input-watermarks", resident=True)

    def _schedule(self, delay):
        call = Context().run(DeferredCall, self._sweep)
        self._scheduled = call
        self._scheduler.start(call, delay)

    def subscribe(self, paths, wake, interval):
        stamps = tuple(map(_stamp, paths))
        registration = object()
        with self._lock:
            # 同一组原始路径由同一次 stat 批次检查。
            row = _WatchedWatermark(stamps, wake, interval, time.monotonic() + interval)
            self._pending.setdefault(paths, {})[registration] = row
            self._interval = min(interval, self._interval)
            if self._scheduled is None:
                self._schedule(self._interval)

        def unsubscribe():
            with self._lock:
                current = self._pending.get(paths)
                if not current:
                    return
                current.pop(registration, None)
                if not current:
                    del self._pending[paths]

        return unsubscribe

    def _sweep(self):
        now = time.monotonic()
        with self._lock:
            batch = []
            count = len(self._pending)
            for _ in range(min(count, _WATERMARK_BATCH)):
                paths, watchers = self._pending.popitem(last=False)
                self._pending[paths] = watchers
                due = tuple((key, row) for key, row in watchers.items() if row.due <= now)
                if due:
                    batch.append((paths, due))
        for paths, watchers in batch:
            stamps = tuple(map(_stamp, paths))
            changed = []
            with self._lock:
                current = self._pending.get(paths, {})
                for key, row in watchers:
                    if current.get(key) is not row:
                        continue
                    if stamps != row.stamps:
                        row.stamps = stamps
                        changed.append(row.wake)
                    row.due = now + row.interval
            for wake in changed:
                try:
                    wake()
                except Exception:
                    _LOG.exception("TOOL_INPUT_WATERMARK_WAKE_FAILED")
        with self._lock:
            self._scheduled = None
            if self._pending:
                self._schedule(min(self._interval, _WATERMARK_BATCH_DELAY)
                               if len(self._pending) > _WATERMARK_BATCH else self._interval)
            else:
                self._interval = _WATERMARK_INTERVAL


_input_watermarks = _InputWatermarks()


def watch_request_watermark(path, wake):
    """请求文件发生变化时唤醒原领取代次的只读复核。"""
    return _input_watermarks.subscribe((path,), wake, _WATERMARK_INTERVAL)


def _reset_input_watermarks():
    global _input_watermarks
    _input_watermarks = _InputWatermarks()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_input_watermarks)


class _ToolWaitSignals:
    def __init__(self, *, input_enabled):
        self._lock = Lock()
        self._pending = False
        self._input_enabled = input_enabled
        self._callback = None
        self._park = None
        self._closed = False

    def arm(self, park):
        with self._lock:
            self._park = park

    def set(self, *, input_only=False, park=None):
        with self._lock:
            if (self._closed or (input_only and not self._input_enabled)
                    or (park is not None and self._park is not park)):
                return
            self._pending = True
            callback, self._callback = self._callback, None
        if callback is not None:
            callback()

    def hint_input(self):
        self.set(input_only=True)

    def stop_input(self):
        with self._lock:
            self._input_enabled = False

    def consume(self):
        with self._lock:
            self._pending = False
            self._callback = None

    def pending(self, park):
        with self._lock:
            return self._park is park and self._pending

    def subscribe(self, park, callback):
        with self._lock:
            if self._closed or self._park is not park:
                return
            if not self._pending:
                self._callback = callback
                return
        callback()

    def close(self):
        with self._lock:
            self._callback = self._park = None
            self._closed = True


class ToolWaitGroup(ParkedFutureGroup):
    """一个 park 代次，共用原物理 future 的退出证明及合并唤醒。"""

    def __init__(self, physical, signals):
        self._physical = physical
        self._signals = signals
        self.deadline = None
        self._signals.arm(self)

    def exited(self):
        return self._physical.exited()

    def ready(self):
        return self.exited() or self._signals.pending(self) or (
            self.deadline is not None and time.monotonic() >= self.deadline
        )

    def notify_when_ready(self, callback):
        self._signals.subscribe(self, callback)

    def hint_input(self):
        self._signals.set(input_only=True, park=self)


def _subscribe_input_sources(stack, request, signals, token):
    paths = _input_watermark_paths(request)
    if paths:
        config = getattr(request.agent, "config", None)
        interval = (getattr(config, "gateway_event_fallback_poll_seconds", 0)
                    if getattr(config, "gateway_event_hub_ring_events", 0) else 0)
        stack.callback(_input_watermarks.subscribe(paths, signals.hint_input, interval or _WATERMARK_INTERVAL))
    transition = getattr(request.params, "active_turn_transition_callback", None)
    subscribe = getattr(transition, "subscribe_input_wake", None)
    if callable(subscribe) and getattr(request.params, "context_scope", "") != "task_local":
        unsubscribe = subscribe(request.params.request_id, signals.hint_input)
        if unsubscribe is not None:
            stack.callback(unsubscribe)
    register = getattr(token, "register_callback", None)
    if callable(register):
        stack.enter_context(register(signals.set))
    stack.enter_context(register_interrupt_wakeup(signals))


def submit_wait_item(item):
    """在原捕获上下文中执行工具，等待方仍按工作项确认物理退出。"""
    future = Future()

    def run():
        if not future.set_running_or_notify_cancel():
            return
        try:
            result = item.run()
        except BaseException as error:
            future.set_exception(error)
        else:
            future.set_result(result)

    try:
        future._tool_wait_worker = TOOL_WAIT_POOL.submit(run, context=item.captured_context)
    except BaseException as error:
        future._tool_wait_worker = None
        future.set_exception(error)
    return future


def _wait_item_worker(future):
    return getattr(future, "_tool_wait_worker", None)


def enabled(request):
    return (getattr(getattr(request.agent, 'config', None), 'tool_wait_input_reply_enabled', True) is True
            and getattr(request.params, 'consume_pending_turn_input', True) is not False)


def await_tool_futures_steps(request, futures, *, input_reply=None, before_input_error=None, park=True):
    """维持 provider 顺序；工具结果可见前，先确认原工作项实际结清。"""
    reply = input_reply or reply_to_pending_input
    failed = False
    input_error = None
    input_enabled = enabled(request)
    signals = _ToolWaitSignals(input_enabled=input_enabled)
    try:
        if not park and not input_enabled:
            # 同步关闭输入答复时，原 finally 直接 join 每项物理句柄。
            release_idle_scope_connections()  # S3-3：阻塞等待工具期间不占本线程的空闲缓存连接。
            return [external_result(future) for future in futures]
        physical = ParkedFutureGroup(futures, worker_for=_wait_item_worker)
        physical.notify_when_ready(signals.set)
        token = getattr(request.params, "cancellation_token", None)
        with ExitStack() as inputs:
            initial_recheck = None
            if input_enabled and not physical.exited():
                _subscribe_input_sources(inputs, request, signals, token)
                # 注册后补一次规范读取，给无需等待的工具保留原先的短窗口。
                # 新输入提示与物理退出均可在此之前推进，没有重复定时探测。
                initial_recheck = Context().run(DeferredCall, signals.hint_input)
                inputs.callback(initial_recheck.cancel)
                RUNTIME_DEADLINES.start(initial_recheck, _INITIAL_RECHECK_SECONDS)
            while not physical.exited():
                wait = ToolWaitGroup(physical, signals)
                # S3-3：每次停泊或阻塞之前都归还本线程的空闲缓存连接（输入答复可能刚读过库）。
                release_idle_scope_connections()
                if park:
                    yield wait
                else:
                    wake = Event()
                    wait.notify_when_ready(wake.set)
                    wake.wait()
                after_external_change()
                if initial_recheck is not None:
                    initial_recheck.cancel()
                    initial_recheck = None
                signals.consume()
                if physical.exited():
                    break
                if failed or not enabled(request) or is_interrupted() or getattr(token, "cancelled", False):
                    signals.stop_input()
                    inputs.close()
                    # 已停输入探测，仍保留物理 future 的唤醒与退出所有权。
                    continue
                try:
                    reply(request)
                except Exception as error:
                    input_error = _report_input_reply_error(request, error)
                    failed = True
                    signals.stop_input()
                    inputs.close()
        results = [external_result(future) for future in futures]
        if input_error is not None:
            # 已启动工具的真实结果先交原轮次按序记账。
            if before_input_error is not None:
                try:
                    before_input_error(results, input_error)
                except BaseException as recording_error:
                    input_error.add_note('completed tool receipt: ' + type(recording_error).__name__)
            raise input_error
        return results
    except BaseException as error:
        if isinstance(error, (InterruptedError, KeyboardInterrupt)):
            cancel = getattr(getattr(request.params, 'cancellation_token', None), 'cancel', None)
            if callable(cancel):
                cancel('interrupted')
        raise
    finally:
        signals.close()
        for future in futures:
            try:
                future.result()
            except BaseException:
                pass  # 物理结清不能替换原结果或首因。
            worker = _wait_item_worker(future)
            if worker is not None:
                worker.join()
        after_external_change()


# LLM: RF-W7（R29）：失败记录带上 request/run/thread 与本轮工具调用 ID，便于和 Gateway 请求日志对账；ID 只保留安全字符并截断，
#   多个调用逗号连接（最多 8 个，其余记 +N），不记录插话正文。
# 函数用途: 记录等待期间答复插话失败（工具仍在运行），返回须向上传播的异常或 None。
def _report_input_reply_error(request, error):
    from .round_execution import _must_propagate_round_exception

    params = getattr(request, 'params', None)
    attributes = getattr(params, 'task_attributes', None)
    attributes = attributes if isinstance(attributes, dict) else {}
    call_ids = [_log_id(getattr(call, 'call_id', '')) for call in (getattr(request, 'calls', None) or ())]
    tool_call_id = ','.join(call_ids[:8]) + (f',+{len(call_ids) - 8}' if len(call_ids) > 8 else '')
    _LOG.warning('TOOL_WAIT_INPUT_REPLY_FAILED effect=tool_still_running request_id=%s run_id=%s thread_id=%s '
                 'tool_call_id=%s error_type=%s error=%s',
                 _log_id(getattr(params, 'request_id', '')), _log_id(getattr(params, 'run_id', '')),
                 _log_id(attributes.get('conversation_thread_id')), tool_call_id or 'none',
                 type(error).__name__, str(error)[:240])
    return error if _must_propagate_round_exception(error) else None


# 函数用途: 把关联 ID 收敛成日志安全的短串：只留字母数字与 _.:-，最长 128，空值记 none。
def _log_id(value) -> str:
    text = ''.join(char if char.isascii() and (char.isalnum() or char in '_.:-') else '?' for char in str(value or ''))
    return text[:128] or 'none'


def _reply_params(params):
    fields = dict(live_archive_state={}, tool_ir_history=[], tool_context=[],
                  runtime_injections=[], active_turn_user_inputs=[])
    if is_dataclass(params):
        return fast_replace(params, **fields)
    value = copy.copy(params)
    for key, item in fields.items():
        setattr(value, key, item)
    return value


def _carry_reserved_input(original, params, packets):
    original.active_turn_user_inputs[:] = merge_active_turn_user_inputs(
        list(getattr(original, 'active_turn_user_inputs', ()) or ()), packets)
    for key in ('_guidance_ack_ids', '_guidance_ack_entries'):
        value = params.live_archive_state.get(key)
        if isinstance(value, set):
            original.live_archive_state.setdefault(key, set()).update(value)
        elif isinstance(value, dict):
            original.live_archive_state.setdefault(key, {}).update(value)
    original.tool_context.extend(params.tool_context)
    original.runtime_injections.extend(params.runtime_injections)
    _queue_resume_inputs(original, packets)


def _queue_resume_inputs(params, packets):
    queue = params.live_archive_state.setdefault('_tool_wait_resume_inputs', [])
    known = {tuple(packet['input_ids']) for packet in queue}
    queue.extend(dict(packet) for packet in packets if tuple(packet['input_ids']) not in known)


# 命令正在跑时来了新消息，命令做完后附给模型的说明：真实模型不加说明时只答最后这句，做完的任务结果就不说了。
_RESULT_AND_INPUT_NOTE = (
    "【插话说明】用户在你发出答复之前又发来下面的消息，前面那件事照常做完。答复只发一次，之后没有机会再补："
    "前面那件事的结果和下面这条消息的回答，缺一样用户就收不到，两样都要直接写进这次答复。"
    "只有一种例外：下面的消息取消或改掉了前面的要求，就照它办，取消了的不要再写。"
)


def flush_resume_inputs(params):
    """原工具轮全部配对后再追加UserTurn，保留媒体给下一次主模型出站；一批新消息前面只附一次说明。"""
    state = getattr(params, 'live_archive_state', None)
    if not isinstance(state, dict):
        return
    queue = state.get('_tool_wait_resume_inputs', [])
    if queue and native_tool_use_active(params):
        native_tool_ir_history(params).append(RuntimeFactsTurn(_RESULT_AND_INPUT_NOTE, source='conversation.unanswered_input'))
    while queue:
        packet = queue[0]
        if native_tool_use_active(params):
            record_user_turn_ir(params, packet['text'], input_ids=tuple(packet['input_ids']),
                                media=tuple(packet.get('input_media', ())))
        queue.pop(0)


def reply_to_pending_input(request):
    agent, original = request.agent, request.params
    if not has_pending_turn_input(agent, original, user_input_only=True):
        review_pending_capabilities(agent, original)
        return False
    store = getattr(agent, 'conversation_store', None)
    attributes = getattr(original, 'task_attributes', None) or {}
    thread_id = str(attributes.get('conversation_thread_id') or '')
    if store is None or not thread_id:
        return False
    sink = getattr(original, 'effective_on_chunk', None) or getattr(original, 'on_chunk', None)
    if not callable(getattr(sink, 'commit_model_response', None)):
        return False
    params = _reply_params(original)
    try:
        inject_pending_turn_input(agent, params, user_input_only=True)
    except BaseException:
        _carry_reserved_input(original, params, list(params.active_turn_user_inputs))
        raise
    packets = list(params.active_turn_user_inputs)
    if not packets:
        return False  # 子代理/运行事件不冒充本人提问。
    _carry_reserved_input(original, params, packets)
    if any(packet.get('input_media') for packet in packets):
        return False  # 媒体未在薄调用编码，不提交/ACK；留原主请求完整消费。
    input_ids = tuple(identity for packet in packets for identity in packet['input_ids'])
    question = '\n'.join(packet['text'] for packet in packets)
    entries, errors = store.messages.recent_report(thread_id, limit=20)
    if errors:
        raise ValueError('TOOL_WAIT_INPUT_CONTEXT_UNAVAILABLE')
    messages = [{'role': row.role, 'content': row.content[-2000:]} for row in entries
                if row.role in {'user', 'assistant'}][-20:]
    calls = []
    source_entries = list(params.live_archive_state.get('_guidance_ack_entries', {}).values())
    source_channels = {str((entry.metadata or {}).get('channel') or '') for entry in source_entries}

    def submitted(call_id):
        calls.append(call_id)
        mark_injected_turn_input_submitted(agent, params, provider_call_id=call_id)

    try:
        response = generate_auxiliary_model_response(AuxiliaryModelCallRequest(agent=agent,
            prompt=question, messages=messages, tools=[],
            system_instruction=('回答当前用户的新输入。原工具尚未返回最终结果，本轮仅答复和确认新要求，不执行工具。'
                '进度只依据所给事实；不能声称原命令或新任务已经完成。后续主执行会收到原始新要求。'
                '\n运行事实：'+json.dumps({'state': 'waiting_for_tool', 'task_id': original.task_id,
                    'run_id': original.run_id, 'command_completed': False}, ensure_ascii=False)
                + ''.join('\n' + note for note in params.runtime_injections)),
            request_id=original.request_id, run_id=original.run_id, task_id=original.task_id,
            attempt_id=str(getattr(original, 'attempt_id', '') or ''), thread_id=thread_id,
            purpose='active_turn_input_reply', on_submitted=submitted))
        if str(getattr(response, 'runtime_status', 'ok') or 'ok') != 'ok' or not str(getattr(response, 'text', '')).strip():
            raise ValueError('TOOL_WAIT_INPUT_REPLY_EMPTY_OR_REJECTED')
        acknowledge_injected_turn_input(agent, params)
    except BaseException:
        if calls:
            restore_turn_input_after_failed_provider_call(agent, params, provider_call_id=calls[-1])
        raise
    for key in ('_guidance_ack_ids', '_guidance_ack_entries'):
        value = original.live_archive_state.get(key)
        if isinstance(value, set):
            value.difference_update(input_ids)
        elif isinstance(value, dict):
            for identity in input_ids:
                value.pop(identity, None)
    original.active_turn_user_inputs[:] = merge_active_turn_user_inputs(
        original.active_turn_user_inputs, packets)
    reply_task_id = str(attributes.get('conversation_task_id') or original.task_id)
    accepted = set(pending(store.storage, thread_id, reply_task_id))
    reply_ids = tuple(identity for identity in input_ids if identity in accepted)
    if not reply_ids:
        return False
    reply_text = sanitize_user_visible_text(response.text).content
    key = hashlib.sha256(json.dumps([agent.home_paths.owner_id, thread_id, reply_task_id, reply_ids]).encode()).hexdigest()
    message = store.messages.append_once({'thread_id': thread_id, 'role': 'assistant', 'content': reply_text,
        'metadata': {'reply_is_interim': True, 'user_reply_input_ids': list(reply_ids),
                     'task_id': original.task_id, 'run_id': original.run_id, 'model_call_id': calls[-1]}},
        dedupe_key='active-tool-input-reply:' + key)
    # 一个正式消息 ID 对应一次完整展示，保留原响应的逐段数据供调用侧使用。
    display_response = copy.copy(response)
    display_response.text = message.content
    display_response.assistant_content_blocks = []
    stamp_response_provenance(params, model_call_ledger(agent), calls[-1], display_response)
    delivered = commit_visible_response(params, display_response, boundary='tools', canonical_message_id=message.message_id)
    thread = store.threads.require(thread_id)
    bindings = {binding.channel for binding in thread.channel_bindings}
    local_transport = source_channels == {'chat'} or (source_channels == {''} and bindings == {'chat'})
    local_delivery = delivered and local_transport
    # native注入会投影成IR尾部事实；文本路径的注入区在旧工具历史之前，必须改沿原tool_context尾部追加。
    context = original.runtime_injections if native_tool_use_active(original) else original.tool_context
    context.append(('[工具等待时已向用户回复]' if local_delivery
        else '[临时回复已生成，原通道交付仍待确认]') + '\n' + message.content)
    if local_delivery:
        settle(store.storage, thread_id, reply_task_id, reply_ids)
    return True
