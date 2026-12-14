from __future__ import annotations

# LLM: 回归 m1 kit v11 80 席真机压测（12-14 02:59）丢轮：网关忙时 plain 的一轮既没有请求编号也没有答复上屏。
#   路径一：/ask 在写回执前被明确拒绝（现场为待处理队列满，锁忙与 HTTP 层忙同类；503，未开始，可重试），plain 直接打印技术错误并结束本轮；
#   路径二：网关已写回执但未入队（回执停在 pending），plain 把 pending 当已受理一直等一个永远不会来的终态；
#   路径三：worker 的“正在处理”行分两次写，输入线程的提示符夹进行尾，终端看不到行首提示符。
#   全部为合成运输、合成终态文件与假时钟，不连真实网关、网络或模型。
# 模块用途: 锁定同编号重交（忙碌拒绝与待入队回执）、时限用尽时只说人话、“正在处理”整行一次写出。
import json
import re
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import request_http_client
from agent_py_agent.agent.gateway_parts.input_identity import http_input_identity
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.cli.chat_parts import plain_handlers, plain_worker
from agent_py_agent.cli.chat_parts.plain_handlers import PlainJobContext, _plain_gateway_handle

ANSWER = "合成终答-r184-只应出现一次"
BUSY = {
    "ok": False, "error_code": "GATEWAY_LOCK_BUSY", "effect_outcome": "not_started", "retryable": True,
    "message": "Gateway 记录正忙，本次未执行，请稍后用同一请求重试。", "retry_after": "1",
}
# 现场 T53/T54 收到的拒绝：local/main 待处理队列满 32 条（gateway_inbox_owner_pending_limit 默认 32）。
SATURATED = {
    "ok": False, "error_code": "GATEWAY_INBOX_SATURATED", "effect": "not_started", "effect_outcome": "not_started",
    "retryable": True, "message": "Gateway 待处理队列已达到本次适用的容量，本次未受理。",
    "next_action": "等待 Retry-After 后用同一请求 ID 重试。", "bound": "owner_count", "limit": 32, "occupied": 32,
    "requested": 1, "retry_after": "2",
}
# HTTP 层排队超时的预制回包：只有 effect_outcome 和 Retry-After，没有 retryable 字段。
HTTP_BUSY = {
    "ok": False, "error_code": "GATEWAY_HTTP_BUSY", "reason_code": "HTTP_QUEUE_EXPIRED",
    "message": "HTTP 请求超过处理器前排队时限，本次请求未进入处理器。请稍后重试。", "effect_outcome": "not_started",
    "retry_after": "1",
}


class _Clock:
    """单调时钟只在 sleep 时前进；墙钟沿真实时间，只供观察入口换算截止。"""

    def __init__(self):
        import time as real_time

        self._real = real_time
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def time(self):
        return self._real.time()

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def _ctx(tmp_path: Path, *, cap_seconds: float = 30.0) -> PlainJobContext:
    agent = SimpleNamespace(
        config=SimpleNamespace(
            agent_name="合成助手",
            gateway_port=1,
            gateway_request_timeout=60,
            gateway_submission_timeout_cap_seconds=cap_seconds,
        ),
        root=tmp_path / "workspace",
        workspace_roots=[],
    )
    job = SimpleNamespace(
        user="合成任务", inject=[], prompt_files=[], show_prompt=False,
        request_id="chat-synthetic-184", client_message_id="msg-synthetic-184", original_prompt="合成任务",
    )
    ctx = PlainJobContext(
        job=job,
        agent=agent,
        args=SimpleNamespace(no_save=True, gateway_timeout=2.0),
        paths=gateway_paths_from_root(tmp_path / "gateway"),
        assistant_outputs=[],
        build_history_context=lambda: "",
        current_session_id="sess-synthetic-184",
    )
    ctx.unread_ref = [None]
    return ctx


def _write_terminal(paths, request_id: str) -> None:
    paths.terminal.mkdir(parents=True, exist_ok=True)
    envelope = {
        "schema_version": "gateway_terminal_request.v1",
        "id": request_id,
        "terminal_response": {"id": request_id, "ok": True, "status": "done", "response": ANSWER},
    }
    (paths.terminal / f"{request_id}.json").write_text(json.dumps(envelope, ensure_ascii=False), encoding="utf-8")


def _request_id(body: dict) -> str:
    request_id, _ = http_input_identity(
        user_id=body["user_id"], channel=body["channel"],
        conversation_id=body["conversation_id"], message_id=body["metadata"]["message_id"],
    )
    return request_id


QUEUED = {"input_state": "queued", "disposition": "queued", "delivery_status": "accepted"}
PENDING = {"input_state": "pending", "disposition": "active_turn_input", "delivery_status": "unknown"}


# 函数用途: 合成网关：posts 依次给出每次 /ask 的结果；入队成功的那次才写终态（模拟网关处理完）。
def _gateway(monkeypatch, ctx: PlainJobContext, posts: list, *, receipt: dict | None = None):
    calls = {"posts": [], "gets": [], "receipt": receipt}
    clock = _Clock()

    def post(_agent, body):
        request_id = _request_id(body)
        calls["posts"].append((request_id, body["metadata"]["message_id"]))
        status, payload = posts.pop(0) if posts else (503, BUSY)
        if status == 202:
            calls["receipt"] = QUEUED
            _write_terminal(ctx.paths, request_id)
            return status, {"request_id": request_id, **QUEUED}
        return status, {**({"request_id": request_id} if status == 500 else {}), **payload}

    def get(_agent, _identity, path, *, timeout):
        calls["gets"].append(path)
        if calls["receipt"] is None:
            return 404, {}
        return 200, {"request_id": path.rsplit("/", 1)[-1], **calls["receipt"]}

    monkeypatch.delenv("MY_AGENT_TUI_NETWORK", raising=False)
    monkeypatch.delenv("MY_AGENT_GATEWAY_URL", raising=False)
    monkeypatch.setattr(plain_handlers, "check_gateway_alive", lambda _paths: True)
    monkeypatch.setattr(plain_handlers, "time", clock)
    monkeypatch.setattr(request_http_client, "post_gateway_ask", post)
    monkeypatch.setattr(request_http_client, "_get_local_gateway_json", get)
    return calls, clock


@pytest.mark.parametrize("refusal", [SATURATED, BUSY, HTTP_BUSY], ids=["inbox-saturated", "lock-busy", "http-busy"])
def test_busy_rejection_resubmits_same_message_and_shows_answer(tmp_path, monkeypatch, capsys, refusal):
    ctx = _ctx(tmp_path)
    calls, clock = _gateway(monkeypatch, ctx, [(503, refusal), (202, None)])

    text, streamed = _plain_gateway_handle(ctx)

    out = capsys.readouterr().out
    assert (text, streamed) == (ANSWER, False)
    assert out.count(ANSWER) == 1, out
    assert ctx.job.completion_status == "completed"
    # 同一消息编号 -> 同一请求编号；网关按原回执去重，不会多出一条输入。
    assert len(calls["posts"]) == 2 and len(set(calls["posts"])) == 1, calls["posts"]
    assert clock.sleeps == [float(refusal["retry_after"])], "按网关的 Retry-After 再交"
    assert "gwreq-msg-" not in out and "HTTP" not in out and "错误" not in out


def test_pending_receipt_is_resubmitted_until_queued(tmp_path, monkeypatch, capsys):
    ctx = _ctx(tmp_path)
    unknown = {"ok": False, "error_code": "INPUT_SUBMISSION_UNCONFIRMED", "effect_outcome": "unknown",
               "retryable": False, "message": "发生存储错误，原请求的受理状态待确认。"}
    # 第一次：网关写了回执但入队失败（回执停在 pending）；第二次同编号重交由网关补入队。
    calls, _clock = _gateway(monkeypatch, ctx, [(500, unknown), (202, None)], receipt=PENDING)

    text, _streamed = _plain_gateway_handle(ctx)

    out = capsys.readouterr().out
    assert text == ANSWER and out.count(ANSWER) == 1, out
    assert len(calls["posts"]) == 2 and len(set(calls["posts"])) == 1, calls["posts"]
    assert calls["gets"] == [f"/input-status/{calls['posts'][0][0]}"]
    assert plain_handlers._UNREAD_NOTICE not in out


def test_queued_receipt_is_observed_without_resubmission(tmp_path, monkeypatch, capsys):
    ctx = _ctx(tmp_path)
    posted = []

    def lost_receipt(_agent, body):
        # 网关已入队并完成，只是回执在运输中丢失：不得重交。
        posted.append(_request_id(body))
        _write_terminal(ctx.paths, posted[-1])
        return 0, {}

    calls, _clock = _gateway(monkeypatch, ctx, [], receipt=QUEUED)
    monkeypatch.setattr(request_http_client, "post_gateway_ask", lost_receipt)

    text, _streamed = _plain_gateway_handle(ctx)

    assert text == ANSWER
    assert len(posted) == 1
    assert calls["gets"] == [f"/input-status/{posted[0]}"]


def test_busy_until_deadline_says_plain_words_and_stops(tmp_path, monkeypatch, capsys):
    ctx = _ctx(tmp_path, cap_seconds=5.0)
    calls, clock = _gateway(monkeypatch, ctx, [])

    with pytest.raises(request_http_client.GatewayAskSubmissionRejected) as raised:
        _plain_gateway_handle(ctx)

    out = capsys.readouterr().out
    assert raised.value.user_notified is True
    assert plain_handlers._BUSY_NOT_DELIVERED_NOTICE in out
    assert "gwreq-msg-" not in out and "HTTP" not in out and "my-agent" not in out
    assert len(calls["posts"]) == 5 and clock.now - 1000.0 < 5.0, (calls["posts"], clock.sleeps)


class _Wire:
    """模拟输入线程在 worker 写完“正在处理”这一段的瞬间打印提示符（压测下被抢占时的真实交错）。"""

    def __init__(self):
        self.parts = []

    def write(self, text):
        self.parts.append(text)
        if "正在处理" in text:
            self.parts.append("❯ ")
        return len(text)

    def flush(self):
        return None


def test_processing_line_is_one_write_so_prompt_stays_at_line_start(monkeypatch):
    wire = _Wire()
    monkeypatch.setattr("sys.stdout", wire)
    monkeypatch.setattr(plain_worker, "_plain_gateway_handle", lambda _ctx: ("", False))
    cfg = SimpleNamespace(
        use_gateway=True, unread_ref=[None], state_lock=threading.Lock(), running_request_id_ref=[""],
        agent=SimpleNamespace(config=SimpleNamespace(agent_name="合成助手")), args=SimpleNamespace(),
        paths=None, assistant_outputs=[], build_history_context=lambda: "", current_session_id="sess-184",
        local_run_ref=[None],
    )
    job = SimpleNamespace(user="合成任务 z184", request_id="chat-184")

    plain_worker._plain_process_job(cfg, job)

    output = "".join(wire.parts)
    assert "正在处理: 合成任务 z184\n" in output, output
    # kit 与人眼都以行首 ❯ 认提示符；夹在行尾即看不到“可以输入了”。
    assert re.search(r"(?m)^❯ ", output), output
