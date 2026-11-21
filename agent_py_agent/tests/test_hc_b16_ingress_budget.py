"""异步 ASGI 真实路由、SQLite 持久受理及请求预算回归。"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("fastapi")
pytest.importorskip("httpx")

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url  # noqa: E402  # noqa: E402

from agent_py_agent.agent.adapter import feishu_crypto  # noqa: E402
from agent_py_agent.agent.asgi_ingress import (  # noqa: E402
    FeishuIngressConfig,
    IngressAppRuntime,
    create_ingress_app,
)
from agent_py_agent.agent.ingress_queue import IngressQueue, QueueConfig  # noqa: E402
from agent_py_agent.agent.storage_backend import StorageBackend  # noqa: E402

_PATH = "/api/im/feishu/events"
_TOKEN = "synthetic-token"


def _body(event_id: str = "") -> dict:
    return {
        "token": _TOKEN,
        "header": {"event_id": event_id},
        "event": {"message": {"chat_id": "synthetic-chat"}},
    }


def _queue(tmp_path: Path, *, lane_cap: int = 1) -> tuple[IngressQueue, StorageBackend]:
    backend = StorageBackend.for_path(tmp_path / "ingress.db")
    queue = IngressQueue(backend, QueueConfig(lane_cap=lane_cap))
    queue.ensure_schema()
    return queue, backend


@pytest.mark.parametrize("false_length", [False, True])
def test_body_budget_stops_reading_at_overflow(tmp_path: Path, false_length: bool) -> None:
    queue, _ = _queue(tmp_path)
    app = create_ingress_app(queue, FeishuIngressConfig(verification_token=_TOKEN),
                             IngressAppRuntime(max_body_bytes=128))

    async def stream():
        yield b"a" * 64
        yield b"b" * 65
        pytest.fail("超过上限后仍向客户端读取正文")

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            headers = {"Content-Length": "64"} if false_length else {}
            over = await client.post(_PATH, content=stream(), headers=headers)
            assert over.status_code == 413
            assert over.json()["effect"] == "not_started"
            raw = json.dumps(_body("at-limit")).encode()
            exact = await client.post(_PATH, content=raw.ljust(128))
            assert exact.status_code == 200
    asyncio.run(run())
    assert queue.stats()["pending"] == 1


def test_declared_oversize_rejects_before_receiving_body(tmp_path: Path) -> None:
    queue, _ = _queue(tmp_path)
    app = create_ingress_app(queue, FeishuIngressConfig(verification_token=_TOKEN),
                             IngressAppRuntime(max_body_bytes=128))

    async def stream():
        pytest.fail("超过 Content-Length 上限后仍读取正文")
        yield b""

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            reply = await client.post(_PATH, content=stream(), headers={"Content-Length": "129"})
            assert reply.status_code == 413
    asyncio.run(run())
    assert queue.stats().get("pending", 0) == 0


def test_db_commit_delays_ack_but_live_and_ready_remain_responsive(tmp_path: Path) -> None:
    queue, backend = _queue(tmp_path)
    entered, release = threading.Event(), threading.Event()

    @event.listens_for(backend.engine, "commit")
    def hold_commit(_connection) -> None:
        entered.set()
        assert release.wait(5)

    app = create_ingress_app(queue, FeishuIngressConfig(verification_token=_TOKEN),
                             IngressAppRuntime(max_inflight=1, readiness_timeout=0.5))

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            delivery = asyncio.create_task(client.post(_PATH, json=_body("blocked")))
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                assert not delivery.done()
                assert (await asyncio.wait_for(client.get("/healthz"), 0.5)).status_code == 200
                assert (await asyncio.wait_for(client.get("/readyz"), 1)).status_code == 200
                reply = await asyncio.wait_for(client.post(_PATH, json=_body("busy")), 0.5)
                assert reply.status_code == 429
                assert reply.json()["error"] == "ingress_saturated"
                assert queue.stats().get("pending", 0) == 0
            finally:
                release.set()
            assert (await delivery).status_code == 200
    asyncio.run(run())
    assert queue.stats()["pending"] == 1


def test_readiness_timeout_tracks_underlying_probe_until_it_finishes(tmp_path: Path) -> None:
    queue, _ = _queue(tmp_path)
    release, exited = threading.Event(), threading.Event()
    calls = []

    def wait_dependency() -> bool:
        calls.append(True)
        try:
            return release.wait(3)
        finally:
            exited.set()

    app = create_ingress_app(
        queue, FeishuIngressConfig(verification_token=_TOKEN),
        IngressAppRuntime(readiness_checks=(wait_dependency,), readiness_timeout=0.05),
    )
    with TestClient(app) as client:
        try:
            assert client.get("/readyz").json()["reason"] == "probe_timeout"
            for _ in range(4):
                assert client.get("/readyz").json()["reason"] == "probe_inflight"
                assert client.get("/healthz").status_code == 200
            assert calls == [True]
        finally:
            release.set()
        assert exited.wait(1)
        for _ in range(20):
            if client.get("/readyz").status_code == 200:
                break
            time.sleep(0.01)
        else:
            pytest.fail("健康探针释放后未恢复")


def test_signed_429_allows_identical_redelivery_and_trace_does_not_change_identity(tmp_path: Path) -> None:
    queue, _ = _queue(tmp_path)
    key = "synthetic-encrypt-key"
    app = create_ingress_app(queue, FeishuIngressConfig(encrypt_key=key))
    queue.enqueue("blocker", "synthetic-chat", {})
    inner = _body()
    encrypted = feishu_crypto.encrypt_event_for_test(key, json.dumps(inner).encode(), iv=b"0123456789abcdef")
    raw = json.dumps({"encrypt": encrypted}).encode()

    def headers(nonce: str, trace: str) -> dict:
        timestamp = str(int(time.time()))
        signature = feishu_crypto.compute_signature(feishu_crypto.FeishuSignParts(timestamp, nonce, key, raw))
        return {
            "X-Lark-Request-Timestamp": timestamp,
            "X-Lark-Request-Nonce": nonce,
            "X-Lark-Signature": signature,
            "traceparent": f"00-{trace * 32}-{'2' * 16}-01",
        }

    with TestClient(app) as client:
        signed = headers("nonce-1", "1")
        assert client.post(_PATH, content=raw, headers=signed).status_code == 429
        blocker = queue.claim()
        assert blocker is not None
        assert queue.complete(blocker.claim_token)
        assert client.post(_PATH, content=raw, headers=signed).status_code == 200
        assert client.post(_PATH, content=raw, headers=signed).status_code == 200
        assert client.post(_PATH, content=raw, headers=headers("nonce-2", "3")).status_code == 200
        second_app = create_ingress_app(queue, FeishuIngressConfig(encrypt_key=key))
        with TestClient(second_app) as second_client:
            assert second_client.post(_PATH, content=raw, headers=signed).status_code == 200
        assert queue.stats()["pending"] == 1
        accepted = queue.claim()
        assert accepted is not None
        assert accepted.payload["traceparent"].split("-")[1] == "1" * 32
        assert client.post(_PATH, content=raw, headers={**signed, "X-Lark-Signature": "forged"}).status_code == 403
        assert queue.complete(accepted.claim_token)
        assert queue.purge_old(retention_ms=0, now_ms=int(time.time() * 1000) + 60_000) == 2
        assert client.post(_PATH, content=raw, headers=signed).status_code == 403
        assert queue.stats().get("pending", 0) == 0

def test_timed_out_ack_keeps_slot_until_commit_and_retry_reuses_row(tmp_path: Path) -> None:
    queue, backend = _queue(tmp_path)
    entered, release = threading.Event(), threading.Event()

    @event.listens_for(backend.engine, "commit")
    def hold_commit(_connection) -> None:
        entered.set()
        assert release.wait(5)

    app = create_ingress_app(queue, FeishuIngressConfig(verification_token=_TOKEN),
                             IngressAppRuntime(max_inflight=1, ingress_timeout=1.5))

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            try:
                delivery = asyncio.create_task(client.post(_PATH, json=_body("timed-out")))
                assert await asyncio.to_thread(entered.wait, 2)
                reply = await delivery
                assert reply.status_code == 503
                assert reply.json()["effect"] == "unknown"
                congested = await client.post(_PATH, json=_body("timed-out"))
                assert congested.status_code == 429
                assert congested.json()["effect"] == "not_started"
            finally:
                release.set()
            async with asyncio.timeout(2):
                while True:
                    retry = await client.post(_PATH, json=_body("timed-out"))
                    if retry.status_code != 429:
                        break
                    await asyncio.sleep(0.01)
            assert retry.status_code == 200
    asyncio.run(run())
    assert queue.stats()["pending"] == 1


def test_slow_card_does_not_block_event_loop(tmp_path: Path) -> None:
    queue, _ = _queue(tmp_path)
    entered, release = threading.Event(), threading.Event()

    def accept_card(_action: dict) -> dict:
        entered.set()
        assert release.wait(5)
        return {"toast": {"type": "success", "content": "已处理"}}

    app = create_ingress_app(queue, FeishuIngressConfig(verification_token=_TOKEN),
                             IngressAppRuntime(max_inflight=2, ingress_timeout=1.0, card_action_handler=accept_card))
    card = {
        "token": _TOKEN,
        "header": {"event_id": "card", "event_type": "card.action.trigger"},
        "event": {
            "operator": {"operator_id": {"open_id": "synthetic-operator"}},
            "action": {"value": {"token": "synthetic-card", "choice": "confirm"}},
        },
    }

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            handling = asyncio.create_task(client.post(_PATH, json=card))
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                await asyncio.sleep(1.05)
                assert not handling.done()
                assert (await asyncio.wait_for(client.get("/healthz"), 0.5)).status_code == 200
                assert (await asyncio.wait_for(client.post(_PATH, json=_body("unrelated")), 2)).status_code == 200
            finally:
                release.set()
            assert (await handling).json()["toast"]["type"] == "success"
    asyncio.run(run())
    assert queue.stats()["pending"] == 1


def test_stalled_consumer_only_when_work_can_be_claimed(tmp_path: Path) -> None:
    queue, _ = _queue(tmp_path, lane_cap=2)
    now = int(time.time() * 1000)
    app = create_ingress_app(queue, FeishuIngressConfig(verification_token=_TOKEN),
                             IngressAppRuntime(consumer_stale_ms=1000))
    with TestClient(app) as client:
        assert client.get("/readyz").status_code == 200
        queue.enqueue("first", "blocking-lane", {}, now_ms=now - 3000)
        assert client.get("/readyz").json()["reason"] == "consumer_stalled"
        claim = queue.claim(now_ms=now - 2800)
        assert claim is not None
        queue.enqueue("blocked", "blocking-lane", {}, now_ms=now - 2600)
        assert client.get("/readyz").status_code == 200
        queue.enqueue("second", "independent-lane", {}, now_ms=now - 2500)
        assert client.get("/readyz").json()["reason"] == "consumer_stalled"
        assert queue.complete(claim.claim_token)
        assert queue.claim() is not None
        assert client.get("/readyz").status_code == 200

def test_loopback_uvicorn_with_postgres_write_lock() -> None:
    """真实 HTTP 和两条 PostgreSQL 连接证明慢写入不阻塞探针。"""
    if not (url := os.getenv("TEST_POSTGRES_URL")):
        pytest.skip("需要隔离 PostgreSQL TEST_POSTGRES_URL")
    uvicorn = pytest.importorskip("uvicorn")
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    database = f"b16_{uuid4().hex}"
    with admin.connect() as conn:
        conn.execute(text(f"CREATE DATABASE {database}"))
    backend = StorageBackend(make_url(url).set(database=database).render_as_string(hide_password=False))
    try:
        queue = IngressQueue(backend)
        queue.ensure_schema()
        entered = threading.Event()

        @event.listens_for(backend.engine, "before_cursor_execute")
        def observe_insert(_connection, _cursor, statement, *_args) -> None:
            if statement.startswith("INSERT INTO ingress_messages"):
                entered.set()

        app = create_ingress_app(queue, FeishuIngressConfig(verification_token=_TOKEN),
                                 IngressAppRuntime(max_inflight=1, readiness_timeout=0.5))
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            base = f"http://127.0.0.1:{listener.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="warning"))
            server_thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
            server_thread.start()
            try:
                start = time.monotonic()
                while not server.started and time.monotonic() - start < 3:
                    time.sleep(0.01)
                assert server.started
                with ThreadPoolExecutor(max_workers=1) as executor, httpx.Client(base_url=base, timeout=3) as client:
                    with backend.begin() as locker:
                        locker.execute(text("LOCK TABLE ingress_messages IN SHARE MODE"))
                        delivery = executor.submit(client.post, _PATH, json=_body("locked"))
                        assert entered.wait(2)
                        assert not delivery.done()
                        assert client.get("/healthz", timeout=1).status_code == 200
                        assert client.get("/readyz", timeout=1).status_code == 200
                        assert client.post(_PATH, json=_body("overloaded"), timeout=1).status_code == 429
                    assert delivery.result(timeout=3).status_code == 200
                    assert queue.stats()["pending"] == 1
            finally:
                server.should_exit = True
                server_thread.join(5)
                assert not server_thread.is_alive()
    finally:
        backend.dispose()
        with admin.connect() as conn:
            conn.execute(text(f"DROP DATABASE {database}"))
        admin.dispose()
