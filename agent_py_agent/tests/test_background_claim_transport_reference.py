"""普通后台执行在原领取记录上只发布一次真实核心身份。"""
from types import SimpleNamespace

from agent_py_agent.agent.agent_core import runtime_mixin as core
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.conversation import claim_execution_binding as publisher
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.tests.test_background_execution_ports import case as case
from agent_py_agent.tests.test_background_execution_ports import claimed, claims, execution


def test_count0_original_runner_has_no_transport_field_or_extra_source_query(case, tmp_path, monkeypatch):
    agent, store, thread, _ = case
    agent.subagents = SimpleNamespace(runtime_db=RuntimeRepository(tmp_path / 'runtime.sqlite3'))
    monkeypatch.setattr(core, 'attach_run_task_workspace_context', lambda _agent, params, _prompt: params)
    def run(prompt, *, params):
        core._bind_main_agent_turn_params(agent, prompt, params)
        return 'offline-result'
    agent.run = run
    params = RunParams(request_id='ports-turn', run_id='ports-turn', task_id='ports-task')
    writes = []
    original = publisher.update_json_file_atomic

    def update(*args, **options):
        writes.append(args[0])
        return original(*args, **options)

    monkeypatch.setattr(publisher, 'update_json_file_atomic', update)
    deps, args, row, _policy = claimed(case, lambda _: execution._run_background_model_attempt(agent, '普通后台', params)[0])
    assert claims.run_with_heartbeat(deps, row['claim_id'], args, claim_scope_id=row['claim_scope_id']) == 'offline-result'
    current = store.claims.load(thread.thread_id)
    assert current['runtime_authority']['claim_id'] == row['claim_id']
    assert 'gateway_transport_reference' not in current and len(writes) == 1
