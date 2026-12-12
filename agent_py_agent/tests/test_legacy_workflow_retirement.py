"""旧定义、未结运行和监控引用只读保留。两种 owner 使用相同的持久化格式。"""
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.workflow_store import WorkflowStore
from agent_py_agent.agent.gateway_parts.schedule_control import (
    _monitor_detail,
    settle_monitor_occurrence,
)
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
    SchedulerRepositoryError,
)
from agent_py_agent.agent.workflows.run_summary_index import RunSummaryIndex


@pytest.fixture(params=[('local', 'main', 'main'), ('feishu', 'user', 'ou_retired')])
def legacy(tmp_path, request):
    provider, kind, owner = request.param
    home = tmp_path / provider / owner
    repo = SchedulerRepository(home / 'scheduler', owner_provider=provider, owner_kind=kind, owner_id=owner)
    schedule = {'kind': 'every', 'every_seconds': 600, 'timezone': 'UTC', 'anchor_at': 1000}
    request = SchedulerJobCreateRequest(name='合成监控', prompt='核对', thread_id='thread',
                                        schedule=schedule, now=1000)
    live = repo.create_job(request)[0]
    rule = {'id': 'step', 'name': '合成规则', 'use_llm': True, 'prompt': '核对', 'schedule': schedule}
    composite = repo.create_job(SchedulerJobCreateRequest(name='合成规则', prompt='核对', thread_id='thread',
                                                         schedule=schedule, now=1000, rules=[rule]))[0]
    store = json.loads(repo.store_path.read_text())
    jobs = store['jobs']
    template = jobs.pop(composite['job_id'])
    refs = [{'kind': 'workflow', 'id': 'flow-0'}]
    for n in range(96):
        deleted = n >= 63
        i = n - 63 if deleted else n
        direct = 6 if deleted else 2
        item = deepcopy(template if direct <= i < direct + 5 else jobs[live['job_id']])
        item.update(job_id=f'job_{n:032x}', alias=str(1000+n), status='deleted' if deleted else 'paused',
                    deleted_at=1010 if deleted else 0, paused_at=1010)
        if 'rules' in item:
            item['rule_uses'] = {'step': refs}
        if i < direct:
            item['execution_target'] = {'kind': 'workflow', 'asset_id': 'flow-0', 'pinned_version': 1}
        if i >= (2 if deleted else 3):
            item['uses'] = refs
        if deleted and i < 16:
            item['attention'] = {'uncertain': [{'at': 1000, 'workflow_run_id': f'old-{n}',
                                                'scheduler_run_id': f'round-{n}'}]}
        jobs[item['job_id']] = item
    repo.store_path.write_text(json.dumps(store))
    return repo, home, live


def test_no_resume_or_dispatch(legacy):
    repo, home, live = legacy
    before = repo.store_path.read_bytes()
    rows, errors = repo.list_jobs(include_deleted=True)
    assert not errors and len(rows) == 97
    for row in rows:
        if row['status'] != 'paused':
            continue
        with pytest.raises(SchedulerRepositoryError, match='旧工作流引擎已退役.*固定脚本.*监控') as exc:
            repo.resume_job(row['job_id'], expected_version=row['version'], now=1020)
        assert exc.value.error_code == 'SCHEDULER_WORKFLOW_RETIRED'
        with pytest.raises(SchedulerRepositoryError, match='旧工作流引擎已退役'):
            repo.reserve_manual_run(row['job_id'], now=1020)
    assert repo.store_path.read_bytes() == before
    assert [r['job_id'] for r in repo.reserve_due_runs(now=live['next_run_at'])] == [live['job_id']]
    assert repo.reserve_due_runs(now=live['next_run_at']) == []


def test_disabled_steps_and_open_runs(legacy):
    repo, home, live = legacy
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=home), scheduler_repository=repo)
    for n in range(172):
        path = home / 'workflows' / f'flow-{n}' / 'workflow.json'
        path.parent.mkdir(parents=True)
        definition = AssetDescriptor(f'flow-{n}', 'workflow', f'合成流程{n}', enabled=n < 166).to_dict()
        path.write_text(json.dumps(dict(definition, steps=[
            {'step_id': 'read', 'mode': 'script', 'name': '合成步骤', 'script_id': 'source'}])))
    summary = RunSummaryIndex(home)
    with summary.connection() as db:
        db.executemany("INSERT INTO summary_runs(kind,asset_id,generation,run_id) VALUES ('workflow',?,'',?)",
                       ((f'flow-{i%172}', f'old-{i}') for i in range(1057)))
    originals = {}
    for i in range(84):
        path = home / 'data' / 'workflow_runs' / f'old-{i}' / 'run.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({'workflow_run_id': f'old-{i}', 'workflow_id': f'flow-{i%61}',
                                    'status': 'paused_for_resume' if i < 35 else 'failed'}))
        originals[path] = path.read_bytes()
    assert len(WorkflowStore(home).list_workflows()) == 172
    row = repo.get_job(f'job_{5:032x}')
    text, _ = _monitor_detail(agent, repo, row)
    assert '旧工作流引擎已退役' in text and '合成步骤' in text
    attention = {'uncertain': [{'at': 1000, 'workflow_run_id': 'old-1', 'scheduler_run_id': 'round'}]}
    repo.update_job_attention(row['job_id'], lambda current: dict(current, attention=attention))
    row = repo.get_job(row['job_id'])
    redo = settle_monitor_occurrence(agent, repo, row, 'redo', None)
    assert not redo['ok'] and '固定脚本' in redo['text']
    assert settle_monitor_occurrence(agent, repo, row, 'done', None)['ok']
    assert repo.get_job(row['job_id'])['attention']['uncertain'][0]['decision'] == 'confirm_done'
    assert all(path.read_bytes() == content for path, content in originals.items())
    with summary.connection() as db:
        assert db.execute("SELECT count(*) FROM summary_runs WHERE kind='workflow'").fetchone()[0] == 1057
