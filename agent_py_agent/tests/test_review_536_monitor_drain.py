"""Read/retention boundaries, not live monitoring. No tick, task execution, adapter or send."""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.home_paths import home_paths
from agent_py_agent.agent.conversation import store_ledger_retention as retention
from agent_py_agent.agent.conversation import store_wakes as wakes
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.store_wake_publication import root_wake_pending
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
    validate_lane_receipt,
)
from agent_py_agent.cli.kept_export import export_person
from agent_py_agent.tests.kept_helpers import kept_bytes, kept_exists, put_kept

DAY, START, THREAD = 86400, 1720000000.0, 'thread-review'
OLD, NOW = START + 20, START + 16 * DAY
VERSIONS = {'1208': '155d6e71a514093a82a6c9c988487b53176a606f',
            '1117': '3db9d1300851c18e5ef0d3d45e9e5d9f801b3d1c'}


def _case(base, provider, *, busy=True):
    ident = (OwnerIdentity.local_main() if provider == 'local' else OwnerIdentity.provider_group('feishu', 'fixture-room')
             if provider == 'feishu-group' else OwnerIdentity.provider_user('feishu', 'synthetic-owner'))
    home = home_paths_with_owner(home_paths(base), resolve_owner_home(base, ident))
    direct = ConversationStore(home.owner_home_dir / 'conversations')
    store = direct if provider == 'local' else ConversationStore(home.owner_workspace_dir / 'runtime/workspaces/review/conversations')
    store.threads.write(ConversationThread(thread_id=THREAD, canonical_user_id=ident.owner_id))
    tasks, cursor = direct.storage.tasks_dir, {}
    if busy:
        for i in range(96):
            (tasks / f'review-arrival-{i}').touch()
        cursor = {'version': 2, 'discovery': 'direct', 'stage': 'gc', 'inner': {
            'phase': 'locks', 'lock_index': direct.storage.lock_sidecar_dirs().index(tasks)}}
    req = StorageLaneRequest('conversation_ledgers', home, START, cursor, StorageLaneBudget(16, None, None),
                             False, False, None, None)
    return store, req, tasks


def _step(req, busy=None):
    if busy is not None:
        # A real changing primary task directory; do not mark primary GC complete by assertion.
        (busy / f'review-arrival-{_step.serial}').touch()
        _step.serial += 1
    receipt = validate_lane_receipt(retention.maintain_conversation_ledgers_lane(req))
    assert receipt['items'] <= 16 and receipt['bytes'] <= 8 * 1024 * 1024, receipt
    return replace(req, cursor=json.loads(json.dumps(receipt['cursor']))), receipt


_step.serial = 1000


def _pending(store, root, when, *, retain=False):
    return store.wakes.raise_signal({'thread_id': THREAD, 'root_task_id': root, 'reason': 'scheduled_job_due',
        'urgency': 'normal', 'dedupe_key': 'scheduler-run:' + root, 'retain_handled': retain, 'now': when})


def _leaves(store, sig, when, *, with_locks=False):
    h = store.storage.wake_handled_dir / (sig.wake_signal_id + '.json')
    d = store.storage.wake_dedupe_path(THREAD, sig.dedupe_key)
    files = (h, h.with_suffix('.json.lock'), d, d.with_suffix('.json.lock'))
    stamp_ns = int(when * 1_000_000_000)
    for body in (h, d):
        assert kept_exists(body)
        put_kept(body, kept_bytes(body), mtime_ns=stamp_ns)
    if with_locks:
        for lock_path in (files[1], files[3]):
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock_path.touch()
            os.utime(lock_path, (when, when))
    return files


def _settled(store, root, when, *, retain=False, with_locks=False):
    sig = _pending(store, root, when, retain=retain)
    assert store.wakes.mark_handled(sig.wake_signal_id, now=when).status == 'handled'
    return sig, _leaves(store, sig, when, with_locks=with_locks)


def _exists(paths, *, include_locks=False):
    if include_locks:
        return (int(kept_exists(paths[0])), int(paths[1].is_file()),
                int(kept_exists(paths[2])), int(paths[3].is_file()))
    return (kept_exists(paths[0]), kept_exists(paths[2]))


def _visit_until(req, busy, condition, pages=256):
    for _ in range(pages):
        req, _receipt = _step(req, busy)
        if condition(req):
            return req
    raise AssertionError(('no proof after bounded visits', req.cursor))


def _source(repo):
    from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest

    fields = dict(channel='feishu', event_type='message', app_id='fixture-app', tenant_key='fixture-tenant',
                  chat_id='fixture-room', sender_type='bot', sender_id_type='app_id')
    schedule = dict(kind='event_source', min_interval_seconds=60, max_batch_events=4,
        source={**fields, 'sender_ids': ['fixture-source'],
                'proofs': [{'sender_id': 'fixture-source', 'source_message_id': 'fixture-proof'}]})
    event = {**fields, 'sender_id': 'fixture-source', 'message_id': 'fixture-item',
             'ingress_id': 'fixture-entry', 'created_at': OLD, 'content': 'Synthetic item'}
    job, _ = repo.create_job(SchedulerJobCreateRequest(name='Fixture', prompt='Read fixture', thread_id=THREAD,
        schedule=schedule, creator={'channel': 'feishu', 'actor_id': 'fixture-person'}, now=START))
    # Register the input in the real store. Do not reserve or execute the queued input.
    assert repo.accept_source_event(event, now=OLD)['reason_code'] == 'EVENT_SOURCE_REGISTERED'
    assert repo.accept_source_event(event, now=OLD + 1)['reason_code'] == 'EVENT_SOURCE_DUPLICATE'
    return job, event


def _repo(req):
    from agent_py_agent.agent.scheduler.repository import SchedulerRepository

    h = req.home
    return SchedulerRepository(h.owner_home_dir / 'scheduler', owner_provider=h.owner_provider,
                               owner_kind=h.owner_kind, owner_id=h.owner_id)


def _seed_round(repo, store, job):
    """Seed an already-terminal ledger fixture; it deliberately has no delivery claim or receipt."""
    from agent_py_agent.agent.scheduler.repository import (
        SchedulerRunFinish,
        _reserved_run,
        _terminal_run_payload,
    )

    raw = _reserved_run(job, trigger='due', scheduled_for=OLD, dispatch_after=OLD, now=OLD)
    # Preserve the actual generated thread even for isolated execution mode.
    store.threads.write(ConversationThread(thread_id=raw['thread_id'], canonical_user_id=repo.owner['id']))
    sig = store.wakes.raise_signal({'thread_id': raw['thread_id'], 'root_task_id': raw['run_id'],
        'urgency': 'normal', 'reason': 'scheduled_job_due', 'dedupe_key': 'scheduler-run:' + raw['run_id'],
        'metadata': {'scheduler_run_id': raw['run_id'], 'scheduler_job_id': job['job_id']}, 'now': OLD})
    assert store.wakes.mark_handled(sig.wake_signal_id, now=OLD).status == 'handled'
    # Fixture represents one acknowledged precheck and an explicitly suppressed delivery, not a sent alert.
    raw_observation = json.dumps({'precheck': job['precheck'], 'value': ['fixture-item']},
                                 sort_keys=True, ensure_ascii=False, allow_nan=False)
    observation = {'status': 'changed', 'fingerprint': hashlib.sha256(raw_observation.encode()).hexdigest()}
    terminal = _terminal_run_payload({**raw, 'wake_signal_id': sig.wake_signal_id, 'precheck_observation': observation},
        SchedulerRunFinish(status='done', delivery_status='suppressed'), now=OLD + 1)
    assert not repo._parse_run(terminal, terminal=True)[1]
    from agent_py_agent.agent.scheduler.repository import _job_after_run
    control = _reserved_run(job, trigger='due', scheduled_for=OLD+2, dispatch_after=OLD+2, now=OLD+2)
    with repo._mutation_scope() as (state, admission):
        state['jobs'][job['job_id']] = _job_after_run(state['jobs'][job['job_id']], terminal, now=OLD+1)
        state['runs'][control['run_id']] = control  # A different eligible row proves the queue reader really works.
        repo._write_store_unlocked(state, admission)
    repo.history_path.write_text(json.dumps(terminal) + '\n', encoding='utf-8')
    h = store.storage.wake_handled_dir / (sig.wake_signal_id + '.json')
    d = store.storage.wake_dedupe_path(sig.thread_id, sig.dedupe_key)
    leaves = h, h.with_suffix('.json.lock'), d, d.with_suffix('.json.lock')
    stamp_ns = int(OLD * 1_000_000_000)
    for body in (h, d):
        put_kept(body, kept_bytes(body), mtime_ns=stamp_ns)
    return sig, leaves, control['run_id']


class _Cut(BaseException):
    pass


@pytest.mark.parametrize('provider', ['local', 'feishu'])
@pytest.mark.parametrize('primary', ['changing', 'quiet'])
def test_recovery_locator_remains_resolvable_through_ordinary_retention(tmp_path, monkeypatch, provider, primary):
    """A crash immediately after pending removal still has a valid, resolvable publisher-owned root locator."""
    busy = primary == 'changing'
    store, req, tasks = _case(tmp_path, provider, busy=busy)
    arrivals = tasks if busy else None
    req, _ = _step(req, arrivals)
    sig = _pending(store, 'srun_fixture_ref', OLD)

    def cut_before_unindex(storage, signal):
        assert signal.wake_signal_id == sig.wake_signal_id
        raise _Cut

    with monkeypatch.context() as patch:
        patch.setattr(wakes, 'remove_task_locator', cut_before_unindex)
        with pytest.raises(_Cut):
            store.wakes.mark_handled(sig.wake_signal_id, now=OLD)
    leaves = _leaves(store, sig, OLD)
    _, control = _settled(store, 'srun_fixture_settled', OLD)
    assert store.wakes.pending_one(sig.wake_signal_id) is None
    assert store.wakes.delivery_receipt(THREAD, sig.dedupe_key) == 'handled'
    assert not root_wake_pending(store.storage, (sig.root_task_id,), '', 4)
    # Do not just wait for some file to vanish: the uninhibited control must retire on this same owner.
    req = _visit_until(replace(req, now=NOW), arrivals, lambda _: not kept_exists(control[0]) and not kept_exists(control[2]))
    for _ in range(48):
        req, _ = _step(req, arrivals)
    # The index legitimately existed before the ordinary settlement stopped. A later reader must not lose proof.
    assert not root_wake_pending(store.storage, (sig.root_task_id,), '', 4), (provider, primary, _exists(leaves))


@pytest.mark.parametrize('provider', ['local', 'feishu'])
def test_pending_delivery_and_young_controls_survive_supplemental_drain(tmp_path, monkeypatch, provider):
    store, req, tasks = _case(tmp_path, provider)
    req, _ = _step(req, tasks)
    sig = _pending(store, 'srun_fixture_pending', OLD)
    # Only a frozen placeholder for an unsent obligation; no adapter, sender, or false delivery receipt.
    frozen = {'external_sent': False, 'content': 'fixture-only outstanding payload'}
    assert store.wakes.cache_delivery(sig.wake_signal_id, frozen).metadata['owner_delivery'] == frozen
    live_path = store.storage.wake_signal_path(sig)
    handled_path = store.storage.wake_handled_dir / (sig.wake_signal_id + '.json')
    saved_handled = []

    def cut_before_pending_remove(path, *args, **kwargs):
        assert Path(path) == live_path
        saved_handled.append(kept_bytes(handled_path))
        raise _Cut

    with monkeypatch.context() as patch:
        patch.setattr(kept_files, 'remove', cut_before_pending_remove)
        with pytest.raises(_Cut):
            store.wakes.mark_handled(sig.wake_signal_id, now=OLD)
    assert len(saved_handled) == 1
    put_kept(handled_path, saved_handled[0], mtime_ns=int(OLD * 1_000_000_000))
    protected = _leaves(store, sig, OLD)
    _, fresh = _settled(store, 'srun_fixture_young', NOW - DAY)
    _, settled = _settled(store, 'srun_fixture_clean', OLD)
    _visit_until(replace(req, now=NOW), tasks, lambda _: not any(_exists(settled)))
    current = store.wakes.pending_one(sig.wake_signal_id)
    assert current.status == 'pending' and current.metadata['owner_delivery'] == frozen
    assert root_wake_pending(store.storage, (sig.root_task_id,), '', 4)
    assert all(_exists(fresh)) and all(_exists(protected))


@pytest.mark.parametrize('provider', ['local', 'feishu'])
def test_overlapping_source_is_decided_by_the_configured_precheck_not_the_run_wake(tmp_path, monkeypatch, provider):
    from agent_py_agent.agent.scheduler import precheck
    from agent_py_agent.agent.scheduler.alert_delivery import delivery_event_key
    from agent_py_agent.agent.scheduler.repository import (
        SchedulerJobCreateRequest,
        _job_after_run,
        _reserved_run,
    )

    store, req, tasks = _case(tmp_path, provider)
    req, _ = _step(req, tasks)
    spec = {'tool_name': 'fixture_read', 'arguments': {}, 'json_pointer': '/items'}
    repo = _repo(req)
    job, _ = repo.create_job(SchedulerJobCreateRequest(name='Fixture', prompt='Review fixture', thread_id=THREAD,
        schedule={'kind': 'every', 'every_seconds': 86400, 'anchor_at': START}, precheck=spec, now=START))
    raw = _reserved_run(job, trigger='due', scheduled_for=OLD, dispatch_after=OLD, now=OLD)
    sig, old = _settled(store, raw['run_id'], OLD)
    items = ['unchanged-entry']
    io_result = SimpleNamespace(result=SimpleNamespace(ok=True, call_id='fixture-read'))
    monkeypatch.setattr(precheck, '_execute_read_only', lambda *a, **k: (io_result, json.dumps({'items': items})))
    observed = precheck.observe(None, SimpleNamespace(run=raw), spec, run_kwargs={})
    assert observed['status'] == 'changed'
    updated = _job_after_run(job, {**raw, 'status': 'done', 'delivery_status': 'suppressed',
                                   'precheck_observation': observed}, now=OLD + 1)

    def verdict(now):
        repeat = _reserved_run(updated, trigger='due', scheduled_for=now, dispatch_after=now, now=now)
        claim = SimpleNamespace(run=repeat)
        identical = precheck.observe(None, claim, spec, run_kwargs={})['status']
        # No service is provided: this genuinely returns at the no-precheck gate, not at dispatch or delivery.
        unfiltered = precheck.admit_prechecked_work(None, None, SimpleNamespace(run={**repeat, 'precheck': None}),
                                                     None, run_kwargs={}, now=now)
        return identical, unfiltered

    assert verdict(NOW) == ('no_change', True)
    assert store.wakes.delivery_receipt(THREAD, sig.dedupe_key) == 'handled'
    _visit_until(replace(req, now=NOW), tasks, lambda _: not any(_exists(old)))
    assert store.wakes.delivery_receipt(THREAD, sig.dedupe_key) == ''
    assert verdict(NOW) == ('no_change', True)
    items.append('new-entry')
    assert verdict(NOW) == ('changed', True)  # New batch may still include the original entry.
    context = SimpleNamespace(idempotency_key='')
    def delivery_key(wake):
        return delivery_event_key(SimpleNamespace(wake_signal={'wake_signal_id': wake}), context, content='same item')
    assert delivery_key(sig.wake_signal_id) != delivery_key('fixture-different-run-wake')


@pytest.fixture(scope='module')
def old_sources(tmp_path_factory):
    checkout = Path(__file__).resolve().parents[2]
    result = {}
    for label, commit in VERSIONS.items():
        value = os.environ.get(f'REVIEW_536_RELEASE_{label}')
        if value:
            path = Path(value).resolve(strict=True)
            # A configured export is not its label: verify pinned Git blobs before executing its Python.
            listing = subprocess.check_output(['git', 'ls-tree', '-r', '-z', commit, '--',
                'agent_py_agent/__init__.py', 'agent_py_agent/agent'], cwd=checkout).split(b'\0')
            for row in listing:
                if not row:
                    continue
                attrs, name = row.split(b'\t', 1)
                if name.endswith(b'.py'):
                    contents = (path / os.fsdecode(name)).read_bytes()
                    blob = hashlib.sha1(b'blob ' + str(len(contents)).encode() + b'\0' + contents).hexdigest()
                    assert blob == attrs.split()[2].decode(), (label, name)
        else:
            if subprocess.run(['git', 'cat-file', '-e', commit + '^{commit}'], cwd=checkout, capture_output=True).returncode:
                pytest.skip(f'no checkout for release {label}')
            path = tmp_path_factory.mktemp(f'source-{label}')
            data = subprocess.check_output(['git', 'archive', commit, 'agent_py_agent/__init__.py', 'agent_py_agent/agent'], cwd=checkout)
            with tarfile.open(fileobj=io.BytesIO(data)) as members:
                members.extractall(path, filter='data')
        result[label] = path
    return result


_READ = """
import json, pathlib, sys
from types import SimpleNamespace
from agent_py_agent.agent.scheduler import precheck
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.scheduler.event_source_repository import _event_candidate
from agent_py_agent.agent.scheduler.event_sources import event_identity
from agent_py_agent.agent.scheduler.repository import SchedulerRepository, _history_membership_fallback
p=json.loads(sys.stdin.read())
s=ConversationStore(p['root'], initialize=False)
r=SchedulerRepository(p['ledger'], owner_provider=p['provider'], owner_kind=p['kind'], owner_id=p['owner'])
j=r.get_job(p['job']); e=p['event']; n=p['now']; source=r.get_job(p['source']) if e else None
def classify(event, when):
    return _event_candidate(source,source,event,*event_identity(event),when)[0]
new=dict(e, message_id='unused-new',ingress_id='unused-entry',created_at=n) if e else None
terminal,error=r._parse_run(json.loads(r.history_path.read_text()), terminal=True)
assert not error and terminal['run_id']==p['run'] and terminal['status']=='done'
h,errors=r.history(job_id=p['job'])
def observed(items):
    result=SimpleNamespace(result=SimpleNamespace(ok=True,call_id='fixture-read'))
    text=json.dumps({'items':items})
    pair=(result,text) if p['api']=='current' else (text,'fixture-read')
    precheck._execute_read_only=lambda *a,**kw:pair
    return precheck.observe(None,SimpleNamespace(run=j,run_id=p['run']),j['precheck'],run_kwargs={})['status']
checks=[observed(['fixture-item']),observed(['fixture-item','new'])]
no_gate=precheck.admit_prechecked_work(None,None,SimpleNamespace(run={'precheck':None}),None,run_kwargs={},now=n)
queue={row['run_id'] for row in r.queued_runs(now=n)}
ids=_history_membership_fallback(r.history_path,frozenset({p['run'],p['other']}),allow_missing=False)
out=dict(receipt=s.wakes.delivery_receipt(p['thread'],p['key']),pending=s.wakes.pending_one(p['wake']) is not None,
    checks=checks,no_gate=no_gate,sources=[classify(e,e['created_at']+2),classify(e,n),classify(new,n)] if e else None, active=r.get_active_run(p['run']) is not None,
    queued=p['run'] in queue,control=p['other'] in queue,only_prior=ids=={p['run']},history=any(t['run_id']==p['run'] for t in h),history_notes=errors,terminal=terminal['status'])
mods=('agent_py_agent.agent.conversation.store','agent_py_agent.agent.scheduler.event_source_repository','agent_py_agent.agent.scheduler.repository')
assert all(pathlib.Path(sys.modules[m].__file__).resolve().is_relative_to(pathlib.Path.cwd()) for m in mods)
print(json.dumps(out))
"""


@pytest.mark.parametrize('provider', ['local', 'feishu', 'feishu-group'])
def test_native_older_readers_distinguish_same_source_item_from_missing_run_receipt(tmp_path, old_sources, provider):
    store, req, tasks = _case(tmp_path, provider)
    req, _ = _step(req, tasks)
    repo = _repo(req)
    from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
    job, _ = repo.create_job(SchedulerJobCreateRequest(name='Fixture', prompt='Read fixture', thread_id=THREAD,
        schedule={'kind': 'every', 'every_seconds': DAY, 'anchor_at': START}, precheck={'tool_name': 'fixture_read',
            'arguments': {}, 'json_pointer': '/items'}, now=START))
    source, event = _source(repo) if provider == 'feishu-group' else ({}, None)
    sig, old, other = _seed_round(repo, store, job)
    args = dict(root=str(store.storage.root), ledger=str(repo.root), provider=repo.owner['provider'],
        kind=repo.owner['kind'], owner=repo.owner['id'], job=job['job_id'], source=source.get('job_id'), event=event, now=NOW, thread=sig.thread_id,
        key=sig.dedupe_key, wake=sig.wake_signal_id, run=sig.root_task_id, other=other)
    sources = {'current': Path(__file__).resolve().parents[2], **old_sources}
    def read_all(arm):
        result = {}
        for label, source_root in sources.items():
            # Any old-release local index/caches stay on its own disposable copy; the measured
            # retirement always runs on the original native fixture, never on re-inoded evidence.
            # 副本保留 owners/... 这一层，新版才认得这是谁的库；旧版读前先把整个人导回旧文件。
            dest = tmp_path / f'old-read-{arm}-{label}' / req.home.owner_home_dir.relative_to(tmp_path)
            shutil.copytree(req.home.owner_home_dir, dest)
            if label != 'current':
                export_person(dest)
                kept_files.close_connections(dest, scope='user')
            params = {**args, 'api': label, 'ledger': str(dest / repo.root.relative_to(req.home.owner_home_dir)),
                      'root': str(dest / store.storage.root.relative_to(req.home.owner_home_dir))}
            result[label] = json.loads(subprocess.check_output([sys.executable, '-B', '-c', _READ], cwd=source_root,
                env={**os.environ, 'PYTHONPATH': str(source_root), 'PYTHONDONTWRITEBYTECODE': '1'},
                input=json.dumps(params), text=True, timeout=60))
        return result

    before = read_all('retained')
    _visit_until(replace(req, now=NOW), tasks, lambda _: not any(_exists(old)))
    after = read_all('drained')
    for label in sources:
        left, right = before[label], after[label]
        assert left.pop('receipt') == 'handled', (label, left)
        assert right.pop('receipt') == '', (label, right)
        assert left == right, (label, left, right)
        assert right['checks'] == ['no_change', 'changed'] and right['no_gate'] is True, right
        if event:
            assert right['sources'] == ['duplicate', 'stale', 'register'], right
        assert right['control'] and right['only_prior'], right
        assert right['terminal'] == 'done' and not (right['active'] or right['pending'] or right['queued'])

# This is a component process over one synthetic fixture, not a test runner. os._exit preserves
# the real on-disk boundary without executing normal Python finally/cleanup handlers.
_DRAIN_CHILD = """
import json, os, pathlib, sys
from dataclasses import replace
from agent_py_agent.agent.common.home_paths import home_paths
from agent_py_agent.agent.conversation import store_ledger_retention as m
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, home_paths_with_owner, resolve_owner_home
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget, StorageLaneRequest, validate_lane_receipt
from agent_py_agent.tests.kept_helpers import kept_exists
p=json.loads(sys.stdin.read()); base=pathlib.Path(p['base']); paths=list(map(pathlib.Path,p['paths']))
ident=OwnerIdentity.local_main() if p['provider']=='local' else OwnerIdentity.provider_user('feishu','synthetic-owner')
h=home_paths_with_owner(home_paths(base),resolve_owner_home(base,ident))
journal=pathlib.Path(p['journal']); phase=p['phase']
req=StorageLaneRequest('conversation_ledgers',h,p['now'],json.loads(journal.read_text()),StorageLaneBudget(16,None,None),False,False,None,None)
def named(fd,name,path):
    return fd is not None and name==path.name and os.path.samestat(os.fstat(fd),path.parent.stat())
orig_delete=kept_files.delete_row_cas
def cut_delete(path,*args,**kw):
    target=pathlib.Path(path)
    if phase=='before_d' and target==paths[2]: os._exit(74)
    result=orig_delete(path,*args,**kw)
    if (phase=='after_d' and target==paths[2]) or (phase=='after_h' and target==paths[0]): os._exit(74)
    return result
orig=m._cleanup_orphan_lock_at
def cleanup(fd,name,**kw):
    removed=orig(fd,name,**kw)
    if removed and ((phase=='after_hl' and named(fd,name,paths[1])) or (phase=='after_dl' and named(fd,name,paths[3]))): os._exit(74)
    return removed
if phase!='resume':
    kept_files.delete_row_cas=cut_delete; m._cleanup_orphan_lock_at=cleanup
for i in range(192):
    (pathlib.Path(p['arrivals'])/f'child-{phase}-{i}').touch()
    row=validate_lane_receipt(m.maintain_conversation_ledgers_lane(req))
    tmp=journal.with_suffix('.next'); tmp.write_text(json.dumps(row['cursor'])); tmp.replace(journal)
    req=replace(req,cursor=row['cursor'])
    gone=not kept_exists(paths[0]) and not paths[1].is_file() and not kept_exists(paths[2]) and not paths[3].is_file()
    if phase=='resume' and gone and not req.cursor.get('monitor_retire',{}).get('pending'):
        sys.exit(0)
sys.exit(75)
"""


@pytest.mark.parametrize('provider', ['local', 'feishu'])
@pytest.mark.parametrize('phase,cut_state', [('before_d', (1, 1, 1, 1)), ('after_d', (1, 1, 1, 1)),
    ('after_h', (1, 1, 1, 1)), ('after_hl', (0, 0, 0, 1)), ('after_dl', (0, 0, 0, 0))])
def test_prior_cursor_recovers_each_retirement_boundary_in_a_new_process(tmp_path, provider, phase, cut_state):
    base = tmp_path / 'base'
    store, req, tasks = _case(base, provider)
    req, _ = _step(req, tasks)
    sig, pair = _settled(store, 'srun_fixture_cut', OLD, with_locks=True)
    _, keep = _settled(store, 'srun_fixture_retained', OLD, retain=True, with_locks=True)
    _, young = _settled(store, 'srun_fixture_recent', NOW - DAY, with_locks=True)
    req = _visit_until(replace(req, now=NOW), tasks, lambda r: any(
        j[0] == pair[0].name for j in r.cursor.get('monitor_retire', {}).get('pending', ())))
    journal = tmp_path / 'last-receipt.json'
    journal.write_text(json.dumps(req.cursor))
    p = dict(provider=provider, paths=list(map(str, pair)), base=str(base), now=NOW,
             arrivals=str(tasks), journal=str(journal))
    def run(boundary):
        return subprocess.run([sys.executable, '-B', '-c', _DRAIN_CHILD],
            cwd=Path(__file__).resolve().parents[2], input=json.dumps({**p, 'phase': boundary}),
            text=True, capture_output=True, timeout=60)
    stopped = run(phase)
    assert stopped.returncode == 74, (stopped.returncode, stopped.stderr)
    assert _exists(pair, include_locks=True) == cut_state
    resumed = run('resume')
    assert resumed.returncode == 0, (resumed.returncode, resumed.stderr)
    fresh = ConversationStore(store.storage.root, initialize=False)
    assert _exists(pair, include_locks=True) == (0, 0, 0, 0)
    assert _exists(keep, include_locks=True) == (1, 1, 1, 1)
    assert _exists(young, include_locks=True) == (1, 1, 1, 1)
    assert fresh.wakes.pending_one(sig.wake_signal_id) is None
    assert fresh.wakes.delivery_receipt(THREAD, sig.dedupe_key) == ''
