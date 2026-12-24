"""终态恢复只尝试当拍可取得的资源；未做的重结算留到下一拍。"""
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.gateway_parts import recovery
from agent_py_agent.agent.gateway_parts.io import read_json_file_report, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli.gateway_loops import _RequestDispatcher
from agent_py_agent.tests.kept_helpers import kept_bytes
from agent_py_agent.tests.test_takeover_p1_terminal_projection import (
    _ROWS,
    _assert_display,
    _legacy_row,
)


def _cursor_payload(paths, cursor):
    if kept_files.is_enabled(paths.root, scope="gateway"):
        return dict(recovery._KEPT_TERMINAL_CURSORS.get(cursor, {}))
    return read_json_file_report(cursor).payload


def _projection_lane(tmp_path):
    dispatcher = object.__new__(_RequestDispatcher)
    dispatcher.paths = gateway_paths_from_root(tmp_path)
    dispatcher.paths.terminal.mkdir(parents=True)
    dispatcher.bootstrap_agent = SimpleNamespace(config=SimpleNamespace(retention_scan_slice_ms=25))
    dispatcher._terminal_projection_startup = True
    return dispatcher


def test_contended_projection_writer_yields_without_consuming_startup_scan(tmp_path):
    with kept_files.writable_process_scope(False):
        _run_contended_projection_writer_yields(tmp_path)


def _run_contended_projection_writer_yields(tmp_path):
    dispatcher = _projection_lane(tmp_path)
    index = RecoveryPendingIndex(dispatcher.paths.root)
    with index.connect():
        pass
    entered, returned = threading.Event(), threading.Event()
    failures = []

    def project():
        entered.set()
        try:
            dispatcher._project_terminals_once()
        except Exception as exc:
            failures.append(exc)
        finally:
            returned.set()

    worker = threading.Thread(target=project)
    try:
        with locked_json_path(index.path):
            worker.start()
            assert entered.wait(5)
            assert returned.wait(3), "索引写者仍持锁时终态维护片未交还"
            assert failures == [] and dispatcher._terminal_projection_startup
    finally:
        worker.join(timeout=5)
    assert not worker.is_alive()
    dispatcher._project_terminals_once()
    assert not dispatcher._terminal_projection_startup


def test_slow_terminal_settlement_resumes_at_the_last_attempted_canonical(tmp_path, monkeypatch):
    with kept_files.writable_process_scope(False):
        _run_slow_terminal_settlement_resumes(tmp_path, monkeypatch)


def _run_slow_terminal_settlement_resumes(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path)
    originals = {}
    for row in _ROWS[:4]:
        doc = _legacy_row(row)
        name = doc['id'] + '.json'
        canonical, projection = paths.terminal / name, getattr(paths, doc['status']) / name
        write_json_file_atomic(canonical, doc)
        write_json_file_atomic(projection, doc)
        write_json_file_atomic(paths.responses / name, doc['terminal_response'])
        originals[canonical] = doc, kept_bytes(canonical), projection

    index = RecoveryPendingIndex(paths.root)
    index.refresh("terminal", paths.terminal, force=True)
    original_pending = index.page("terminal")
    order = sorted(originals)
    assert [key for key, _ in original_pending] == [canonical.stem for canonical in order]

    now = [time.monotonic()]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    settle = recovery._recover_and_release_actor
    settles = []

    def slow(paths, canonical, *args, **kwargs):
        settles.append(canonical)
        try:
            return settle(paths, canonical, *args, **kwargs)
        finally:
            now[0] += 0.030

    monkeypatch.setattr(recovery, '_recover_and_release_actor', slow)
    cursor = paths.root / 'projection_state' / 'terminal_cursor.json'
    for canonical in order:
        assert recovery.repair_gateway_terminal_projections(paths, agent=None, limit=16, slice_ms=25) == (1, [])
        progress = _cursor_payload(paths, cursor)
        assert progress['last_name'] == canonical.name
        # 原结算已落盘，本片到期时保留索引确认责任。
        assert not progress['caught_up'] and index.page("terminal") == original_pending
    for canonical, (doc, unchanged, projection) in originals.items():
        assert kept_bytes(canonical) == unchanged
        _assert_display(json.loads(kept_bytes(projection)), doc)
        assert recovery._terminal_projection_marker_matches(paths, canonical)

    now[0] = max(recovery._TERMINAL_RETRY[canonical][2] for canonical in order)
    assert recovery.repair_gateway_terminal_projections(paths, agent=None, limit=16, slice_ms=25) == (0, [])
    assert settles == order
    assert not index.page("terminal") and _cursor_payload(paths, cursor)['caught_up']


@contextmanager
def _hold_canonical_reader(canonical, monkeypatch, on_attempt=None):
    from agent_py_agent.agent.gateway_parts import io as gateway_io

    if kept_files.active_ref(canonical) is not None:
        read_with_stat = kept_files.read_with_stat
        active = [True]

        def busy_kept_read(path, *args, **kwargs):
            if active[0] and Path(path) == canonical:
                if on_attempt is not None:
                    on_attempt()
                raise BlockingIOError("original_file_transition_busy")
            return read_with_stat(path, *args, **kwargs)

        monkeypatch.setattr(kept_files, "read_with_stat", busy_kept_read)
        try:
            yield
        finally:
            active[0] = False
        return
    reading, release = threading.Event(), threading.Event()
    read_bytes = gateway_io._read_raw_file_bytes

    def pause_original_reader(path):
        if Path(path) == canonical and not reading.is_set():
            reading.set()
            assert release.wait(20)
        return read_bytes(path)

    monkeypatch.setattr(gateway_io, "_read_raw_file_bytes", pause_original_reader)
    with ThreadPoolExecutor(max_workers=1) as reader:
        original = reader.submit(read_json_file_report, canonical)
        try:
            assert reading.wait(10)
            yield
        finally:
            release.set()
            assert original.result(timeout=5).payload["id"] == canonical.stem


@pytest.mark.parametrize("held", ["turn", "canonical"])
def test_busy_turn_keeps_its_ticket_while_the_same_slice_projects_a_healthy_turn(tmp_path, monkeypatch, held):
    from agent_py_agent.agent.backends.base import EchoBackend
    from agent_py_agent.agent.gateway_parts import gateway_paths, io, request_client
    from agent_py_agent.tests.test_gateway_terminal_projection_scan import (
        _marker_path,
        _projection_path,
        _submit_real_terminal,
    )
    from agent_py_agent.tests.test_local_store_gateway_recovery import (
        _ensure_gateway_dirs,
        _make_recovery_agent,
    )

    agent = _make_recovery_agent(tmp_path)
    paths = gateway_paths(agent)
    _ensure_gateway_dirs(paths)
    turn_ids = ("replay-w01", "replay-w02")
    issued = iter(turn_ids)
    monkeypatch.setattr(request_client, "new_gateway_request_id", lambda: next(issued))
    model_calls = []
    generate = EchoBackend.generate

    def count_generate(self, *args, **kwargs):
        model_calls.append(self.name)
        return generate(self, *args, **kwargs)

    monkeypatch.setattr(EchoBackend, "generate", count_generate)
    originals = {}
    for turn_id in turn_ids:
        assert _submit_real_terminal(agent, paths) == turn_id
        canonical = paths.terminal / f"{turn_id}.json"
        originals[canonical] = kept_bytes(canonical)
        marker = _marker_path(paths, turn_id)
        if kept_files.will_use_kept(marker):
            kept_files.remove(marker, missing_ok=True)
        marker.unlink(missing_ok=True)
        proj = _projection_path(paths, turn_id)
        if kept_files.will_use_kept(proj):
            kept_files.remove(proj, missing_ok=True)
        proj.unlink(missing_ok=True)
    call_count = len(model_calls)
    assert call_count >= len(turn_ids)

    entered = threading.Event()
    holder = threading.get_ident()
    index = RecoveryPendingIndex(paths.root)
    index.refresh("terminal", paths.terminal, force=True)
    canonical = paths.terminal / f"{turn_ids[0]}.json"
    first_ticket = []

    def observe_attempt():
        if threading.get_ident() != holder and not entered.is_set():
            first_ticket.append(dict(index.page("terminal"))[turn_ids[0]])
            entered.set()

    if held == "turn":
        turn_path = io._turn_transition_path

        def observed_turn_path(owner_paths, turn_id):
            if turn_id == turn_ids[0]:
                observe_attempt()
            return turn_path(owner_paths, turn_id)

        monkeypatch.setattr(io, "_turn_transition_path", observed_turn_path)
        holder_scope = io.gateway_turn_transition(paths, turn_ids[0])
    else:
        def observed_canonical_read(path, **options):
            if path == canonical and options.get("context") == "gateway.recovery.terminal.read":
                observe_attempt()
            return read_json_file_report(path, **options)

        monkeypatch.setattr(recovery, "read_json_file_report", observed_canonical_read)
        holder_scope = _hold_canonical_reader(canonical, monkeypatch, on_attempt=observe_attempt)

    now = [time.monotonic()]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])

    def tick():
        return recovery.repair_gateway_terminal_projections(paths, agent=agent, limit=16, slice_ms=25)

    with ThreadPoolExecutor(max_workers=1) as executor, holder_scope:
        pending = executor.submit(tick)
        assert entered.wait(10)
        assert pending.result(timeout=1) == (1, [])
        if held == "canonical":
            with io.try_gateway_turn_transition(paths, turn_ids[0]) as acquired:
                assert acquired
        assert index.page("terminal") == ((turn_ids[0], first_ticket[0]),)
        assert not recovery._terminal_projection_marker_matches(paths, canonical)
        assert recovery._terminal_projection_marker_matches(paths, paths.terminal / "replay-w02.json")
        cursor = _cursor_payload(paths, paths.root / "projection_state" / "terminal_cursor.json")
        assert cursor["last_name"] == "replay-w02.json" and not cursor["caught_up"]

    # 锁已释放，原待核版本仍须等到退避截止才能重试。
    version, _, retry_at = recovery._TERMINAL_RETRY[canonical]
    assert version == first_ticket[0] and retry_at > now[0]
    assert tick() == (0, [])
    assert index.page("terminal") == ((turn_ids[0], version),)
    assert not recovery._terminal_projection_marker_matches(paths, canonical)

    now[0] = retry_at
    assert tick() == (1, [])
    assert not index.page("terminal")
    for canonical, original in originals.items():
        assert recovery._terminal_projection_marker_matches(paths, canonical)
        assert kept_bytes(canonical) == original
    assert len(model_calls) == call_count
