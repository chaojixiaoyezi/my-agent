"""Fixed script rounds keep the real host attempt, policy, launch and terminal audit."""

import json
from collections import Counter
from functools import wraps

from agent_py_agent.agent.agent_core import (
    _tool_loop_service,
    runtime_mixin,
    tool_call_runtime,
    tool_runtime_ledger,
)
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.capability import method_carry
from agent_py_agent.agent.conversation import task_resources
from agent_py_agent.agent.scheduler import execution
from agent_py_agent.agent.workflows import script_runner
from agent_py_agent.tests.test_monitor_run_cost import _enqueue
from agent_py_agent.tests.test_monitor_run_cost import owner as owner


def _observe(monkeypatch, counts, obj, name):
    original = getattr(obj, name)

    @wraps(original)
    def count(*args, **kwargs):
        counts[name] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(obj, name, count)


def test_fixed_script_work_does_not_materialize_model_context(owner, monkeypatch):
    scheduler, key = _enqueue(owner)
    counts = Counter()
    for module, name in (
        (execution, '_scheduled_dependencies'),
        (runtime_mixin, '_turn_skill_snapshot'),
        (method_carry, 'freeze_conversation_methods'),
        (_tool_loop_service, 'render_tool_result_for_live_prompt'),
        (tool_runtime_ledger, 'write_boundary_with_runtime_ledger'),
        (tool_call_runtime, 'write_boundary_with_runtime_ledger'),
        (task_resources, 'retire_dispatch'),
        (script_runner, '_recheck_before_launch'),
        (owner.scheduler_repository, 'record_target_start'),
        (owner.scheduler_repository, 'finish_run'),
    ):
        _observe(monkeypatch, counts, module, name)
    scheduler.tick(now=1032)
    rows, errors = owner.scheduler_repository.history()
    assert not errors and len(rows) == 1
    row = rows[0]
    assert (row['run_id'], row['status'], row['model_call_count']) == (key, 'done', 0)
    assert row['target_outcome']['script'] == {'script_id': 'cost', 'script_effects': 'read_only'}
    assert not owner.backend.prompts and not owner.delivery_service.attempts
    assert not owner.conversation_store.wakes.pending()
    assert owner.conversation_store.tasks.load(key).status == 'completed'
    assert counts == {'write_boundary_with_runtime_ledger': 1, 'record_target_start': 1,
                      '_recheck_before_launch': 1, 'finish_run': 1}


def test_two_rounds_record_independent_attempts_and_refresh_permission(owner, monkeypatch, tmp_path):
    from agent_py_agent.agent.assets.description_backfill_pass import backfill_settings

    # 跳过两个小时会触发独立的存量资产说明维护，测试用户显式关掉它，仍对整个后端断言零请求。
    owner.capability_config_path = tmp_path / 'capability_config.yaml'
    owner.capability_config_path.write_text('asset_description_backfill_enabled: false\n')
    owner._capability_config_runtime_snapshot = None
    assert backfill_settings(owner)[0] is False
    scheduler, first = _enqueue(owner)
    repo = owner.scheduler_repository
    counts = Counter()
    _observe(monkeypatch, counts, script_runner, '_execute')
    _observe(monkeypatch, counts, execution, '_scheduled_dependencies')
    scheduler.tick(now=1032)
    owner.scheduler_service.enqueue_ready_runs(now=4631)
    second, = repo.queued_runs(now=4631)
    scheduler.tick(now=4632)
    db = owner.subagents.runtime_db
    audit = []
    for key in (first, second['run_id']):
        root = db.agent_run_for_run_id(key)
        event, = db.events_for_agent_run(root['agent_run_id'], event_type='tool_completed')
        assert event['attempt_id'] == root['current_attempt_id']
        audit.append(event['attempt_id'])
    assert len(set(audit)) == 2
    owner.scheduler_service.enqueue_ready_runs(now=8231)
    third, = repo.queued_runs(now=8231)
    owner.home_paths.owner_tool_policy_json.write_text(json.dumps({
        'schema_version': 'tool-policy.v1', 'disabled_tools': ['scripts']}))
    scheduler.tick(now=8232)
    rows, errors = repo.history()
    assert not errors and len(rows) == 3
    assert counts == {'_execute': 2}
    assert all(item['model_call_count'] == 0 for item in rows)
    row = next(item for item in rows if item['run_id'] == third['run_id'])
    assert (row['status'], row['error_code']) == ('failed', 'SCHEDULER_EXECUTION_TARGET_UNAVAILABLE')
    assert row['target_outcome']['started'] is False
    assert row['target_start'] == {'phase': 'not_started'}
    assert not owner.backend.prompts and not owner.conversation_store.wakes.pending()


def test_round_effects_come_from_verified_definition_not_a_later_edit(owner, monkeypatch):
    scheduler, key = _enqueue(owner)
    original = ScriptStore.get_script
    reads = []
    done = []
    execute = script_runner._execute

    def run(*args, **kwargs):
        result = execute(*args, **kwargs)
        done.append(True)
        return result

    def observe(store, script_id):
        if script_id == 'cost' and done:
            reads.append(script_id)
        return original(store, script_id)

    monkeypatch.setattr(script_runner, '_execute', run)
    monkeypatch.setattr(ScriptStore, 'get_script', observe)
    scheduler.tick(now=1032)
    row, = owner.scheduler_repository.history()[0]
    assert done == [True] and row['run_id'] == key
    assert row['target_start']['effects'] == row['target_outcome']['script']['script_effects'] == 'read_only'
    assert not reads
