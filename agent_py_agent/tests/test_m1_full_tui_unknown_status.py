"""Synthetic, display-only request recovery. No real server, IM, task or credentials."""
from __future__ import annotations

import io
import json
from http.client import IncompleteRead
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from agent_py_agent.agent.adapter import manager as im
from agent_py_agent.agent.adapter.delivery import (
    GatewayReplyDeliveryStore,
    GatewayReplyDeliveryWorker,
    GatewayReplyReceiptCallbacks,
    PendingGatewayReply,
)
from agent_py_agent.agent.gateway_parts.input_identity import http_input_identity
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_http_client import (
    GatewayAskSubmissionRejected,
    GatewayAskSubmissionUnconfirmed,
)
from agent_py_agent.cli.chat_parts import gateway_client, tui_worker, tui_worker_paths
from agent_py_agent.cli.chat_parts.plain_state import ChatJob
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime, TuiTurnSummary
from agent_py_agent.cli.chat_parts.tui_threading import _publish_background_notice_row

RID = "gwreq-original-101"


class _Time:
    now = 0.0

    def monotonic(self):
        return self.now

    def time(self):
        return 1700000000 + self.now

    def wait(self, seconds):
        self.now += seconds
        assert self.now < 190, "confirmation never yielded"
        return False

    def is_set(self):
        return False


def _context(tmp_path, monkeypatch):
    clock = _Time()
    monkeypatch.setattr(tui_worker_paths, "time", clock)
    monkeypatch.setattr(gateway_client, "time", clock)
    monkeypatch.setattr(gateway_client, "network_gateway_observer", lambda _: None)
    runtime = TuiRuntime("session")
    runtime.register_gateway_request(RID)
    runtime.enqueue_prompt("turn", "hello", queued=False)
    job = ChatJob(user="hello", request_id="turn", gateway_request_id=RID, inject=[], prompt_files=[], show_prompt=False)
    cfg = SimpleNamespace(
        stop_event=clock, state_lock=runtime._lock, paths=gateway_paths_from_root(tmp_path),
        args=SimpleNamespace(gateway_timeout=1), running_request_id_ref=[""], tui_runtime=runtime,
        last_token_estimate_ref=[0], use_gateway=True, current_session_id="session", agent=SimpleNamespace(),
    )
    return SimpleNamespace(cfg=cfg, job=job)


def _begin(ctx):
    ctx.turn_adapter = ctx.cfg.tui_runtime.begin_turn("turn", task_progress_generation_id=RID)


def _texts(runtime):
    return [block.text for block in runtime.store.snapshot().stable_blocks if block.role != "user"]


def _plain(text):
    assert text and not any(value in text for value in (RID, "查询", "/status", "重发", "请重新发送", "/result/", "request_id"))


def test_unknown_terminal_does_not_print_machine_detail(tmp_path, monkeypatch):
    ctx = _context(tmp_path, monkeypatch)
    _begin(ctx)
    runtime = ctx.cfg.tui_runtime
    runtime.complete_turn("turn", TuiTurnSummary(ok=False, outcome_unknown=True, error=f"请查询 /result/{RID}"))
    lines = _texts(runtime)
    assert len(lines) == 1
    _plain(lines[0])
    assert RID not in runtime._completed_gateway_requests


@pytest.mark.parametrize("dropped", ["empty", "timeout", "disconnect"])
def test_original_stream_is_reattached_after_drop(tmp_path, monkeypatch, dropped):
    ctx = _context(tmp_path, monkeypatch)
    _begin(ctx)
    runtime = ctx.cfg.tui_runtime
    calls = []

    def observe(request):
        assert request.terminal_path.stem == RID
        calls.append(request)
        if len(calls) == 1:
            request.chunk_offset_ref[0] = 19
            if dropped == "empty":
                return {}
            if dropped == "timeout":
                raise TimeoutError(RID)
            raise ConnectionResetError(RID)
        assert request.chunk_offset_ref == [19] and request.on_chunk is ctx.turn_adapter
        _plain(runtime.notice())
        return {"ok": True, "id": RID, "response": "恢复后的回答"}

    text, _, summary = tui_worker_paths._worker_gateway_path(ctx, observer=observe)
    runtime.complete_turn("turn", summary)
    assert summary.ok and text == "恢复后的回答" and len(calls) == 2
    assert not runtime.notice() and _texts(runtime).count(text) == 1


def test_inactivity_bound_releases_to_existing_background_stream(tmp_path, monkeypatch):
    ctx = _context(tmp_path, monkeypatch)
    _begin(ctx)
    runtime = ctx.cfg.tui_runtime
    notices = []
    set_notice = runtime.set_notice

    def notice(text, **kwargs):
        notices.append(text)
        set_notice(text, **kwargs)

    monkeypatch.setattr(runtime, "set_notice", notice)
    monkeypatch.setattr(gateway_client, "read_gateway_terminal_response_file_when_ready", lambda *a, **k: {})
    _, _, summary = tui_worker_paths._worker_gateway_path(ctx)
    runtime.complete_turn("turn", summary)
    assert 180 <= ctx.cfg.stop_event.now < 183
    assert summary.outcome_unknown and RID not in runtime._owned_gateway_requests
    assert len(notices) == len(_texts(runtime)) == 1
    _plain(notices[0])
    _plain(_texts(runtime)[0])
    seen = set()
    row = dict(schema_version="background_message.v1", thread_id="thread", message_id="message",
               gateway_request_id=RID, display_kind="assistant_response", content="迟到的回答")
    for _ in range(2):
        assert _publish_background_notice_row(runtime, row, seen)
    assert _texts(runtime).count("迟到的回答") == 1


@pytest.mark.parametrize("mode", ["lost", "rejected", "denied", "expired"])
def test_single_submit_and_original_identity_after_lost_receipt(tmp_path, monkeypatch, mode):
    ctx = _context(tmp_path, monkeypatch)
    ctx.job.gateway_request_id = ""
    runtime = ctx.cfg.tui_runtime
    cfg = ctx.cfg
    cfg.jobs = SimpleNamespace(get=lambda: ctx.job, task_done=lambda: setattr(cfg.stop_event, "is_set", lambda: True))
    cfg.local_run_ref, cfg.pending_jobs_ref, cfg.is_running_ref = [None], [1], [False]
    cfg.running_started_at_ref, cfg.running_prompt_ref = [0.0], [""]
    cfg.agent.config = SimpleNamespace()
    cfg.history_lock, cfg.conversation_history, cfg.assistant_outputs = runtime._lock, [], []
    submits, probes, observed = [], [], []

    def submit(*args, **kwargs):
        submits.append(True)
        if mode == "rejected":
            raise GatewayAskSubmissionRejected(RID, 503, dict(error_code="GATEWAY_HTTP_BUSY", next_action="/status"))
        raise GatewayAskSubmissionUnconfirmed(RID)

    def probe(agent, rid, **kwargs):
        probes.append(rid)
        if mode == "denied":
            raise PermissionError(f"Gateway输入状态未获授权（HTTP 403，请求 {rid}）")
        if len(probes) == 1 or mode == "expired":
            raise GatewayAskSubmissionUnconfirmed(rid)
        return {"request_id": rid, "input_state": "queued", "delivery_status": "accepted", "disposition": "queued"}

    def poll(request):
        observed.append(request.terminal_path.stem)
        return {"id": RID, "ok": True, "response": "原回答"}

    monkeypatch.setattr(gateway_client, "submit_chat_request", submit)
    monkeypatch.setattr(gateway_client, "probe_gateway_input_status", probe)
    monkeypatch.setattr(gateway_client, "poll_gateway_chunks", poll)
    tui_worker._tui_worker_body(cfg)
    assert submits == [True] and RID not in runtime._owned_gateway_requests
    assert observed == ([RID] if mode == "lost" else [])
    assert all(rid == RID for rid in probes)
    text = "\n".join(_texts(runtime))
    _plain(text)
    assert {"lost": "原回答", "rejected": "忙", "denied": "权限", "expired": "确认"}[mode] in text


def _response(status, **body):
    stream = io.BytesIO(json.dumps(body).encode())
    stream.status = status
    return stream


# requeued：本来要插进上一轮，没赶上，自己排队跑完了；收条上仍写着上一轮，答案在它自己的编号下。
@pytest.mark.parametrize("mode", ["standalone", "requeued", "active", "consumed", "missing"])
def test_feishu_reconcile_without_user_action(monkeypatch, mode):
    client = im._GatewayReplyPollClient(18421)
    client.credentials = SimpleNamespace(headers=lambda: {})
    incoming = []
    outbound = []
    result_reads = []

    def get(request, **kwargs):
        assert request.get_method() == "GET"
        incoming.append(request.selector)
        if request.selector == f"/input-status/{RID}":
            if mode == "missing":
                raise HTTPError(request.full_url, 404, "", {}, io.BytesIO(b"{}"))
            return _response(200, request_id=RID, target_turn_id="" if mode == "standalone" else "parent",
                             input_state="consumed" if mode == "consumed" else "terminal_unknown")
        assert mode != "consumed" and request.selector == f"/result/{RID}"
        result_reads.append(1)
        if mode in {"active", "missing"}:
            raise HTTPError(request.full_url, 404, "", {}, io.BytesIO(b"{}"))
        if mode == "requeued":
            return _response(200, id=RID, ok=True, response="飞书原回答")
        if len(result_reads) == 1:
            return _response(202, status="waiting", status_message="请查询原请求")
        if len(result_reads) == 2:
            raise HTTPError(request.full_url, 503, "", {}, io.BytesIO(b'{"next_action":"/status"}'))
        return _response(200, id=RID, ok=True, response="飞书原回答")

    monkeypatch.setattr(client, "_open", get)
    store = GatewayReplyDeliveryStore(None)
    worker = GatewayReplyDeliveryWorker(
        store, poll_response=lambda pending: client.poll_response(pending, 0),
        deliver_response=lambda record, text: outbound.append((record.request_id, text)) is None,
        receipt_callbacks=GatewayReplyReceiptCallbacks(poll_input=client.poll_input_receipt),
    )
    worker.enqueue(PendingGatewayReply(
        request_id=RID, channel="feishu", user_id="ou_example", message_id="om_example",
        conversation_id="c", watch_kind="input_receipt", created_at=1.0 if mode == "missing" else im.time.time(),
    ))
    for _ in range(6):
        worker.run_once()
    assert not store.pending()
    if mode in {"standalone", "requeued"}:
        assert outbound == [(RID, "飞书原回答")]
    elif mode == "consumed":
        assert not outbound
    else:
        assert len(outbound) == 1 and "无法确认" in outbound[0][1]
        _plain(outbound[0][1])


@pytest.mark.parametrize("drop", ["truncated", "unconfirmed", "busy"])
def test_feishu_post_loss_keeps_original_identity(monkeypatch, drop):
    client = im.ChannelManager(gateway_port=18421)
    client._reply_poll_client.credentials = SimpleNamespace(headers=lambda: {})
    msg = im.IncomingMessage(channel="feishu", user_id="ou_example", content="hello", message_id="om_example", conversation_id="c")
    expected, _ = http_input_identity(user_id=msg.user_id, channel=msg.channel, conversation_id="c", message_id=msg.message_id)
    posts = []

    def send(request, **kwargs):
        posts.append(request.selector)
        if request.selector == f"/input-status/{expected}":
            return _response(200, request_id=expected, target_turn_id="", input_state="queued")
        if drop == "truncated":
            raise IncompleteRead(b"")
        payload = dict(error_code="INPUT_SUBMISSION_UNCONFIRMED", effect_outcome="unknown", request_id=expected)
        if drop == "busy":
            payload = dict(error_code="GATEWAY_HTTP_BUSY", reason_code="HTTP_ACCEPTANCE_UNCONFIRMED")
        raise HTTPError(request.full_url, 503, "", {}, _response(503, **payload))

    monkeypatch.setattr(im, "open_authenticated_request", send)
    receipt = client._submit_gateway_ask(msg)
    assert posts == ["/ask", f"/input-status/{expected}"] and receipt.request_id == expected
    assert im._gateway_submission_watch_kind(receipt) == "input_receipt"


def test_visible_control_outcomes_never_offer_manual_lookup():
    from agent_py_agent.agent.gateway_parts.memory_candidate_review import _preview_receipt_result
    from agent_py_agent.agent.gateway_parts.private_approval_control import private_approval_status

    _plain(_preview_receipt_result({"state": "consumed_unknown"}).message)
    _plain(private_approval_status(SimpleNamespace(state="terminal_unknown", operation_id="op"))["message"])
