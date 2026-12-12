"""快照每轮读取动态声明，归档复用只覆盖不含用户数据的公共错误目录。"""
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime import loop_support
from agent_py_agent.agent.contracts import tool_manifest_contract as contract
from agent_py_agent.agent.contracts.error_taxonomy import ERROR_CONTRACTS
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.models import BaseTool
from agent_py_agent.agent.user_space.context_bundle_contracts import _tool_manifest
from agent_py_agent.agent.user_space.context_bundle_tool_manifest import tool_manifest_file_content
from agent_py_agent.tests._tool_runtime_harness import (
    make_test_model_spec,
    make_test_runtime_policy,
)


@pytest.fixture(params=["tui", "feishu"])
def owner(tmp_path, request):
    options = {} if request.param == "tui" else {
        "my_agent_owner_provider": "feishu", "my_agent_owner_kind": "user", "my_agent_owner_id": "test-user",
    }
    config = AgentConfig(my_agent_home=str(tmp_path / "home"), model_backend="echo", **options)
    return SimpleAgent(config, tmp_path)


class _DynamicTool(BaseTool):
    runtime_policy = make_test_runtime_policy()

    def __init__(self, description):
        self.description = description
        self.reads = 0

    @property
    def model_spec(self):
        self.reads += 1
        return make_test_model_spec("dynamic_example", description=self.description)


def test_snapshot_reads_one_live_declaration_per_round(owner):
    registry = owner.tools
    tool = _DynamicTool("第一版")
    registry.register(tool)
    tool.reads = 0
    request = loop_support.RuntimeContextRequest("检查目录", None, None, allowed_tools=["dynamic_example"])

    def freeze(run_id):
        return loop_support._frozen_tool_snapshot(owner, replace(request, run_id=run_id))

    first = freeze("first")
    assert first.runtime("dynamic_example").model_spec.description == "第一版"
    assert tool.reads == 1
    tool.description = "第二版"
    second = freeze("second")
    assert tool.reads == 2
    assert second.runtime("dynamic_example").model_spec.description == "第二版"
    assert first.catalog_specs[0].description == "第一版"
    registry.disabled_tool_names.add("dynamic_example")
    assert freeze("disabled").runtime("dynamic_example") is None
    registry.disabled_tool_names.remove("dynamic_example")
    replacement = _DynamicTool("替换实现")
    registry.update_tools({"dynamic_example": replacement})
    assert freeze("replaced").runtime("dynamic_example").handler is replacement
    registry.update_tools({"dynamic_example": None})
    assert freeze("removed").runtime("dynamic_example") is None


def test_manifest_reuses_only_unchanged_failure_catalog(owner, monkeypatch):
    snapshot = owner.tools.runtime_snapshot(run_id="one")
    request = SimpleNamespace(tool_runtime_snapshot=snapshot, save=True, tool_runtime_errors=({"code": "测试"},))

    def check_bytes():
        payload = contract.tool_manifest_payload(request.tool_runtime_snapshot)
        payload["tool_load_errors"] = list(request.tool_runtime_errors)
        expected = json.dumps(tool_manifest_file_content(payload), ensure_ascii=False, sort_keys=True,
                              separators=(",", ":")).encode()
        result = _tool_manifest(request, owner.home_paths)
        assert Path(result["manifest_ref"]).read_bytes() == expected
        return result["manifest_sha256"]

    original = check_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(contract, "_failure_contracts", lambda *args: pytest.fail("重复构造公共错误目录"))
        request.tool_runtime_snapshot = owner.tools.runtime_snapshot(run_id="two")
        assert _tool_manifest(request, owner.home_paths)["manifest_sha256"] == original
    code = "TOOL_UNAVAILABLE"
    monkeypatch.setitem(ERROR_CONTRACTS, code, replace(ERROR_CONTRACTS[code], recovery_hint="更新后的提示"))
    changed = check_bytes()
    assert changed != original
    request.tool_runtime_snapshot = owner.tools.runtime_snapshot(run_id="three", allowed_tools=["read_file"])
    assert check_bytes() != changed


def test_manifest_reuse_compares_parts_and_checks_eof(owner, monkeypatch):
    request = SimpleNamespace(tool_runtime_snapshot=owner.tools.runtime_snapshot(run_id="reuse"), save=True)
    path = Path(_tool_manifest(request, owner.home_paths)["manifest_ref"])
    original = path.read_bytes()
    read_bytes = Path.read_bytes

    def read_other_file(self):
        assert self != path, "复用清单时又读入了整份文件"
        return read_bytes(self)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", read_other_file)
        _tool_manifest(request, owner.home_paths)
        with path.open("ab") as handle:
            handle.write(b"!")
        _tool_manifest(request, owner.home_paths)
    assert path.read_bytes() == original
