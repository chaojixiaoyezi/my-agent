"""WF-03 Step Retry/Backoff & WF-10 Durable Step Watermarks / Checkpoints 单元与集成测试。"""
from __future__ import annotations

import json

from agent_py_agent.agent.assets.descriptor import AssetDescriptor, AssetRefs, IOContract
from agent_py_agent.agent.workflows.script_runner import _environment


def _descriptor(workflow_id: str, name: str = "测试工作流") -> AssetDescriptor:
    return AssetDescriptor(
        id=workflow_id,
        kind="workflow",
        name=name,
        summary="测试工作流摘要",
        version="1.0.0",
        owner_id="owner_test",
        access_targets=(),
        data_sources=(),
        credential_refs=(),
        io_contract=IOContract(),
        refs=AssetRefs(),
    )


# ============================================================================
# WF-03: Step Retry & Backoff Tests
# ============================================================================

# ============================================================================
# WF-10: Durable Step Watermarks & Checkpoints Tests
# ============================================================================

def test_script_runner_watermark_env_injection(tmp_path):
    """script_runner._environment 在存在 watermark 时正确注入 MY_AGENT_SCRIPT_WATERMARK_JSON。"""
    folder = tmp_path / "sandbox"
    folder.mkdir()
    metadata = {"metadata": {"script_input_protocol": "script-input.v1"}}

    # 无 watermark 时环境变量不包含
    env_clean = _environment(metadata, folder, "{}", sources={})
    assert "MY_AGENT_SCRIPT_WATERMARK_JSON" not in env_clean

    # 在 work_context 中传递 watermark
    env_wm = _environment(
        metadata,
        folder,
        "{}",
        sources={},
        work_context={"watermark": {"cursor": "row_100", "table": "users"}},
    )
    assert "MY_AGENT_SCRIPT_WATERMARK_JSON" in env_wm
    assert json.loads(env_wm["MY_AGENT_SCRIPT_WATERMARK_JSON"]) == {"cursor": "row_100", "table": "users"}

    # 在 input_json 中传递 watermark
    input_with_wm = json.dumps({"watermark": {"offset": 500}})
    env_in_wm = _environment(metadata, folder, input_with_wm, sources={})
    assert "MY_AGENT_SCRIPT_WATERMARK_JSON" in env_in_wm
    assert json.loads(env_in_wm["MY_AGENT_SCRIPT_WATERMARK_JSON"]) == {"offset": 500}


# ============================================================================
# Engine Full Integration Tests
# ============================================================================

def test_preflight_script_refusal_carries_not_started_fact():
    from agent_py_agent.agent.workflows.datasource_runtime import _preflight_failure

    result = _preflight_failure('not-launched', {}, 'NETWORK_TIMEOUT', {})
    assert result.phase == 'preflight' and result.effect_outcome == 'not_started'
    assert result.exit_code is None
