from __future__ import annotations

# LLM: 回归 m1 漏显：网关已完成本轮，plain 客户端却不显示答复也不再给提示。
#   路径一：/ask 回执在运输中丢失（网关已受理并完成），plain 曾直接按“状态未知”退出、从不观察原请求，
#   而 TUI 早已按原编号核对受理后续接观察。路径二：放弃等待前不再只信热路径，用网关同一规范读口终核一次。
#   全部为合成文件与假时钟，不连真实网关、网络或模型。
# 模块用途: 锁定 plain 回执丢失后续接原请求只显示一次、有界放弃时给出编号与查看办法、放弃前终核及无正文诊断。
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import request_http_client
from agent_py_agent.agent.gateway_parts.durable_commit import TERMINAL_COMMIT_TOKEN
from agent_py_agent.agent.gateway_parts.input_identity import http_input_identity
from agent_py_agent.agent.gateway_parts.paths import gateway_chunk_path, gateway_paths_from_root
from agent_py_agent.cli.chat_parts import gateway_client, plain_handlers
from agent_py_agent.cli.chat_parts.gateway_client import (
    GatewayChunkPollRequest,
    poll_gateway_chunks,
)
from agent_py_agent.cli.chat_parts.plain_handlers import PlainJobContext, _plain_gateway_handle

ANSWER = "合成终答-7f3a-只应出现一次"


def _envelope(request_id: str, **extra) -> dict:
    return {
        "schema_version": "gateway_terminal_request.v1",
        "id": request_id,
        "terminal_response": {"id": request_id, "ok": True, "status": "done", "response": ANSWER},
        **extra,
    }


def _write_terminal(paths, request_id: str, **extra) -> Path:
    paths.terminal.mkdir(parents=True, exist_ok=True)
    path = paths.terminal / f"{request_id}.json"
    path.write_text(json.dumps(_envelope(request_id, **extra), ensure_ascii=False), encoding="utf-8")
    return path


def _plain_ctx(tmp_path: Path, *, cap_seconds: float) -> PlainJobContext:
    agent = SimpleNamespace(
        config=SimpleNamespace(
            agent_name="合成助手",
            gateway_port=1,
            gateway_request_timeout=5,
            gateway_submission_timeout_cap_seconds=cap_seconds,
        ),
        root=tmp_path / "workspace",
        workspace_roots=[],
    )
    job = SimpleNamespace(
        user="合成任务", inject=[], prompt_files=[], show_prompt=False,
        request_id="chat-synthetic-1", client_message_id="msg-synthetic-1", original_prompt="合成任务",
    )
    return PlainJobContext(
        job=job,
        agent=agent,
        args=SimpleNamespace(no_save=True, gateway_timeout=3.0),
        paths=gateway_paths_from_root(tmp_path / "gateway"),
        assistant_outputs=[],
        build_history_context=lambda: "",
        current_session_id="sess-synthetic",
    )


# 函数用途: 合成“网关已受理并完成、/ask 回执丢失”的运输；只记录调用，不连网络。
def _lost_receipt_gateway(monkeypatch, ctx: PlainJobContext, *, input_status: tuple[int, dict] | None):
    calls = {"posts": [], "gets": []}

    def post(_agent, body):
        request_id, _ = http_input_identity(
            user_id=body["user_id"], channel=body["channel"],
            conversation_id=body["conversation_id"], message_id=body["metadata"]["message_id"],
        )
        calls["posts"].append(request_id)
        _write_terminal(ctx.paths, request_id)
        return 0, {}

    def get(_agent, _identity, path, *, timeout):
        calls["gets"].append(path)
        request_id = path.rsplit("/", 1)[-1]
        if input_status is None:
            return 0, {}
        status, body = input_status
        return status, {"request_id": request_id, **body}

    monkeypatch.delenv("MY_AGENT_TUI_NETWORK", raising=False)
    monkeypatch.delenv("MY_AGENT_GATEWAY_URL", raising=False)
    monkeypatch.setattr(plain_handlers, "check_gateway_alive", lambda _paths: True)
    monkeypatch.setattr(request_http_client, "post_gateway_ask", post)
    monkeypatch.setattr(request_http_client, "_get_local_gateway_json", get)
    return calls


def test_plain_lost_ask_receipt_still_shows_finished_answer_once(tmp_path, monkeypatch, capsys):
    ctx = _plain_ctx(tmp_path, cap_seconds=2.0)
    calls = _lost_receipt_gateway(
        monkeypatch, ctx,
        input_status=(200, {"input_state": "queued", "disposition": "queued", "delivery_status": "accepted"}),
    )

    text, streamed = _plain_gateway_handle(ctx)

    out = capsys.readouterr().out
    assert (text, streamed) == (ANSWER, False)
    assert out.count(ANSWER) == 1, out
    assert ctx.job.completion_status == "completed"
    assert len(calls["posts"]) == 1, "回执丢失后不得重投原输入"
    assert calls["gets"] == [f"/input-status/{calls['posts'][0]}"]
    assert "my-agent gateway result" not in out


def test_plain_unconfirmed_receipt_gives_up_bounded_and_names_request(tmp_path, monkeypatch, capsys):
    ctx = _plain_ctx(tmp_path, cap_seconds=0.3)
    ctx.unread_ref = [None]
    calls = _lost_receipt_gateway(monkeypatch, ctx, input_status=None)

    with pytest.raises(request_http_client.GatewayAskSubmissionUnconfirmed):
        _plain_gateway_handle(ctx)

    out = capsys.readouterr().out
    request_id = calls["posts"][0]
    assert len(calls["posts"]) == 1
    assert calls["gets"] and set(calls["gets"]) == {f"/input-status/{request_id}"}
    assert ANSWER not in out
    assert "my-agent gateway result" not in out and request_id not in out
    assert plain_handlers._UNREAD_NOTICE in out
    assert ctx.unread_ref[0] == [request_id, 0]


class _FakeClock:
    """每次读单调时钟前进 1 秒；墙钟沿真实时间，只供入口一次性换算截止。"""

    def __init__(self):
        import time as real_time

        self._real = real_time
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        self.now += 1.0
        return self.now

    def time(self):
        return self._real.time()

    def sleep(self, seconds):
        self.sleeps.append(seconds)


def _poll_request(paths, request_id: str) -> GatewayChunkPollRequest:
    import time

    return GatewayChunkPollRequest(
        gateway_chunk_path(paths, request_id),
        paths.terminal / f"{request_id}.json",
        time.time() + 0.5,
        lambda _chunk: True,
        [0],
        [0],
    )


def test_poll_final_read_catches_terminal_published_at_give_up(tmp_path, monkeypatch, capsys):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    request_id = "gwreq-msg-" + "1" * 32
    real_reader = gateway_client.read_gateway_terminal_response_file_when_ready

    def read_then_publish(path, **kwargs):
        # 热路径读完的下一刻网关才发表终态：这一拍读不到，正好又到放弃时限。
        response = real_reader(path, **kwargs)
        _write_terminal(paths, request_id)
        return response

    monkeypatch.setattr(gateway_client, "time", _FakeClock())
    monkeypatch.setattr(gateway_client, "read_gateway_terminal_response_file_when_ready", read_then_publish)

    response = poll_gateway_chunks(_poll_request(paths, request_id))

    err = capsys.readouterr().err
    assert response.get("response") == ANSWER
    assert f"request_id={request_id} final_read=recovered" in err
    assert ANSWER not in err


@pytest.mark.parametrize("case", ["missing", "durability_pending"])
def test_poll_give_up_diagnostic_names_read_outcome_without_text(tmp_path, monkeypatch, capsys, case):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    request_id = "gwreq-msg-" + "2" * 32
    if case == "durability_pending":
        # 终态已写但持久确认未发表：仍不能当作已完成显示。
        _write_terminal(paths, request_id, **{TERMINAL_COMMIT_TOKEN: "tok-synthetic"})
    monkeypatch.setattr(gateway_client, "time", _FakeClock())

    response = poll_gateway_chunks(_poll_request(paths, request_id))

    err = capsys.readouterr().err
    assert response == {}
    lines = [line for line in err.splitlines() if "wait_end" in line]
    assert len(lines) == 1, err
    assert f"request_id={request_id} final_read={case} waited_s=" in lines[0]
    assert ANSWER not in err


def test_plain_poll_timeout_names_request_and_lookup(tmp_path, monkeypatch, capsys):
    ctx = _plain_ctx(tmp_path, cap_seconds=2.0)
    ctx.unread_ref = [None]
    monkeypatch.delenv("MY_AGENT_TUI_NETWORK", raising=False)
    monkeypatch.delenv("MY_AGENT_GATEWAY_URL", raising=False)
    monkeypatch.setattr(plain_handlers, "check_gateway_alive", lambda _paths: True)
    monkeypatch.setattr(
        plain_handlers, "submit_chat_request",
        lambda paths, **_kw: ("gwreq-msg-" + "3" * 32, gateway_chunk_path(paths, "gwreq-msg-" + "3" * 32), None),
    )

    with pytest.raises(TimeoutError):
        _plain_gateway_handle(ctx, observer=lambda _request: {})

    out = capsys.readouterr().out
    assert "my-agent gateway result" not in out and "gwreq-msg-" not in out
    assert plain_handlers._UNREAD_NOTICE in out
    assert ctx.unread_ref[0] == ["gwreq-msg-" + "3" * 32, 0]
