"""直接巡检的原生脚本预载、领取内结果提交和终态账本。"""

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.scheduler.execution_policy import execution_definition_ref
from agent_py_agent.agent.scheduler.repository import (
    SchedulerConflictError,
    SchedulerJobCreateRequest,
)
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.workflows.models import redact_bearer_values
from agent_py_agent.tests.support.sqlite_cache import (
    isolated_sqlite_cache as isolated_sqlite_cache,
)
from agent_py_agent.tests.test_scheduler_runtime import _Backend, _RetryDelivery

pytestmark = pytest.mark.usefixtures("isolated_sqlite_cache")

_PROBE = """
import json, sys
from agent_py_agent.agent.workflows.runtime_sdk import SCRIPT_OUTPUT_PROTOCOL_VERSION
print(json.dumps({"version": SCRIPT_OUTPUT_PROTOCOL_VERSION, "n": b'abcabc'.count(b'a'),
    "eager_log": "agent_py_agent.agent.common.log_redaction" in sys.modules}))
"""


@pytest.fixture(params=['local', 'feishu'])
def owner(tmp_path, request):
    provider = request.param
    who = 'ou_cost' if provider == 'feishu' else 'main'
    config = AgentConfig(model_backend='echo', enable_plugins=False, my_agent_home=str(tmp_path / 'home'),
        my_agent_owner_provider=provider, my_agent_owner_kind='user' if provider == 'feishu' else 'main',
        my_agent_owner_id=who)
    agent = SimpleAgent(config, tmp_path)
    try:
        agent.backend = _Backend()
        agent.delivery_service = _RetryDelivery()
        home = agent.home_paths.owner_home_dir
        thread = agent.conversation_store.threads.get_or_create({
            'channel': provider, 'channel_conversation_id': 'oc_cost', 'canonical_user_id': who,
            'channel_user_id': who, 'owner_id': agent.home_paths.owner_id, 'owner_home': str(home),
            'workspace_root': str(tmp_path), 'now': 900})
        definition = ScriptStore(home).save_script(
            AssetDescriptor('cost', 'script', '合成巡检', metadata={'effects': 'read_only'}), _PROBE)
        target = {'kind': 'script', 'asset_id': 'cost', 'input_ref': {'inputs': {}},
                  'execution_definition_ref': execution_definition_ref('script', 'cost', definition)}
        agent.scheduler_repository.create_job(SchedulerJobCreateRequest(
            name='合成巡检', prompt='', thread_id=thread.thread_id, source_thread_id=thread.thread_id, now=900,
            schedule={'kind': 'every', 'every_seconds': 3600, 'anchor_at': 1000, 'timezone': 'UTC'},
            delivery={'mode': 'none'}, execution_target=target))
        yield agent
    finally:
        agent.scheduler_service.monitor_pool.shutdown()
        # 巡检回执写进本户网关库；用完关掉这条连接，别让它留到下一个用例
        kept_files.close_connections(gateway_paths(agent).root, scope="gateway")


def _enqueue(owner):
    runtime = BackgroundMainAgentRuntime(agent=owner, store=owner.conversation_store, channels=owner.delivery_service)
    scheduler = BackgroundMainAgentScheduler({'runtime': runtime, 'store': runtime.store,
                                             'scheduler_service': owner.scheduler_service})
    owner.scheduler_service.enqueue_ready_runs(now=1031)
    run, = owner.scheduler_repository.queued_runs(now=1031)
    return scheduler, run['run_id']


def test_script_start_and_result_keep_distinct_checkpoints(owner, monkeypatch):
    repo = owner.scheduler_repository
    scheduler, key = _enqueue(owner)
    writes, terminal_writes = [], []
    original = repo._write_store_unlocked

    def observe(store, admission, **kwargs):
        original(store, admission, **kwargs)
        current = store['runs'].get(key)
        prepared = kwargs.get('prepared')
        reused = prepared is not None and prepared.data == repo.store_path.read_bytes()
        if current and (current.get('target_start') or {}).get('phase') == 'started':
            writes.append((current.get('model_call_count'), 'target_outcome' in current,
                           'structured_result' in current, reused))
        if any(row['run_id'] == key for row in kwargs.get('history_records') or ()):
            terminal_writes.append(reused)

    monkeypatch.setattr(repo, '_write_store_unlocked', observe)
    scheduler.tick(now=1032)
    scheduler.tick(now=1033)
    history, errors = repo.history()
    assert not errors and len(history) == 1 and not repo.get_active_run(key)
    row = history[0]
    assert (row['run_id'], row['status'], row['model_call_count']) == (key, 'done', 0)
    assert row['target_outcome']['status'] == 'succeeded'
    assert owner.backend.prompts == [] and owner.delivery_service.attempts == []
    assert row['structured_result']['output_data'] == {'version': 'script-output.v1', 'n': 2, 'eager_log': False}
    assert writes == [(None, False, False, True), (0, True, True, True)]
    assert terminal_writes == [True]


def test_saved_result_survives_local_receipt_retry_without_reexecuting(owner, monkeypatch):
    from agent_py_agent.agent.scheduler import execution
    from agent_py_agent.agent.workflows import ScriptRunner

    repo = owner.scheduler_repository
    scheduler, key = _enqueue(owner)
    commit = execution._commit_target_result
    run = ScriptRunner.run_script
    launches, attempts = [], []

    def observe(*args, **kwargs):
        launches.append(1)
        return run(*args, **kwargs)

    def interrupt_once(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError('synthetic receipt interruption')
        return commit(*args, **kwargs)

    monkeypatch.setattr(ScriptRunner, 'run_script', observe)
    monkeypatch.setattr(execution, '_commit_target_result', interrupt_once)
    with pytest.raises(OSError, match='synthetic receipt interruption'):
        scheduler.tick(now=1032)
    saved = repo.get_active_run(key)
    assert saved['target_outcome']['delivery_error_type'] == 'OSError'
    assert saved['model_call_count'] == 0 and saved['structured_result']['output_data']['n'] == 2
    scheduler.tick(now=1033)
    assert len(attempts) == 1
    scheduler.tick(now=1071)
    history, errors = repo.history()
    assert not errors and len(history) == 1 and history[0]['status'] == 'done'
    assert history[0]['model_call_count'] == 0 and history[0]['structured_result'] == saved['structured_result']
    assert len(launches) == 1 and len(attempts) == 2
    assert owner.backend.prompts == [] and owner.delivery_service.attempts == []


def test_result_rejects_stale_claim_and_never_partially_saves_usage(owner):
    repo = owner.scheduler_repository
    run, = repo.reserve_due_runs(now=1000)
    key = run['run_id']
    claim = repo.claim_run(key, lease_seconds=120, now=1001)['claim_id']
    repo.mark_run_running(key, claim, now=1002)
    assert repo.heartbeat_run(key, claim, lease_seconds=300, now=1003)
    due = repo.due_index.next_due_at(repo.due_owner)
    old = repo.store_path.read_bytes()
    outcome = {'schema': 'scheduler.target-outcome.v1', 'status': 'succeeded',
               'run_id': key, 'response': '{}', 'error_code': ''}
    with pytest.raises(SchedulerConflictError):
        repo.record_rule_result(key, 'old', {}, target_outcome=outcome, model_call_count=0)
    for invalid in (True, -1, 0.5):
        with pytest.raises(ValueError):
            repo.record_rule_result(key, claim, {}, target_outcome=outcome, model_call_count=invalid)
    with pytest.raises(ValueError):
        repo.record_rule_result(key, claim, {'bad': float('nan')}, target_outcome=outcome, model_call_count=0)
    assert repo.store_path.read_bytes() == old
    repo.record_rule_result(key, claim, {'n': 3}, target_outcome=outcome, model_call_count=0)
    current = repo.get_active_run(key)
    assert current['claim_expires_at'] == 1303
    assert current['target_outcome'] == outcome and current['model_call_count'] == 0
    assert current['structured_result'] == {'n': 3}
    assert repo.due_index.next_due_at(repo.due_owner) == due
    # 后续修复轮记非零消耗，再补投递错误不能把消耗重置为零。
    repo.record_target_usage(key, claim, 2)
    repo.record_rule_result(key, claim, {'n': 3}, target_outcome={**outcome, 'delivery_error_type': 'OSError'})
    assert repo.get_active_run(key)['model_call_count'] == 2


def test_nested_redaction_still_uses_the_shared_filter():
    assert redact_bearer_values({'nested': ['safe', 'Bearer example']}) == {'nested': ['safe', 'Bearer <redacted>']}


def test_warm_script_reserves_claim_clock_at_most_three_times(owner, monkeypatch):
    from agent_py_agent.agent.io import sqlite_pool

    repo = owner.scheduler_repository
    scheduler, _ = _enqueue(owner)
    reservations = []
    reserve = sqlite_pool._CAPACITY.reserve

    def count(ticket, *args, **kwargs):
        if ticket.database == repo._claim_clock.path:
            reservations.append(ticket.lane)
        return reserve(ticket, *args, **kwargs)

    monkeypatch.setattr(sqlite_pool._CAPACITY, 'reserve', count)
    for index in range(6):
        reservations.clear()
        now = 1031 + index * 3600
        if index:
            owner.scheduler_service.enqueue_ready_runs(now=now)
        for step in range(4):
            scheduler.tick(now=now + 1 + step)
        history, errors = repo.history()
        assert not errors and len(history) == index + 1
        assert all(row['status'] == 'done' for row in history)
        if index >= 3:
            assert len(reservations) <= 3, (index, len(reservations))


def test_second_process_heartbeat_visible_between_reads(owner):
    import sqlite3
    import subprocess
    import sys
    from contextlib import closing

    from agent_py_agent.agent.io.sqlite_scope import sqlite_owner_lane

    repo = owner.scheduler_repository
    run, = repo.reserve_due_runs(now=1000)
    key = run['run_id']
    claim = repo.claim_run(key, lease_seconds=30, now=1001)['claim_id']
    repo.mark_run_running(key, claim, now=1001)
    repo.record_target_start(key, claim, run['execution_target'], 'read_only', 'run')
    source = repo.store_path.read_bytes()
    with closing(sqlite3.connect(repo._claim_clock.path)) as keeper:
        assert keeper.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        main_file = repo._claim_clock.path.read_bytes()
        with sqlite_owner_lane(repo.root):
            assert repo.get_active_run(key)['claim_expires_at'] == 1031
            subprocess.run([
                sys.executable, '-X', 'gil=0', '-c',
                "import sys\n"
                "from agent_py_agent.agent.scheduler.repository import SchedulerRepository\n"
                "root, provider, kind, owner, key, claim = sys.argv[1:]\n"
                "repo = SchedulerRepository(root, owner_provider=provider, owner_kind=kind, owner_id=owner)\n"
                "assert repo.heartbeat_run(key, claim, lease_seconds=90, now=1002)\n",
                str(repo.root), repo.owner['provider'], repo.owner['kind'], repo.owner['id'], key, claim,
            ], check=True)
            assert repo.store_path.read_bytes() == source and repo._claim_clock.path.read_bytes() == main_file
            # 同一步里还是刚看过的到期时间。收回运行在写事务里重看，不会把续过租的收走。
            assert repo.recover_interrupted_executions(now=1050) == []
        updated = repo.get_active_run(key)  # 下一步就看得到
        assert (updated['status'], updated['claim_id'], updated['claim_expires_at'], updated['updated_at']) == (
            'running', claim, 1092, 1002)
