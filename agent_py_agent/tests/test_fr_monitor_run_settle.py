"""Monitor claim retirement must not mistake a task's separate guidance for a quiet chat.

These tests exercise the existing conversation-ledger selection on synthetic local and Feishu
owner roots. They are not a proof that no shared-Gateway stop obligation exists.
"""
from __future__ import annotations

from dataclasses import dataclass

import pytest

from agent_py_agent.agent.conversation import ledger_gc
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home


@dataclass(frozen=True)
class Round:
    store: ConversationStore
    thread_id: str
    task_id: str
    claim_id: str

    @property
    def path(self):
        return self.store.storage.background_claim_path(self.thread_id)


@pytest.fixture(params=('local', 'feishu'))
def monitor(request, tmp_path):
    local = request.param == 'local'
    identity = OwnerIdentity.local_main() if local else OwnerIdentity.provider_user('feishu', 'ou_m508')
    home = resolve_owner_home(tmp_path / 'home', identity)
    store = ConversationStore(home.home_dir / 'conversations')
    thread = store.threads.get_or_create({
        'owner_id': home.owner_id, 'owner_home': str(home.home_dir), 'now': 900.0,
        'canonical_user_id': identity.owner_id, 'channel': 'tui' if local else 'feishu',
        'channel_conversation_id': 'fixture', 'channel_user_id': identity.owner_id,
    })
    task = 'srun_0123456789abcdef0123456789abcdef'
    with store.tasks.transition_guard(task):
        link = store.tasks.bind({'thread_id': thread.thread_id, 'task_id': task, 'goal': 'Count blue tiles',
                                 'now': 901.0})
    assert link.status == 'active'
    claim = store.claims.acquire({'thread_id': thread.thread_id, 'task_id': task,
                                  'reason': 'scheduled_job_due', 'now': 902.0})
    assert claim and claim['status'] == 'running'
    return Round(store, thread.thread_id, task, claim['claim_id'])


def finish(round_):
    store = round_.store
    with store.tasks.transition_guard(round_.task_id):
        link = store.tasks.update_status({'task_id': round_.task_id, 'status': 'completed', 'now': 903.0})
    assert link.status == 'completed'
    assert store.claims.finish({'thread_id': round_.thread_id, 'claim_id': round_.claim_id,
                               'status': 'finished', 'now': 904.0})['status'] == 'finished'
    assert round_.task_id not in store.threads.require(round_.thread_id).active_task_ids


def selected(round_, now):
    return ledger_gc.settled_claim(round_.store, round_.path, now)


@pytest.mark.parametrize('target_type', ('task', 'request'))
def test_pending_run_guidance_is_not_an_idle_thread(monitor, target_type):
    r = monitor
    entry = r.store.guidance.append({'target_type': target_type, 'target_id': r.task_id,
                                     'message': 'Synthetic follow-up'})
    finish(r)
    assert not r.store.guidance.pending('thread', r.thread_id)
    assert [e.guidance_id for e in r.store.guidance.pending(target_type, r.task_id)] == [entry.guidance_id]
    before = r.path.read_bytes()
    assert selected(r, 904 + ledger_gc.THREAD_SETTLE_GRACE_SECONDS + 2) is None
    assert r.path.read_bytes() == before


def test_running_and_young_claims_still_wait(monitor):
    assert selected(monitor, 10000) is None
    finish(monitor)
    assert selected(monitor, 905) is None


def test_known_pending_thread_wake_still_waits(monitor):
    finish(monitor)
    monitor.store.wakes.raise_signal({'thread_id': monitor.thread_id, 'root_task_id': monitor.task_id,
                                      'reason': 'agent_event', 'summary': 'Synthetic update', 'now': 908})
    assert selected(monitor, 904 + ledger_gc.THREAD_SETTLE_GRACE_SECONDS + 2) is None


def test_quiet_scheduled_claim_without_shared_stop_coverage_is_retained(monitor):
    from agent_py_agent.agent.user_space import kept_files

    r = monitor
    finish(r)
    current = 904 + ledger_gc.THREAD_SETTLE_GRACE_SECONDS + 2
    task_path = r.store.storage.task_path(r.task_id)

    def _snap():
        state = {}
        for p in (r.path, task_path):
            if kept_files.active_ref(p) is not None:
                data, st = kept_files.read_with_stat(p)
            else:
                st = p.stat()
                data = p.read_bytes()
            state[p] = (st.st_ino, st.st_mtime_ns, data)
        for p in (r.path.with_name(r.path.name + '.lock'),
                  task_path.with_name(task_path.name + '.lock'),
                  task_path.with_name(f'.{r.task_id}.transition.lock')):
            if p.exists():
                st = p.stat()
                state[p] = (st.st_ino, st.st_mtime_ns, p.read_bytes())
        return state

    before = _snap()
    # Reject the old selector before asking a live store to enter its commit callback.
    assert selected(r, current) is None
    result = dict(archived_claims=0, settled_thread_files=0)
    ledger_gc._settle_or_move_claim(r.store, r.path, current, 7 * 86400, lambda fn: fn(),
                                    r.store.storage.root.parent, result)
    assert result == {'archived_claims': 0, 'settled_thread_files': 0}
    assert before == _snap()
    entry = r.store.guidance.append({'target_type': 'task', 'target_id': r.task_id,
                                     'message': 'Later fixture note'})
    assert [item.guidance_id for item in r.store.guidance.pending('task', r.task_id)] == [entry.guidance_id]


def test_later_ordinary_chat_claim_uses_the_original_selector(monitor):
    r = monitor
    finish(r)
    claim = r.store.claims.acquire({'thread_id': r.thread_id, 'reason': 'agent_event', 'now': 2000.0})
    assert claim and claim['claim_id'] != r.claim_id
    assert r.store.claims.finish({'thread_id': r.thread_id, 'claim_id': claim['claim_id'],
                                  'status': 'finished', 'now': 2001.0})
    found = selected(r, 2001 + ledger_gc.THREAD_SETTLE_GRACE_SECONDS + 2)
    assert found is not None and found[0]['claim_id'] == claim['claim_id']
