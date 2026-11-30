"""R8 回归：分离 status/notice/wait=0 读视图、wait=0 非阻塞收口与运行中子代理状态覆盖。"""
from __future__ import annotations

import builtins
import http.client
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import conversation_status_view, http_handlers
from agent_py_agent.agent.gateway_parts.control_service import (
    GatewayControlScope,
    build_gateway_status_snapshot,
)
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents.services.lifecycle_runner_attempts import prepare_runner_attempt
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent
from agent_py_agent.tests.test_gateway_delegated_scope_contract import _gateway, _post
from agent_py_agent.tests.test_takeover_p1_notice_wire import (
    append,
    begin,
    bind,
    eventually,
    finish,
)


def _start_gateway(tmp_path, *, workers=4, socket_timeout=5.0, queue_timeout=2.0):
    config = AgentConfig(
        model_backend="echo",
        my_agent_home=str(tmp_path / "home"),
        gateway_per_user_owner_scoping=False,
        gateway_http_control_lane_workers=2,
        gateway_http_max_request_workers=workers,
        gateway_http_max_outstanding_requests=max(workers, 64),
        gateway_http_socket_timeout_seconds=socket_timeout,
        gateway_http_queue_timeout_seconds=queue_timeout,
    )
    agent = SimpleAgent(config, tmp_path / "workspace")
    paths = gateway_paths_from_root(agent.home_paths.root / "gateway")
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent))
    server.start()
    client = object.__new__(GatewayChatClientAgent)
    client.config = config
    client.home_paths = agent.home_paths
    config.gateway_port = server.server.server_port
    return server, agent, client, paths


def test_notice_reads_share_the_ready_budget_and_do_not_reimport_the_read_path(tmp_path, monkeypatch):
    monkeypatch.setattr(conversation_status_view, "capacity_profile_status", lambda: {
        "derived": {"gateway_ready_workers": {"value": 4}},
    })
    server, agent, client, _paths = _start_gateway(tmp_path, workers=128)
    try:
        thread = bind(agent, "notice-pressure")
        append(agent, thread, "notice")
        long_view = conversation_status_view.notice_page_read_view(server)
        immediate = conversation_status_view.notice_page_read_view(server, immediate=True)
        assert long_view is not immediate
        assert long_view.max_workers == immediate.max_workers == 4
        imports = []
        read_modules = {http_handlers.__name__, conversation_status_view.__name__,
                        "agent_py_agent.agent.gateway_parts.idle_notice_page"}
        real_import = builtins.__import__

        def record_import(name, globals=None, locals=None, fromlist=(), level=0):
            if globals and globals.get("__name__") in read_modules:
                imports.append(name)
            return real_import(name, globals, locals, fromlist, level)

        def read(wait):
            return client.request_background_notices("notice-pressure", after=0, cursor_thread_id=thread, wait=wait)

        with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=16) as workers:
            patch.setattr(builtins, "__import__", record_import)
            results = list(workers.map(read, [0, 25] * 8))
        assert all(item["ok"] and item["thread_id"] == thread and len(item["notices"]) == 1 for item in results)
        assert imports == []
    finally:
        server.stop()


def test_wait0_notices_stay_fast_under_status_lock_and_wait25_reader_pressure(tmp_path, monkeypatch):
    server, agent, client, _paths = _start_gateway(tmp_path, workers=4)
    try:
        thread = bind(agent, "session-fast")
        append(agent, thread, "ready-notice")
        initial = client.request_background_notices("session-fast", after=0, cursor_thread_id=thread)
        assert initial["ok"] is True and len(initial["notices"]) == 1

        # 触发 wait=25 与 /status 各自视图并模拟各自读端/锁压力
        status_view = conversation_status_view._view(server)
        notice_threads = []
        long_poll_entered = threading.Event()
        long_poll_release = threading.Event()
        orig_read = http_handlers.read_gateway_client_notices

        def slow_for_wait25_only(*args, **kwargs):
            name = threading.current_thread().name
            notice_threads.append(name)
            if name.startswith("read-view-notice_page-") and not name.startswith("read-view-notice_page_immediate"):
                long_poll_entered.set()
                assert long_poll_release.wait(8)
            return orig_read(*args, **kwargs)

        monkeypatch.setattr(http_handlers, "read_gateway_client_notices", slow_for_wait25_only)
        with ExitStack() as stack:
            parked = [
                begin(
                    server,
                    stack,
                    "session-fast",
                    thread,
                    wait=25,
                    cursor=initial["cursor"],
                    stream=initial["event_stream_id"],
                )
                for _ in range(3)
            ]
            try:
                assert long_poll_entered.wait(3)
                # 即使同时锁死 conversation_status_read_view._lock，wait=0 也必须毫秒级返回并保留游标语义。
                with status_view._lock:
                    started = time.monotonic()
                    fast = client.request_background_notices(
                        "session-fast",
                        after=initial["cursor"],
                        event_after=initial["event_cursor"],
                        event_stream_id=initial["event_stream_id"],
                        cursor_thread_id=thread,
                        wait=0.0,
                    )
                    elapsed = time.monotonic() - started
                assert elapsed < 1.0, f"wait=0 took {elapsed:.3f}s under status lock & wait=25 pressure"
                assert fast["ok"] is True
                assert fast["thread_id"] == thread
                assert fast["cursor"] == initial["cursor"]
                assert fast["event_stream_id"] == initial["event_stream_id"]
            finally:
                long_poll_release.set()
            append(agent, thread, "wake-parked")
            for sock in parked:
                code, body = finish(sock)
                assert code == 200 and body["ok"] is True
        assert any(name.startswith("read-view-notice_page_immediate") for name in notice_threads)
    finally:
        server.stop()


def test_wait0_notices_do_not_subscribe_hub_and_bound_hung_source_before_client_timeout(tmp_path, monkeypatch):
    server, agent, client, _paths = _start_gateway(tmp_path, workers=4, socket_timeout=1.0, queue_timeout=0.5)
    try:
        thread = bind(agent, "session-hung")
        hub_claims = []
        orig_defer = server.server.defer_http_response

        def spy_defer(handler, body, *, owner_id, scope_key, watch, seconds, hub=None):
            hub_claims.append((seconds, hub is not None))
            return orig_defer(handler, body, owner_id=owner_id, scope_key=scope_key, watch=watch, seconds=seconds, hub=hub)

        monkeypatch.setattr(server.server, "defer_http_response", spy_defer)

        entered, release = threading.Event(), threading.Event()
        orig_read = http_handlers.read_gateway_client_notices

        def hung_read(*args, **kwargs):
            entered.set()
            release.wait(6)
            return orig_read(*args, **kwargs)

        monkeypatch.setattr(http_handlers, "read_gateway_client_notices", hung_read)
        started = time.monotonic()
        try:
            with closing(http.client.HTTPConnection(*server.server.server_address, timeout=1.5)) as conn:
                body = json.dumps({
                    "conversation_id": "session-hung",
                    "cursor_thread_id": thread,
                    "after": 0,
                    "wait": 0,
                })
                headers = {
                    "Content-Type": "application/json",
                    "X-Gateway-Token": server._local_client_credential,
                    "X-User-Id": "local-agent",
                    "X-Channel": "chat",
                }
                conn.request("POST", "/client/notices", body, headers)
                assert entered.wait(2)
                response = conn.getresponse()
                elapsed = time.monotonic() - started
                payload = json.loads(response.read())
        finally:
            release.set()

        assert hub_claims and hub_claims[0][1] is False and hub_claims[0][0] < 1.0
        assert response.status == 503
        assert payload["error_code"] == "GATEWAY_HTTP_RESUME_UNAVAILABLE"
        assert elapsed < 1.3, f"hung wait=0 took {elapsed:.3f}s instead of failing before client timeout"
    finally:
        server.stop()


def test_real_gateway_client_wait0_aligns_below_5s_client_timeout_even_with_30s_server_socket(tmp_path, monkeypatch):
    server, agent, client, _paths = _start_gateway(tmp_path, workers=4, socket_timeout=30.0, queue_timeout=2.0)
    try:
        thread = bind(agent, "session-client-deadline")
        client.config.gateway_http_socket_timeout_seconds = 5.0
        entered, release = threading.Event(), threading.Event()
        orig_read = http_handlers.read_gateway_client_notices

        def hung_read(*args, **kwargs):
            entered.set()
            release.wait(10)
            return orig_read(*args, **kwargs)

        monkeypatch.setattr(http_handlers, "read_gateway_client_notices", hung_read)
        started = time.monotonic()
        try:
            result = client.request_background_notices(
                "session-client-deadline",
                after=0,
                cursor_thread_id=thread,
                wait=0.0,
            )
            elapsed = time.monotonic() - started
        finally:
            release.set()

        assert entered.is_set()
        assert result["ok"] is False
        assert result["http_status"] == 503, result
        assert result["error_code"] == "GATEWAY_HTTP_RESUME_UNAVAILABLE", result
        assert result["failure_kind"] == "transport_transient", result
        assert elapsed < 4.5, f"real Gateway client wait=0 took {elapsed:.3f}s and risked 5s socket timeout"
    finally:
        server.stop()


def test_wait0_notices_respects_runtime_socket_and_queue_timeout_config_and_fails_fast_when_expired(tmp_path, monkeypatch):
    server, agent, client, _paths = _start_gateway(tmp_path, workers=4, socket_timeout=10.0, queue_timeout=5.0)
    try:
        thread = bind(agent, "session-runtime-cfg")
        observed_defers = []
        orig_defer = server.server.defer_http_response

        def spy_defer(handler, body, *, owner_id, scope_key, watch, seconds, hub=None):
            observed_defers.append((seconds, body.get("client_timeout_seconds")))
            return orig_defer(handler, body, owner_id=owner_id, scope_key=scope_key, watch=watch, seconds=seconds, hub=hub)

        monkeypatch.setattr(server.server, "defer_http_response", spy_defer)

        # 1. 运行时调低 gateway_http_queue_timeout_seconds 与客户端 gateway_http_socket_timeout_seconds，无需重启即生效
        agent.config.gateway_http_socket_timeout_seconds = 10.0
        agent.config.gateway_http_queue_timeout_seconds = 0.45
        client.config.gateway_http_socket_timeout_seconds = 1.8

        entered, release = threading.Event(), threading.Event()
        orig_read = http_handlers.read_gateway_client_notices

        def hung_read(*args, **kwargs):
            entered.set()
            release.wait(6)
            return orig_read(*args, **kwargs)

        monkeypatch.setattr(http_handlers, "read_gateway_client_notices", hung_read)
        started = time.monotonic()
        try:
            result = client.request_background_notices(
                "session-runtime-cfg",
                after=0,
                cursor_thread_id=thread,
                wait=0.0,
            )
            elapsed = time.monotonic() - started
        finally:
            release.set()

        assert entered.is_set()
        assert result["http_status"] == 503 and result["error_code"] == "GATEWAY_HTTP_RESUME_UNAVAILABLE"
        assert observed_defers and observed_defers[0][1] == 1.8
        assert 0.0 < observed_defers[0][0] <= 0.45 + 1e-4
        assert elapsed < 1.5

        # 2. 若排队耗时已耗尽预算，直接快速返回结构化 503 而不进入 defer
        from types import SimpleNamespace

        observed_defers.clear()
        agent.config.gateway_http_queue_timeout_seconds = 0.25
        with monkeypatch.context() as patch:
            patch.setattr(http_handlers, "http_enqueued_at", SimpleNamespace(get=lambda: time.monotonic() - 1.0))
            fast_fail = client.request_background_notices(
                "session-runtime-cfg",
                after=0,
                cursor_thread_id=thread,
                wait=0.0,
            )
        assert fast_fail["ok"] is False
        assert fast_fail["http_status"] == 503
        assert fast_fail["error_code"] == "GATEWAY_HTTP_RESUME_UNAVAILABLE"
        assert fast_fail["effect"] == "not_started"
        assert not observed_defers
    finally:
        server.stop()


@pytest.mark.parametrize(
    ("socket_timeout", "queue_timeout", "client_timeout", "omit_client_timeout"),
    [
        (5.0, 2.0, 5.0, False),
        (5.0, 5.0, 5.0, False),
        (5.0, 8.0, 5.0, False),
        (10.0, 8.0, 2.5, False),
        (5.0, 8.0, 5.0, True),
    ],
    ids=[
        "default_5_2_5",
        "equal_5_5_5",
        "queue_gt_socket_5_8_5",
        "client_tighter_10_8_2p5",
        "legacy_omit_client_timeout_5_8_5",
    ],
)
def test_wait0_notices_reserves_writeback_margin_below_socket_timeout_across_queue_configs(
    tmp_path,
    monkeypatch,
    socket_timeout,
    queue_timeout,
    client_timeout,
    omit_client_timeout,
):
    server, agent, client, _paths = _start_gateway(
        tmp_path, workers=4, socket_timeout=socket_timeout, queue_timeout=queue_timeout,
    )
    try:
        thread = bind(agent, "session-s1-margin")
        client.config.gateway_http_socket_timeout_seconds = client_timeout
        entered, release = threading.Event(), threading.Event()
        orig_read = http_handlers.read_gateway_client_notices

        def hung_read(*args, **kwargs):
            entered.set()
            release.wait(12)
            return orig_read(*args, **kwargs)

        monkeypatch.setattr(http_handlers, "read_gateway_client_notices", hung_read)
        started = time.monotonic()
        try:
            if omit_client_timeout:
                with closing(http.client.HTTPConnection(*server.server.server_address, timeout=client_timeout)) as conn:
                    body = json.dumps({
                        "conversation_id": "session-s1-margin",
                        "cursor_thread_id": thread,
                        "after": 0,
                    })
                    headers = {
                        "Content-Type": "application/json",
                        "X-Gateway-Token": server._local_client_credential,
                        "X-User-Id": "local-agent",
                        "X-Channel": "chat",
                    }
                    conn.request("POST", "/client/notices", body, headers)
                    assert entered.wait(2)
                    response = conn.getresponse()
                    elapsed = time.monotonic() - started
                    status = response.status
                    payload = json.loads(response.read())
            else:
                result = client.request_background_notices(
                    "session-s1-margin",
                    after=0,
                    cursor_thread_id=thread,
                    wait=0.0,
                )
                elapsed = time.monotonic() - started
                status = result["http_status"]
                payload = result
        finally:
            release.set()

        assert entered.is_set()
        assert status == 503, payload
        assert payload["error_code"] == "GATEWAY_HTTP_RESUME_UNAVAILABLE", payload
        assert elapsed < client_timeout, (
            f"wait=0 hung past client timeout ({elapsed:.3f}s >= {client_timeout:.3f}s)"
        )
    finally:
        server.stop()


def test_status_snapshot_converges_without_pending_while_notice_reads_are_blocked(tmp_path, monkeypatch):
    with _gateway(tmp_path, monkeypatch) as (server, agent, paths):
        thread = bind(agent, "notice-busy")
        blocked, release = threading.Event(), threading.Event()
        orig_read = http_handlers.read_gateway_client_notices

        def stall_notices(*args, **kwargs):
            blocked.set()
            assert release.wait(8)
            return orig_read(*args, **kwargs)

        monkeypatch.setattr(http_handlers, "read_gateway_client_notices", stall_notices)
        with ExitStack() as stack:
            parked = [begin(server, stack, "notice-busy", thread, wait=0) for _ in range(4)]
            try:
                assert blocked.wait(3)
                # 1. 冷读 /status 不应受阻塞中的 /client/notices 拖累而退化为 SNAPSHOT_PENDING
                code, cold = _post(
                    server,
                    agent,
                    "/control",
                    {"command": "/status", "conversation_id": "status-cold"},
                    user="alice",
                    channel="chat",
                    conversation="status-cold",
                )
                assert code == 200 and cold["ok"] is True, cold
                assert cold["task_status"]["state"] == "idle"

                # 2. 已确认入队（WRITE_PENDING 水位）的会话在 notice 阻塞下也应在 1s 内收敛
                code, accepted = _post(
                    server,
                    agent,
                    "/ask",
                    {"conversation_id": "status-cold", "goal": "验证 status 不被 notice 饿死", "metadata": {"message_id": "m-r8-1"}},
                    user="alice",
                    channel="chat",
                    conversation="status-cold",
                )
                assert code == 202, accepted
                code, after_ask = _post(
                    server,
                    agent,
                    "/control",
                    {"command": "/status", "conversation_id": "status-cold"},
                    user="alice",
                    channel="chat",
                    conversation="status-cold",
                )
                assert code == 200 and after_ask["ok"] is True, after_ask
                assert after_ask["task_status"]["state"] == "queued"
            finally:
                release.set()
            for sock in parked:
                code, body = finish(sock)
                assert code == 200 and body["ok"] is True


def test_status_snapshot_reports_running_for_live_subagents_and_fails_closed_when_unsettled(tmp_path):
    agent = SimpleAgent(AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False), tmp_path)
    paths = gateway_paths_from_root(tmp_path / "gateway")
    for folder in (paths.inbox, paths.processing, paths.terminal):
        folder.mkdir(parents=True, exist_ok=True)
    scope = GatewayControlScope("alice", "chat", "w01-session")
    store = agent.conversation_store
    thread = store.threads.get_or_create({
        "canonical_user_id": "alice",
        "channel": "chat",
        "channel_user_id": "alice",
        "channel_conversation_id": "w01-session",
        "owner_id": agent.home_paths.owner_id,
        "owner_home": str(agent.home_paths.owner_home_dir),
    })
    root_id = "gwreq-msg-299e46f558e5b2f5055c1f147c4bddd1"
    task_running = agent.subagents.create_run(
        goal="真实运行中子代理A",
        attributes={"conversation_thread_id": thread.thread_id},
    )
    prepare_runner_attempt(agent.subagents, task_running.id)
    task_planning = agent.subagents.create_run(
        goal="真实规划中子代理B",
        attributes={"conversation_thread_id": thread.thread_id},
    )
    sub_running = task_running.id
    sub_planning = task_planning.id

    sub_ws = Path(runtime_paths_for_agent(agent.config, agent.home_paths.owner_home_dir, agent.home_paths)["subagent_workspace"])
    locator_a = json.loads((sub_ws / sub_running / "task.json").read_text(encoding="utf-8"))
    locator_b = json.loads((sub_ws / sub_planning / "task.json").read_text(encoding="utf-8"))
    assert locator_a["schema_version"] == "subagent-state-locator.v1"
    assert locator_a["run_id"] == sub_running and locator_a["status_mirror"] == "RUNNING"
    assert "canonical_state_ref" in locator_a and "attributes" not in locator_a
    assert locator_b["schema_version"] == "subagent-state-locator.v1"
    assert locator_b["run_id"] == sub_planning and locator_b["status_mirror"] == "PLANNING"

    store.tasks.bind({
        "thread_id": thread.thread_id,
        "task_id": root_id,
        "goal": "分析并发任务",
        "status": "active",
    })
    store.tasks.bind({
        "thread_id": thread.thread_id,
        "task_id": sub_running,
        "goal": "子代理A",
        "status": "active",
    })
    store.tasks.bind({
        "thread_id": thread.thread_id,
        "task_id": sub_planning,
        "goal": "子代理B",
        "status": "active",
    })
    # 模拟 R7 w01：前台请求已结束、claim 为已过期的 subagent_capability_redirected，但子代理仍在运行
    write_json_file_atomic(
        store.storage.background_claim_path(thread.thread_id),
        {
            "schema_version": "background_run_claim.v1",
            "claim_id": "claim-expired",
            "thread_id": thread.thread_id,
            "task_id": root_id,
            "reason": "subagent_capability_redirected",
            "status": "running",
            "expires_at": time.time() - 120.0,
        },
    )
    for lock in sub_ws.rglob("*.lock"):
        lock.unlink()

    result, coverage = build_gateway_status_snapshot(
        paths, scope, agent.config, agent.home_paths.root, OwnerIdentity.local_main(),
    )
    assert result["ok"] is True, result
    assert coverage == "partial"
    assert result["task_status"]["state"] == "running"
    assert result["task_status"]["subagent_running"] == 2
    assert not list(sub_ws.rglob("*.lock")), "只读状态快照不得生成 .lock 旁车"

    # 1. 错误 owner 的规范记录不可冒充当前会话的运行中子代理，必须诚实返回 COVERAGE_UNKNOWN
    canon_a_payload = json.loads(Path(locator_a["canonical_state_ref"]).read_text(encoding="utf-8"))
    assert canon_a_payload["owner"] == agent.home_paths.owner_id
    loaded_running = agent.subagents.load(sub_running)
    loaded_running.status = "DONE"
    agent.subagents.persistence.save(loaded_running)
    canon_b_path = Path(locator_b["canonical_state_ref"])
    canon_b_payload = json.loads(canon_b_path.read_text(encoding="utf-8"))
    wrong_owner_payload = {**canon_b_payload, "owner": "wrong-owner"}
    write_json_file_atomic(canon_b_path, wrong_owner_payload)
    wrong_owner, wrong_cov = build_gateway_status_snapshot(
        paths, scope, agent.config, agent.home_paths.root, OwnerIdentity.local_main(),
    )
    assert wrong_owner["ok"] is False and wrong_cov == "unknown"
    assert wrong_owner["error_code"] == "CONVERSATION_STATUS_COVERAGE_UNKNOWN"
    assert wrong_owner["coverage_gaps"] == ["STATUS_TASK_LINKS_UNSETTLED"]

    # 2. 即使 task.json locator 的 status_mirror 仍写 RUNNING，canonical_state.json 损坏时也必须 fail closed
    write_json_file_atomic(sub_ws / sub_planning / "task.json", {**locator_b, "status_mirror": "RUNNING"})
    canon_b_path.write_text("{corrupt", encoding="utf-8")
    corrupt, corrupt_cov = build_gateway_status_snapshot(
        paths, scope, agent.config, agent.home_paths.root, OwnerIdentity.local_main(),
    )
    assert corrupt["ok"] is False and corrupt_cov == "unknown"
    assert corrupt["error_code"] == "CONVERSATION_STATUS_COVERAGE_UNKNOWN"
    assert corrupt["coverage_gaps"] == ["STATUS_TASK_LINKS_UNSETTLED"]

    # 3. 若子代理已全部结束(DONE)而根链接仍 active 且无在跑 claim，不得伪造 idle，必须诚实返回 COVERAGE_UNKNOWN
    write_json_file_atomic(canon_b_path, {**canon_b_payload, "status": "DONE"})
    unknown, unknown_cov = build_gateway_status_snapshot(
        paths, scope, agent.config, agent.home_paths.root, OwnerIdentity.local_main(),
    )
    assert unknown["ok"] is False and unknown_cov == "unknown"
    assert unknown["error_code"] == "CONVERSATION_STATUS_COVERAGE_UNKNOWN"
    assert unknown["coverage_gaps"] == ["STATUS_TASK_LINKS_UNSETTLED"]

    # 4. 所有索引链接全部收口为非可复活终态后，状态收敛回 idle
    for task_id in (root_id, sub_running, sub_planning):
        store.tasks.update_status({"task_id": task_id, "status": "completed"})
    idle, idle_cov = build_gateway_status_snapshot(
        paths, scope, agent.config, agent.home_paths.root, OwnerIdentity.local_main(),
    )
    assert idle["ok"] is True and idle_cov == "partial"
    assert idle["task_status"]["state"] == "idle"


def test_status_snapshot_supports_external_subagent_workspace_volume_and_rejects_outside_paths(tmp_path):
    external_volume = tmp_path / "external-subagents-volume"
    outside_volume = tmp_path / "untrusted-outside-volume"
    outside_volume.mkdir(parents=True, exist_ok=True)
    config = AgentConfig(
        model_backend="echo",
        my_agent_home=str(tmp_path / "home"),
        subagent_workspace=str(external_volume),
        gateway_per_user_owner_scoping=False,
    )
    agent = SimpleAgent(config, tmp_path / "workspace")
    paths = gateway_paths_from_root(tmp_path / "gateway")
    for folder in (paths.inbox, paths.processing, paths.terminal):
        folder.mkdir(parents=True, exist_ok=True)
    scope = GatewayControlScope("alice", "chat", "ext-vol-session")
    store = agent.conversation_store
    thread = store.threads.get_or_create({
        "canonical_user_id": "alice",
        "channel": "chat",
        "channel_user_id": "alice",
        "channel_conversation_id": "ext-vol-session",
        "owner_id": agent.home_paths.owner_id,
        "owner_home": str(agent.home_paths.owner_home_dir),
    })
    root_id = "gwreq-msg-11112222333344445555666677778888"
    sub_task = agent.subagents.create_run(
        goal="外部卷运行中子代理",
        attributes={"conversation_thread_id": thread.thread_id},
    )
    prepare_runner_attempt(agent.subagents, sub_task.id)
    assert Path(sub_task.task_dir).resolve().is_relative_to(external_volume.resolve())
    assert not Path(sub_task.task_dir).resolve().is_relative_to(agent.home_paths.owner_home_dir.resolve())

    store.tasks.bind({"thread_id": thread.thread_id, "task_id": root_id, "goal": "主任务", "status": "active"})
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": sub_task.id, "goal": "外部卷子代理", "status": "active"})

    result, coverage = build_gateway_status_snapshot(
        paths, scope, agent.config, agent.home_paths.root, OwnerIdentity.local_main(),
    )
    assert result["ok"] is True and coverage == "partial", result
    assert result["task_status"]["state"] == "running"
    assert result["task_status"]["subagent_running"] == 1

    # 将 locator 指向配置可信卷与 owner_home 之外的目录时，必须拒绝并诚实返回 COVERAGE_UNKNOWN
    locator_path = external_volume / sub_task.id / "task.json"
    locator = json.loads(locator_path.read_text(encoding="utf-8"))
    evil_run_ws = outside_volume / sub_task.id / "work" / "agents" / sub_task.id
    write_json_file_atomic(
        evil_run_ws / "canonical_state.json",
        {
            "id": sub_task.id,
            "owner": agent.home_paths.owner_id,
            "status": "RUNNING",
            "goal": "escape",
            "attributes": {"conversation_thread_id": thread.thread_id},
        },
    )
    write_json_file_atomic(
        locator_path,
        {
            **locator,
            "task_workspace_dir": str(outside_volume / sub_task.id),
            "agent_run_workspace_dir": str(evil_run_ws),
            "canonical_state_ref": str(evil_run_ws / "canonical_state.json"),
        },
    )
    escaped, escaped_cov = build_gateway_status_snapshot(
        paths, scope, agent.config, agent.home_paths.root, OwnerIdentity.local_main(),
    )
    assert escaped["ok"] is False and escaped_cov == "unknown"
    assert escaped["error_code"] == "CONVERSATION_STATUS_COVERAGE_UNKNOWN"
    assert escaped["coverage_gaps"] == ["STATUS_TASK_LINKS_UNSETTLED"]
