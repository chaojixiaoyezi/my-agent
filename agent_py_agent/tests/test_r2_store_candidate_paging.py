"""候选排序索引的有界热路径、旧格式建索引及并发回收回归。"""

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from agent_py_agent.agent.memory_store import candidate_ledger, candidate_page_index, candidates
from agent_py_agent.tests.test_memory_candidates import candidate


def _with_status(row, status):
    event = {**row.status_history[-1], "status": status}
    return replace(row, status=status, status_history=[*row.status_history, event])


def _rows(count):
    # 物理记录顺序故意不同于业务倒序，同时覆盖同创建时间的身份排序。
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return [
        _with_status(
            replace(candidate(i), created_at=(start + timedelta(seconds=(i * 17) % 29)).isoformat()),
            "rejected" if i % 3 == 0 else "pending_review",
        )
        for i in range(count)
    ]


def _write(service, rows):
    with service._locked_candidates():
        candidates._write_candidates_unlocked(service.path, rows, admission=candidates._NullAdmission())


def _entry_limited_slice():
    # 精确验收 128 条一片；墙钟边界在独立预算测试中验证。
    from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget

    return replace(RetentionScanBudget.default(), deadline=float("inf"))


def _rank(row):
    return row.created_at, row.candidate_id


def _no_full_parse(monkeypatch):
    def fail(*_args, **_kwargs):
        pytest.fail("读取执行了整表加载、同候选锁等待或写侧状态摘要")

    monkeypatch.setattr(candidates, "_candidate_state_digest", fail)
    monkeypatch.setattr(candidates, "_parse_candidate_ledger", fail)
    monkeypatch.setattr(candidates.CandidateService, "_locked_candidates", fail)


def test_fresh_page_uses_only_selected_bodies_and_persists_after_reopen(tmp_path, monkeypatch):
    path = tmp_path / "candidates.jsonl"
    source_rows = _rows(240)
    _write(candidates.CandidateService(path), source_rows)
    body_reads = []
    read = candidate_ledger._read_candidate_row

    def observe(index, reference, **opts):
        body_reads.append(reference["ref"])
        return read(index, reference, **opts)

    monkeypatch.setattr(candidate_ledger, "_read_candidate_row", observe)
    _no_full_parse(monkeypatch)
    service = candidates.CandidateService(path)
    statuses = {"rejected"}
    expected = sorted((r for r in source_rows if r.status in statuses), key=_rank, reverse=True)
    page = service.readonly_page(statuses=statuses, limit=11)
    assert len(body_reads) == 11
    assert [row.candidate_id for row in page.rows] == [row.candidate_id for row in expected[:11]]
    assert page.total == len(expected) and page.next_cursor == _rank(expected[10])
    assert service.stats()["total"] == len(source_rows)
    assert service.readonly_get(page.rows[0].candidate_id).candidate_id == expected[0].candidate_id
    second = service.readonly_page(statuses=statuses, limit=11, before=page.next_cursor)
    assert len(body_reads) == 23
    assert [row.candidate_id for row in second.rows] == [row.candidate_id for row in expected[11:22]]
    assert second.generation == page.generation


def test_old_v2_backfill_is_resumable_and_concurrent_mutation_updates_covered_rows(tmp_path, monkeypatch):
    path = tmp_path / "candidates.jsonl"
    rows = _rows(300)
    service = candidates.CandidateService(path)
    with monkeypatch.context() as old:
        old.setattr(candidate_page_index, "plan_page_index", lambda _rows, root, _changes: root)
        _write(service, rows)
    with pytest.raises(candidates.CandidateIndexUnavailableError, match="正在准备"):
        service.readonly_page(limit=3)
    assert not service.advance_read_index(budget=_entry_limited_slice())
    # 一个已覆盖行改状态，第二个未覆盖行改排序字段，追加仍未纳入首个检查点。
    with service._locked_candidates():
        current = service._load_unlocked()
        current[3] = _with_status(current[3], "pending_review")
        current[150] = replace(current[150], created_at="2027-01-01T00:00:00+00:00")
        current.append(replace(candidate(999), created_at="2028-01-01T00:00:00+00:00"))
        candidates._write_candidates_unlocked(path, current, admission=candidates._NullAdmission())
    reopened = candidates.CandidateService(path)
    assert not reopened.advance_read_index(budget=_entry_limited_slice())
    assert reopened.advance_read_index(budget=_entry_limited_slice())
    page = reopened.readonly_page(limit=4)
    assert [row.candidate_id for row in page.rows[:2]] == [candidate(999).candidate_id, rows[150].candidate_id]
    assert page.total == 301
    rejected = reopened.readonly_page(statuses={"rejected"}, limit=128)
    assert rows[3].candidate_id not in {row.candidate_id for row in rejected.rows}


def test_legacy_offsets_are_resumable_exact_and_generation_bound(tmp_path, monkeypatch):
    path = tmp_path / "candidates.jsonl"
    rows = _rows(300)
    path.write_text("".join(json.dumps(row.to_record()) + "\n" for row in rows))
    service = candidates.CandidateService(path)
    with pytest.raises(candidates.CandidateIndexUnavailableError):
        service.readonly_page(limit=10)
    assert not service.advance_read_index(budget=_entry_limited_slice())
    resumed = candidates.CandidateService(path)
    assert not resumed.advance_read_index(budget=_entry_limited_slice())
    assert resumed.advance_read_index(budget=_entry_limited_slice())
    with monkeypatch.context() as read_only:
        _no_full_parse(read_only)
        statuses = {"pending_review"}
        expected = sorted((row for row in rows if row.status in statuses), key=_rank, reverse=True)
        page = resumed.readonly_page(statuses=statuses, limit=10)
        assert [row.candidate_id for row in page.rows] == [row.candidate_id for row in expected[:10]]
        assert page.total == len(expected) and page.next_cursor == _rank(expected[9])
        following = resumed.readonly_page(statuses=statuses, limit=10, before=page.next_cursor)
        assert [row.candidate_id for row in following.rows] == [row.candidate_id for row in expected[10:20]]
        assert resumed.readonly_get(rows[5].candidate_id).candidate_id == rows[5].candidate_id
    with path.open("a") as stream:
        stream.write(json.dumps(candidate(999).to_record()) + "\n")
    with pytest.raises(candidates.CandidateIndexUnavailableError) as changed:
        resumed.readonly_page(limit=10)
    assert changed.value.error_code == "CANDIDATE_INDEX_WARMING"


def test_page_rejects_part_read_when_writer_publishes_and_cleans_old_nodes(tmp_path, monkeypatch):
    path = tmp_path / "candidates.jsonl"
    service = candidates.CandidateService(path)
    rows = _rows(48)
    _write(service, rows)
    read = candidate_ledger.read_candidate_entry
    injected = []

    def publish_mid_page(index, identifier, entry):
        if not injected:
            injected.append(True)
            _write(service, rows[20:])
        return read(index, identifier, entry)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(candidate_ledger, "read_candidate_entry", publish_mid_page)
        with pytest.raises(candidates.CandidateIndexUnavailableError) as changed:
            service.readonly_page(limit=10)
        assert changed.value.error_code == "CANDIDATE_INDEX_CHANGED"
    assert service.readonly_page(limit=10).total == 28


def test_status_delete_and_reinsert_across_packed_tree_split(tmp_path):
    service = candidates.CandidateService(tmp_path / "candidates.jsonl")
    rows = _rows(228)
    _write(service, rows)
    for change in range(3):
        with service._locked_candidates():
            current = service._load_unlocked()
            for pos in range(change, len(rows), 3):
                row = current[pos]
                current[pos] = _with_status(row, "pending_review" if row.status == "rejected" else "rejected")
            candidates._write_candidates_unlocked(service.path, current, admission=candidates._NullAdmission())
    expected = sorted(service.list(), key=_rank, reverse=True)
    actual = []
    before = None
    while True:
        page = service.readonly_page(limit=13, before=before)
        actual.extend(page.rows)
        before = page.next_cursor
        if before is None:
            break
    assert actual == expected


def test_corrupt_selected_root_fails_closed_instead_of_returning_false_empty(tmp_path):
    path = tmp_path / "candidates.jsonl"
    service = candidates.CandidateService(path)
    _write(service, _rows(78))
    manifest = candidate_ledger.read_manifest(path)
    source = candidate_ledger.CandidateRows(path, manifest)
    root = source.index.get(source.root, "pageroot/pending_review")
    leaves = source.index._load(root)["entries"]["page/children"]
    directory = candidate_ledger.candidate_records_directory(path)
    leaf = candidate_ledger.candidate_record_path(directory, leaves[-1]["ref"]["ref"])
    leaf.unlink()
    with pytest.raises(candidates.CandidateStoreCorruptError):
        service.readonly_page(statuses={"pending_review"}, limit=1)


def test_real_aged_mark_and_sweep_keep_packed_range_children(tmp_path):
    from agent_py_agent.agent.memory_store.retention import MemoryRetentionService
    from agent_py_agent.tests.test_r8_candidate_pin_stream import _ledger
    from agent_py_agent.tests.test_rework_r1_candidate_gc_progress import _config, _orphan, _records

    home, path = _ledger(tmp_path, 0)
    service = candidates.CandidateService(path)
    _write(service, _rows(82))
    directory = _records(path)
    orphan = _orphan(directory, "packed-page-orphan")
    original = service.readonly_page(statuses={"pending_review"}, limit=12)
    source = candidate_ledger.CandidateRows(path, candidate_ledger.read_manifest(path))
    row = original.rows[0]
    root = source.index.get(source.root, "pageroot/" + row.status)
    children = tuple(candidate_ledger.candidate_node_children(source.index._load(root)))
    assert len(children) >= 2

    retention = MemoryRetentionService(home_paths=home, candidates=service, config=_config())
    later = datetime.now(timezone.utc) + timedelta(days=3)
    for _ in range(40):
        retention.apply(now=later)
        if not orphan.exists():
            break

    assert not orphan.exists()
    assert all(candidate_ledger.candidate_record_path(directory, child["ref"]["ref"]).exists() for child in children)
    assert service.readonly_page(statuses={"pending_review"}, limit=12) == original


def test_legacy_projection_refuses_linked_sqlite_without_touching_target(tmp_path):
    path = tmp_path / "candidates.jsonl"
    path.write_text(json.dumps(candidate(1).to_record()) + "\n")
    target = tmp_path / "unrelated"
    target.write_bytes(b"untouched")
    projection = candidate_page_index.legacy_projection_path(path)
    projection.symlink_to(target)
    service = candidates.CandidateService(path)
    with pytest.raises(candidates.CandidateStoreCorruptError):
        service.readonly_page(limit=1)
    with pytest.raises((candidates.CandidateStoreCorruptError, OSError)):
        service.advance_read_index()
    assert target.read_bytes() == b"untouched"


def test_legacy_reader_survives_v2_publication_and_defers_sidecar_retirement(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    path = tmp_path / "candidates.jsonl"
    source = _rows(12)
    path.write_text("".join(json.dumps(row.to_record()) + "\n" for row in source))
    service = candidates.CandidateService(path)
    assert service.advance_read_index()
    database = candidate_page_index.legacy_projection_path(path)
    reader_ready, release_reader = Event(), Event()

    def stay_in_legacy_snapshot():
        with candidate_page_index._legacy_connection(database) as connection:
            assert connection.execute("SELECT count(*) FROM rows").fetchone()[0] == 12
            reader_ready.set()
            assert release_reader.wait(10)
            assert connection.execute("SELECT count(*) FROM rows").fetchone()[0] == 12

    with ThreadPoolExecutor() as pool:
        reader = pool.submit(stay_in_legacy_snapshot)
        try:
            assert reader_ready.wait(10)
            with service._locked_candidates():
                assert service.readonly_page(limit=2).total == 12
            _write(service, source)
            assert not service.advance_read_index()
            assert database.is_file()
            assert service.readonly_page(limit=2).total == 12
        finally:
            release_reader.set()
        reader.result(timeout=10)
    assert service.advance_read_index()
    assert not database.exists()
    assert service.readonly_page(limit=2).total == 12


def test_schema_valid_oversize_legacy_row_is_single_flight_then_next_row_is_indexed(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    path = tmp_path / "candidates.jsonl"
    large, follow = _rows(2)
    large = replace(large, learning_source_coverage={},
                    source_task_ids=[f"task-{i:05d}-" + "x" * 1018 for i in range(8200)])
    first = json.dumps(large.to_record()) + "\n"
    assert len(first.encode()) > 8 * 1024 * 1024
    path.write_text(first + json.dumps(follow.to_record()) + "\n")
    service = candidates.CandidateService(path)
    entered, release = Event(), Event()
    original = candidate_page_index._legacy_records

    def controlled(source_path, source, offset, budget):
        if offset == 0:
            entered.set()
            assert release.wait(20)
        return original(source_path, source, offset, budget)

    monkeypatch.setattr(candidate_page_index, "_legacy_records", controlled)
    with ThreadPoolExecutor() as pool:
        first_migration = pool.submit(service.advance_read_index, budget=_entry_limited_slice())
        try:
            assert entered.wait(20)
            # 大行准备只占派生单飞锁；当前候选权威锁仍可立即获得。
            with service._locked_candidates(blocking=False):
                assert not service.advance_read_index()
        finally:
            release.set()
        assert not first_migration.result(timeout=20)
    assert service.advance_read_index()
    page = service.readonly_page(limit=2, project=lambda row: (row.candidate_id, row.created_at))
    assert page.total == 2
    assert list(page.rows) == [(row.candidate_id, row.created_at) for row in sorted((large, follow), key=_rank, reverse=True)]
    assert service.readonly_get(follow.candidate_id).candidate_id == follow.candidate_id


def test_page_backfill_under_legal_hold_preserves_pending_body_cleanup(tmp_path, monkeypatch):
    from agent_py_agent.agent.memory_store.retention import MemoryRetentionService
    from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
    from agent_py_agent.tests.test_r8_candidate_pin_stream import _ledger

    home, path = _ledger(tmp_path, 0)
    service = candidates.CandidateService(path)
    with monkeypatch.context() as old:
        old.setattr(candidate_page_index, "plan_page_index", lambda _rows, root, _changes: root)
        _write(service, _rows(4))

    # 旧事务已完成头发布但未完成历史正文回收；保留证据测试不允许投影维护代为回收。
    old_header = candidate_ledger.read_manifest(path)
    writer = candidate_ledger.PlannedIndex(path)
    retired = writer.save_row(candidate(80))
    retired_name = retired["ref"]
    directory = candidate_ledger.candidate_records_directory(path)
    retired_path = directory / retired_name
    retired_path.write_bytes(writer.staged[retired_name])
    path.write_text(candidate_ledger.manifest_text(old_header["root"], old_header["count"], [retired_name]))
    body_before = {entry.name: (entry.read_bytes(), entry.stat().st_mtime_ns)
                   for entry in directory.glob("*.row")}

    policy = MemoryRetentionPolicy(legal_hold=True)
    home.owner_retention_json.write_text(json.dumps(policy.to_dict()))
    assert MemoryRetentionService(home_paths=home, candidates=service).apply().legal_hold
    assert service.advance_read_index()

    current = candidate_ledger.read_manifest(path)
    assert current["cleanup"] == [retired_name]
    assert current["root"] != old_header["root"]
    assert {entry.name: (entry.read_bytes(), entry.stat().st_mtime_ns)
            for entry in directory.glob("*.row")} == body_before
    assert service.readonly_page(limit=4).total == 4


def test_page_batches_selected_record_index_paths_and_still_checks_body_digest(tmp_path, monkeypatch):
    from collections import Counter

    from agent_py_agent.agent.conversation.store_io import ImmutableJsonIndex

    path = tmp_path / "candidates.jsonl"
    service = candidates.CandidateService(path)
    _write(service, _rows(104))
    root = candidate_ledger.read_manifest(path)["root"]
    root_name = root["ref"]["ref"]
    record_reads = []
    node_reads = Counter()
    load = ImmutableJsonIndex._load
    read_body = candidate_ledger._read_candidate_row

    def counted_node(index, reference, **kwargs):
        node_reads[reference["ref"]["ref"]] += 1
        return load(index, reference, **kwargs)

    def counted_body(index, reference, **kwargs):
        record_reads.append(reference["ref"])
        return read_body(index, reference, **kwargs)

    monkeypatch.setattr(ImmutableJsonIndex, "_load", counted_node)
    monkeypatch.setattr(candidate_ledger, "_read_candidate_row", counted_body)
    page = service.readonly_page(limit=51)
    # 进度、汇总、两个状态排序根及一组身份点查分别访问一次清单根。
    assert len(page.rows) == len(record_reads) == 51
    assert node_reads[root_name] == 5

    body_path = candidate_ledger.candidate_records_directory(path) / record_reads[0]
    data = body_path.read_bytes()
    body_path.write_bytes(data.replace(b'"', b'!', 1))
    with pytest.raises(candidates.CandidateStoreCorruptError) as error:
        service.readonly_page(limit=51)
    assert "摘要不符" in str(error.value.__cause__)


def test_candidate_bulk_lookup_stops_mid_index_scan_before_any_body_read(tmp_path, monkeypatch):
    from agent_py_agent.agent.common.cancellation import (
        CancellationToken,
        ToolCancelled,
        bind_cancellation_token,
    )
    from agent_py_agent.agent.conversation.store_io import ImmutableJsonIndex

    service = candidates.CandidateService(tmp_path / "candidates.jsonl")
    _write(service, _rows(24))
    token = CancellationToken()
    loads = []
    read = ImmutableJsonIndex._load
    get_many = ImmutableJsonIndex.get_many

    def cancel_on_first_node(index, root, keys, *, check_cancelled):
        def cancel_on_load(ref):
            value = read(index, ref)
            loads.append(ref)
            token.cancel("stop while looking up page")
            return value

        with monkeypatch.context() as interrupt:
            interrupt.setattr(index, "_load", cancel_on_load)
            return get_many(index, root, keys, check_cancelled=check_cancelled)

    def unexpected_body(*_args, **_kwargs):
        pytest.fail("取消后读取了候选正文")

    monkeypatch.setattr(ImmutableJsonIndex, "get_many", cancel_on_first_node)
    monkeypatch.setattr(candidate_ledger, "_read_candidate_row", unexpected_body)
    with bind_cancellation_token(token), pytest.raises(ToolCancelled, match="stop while looking up page"):
        service.readonly_page(limit=12)
    assert len(loads) == 1
