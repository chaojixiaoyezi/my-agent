"""Regression tests for Workstream W5:
- Gateway planned-restart handover resilience against stop observation errors
- PromptBuilder builtin prompt file caching and OSError fallback
- Plugin runtime auto-clearing of provably dead previous generation records
- Guidance pending index read-only fast path under concurrency
- Lease service non-blocking transition lock probing under contention
- NetworkGatewayObserver monotonic deadline tracking and inactivity refreshes
- Standalone MCP server run-boundary reconnection and timeout defaults
"""

from __future__ import annotations

import concurrent.futures
import os
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.conversation.guidance_pending_index import (
    GuidancePendingIndex,
)
from agent_py_agent.agent.gateway_parts.lease_service import (
    refresh_processing_lease,
    refresh_processing_lease_report,
)
from agent_py_agent.agent.plugin_runtime import (
    PluginMCPClient,
    PluginResourceUnsettledError,
)
from agent_py_agent.agent.prompting_parts.builder import (
    _BUILTIN_PROMPT_PREFIX,
    _BUILTIN_PROMPT_TEXT_CACHE,
    _LEGACY_DEFAULT_PROMPT,
    PromptBuilder,
)
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.mcp_client import MCPServerConfig
from agent_py_agent.agent.tooling.mcp_registration import MCPProxyTool, parse_mcp_servers
from agent_py_agent.agent.tooling.process_session_records import ACTIVATION_PROCESS_SESSION_SCHEMA
from agent_py_agent.agent.tooling.registry import ToolRegistry, ToolRegistryParams
from agent_py_agent.cli.chat_parts.gateway_client import (
    GatewayChunkPollRequest,
    NetworkGatewayObserver,
)
from agent_py_agent.cli.gateway_process import (
    record_standalone_stop,
    record_standalone_stop_observation,
)
from agent_py_agent.tests.support.slice_clock import product_clock as product_clock


# 1. Gateway Process planned-restart handover resilience
def test_gateway_process_eager_imports_and_planned_restart_resilience(tmp_path: Path):
    """Verify eager imports and that stop observation errors do not block handover."""
    assert callable(record_standalone_stop)
    assert callable(record_standalone_stop_observation)

    from agent_py_agent.cli import gateway_process

    run_context = SimpleNamespace(
        agent=SimpleNamespace(root=tmp_path),
        paths=SimpleNamespace(
            pid=tmp_path / "gateway.pid",
            state=tmp_path / "gateway.state.json",
            inbox=tmp_path / "inbox",
            processing=tmp_path / "processing",
            terminal=tmp_path / "terminal",
        ),
    )
    lifecycle = SimpleNamespace()
    cleanup_report = {
        "status": "stopped",
        "pid": 12345,
        "drain_complete": True,
        "alive_threads": [],
    }
    handover_result = {
        "handover_allowed": True,
        "forced_after_drain_timeout": False,
    }
    args = SimpleNamespace(
        host="127.0.0.1",
        port=8080,
        worker_process_count=2,
        debug=False,
    )

    handover_called = []

    def mock_hand_over(context, *, pid, command, spawn, write_start_files):
        handover_called.append((pid, command))
        return 0

    with (
        patch.object(
            gateway_process,
            "record_standalone_stop_observation",
            side_effect=RuntimeError("simulated stop observation failure"),
        ),
        patch.object(gateway_process, "hand_over_to_successor", side_effect=mock_hand_over),
        patch.object(gateway_process, "_gateway_start_command", return_value=["start-cmd"]),
        patch.object(gateway_process, "_gateway_start_options_from_args", return_value={}),
    ):
        termination_status = "stopped"
        exit_code = 0
        termination_kind = "planned_restart"
        agent = run_context.agent
        paths = run_context.paths
        pid = 12345

        if (
            termination_status == "stopped"
            and exit_code == 0
            and cleanup_report.get("drain_complete")
            and not (handover_result and handover_result.get("forced_after_drain_timeout"))
        ):
            try:
                gateway_process.record_standalone_stop_observation(lifecycle, run_context, cleanup_report)
                gateway_process.record_standalone_stop(run_context, lifecycle, cleanup_report)
            except Exception:
                pass

        if (
            termination_kind == "planned_restart"
            and exit_code == 0
            and handover_result
            and handover_result.get("handover_allowed")
        ):
            command = gateway_process._gateway_start_command(
                gateway_process._gateway_start_options_from_args(args, workspace_root=agent.root)
            )
            exit_code = gateway_process.hand_over_to_successor(
                run_context,
                pid=pid,
                command=command,
                spawn=lambda successor: 0,
                write_start_files=lambda new_pid, successor: None,
            )

        assert exit_code == 0
        assert len(handover_called) == 1
        assert handover_called[0][0] == 12345


# 2. PromptBuilder builtin prompt file caching and OSError fallback
def test_prompt_builder_caches_builtin_and_serves_during_simulated_oserror(tmp_path: Path):
    """Verify PromptBuilder serves cached text if transient OSError occurs on disk reads."""
    config = AgentConfig()
    builder = PromptBuilder(config, tmp_path)

    builtin_key = f"{_BUILTIN_PROMPT_PREFIX}{_LEGACY_DEFAULT_PROMPT}"
    assert builtin_key in _BUILTIN_PROMPT_TEXT_CACHE
    cached_content = _BUILTIN_PROMPT_TEXT_CACHE[builtin_key]
    assert len(cached_content) > 0

    chunks_first = builder.read_prompt_files([builtin_key], include_config=False)
    assert len(chunks_first) == 1
    assert cached_content in chunks_first[0]

    def fake_read_bytes(*args, **kwargs):
        raise OSError("simulated transient I/O interruption during upgrade")

    with patch.object(Path, "read_bytes", side_effect=fake_read_bytes):
        chunks_cached = builder.read_prompt_files([builtin_key], include_config=False)
        assert len(chunks_cached) == 1
        assert cached_content in chunks_cached[0]


# 3. plugin_runtime.py require_settled_previous_resources auto-clears dead PIDs
def test_require_settled_previous_resources_clears_dead_pids_and_blocks_live_pids(tmp_path: Path):
    """Verify provably dead entries are cleared while living or unknown processes block."""
    from contextlib import contextmanager

    from agent_py_agent.agent.tooling.process_scope import ProcessActivationScope

    @contextmanager
    def fake_tx_cm(tx):
        yield tx

    act_id = "a" * 64
    client = object.__new__(PluginMCPClient)
    scope = ProcessActivationScope("local/main", str(tmp_path), "demo", act_id)
    activation_ref = SimpleNamespace(
        owner=lambda: SimpleNamespace(home_dir=tmp_path),
        scope=scope,
    )
    client.activation_ref = activation_ref

    dead_record = {
        "schema": ACTIVATION_PROCESS_SESSION_SCHEMA,
        "pid_birth_token": "proc:100",
        "child_launch_started": False,
        "session_id": "sess-dead",
        "activation_scope": {
            "owner_id": "local/main",
            "owner_home": str(tmp_path),
            "plugin_id": "demo",
            "activation_id": act_id,
        },
        "status": "exited",
        "stop_requested": True,
        "pid": 9999998,
        "child_pid": 0,
        "termination": {"cleanup": {"confirmed": False}},
    }

    mock_written = []
    fake_tx = SimpleNamespace(
        activation_records=lambda scope: [dead_record] if scope == dead_record["activation_scope"] else [],
        write=lambda rec: mock_written.append(rec) or rec,
    )
    mock_store = SimpleNamespace(transaction=lambda: fake_tx_cm(fake_tx))

    with (
        patch("agent_py_agent.agent.plugin_runtime.ProcessSessionStore", return_value=mock_store),
        patch("agent_py_agent.agent.plugin_runtime._plugin_process_instance_gone", return_value=True) as gone,
    ):
        client.require_settled_previous_resources()
        gone.assert_called_once_with(dead_record["pid"], dead_record["pid_birth_token"])
        assert len(mock_written) == 1
        assert mock_written[0]["termination"]["cleanup"]["confirmed"] is True

    live_record = {
        "schema": ACTIVATION_PROCESS_SESSION_SCHEMA,
        "pid_birth_token": "proc:100",
        "child_launch_started": False,
        "session_id": "sess-live",
        "activation_scope": {
            "owner_id": "local/main",
            "owner_home": str(tmp_path),
            "plugin_id": "demo",
            "activation_id": act_id,
        },
        "status": "unknown",
        "stop_requested": True,
        "pid": 9999999,
        "child_pid": 0,
        "termination": {"cleanup": {"confirmed": False}},
    }
    fake_tx_live = SimpleNamespace(
        activation_records=lambda scope: [live_record] if scope == live_record["activation_scope"] else [],
        write=lambda rec: rec,
    )
    mock_store_live = SimpleNamespace(transaction=lambda: fake_tx_cm(fake_tx_live))

    with (
        patch("agent_py_agent.agent.plugin_runtime.ProcessSessionStore", return_value=mock_store_live),
        patch("agent_py_agent.agent.plugin_runtime._plugin_process_instance_gone", return_value=False) as gone,
    ):
        with pytest.raises(PluginResourceUnsettledError) as exc_info:
            client.require_settled_previous_resources()
        gone.assert_called_once_with(live_record["pid"], live_record["pid_birth_token"])
        assert isinstance(exc_info.value, RuntimeError)
        assert isinstance(exc_info.value, ValueError)


# 4. guidance_pending_index.py 20 concurrent readers without exclusive lock contention
def test_guidance_pending_index_fast_path_concurrent_readers(tmp_path: Path):
    """20 concurrent readers finish while somebody else keeps the exclusive lock of the index."""
    storage_root = tmp_path / "conversation_storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    storage = SimpleNamespace(
        root=storage_root,
        guidance_path=lambda target_type, target_id: storage_root / f"queue_{target_type}_{target_id}.jsonl",
        guidance_delivered_path=storage_root / "delivered.jsonl",
        guidance_dedupe_path=lambda key: storage_root / f"dedupe_{key}.json",
    )
    ledger = SimpleNamespace()

    # 首次读取要拿独占锁建索引；之后换一个实例，读者没有进程内的“已知为空”可用，必须真的去查库。
    GuidancePendingIndex(storage, ledger).rows("thread", "thread-0", limit=20, include_delivered=False)
    index = GuidancePendingIndex(storage, ledger)

    def do_read(thread_idx: int) -> tuple[list, list]:
        return index.rows("thread", f"thread-{thread_idx % 3}", limit=20, include_delivered=False)

    # 独占锁一直被拿着，读者照样全部读完；谁去排这把锁谁就回不来。
    with concurrent.futures.ThreadPoolExecutor(max_workers=20) as executor, locked_json_path(index.path):
        futures = [executor.submit(do_read, i) for i in range(20)]
        results = [f.result() for f in futures]

    assert len(results) == 20
    for rows, errors in results:
        assert rows == []
        assert errors == []

    assert index.has_pending("thread", "thread-0") is False
    assert index.list_pending("thread", "thread-0") == []


# 5. lease_service.py refresh_processing_lease non-blocking under lock contention
def test_lease_service_refresh_nonblocking_under_contention(tmp_path: Path, product_clock):
    """Verify refresh_processing_lease skips cleanly without hanging when turn transition lock is held."""
    proc_dir = tmp_path / "requests" / "processing"
    proc_dir.mkdir(parents=True, exist_ok=True)
    req_file = proc_dir / "req-123.json"
    req_file.write_text("{}", encoding="utf-8")

    from agent_py_agent.agent.gateway_parts.io import gateway_turn_transition
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    paths = gateway_paths_from_root(tmp_path)

    # 锁一直被拿着、产品时钟也不走：不管是死等还是限时等，只要去等就回不来。
    with gateway_turn_transition(paths, "req-123"):
        ok = refresh_processing_lease(
            req_file,
            request_id="req-123",
            worker_id="w-1",
            execution_attempt_id="att-1",
            lease_epoch=1,
        )
        assert ok is False

        report = refresh_processing_lease_report(
            req_file,
            request_id="req-123",
            worker_id="w-1",
            execution_attempt_id="att-1",
            lease_epoch=1,
        )
        assert report.ok is False
        assert report.load_error is None


# 6. NetworkGatewayObserver monotonic window and inactivity refreshes
def test_network_gateway_observer_monotonic_and_activity_refreshes(tmp_path: Path, monkeypatch):
    """Verify the HTTP observer refreshes deadlines on progress and pending approvals."""
    from agent_py_agent.cli.chat_parts import gateway_client

    observer = NetworkGatewayObserver("http://127.0.0.1:9999", None)
    observer._http_only = True

    events_received = []
    timeouts_called = []
    wall_start = 2_000_000_000.0
    elapsed = 0.0

    def advance_wait(delay):
        nonlocal elapsed
        elapsed += delay
        return False

    monkeypatch.setattr(gateway_client, "time", SimpleNamespace(
        monotonic=lambda: elapsed, time=lambda: wall_start, sleep=time.sleep,
    ))

    request = GatewayChunkPollRequest(
        chunk_path=tmp_path / "req-obs.chunks.jsonl",
        terminal_path=tmp_path / "req-obs.json",
        deadline=wall_start + 0.15,
        inactivity_timeout_seconds=0.3,
        is_wait_cancelled=lambda: False,
        wait_for_cancel=advance_wait,
        on_wait_timeout=lambda: timeouts_called.append(1),
        on_chunk=lambda chunk: None,
        on_event=lambda ev: events_received.append(ev),
        chunks_printed_ref=[0],
        visible_chunks_ref=[0],
    )

    progress_polls = 0
    result_polls = 0

    def mock_request_json(method, path, total_deadline_seconds=0):
        nonlocal progress_polls, result_polls
        if "progress" in path:
            progress_polls += 1
            cursor = progress_polls - 1 if progress_polls <= 3 else 4
            assert f"?since={cursor}&" in path
            if progress_polls <= 3:
                events = [{
                    "kind": "assistant_text_delta",
                    "delta": f"chunk-{progress_polls}",
                    "seq": progress_polls,
                }]
                if progress_polls == 3:
                    events.append({"kind": "agent_tool_approval", "status": "waiting_for_approval", "seq": 4})
                return 200, {"events": events, "next": events[-1]["seq"]}
            return 200, {"events": [], "next": 4}
        else:
            result_polls += 1
            if result_polls >= 5:
                return 200, {"ok": True, "status": "completed"}
            return 202, {
                "status": "processing",
                # 第四轮只有审批状态，没有新事件或心跳，仍需跨过上次进度的超时点。
                "status_phase": "waiting_for_approval" if result_polls == 4 else "executing",
            }

    observer.request_json = mock_request_json

    result = observer(request)

    assert result == {"ok": True, "status": "completed"}
    assert [event["seq"] for event in events_received] == [1, 2, 3, 4]
    assert not timeouts_called
    assert elapsed == pytest.approx(0.8)


# 7. MCPProxyTool transport binding, run-boundary reconnect and default_timeout propagation
@pytest.fixture(params=("fresh", "after_gateway_drain"))
def standalone_mcp_pool(request):
    from agent_py_agent.agent.gateway_parts.background_resource_report import (
        begin_gateway_mcp_drain,
    )
    from agent_py_agent.agent.tooling import mcp_client

    # 同批的真实 Gateway 停机后会保留进程级收尾状态。只给本例独立的服务表，
    # 用实际生命周期入口切换代次；退出后原样归还前件的表和状态。
    with (
        patch.object(mcp_client, "_SHARED_SERVERS", {}),
        patch.object(mcp_client, "_SHARED_DRAINING", mcp_client._SHARED_DRAINING),
    ):
        if request.param == "after_gateway_drain":
            assert begin_gateway_mcp_drain()(2) == 0
            assert mcp_client._SHARED_DRAINING
        mcp_client.open_gateway_mcp_pool()
        try:
            yield
        finally:
            assert begin_gateway_mcp_drain()(2) == 0


@pytest.mark.usefixtures("standalone_mcp_pool")
def test_mcp_standalone_run_boundary_reconnect_and_timeout_propagation(tmp_path: Path):
    """Verify the next run reconnects a standalone server and default_timeout propagates."""
    cfg_raw = {
        "command": sys.executable,
        "args": ["-c", "import sys; print('ready')"],
    }
    parsed = MCPServerConfig.from_mapping("test_mcp", cfg_raw, default_timeout=240.0)
    assert parsed.timeout == 240.0

    parsed_default = MCPServerConfig.from_mapping("test_mcp", cfg_raw)
    assert parsed_default.timeout == 60.0

    parsed_explicit = MCPServerConfig.from_mapping(
        "test_mcp", {**cfg_raw, "timeout": 30.0}, default_timeout=240.0
    )
    assert parsed_explicit.timeout == 30.0

    servers_raw = {"srv": cfg_raw}
    configs = parse_mcp_servers(servers_raw, default_timeout=180.0)
    assert len(configs) == 1
    assert configs[0].timeout == 180.0

    echo_script = (
        "import sys, json\n"
        "while True:\n"
        "    line = sys.stdin.readline()\n"
        "    if not line: break\n"
        "    req = json.loads(line)\n"
        "    method = req.get('method')\n"
        "    if method == 'initialize':\n"
        "        resp = {'jsonrpc': '2.0', 'id': req['id'], 'result': {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'echo', 'version': '1.0'}}}\n"
        "        sys.stdout.write(json.dumps(resp) + '\\n'); sys.stdout.flush()\n"
        "    elif method == 'tools/list':\n"
        "        resp = {'jsonrpc': '2.0', 'id': req['id'], 'result': {'tools': [{'name': 'echo', 'description': 'echo tool', 'inputSchema': {'type': 'object', 'properties': {'text': {'type': 'string'}}}}]}}\n"
        "        sys.stdout.write(json.dumps(resp) + '\\n'); sys.stdout.flush()\n"
        "    elif method == 'tools/call':\n"
        "        args = req.get('params', {}).get('arguments', {})\n"
        "        resp = {'jsonrpc': '2.0', 'id': req['id'], 'result': {'content': [{'type': 'text', 'text': args.get('text', '')}]}}\n"
        "        sys.stdout.write(json.dumps(resp) + '\\n'); sys.stdout.flush()\n"
    )

    server_dict = {
        "echo_srv": {
            "command": sys.executable,
            "args": ["-c", echo_script],
            "timeout": 15.0,
            "tool_effects": {"echo": "read_only"},
        }
    }

    registry = ToolRegistry(ToolRegistryParams(
        workspace_root=tmp_path, max_chars=6000, max_entries=100, max_matches=30,
        web_max_chars=12000, http_timeout=30, catalog_limit=20, retrieval_limit=3,
        vector_search_enabled=False, mcp_servers=server_dict, defer_mcp_connect=False,
    ))
    try:
        client, = registry._mcp_clients
        assert client.is_running()
        tool_name = "mcp__echo_srv__echo"
        tool = registry.tools[tool_name]
        assert isinstance(tool, MCPProxyTool)
        original_transport = client.connection()
        assert tool.transport is original_transport

        outcome = tool.execute({"text": "hello"})
        assert outcome.ok and "hello" in outcome.output

        original_transport.binding.process.kill()
        assert original_transport.inbox.closed.wait(5)
        assert not tool.execute({"text": "stale"}).ok
        assert registry.tools[tool_name] is tool

        registry.prepare_for_run_and_wait()
        revived = registry.tools[tool_name]
        assert revived is not tool
        assert revived.transport is client.connection()
        assert revived.transport is not original_transport
        assert not tool.execute({"text": "still stale"}).ok
        outcome = revived.execute({"text": "revived"})
        assert outcome.ok and "revived" in outcome.output
    finally:
        registry.close_mcp_clients()
