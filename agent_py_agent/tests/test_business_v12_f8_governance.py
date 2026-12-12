"""F8 legacy action policy: a tool without business context keeps its original ActionPolicy decision.

The business-space governance cases were removed together with business spaces.
"""
from __future__ import annotations

from agent_py_agent.agent.tooling.action_policy import ActionPolicy, ActionPolicyRequest
from agent_py_agent.agent.tooling.models import (
    BaseTool,
    EffectResolverPolicy,
    ToolModelSpec,
    ToolRuntime,
    ToolRuntimePolicy,
    ToolRuntimeSnapshot,
)
from agent_py_agent.agent.tooling.runtime_contracts import ToolCall


def decision(native, request, root, **extra):
    runtime = ToolRuntime(native.model_spec, native.runtime_policy, native)
    snapshot = ToolRuntimeSnapshot('run-policy', (runtime,), frozenset({native.model_spec.name}), (), None)
    call = ToolCall('call-policy', native.model_spec.name, request, 'native', native.model_spec.schema_hash,
                   'run-policy', 'turn-policy', 'attempt-policy', idempotency_key=request.get('idempotency_key', ''))
    return ActionPolicy().decide(ActionPolicyRequest(call, snapshot, root, approval_mode='auto', **extra))


def test_legacy_tool_without_business_context_keeps_original_action_policy(tmp_path):
    class ReadTool(BaseTool):
        model_spec = ToolModelSpec('legacy_read', 'existing pure read', {'type': 'object', 'properties': {}, 'additionalProperties': False})
        runtime_policy = ToolRuntimePolicy(EffectResolverPolicy('read_only'))
    assert decision(ReadTool(), {}, tmp_path).status == 'allow'
