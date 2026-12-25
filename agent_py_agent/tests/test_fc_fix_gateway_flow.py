"""Ordinary gateway maintenance after the move to kept files."""
from types import SimpleNamespace
from unittest.mock import Mock

from agent_py_agent.agent.gateway_parts import compact_operations
from agent_py_agent.agent.user_space import kept_files


def test_idle_compact_reads_one_kept_name_and_releases_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(compact_operations, "time", SimpleNamespace(monotonic=lambda: 10))
    threads = Mock()
    threads.load_report.return_value = (None, "missing")
    store = SimpleNamespace(storage=SimpleNamespace(root=tmp_path, threads_dir=tmp_path / "threads"), threads=threads)
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=tmp_path), conversation_store=store,
                            config=SimpleNamespace(memory_compact_idle_max_per_tick=1))
    page = Mock(side_effect=[(("thread-a.json",), "thread-a.json", False), (("thread-b.json",), "", True)])
    monkeypatch.setattr(kept_files, "active_dir", lambda _: True)
    monkeypatch.setattr(kept_files, "listing_page", page)
    cursor = {}
    for _ in range(2):
        compact_operations._compact_snapshot(agent, None, [], cursor, None)
    assert [c.kwargs for c in page.call_args_list] == [
        {"after": "", "limit": 1}, {"after": "thread-a.json", "limit": 1},
    ]
    assert [c.args[0] for c in threads.load_report.call_args_list] == ["thread-a", "thread-b"]
    assert compact_operations._compact_snapshot(SimpleNamespace(), None, [], cursor, None)["checked"] == 0


def test_recheck_rotates_existing_same_owner_rows_and_honors_slice(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import inbox_fairness
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir(parents=True)
    with kept_files.transaction(paths.root) as conn:
        conn.executemany(
            "INSERT INTO gateway_inbox_reservations(request_id,owner_key,source,created_at,bytes) VALUES (?,?,?,?,?)",
            [("one", "local", "request", 1, 1), ("two", "local", "request", 2, 1)],
        )
    monkeypatch.setattr(inbox_fairness, "time", SimpleNamespace(time=lambda: 100, monotonic=lambda: 10))
    seen = Mock(return_value=True)
    monkeypatch.setattr(inbox_fairness, "_has_source", seen)
    monkeypatch.setattr(kept_files, "is_enabled", lambda root, *, scope: True)
    inbox_fairness._reap_page(paths, 1, {}, 0)
    seen.assert_not_called()
    inbox_fairness._reap_page(paths, 1, {}, 1000)
    inbox_fairness._reap_page(paths, 1, {}, 1000)
    assert [c.args[1] for c in seen.call_args_list] == ["one", "two"]


def test_closing_scan_pages_then_reuses_unchanged_empty_result(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import closing_deadline as closing

    paths = SimpleNamespace(processing=tmp_path / "processing")
    pages = Mock(side_effect=[(("a.json",), "a.json", False), (("b.json",), "", True), ((), "", True)])
    read = Mock(return_value=SimpleNamespace(load_error=None, payload={"status": "processing"}))
    monkeypatch.setattr(kept_files, "active_dir", lambda _: True)
    monkeypatch.setattr(kept_files, "change_token", lambda _: 1)
    monkeypatch.setattr(kept_files, "listing_page", pages)
    monkeypatch.setattr(closing, "read_json_file_report", read)
    monkeypatch.setattr(closing, "time", SimpleNamespace(monotonic=lambda: 10))
    monkeypatch.setattr(closing._DeadlineScan, "_ENTRY_LIMIT", 1)
    monkeypatch.setattr(closing._DeadlineScan, "_seen", {})
    monkeypatch.setattr(closing._DeadlineScan, "_MAX_MS", 0)
    assert not closing.evaluate_closing_deadlines(paths, None, now=1)["complete"]
    pages.assert_not_called()
    monkeypatch.setattr(closing._DeadlineScan, "_MAX_MS", 1000)
    assert [closing.evaluate_closing_deadlines(paths, None, now=1)["checked"] for _ in range(4)] == [1, 1, 0, 0]
    assert [c.kwargs["after"] for c in pages.call_args_list] == ["", "a.json", "b.json"]
    assert [c.args[0].name for c in read.call_args_list] == ["a.json", "b.json"]


def test_targeted_receipt_page_requires_a_separate_domain_proof(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import input_delivery_service, recovery_pending_index
    from agent_py_agent.cli import gateway_loops
    from agent_py_agent.cli.gateway_loop_backoff import LaneIdle

    paths = SimpleNamespace(root=tmp_path)
    index = Mock()
    index.versions.return_value = (("first", 1, 0),)
    index.settled.side_effect = [False, True]
    monkeypatch.setattr(input_delivery_service, "RecoveryPendingIndex", Mock(return_value=index))
    monkeypatch.setattr(recovery_pending_index, "RecoveryPendingIndex", Mock(return_value=index))
    monkeypatch.setattr(kept_files, "is_family_marked", lambda root, family: True)
    summary = input_delivery_service._reconcile_input_receipt_slice(
        paths, None, 1, 1, None, None, target_ids=("first",),
    )
    assert summary["receipt_page_settled"] and not summary.get("receipt_domain_settled")
    dispatcher = object.__new__(gateway_loops._RequestDispatcher)
    dispatcher.paths = paths
    dispatcher._reconcile_backoff = None
    dispatcher._run_lane_segment_result = Mock(return_value=(0, summary))
    assert type(dispatcher._reconcile_lane_step(target_ids=("first",))) is float
    assert isinstance(dispatcher._reconcile_lane_step(target_ids=("first",)), LaneIdle)
    assert [c.args for c in index.settled.call_args_list] == [("receipt", tmp_path / "input_receipts")] * 2


def test_processing_stats_do_not_select_the_body_and_the_legacy_tail_is_its_last_line(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import permission_bridge, request_context
    from agent_py_agent.tests.kept_helpers import put_kept

    paths = SimpleNamespace(processing=tmp_path / "requests" / "processing")
    path = paths.processing / "one.json"
    payload = b'{"id":"one"}'
    put_kept(path, payload)
    chunks = tmp_path / "requests" / "done" / "one.chunks.jsonl"
    put_kept(chunks, b"first\nlast\n")
    monkeypatch.setattr(permission_bridge, "gateway_chunk_path_candidates", lambda chunk: (chunks,))
    monkeypatch.setattr(permission_bridge, "_APPROVAL_LEGACY_CHUNK_TAIL_BYTES", 5)
    queries = []
    with kept_files.transaction(tmp_path) as conn:
        conn.set_trace_callback(queries.append)
        try:
            observed = request_context._observe_processing_candidates(paths, None)
            tail, info = kept_files.read_with_stat(chunks, tail_bytes=5)
            assert permission_bridge._legacy_approval_deadline(tmp_path / "receipt", {"request_id": "one"}) is None
        finally:
            conn.set_trace_callback(None)
    stamp = kept_files.stat_file(path)
    assert observed == [(path, (0, 0, len(payload), stamp.st_mtime_ns, stamp.revision))]
    assert (tail, info.st_size) == (b"last\n", 11)
    selects = [q.lower() for q in queries if " from kept_files where " in q.lower()]
    # 流记录是压缩存的，取末尾也要整条解开；数处理中的请求则只看长度，不把正文带出来。
    processing = [q for q in selects if "gateway_request_processing" in q]
    assert len(processing) == 1 and "key, mtime_ns, revision, length(body)" in processing[0]


def test_kept_terminal_is_evidence_only_while_no_live_request_remains(tmp_path):
    from agent_py_agent.agent.gateway_parts import input_turn_retention as retention
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.tests.kept_helpers import put_kept

    paths = gateway_paths_from_root(tmp_path)
    row = {"id": "turn", "schema_version": "gateway_terminal_request.v1", "turn_phase": "closed",
           "status": "done", "completed_at": 1}
    put_kept(paths.terminal / "turn.json", row)
    assert not (paths.terminal / "turn.json").exists()
    assert retention._terminal(paths, "turn", before=2)
    put_kept(paths.processing / "turn.json", {"id": "turn", "status": "processing"})
    assert not retention._terminal(paths, "turn", before=2)


def test_mixed_terminal_sources_are_preserved_and_counted(tmp_path):
    from agent_py_agent.agent.gateway_parts import input_turn_retention as retention
    from agent_py_agent.tests.test_r8_input_turn_retention import _case

    paths, receipt, ref = _case(tmp_path)
    old = paths.terminal / (receipt.target_turn_id + ".json")
    old.parent.mkdir(parents=True, exist_ok=True)
    previous = b'{"id":"turn-001"}'
    old.write_bytes(previous)
    result = retention.retire_turn_refs_slice(paths, before=receipt.updated_at + 1, max_entries=128, max_ms=1000)
    assert not result["errors"]
    assert result["protected"] == {"INPUT_TURN_REF_TERMINAL_SOURCE_CONFLICT": 1}
    assert result["archived_entries"] == 0 and ref.exists() and old.read_bytes() == previous


def test_direct_and_workspace_virtual_threads_are_in_conversation_snapshot(tmp_path):
    from agent_py_agent.agent.gateway_parts.background_resource_report import (
        _discover_conversation_snapshot,
    )
    from agent_py_agent.tests.kept_helpers import put_kept

    owner = tmp_path / "owners" / "local" / "reader"
    owner.mkdir(parents=True)
    direct = owner / "conversations"
    workspace = owner / "workspace" / "runtime" / "workspaces" / "desk" / "conversations"
    for root in (direct, workspace):
        put_kept(root / "threads" / "one.json", {"thread_id": "one"})
        assert not root.exists()
    with kept_files.writable_process_scope(False):
        snapshot = _discover_conversation_snapshot(owner, None, ())
    assert not snapshot.discovery_error and not snapshot.wake_error
    assert {root for root, _ in snapshot.stores} == {direct, workspace}
    assert not direct.exists() and not workspace.exists()
