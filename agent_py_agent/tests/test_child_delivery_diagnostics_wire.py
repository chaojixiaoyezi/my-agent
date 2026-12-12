"""partial交付观察沿原结果metadata记到原会话任务，不升级为产物或授权，也不带路径或外部运行引用。"""
from types import SimpleNamespace

from agent_py_agent.agent.conversation.background_execution import (
    collect_background_execution_result,
)
from agent_py_agent.agent.conversation.session_task_report import TaskTurnOutcome, close_out_turn
from agent_py_agent.agent.conversation.session_tasks import DELIVERY_ARTIFACT_DIAGNOSTICS_KEY
from agent_py_agent.tests.test_business_v12_background_scheduling import (  # noqa: F401
    native,
    ordinary_session_task,
)


def test_partial_delivery_diagnostic_is_recorded_on_original_task_without_paths(native):  # noqa: F811
    _, host = native
    task = ordinary_session_task(host)
    task_id = task.task_id
    turn = 'partial-' + task_id
    host.conversation_store.session_tasks.bind_turn(task_id, turn_id=turn)
    host.conversation_store.tasks.bind({'thread_id': task.target_thread_id, 'task_id': task_id, 'goal': '交付观察'})
    host.conversation_store.tasks.update_status({'task_id': task_id, 'status': 'completed'})
    diagnostic = {'error_code': 'CHILD_DELIVERY_REGISTRY_BUDGET_EXCEEDED', 'coverage': 'partial',
        'exception_type': 'PermissionError', 'run_id': '/owners/foreign/private', 'next_action': '/private/secret', 'path': '/private/secret'}
    result = SimpleNamespace(archive_tool_calls=[], delivery_artifact_diagnostics=[diagnostic],
        delivery_artifacts=[], response='原工作完成，但交付登记尚待核验。', runtime_status='ok')
    execution = collect_background_execution_result(host, result, {})
    finished = close_out_turn(host, turn, TaskTurnOutcome(ok=True, summary=execution.response,
        delivery_artifact_diagnostics=execution.delivery_artifact_diagnostics))
    assert finished is not None and finished.result_refs == ()
    rows = host.conversation_store.session_tasks.require(task_id).metadata[DELIVERY_ARTIFACT_DIAGNOSTICS_KEY]
    [row] = rows
    assert row['error_code'] == diagnostic['error_code'] and row['coverage'] == 'partial'
    assert row['stage'] == 'delivery_observation' and row['effect_outcome'] == 'not_started'
    assert row['source_effect_outcome'] == 'unknown' and row['exception_type'] == 'PermissionError'
    assert row['next_action'] and '/private' not in str(rows) and '/owners/foreign' not in str(rows)
    assert 'run_id' not in row and 'path' not in row
