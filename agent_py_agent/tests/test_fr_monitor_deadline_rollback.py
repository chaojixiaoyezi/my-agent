"""Rollback contract: graceful old refusal is safe; a visible definition must survive normal old edits.

Only synthetic ledgers, archived repository components and fixed callbacks. No installed service.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import uuid
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

REPO = Path(__file__).resolve().parents[2]
BASE = '20f2721dcfce37ba3febea9417fa69022aacfae5'
INTRANET = '155d6e71a514093a82a6c9c988487b53176a606f'
LEGACY = '3db9d1300851c18e5ef0d3d45e9e5d9f801b3d1c'
OWNERS = ('local/main', 'providers/feishu/users/ou_deadline_fixture')
SIDE, FIELD = 'definition_run_timeouts_v1', 'run_timeout_seconds'
SOURCES = ('agent_py_agent/__init__.py', 'agent_py_agent/agent', 'agent_py_agent/config',
           'agent_py_agent/cli', 'agent_py_agent/prompts', 'agent_py_agent/runtime_sdk.py')


def _archive(directory, ref):
    external = os.environ.get('MY_AGENT_B2_LEGACY_EXPORT') if ref == LEGACY else None
    if ref == LEGACY and (not external or not Path(external).is_dir()):
        pytest.skip('set MY_AGENT_B2_LEGACY_EXPORT to the exact 1117 export')
    if not shutil.which('git'):
        pytest.skip('offline Git archive unavailable')
    git = ['git', '-c', 'protocol.allow=never']
    env = {**os.environ, 'GIT_NO_LAZY_FETCH': '1'}
    if subprocess.run([*git, 'cat-file', '-e', ref + '^{commit}'], cwd=REPO, env=env,
                      capture_output=True, timeout=20).returncode:
        pytest.skip('offline Git history unavailable for ' + ref)
    data = subprocess.check_output([*git, 'archive', ref, '--', *SOURCES], cwd=REPO, env=env, timeout=60)
    root = directory / ref
    root.mkdir()
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:') as tf:
        for member in tf:
            name = Path(member.name)
            assert not name.is_absolute() and '..' not in name.parts
            path = root / name
            if member.isdir():
                path.mkdir(parents=True, exist_ok=True)
                continue
            assert member.isfile()
            content = tf.extractfile(member).read()
            if external:
                source = Path(external).resolve(strict=True) / name
                assert source.resolve(strict=True) == source and source.is_file()
                supplied = source.read_bytes()
                assert supplied == content, name
                content = supplied
            with path.open('xb') as target:
                target.write(content)
    return root


@pytest.fixture(scope='module', params=(INTRANET, LEGACY), ids=('1208', '1117'))
def previous(tmp_path_factory, request):
    return _archive(tmp_path_factory.mktemp('old-monitor'), request.param)


@pytest.fixture(scope='module')
def base(tmp_path_factory):
    return _archive(tmp_path_factory.mktemp('base-monitor'), BASE)


def _repository(home, owner):
    from agent_py_agent.agent.scheduler.repository import SchedulerRepository
    from agent_py_agent.agent.user_space.owner_resolver import (
        owner_identity_from_owner_id,
        resolve_owner_home,
    )

    identity = owner_identity_from_owner_id(owner)
    resolved = resolve_owner_home(home, identity)
    assert resolved.home_dir == home / 'owners' / owner
    return SchedulerRepository(resolved.scheduler_dir, owner_provider=identity.provider,
                               owner_kind=identity.owner_kind, owner_id=identity.owner_id, default_timezone='UTC')


def _create(repo, *, policy=None, name='fixed', thread='thread_fixture', rules=None):
    from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest

    return repo.create_job(SchedulerJobCreateRequest(
        name=name, prompt='fixed receipt', thread_id=thread, source_task_id='fixture', skill_refs=[], now=900.,
        schedule={'kind': 'every', 'every_seconds': 600, 'anchor_at': 1000., 'timezone': 'UTC'},
        policy=policy, rules=rules, delivery={'mode': 'none'}))[0]


def _disk(repo):
    return json.loads(repo.store_path.read_bytes())


def _put(repo, data):
    repo.store_path.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':')) + '\n')


def _start_one(repo, job):
    due = float(job['next_run_at'])
    run, = repo.reserve_due_runs(now=due)
    assert run['job_id'] == job['job_id'] and run['trigger'] == 'due'
    at = max(due, run['dispatch_after']) + 1
    claim = repo.claim_run(run['run_id'], lease_seconds=30, now=at)
    repo.mark_run_running(run['run_id'], claim['claim_id'], now=at+1)
    return repo.get_active_run(run['run_id'])


def _rule_specs(keys, *, budgets=False):
    return [{'id': key, 'name': key, 'use_llm': True, 'prompt': 'fixed receipt',
             'schedule': {'kind': 'every', 'every_seconds': 600, 'anchor_at': 1000., 'timezone': 'UTC'},
             'policy': {FIELD: 7 if key == 'one' else 19} if budgets else {}} for key in keys]


def _edit_rules(repo, job, keys, now):
    return repo.update_job(job['job_id'], patch={'rules': _rule_specs(keys)},
                           expected_version=job['version'], now=now)


def _worker(repo, mode):
    if mode.startswith('default-'):
        with patch('time.time', return_value=901.), patch('uuid.uuid4', return_value=uuid.UUID(int=17)):
            _create(repo, policy={FIELD: 0} if mode == 'default-zero' else None)
        return repo.store_path.read_text()

    before = repo.store_path.read_bytes()
    jobs, errors = repo.list_jobs()
    assert repo.store_path.read_bytes() == before
    if not jobs:
        return {'listed': 0, 'errors': errors}
    assert not errors
    if mode == 'shape':
        assert {j['name'] for j in jobs} == {'compound', 'scalar'}
        for j in jobs:
            keys = ['two'] if j['name'] == 'compound' else ['rule1', 'new']
            _edit_rules(repo, j, keys, 910.)
        return {'listed': 2, 'errors': []}
    job, = jobs
    if mode == 'replace':
        old_gen = next(r['definition_generation'] for r in job['rules'] if r['id'] == 'one')
        partial = _edit_rules(repo, job, ['two'], 910.)
        assert [r['id'] for r in partial['rules']] == ['two']
        rebuilt = _edit_rules(repo, partial, ['one', 'two'], 920.)
        new_gen = next(r['definition_generation'] for r in rebuilt['rules'] if r['id'] == 'one')
        assert new_gen > old_gen
        return {'listed': 1, 'errors': [], 'new_incarnation': True}
    assert mode == 'constant' and FIELD not in job['policy']
    from agent_py_agent.agent.scheduler.repository import SchedulerRunFinish
    renamed = repo.update_job(job['job_id'], patch={'name': 'old rename'}, expected_version=job['version'], now=902.)
    run = _start_one(repo, renamed)
    assert not run.get(FIELD) and not run.get('run_deadline_at')
    calls = []

    def constant(row):
        assert row['prompt'] == 'fixed receipt' and row['delivery']['mode'] == 'none'
        calls.append(row['run_id'])
        return 'fixed receipt'

    result = repo.finish_run(run['run_id'], run['claim_id'],
                             SchedulerRunFinish(status='done', response=constant(run), now=run['started_at']+1))
    assert calls == [run['run_id']] and result['status'] == 'done' and result['response'] == 'fixed receipt'
    assert repo.get_job(job['job_id'])['run_count'] == 1
    return {'listed': 1, 'errors': [], 'fixed_callbacks': 1, 'terminal': 'done'}


def _child(source, home, owner, mode):
    scratch = home.parent / 'scratch'
    scratch.mkdir(exist_ok=True)
    env = {'PATH': os.defpath, 'LC_ALL':'C', 'HOME': str(scratch), 'MY_AGENT_HOME': str(home),
           'TMPDIR': str(scratch), 'PYTHONPATH': str(source), 'PYTHONDONTWRITEBYTECODE': '1'}
    out = subprocess.run([sys.executable, '-B', '-X', 'gil=0', str(Path(__file__).resolve()), str(source), owner, mode],
                         cwd=source, env=env, capture_output=True, text=True, timeout=40)
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def _budget_stop(repo, conv, job, monkeypatch):
    from agent_py_agent.agent.scheduler import watchdog
    from agent_py_agent.agent.scheduler.active_run_closeout import RoundSupervision

    run = _start_one(repo, job)
    rid, deadline = run['run_id'], run['started_at'] + 90
    assert run[FIELD] == 90 and run['run_deadline_at'] == deadline
    conv.tasks.bind({'thread_id':run['thread_id'], 'task_id':rid, 'status':'active',
                     'cancellation_scope':'detached', 'now':run['started_at']})
    stopped = []

    def stop(marked):
        assert marked['run_id'] == rid and marked['cancel_reason'] == watchdog.RUN_BUDGET_CODE
        stopped.append(rid)
        return {'status':'stopped'}  # no process was launched by this component fixture

    service = SimpleNamespace(conversation_store=conv, cancellation_handler=stop, pending_run_wake=lambda _: None)
    supervisor = RoundSupervision(SimpleNamespace(
        scheduler_repository=repo, conversation_store=conv, scheduler_service=service,
        subagents=SimpleNamespace(creation_guard=lambda **_: nullcontext()), subagent_runs_for_request=lambda *_, **__: []))
    assert not watchdog.budget_expired(run, deadline - 1)
    monkeypatch.setattr('time.time', lambda: deadline)
    assert supervisor._check(run, deadline)
    assert stopped == [rid] and conv.tasks.load(rid).status == 'cancelled' and repo.get_active_run(rid) is None
    terminal = next(r for r in repo.history(job_id=job['job_id'])[0] if r['run_id'] == rid)
    assert terminal['ended_at'] == deadline and terminal['cancel_reason'] == watchdog.RUN_BUDGET_CODE
    assert terminal['reexecutable'] is False


def _seed_shapes(repo):
    a = _create(repo, name='compound', rules=_rule_specs(['one', 'two'], budgets=True))
    b = _create(repo, name='scalar', policy={FIELD: 90})
    return a['job_id'], b['job_id']


def _side_fixture(repo):
    """Construct only this test's proposed shape; the production writer is never patched."""
    data = _disk(repo)
    for row in data['jobs'].values():
        views = {r['id']: r for r in row['rules']} if row.get('rules') else {'': row}
        values = {}
        for key, view in views.items():
            if limit := view['policy'].pop(FIELD, None):
                values[key] = limit
        if values:
            assert SIDE not in row
            row[SIDE] = values
        assert row[SIDE]
    _put(repo, data)


def _limits(job):
    return {r['id']: r.get('policy', {}).get(FIELD) for r in job['rules']}


def _old_missed(result, repo, before):
    assert result == {'listed': 0, 'errors': ['SCHEDULER_JOB_INVALID']}
    assert repo.store_path.read_bytes() == before


@pytest.mark.parametrize('owner', OWNERS)
def test_real_writer_keeps_the_original_deadline_when_old_runs_or_declines(tmp_path, previous, owner, monkeypatch):
    from agent_py_agent.agent.conversation.store import ConversationStore

    home = tmp_path / 'app'
    repo = _repository(home, owner)
    conv = ConversationStore(tmp_path / 'conversations')
    thread = conv.threads.get_or_create({'canonical_user_id':'test', 'channel':'tui' if owner == 'local/main' else 'feishu',
                                        'channel_conversation_id':'fixture', 'channel_user_id':'test', 'now':900.})
    job = _create(repo, policy={FIELD:90}, thread=thread.thread_id)
    before = repo.store_path.read_bytes()
    result = _child(previous, home, owner, 'constant')
    if not result['listed']:
        _old_missed(result, repo, before)
    else:
        assert result == {'listed': 1, 'errors': [], 'fixed_callbacks': 1, 'terminal': 'done'}
    current = _repository(home, owner)
    saved = current.get_job(job['job_id'])
    assert saved['policy'][FIELD] == 90 and SIDE not in saved
    _budget_stop(current, conv, saved, monkeypatch)


@pytest.mark.parametrize('owner', OWNERS)
def test_real_writer_cannot_hide_jobs_after_an_ordinary_old_edit(tmp_path, previous, owner):
    home = tmp_path / 'app'
    repo = _repository(home, owner)
    compound, single = _seed_shapes(repo)
    before = repo.store_path.read_bytes()
    result = _child(previous, home, owner, 'shape')
    latest = _repository(home, owner)
    jobs, errors = latest.list_jobs()
    assert not errors and len(jobs) == 2, 'a normal old edit cannot quarantine the surviving definitions'
    if not result['listed']:
        _old_missed(result, repo, before)
        assert _limits(latest.get_job(compound)) == {'one': 7, 'two': 19}
        assert latest.get_job(single)['policy'][FIELD] == 90
    else:
        assert result == {'listed': 2, 'errors': []}
        assert _limits(latest.get_job(compound)) == {'two': 19}
        assert _limits(latest.get_job(single))['new'] is None  # never assign the old single deadline by position


@pytest.mark.parametrize('owner', OWNERS)
def test_real_writer_cannot_give_a_retired_rules_deadline_to_its_replacement(tmp_path, previous, owner):
    home = tmp_path / 'app'
    repo = _repository(home, owner)
    job = _create(repo, rules=_rule_specs(['one', 'two'], budgets=True))
    before = repo.store_path.read_bytes()
    result = _child(previous, home, owner, 'replace')
    current = _repository(home, owner).get_job(job['job_id'])
    if not result['listed']:
        _old_missed(result, repo, before)
        assert _limits(current) == {'one': 7, 'two': 19}
    else:
        assert result == {'listed': 1, 'errors': [], 'new_incarnation': True}
        assert _limits(current) == {'one': None, 'two': 19}, 'same string ID is not the same incarnation'


@pytest.mark.parametrize('owner', OWNERS)
def test_fixture_only_old_rename_and_single_fixed_callback_keep_side_value(tmp_path, previous, owner):
    home = tmp_path / 'app'
    repo = _repository(home, owner)
    job = _create(repo, policy={FIELD: 90})
    _side_fixture(repo)
    assert _child(previous, home, owner, 'constant') == {'listed': 1, 'errors': [], 'fixed_callbacks': 1, 'terminal': 'done'}
    row = _disk(repo)['jobs'][job['job_id']]
    assert row[SIDE] == {'': 90} and FIELD not in row['policy']


@pytest.mark.parametrize('owner', OWNERS)
def test_fixture_only_old_edits_retain_keys_that_no_longer_name_a_definition(tmp_path, previous, owner):
    home = tmp_path / 'app'
    repo = _repository(home, owner)
    compound, single = _seed_shapes(repo)
    _side_fixture(repo)
    assert _child(previous, home, owner, 'shape') == {'listed': 2, 'errors': []}
    rows = _disk(repo)['jobs']
    assert [r['id'] for r in rows[compound]['rules']] == ['two']
    assert rows[compound][SIDE] == {'one': 7, 'two': 19}
    assert [r['id'] for r in rows[single]['rules']] == ['rule1', 'new']
    assert rows[single][SIDE] == {'': 90}
    assert rows[single]['migration']['from'] == 'scheduler_job.v1'


@pytest.mark.parametrize('owner', OWNERS)
def test_default_ledger_bytes_match_base(tmp_path, base, owner):
    old = _child(base, tmp_path/'base', owner, 'default-none')
    assert old == _child(REPO, tmp_path/'without', owner, 'default-none')
    assert old == _child(REPO, tmp_path/'zero', owner, 'default-zero')


if __name__ == '__main__':
    origin, who, mode = sys.argv[1:]
    value = _worker(_repository(Path(os.environ['MY_AGENT_HOME']), who), mode)
    for name, module in tuple(sys.modules.items()):
        path = getattr(module, '__file__', None)
        if path and (name == 'agent_py_agent' or name.startswith('agent_py_agent.')):
            assert Path(path).resolve().is_relative_to(Path(origin)), name
    print(json.dumps(value))
