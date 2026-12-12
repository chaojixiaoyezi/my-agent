"""未知工具收口只对原身份纯读对账；业务回执与工具UNKNOWN不互相覆盖。"""
import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.action_protocol import RunScope
from agent_py_agent.agent.agent_core._tool_loop_service import _mark_unknown_outcome_halt
from agent_py_agent.agent.conversation.business_access import BusinessError
from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.tests import test_tool_operation_idempotency as operations
from agent_py_agent.tests._tool_runtime_harness import canonical_test_call

KEY = 'unknown-receipt-inspect-0001'
PARAMS = {'name': 'receipt-target', 'purpose': 'synthetic'}




def state_hashes(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in (root / 'data/business').rglob('*') if p.is_file()}










@pytest.mark.parametrize('mutation', ['none', 'owner', 'run', 'task', 'attempt', 'args', 'snapshot'])
def test_unknown_halt_reads_exact_original_operation_without_running_handler(tmp_path, mutation, monkeypatch):
    store = LocalStore(tmp_path / 'operations.db', enable_fts=False)
    tool = operations._CountingTool(result=ToolHandlerOutcome('counting_write', False,
        'unknown', error_code='TOOL_OPERATION_OUTCOME_UNKNOWN', effect_outcome='unknown'))
    registry = operations._registry(tmp_path, store, tool)
    result = operations._execute(registry, operations._call('run-1', 'call-1', 1))
    snapshot = registry.runtime_snapshot(run_id='run-1')
    call = canonical_test_call(snapshot, 'counting_write', {'value': 1}, call_id='call-1',
        attempt_id='attempt:run-1', operation_id='tool_call:call-1',
        idempotency_key=result.operation.idempotency_key)
    scope = RunScope(request_id='request-run-1', run_id='run-1', task_id='run-1',
        attempt_id='attempt:run-1', owner_id='owner-a')
    if mutation in ('owner', 'run', 'task', 'attempt'):
        scope = replace(scope, **{dict(owner='owner_id', run='run_id', task='task_id', attempt='attempt_id')[mutation]: 'other'})
    elif mutation == 'args':
        call = replace(call, arguments={'value': 2})
    elif mutation == 'snapshot':
        snapshot = replace(snapshot, run_id='other', snapshot_hash='')
    params = SimpleNamespace(run_scope=scope, tool_runtime_snapshot=snapshot,
        repeated_failure_halt=None, unknown_outcome_halt=None, tool_context=[])
    host = SimpleNamespace(home_paths=SimpleNamespace(owner_id='owner-a'), tools=registry)
    tool.inspect_operation_receipt = lambda *_: pytest.fail('同名任意hook不授查账能力')
    queries = []
    original_get = store.get_tool_operation
    def counted_get(**kwargs):
        queries.append(kwargs)
        return original_get(**kwargs)
    monkeypatch.setattr(store, 'get_tool_operation', counted_get)
    record = SimpleNamespace(params=params, call=call, result=result)
    _mark_unknown_outcome_halt(host, record)
    _mark_unknown_outcome_halt(host, record)
    assert len(queries) <= 1

    facts = json.loads(params.tool_context[0].split('\n', 1)[1])
    if mutation != 'none':
        assert facts['lookup'] == 'unavailable' and 'operation_id' not in facts
        assert tool.calls == 1 and params.unknown_outcome_halt is not None
        return
    assert facts['operation_id'] == 'tool_call:call-1' and facts['canonical_status'] == 'unknown'
    assert facts['replay_permitted'] is False and 'business_receipt' not in facts
    assert tool.calls == 1 and params.unknown_outcome_halt is not None
    assert store.get_tool_operation(owner_id='owner-a', run_id='run-1', operation_id='tool_call:call-1').status == 'unknown'
