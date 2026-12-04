from __future__ import annotations

import socket
import threading
import time
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter import feishu
from agent_py_agent.agent.adapter.feishu_quoted_media import (
    FeishuQuotedMediaError,
    read_quoted_media,
)
from agent_py_agent.agent.adapter.ingress import GatewayIngressAdvance, build_gateway_ingress_record
from agent_py_agent.agent.adapter.manager import ChannelManager, configure_gateway_client
from agent_py_agent.agent.adapter.protocol import IncomingMessage
from agent_py_agent.agent.gateway_parts.local_client_token import ensure_local_client_credential
from agent_py_agent.agent.settings.config import load_config
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home


@contextmanager
def _provider(monkeypatch, slow_phase):
    stop = threading.Event()
    path_seen = threading.Event()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def send_response_for_phase(self, phase, payload):
            requests.append(phase)
            if slow_phase == f"{phase}_headers":
                path_seen.set()
                for fragment in (b"HTTP/1.0 200 OK\r\n", b"X-Progress: ") + (b"x",) * 60:
                    self.wfile.write(fragment)
                    if stop.wait(0.04):
                        return
                return
            if slow_phase == f"{phase}_body":
                path_seen.set()
                self.send_response(200)
                self.send_header("Content-Length", "60")
                self.end_headers()
                for _ in range(60):
                    self.wfile.write(b"x")
                    if stop.wait(0.04):
                        return
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            with suppress(OSError):
                if "/resources/" in self.path:
                    self.send_response_for_phase("media", b"complete attachment")
                else:
                    self.send_response_for_phase("quote", b'{"code":0,"data":{"items":[]}}')

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            with suppress(OSError):
                self.send_response_for_phase("auth", b'{"code":0,"tenant_access_token":"local-token"}')

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        monkeypatch.setattr(feishu, "_FEIHSU_API_BASE", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setattr(feishu.urllib.request, "getproxies", dict)
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.03})
        worker.start()
        try:
            yield requests, path_seen
        finally:
            stop.set()
            server.shutdown()
            worker.join()


@pytest.mark.parametrize("phase", ["auth_headers", "auth_body", "media_headers", "media_body"])
def test_feishu_media_deadline_covers_slow_auth_headers_and_body(monkeypatch, tmp_path, phase):
    config = SimpleNamespace(feishu_media_download_timeout_seconds=0.3)
    adapter = feishu.FeishuAdapter({"feishu_session_lock_enabled": False,
                                  "config_generation": phase}, live_config=config)
    with _provider(monkeypatch, phase) as (requests, path_seen):
        started = time.monotonic()
        with pytest.raises(feishu.FeishuMediaDeadlineExceeded) as failure:
            adapter.fetch_media_to("om_local", {"file_key": "local", "file_name": "test.bin"}, tmp_path)
        elapsed = time.monotonic() - started
        assert path_seen.is_set()
    assert 0.25 <= elapsed < 1.2
    assert requests == (["auth"] if phase.startswith("auth") else ["auth", "media"])
    assert failure.value.error_code == "FEISHU_MEDIA_DOWNLOAD_DEADLINE_EXCEEDED"
    assert failure.value.effect_outcome == "not_started"
    assert "自动重试" in failure.value.action
    assert not list(tmp_path.iterdir())


def test_feishu_media_connect_releases_caller_while_dns_is_stalled(monkeypatch, tmp_path):
    resolver_started = threading.Event()
    unblock_resolver = threading.Event()
    resolver_finished = threading.Event()

    def getaddrinfo(*_args, flags=0, **_kwargs):
        if flags:
            raise socket.gaierror()
        resolver_started.set()
        try:
            assert unblock_resolver.wait(2)
            raise socket.gaierror()
        finally:
            resolver_finished.set()

    monkeypatch.setattr(feishu.socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(feishu.urllib.request, "getproxies", lambda: {})
    adapter = feishu.FeishuAdapter({"feishu_session_lock_enabled": False,
                                  "feishu_media_download_timeout_seconds": 0.3})
    adapter._get_tenant_access_token = lambda: "local-token"
    started = time.monotonic()
    try:
        with pytest.raises(feishu.FeishuMediaDeadlineExceeded):
            adapter.fetch_media_to("om_local", {"file_key": "local"}, tmp_path)
        assert time.monotonic() - started < 1.2
        assert resolver_started.is_set()
        assert not resolver_finished.is_set()
    finally:
        unblock_resolver.set()
        assert resolver_finished.wait(1)
    assert not list(tmp_path.iterdir())


def test_feishu_media_can_retry_after_deadline_and_only_publish_complete_file(monkeypatch, tmp_path):
    config = SimpleNamespace(feishu_media_download_timeout_seconds=0.3)
    adapter = feishu.FeishuAdapter({"feishu_session_lock_enabled": False,
                                  "config_generation": "media-retry"}, live_config=config)
    reference = {"file_key": "local", "file_name": "retry.bin"}
    with _provider(monkeypatch, "media_body"):
        with pytest.raises(feishu.FeishuMediaDeadlineExceeded):
            adapter.fetch_media_to("om_local", reference, tmp_path)
    assert not list(tmp_path.iterdir())
    config.feishu_media_download_timeout_seconds = 2
    with _provider(monkeypatch, None) as (requests, _):
        filename = adapter.fetch_media_to("om_local", reference, tmp_path)
        assert requests == ["media"]
    assert filename is not None
    assert (tmp_path / filename).read_bytes() == b"complete attachment"


@pytest.mark.parametrize("phase", ["quote_headers", "quote_body"])
def test_feishu_quoted_parent_timeout_preserves_read_unavailable(monkeypatch, tmp_path, phase):
    config_path = tmp_path / "agent.yaml"
    config_path.write_text("feishu_media_download_timeout_seconds: 30.0\n", encoding="utf-8")
    config = load_config(config_path)
    adapter = feishu.FeishuAdapter({"feishu_session_lock_enabled": False,
                                  "config_generation": phase}, live_config=config)
    message = IncomingMessage("feishu", "ou_local", "读取引用", "om_current",
                              metadata={"feishu_parent_id": "om_parent", "feishu_chat_id": "oc_local"})
    config_path.write_text("feishu_media_download_timeout_seconds: 1.0\n", encoding="utf-8")
    with _provider(monkeypatch, phase) as (requests, path_seen):
        started = time.monotonic()
        with pytest.raises(FeishuQuotedMediaError) as failure:
            read_quoted_media(adapter, message)
        elapsed = time.monotonic() - started
        assert path_seen.is_set()
    assert 0.9 <= elapsed < 2
    assert config.feishu_media_download_timeout_seconds == 1.0
    assert requests == ["auth", "quote"]
    assert failure.value.code == "FEISHU_QUOTED_MEDIA_READ_UNAVAILABLE"


@pytest.mark.parametrize("next_channel", ["feishu", "local"])
def test_slow_feishu_media_defers_and_releases_the_single_ordinary_slot(monkeypatch, tmp_path, next_channel):
    config_path = tmp_path / "agent.yaml"
    config_path.write_text(
        "im_ingress_stage_workers: 1\n"
        "feishu_media_download_timeout_seconds: 1.0\n"
        "gateway_per_user_owner_scoping: true\n",
        encoding="utf-8",
    )
    config = load_config(config_path)
    home = tmp_path / "home"
    home.mkdir()
    ensure_local_client_credential(home)
    host = SimpleNamespace(home_paths=SimpleNamespace(root=home), config=config)
    manager = ChannelManager(delivery_state_dir=tmp_path / "delivery", delivery_poll_interval=0.02)
    configure_gateway_client(manager, host)
    worker = manager._delivery_worker
    adapter = feishu.FeishuAdapter({"feishu_session_lock_enabled": False,
                                  "config_generation": f"slot-{next_channel}"}, live_config=config)
    manager.register_adapter(adapter)
    failures = []
    real_fetch = adapter.fetch_media_to

    def capture_fetch_deadline(*args, **kwargs):
        try:
            return real_fetch(*args, **kwargs)
        except feishu.FeishuMediaDeadlineExceeded as exc:
            failures.append(exc.error_code)
            raise

    monkeypatch.setattr(adapter, "fetch_media_to", capture_fetch_deadline)

    slow = build_gateway_ingress_record(
        channel="feishu", user_id="ou_slow", conversation_id="oc_slow", provider_message_id="om_slow",
        content="上传附件", timestamp=1.0,
        metadata={"feishu_chat_type": "group", "feishu_chat_id": "oc_slow",
                  "media": {"file_key": "slow", "file_name": "slow.bin"}},
    )
    next_metadata = {"feishu_chat_type": "group", "feishu_chat_id": "oc_next"} if next_channel == "feishu" else {}
    next_message = build_gateway_ingress_record(
        channel=next_channel, user_id="ou_next" if next_channel == "feishu" else "main",
        conversation_id="oc_next", provider_message_id="om_next",
        content="继续任务", timestamp=2.0, metadata=next_metadata,
    )
    next_submitted = threading.Event()
    submissions = []
    parked = []

    def submit(record):
        submissions.append(record.ingress_id)
        if record.ingress_id == next_message.ingress_id:
            parked.extend(row for row in worker.store.records() if row.ingress_id == slow.ingress_id)
            next_submitted.set()
        return {"request_id": record.ingress_id}

    monkeypatch.setattr(worker, "_submit_payload", submit)
    monkeypatch.setattr(worker, "_advance_submission", lambda _record: GatewayIngressAdvance("completed"))
    with _provider(monkeypatch, "media_body") as (requests, transfer_started):
        # 令牌获取已有独立的临界时限用例；本用例只让慢正文占用唯一槽位。
        assert adapter._get_tenant_access_token() == "local-token"
        worker.enqueue(slow)
        worker.start()
        try:
            assert transfer_started.wait(8), (requests, failures)
            began = time.monotonic()
            worker.enqueue(next_message)
            assert not next_submitted.wait(0.1)
            assert next_submitted.wait(1.7)
            assert time.monotonic() - began < 1.9
            deferred, = parked
            assert deferred.state == "prepared" and deferred.processing_attempts == 1
            assert deferred.next_attempt_at > deferred.updated_at
            assert not deferred.claim_owner
            assert failures == ["FEISHU_MEDIA_DOWNLOAD_DEADLINE_EXCEEDED"]
            assert submissions == [next_message.ingress_id]
            assert requests == ["auth", "media"]
            scoped = resolve_owner_home(home, OwnerIdentity.provider_group("feishu", "oc_slow"))
            assert not list((scoped.home_dir / "media" / "input").iterdir())
        finally:
            worker.stop()
