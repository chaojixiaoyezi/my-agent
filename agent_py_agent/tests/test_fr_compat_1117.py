"""Offline storage readers, not a service or installer. No script or monitor is dispatched."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import sysconfig
import time
import venv
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
OLD = '3db9d1300851c18e5ef0d3d45e9e5d9f801b3d1c'
OWNERS = ('local/main', 'providers/feishu/users/ou_compat_fixture')
OLD_TEXT = 'needle old flat file ' + '橙' * 6500
NEW_TEXT = 'needle new bucket file ' + '蓝' * 6500
LARGE_RESULT = 'independent stored result ' + 'amber ' * 3000


@pytest.fixture(scope='module')
def old_source():
    configured = os.getenv('MY_AGENT_B2_LEGACY_EXPORT')
    if not configured:
        pytest.skip('set MY_AGENT_B2_LEGACY_EXPORT to an exact 1117 Git export')
    root = Path(configured).resolve(strict=True)
    # Do not rely on the directory name, version string or a single sample module.
    raw = subprocess.check_output(['git', '-c', 'protocol.allow=never', 'ls-tree', '-rz', OLD, '--', 'agent_py_agent'],
                                  cwd=REPO, env={**os.environ, 'GIT_NO_LAZY_FETCH': '1'})
    manifest = {}
    for item in raw.split(b'\0'):
        if item:
            header, path = item.split(b'\t')
            mode, kind, digest = header.split()
            assert kind == b'blob'
            manifest[os.fsdecode(path)] = mode, digest.decode()
    assert manifest and not (root / 'sitecustomize.py').exists() and not (root / 'usercustomize.py').exists()
    for name, (mode, expected) in manifest.items():
        path = root / name
        assert path.is_symlink() == (mode == b'120000')
        data = os.fsencode(os.readlink(path)) if path.is_symlink() else path.read_bytes()
        assert hashlib.sha1(b'blob %d\0' % len(data) + data, usedforsecurity=False).hexdigest() == expected, name
    assert all(str(path.relative_to(root)) in manifest for path in (root / 'agent_py_agent').rglob('*')
               if path.is_file() and path.suffix in ('.py', '.so', '.pyd', '.pyc'))
    return root


def _child(source, action, base, owner, facts, *, executable=None):
    base = base.resolve()
    scratch = base.parent / 'system'
    scratch.mkdir(exist_ok=True)
    env = {'PATH': os.defpath, 'LC_ALL': 'C', 'HOME': str(scratch), 'MY_AGENT_HOME': str(base),
           'TMPDIR': str(scratch), 'PYTHONPATH': os.pathsep.join((str(source), sysconfig.get_path('purelib'),
                                                              sysconfig.get_path('platlib'))),
           'PYTHONDONTWRITEBYTECODE': '1',
           'GIT_NO_LAZY_FETCH': '1'}
    r = subprocess.run([str(executable or sys.executable), '-B', '-X', 'gil=0', str(Path(__file__).resolve()), str(source),
                        action, str(base), owner], input=json.dumps(facts), cwd=source,
                       env=env, text=True, capture_output=True, timeout=120)
    assert r.returncode == 0, r.stderr[-3500:] + r.stdout[-400:]
    return json.loads(r.stdout.strip().splitlines()[-1])


def _stores(base, owner):
    from agent_py_agent.agent.adapter.delivery import GatewayReplyDeliveryStore, PendingGatewayReply
    from agent_py_agent.agent.assets.script_store import ScriptStore
    from agent_py_agent.agent.conversation.store import ConversationStore
    from agent_py_agent.agent.local_storage import LocalStore
    from agent_py_agent.agent.memory_store.jsonl import JsonlMemory
    from agent_py_agent.agent.scheduler.repository import SchedulerRepository
    from agent_py_agent.agent.user_space.owner_resolver import (
        owner_identity_from_owner_id,
        resolve_owner_home,
    )

    identity = owner_identity_from_owner_id(owner)
    home = resolve_owner_home(base, identity)
    assert home.home_dir == base / 'owners' / owner
    home.home_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    ws = home.home_dir / 'workspace/runtime/workspaces/fixture'
    return SimpleNamespace(home=home, ws=ws, local=LocalStore(ws / 'local_store/local.db'),
        conv=ConversationStore(ws / 'conversations', compact_root=home.compact_dir),
        memory=JsonlMemory(home.long_term_jsonl, ops_path=home.memory_ops_jsonl),
        scripts=ScriptStore(home.home_dir), deliveries=GatewayReplyDeliveryStore(home.data_dir / 'channel-delivery'),
        envelope=PendingGatewayReply('synthetic-terminal', identity.provider, 'fixture-recipient', 'msg-fiction'),
        scheduler=SchedulerRepository(home.scheduler_dir, owner_provider=identity.provider, owner_kind=identity.owner_kind,
                                      owner_id=identity.owner_id, default_timezone='UTC'))


def _note(s, key, body):
    s.local.upsert_record(record_id=key, title=key, content=body, source_type='note', source_id=key)


def _job(s, tid, name, *, policy=None):
    from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest

    return s.scheduler.create_job(SchedulerJobCreateRequest(name=name, prompt='fixture only', thread_id=tid,
        source_task_id='fixture-task', skill_refs=[], now=900.0,
        schedule={'kind': 'every', 'every_seconds': 60, 'anchor_at': 1000.0, 'timezone': 'UTC'},
        policy=policy, delivery={'mode': 'none'}))[0]


def _drain(s):
    for _ in range(100):
        if s.scheduler.maintain_history_index().get('complete'):
            return
    raise AssertionError('history index not ready')


def _seed(s, owner):
    from agent_py_agent.agent.assets.descriptor import AssetDescriptor
    from agent_py_agent.agent.local_storage.schema import _local_schema_fingerprint
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
    from agent_py_agent.agent.scheduler.repository import SchedulerRunFinish

    tid = s.conv.threads.create(canonical_user_id=owner, title='old fixture').thread_id
    msg = s.conv.messages.append({'thread_id': tid, 'role': 'user', 'content': 'old message'})
    s.conv.tasks.bind({'thread_id': tid, 'task_id': 'fixture-task', 'status': 'completed',
                       'session_id': 'fixture-task', 'title': 'closed fixture'})
    m = s.memory.add('user', 'old durable memory')
    # Serialized by the old descriptor, disabled, deliberately NO executable, registration or permission grant.
    doc = AssetDescriptor(id='fixture-inert', kind='script', name='fixture-inert', enabled=False).to_dict()
    path = s.home.home_dir / 'scripts/fixture-inert/script.json'
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(doc | {'entrypoint': 'not-an-executable.txt', 'interpreter': 'none',
                                     'timeout_seconds': 1}))
    _note(s, 'old', OLD_TEXT)
    chain = RuntimeRepository(s.home.home_dir / 'runtime.db').record_run_creation(owner_id=owner, goal='fixture',
        conversation_task_id='fixture-task', thread_id=tid, run_id='fixture-round', role='assistant')
    job = _job(s, tid, 'ordinary')
    ids = []
    for at in (1000., 1060.):
        # Ledger reservation and bookkeeping only, not the monitor executor.
        run, = s.scheduler.reserve_due_runs(now=at)
        claim = s.scheduler.claim_run(run['run_id'], lease_seconds=30, now=at+1)
        s.scheduler.mark_run_running(run['run_id'], claim['claim_id'], now=at+2)
        s.scheduler.finish_run(run['run_id'], claim['claim_id'], SchedulerRunFinish(status='done', now=at+3))
        ids.append(run['run_id'])
    _drain(s)
    assert s.deliveries.put_if_absent(s.envelope)[1]
    s.deliveries.mark_sent(s.envelope)  # Synthetic terminal receipt; no API, transport or worker.
    return dict(thread=tid, msg=msg.message_id, memory=m.entry_id, job=job['job_id'], runs=ids,
                attempt=chain['attempt_id'], fingerprint=_local_schema_fingerprint(True))


def _observe(s, f, owner, *, has_new, wrote_old=False):
    assert {t.thread_id for t in s.conv.threads.list()} == {f['thread']}
    thread = s.conv.threads.require(f['thread'])
    assert 'fixture-task' in thread.task_ids and 'fixture-task' not in thread.active_task_ids
    assert s.conv.tasks.load('fixture-task').status == 'completed'
    tasks, errors = s.conv.tasks.list_report(f['thread'])
    assert not errors and [(t.task_id, t.status) for t in tasks] == [('fixture-task', 'completed')]
    messages = s.conv.messages.recent(f['thread'], limit=12)
    assert [(m.message_id, m.content) for m in messages] == (
        [(f['msg'], 'old message')] + ([(f['head_msg'], 'head message')] if has_new else [])
        + ([(f['between'], 'between releases')] if wrote_old else []))
    assert [m.entry_id for m in s.memory.all() if m.content == 'old durable memory'] == [f['memory']]
    assert [(row['id'], row['enabled']) for row in s.scripts.list_scripts()] == [('fixture-inert', False)]
    rows, errors = s.scheduler.list_jobs()
    assert not errors and {j['job_id'] for j in rows} == {f['job']}, errors
    assert s.scheduler.get_job(f['job'])['run_count'] == 2
    _drain(s)
    rows, errors = s.scheduler.history(limit=20)
    assert not errors and sorted((r['run_id'], r['status']) for r in rows) == sorted((rid, 'done') for rid in f['runs'])
    assert not s.scheduler.waiting_runs()[0] and all(s.scheduler.get_active_run(rid) is None for rid in f['runs'])
    receipt = s.deliveries.terminal_receipt(s.envelope.stable_id)
    assert receipt['request_id'] == s.envelope.request_id and receipt['sent_at'] > 0
    assert receipt.get('disposition', 'sent') == 'sent' and s.deliveries.was_sent(s.envelope.stable_id)
    assert s.deliveries.put_if_absent(s.envelope) == (None, False) and not s.deliveries.pending()
    expected = {'old': OLD_TEXT} | ({'new': NEW_TEXT} if has_new else {}) | ({'between': 'needle between'} if wrote_old else {})
    assert s.local.fts_available
    assert {k: s.local.get_record(k).content for k in expected} == expected
    assert {r.id for r in s.local.search('needle', limit=10)} == set(expected)
    if has_new:
        _operation(s, f, owner, replay=True)


def _operation(s, f, owner, *, replay):
    from agent_py_agent.agent.runtime_db.managed_operation_store import ManagedOperationStore
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
    from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
    from agent_py_agent.agent.tooling.tool_operation_coordinator import (
        ToolOperationExecutionRequest,
        execute_tool_operation,
    )

    calls = []
    def inert():
        assert not replay, 'an already-settled operation requested execution again'
        calls.append(1)
        return ToolHandlerOutcome('fixture', True, LARGE_RESULT, effect_source_ref='fixture-ref',
                                  result_envelope={'schema': 'fixture', 'n': 7})

    out = execute_tool_operation(ToolOperationExecutionRequest(store=ManagedOperationStore(
        RuntimeRepository(s.home.home_dir / 'runtime.db')), store_required=True, owner_id=owner, run_id='fixture-round',
        task_id='fixture-task', attempt_id=f['attempt'], operation_id='fixture-op', tool_name='fixture',
        args_hash='fixture-args', idempotency_key='fixture-key', idempotency_scope='operation',
        idempotency_namespace='fixture', timeout_seconds=10, redacted_input={'kind':'fixture'}, invoke=inert))
    assert out.ok and out.output == LARGE_RESULT and out.result_envelope['schema'] == 'fixture' and out.result_envelope['n'] == 7
    if replay:
        assert out.handler_executed is False
    row = ManagedOperationStore(RuntimeRepository(s.home.home_dir / 'runtime.db')).get_tool_operation(
        owner_id=owner, run_id='fixture-round', operation_id='fixture-op')
    assert row.result['redacted_input'] == {'kind':'fixture'} and row.result['output'] == LARGE_RESULT
    digest = hashlib.sha256(json.dumps(row.result['result_envelope'], sort_keys=True).encode()).hexdigest()
    if replay:
        assert digest == f['envelope_digest']
    else:
        f['envelope_digest'] = digest
    assert out.effect_source_ref == 'fixture-ref' and len(calls) == (0 if replay else 1)


def _head(s, base, owner, f):
    from agent_py_agent.agent.runtime_db.offline_generation_adoption import (
        adopt_offline_runtime_db_generations,
    )

    adoption = adopt_offline_runtime_db_generations(base)
    assert adoption['state'] == 'completed' and adoption['activation']['state'] == 'not_required', adoption
    assert any(row.get('owner') == owner for row in adoption['owners'])
    _observe(s, f, owner, has_new=False)
    msg = s.conv.messages.append({'thread_id': f['thread'], 'role': 'assistant', 'content': 'head message'})
    f = {**f, 'head_msg': msg.message_id}
    _note(s, 'new', NEW_TEXT)
    _operation(s, f, owner, replay=False)
    s.conv.gc_stale_ledger_records(owner_root=s.home.home_dir, max_items=32)
    _observe(s, f, owner, has_new=True)
    # The real flat converter takes matching, detached images with the SAME pending FTS rebuild.
    s.local.rebuild_fts_step(max_rows=1, max_ms=5000, start_new=True)
    with s.local._connection() as db:
        row = db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        assert row[0] == 0
    with closing(sqlite3.connect(s.home.home_dir / 'runtime.db')) as db:
        assert db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM tool_operation_result_blobs').fetchone()[0] == 1
    return f


def _convert(s, f):
    from agent_py_agent.agent.local_storage.fts_downgrade_flat import prepare_fts_1117_flat_step
    from agent_py_agent.cli.prepare_runtime_db_rollback import main

    for apply in (False, True):
        out = StringIO()
        with redirect_stdout(out):
            code = main(['--owner-home', str(s.home.home_dir), '--skip-gateway', *(['--apply'] if apply else [])])
        receipt = json.loads(out.getvalue())
        assert code == 0 and receipt['state'] == ('ready' if apply else 'preview'), receipt
        assert receipt['remaining'] == (0 if apply else 1) and receipt['converted'] == int(apply)
    for _ in range(80):
        receipt = prepare_fts_1117_flat_step(s.local, Path(f['source_fts']), f['fingerprint'], max_rows=1)
        assert receipt['status'] != 'blocked', receipt
        if receipt['ready']:
            break
    else:
        raise AssertionError('flat conversion not ready')
    with s.local._connection() as db:
        assert sorted(row[0] for row in db.execute('SELECT content_path FROM records')) == ['files/new.txt', 'files/old.txt']
    return f


def _export_refusal(base):
    from agent_py_agent.agent.common.installation_maintenance import _private_release_marker
    from agent_py_agent.cli.parser import main

    # Real, ordinary non-installed interpreter; never let this test run against any actual installation.
    assert Path(sys.executable).resolve().is_relative_to(base.parent / 'uninstalled')
    assert _private_release_marker() is None and not (Path(sys.prefix).parent / 'current').exists()
    cfg = base.parent / 'private-config.yaml'
    cfg.write_text('my_agent_home: ' + json.dumps(str(base)) + '\n')
    cfg.chmod(0o600)
    out = StringIO()
    with redirect_stdout(out):
        rc = main(['--config', str(cfg), 'storage', 'export-back', '--all', '--json'])
    rows = [json.loads(line) for line in out.getvalue().splitlines()]
    assert rc == 1 and len(rows) == 1 and rows[0]['gateway'] == 'unchanged'
    assert rows[0]['step'] == 'fast_stop' and rows[0]['reason'] == 'install_unverified', rows
    return {'refused': True}


def _locks(s, phase, f, owner):
    if phase == 'seed':
        tid = s.conv.threads.create(canonical_user_id=owner, title='old closed chat').thread_id
        row = s.conv.messages.append({'thread_id':tid,'role':'user','content':'keep'})
        stamp = time.time()
        claim = s.conv.claims.acquire({'thread_id':tid, 'reason':'fixture-chat', 'lease_seconds':30,'now':stamp})
        assert s.conv.claims.finish({'thread_id':tid,'claim_id':claim['claim_id'],'status':'finished','now':stamp+1})
        # A no-usage chat is legitimate; an existing empty usage directory is a settle precondition.
        s.conv.model_usage._path(tid).parent.mkdir(parents=True, exist_ok=True)
        return {'thread':tid,'message':row.message_id, 'stamp':stamp}
    tid = f['thread']
    path = s.conv.storage.background_claim_path(tid)
    hot = s.conv.storage.message_path(tid)
    lock = hot.with_name(hot.name+'.lock')
    lock2 = path.with_name(path.name+'.lock')
    if phase == 'retire':
        assert lock.is_file() and lock2.is_file() and path.is_file()
        cursor = {}
        for _ in range(64):
            scanned = s.conv.gc_stale_ledger_records(now=f['stamp']+7200, max_items=32,
                owner_root=s.home.home_dir,cursor=cursor)
            assert not scanned['errors'], scanned['errors']
            if scanned.get('scan_complete'):
                break
            cursor = scanned['cursor']
        assert not path.exists() and not lock.exists() and not lock2.exists()
    if phase == 'late':
        assert not path.exists() and not lock.exists()
        assert [r.message_id for r in s.conv.messages.recent(tid,limit=10)] == [f['message']]
        row = s.conv.messages.append({'thread_id':tid,'role':'user','content':'new old-writer message'})
        assert lock.is_file() and [r.message_id for r in s.conv.messages.recent(tid,limit=10)] == [f['message'],row.message_id]
    return f


def _worker(action, base, owner, f):
    if action == 'export-refusal':
        return _export_refusal(base)
    s = _stores(base, owner)
    if action.startswith('locks-'):
        return _locks(s, action.split('-')[1], f, owner)
    if action == 'seed':
        return _seed(s, owner)
    if action == 'upgrade':
        return _head(s, base, owner, f)
    if action == 'prepare':
        return _convert(s, f)
    if action == 'old-read-write':
        _observe(s, f, owner, has_new=True)
        msg = s.conv.messages.append({'thread_id': f['thread'], 'role':'user', 'content':'between releases'})
        _note(s, 'between', 'needle between')
        f = {**f, 'between':msg.message_id}
        _observe(s, f, owner, has_new=True, wrote_old=True)
        return f
    if action == 'again':
        _observe(s, f, owner, has_new=True, wrote_old=True)
        return f
    if action == 'new-policy':
        job = _job(s, 'non-running-fixture', 'bounded', policy={'run_timeout_seconds': 90})
        assert s.scheduler.get_job(job['job_id'])['policy']['run_timeout_seconds'] == 90
        return {'job': job['job_id']}
    if action == 'old-policy':
        rows, err = s.scheduler.list_jobs()
        return {'visible': any(r['job_id'] == f['job'] for r in rows), 'errors': err}
    raise ValueError(action)


@pytest.mark.parametrize('owner', OWNERS)
def test_native_read_write_components_and_offline_conversion(tmp_path, old_source, owner):
    base = tmp_path / 'seed'
    f = _child(old_source, 'seed', base, owner, {})
    f = _child(REPO, 'upgrade', base, owner, f)
    private = tmp_path / 'uninstalled'
    venv.EnvBuilder(symlinks=False, with_pip=False).create(private)
    assert _child(REPO, 'export-refusal', base, owner, f, executable=private/'bin/python') == {'refused':True}
    # No completed installed export-back is claimed. Never roll the input home back in place.
    independent = tmp_path / 'separate-conversion-copy'
    shutil.copytree(base, independent)
    f['source_fts'] = str(base / 'owners' / owner / 'workspace/runtime/workspaces/fixture/local_store/local.db')
    _child(REPO, 'prepare', independent, owner, f)
    f = _child(old_source, 'old-read-write', independent, owner, f)
    _child(REPO, 'again', independent, owner, f)


@pytest.mark.parametrize('owner', OWNERS)
def test_1117_native_chat_writer_recreates_a_really_retired_lock(tmp_path, old_source, owner):
    base = tmp_path / 'settle'
    f = _child(old_source, 'locks-seed', base, owner, {})
    _child(REPO, 'locks-retire', base, owner, f)
    _child(old_source, 'locks-late', base, owner, f)


@pytest.mark.parametrize('owner', OWNERS)
def test_nondefault_scheduler_policy_is_not_dropped_for_1117(tmp_path, old_source, owner):
    base = tmp_path / 'policy'
    job = _child(REPO, 'new-policy', base, owner, {})
    store = base / 'owners' / owner / 'data' / 'scheduler' / 'store.json'
    before = store.read_bytes()
    old = _child(old_source, 'old-policy', base, owner, job)
    assert not old['visible'] and 'SCHEDULER_JOB_INVALID' in old['errors']
    assert store.read_bytes() == before


if __name__ == '__main__':
    source, stage, path, oid = sys.argv[1:]
    result = _worker(stage, Path(path), oid, json.load(sys.stdin))
    for mod_name, mod in tuple(sys.modules.items()):
        if mod_name == 'agent_py_agent' or mod_name.startswith('agent_py_agent.'):
            origin = getattr(mod, '__file__', None)
            assert not origin or Path(origin).resolve().is_relative_to(Path(source).resolve()), (mod_name, origin)
    print(json.dumps(result))
