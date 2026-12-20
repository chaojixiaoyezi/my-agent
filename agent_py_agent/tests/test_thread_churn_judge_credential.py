"""Synthetic approval and credential-bearing script lifecycles, including the caller's ContextVars."""
from __future__ import annotations

import json
import threading
from collections import Counter
from contextvars import ContextVar

from agent_py_agent.agent.tooling.web_fetch_runtime import RawResponseParts
from agent_py_agent.tests import test_space_shared_credential_pool as space_fixture

_MARK = ContextVar("fixture_caller", default="unset")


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


def _saved_script(tmp_path, monkeypatch):
    space = space_fixture._space(tmp_path, "user")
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


def test_50_saved_scripts_each_use_their_own_credential_rpc(tmp_path, monkeypatch):
    space, seen = _saved_script(tmp_path, monkeypatch)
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
    assert counts["starts"] == counts["egress"], counts
