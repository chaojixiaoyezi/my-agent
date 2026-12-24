"""公开网关状态由服务实例持有；读取只选取已发布字节。"""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass

from ..common import hot_json
from ..runtime_errors import is_structured_error_code
from .daemon_control import stop_request_targets_process
from .daemon_metadata import build_process_identity
from .loop_threads import start_gateway_loop_thread
from .read_views import READ_VIEW_IDLE_WAKE_SECONDS, READ_VIEW_WRITE_WAIT_SECONDS


def _public_error(report, field, context):
    detail = {"context": context, "next_action": f"请使用可信网关客户端查询 GET /status 的 {field}，核对原始错误。"}
    for key in ("category", "error_type", "type", "cause_type", "cause_category", "sqlite_error_name", "cause_sqlite_errorname"):
        token = report.get(key)
        if isinstance(token, str) and token.isidentifier():
            detail[key] = token
    if is_structured_error_code(report.get("error_code")):
        detail["error_code"] = report["error_code"]
    if isinstance(report.get("recoverable"), bool):
        detail["recoverable"] = report["recoverable"]
    for key in ("sqlite_error_code", "cause_sqlite_errorcode"):
        if type(report.get(key)) is int:
            detail[key] = report[key]
    if type(report.get("at")) in (int, float):
        detail["at"] = report["at"]
    return detail


def _public_loop_error(report, field):
    context = report.get("context")
    if not isinstance(context, str) or not all(part.isidentifier() for part in context.split(".")):
        context = field
    return _public_error(report, field, context) if report else {}


def public_status_payload(value: dict) -> dict:
    """匿名请求只取既有可用性与可公开的结构化诊断，不发布安装位置和自由异常文本。"""
    public = {**value, "default_model": ""}
    if "runtime_prefix" in public:
        public["runtime_prefix"] = ""
    build = public.get("build_identity")
    if isinstance(build, dict) and "runtime_prefix" in build:
        public["build_identity"] = {**build, "runtime_prefix": ""}
    for field, context in (
        ("state_load_error", "gateway.http_state.read"), ("server_error", "gateway.http_server.serve"),
        ("adapter_facts_error", "gateway.status.adapter_facts"), ("health_error", "gateway.status.health"),
    ):
        report = public.get(field)
        if isinstance(report, dict):
            public[field] = _public_error(report, field, context)
    for field in ("dispatcher_exit_error", "last_dispatch_tick_error", "last_loop_error_print_failure"):
        if isinstance(report := public.get(field), dict) and report:
            public[field] = _public_loop_error(report, field)
    if isinstance(reports := public.get("last_loop_errors"), dict) and reports:
        public["last_loop_errors"] = {
            loop: _public_loop_error(report, "last_loop_errors") for loop, report in reports.items()
        }
    return public


@dataclass(frozen=True, slots=True)
class StatusPacket:
    version: int
    captured_at: float | None
    public: bytes
    trusted: bytes
    stopping: bool


# LLM: 有人看时按节拍采样；和读取视图同一口径，隔 READ_VIEW_IDLE_WAKE_SECONDS 没人看就歇下，网关空着时不为没人看的状态反复读文件。
#   歇下后第一个来看的人叫醒它，最多等 READ_VIEW_WRITE_WAIT_SECONDS；采集卡住时后来的人不再各等一遍，拿到的还是上一张，采集时刻写在里面。
# 类用途: 后台采集并发布网关状态，读取只取已发布的字节。
class GatewayStatusPublisher:
    def __init__(self, collect, refresh_interval):
        self._collect = collect
        self._interval = refresh_interval
        self._closing = threading.Event()
        self._wake = threading.Event()
        self._writer = threading.Lock()
        self._watch_token = None
        self._watch_cancel = None
        self._started_at = time.time()
        self._asked_at = time.monotonic()
        self._fresh = threading.Event()
        self._fresh.set()
        self._woken_at: float | None = None
        self._stopping = False
        self._thread: threading.Thread | None = None
        self.current = self._packet({
            "status": "unknown", "pid": None, "uptime": None, "requests": {},
            "read_views": {"requests": {"coverage": "unavailable", "state": "warming"}},
            "model_configured": False, "default_model": "", "model_summary_error": "MODEL_SUMMARY_SOURCE_UNAVAILABLE",
        }, version=0, captured_at=None, coverage="warming")

    @staticmethod
    def _encode(body):
        public = public_status_payload(body)
        def encode(value):
            return hot_json.dumps(value, ensure_ascii=False).encode("utf-8")
        trusted = encode(body)
        return StatusPacket(body["snapshot"]["version"], body["snapshot"]["captured_at"],
                            trusted if public == body else encode(public), trusted, body["status"] == "stopping")

    def _packet(self, value, *, version, captured_at, coverage, stopping=False, failure=None):
        meta = {"version": version, "captured_at": captured_at, "coverage": coverage,
                "refresh_interval_seconds": self._interval}
        if failure is not None:
            # 公开详细来源应走原子段自有错误投影。顶层未知失败只公布类型，避免异常消息带出私有值。
            meta["error_type"] = type(failure).__name__
        trusted = {**value, "snapshot": meta}
        if stopping:
            trusted["status"] = "stopping"
        return self._encode(trusted)

    def start(self):
        with self._writer:
            if self._thread is None and not self._closing.is_set():
                self._thread = start_gateway_loop_thread("gateway-status-publisher", self._run)

    def watch_refresh(self, subscribe):
        """后台采样等待的单个源通知只对当前采样有效。"""
        token = object()
        with self._writer:
            if self._closing.is_set():
                return
            self._watch_token = token

        def wake():
            with self._writer:
                if self._watch_token is not token or self._closing.is_set():
                    return
                self._watch_token = None
                cancel, self._watch_cancel = self._watch_cancel, None
                self._wake.set()
            if cancel is not None:
                cancel()

        cancel = subscribe(wake)
        with self._writer:
            if self._watch_token is token and not self._closing.is_set():
                self._watch_cancel = cancel
                return
        cancel()

    def _cancel_watch(self):
        with self._writer:
            cancel, self._watch_cancel = self._watch_cancel, None
            self._watch_token = None
        if cancel is not None:
            cancel()

    # 函数用途: 给来看状态的人一张；歇下之后的第一张先等它采完。
    def read(self) -> StatusPacket:
        self._asked_at = time.monotonic()
        if not self._fresh.is_set():
            with self._writer:
                if self._woken_at is None:
                    self._woken_at = self._asked_at
                until = self._woken_at + READ_VIEW_WRITE_WAIT_SECONDS
            self._wake.set()
            self._fresh.wait(until - time.monotonic())
        return self.current

    def _run(self):
        try:
            while not self._closing.is_set():
                self._cancel_watch()
                self._wake.clear()
                if self._closing.is_set():
                    break
                self._refresh_once()
                self._fresh.set()
                if self._wake.wait(self._interval) or time.monotonic() - self._asked_at < READ_VIEW_IDLE_WAKE_SECONDS:
                    continue
                with self._writer:
                    self._woken_at = None
                    self._fresh.clear()
                self._wake.wait()
        finally:
            self._cancel_watch()
            self._collect = None

    def _refresh_once(self):
        try:
            captured_at = time.time()
            value = self._collect()
            counts = value.get("read_views", {}).get("requests", {})
            sampled = value.get("health", {}).get("sampled", {})
            partial = (
                value.get("status") == "unknown" or counts.get("coverage") != "complete"
                or counts.get("state", "ready") != "ready" or sampled.get("state", "ready") != "ready"
                or any(value.get(key) for key in ("state_load_error", "server_error", "adapter_facts_error", "health_error", "model_summary_error"))
            )
            coverage = "partial" if partial else "complete"
            self._publish(lambda old, stop: self._packet(value, version=old.version + 1,
                          captured_at=captured_at, coverage=coverage, stopping=stop))
        except Exception as exc:
            def stale(old, stop, failure=exc):
                return self._packet(json.loads(old.trusted), version=old.version + 1, captured_at=old.captured_at,
                                    coverage="stale" if old.captured_at is not None else "unavailable",
                                    stopping=stop, failure=failure)

            self._publish(stale)

    def _publish(self, build):
        # 唯一后台写者只与本服务一次性的停止回执竞争。序列化和采集均在锁外，GET 不取此锁。
        while True:
            with self._writer:
                if self._closing.is_set():
                    return
                previous, stopping = self.current, self._stopping
            packet = build(previous, stopping)
            with self._writer:
                if self._closing.is_set():
                    return
                if previous is self.current and stopping == self._stopping:
                    self.current = packet
                    return

    def note_stopping(self, marker):
        # 已落盘的回执仍要与本发布进程的宿主和出生代次核对，沿用原平台身份与时间回退规则。
        if not isinstance(marker.get("target_process"), dict) or not stop_request_targets_process(
            marker, build_process_identity(), process_started_at=self._started_at,
        ):
            return
        with self._writer:
            if self._stopping or self._closing.is_set():
                return
            self._stopping = True

        def stopping(old, stop):
            if old.stopping:
                return old
            body = json.loads(old.trusted)
            body["status"] = "stopping"
            body["snapshot"]["version"] = old.version + 1
            return self._encode(body)
        self._publish(stopping)

    def stop(self):
        self._closing.set()
        self._cancel_watch()
        self._wake.set()

    def join(self, timeout):
        with self._writer:
            thread = self._thread
        if thread is not None:
            thread.join(timeout)
            if thread.is_alive():
                logging.getLogger(__name__).warning("网关状态采集线程尚未退出，停止期间的晚到结果将被丢弃。")
