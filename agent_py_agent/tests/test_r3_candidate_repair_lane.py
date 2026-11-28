"""候选索引沿历史车道唤醒、独立退避、原代末写与重启续办。"""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.background_shutdown import BackgroundCommitRefused
from agent_py_agent.agent.memory_store import candidate_index_repair
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.cli import gateway_loops
from agent_py_agent.tests.test_coordinator_global_index_compact import actual
from agent_py_agent.tests.test_v13_w0_harness import v13_native  # noqa: F401


def _source(tmp_path):
    home = owner_maintenance._default_identity_home(ensure_my_agent_home(tmp_path / 'home'))
    home.owner_memory_candidates_jsonl.write_text('')
    return home


def _dispatcher(home):
    dispatcher = object.__new__(gateway_loops._RequestDispatcher)
    dispatcher.bootstrap_agent = SimpleNamespace(home_paths=home, config=SimpleNamespace())
    dispatcher.paths = None
    dispatcher.context = SimpleNamespace()
    return dispatcher


def test_history_and_candidate_retry_independently_on_the_same_lane(tmp_path, monkeypatch):
    home = _source(tmp_path)
    candidate_index_repair.publish(home)
    dispatcher = _dispatcher(home)
    attempts = []

    def fail_history():
        attempts.append('history')
        raise ValueError('history projection fault')

    def advance(scoped, commit, **_options):
        attempts.append(('candidate', scoped.owner_id))
        commit(lambda: attempts.append('published'))
        return {'pending': True}

    monkeypatch.setattr(gateway_loops, '_maintain_gateway_history_repairs', fail_history)
    monkeypatch.setattr(owner_maintenance, '_advance_candidate_read_index', advance)
    dispatcher._history_repair_lane_step()
    assert attempts == ['history', ('candidate', home.owner_id), 'published']
    dispatcher._history_repair_lane_step()
    assert attempts.count('history') == 1 and attempts.count('published') == 2

    def fail_candidate(*args, **options):
        raise OSError('candidate projection fault')

    monkeypatch.setattr(owner_maintenance, '_advance_candidate_read_index', fail_candidate)
    monkeypatch.setattr(gateway_loops, '_maintain_gateway_history_repairs', lambda: attempts.append('healthy-history'))
    dispatcher._history_retry_at = 0
    dispatcher._history_repair_lane_step()
    dispatcher._history_repair_lane_step()
    assert dispatcher._candidate_repairs.backoff.consecutive_failures == 1
    assert attempts.count('healthy-history') == 2


def test_stop_between_prepare_and_original_commit_leaves_work_for_successor(tmp_path, monkeypatch):
    home = _source(tmp_path)
    dispatcher = _dispatcher(home)
    lanes = dispatcher.maintenance_lanes = gateway_loops._DispatcherMaintenanceLanes(dispatcher)
    idle, preparing, release = (threading.Event() for _ in range(3))
    written = []

    def advance(_home, commit, **_options):
        preparing.set()
        assert release.wait(5)
        commit(lambda: written.append(_home.owner_id))
        return {'pending': False}

    def step():
        value = dispatcher._history_repair_lane_step()
        if not preparing.is_set():
            idle.set()
            return gateway_loops.LaneIdle(60)
        return value

    monkeypatch.setattr(gateway_loops, '_maintain_gateway_history_repairs', lambda: None)
    monkeypatch.setattr(owner_maintenance, '_advance_candidate_read_index', advance)
    worker = threading.Thread(target=lanes._run, args=(gateway_loops._HISTORY_REPAIR_SITE, step))
    worker.start()
    try:
        assert idle.wait(5)
        candidate_index_repair.publish(home)
        assert preparing.wait(5)
    finally:
        lanes.stop(0)
        release.set()
        worker.join(5)
    assert not worker.is_alive() and written == []
    _dispatcher(home)._history_repair_lane_step()
    assert written == [home.owner_id]


def test_coordinated_repair_rechecks_original_owner_source_at_commit(tmp_path, monkeypatch):
    home = _source(tmp_path)
    candidate_index_repair.publish(home)
    written = []
    with actual(tmp_path, monkeypatch) as (base, _, source, close):
        candidate = gateway_loops._CandidateIndexRepairs(base, source.control.config, None, sources=source)

        def advance(scoped, commit, **_options):
            commit(lambda: written.append(scoped.owner_id))
            close()
            try:
                commit(lambda: written.append('stale'))
            except (ValueError, BackgroundCommitRefused):
                pass
            return {'pending': True}

        monkeypatch.setattr(owner_maintenance, '_advance_candidate_read_index', advance)
        candidate.step()
    assert written == [home.owner_id]


@pytest.mark.parametrize("expire_first_slice", [False, True])
def test_broken_source_is_reported_once_and_next_owner_can_finish(tmp_path, monkeypatch, capsys, expire_first_slice):
    import json

    from agent_py_agent.agent.memory_store import candidates, retention_scan_budget
    from agent_py_agent.agent.memory_store.candidates import CandidateService
    from agent_py_agent.agent.user_space.owner_resolver import (
        OwnerIdentity,
        ensure_owner_home,
        home_paths_with_owner,
    )
    from agent_py_agent.tests.test_memory_candidates import candidate

    bad = _source(tmp_path)
    healthy = home_paths_with_owner(bad, ensure_owner_home(bad.root, OwnerIdentity.local_user('repair-peer')))
    raw = json.dumps(candidate(0).to_record()) + '\n'
    broken = '{"broken":\n'
    bad.owner_memory_candidates_jsonl.write_text(broken)
    healthy.owner_memory_candidates_jsonl.write_text(raw)
    actual_advance = CandidateService.advance_read_index
    actual_parse = candidates._parse_candidate_line
    attempts, parsed = [], []
    now = 0.0

    def count(service, **kwargs):
        nonlocal now
        # 确定性覆盖已领取、尚未解析就用完时间的切片，下一拍仍须让其他 owner 先行。
        if expire_first_slice and not attempts:
            now = kwargs["budget"].deadline
        attempts.append(service.path)
        return actual_advance(service, **kwargs)

    def count_body(line, *args, **kwargs):
        parsed.append(line)
        return actual_parse(line, *args, **kwargs)

    monkeypatch.setattr(retention_scan_budget, 'time', SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(candidates, '_parse_candidate_line', count_body)
    monkeypatch.setattr(CandidateService, 'advance_read_index', count)
    monkeypatch.setattr(gateway_loops, '_maintain_gateway_history_repairs', lambda: None)
    dispatcher = _dispatcher(bad)
    for home in (bad, healthy):
        candidate_index_repair.publish(home)
    for _ in range(4):
        dispatcher._history_repair_lane_step()
    expected = [bad.owner_memory_candidates_jsonl, healthy.owner_memory_candidates_jsonl]
    if expire_first_slice:
        expected.append(bad.owner_memory_candidates_jsonl)
    assert attempts == expected
    assert parsed == ([raw, broken] if expire_first_slice else [broken, raw])
    assert CandidateService(healthy.owner_memory_candidates_jsonl).readonly_page().total == 1
    line, = [line for line in capsys.readouterr().err.splitlines() if line.startswith('[gateway-loop-error] ')]
    report = json.loads(line.removeprefix('[gateway-loop-error] '))
    assert report['category'] == 'data_corruption' and report['recoverable']
    assert report['error_code'] == 'CANDIDATE_INDEX_MAINTENANCE_FAILED'
    assert report['error_type'] == 'CandidateStoreCorruptError' and report['cause_type'] == 'JSONDecodeError'
    assert report['line'] == 2 and report['column'] == 1

    bad.owner_memory_candidates_jsonl.write_text(raw)
    candidate_index_repair.publish(bad)
    parsed.clear()
    dispatcher._history_repair_lane_step()
    assert attempts == [*expected, bad.owner_memory_candidates_jsonl]
    assert parsed == [raw]
    assert CandidateService(bad.owner_memory_candidates_jsonl).readonly_page().total == 1


def test_warming_publication_uses_original_http_deadline(v13_native, monkeypatch):  # noqa: F811
    import time

    from agent_py_agent.agent.gateway_parts.io import gateway_request_remaining_seconds
    from agent_py_agent.agent.memory_store.candidates import (
        CandidateIndexUnavailableError,
        CandidateService,
    )
    from agent_py_agent.tests.test_v13_w0_harness import v13_call

    server, _ = v13_native
    seen = []

    def refused(*args, **options):
        raise CandidateIndexUnavailableError.warming()

    def capture(home, *, deadline):
        remaining = gateway_request_remaining_seconds()
        assert remaining is not None and deadline is not None
        assert abs(deadline - time.monotonic() - remaining) < 0.1
        seen.append(home.owner_id)

    monkeypatch.setattr(CandidateService, 'readonly_page', refused)
    monkeypatch.setattr(candidate_index_repair, 'publish', capture)
    status, _ = v13_call(server, 'learning.candidates.list', {'kind': 'memory'}, user='deadline-reader')
    assert status == 503 and seen == ['providers/feishu/users/deadline-reader']

    def changed(*args, **options):
        raise CandidateIndexUnavailableError.changed()

    monkeypatch.setattr(CandidateService, 'readonly_page', changed)
    status, _ = v13_call(server, 'learning.candidates.list', {'kind': 'memory'}, user='deadline-reader')
    assert status == 503 and len(seen) == 1
