"""Synthetic approval and credential-bearing script lifecycles, including the caller's ContextVars."""
from __future__ import annotations

import json
import os
import socket
import threading
import time
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.run_claim import (
    ConversationRunClaimHeartbeat,
    claim_heartbeat_interval_seconds,
)
from agent_py_agent.agent.tooling import action_policy as policy
from agent_py_agent.agent.tooling._filesystem_read import ReadFileTool
from agent_py_agent.agent.tooling.runtime_contracts import ToolCall
from agent_py_agent.agent.tooling.web_fetch_runtime import RawResponseParts
from agent_py_agent.agent.user_space.owner_policy import OwnerServiceStore
from agent_py_agent.agent.workflows.credential_rpc import credential_rpc
from agent_py_agent.agent.workflows.script_runner import _credential_socket_directory
from agent_py_agent.tests import test_space_shared_credential_pool as space_fixture

_MARK = ContextVar("fixture_caller", default="unset")
_CONFIG = {"enabled": True, "timeout_seconds": 30, "max_calls_per_hour": 100}


def _approver(home, sequence):
    # 原产品索引生成审批 ID/binding；使用宿主显式提供的合成模型，不调用网络模型。
    paths = SimpleNamespace(owner_id=home.name, owner_home_dir=home)
    host = SimpleNamespace(home_paths=paths)
    suffix = str(sequence)
    call = ToolCall("call-" + suffix, ReadFileTool.model_spec.name, {"path": "note.txt"},
                    "native", ReadFileTool.model_spec.schema_hash,
                    "run-" + suffix, "turn-" + suffix, "attempt-" + suffix)
    request = SimpleNamespace(call=call, owner_scope_root=str(home))
    runtime = ReadFileTool
    row = policy.add_pending(request, runtime, SimpleNamespace(rule_id="synthetic", decision="judge"))
    bound = policy._JudgeCall(host, home, paths.owner_id, call.turn_id, call.run_id, call.attempt_id,
                              row["approval_id"], row["binding"], time.time)
    return bound, row, request, runtime


def _count_starts(monkeypatch):
    starts = []
    start = threading.Thread.start

    def count(thread):
        starts.append(thread.name)
        return start(thread)

    monkeypatch.setattr(threading.Thread, "start", count)
    return starts


def _counts(starts):
    # 同名（以及每次编号不同的 Thread-N）都必须计数，不靠过滤名字把额外线程藏掉。
    return {"starts": len(starts), "egress": sum(name.startswith("egress-accept-") for name in starts)}


def _one_judge(home, index, model, config=_CONFIG):
    bound, row, request, runtime = _approver(home, index)
    if model is None:
        worker = policy.schedule_for_request(request, runtime, row, config, bound.host)
    else:
        worker = policy.schedule_judge(bound, row, config, model_call=model)
    assert worker is not None
    return worker, row


def _join(worker):
    worker.join(15)
    assert not worker.is_alive()


def test_50_indexed_judge_requests_reuse_workers_and_leave_decisions_with_owner(tmp_path, monkeypatch):
    seen = []
    claim = policy._claim_judge

    def observe(*args):
        seen.append(_MARK.get())
        _MARK.set("changed-only-in-worker")
        return claim(*args)

    monkeypatch.setattr(policy, "_claim_judge", observe)

    def model(request):
        return {"decision": "escalate", "reason": "example"}

    starts = _count_starts(monkeypatch)
    for index in range(51):
        tag = _MARK.set(index)
        try:
            worker, row = _one_judge(tmp_path, index, model if index else None)
            _join(worker)
            assert _MARK.get() == index
        finally:
            _MARK.reset(tag)
        current = OwnerServiceStore(tmp_path).get("policy_pending_index", row["approval_id"])
        assert current["state"] == "pending"
        if index == 0:
            starts.clear()  # 首次裁决工位可懒启动。
    assert seen == list(range(51))
    assert _counts(starts)["starts"] == 0, _counts(starts)


@contextmanager
def _held_script_space(tmp_path):
    space = space_fixture._space(tmp_path, "user")
    # 原压力夹具只 acquire；90 秒后所有者执行已失效。复用生产心跳维护同一次认领，不补签或放宽期限。
    agent = space.agent
    store = agent.conversation_store
    tid = agent._current_run_params.task_attributes["conversation_thread_id"]
    claim = store.claims.load(tid)
    ttl = agent.config.background_claim_ttl_seconds
    heartbeat = ConversationRunClaimHeartbeat({
        "store": store, "thread_id": tid, "claim_id": claim["claim_id"], "lease_seconds": ttl,
        "interval_seconds": claim_heartbeat_interval_seconds(ttl_seconds=ttl),
    })
    heartbeat.start()
    try:
        yield space
    finally:
        heartbeat.stop()
        store.claims.finish({"thread_id": tid, "claim_id": claim["claim_id"], "status": "finished"})


@pytest.fixture
def active_saved_script(tmp_path, monkeypatch):
    with _held_script_space(tmp_path) as space:
        yield _save_read_only_script(space, monkeypatch)


def _save_read_only_script(space, monkeypatch):
    origin = space_fixture.LOG_PORTAL
    secret = space_fixture._secret("user", "thread-reuse")
    space_fixture._submit(space, origin, secret=secret, alias="reports")
    seen = []

    def fetch(request, **_):
        assert request.headers.get("Authorization") == "Bearer " + secret
        seen.append(_MARK.get())
        _MARK.set("changed-only-in-listener")
        return RawResponseParts(200, {"Content-Type": "text/plain"}, b"example", request.url)

    monkeypatch.setattr("agent_py_agent.agent.tooling.web_fetch_tools.fetch_raw_response", fetch)
    code = ("from agent_py_agent.runtime_sdk import credential_request\n"
            "assert credential_request('reports', 'GET', '/status')['body'] == b'example'\n"
            "print('fixture-ok')\n")
    saved = space_fixture._tool(space, "scripts", {"action": "save", "effects": "read_only",
        "script_id": "thread_reuse", "description": "读取合成示例", "code": code, "interpreter": "python3"})
    assert saved.ok, saved.output
    return space, seen


def _run_script(space, index):
    return space_fixture._tool(space, "scripts", {
        "action": "run", "script_id": "thread_reuse", "credentials": ["reports"], "inputs": {"sample": index}})


def test_50_saved_scripts_each_use_their_own_credential_rpc(active_saved_script, monkeypatch):
    space, seen = active_saved_script
    starts = _count_starts(monkeypatch)
    failures = Counter()
    for index in range(51):
        tag = _MARK.set(index)
        try:
            result = _run_script(space, index)
            if not result.ok or "fixture-ok" not in result.output:
                detail = json.loads(result.output) if result.output.startswith("{") else {}
                failures[detail.get("reported_error_code") or result.error_code] += 1
            assert _MARK.get() == index
        finally:
            _MARK.reset(tag)
        if index == 0:
            starts.clear()  # 不含进程级工位/服务首次扩容。
    assert not failures, failures
    assert seen == list(range(51))
    # 完整 scripts.run 还会按需启动独立的出站路由线程；基线 50 轮有 31 条。
    counts = _counts(starts)
    lease_starts = sum(name.startswith("lease-renew_") for name in starts)
    assert counts["starts"] == counts["egress"] + lease_starts, {**counts, "lease_renew": lease_starts}


@contextmanager
def _live_rpc(home, seen):
    env = {}

    def serve(call, _lease, _material, **_):
        seen.append(_MARK.get())
        _MARK.set("not-the-next-listener")
        return {"status": 200, "headers": {}, "body": b"example"}

    lease = SimpleNamespace(credential_use=SimpleNamespace(script_http_handler=lambda: serve))
    with _credential_socket_directory() as root, credential_rpc(
        {"reports": (lease, object())}, home, None, "read_only", env, socket_root=root
    ) as (path, start):
        token_file = Path(env["MY_AGENT_CREDENTIAL_RPC_TOKEN_FILE"])
        start(os.getpid())
        # 真实内核对端、该运行自己签发的 token；不替换鉴权或身份核对。
        with socket.socket(socket.AF_UNIX) as conn:
            conn.connect(str(path))
            call = {"token": token_file.read_text(), "op": "http", "target": "reports",
                    "method": "GET", "path_or_url": "/status"}
            conn.sendall(json.dumps(call).encode() + b"\n")
            with conn.makefile("rb") as reply:
                assert json.loads(reply.readline().decode())["status"] == 200
        yield
    assert not path.exists() and not root.exists() and not token_file.exists()


def test_50_listener_lifecycles_while_judge_can_start(tmp_path, monkeypatch):
    starts = _count_starts(monkeypatch)
    seen = []
    for index in range(51):
        mark = _MARK.set(index)
        try:
            with _live_rpc(tmp_path, seen):
                if index == 0:
                    worker, _ = _one_judge(tmp_path, "during-listen",
                        lambda _: {"decision": "escalate", "reason": "fixture"})
                    _join(worker)  # 监听仍活着，评审不排在它后面。
            assert _MARK.get() == index
        finally:
            _MARK.reset(mark)
        if index == 0:
            starts.clear()
    assert seen == list(range(51))
    assert _counts(starts)["starts"] == 0, _counts(starts)


def test_deadline_reports_before_inert_model_returns():
    # 只测期限工作项。没有 owner、审批存储或凭据，不代替授权入口验收。
    from agent_py_agent.agent.concurrency.daemon_executor import RUNTIME_DEADLINES, DeferredCall

    expired, release, other_deadline = threading.Event(), threading.Event(), threading.Event()
    observations = []

    def timeout():
        observations.append(_MARK.get())
        expired.set()
        assert release.wait(10)

    def delayed(request):
        try:
            assert expired.wait(10)
            RUNTIME_DEADLINES.start(DeferredCall(other_deadline.set), 0)
            # 即使本次到期的结算仍在阻塞，别的截止提示也照常派发。
            assert other_deadline.wait(5)
            return request
        finally:
            release.set()

    token = _MARK.set("expiry-context")
    try:
        reply, late = policy._invoke_judge_before_deadline(delayed, "example", 0.01, timeout)
    finally:
        _MARK.reset(token)
    assert reply == "example" and late and observations == ["expiry-context"]


def test_50_timely_inert_model_calls_do_not_start_threads(monkeypatch):
    starts = _count_starts(monkeypatch)
    expired = []
    for index in range(51):
        reply, late = policy._invoke_judge_before_deadline(lambda x: x, index, 20, lambda: expired.append(index))
        assert reply == index and not late
        if index == 0:
            starts.clear()
    assert not expired and not starts
