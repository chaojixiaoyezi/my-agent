"""干净完成的轮次不把模型已看到并处理的中途确定失败说成整轮未完成；uncertain 与未完成轮次照常温和提示。"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter.delivery import PendingGatewayReply
from agent_py_agent.agent.adapter.manager import _calm_im_turn_notices, _GatewayReplyPollClient
from agent_py_agent.agent.agent_core.models import AgentRunResult
from agent_py_agent.agent.gateway_parts.client_credentials import GatewayClientCredentials
from agent_py_agent.agent.gateway_parts.http_handlers import _public_result
from agent_py_agent.agent.gateway_parts.request_worker import _process_gateway_requests
from agent_py_agent.agent.tooling.operation_verification import _overall_verification_status
from agent_py_agent.agent.turn_end import operation_verification_calm_notice, turn_end_notice
from agent_py_agent.cli.chat_parts.gateway_client import (
    ChatRequestContent,
    NetworkGatewayObserver,
    submit_chat_request,
)
from agent_py_agent.cli.chat_parts.plain_handlers import PlainJobContext, _plain_gateway_handle
from agent_py_agent.cli.chat_parts.tui_worker_paths import _calm_turn_notices, _gateway_outcome
from agent_py_agent.tests.test_b3_closeout_c3_runtime import _client, _controlled_result, _observer
from agent_py_agent.tests.test_s2w2_tui_network_mode import startup_gateway as startup_gateway

_PARTIAL = "本轮部分变更操作已完成，其余操作未全部完成；已有结果已保留，如需继续请核对当前状态。"
_NOT_STARTED = "本轮请求中的变更操作未开始执行，原状态未受影响。"
_REPLY = "只读代码审计已完成，7 项清单全部关闭。"
_LENGTH = turn_end_notice("max-tokens")
_NON_COMPLETED = (
    ("interrupted", "unfinished"),
    ("aborted", "cancelled"),
    ("max-tokens", "unfinished"),
    ("error", "error"),
    ("blocked", "blocked"),
)


# LLM: 复刻 live 轮次 gwreq-msg-a9412c… 的结构：19 项 mutating 编排调用，17 成功、2 次中途 resolve_capability_requests 失败。
#   各工具成功数只作示意，总数与失败项按事故记录；整轮状态由生产分类器计算，不手写。
# 函数用途: 生成 live 形状的当前请求操作核验。
def _live_verification() -> dict[str, object]:
    operations = [
        {"tool": tool, "effect": "mutating", "verification_status": "succeeded", "error_code": "",
         "handler_executed": True, "operation_id": f"op-{tool}-{index}"}
        for tool, count in (("create_subagents", 5), ("send_guidance", 4), ("run_command", 5), ("task_progress", 3))
        for index in range(count)
    ]
    operations += [
        {"tool": "resolve_capability_requests", "effect": "mutating", "verification_status": "failed",
         "error_code": "TOOL_RUNTIME_ERROR", "effect_outcome": "failed", "handler_executed": True,
         "operation_id": f"op-resolve-{index}"}
        for index in range(2)
    ]
    counts = dict.fromkeys(("succeeded", "failed", "not_started", "unknown", "cancelled", "incomplete", "unverified"), 0)
    counts.update(succeeded=17, failed=2)
    return {"schema": "operation_verification.v1", "scope": "current_request_only",
            "status": _overall_verification_status(operations), "operation_count": len(operations),
            "omitted_operation_count": 0, "counts": counts, "operations": operations}


def _not_started_verification() -> dict[str, object]:
    return {"schema": "operation_verification.v1", "scope": "current_request_only", "status": "not_started",
            "operation_count": 1, "omitted_operation_count": 0, "counts": {"not_started": 1},
            "operations": [{"tool": "write_file", "effect": "mutating", "verification_status": "not_started",
                            "error_code": "DELEGATED_SCOPE_DENIED", "handler_executed": False}]}


def _uncertain_verification() -> dict[str, object]:
    return {"schema": "operation_verification.v1", "scope": "current_request_only", "status": "uncertain",
            "operation_count": 3, "omitted_operation_count": 0, "counts": {"succeeded": 1, "unverified": 2},
            "operations": []}


def _gateway_body(verification: dict[str, object], **fields: object) -> dict[str, object]:
    return {"id": "req-audit", "ok": True, "status": "done", "response": _REPLY,
            "operation_verification": verification, **fields}


def _local_result(verification: dict[str, object], *, turn_end_reason: str, runtime_status: str = "ok") -> AgentRunResult:
    return AgentRunResult(prompt="", response=_REPLY, backend="echo", used_memories=0,
                          turn_end_reason=turn_end_reason, runtime_status=runtime_status,
                          operation_verification=verification)


# LLM: 三端共用同一判据：Gateway 原结果（管理员 TUI/Plain）、公开投影（普通飞书用户）和本地直连结果对象。
#   长度提示由各端独立追加，这里只剥离它，比对操作核验提示本身。
# 函数用途: 汇总一个结果在全部渲染入口得到的操作核验温和提示。
def _all_surface_notices(gateway_body: dict[str, object], local: AgentRunResult) -> set[str]:
    public = _public_result(gateway_body)
    im_items = [*_calm_im_turn_notices(gateway_body), *_calm_im_turn_notices(public)]
    return {
        operation_verification_calm_notice(gateway_body),
        *(_calm_turn_notices(item).replace(_LENGTH, "").strip() for item in (gateway_body, public, local)),
        *(item.removeprefix("提示：") for item in im_items if item != f"提示：{_LENGTH}"),
    }


def test_live_shape_completed_turn_has_no_incomplete_operations_notice():
    verification = _live_verification()
    assert verification["status"] == "partial"
    body = _gateway_body(verification, turn_end_reason="completed")
    assert _all_surface_notices(body, _local_result(verification, turn_end_reason="completed")) == {""}


def test_completed_turn_with_not_started_operation_has_no_notice():
    verification = _not_started_verification()
    body = _gateway_body(verification, turn_end_reason="completed")
    assert _all_surface_notices(body, _local_result(verification, turn_end_reason="completed")) == {""}


def test_completed_turn_keeps_uncertain_side_effect_notice():
    verification = _uncertain_verification()
    body = _gateway_body(verification, turn_end_reason="completed")
    expected = "本轮有 2 项操作副作用未完全确认（其余已照常完成）；如需核对请按正文确认单项，勿整轮重发。"
    assert _all_surface_notices(body, _local_result(verification, turn_end_reason="completed")) == {expected}


@pytest.mark.parametrize(("reason", "runtime_status"), _NON_COMPLETED)
@pytest.mark.parametrize(("make", "expected"), [(_live_verification, _PARTIAL), (_not_started_verification, _NOT_STARTED)])
def test_non_completed_turn_keeps_partial_and_not_started_notices(reason, runtime_status, make, expected):
    verification = make()
    body = _gateway_body(verification, turn_end_reason=reason, runtime_status=runtime_status)
    local = _local_result(verification, turn_end_reason=reason, runtime_status=runtime_status)
    assert _all_surface_notices(body, local) == {expected}


# LLM: 公开投影会裁掉 runtime 字段并丢弃非协议结束值；缺失、非协议值或 ok 不是准确 True 时都不能推成干净完成。
@pytest.mark.parametrize("fields", [
    {},
    {"runtime_status": "ok"},
    {"turn_end_reason": "unfinished"},
    {"turn_end_reason": "stopped"},
    {"turn_end_reason": "work_pending"},
    {"turn_end_reason": "completed", "ok": False},
    {"turn_end_reason": "completed", "ok": "true"},
    {"turn_end_reason": "completed", "ok": None},
])
def test_partial_notice_kept_without_exact_completed_fact(fields):
    body = {key: value for key, value in {**_gateway_body(_live_verification()), **fields}.items() if value is not None}
    assert operation_verification_calm_notice(body) == _PARTIAL


# LLM: 真实 Gateway 处理与认证 HTTP 往返；飞书走适配层原回复轮询，TUI 与 Plain 消费同一 /result。只替换模型运行结果。
@pytest.mark.parametrize(("runtime", "expected"), [
    ({}, ""),
    ({"turn_end_reason": "interrupted", "runtime_status": "unfinished",
      "runtime_reason": "TOOL_ROUND_LIMIT_REACHED", "runtime_source": "tool_loop"}, _PARTIAL),
    ({"turn_end_reason": "max-tokens", "runtime_status": "unfinished",
      "runtime_reason": "MODEL_RESPONSE_TRUNCATED", "runtime_source": "tool_loop"}, _PARTIAL),
])
def test_gateway_feishu_tui_and_plain_follow_turn_end_for_live_partial_shape(startup_gateway, monkeypatch, capsys,
                                                                            runtime, expected):
    gateway = startup_gateway
    _controlled_result(monkeypatch, text=_REPLY, verification=_live_verification(), **runtime)
    identity = {"user": "ou_feishu_audit", "channel": "feishu"}
    request_id, _, _ = submit_chat_request(
        gateway.paths,
        content=ChatRequestContent("只读审计代码", [], [], True, False, None,
                                   chat_session_id="audit-session", client_message_id="audit-msg"),
        agent=_client(gateway, **identity),
    )
    assert _process_gateway_requests(gateway.host, gateway.paths, worker_id="audit-notice") == 1

    status, body = _observer(gateway, **identity).request_json("GET", f"/result/{request_id}")
    assert status == 200 and body["ok"] is True and body["status"] == "done" and body["error_code"] == ""
    assert body["turn_end_reason"] == runtime.get("turn_end_reason", "completed")
    public_verification = body["channel_delivery"]["operation_verification"]
    assert public_verification["status"] == "partial" and public_verification["operation_count"] == 19
    assert public_verification["counts"]["succeeded"] == 17 and public_verification["counts"]["failed"] == 2

    # 飞书：适配层原轮询经认证 HTTP 取同一结果，回复正文后只在未完成轮次附提示。
    poller = _GatewayReplyPollClient(gateway.server.server.server_address[1])
    poller.credentials = GatewayClientCredentials(gateway.client_home, configured_token=gateway.token)
    pending = PendingGatewayReply(request_id, "feishu", identity["user"], "om_audit", conversation_id="oc_audit")
    delivered = poller.poll_response(pending, interval=0)
    assert delivered is not None and _REPLY in delivered and not delivered.startswith("错误")
    assert (f"提示：{expected}" in delivered) if expected else (_PARTIAL not in delivered and "提示：" not in delivered)

    # TUI：同一 /result 进入原完成摘要。
    ctx = SimpleNamespace(job=SimpleNamespace(show_prompt=False),
                          cfg=SimpleNamespace(state_lock=threading.Lock(), last_token_estimate_ref=[0]))
    _, _, summary = _gateway_outcome(ctx, body)
    assert summary.ok is True and summary.error == ""
    assert (expected in summary.notice) if expected else (summary.notice == "")

    # Plain：真实提交、处理和轮询；只在未完成轮次打印 [提示]。
    job = SimpleNamespace(user="只读审计代码", request_id="plain-audit", inject=[], prompt_files=[], show_prompt=False)
    plain_ctx = PlainJobContext(job, _client(gateway, **identity), SimpleNamespace(no_save=False), gateway.paths, [], str,
                                current_session_id="plain-audit-session")
    submitted = threading.Event()
    original_submit = NetworkGatewayObserver.submit

    def submit_and_signal(observer, payload):
        reply = original_submit(observer, payload)
        submitted.set()
        return reply

    monkeypatch.setattr(NetworkGatewayObserver, "submit", submit_and_signal)
    capsys.readouterr()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(_plain_gateway_handle, plain_ctx)
        assert submitted.wait(5)
        assert _process_gateway_requests(gateway.host, gateway.paths, worker_id="plain-audit-notice") == 1
        assert future.result(timeout=15)[0] == _REPLY
    assert plain_ctx.job.completion_status == "completed"
    out = capsys.readouterr().out
    assert ("[提示]" in out and expected in out) if expected else ("[提示]" not in out)
