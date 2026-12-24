"""Rotating retirement during ordinary arrivals; only synthetic owner files, no monitor payload runs."""
from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from agent_py_agent.agent.common.home_paths import home_paths
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.store_ledger_retention import (
    maintain_conversation_ledgers_lane,
)
from agent_py_agent.agent.gateway_parts.io import locked_file_transition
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
from agent_py_agent.tests._storage_page_clock import StoragePageClock
from agent_py_agent.tests.kept_helpers import (
    drop_kept,
    kept_bytes,
    kept_exists,
    kept_mtime_ns,
    put_kept,
)

DAY = 86_400
# The synthetic clock and actual file mtimes advance together; no process-wide clock patch.
START = 1_720_000_000.0
LIMIT = 16


def layout(root, provider, *, workspace=False):
    identity = (OwnerIdentity.local_main() if provider == 'local' else
                OwnerIdentity.provider_user('feishu', 'ou_monitor_fixture'))
    home = home_paths_with_owner(home_paths(root), resolve_owner_home(root, identity))
    direct = ConversationStore(home.owner_home_dir / 'conversations')
    store = (ConversationStore(home.owner_workspace_dir / 'runtime/workspaces/fixture/conversations')
             if workspace else direct)
    store.threads.write(ConversationThread(thread_id='fixture-thread', canonical_user_id=identity.owner_id))
    # A supported in-flight GC resume point. Continually changing *ordinary* task directory
    # entries leave its mutating walk unable to certify a stable lap (no mock of this walk).
    for n in range(96):
        (direct.storage.tasks_dir / f'fixture-data-{n}').touch()
    cursor = {'version': 2, 'discovery': 'direct', 'stage': 'gc',
              'inner': {'phase': 'locks', 'lock_index': direct.storage.lock_sidecar_dirs().index(direct.storage.tasks_dir)}}
    request = StorageLaneRequest('conversation_ledgers', home, START, cursor,
                                 StorageLaneBudget(LIMIT, None, None), False, False, None, None)
    return direct.storage.tasks_dir, store, request


def publish(store, tag, when, retain=False):
    params = {'thread_id': 'fixture-thread', 'now': when}
    _, signal = store.wakes.append_observation(
        {**params, 'event_type': 'scheduled_job_due', 'summary': 'fixture'},
        {**params, 'reason': 'scheduled_job_due', 'dedupe_key': f'fixture-run-{tag}', 'retain_handled': retain},
    )
    store.wakes.mark_handled(signal.wake_signal_id, now=when)
    handled = store.storage.wake_handled_dir / (signal.wake_signal_id + '.json')
    dedupe = store.storage.wake_dedupe_path(signal.thread_id, signal.dedupe_key)
    paths = handled, Path(str(handled) + '.lock'), dedupe, Path(str(dedupe) + '.lock')
    stamp_ns = int(when * 1_000_000_000)
    for body in (handled, dedupe):
        assert kept_exists(body)
        put_kept(body, kept_bytes(body), mtime_ns=stamp_ns)
    for lock_path in (paths[1], paths[3]):
        if lock_path.is_file():
            os.utime(lock_path, (when, when))
    return paths


def sample(paths):
    handled_count = sum(kept_exists(row[0]) for row in paths)
    dedupe_count = sum(kept_exists(row[2]) for row in paths)
    handled_lock = sum(row[1].is_file() or (kept_files.active_ref(row[0]) is not None and kept_exists(row[0])) for row in paths)
    dedupe_lock = sum(row[3].is_file() or (kept_files.active_ref(row[2]) is not None and kept_exists(row[2])) for row in paths)
    return (handled_count, handled_lock, dedupe_count, dedupe_lock)


def visit(request, busy, serial, *, legal_hold=False, commit=None):
    # Changing an ordinary file-name between visits models the task-side arrivals in report 523.
    (busy / f'incoming-{serial}').touch()
    report = validate_lane_receipt(maintain_conversation_ledgers_lane(
        replace(request, legal_hold=legal_hold, commit=commit)))
    assert report['items'] <= request.budget.max_items and report['bytes'] <= 8 * 1024 * 1024
    return replace(request, cursor=json.loads(json.dumps(report['cursor']))), report


def _ledger_page_clock(monkeypatch):
    from agent_py_agent.agent.common import bounded_walk
    from agent_py_agent.agent.conversation import ledger_gc, store_ledger_retention
    from agent_py_agent.agent.user_space import storage_lanes

    return StoragePageClock(monkeypatch, storage_lanes, store_ledger_retention, ledger_gc, bounded_walk)


@pytest.mark.parametrize('provider', ['local', 'feishu'])
def test_twenty_days_while_gc_cannot_certify_a_lap(tmp_path, provider, monkeypatch):
    # 每天仍只给 24 个有界工作页；墙钟抢占造成的合法空拍由 100 拍用例单独验证。
    _ledger_page_clock(monkeypatch)
    busy, store, req = layout(tmp_path / 'home', provider, workspace=provider == 'feishu')
    older = publish(store, 'before-update', START - 2 * DAY)
    req, _ = visit(req, busy, 'pre')
    rows = []
    for day in range(20):
        when = START + day * DAY + 1
        rows.append(publish(store, day, when))
        for page in range(24):
            req, _ = visit(replace(req, now=when + 60 + page), busy, f'{day}-{page}')
    # Six ordinary runs have reached 14 days. Fourteen younger runs and the old input stay intact.
    assert req.cursor['stage'] == 'gc' and req.cursor['inner']['phase'] == 'locks'
    assert req.cursor['inner']['lock_index'] == ConversationStore(busy.parent, initialize=False).storage.lock_sidecar_dirs().index(busy)
    assert sample(rows[6:]) == (14,) * 4
    assert sample([older]) == (1,) * 4
    aged = sample(rows[:6])
    assert aged == (0,) * 4, (provider, 'old handled/lock/dedupe/lock', aged)


@pytest.mark.parametrize('provider', ['local', 'feishu'])
def test_hold_reference_busy_and_recent_lock_do_not_authorize_removal(tmp_path, provider):
    busy, store, req = layout(tmp_path / 'home', provider)
    req, _ = visit(req, busy, 'pre')
    old = publish(store, 'old', START + 1)
    retained = publish(store, 'retain', START + 1, retain=True)
    held = publish(store, 'busy', START + 1)
    recent = publish(store, 'recent', START + 1)
    unknown = publish(store, 'unknown', START + 1)
    put_kept(unknown[2], '{unreadable', mtime_ns=int((START + 1) * 1_000_000_000))
    when = START + 16 * DAY
    recent[3].parent.mkdir(parents=True, exist_ok=True)
    recent[3].touch()
    os.utime(recent[3], (when - 60, when - 60))
    snap = [[kept_bytes(row[0]), kept_bytes(row[2])] for row in (retained, held, recent, unknown)]
    req, receipt = visit(replace(req, now=when), busy, 'held', legal_hold=True)
    assert receipt['items'] == receipt['bytes'] == 0 and sample([old]) == (1,) * 4
    with locked_file_transition(held[2]):
        for i in range(80):
            req, _ = visit(req, busy, i)
    assert [[kept_bytes(row[0]), kept_bytes(row[2])] for row in (retained, held, recent, unknown)] == snap
    assert recent[3].is_file()  # A lock inside its original 24h grace is never reaped.
    assert sample([old]) == (0,) * 4


@pytest.mark.parametrize('provider', ['local', 'feishu'])
def test_restart_with_last_published_cursor_after_dedupe_unlink(tmp_path, provider, monkeypatch):
    busy, store, req = layout(tmp_path / 'home', provider, workspace=True)
    req, _ = visit(req, busy, 'pre')
    pair = publish(store, 'cut', START + 5)
    fresh = publish(store, 'fresh', START + 15 * DAY)
    req = replace(req, now=START + 16 * DAY)

    class LostPage(BaseException):
        pass

    tripped = False
    real_delete = kept_files.delete_row_cas

    def interrupt_kept(path, *args, **kwargs):
        nonlocal tripped
        result = real_delete(path, *args, **kwargs)
        if Path(path) == pair[2] and not tripped:
            tripped = True
            raise LostPage
        return result

    with monkeypatch.context() as patch:
        patch.setattr(kept_files, 'delete_row_cas', interrupt_kept)
        for n in range(60):
            try:
                req, _ = visit(req, busy, n)
            except LostPage:
                break
    assert tripped and kept_exists(pair[0]) and kept_exists(pair[2])
    for n in range(100):
        req, _ = visit(req, busy, f'restarted-{n}')
    assert sample([pair]) == (0,) * 4 and sample([fresh]) == (1,) * 4


def test_clean_sweep_skips_handled_directories_on_100_positive_budget_ticks(tmp_path, monkeypatch):
    clock = _ledger_page_clock(monkeypatch)
    busy, store, req = layout(tmp_path / 'home', 'local')
    prior = publish(store, 'preexisting', START - DAY)
    req, _ = visit(req, busy, 'start')
    aged = publish(store, 'eligible', START + 1)
    fresh = publish(store, 'not-yet-due', START + 15 * DAY)
    protected = {
        p: (kept_bytes(p), kept_mtime_ns(p))
        for row in (prior, fresh)
        for p in (row[0], row[2])
    }
    req = replace(req, now=START + 16 * DAY)
    for i in range(32):
        req, _ = visit(req, busy, f'finish-{i}')
    assert sample([aged]) == (0,) * 4
    sleeping = req.cursor['monitor_retire']
    assert sleeping['due'] > req.now and sleeping['since'] == START
    opened = []
    actual = os.open
    actual_listing = kept_files.listing_page

    def observed(path, *args, **kwargs):
        if isinstance(path, (str, bytes, Path)) and Path(os.fsdecode(path)).name == 'handled':
            opened.append(True)
        return actual(path, *args, **kwargs)

    def observed_listing(directory, *args, **kwargs):
        if Path(directory).name == 'handled':
            opened.append(True)
        return actual_listing(directory, *args, **kwargs)

    monkeypatch.setattr(os, 'open', observed)
    monkeypatch.setattr(kept_files, 'listing_page', observed_listing)
    work = []
    for i in range(100):
        # 9791a523f：条数预算为正不保证拿到首项；挂起一拍，不得动游标或文件，随后主 GC 继续。
        clock.step_ns = 50_000_000 if i == 50 else 10_000
        previous = req.cursor
        req, receipt = visit(req, busy, f'idle-{i}')
        assert req.cursor['monitor_retire'] == sleeping and not receipt.get('errors')
        assert receipt['deleted_items'] == receipt['freed_bytes'] == 0
        if i == 50:
            assert receipt['items'] == 0 and receipt['deferred_reason'] == 'budget'
            assert req.cursor == previous
        work.append(receipt['items'])
    assert sum(work[:50]) >= LIMIT and sum(work[51:]) >= LIMIT
    assert not opened
    assert {p: (kept_bytes(p), kept_mtime_ns(p)) for p in protected} == protected


@pytest.mark.parametrize('provider', ['local', 'feishu'])
@pytest.mark.parametrize('crossing', ['both_retired', 'new_publication', 'only_handled_missing'])
def test_receipt_reader_crosses_a_settled_monitor_retirement(tmp_path, provider, crossing, monkeypatch):
    from agent_py_agent.agent.conversation import store_wake_publication as publication
    from agent_py_agent.agent.runtime_errors import DataCorruptionError

    _, store, request = layout(tmp_path / 'home', provider)
    pair = publish(store, 'read', START + 1)
    key = 'fixture-run-read'
    actual = publication._installed_signal
    crossed = []
    replacement = []

    def read_after_maintenance(storage, frozen):
        if not crossed:
            crossed.append(frozen.wake_signal_id)
            if crossing == 'only_handled_missing':
                drop_kept(pair[0])  # Synthetic one-sided storage fault, not a successful retirement.
            else:
                # The reader already loaded the first receipt. Let the real original 14-day
                # retirement finish before its next canonical read, without a thread or a sleep.
                req = replace(request, now=START + 16 * DAY, cursor={})
                for _ in range(96):
                    rep = validate_lane_receipt(maintain_conversation_ledgers_lane(req))
                    req = replace(req, cursor=rep['cursor'])
                    if not kept_exists(pair[0]) and not kept_exists(pair[2]):
                        break
                assert not kept_exists(pair[0]) and not kept_exists(pair[2])
                if crossing == 'new_publication':
                    replacement.append(store.wakes.raise_signal({
                        'thread_id': 'fixture-thread', 'reason': 'scheduled_job_due',
                        'dedupe_key': key, 'now': START + 16 * DAY + 1,
                    }))
        return actual(storage, frozen)

    with monkeypatch.context() as patch:
        patch.setattr(publication, '_installed_signal', read_after_maintenance)
        if crossing == 'only_handled_missing':
            with pytest.raises(DataCorruptionError, match='published wake signal is missing'):
                publication.published_signal(store.storage, 'fixture-thread', key)
            assert kept_exists(pair[2])
        else:
            result = publication.published_signal(store.storage, 'fixture-thread', key)
            if crossing == 'both_retired':
                assert result is None and not store.wakes.pending()
            else:
                assert result == replacement[0] and result.wake_signal_id != crossed[0]
    assert len(crossed) == 1
