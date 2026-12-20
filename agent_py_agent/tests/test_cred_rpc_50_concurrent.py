"""同一账号的独立回合同步发起 scripts.run，经过子进程、SDK 和宿主凭据复核。"""
from __future__ import annotations

import json
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextvars import Context
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.concurrency.work_item_pool import TOOL_WAIT_POOL
from agent_py_agent.agent.contracts.local_channel import LOCAL_AGENT_USER_ID
from agent_py_agent.agent.conversation.host_actor import actor_from_scope
from agent_py_agent.agent.conversation.run_claim import (
    ConversationRunLaneRequest,
    claim_heartbeat_interval_seconds,
    conversation_run_lane,
)
from agent_py_agent.agent.tooling.web_fetch_runtime import RawResponseParts
from agent_py_agent.tests import test_space_shared_credential_pool as fixtures


def _lane(agent, params):
    ttl = agent.config.background_claim_ttl_seconds
    return conversation_run_lane(ConversationRunLaneRequest(
        agent.conversation_store, params.task_attributes["conversation_thread_id"], params.task_id,
        "thread_goal_continue", ttl, claim_heartbeat_interval_seconds(ttl_seconds=ttl), lambda: False,
    ))


def _turn(space, index):
    agent = space.agent
    store = agent.conversation_store
    task = f"gwreq-synthetic-{index}"
    channel, user = ("tui", LOCAL_AGENT_USER_ID) if space.kind == "main" else ("feishu", space.actor)
    scope = SimpleNamespace(channel=channel, channel_user_id=user, channel_conversation_id=f"oc_private_{index}")
    thread = store.threads.get_or_create({
        **vars(scope), "canonical_user_id": user, "owner_id": agent.home_paths.owner_id,
        "owner_home": str(agent.home_paths.owner_home_dir),
    })
    actor = actor_from_scope(agent, scope, thread.thread_id, task)
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": task, "goal": "合成只读报表", "status": "active"},
                     host_channel_actor=actor)
    return RunParams(request_id=task, task_id=task, run_id=task, host_channel_actor=actor,
                     task_attributes={"conversation_thread_id": thread.thread_id})


def _warm_workers(count):
    # 同时占用所有工位再归还，按线程对象核对真正处理请求的线程，排除首次扩容和线程号复用。
    ready = threading.Barrier(count)
    workers = []

    def record_worker():
        workers.append(threading.current_thread())
        ready.wait()

    handles = [TOOL_WAIT_POOL.submit(record_worker, context=Context()) for _ in range(count)]
    for handle in handles:
        handle.join()
    assert len(set(workers)) == count
    return set(workers)


@pytest.mark.parametrize("kind", ["main", "user"], ids=["local-main", "feishu-user"])
def test_concurrent_saved_scripts_reuse_rpc_workers(tmp_path, monkeypatch, kind):
    count = 50
    space = fixtures._space(tmp_path, kind)
    agent = space.agent
    keys, received, turns = {}, [], []

    def fetch(request, **_):
        port = urlsplit(request.url).port
        if request.headers.get("Authorization") != "Bearer " + keys[port]:
            raise AssertionError("请求与该目标绑定的凭据不匹配")
        received.append((port, threading.current_thread()))
        return RawResponseParts(200, {}, b"example", request.url)

    monkeypatch.setattr("agent_py_agent.agent.tooling.web_fetch_tools.fetch_raw_response", fetch)
    fixtures._release(space)
    with _lane(agent, agent._current_run_params):
        for index in range(count):
            port, alias = 10000 + index, f"reports-{index}"
            keys[port] = fixtures._secret(kind, "same-owner")
            fixtures._submit(space, f"https://203.0.113.10:{port}", secret=keys[port], alias=alias)
            code = ("from agent_py_agent.runtime_sdk import credential_request\n"
                    f"assert credential_request({alias!r}, 'GET', '/status')['body'] == b'example'\n"
                    "print('fixture-ok')\n")
            saved = fixtures._tool(space, "scripts", {
                "action": "save", "effects": "read_only", "script_id": f"sample_{index}",
                "description": "合成只读报表", "interpreter": "python3", "code": code,
            })
            assert saved.ok, saved.error_code
            turns.append(_turn(space, index))

    workers = _warm_workers(count)
    start = threading.Barrier(count)

    def run(index):
        params = turns[index]
        start.wait()
        with _lane(agent, params):
            agent._current_run_params = params
            try:
                result = fixtures._tool(space, "scripts", {
                    "action": "run", "script_id": f"sample_{index}",
                    "credentials": [f"reports-{index}"], "inputs": {"sample": index},
                })
            finally:
                del agent._current_run_params
        data = json.loads(result.output) if result.output.startswith("{") else {}
        if result.ok and data["stdout"].strip() == "fixture-ok":
            return "ok"
        return data.get("reported_error_code") or result.error_code

    with ThreadPoolExecutor(max_workers=count) as callers:
        outcomes = Counter(callers.map(run, range(count)))
    assert outcomes == {"ok": count}, outcomes
    assert Counter(port for port, _ in received) == Counter(keys.keys())
    assert {worker for _, worker in received} <= workers
