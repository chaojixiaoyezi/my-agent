"""998: 正常状态展示与维护观测的每轮调用数、下一轮变化。"""

import json
from types import SimpleNamespace
from unittest.mock import patch

from agent_py_agent.agent.gateway_parts import (
    http_handlers,
    input_delivery_service,
    recovery,
    status_model_summary,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.runtime_db import operation_index_maintenance
from agent_py_agent.agent.scheduler import history_index
from agent_py_agent.agent.settings import model_profiles, shared_model_catalog
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.automatic_storage_upgrade import AutomaticStorageUpgrade
from agent_py_agent.tests.kept_helpers import put_kept


def _count_view(tmp_path):
    paths = SimpleNamespace(root=tmp_path, inbox=tmp_path / "pending", processing=tmp_path / "processing")
    paths.inbox.mkdir()
    paths.processing.mkdir()
    return http_handlers._StatusRequestCounts(paths)


def _build_counts(view):
    entry = view._scope(str(view.paths.root), view.build, view.stamp)
    return view._build_and_publish(entry, raise_errors=True, export=False)


def test_status_page_reads_one_stamp_before_and_one_after(tmp_path):
    view = _count_view(tmp_path)
    (view.paths.inbox / "first.json").write_text("{}")
    with patch.object(view, "stamp", wraps=view.stamp) as observed:
        frame = _build_counts(view)
        assert observed.call_count == 2
        assert frame.coverage == "complete"
        assert frame.data == {"pending": 1, "processing": 0}


def test_status_page_sees_new_generation_on_next_build(tmp_path, monkeypatch):
    view = _count_view(tmp_path)
    generation = [0]
    monkeypatch.setattr(view, "stamp", lambda: (("sample", generation[0]), ("sample", 0)))
    assert _build_counts(view).data["pending"] == 0
    (view.paths.inbox / "next.json").write_text("{}")
    generation[0] += 1
    frame = _build_counts(view)
    assert frame.coverage == "complete"
    assert frame.data["pending"] == 1


def test_status_page_preserves_independent_post_read_stamp(tmp_path, monkeypatch):
    view = _count_view(tmp_path)
    generation = [0]
    monkeypatch.setattr(view, "stamp", lambda: (("sample", generation[0]), ("sample", 0)))
    original = http_handlers.gateway_request_counts

    def count_and_publish(paths, *, require_readable, count_directory):
        counts = original(paths, require_readable=require_readable, count_directory=count_directory)
        (paths.inbox / "arrived.json").write_text("{}")
        generation[0] += 1
        return counts

    monkeypatch.setattr(http_handlers, "gateway_request_counts", count_and_publish)
    assert _build_counts(view).coverage == "partial"


def test_record_stamps_resolve_each_requested_family_once(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    receipts = paths.root / "input_receipts"
    with kept_files.writable_process_scope():
        try:
            for folder in (paths.inbox, paths.processing, receipts):
                assert kept_files.active_dir(folder) is not None
            view = http_handlers._StatusRequestCounts(paths)
            with patch.object(kept_files, "_ensure_family_active", wraps=kept_files._ensure_family_active) as lookup:
                assert view.stamp() == (("kept", 0), ("kept", 0))
                assert input_delivery_service._hot_area_stamp(paths) == ((0, 0, 0, 0), (0, 0, 0, 0))
                assert input_delivery_service._receipt_directory_stamp(receipts) == (0, 0, 0, 0)
                assert lookup.call_count == 5
        finally:
            kept_files.close_connections(paths.root, scope="gateway")


def test_record_stamps_see_committed_processing_on_next_read(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    with kept_files.writable_process_scope():
        try:
            assert kept_files.active_dir(paths.inbox) is not None and kept_files.active_dir(paths.processing) is not None
            view = http_handlers._StatusRequestCounts(paths)
            previous = view.stamp()
            previous_hot = input_delivery_service._hot_area_stamp(paths)
            put_kept(paths.processing / "turn.json", {"id": "turn", "status": "processing"})
            current = view.stamp()
            assert current[0] == previous[0]
            assert current[1][1] > previous[1][1]
            assert input_delivery_service._hot_area_stamp(paths) != previous_hot
        finally:
            kept_files.close_connections(paths.root, scope="gateway")


def _index_lane(tmp_path, monkeypatch):
    owner = tmp_path / "owner"
    owner.mkdir()
    agent = SimpleNamespace(config=SimpleNamespace(runtime_db_operation_index_budget_ms=20))
    worker = AutomaticStorageUpgrade(agent, tmp_path, None, 60)
    monkeypatch.setattr(worker, "_next_store", lambda _owner, _idle: None)
    return owner, worker


def _index_turn(worker, owner):
    worker._store_progress.clear()
    worker._advance_owner(owner, lambda: True)


def test_index_lane_does_not_repeat_an_empty_owner_probe(tmp_path, monkeypatch):
    owner, worker = _index_lane(tmp_path, monkeypatch)
    with patch.object(operation_index_maintenance, "advance_owner_operation_created_index",
                      wraps=operation_index_maintenance.advance_owner_operation_created_index) as inspect:
        _index_turn(worker, owner)
        _index_turn(worker, owner)
    assert inspect.call_count == 1


def test_index_lane_observes_new_database_on_next_turn(tmp_path, monkeypatch):
    owner, worker = _index_lane(tmp_path, monkeypatch)
    _index_turn(worker, owner)
    (owner / "runtime.db").touch()
    with patch.object(operation_index_maintenance, "advance_owner_operation_created_index",
                      return_value={"status": "already_present"}) as inspect:
        _index_turn(worker, owner)
    assert inspect.call_count == 1


def test_index_lane_asks_a_database_file_once_however_often_it_is_written(tmp_path, monkeypatch):
    owner, worker = _index_lane(tmp_path, monkeypatch)
    database = owner / "runtime.db"
    database.write_text("first")
    answers = [{"status": "deferred", "reason": "sqlite_write_busy"}, {"status": "installed"}, {"status": "already_present"}]
    with patch.object(operation_index_maintenance, "advance_owner_operation_created_index", side_effect=answers) as inspect:
        _index_turn(worker, owner)
        _index_turn(worker, owner)
        for text in ("second", "third"):
            database.write_text(text)
            _index_turn(worker, owner)
        assert inspect.call_count == 2  # 没装成的再问一次，装好以后不再问
        copy = owner / "runtime.db.compact"
        copy.write_text("third")
        copy.replace(database)
        _index_turn(worker, owner)
    assert inspect.call_count == 3


def test_terminal_audit_reads_canonical_row_only_once(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    canonical = paths.terminal / "turn.json"
    with kept_files.writable_process_scope():
        try:
            put_kept(canonical, {"id": "turn", "status": "done"})
            with (patch.object(kept_files, "exists", wraps=kept_files.exists) as existence,
                  patch.object(kept_files, "stat_file", wraps=kept_files.stat_file) as version):
                observed = recovery._terminal_marker_audit_stamps(paths, canonical)
            reads = sum(call.args == (canonical,) for call in (*existence.call_args_list, *version.call_args_list))
            assert reads == 1
            assert observed[0][0] == "kept"
        finally:
            kept_files.close_connections(paths.root, scope="gateway")


def test_terminal_audit_observes_the_next_canonical_revision(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    canonical = paths.terminal / "turn.json"
    with kept_files.writable_process_scope():
        try:
            put_kept(canonical, {"id": "turn", "status": "done"})
            before = recovery._terminal_marker_audit_stamps(paths, canonical)
            put_kept(canonical, {"id": "turn", "status": "done", "summary": "published"})
            after = recovery._terminal_marker_audit_stamps(paths, canonical)
            assert before[0] != after[0]
            assert before[1:] == after[1:]
        finally:
            kept_files.close_connections(paths.root, scope="gateway")


def _history_page(tmp_path, monkeypatch):
    source = tmp_path / "history.jsonl"
    source.write_bytes(b'{"run_id":"first"}\n')
    owner = {"provider": "local", "kind": "main", "id": "local/main"}
    index = history_index.SchedulerHistoryIndex(source, owner, None, read_only=True)
    head = history_index._snapshot(source)
    state = {**head, "line_index": True, "owner": owner, "cursor": source.stat().st_size, "generation": 1}
    monkeypatch.setattr(index, "_probe", lambda *, deadline: state)
    return index


def test_completed_history_compares_its_current_observation_once(tmp_path, monkeypatch):
    index = _history_page(tmp_path, monkeypatch)
    with patch.object(index, "_matches", wraps=index._matches) as compares:
        checkpoint = index.checkpoint()
    assert checkpoint.complete
    assert compares.call_count == 1


def test_history_append_is_checked_again_on_the_next_page(tmp_path, monkeypatch):
    index = _history_page(tmp_path, monkeypatch)
    prior = index.checkpoint()
    with index.source.open("ab") as stream:
        stream.write(b'{"run_id":"second"}\n')
    current = index.checkpoint()
    assert prior.complete and not current.complete
    assert current.cursor == prior.cursor < current.size


def _display_server(tmp_path, monkeypatch):
    home = SimpleNamespace(config_dir=tmp_path, owner_provider="local", owner_kind="user", owner_id="sample")
    server = SimpleNamespace(agent=SimpleNamespace(home_paths=home, config=SimpleNamespace()))
    monkeypatch.setattr(status_model_summary, "read_model_profiles", lambda path: {"selected": "default", "profiles": {}})
    keys = ("00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002")
    models = dict(zip(keys, ("Model A", "Model B"), strict=True))
    monkeypatch.setattr(shared_model_catalog, "_admin_profiles", lambda home, once_per_step=False: {"profiles": models})

    def public(data, _config):
        rows = [{"id": key, "model_name": name, "available": True} for key, name in data["profiles"].items()]
        return {"selected": "default", "profiles": [{"id": "default", "model_name": "Local", "available": True}, *rows]}

    monkeypatch.setattr(model_profiles, "public_model_profiles", public)
    return server, keys


def _publish_label(home, key):
    shared_id = "shared:" + key
    catalog = {"schema": "shared_model_catalog.v1", "profiles": [shared_id], "initial_profile": shared_id}
    shared_model_catalog.shared_catalog_path(home).write_text(json.dumps(catalog), encoding="utf-8")


def test_status_reads_public_catalog_once_per_frame(tmp_path, monkeypatch):
    server, keys = _display_server(tmp_path, monkeypatch)
    _publish_label(server.agent.home_paths, keys[0])
    with patch.object(shared_model_catalog, "_read_catalog", wraps=shared_model_catalog._read_catalog) as reads:
        summary = status_model_summary.status_model_summary(server, trusted=True)
    assert reads.call_count == 1
    assert summary == {"model_configured": True, "default_model": "Model A"}


def test_next_status_refresh_reads_the_new_public_label(tmp_path, monkeypatch):
    server, keys = _display_server(tmp_path, monkeypatch)
    _publish_label(server.agent.home_paths, keys[0])
    assert status_model_summary.status_model_summary(server, trusted=True)["default_model"] == "Model A"
    _publish_label(server.agent.home_paths, keys[1])
    assert status_model_summary.status_model_summary(server, trusted=True)["default_model"] == "Model B"


def test_status_samples_two_marked_families_on_one_connection(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    with kept_files.writable_process_scope():
        try:
            for folder in (paths.inbox, paths.processing):
                assert kept_files.active_dir(folder) is not None
            view = http_handlers._StatusRequestCounts(paths)
            with patch.object(kept_files, "_borrow_read_connection", wraps=kept_files._borrow_read_connection) as borrow:
                observed = view.stamp()
            assert borrow.call_count == 1
            assert observed == (("kept", 0), ("kept", 0))
        finally:
            kept_files.close_connections(paths.root, scope="gateway")


def test_status_keeps_the_real_directory_for_unmigrated_family(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.processing.mkdir(parents=True)
    try:
        with kept_files.writable_process_scope():
            put_kept(paths.inbox / "first.json", {"id": "first"})
        with kept_files.writable_process_scope(False):
            assert kept_files.active_dir(paths.processing) is None
            view = http_handlers._StatusRequestCounts(paths)
            pending, processing = view.stamp()
            assert pending[0] == "kept"
            stat = paths.processing.stat()
            assert processing == (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    finally:
        kept_files.close_connections(paths.root, scope="gateway")
