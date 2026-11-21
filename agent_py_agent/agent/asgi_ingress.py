"""ASGI 入站层(Tier 0.2 企业规模化):异步 FastAPI/uvicorn 两层架构的接入层。

研究确认 参考实现 两层架构(异步 ASGI 接入 + DB 队列 + 横向无状态 worker)是三家唯一能扩到单机外的形态。
本模块=**接入层**:飞书 webhook verify→decrypt→dedup→enqueue→**立即 ack**,**不内联跑 LLM**
(LLM 在独立 worker 消费队列跑,HTTP 永不被慢 LLM 阻塞)。整合已建地基:feishu_crypto + ingress_queue + metrics。

借库取舍(研究明确建议):ASGI 服务器(uvicorn)+ 路由/校验(FastAPI)自研不现实且高危 → 借库;
worker 池自建(stdlib + 队列)。须 ``scale`` extra(fastapi/uvicorn)。
含 liveness ``/healthz`` + readiness ``/readyz``(探 DB/队列,不就绪 503,滚动升级时避免路由到未就绪实例)
+ ``/metrics``(Prometheus,企业告警消费)。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from agent_py_agent.agent.adapter import feishu_crypto
from agent_py_agent.agent.adapter.feishu_card import extract_webhook_card_action
from agent_py_agent.agent.adapter.feishu_replay_guard import FeishuReplayGuard
from agent_py_agent.agent.adapter.protocol import feishu_conversation_id
from agent_py_agent.agent.graceful import DrainState
from agent_py_agent.agent.ingress_queue import IngressQueue, QueueBackpressure
from agent_py_agent.agent.observability.metrics import Counter, MetricsRegistry, default_registry
from agent_py_agent.agent.observability.tracing import (
    Span,
    child_context,
    inject,
    new_trace,
    parse_traceparent,
)

try:
    from anyio import CapacityLimiter, to_thread
    from fastapi import FastAPI, Request, Response
    from starlette.requests import ClientDisconnect

    _HAS_FASTAPI = True
except ImportError:
    _HAS_FASTAPI = False


@dataclass(frozen=True)
class FeishuIngressConfig:
    encrypt_key: str = ""
    verification_token: str = ""
    tenant_id: str = ""


@dataclass(frozen=True)
class IngressAppRuntime:
    registry: MetricsRegistry | None = None
    drain: DrainState | None = None
    readiness_checks: Sequence[Callable[[], object]] = ()
    card_action_handler: Callable[[dict], object] | None = None
    max_body_bytes: int = 1024 * 1024
    max_inflight: int = 16
    ingress_timeout: float = 10.0
    readiness_timeout: float = 1.0
    consumer_stale_ms: int = 0

    def __post_init__(self) -> None:
        if self.max_body_bytes <= 0 or self.max_inflight <= 0:
            raise ValueError("max_body_bytes 和 max_inflight 必须为正整数")
        for name, value in (("ingress_timeout", self.ingress_timeout), ("readiness_timeout", self.readiness_timeout)):
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} 必须为有限正数")
        if self.consumer_stale_ms < 0:
            raise ValueError("consumer_stale_ms 必须为非负整数")


@dataclass
class _IngressDispatch:
    """超时与同步效果开始共用原子状态，避免超时之后才执行卡片。"""

    lock: threading.Lock = field(default_factory=threading.Lock)
    state: str = "waiting"

    def begin(self, kind: str) -> bool:
        with self.lock:
            if self.state == "expired":
                return False
            self.state = kind
            return True

    def expire(self) -> str:
        with self.lock:
            if self.state == "waiting":
                self.state = "expired"
            return self.state


async def _read_body(request: Request, limit: int) -> bytes | None:
    # Content-Length 只用于提前拒绝，实际分段计数始终有效。
    declared = request.headers.get("content-length", "")
    if declared.isascii() and declared.isdecimal():
        significant = declared.lstrip("0")
        if len(significant) > len(str(limit)) or int(significant or "0") > limit:
            return None
    body = bytearray()
    async for chunk in request.stream():
        if len(chunk) > limit - len(body):
            return None
        body.extend(chunk)
    return bytes(body)


def _event_keys(inner: dict) -> tuple[str, str]:
    """从飞书事件取 (dedup_key, lane)。dedup=event_id;lane=会话维度(同会话串行)。"""
    header = inner.get("header") if isinstance(inner.get("header"), dict) else {}
    event = inner.get("event") if isinstance(inner.get("event"), dict) else {}
    msg = event.get("message") if isinstance(event.get("message"), dict) else {}
    event_id = str(header.get("event_id") or inner.get("uuid") or "")
    if not event_id:
        event_id = "feishu-" + hashlib.sha256(json.dumps(inner, sort_keys=True).encode()).hexdigest()[:32]
    lane = feishu_conversation_id(msg) or str(event.get("sender") or "default")
    return event_id, lane


def _handle_card_action(normalized: dict, runtime: IngressAppRuntime, events: Counter) -> Response:
    if runtime.card_action_handler is None:
        events.inc(labels={"result": "card_action_unavailable"})
        return Response(
            '{"error":"card_action_handler_unavailable"}',
            status_code=503,
            media_type="application/json",
        )
    try:
        result = runtime.card_action_handler(normalized)
    except Exception as exc:
        events.inc(labels={"result": "card_action_failed"})
        return Response(
            json.dumps({"error": "card_action_failed", "kind": type(exc).__name__,
                        "effect": "unknown", "next": "verify_card_state_before_retry"}),
            status_code=500,
            media_type="application/json",
        )
    events.inc(labels={"result": "card_action_handled"})
    payload = result if isinstance(result, dict) else {"code": 0}
    return Response(json.dumps(payload, ensure_ascii=False), media_type="application/json")


def _run_readiness(queue: IngressQueue, runtime: IngressAppRuntime) -> str:
    try:
        probe = queue.probe()
        for check in runtime.readiness_checks:
            if check() is False:
                return "dependency_unavailable"
    except Exception as exc:
        return f"dependency_error:{type(exc).__name__}"
    oldest = probe["oldest_visible_at_ms"]
    if runtime.consumer_stale_ms and oldest is not None:
        last_claim = probe["last_claim_at_ms"]
        if probe["now_ms"] - max(oldest, last_claim if last_claim is not None else oldest) >= runtime.consumer_stale_ms:
            return "consumer_stalled"
    return "ready"


def create_ingress_app(
    queue: IngressQueue,
    config: FeishuIngressConfig,
    runtime: IngressAppRuntime | None = None,
):
    """造异步入站 ASGI app(FastAPI)。queue=入站队列,config=飞书凭据,registry=指标,drain=退出漏排门。"""
    if not _HAS_FASTAPI:
        raise RuntimeError("ASGI 入站层需 fastapi/uvicorn:pip install 'my-agent[scale]'")
    deps = runtime or IngressAppRuntime()
    reg = deps.registry or default_registry()  # 默认用全局 registry,/metrics 同时暴露 agent_core 热路径指标(审计 #19)
    events = reg.counter("ingress_events_total", "入站事件总数(按结果标签)")
    app = FastAPI()
    replay_guard = FeishuReplayGuard()
    ingress_slots = threading.BoundedSemaphore(deps.max_inflight)
    event_workers = CapacityLimiter(deps.max_inflight)
    active_events: set[asyncio.Task[Response]] = set()
    probe_slot = threading.Lock()

    def remove_event(task: asyncio.Task[Response]) -> None:
        active_events.discard(task)
        if not task.cancelled():
            task.exception()

    def reject_signature() -> Response:
        events.inc(labels={"result": "rejected"})
        return Response('{"error":"signature"}', status_code=403, media_type="application/json")

    def expired_response(effect: str) -> Response:
        events.inc(labels={"result": "ingress_timeout"})
        return Response(
            json.dumps({"error": "ingress_timeout", "effect": effect, "next": "retry_same_event"}),
            status_code=503, media_type="application/json",
        )

    def handle_event(request: Request, body: bytes, dispatch: _IngressDispatch) -> Response:
        decode = feishu_crypto.FeishuWebhookDecodeRequest(
            raw_body=body,
            encrypt_key=config.encrypt_key,
            verification_token=config.verification_token,
            timestamp=request.headers.get("X-Lark-Request-Timestamp", ""),
            nonce=request.headers.get("X-Lark-Request-Nonce", ""),
            signature=request.headers.get("X-Lark-Signature", ""),
            replay_guard=replay_guard,
            defer_replay_commit=True,
            allow_known_replay=True,
        )
        inner = feishu_crypto.verify_and_decode_webhook(decode)
        if inner is None:
            return reject_signature()
        known_replay = feishu_crypto.is_committed_webhook_replay(decode)
        if known_replay is None:
            return reject_signature()
        if "challenge" in inner:
            if not dispatch.begin("challenge"):
                return expired_response("not_started")
            if known_replay or not feishu_crypto.commit_webhook_replay(decode):
                return reject_signature()
            events.inc(labels={"result": "challenge"})
            return Response(json.dumps({"challenge": inner["challenge"]}), media_type="application/json")
        if config.tenant_id:
            inner["tenant"] = config.tenant_id
        action = extract_webhook_card_action(inner)
        if action is not None:
            # 同步卡片效果沿原签名门保护，避免并发重复副作用。
            if not dispatch.begin("card"):
                return expired_response("not_started")
            if known_replay or not feishu_crypto.commit_webhook_replay(decode):
                return reject_signature()
            return _handle_card_action(action, deps, events)
        dedup_key, lane = _event_keys(inner)
        if not dispatch.begin("receipt" if known_replay else "enqueue"):
            return expired_response("not_started")
        parent = parse_traceparent(request.headers.get("traceparent", "")) or new_trace()
        context = child_context(parent)
        inject(context, inner)
        with Span("ingress.feishu.enqueue", context):
            try:
                if known_replay:
                    if not queue.has_receipt(dedup_key):
                        return reject_signature()
                else:
                    queue.enqueue(dedup_key, lane, inner)
            except QueueBackpressure:
                events.inc(labels={"result": "backpressure"})
                return Response(
                    '{"error":"busy","effect":"not_started","next":"retry_same_event"}',
                    status_code=429, media_type="application/json",
                )
            except Exception as exc:
                error = "receipt_lookup_failed" if known_replay else "queue_write_failed"
                events.inc(labels={"result": error})
                return Response(
                    json.dumps({"error": error, "kind": type(exc).__name__,
                                "effect": "read_only" if known_replay else "unknown", "next": "retry_same_event"}),
                    status_code=503, media_type="application/json",
                )
        if not known_replay:
            feishu_crypto.commit_webhook_replay(decode)
        events.inc(labels={"result": "receipt_recovered" if known_replay else "enqueued"})
        return Response('{"code":0}', media_type="application/json")

    async def process_event(request: Request, body: bytes, dispatch: _IngressDispatch) -> Response:
        try:
            return await to_thread.run_sync(handle_event, request, body, dispatch, limiter=event_workers)
        finally:
            ingress_slots.release()

    @app.post("/api/im/feishu/events")
    async def feishu_events(request: Request) -> Response:  # noqa: ANN202
        if not ingress_slots.acquire(blocking=False):
            events.inc(labels={"result": "ingress_saturated"})
            return Response(
                '{"error":"ingress_saturated","effect":"not_started","next":"retry_same_event"}',
                status_code=429, media_type="application/json",
            )
        processing = None
        dispatch = _IngressDispatch()
        try:
            async with asyncio.timeout(deps.ingress_timeout):
                body = await _read_body(request, deps.max_body_bytes)
                if body is None:
                    events.inc(labels={"result": "body_too_large"})
                    return Response(
                        json.dumps({"error": "body_too_large", "max_body_bytes": deps.max_body_bytes,
                                    "effect": "not_started", "next": "reduce_body_size"}),
                        status_code=413, media_type="application/json",
                    )
                # 请求取消后仍等待线程提交结束才归还槽位。
                processing = asyncio.create_task(process_event(request, body, dispatch))
                active_events.add(processing)
                processing.add_done_callback(remove_event)
                return await asyncio.shield(processing)
        except TimeoutError:
            state = dispatch.expire()
            if state in {"card", "challenge"} and processing is not None:
                # 同步回执维持原先的等待语义，卡片没有统一持久回执；槽位始终有界。
                return await asyncio.shield(processing)
            effect = {"enqueue": "unknown", "receipt": "read_only"}.get(state, "not_started")
            return expired_response(effect)
        except ClientDisconnect:
            events.inc(labels={"result": "client_disconnected"})
            return Response(
                '{"error":"client_disconnected","effect":"not_started","next":"retry_same_event"}',
                status_code=400, media_type="application/json",
            )
        finally:
            if processing is None:
                ingress_slots.release()

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:  # noqa: ANN202
        return {"status": "ok"}  # liveness:进程活着即 200

    @app.get("/readyz")
    async def readyz() -> Response:  # noqa: ANN202
        if deps.drain is not None and deps.drain.is_draining():  # 退出漏排:转 503 让 LB/Service 摘流量(零停机滚动)
            return Response('{"status":"draining"}', status_code=503, media_type="application/json")
        if not probe_slot.acquire(blocking=False):
            return readiness_response("probe_inflight")

        def probe() -> str:
            try:
                return _run_readiness(queue, deps)
            finally:
                probe_slot.release()

        loop = asyncio.get_running_loop()
        try:
            result = loop.run_in_executor(None, probe)
        except BaseException:
            probe_slot.release()
            raise
        try:
            status = await asyncio.wait_for(asyncio.shield(result), timeout=deps.readiness_timeout)
        except TimeoutError:
            status = "probe_timeout"
        if deps.drain is not None and deps.drain.is_draining():
            status = "draining"
        return readiness_response(status)

    def readiness_response(status: str) -> Response:
        if status in {"ready", "draining"}:
            payload = {"status": status}
        else:
            payload = {"status": "not_ready", "reason": status,
                       "effect": "read_only", "next": "check_dependencies_and_retry"}
        return Response(
            json.dumps(payload), status_code=200 if status == "ready" else 503, media_type="application/json",
        )

    @app.get("/metrics")
    async def metrics() -> Response:  # noqa: ANN202
        return Response(reg.render(), media_type="text/plain; version=0.0.4")

    return app
