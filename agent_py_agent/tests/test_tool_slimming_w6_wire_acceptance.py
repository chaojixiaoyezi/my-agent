"""W6 集成验收测试：原生与 HTTP 往返契约、104 项双版本别名迁移、只读动作上界、单故障副作用重放与提示词快照复用。"""
from __future__ import annotations

import errno
import http.client
import json
import os
import threading
import time
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from agent_py_agent.cli.space_commands import BusinessClient

from agent_py_agent.agent.agent_core._tool_loop_service import (
    _dedup_native_recommendations_section,
)
from agent_py_agent.agent.agent_core.orchestration.tool_grants import (
    subagent_allowed_tools,
)
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.backends.openai_chat import _openai_tools_from_native
from agent_py_agent.agent.backends.tool_schema import (
    tool_model_specs_to_anthropic_tools,
)
from agent_py_agent.agent.contracts.tool_approval import (
    ToolApprovalDecision,
    build_tool_approval_request,
)
from agent_py_agent.agent.contracts.tool_input_schema import EXCLUSIVE_ARGUMENT_GROUPS_KEY
from agent_py_agent.agent.conversation.background_tool_policy import (
    BackgroundToolPolicyRequest,
    background_tool_policy_decision,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.permission_bridge import (
    write_gateway_permission_decision,
)
from agent_py_agent.agent.gateway_parts.stream_writer import BufferedChunkStreamWriter
from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.local_storage.tool_operations import (
    TOOL_OPERATION_FAILED,
    TOOL_OPERATION_SUCCEEDED,
    TOOL_OPERATION_UNKNOWN,
    ToolOperationClaimRequest,
    ToolOperationCompletionRequest,
    new_tool_operation_holder,
)
from agent_py_agent.agent.plugin_host.schemas import canonical_json
from agent_py_agent.agent.prompting_parts.builder import PromptBuildRequest, ToolSections
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents.services.hierarchy.tool_policy import (
    ToolPolicyRequest,
    scheduled_child_tools,
)
from agent_py_agent.agent.tooling import _filesystem_patch as fs_patch_module
from agent_py_agent.agent.tooling import registry as registry_module
from agent_py_agent.agent.tooling._filesystem_write import (
    _atomic_write_bytes as real_atomic_write_bytes,
)
from agent_py_agent.agent.tooling.action_policy import ActionPolicy, ActionPolicyRequest
from agent_py_agent.agent.tooling.executor import ToolExecutor, ToolExecutorRequest
from agent_py_agent.agent.tooling.input_schema import validate_tool_input
from agent_py_agent.agent.tooling.mcp_client import (
    MCPError,
    MCPServerConfig,
    MCPToolInfo,
    _normalize_call_result,
)
from agent_py_agent.agent.tooling.mcp_registration import build_proxy_tool
from agent_py_agent.agent.tooling.models import (
    ToolModelSpec,
    ToolRuntimeSnapshot,
    tool_effect_for_runtime_policy,
)
from agent_py_agent.agent.tooling.registry import ToolRegistry, ToolRegistryParams
from agent_py_agent.agent.tooling.registry_auth import (
    action_ceilings,
    intersect_tool_grants,
    normalize_tool_grants,
)
from agent_py_agent.agent.tooling.runtime_contracts import (
    ProviderToolCapability,
    ToolProtocolSnapshot,
    tool_arguments_hash,
)
from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool
from agent_py_agent.tests._tool_runtime_harness import (
    canonical_test_call,
    execute_canonical_test_call,
    execute_registry_test_call,
)

_V13_ACTION_NAMES = ("sessions.space.get", "sessions.space.set")






def _http_business_transport(server: GatewayHTTPServer):
    port = server.server.server_address[1]
    token = server._local_client_credential

    def _send(path: str, request_body: dict[str, Any], timeout: float = 10.0) -> tuple[int, dict[str, Any]]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        headers = {
            "Content-Type": "application/json",
            "Connection": "close",
            "X-Gateway-Token": token,
        }
        try:
            conn.request(
                "POST",
                path,
                json.dumps(request_body, ensure_ascii=False).encode("utf-8"),
                headers,
            )
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()

    return _send








def test_effect_replay_single_faults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "fault-ws"
    workspace.mkdir()
    persona_dir = workspace / "persona_protected"
    persona_dir.mkdir()
    (persona_dir / "SOUL.md").write_text("calm style\n", encoding="utf-8")

    op_store = LocalStore(tmp_path / "w6_faults.db", enable_fts=False)
    registry = ToolRegistry(
        ToolRegistryParams(
            workspace_root=workspace,
            max_chars=10_000,
            max_entries=100,
            max_matches=100,
            web_max_chars=10_000,
            http_timeout=1,
            catalog_limit=100,
            retrieval_limit=10,
            vector_search_enabled=False,
            operation_store=op_store,
            operation_store_required=True,
            operation_owner_id="owner-w6",
            protected_persona_root=str(persona_dir),
            tool_write_inline_max_chars=64,
        )
    )
    try:
        snapshot = registry.runtime_snapshot(run_id="run-w6-faults")

        # 故障 1：apply_patch 首文件提交成功后第二个文件遇到单点模拟 I/O 错误 -> TOOL_PARTIAL_COMMIT，重放不二次写盘
        first_file = workspace / "mod_a.py"
        second_file = workspace / "mod_b.py"
        first_file.write_text("a = 1\n", encoding="utf-8")
        second_file.write_text("b = 1\n", encoding="utf-8")
        second_attempts = {"count": 0}

        def _fail_second_before_publish(target: Path, data: bytes, **kwargs: Any) -> Any:
            if target == second_file:
                second_attempts["count"] += 1
                raise OSError(errno.EIO, "simulated I/O error on second patch file")
            return real_atomic_write_bytes(target, data, **kwargs)

        monkeypatch.setattr(fs_patch_module, "_atomic_write_bytes", _fail_second_before_publish)
        patch_text = (
            "*** Begin Patch\n"
            "*** Update File: mod_a.py\n"
            "-a = 1\n"
            "+a = 2\n"
            "*** Update File: mod_b.py\n"
            "-b = 1\n"
            "+b = 2\n"
            "*** End Patch\n"
        )
        patch_call = canonical_test_call(
            snapshot,
            "apply_patch",
            {"patch": patch_text},
            operation_id="op-w6-partial",
            idempotency_key="idem-w6-partial",
        )
        patch_res = registry.execute_tool(patch_call, write_boundary=None, runtime_snapshot=snapshot).result
        assert not patch_res.ok
        assert patch_res.error_code == "TOOL_PARTIAL_COMMIT"
        assert patch_res.effect_outcome == "failed"
        assert patch_res.retryable is False
        assert patch_res.metadata["handler_details"]["files_modified"] == ["mod_a.py"]
        assert patch_res.metadata["handler_details"]["failed_path"] == "mod_b.py"
        assert "read_file" in str(patch_res.metadata.get("next_action") or "")
        assert patch_res.render_for_prompt().count("[tool-next-action]") == 1
        assert (
            op_store.get_tool_operation(owner_id="owner-w6", run_id="run-w6-faults", operation_id="op-w6-partial").status
            == TOOL_OPERATION_FAILED
        )

        patch_replay = registry.execute_tool(patch_call, write_boundary=None, runtime_snapshot=snapshot).result
        assert second_attempts["count"] == 1
        assert patch_replay.operation is not None and patch_replay.operation.replayed is True
        assert patch_replay.error_code == "TOOL_PARTIAL_COMMIT"
        assert patch_replay.retryable is False
        assert patch_replay.metadata.get("next_action") == patch_res.metadata.get("next_action")
        monkeypatch.setattr(fs_patch_module, "_atomic_write_bytes", real_atomic_write_bytes)

        # 故障 2：写前策略拒绝（edit_file 受保护 SOUL.md、write_file 二进制扩展名与系统台账写保护）-> effect_outcome == "not_started"，绝不误判为 unknown
        for suffix, refusal_tool, bad_write_args, expected_code in (
            (
                "persona",
                "edit_file",
                {"path": "persona_protected/SOUL.md", "old_string": "calm", "new_string": "strict"},
                "PERSONA_WRITE_REQUIRES_TOOL",
            ),
            (
                "candidate-pdf",
                "write_file",
                {"path": "report.pdf", "content": "binary extension via text content"},
                "ARTIFACT_VALIDATION_FAILED",
            ),
            (
                "ledger",
                "write_file",
                {"path": "memory_archive/task_progress/progress.json", "content": "{}"},
                "SYSTEM_LEDGER_WRITE_BLOCKED",
            ),
        ):
            refuse_call = canonical_test_call(
                snapshot,
                refusal_tool,
                bad_write_args,
                operation_id=f"op-w6-refuse-{suffix}",
                idempotency_key=f"idem-w6-refuse-{suffix}",
            )
            refuse_res = registry.execute_tool(
                refuse_call,
                write_boundary=None,
                runtime_snapshot=snapshot,
            ).result
            assert not refuse_res.ok
            assert refuse_res.error_code == expected_code
            assert refuse_res.effect_outcome == "not_started"
            assert refuse_res.error_code != "TOOL_OPERATION_OUTCOME_UNKNOWN"
            saved_refusal = op_store.get_tool_operation(
                owner_id="owner-w6",
                run_id="run-w6-faults",
                operation_id=f"op-w6-refuse-{suffix}",
            )
            assert saved_refusal is not None and saved_refusal.status == TOOL_OPERATION_FAILED
        assert (persona_dir / "SOUL.md").read_text(encoding="utf-8") == "calm style\n"

        # 故障 3：预检校验器内部异常 -> TOOL_INVOCATION_VALIDATOR_FAILED，effect_outcome == "not_started"，0 次 claim
        write_tool = registry.tools["write_file"]
        monkeypatch.setattr(
            write_tool,
            "validate_invocation",
            lambda _params, _ctx: (_ for _ in ()).throw(RuntimeError("simulated validator defect sk-1234567890abcdefghijklmnop")),
        )
        val_call = canonical_test_call(
            snapshot,
            "write_file",
            {"path": "never_written.txt", "content": "ok\n"},
            operation_id="op-w6-val-exc",
            idempotency_key="idem-w6-val-exc",
        )
        val_res = registry.execute_tool(val_call, write_boundary=None, runtime_snapshot=snapshot).result
        assert not val_res.ok
        assert val_res.error_code == "TOOL_INVOCATION_VALIDATOR_FAILED"
        assert val_res.effect_outcome == "not_started"
        assert val_res.retryable is False
        assert "sk-1234567890abcdefghijklmnop" not in json.dumps(val_res.metadata, ensure_ascii=False)
        assert op_store.get_tool_operation(owner_id="owner-w6", run_id="run-w6-faults", operation_id="op-w6-val-exc") is None
        monkeypatch.undo()

        # 故障 4：提交后读回单点 I/O 失败 -> TOOL_POST_COMMIT_READBACK_FAILED，effect_outcome == "unknown"，retryable=False，重放写次数恒为 1；
        #         同时验证写成功后置输出归档失败保留 TOOL_OUTPUT_ARCHIVE_FAILED 诊断且不重执行主写入
        owner_home = tmp_path / "script-owner-home"
        owner_home.mkdir()
        script_store = ScriptStore(owner_home)
        scripts_tool = ScriptsTool(owner_home, store=script_store)
        raw_write = script_store._write
        raw_get = script_store._get
        write_counter = {"writes": 0, "committed": False}

        def _counted_script_write(*a: Any, **kw: Any) -> Any:
            out = raw_write(*a, **kw)
            write_counter["writes"] += 1
            write_counter["committed"] = True
            return out

        def _failing_readback_get(*a: Any, **kw: Any) -> Any:
            if write_counter["committed"]:
                raise OSError(errno.EIO, "simulated I/O error on post-commit readback")
            return raw_get(*a, **kw)

        monkeypatch.setattr(script_store, "_write", _counted_script_write)
        monkeypatch.setattr(script_store, "_get", _failing_readback_get)
        script_args = {
            "action": "save",
            "description": "测试描述",
            "script_id": "w6_demo_script",
            "code": 'print("{}")\n',
        }
        rb_first = execute_canonical_test_call(
            workspace,
            tools={"scripts": scripts_tool},
            tool_name="scripts",
            arguments=script_args,
            allowed_tools=["scripts"],
            run_id="run-w6-faults",
            operation_id="op-w6-readback",
            idempotency_key="idem-w6-readback",
            operation_owner_id="owner-w6",
            operation_store=op_store,
            operation_store_required=True,
        ).result
        assert not rb_first.ok
        assert rb_first.error_code == "TOOL_OPERATION_OUTCOME_UNKNOWN"
        assert rb_first.metadata.get("reported_error_code") == "TOOL_POST_COMMIT_READBACK_FAILED"
        assert rb_first.effect_outcome == "unknown"
        assert rb_first.retryable is False
        assert "w6_demo_script" in str(rb_first.metadata.get("next_action") or "")
        assert write_counter["writes"] == 1
        assert (
            op_store.get_tool_operation(owner_id="owner-w6", run_id="run-w6-faults", operation_id="op-w6-readback").status
            == TOOL_OPERATION_UNKNOWN
        )

        rb_replay = execute_canonical_test_call(
            workspace,
            tools={"scripts": scripts_tool},
            tool_name="scripts",
            arguments=script_args,
            allowed_tools=["scripts"],
            run_id="run-w6-faults",
            operation_id="op-w6-readback",
            idempotency_key="idem-w6-readback",
            operation_owner_id="owner-w6",
            operation_store=op_store,
            operation_store_required=True,
        ).result
        assert write_counter["writes"] == 1
        assert not rb_replay.ok
        assert rb_replay.error_code == "TOOL_OPERATION_OUTCOME_UNKNOWN"
        assert rb_replay.effect_outcome == "not_started"
        assert rb_replay.retryable is False
        assert (
            op_store.get_tool_operation(owner_id="owner-w6", run_id="run-w6-faults", operation_id="op-w6-readback").status
            == TOOL_OPERATION_UNKNOWN
        )

        # 后置输出归档异常保留 TOOL_OUTPUT_ARCHIVE_FAILED 诊断且主文件仅写入一次
        arch_call = canonical_test_call(
            snapshot,
            "write_file",
            {"path": "archived_ok.txt", "content": "hello\n"},
            operation_id="op-w6-arch-warn",
            idempotency_key="idem-w6-arch-warn",
        )

        def _broken_archiver(_call: Any, _raw: object) -> Any:
            raise OSError(errno.ENOSPC, "simulated archive storage full")

        arch_res = registry.execute_tool(
            arch_call,
            write_boundary=None,
            runtime_snapshot=snapshot,
            output_archiver=_broken_archiver,
        ).result
        assert arch_res.ok is False
        assert arch_res.error_code == "TOOL_OUTPUT_ARCHIVE_FAILED"
        assert arch_res.effect_outcome == "confirmed"
        assert arch_res.retryable is False
        assert arch_res.operation is not None and arch_res.operation.status == "succeeded"
        assert (workspace / "archived_ok.txt").read_text(encoding="utf-8") == "hello\n"

        # 故障 5：不确定 MCP 传输中断（unknown / retryable=False / 重放不重发）与远端明确 isError=True（MCP_REMOTE_ERROR / failed / retryable=False）
        mcp_calls: list[tuple[str, dict[str, Any]]] = []

        class _InProcessMCPClient:
            def __init__(self, cfg: MCPServerConfig, mode: str) -> None:
                self.config = cfg
                self.mode = mode
                self.publication = None

            def is_running(self) -> bool:
                return True

            def call_tool(self, name: str, arguments: dict[str, Any], **_options: Any) -> dict[str, Any]:
                mcp_calls.append((self.mode, dict(arguments)))
                if self.mode == "transport_unknown":
                    raise MCPError(
                        "connection closed after request write",
                        code="MCP_TRANSPORT_DISCONNECTED",
                        effect_outcome="unknown",
                    )
                return _normalize_call_result(
                    {
                        "content": [{"type": "text", "text": "window handle invalid: target closed"}],
                        "isError": True,
                    }
                )

        mcp_info = MCPToolInfo(
            "click_screen",
            "点击屏幕坐标",
            {
                "type": "object",
                "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}},
                "required": ["x", "y"],
                "additionalProperties": False,
            },
        )
        mcp_cfg = MCPServerConfig(name="computer_use", command="py", tool_effects={"click_screen": "mutating"})

        unk_proxy = build_proxy_tool(_InProcessMCPClient(mcp_cfg, "transport_unknown"), "computer_use", mcp_info, effect="mutating")
        unk_mcp_res = execute_canonical_test_call(
            workspace,
            tools={unk_proxy.model_spec.name: unk_proxy},
            tool_name=unk_proxy.model_spec.name,
            arguments={"x": 100, "y": 200},
            run_id="run-w6-faults",
            operation_id="op-w6-mcp-unk",
            idempotency_key="idem-w6-mcp-unk",
            operation_owner_id="owner-w6",
            operation_store=op_store,
            operation_store_required=True,
        ).result
        assert not unk_mcp_res.ok
        assert unk_mcp_res.effect_outcome == "unknown"
        assert unk_mcp_res.retryable is False
        assert unk_mcp_res.error_code == "TOOL_OPERATION_OUTCOME_UNKNOWN"
        unk_mcp_replay = execute_canonical_test_call(
            workspace,
            tools={unk_proxy.model_spec.name: unk_proxy},
            tool_name=unk_proxy.model_spec.name,
            arguments={"x": 100, "y": 200},
            run_id="run-w6-faults",
            operation_id="op-w6-mcp-unk",
            idempotency_key="idem-w6-mcp-unk",
            operation_owner_id="owner-w6",
            operation_store=op_store,
            operation_store_required=True,
        ).result
        assert not unk_mcp_replay.ok and unk_mcp_replay.retryable is False
        assert [m for m, _ in mcp_calls].count("transport_unknown") == 1

        err_proxy = build_proxy_tool(_InProcessMCPClient(mcp_cfg, "remote_is_error"), "computer_use", mcp_info, effect="mutating")
        err_mcp_res = execute_canonical_test_call(
            workspace,
            tools={err_proxy.model_spec.name: err_proxy},
            tool_name=err_proxy.model_spec.name,
            arguments={"x": 120, "y": 240},
            run_id="run-w6-faults",
            operation_id="op-w6-mcp-err",
            idempotency_key="idem-w6-mcp-err",
            operation_owner_id="owner-w6",
            operation_store=op_store,
            operation_store_required=True,
        ).result
        assert not err_mcp_res.ok
        assert err_mcp_res.error_code == "TOOL_RUNTIME_ERROR"
        assert err_mcp_res.metadata.get("reported_error_code") == "MCP_REMOTE_ERROR"
        assert err_mcp_res.effect_outcome == "failed"
        assert err_mcp_res.retryable is False
        assert "window handle invalid" in err_mcp_res.output
        assert err_mcp_res.metadata.get("next_action")
    finally:
        registry.close_mcp_clients()
