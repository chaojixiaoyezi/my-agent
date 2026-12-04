"""验证离线段的旧格式回填、预算拒绝和跨行原子性。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.runtime_db import runtime_archive
from agent_py_agent.agent.runtime_db.operations import tool_operation_request_fingerprint
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.rollback_tool_results import prepare_runtime_db_rollback
from agent_py_agent.agent.runtime_db.tool_result_blobs import (
    ToolResultBlob,
    commit_tool_result_blob,
    externalize_tool_result,
    write_tool_result_blob,
)
from agent_py_agent.agent.user_space import storage_migration
from agent_py_agent.cli.restore_runtime_archive import restore_runtime_archive_segment
from agent_py_agent.tests.test_s2_5_tool_result_blobs import _packed_location


@pytest.fixture
def published(tmp_path, monkeypatch):
    return _publish(tmp_path, monkeypatch)[:4]


def _remove_packed_bodies(home, *refs):
    paths = {_packed_location(home, ref)[0] for ref in refs}
    root = next(iter(paths)).parent
    for path in paths:
        path.unlink()
    (root / "index.sqlite3").unlink()


def _publish(tmp_path, monkeypatch, *, with_supplement=False, changed_before_supplement=False,
             external_number=None):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    (tmp_path / "retention.json").write_text(json.dumps(MemoryRetentionPolicy().to_dict()))
    chains = [repo.record_run_creation(owner_id="owner", run_id="run-0"),
              repo.record_run_creation(owner_id="owner", run_id="run-1", parent_run_id="run-0")]
    original_body = {"output": "old-output " * 30000, "result_envelope": {"legacy": True}}
    slim, blob = externalize_tool_result(original_body)
    assert blob is not None
    if external_number is not None:
        values = f'"legacy":true,"values":[{external_number},1,1e0,-0e0,true,null,"结果 {external_number}"]'
        data = blob.data.replace(b'"legacy":true', values.encode("utf-8"))
        blob = ToolResultBlob(hashlib.sha256(data).hexdigest(), data)
        slim["externalized"].update(ref=blob.ref, bytes=len(blob.data))
    if not with_supplement:
        write_tool_result_blob(tmp_path, blob)
    with repo.transaction() as conn:
        conn.execute("UPDATE agent_runs SET status='done'")
        conn.execute("UPDATE agent_attempts SET status='done', ended_at=2")
        for idx, chain in enumerate(chains):
            op_id = f"op-{idx}"
            outcome = {"schema": "managed_operation.v1", "result": slim if idx == 1 else {"output": "inline"}}
            raw_outcome = json.dumps(outcome)
            if idx == 0:
                raw_outcome = raw_outcome[:-1] + ', "measurement": 0.10000000000000000001}'
            elif external_number is not None:
                raw_outcome = raw_outcome[:-1] + ', "measurement": 0.10000000000000000002}'
            conn.execute(
                "INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
                "tool_operation_generation,operation_type,status,created_at,settled_at,updated_at,outcome_json) "
                "VALUES(?,?,?,1,1,'fixture','SUCCEEDED',1,2,2,?)",
                (op_id, chain["agent_run_id"], chain["attempt_id"], raw_outcome),
            )
            if idx == 1:
                commit_tool_result_blob(conn, tmp_path, op_id, blob, shard_locked=True)
    monkeypatch.setattr(storage_migration, "DOMAIN_ORDER", ("runtime",))
    for _ in range(3):
        receipt = storage_migration.run_storage_migration_slice(
            tmp_path, max_rows=50, max_bytes=2 << 20, slice_seconds=5, cpu_budget=1, cold_segment_period="week",
        )
        assert receipt["error"] is None
        if receipt["complete"]:
            break
    view = runtime_archive.load_runtime_archive_view(tmp_path)
    assert view is not None and len(view.segments) == 1 and view.segments[0]["rows"] == 2
    segment = view.segments[0]
    supplementary = None
    if with_supplement:
        original = [json.loads(line) for line in (tmp_path / segment["relative_path"]).read_bytes().splitlines()]
        assert original[1]["result_blob"] == {"ref": blob.ref, "missing": True}
        if changed_before_supplement:
            with repo.transaction() as conn:
                conn.execute("UPDATE tool_operations SET updated_at=3 WHERE operation_id='op-1'")
        write_tool_result_blob(tmp_path, blob)
        for _ in range(5):
            result = storage_migration.run_storage_migration_slice(
                tmp_path, max_rows=50, max_bytes=2 << 20, slice_seconds=5, cpu_budget=1, cold_segment_period="week",
            )
            assert result.get("error") is None
            updated = runtime_archive.load_runtime_archive_view(tmp_path)
            if updated is not None and len(updated.segments) == 2:
                supplementary = next(item for item in updated.segments if item["relative_path"] != segment["relative_path"])
                break
        assert supplementary is not None and supplementary["rows"] == 1
        backfilled = json.loads((tmp_path / supplementary["relative_path"]).read_bytes())
        assert backfilled["source_offset"] == original[1]["source_offset"]
        assert backfilled["result_blob"]["ref"] == blob.ref and "text" in backfilled["result_blob"]
        assert (backfilled["payload"] == original[1]["payload"]) is not changed_before_supplement
    fingerprint = tool_operation_request_fingerprint("fixture", "", "", "", "")
    with repo.transaction() as conn:
        conn.execute(
            "INSERT INTO tool_operation_tombstones SELECT operation_id,agent_run_id,attempt_id,"
            "tool_operation_generation,status,?,settled_at,? FROM tool_operations",
            (fingerprint, time.time()),
        )
        conn.execute("DELETE FROM tool_operation_result_blobs")
        conn.execute("DELETE FROM tool_operations")
    _remove_packed_bodies(tmp_path, blob.ref)
    return repo, chains, segment, original_body, supplementary


def _run(repo, segment, **overrides):
    args = {"relative_path": segment["relative_path"], "sha256": segment["sha256"],
            "max_bytes": 2 << 20, "max_rows": 20, "max_seconds": 5}
    return restore_runtime_archive_segment(repo.db_path.parent, **{**args, **overrides})


def _operations(repo):
    with closing(sqlite3.connect(repo.db_path)) as conn:
        return conn.execute("SELECT rowid, operation_id, outcome_json FROM tool_operations ORDER BY rowid").fetchall()


def test_segment_preview_then_restore_inline_with_idempotent_exact_rowid(published):
    repo, _, segment, original_body = published
    preview = _run(repo, segment)
    assert preview["state"] == "segment_verified" and preview["missing_rows"] == 2
    assert _operations(repo) == []
    applied = _run(repo, segment, apply=True)
    assert applied["state"] == "segment_restored" and applied["missing_rows"] == 2
    operations = _operations(repo)
    assert [(rowid, op) for rowid, op, _ in operations] == [(1, "op-0"), (2, "op-1")]
    assert json.loads(operations[1][2])["result"] == original_body
    repeat = _run(repo, segment, apply=True)
    assert repeat["state"] == "segment_restored" and repeat["missing_rows"] == 0
    assert _operations(repo) == operations


@pytest.mark.parametrize("overrides, code", [
    ({"sha256": "f" * 64}, "ARCHIVE_RESTORE_UNREVIEWED_SEGMENT"),
    ({"max_rows": 1}, "ARCHIVE_RESTORE_SEGMENT_OVER_BUDGET"),
    ({"max_bytes": 2000}, "ARCHIVE_RESTORE_SEGMENT_OVER_BUDGET"),
    ({"max_seconds": 1e-20}, "ARCHIVE_RESTORE_BUDGET_EXHAUSTED"),
])
def test_scope_and_budget_refusals_leave_nothing_written(published, overrides, code):
    repo, _, segment, _ = published
    receipt = _run(repo, segment, apply=True, **overrides)
    assert receipt["state"] == "refused" and receipt["error_code"] == code
    assert _operations(repo) == []


def test_late_missing_parent_refuses_earlier_recoverable_row(published):
    repo, chains, segment, _ = published
    with repo.transaction() as conn:
        conn.execute("DELETE FROM agent_attempts WHERE attempt_id=?", (chains[1]["attempt_id"],))
    receipt = _run(repo, segment, apply=True)
    assert receipt["error_code"] == "ARCHIVE_RESTORE_PARENT_MISSING"
    assert _operations(repo) == []


def test_same_operation_identity_with_new_content_is_not_overwritten(published):
    repo, chains, segment, _ = published
    with repo.transaction() as conn:
        conn.execute(
            "INSERT INTO tool_operations(rowid,operation_id,agent_run_id,attempt_id,attempt_generation,"
            "tool_operation_generation,operation_type,status,created_at,settled_at,updated_at,outcome_json) "
            "VALUES(2,'op-1',?,?,1,1,'fixture','SUCCEEDED',1,2,3,'{\"newer\":true}')",
            (chains[1]["agent_run_id"], chains[1]["attempt_id"]),
        )
    original = _operations(repo)
    receipt = _run(repo, segment, apply=True)
    assert receipt["error_code"] == "ARCHIVE_RESTORE_OPERATION_CONFLICT"
    assert _operations(repo) == original


def test_active_legacy_attempt_refuses_sparse_restore(published):
    repo, chains, segment, _ = published
    with repo.transaction() as conn:
        conn.execute("UPDATE agent_attempts SET status='running' WHERE attempt_id=?", (chains[1]["attempt_id"],))
    receipt = _run(repo, segment, apply=True)
    assert receipt["error_code"] == "ARCHIVE_RESTORE_PARENT_ACTIVE"
    assert _operations(repo) == []


def test_native_archive_publication_lock_refuses_restore(published):
    repo, _, segment, _ = published
    runner = repo.db_path.parent.joinpath(*storage_migration._RUNNER_LOCK_PARTS)
    with ThreadPoolExecutor(1) as pool, locked_json_path(runner):
        receipt = pool.submit(_run, repo, segment, apply=True).result(timeout=5)
    assert receipt["error_code"] == "ACTIVE_WRITER_PRESENT"
    assert _operations(repo) == []


def test_nested_agent_parent_cycle_is_refused(published):
    repo, chains, segment, _ = published
    with repo.transaction() as conn:
        conn.execute("UPDATE agent_runs SET parent_agent_run_id=? WHERE agent_run_id=?",
                     (chains[1]["agent_run_id"], chains[0]["agent_run_id"]))
    receipt = _run(repo, segment, apply=True)
    assert receipt["error_code"] == "ARCHIVE_RESTORE_PARENT_CYCLE"
    assert _operations(repo) == []


def test_late_sql_failure_rolls_back_first_insert(published):
    repo, _, segment, _ = published
    with repo.transaction() as conn:
        conn.execute("CREATE TRIGGER fixture_fail_second BEFORE INSERT ON tool_operations "
                     "WHEN NEW.operation_id='op-1' BEGIN SELECT RAISE(ABORT, 'fixture'); END")
    receipt = _run(repo, segment, apply=True)
    assert receipt["error_code"] == "SQLITE_CONSTRAINT_TRIGGER"
    assert _operations(repo) == []


def test_old_segment_restores_after_verified_physical_continuity_and_republish(published):
    repo, _, segment, _ = published
    old_generation = segment["source_generation"]
    owner = repo.db_path.parent
    replacement = owner / "replacement.db"
    with closing(sqlite3.connect(repo.db_path)) as original, closing(sqlite3.connect(replacement)) as clone:
        original.backup(clone)
    # 已复制完整 SQLite，原段引用留在同一个 owner；未立连续性时必须拒绝。
    replacement.replace(repo.db_path)
    current = runtime_archive.runtime_archive_generation(owner)
    assert current != old_generation
    refused = _run(repo, segment, apply=True)
    assert refused["error_code"] == "ARCHIVE_RESTORE_GENERATION_MISMATCH"
    assert _operations(repo) == []

    runtime_archive.write_runtime_archive_continuity(
        owner, previous=old_generation, current=current, rows=0, digest=0, now=time.time(),
    )
    for _ in range(5):
        result = storage_migration.run_storage_migration_slice(
            owner, max_rows=50, max_bytes=2 << 20, slice_seconds=5, cpu_budget=1, cold_segment_period="week",
        )
        assert result.get("error") is None
        domain = storage_migration.read_manifest(owner)["domains"]["runtime"]
        if domain["source_generation"] == current:
            break
    assert domain["source_generation"] == current and segment in domain["sealed_segments"]

    # B 代已重发清单，A 段仍须持有原单跳证明，不能把缺证明的副本当同代。
    continuity = owner / runtime_archive._CONTINUITY_NAME
    proof = continuity.read_bytes()
    continuity.unlink()
    refused = _run(repo, segment, apply=True)
    assert refused["error_code"] == "ARCHIVE_RESTORE_GENERATION_MISMATCH"
    continuity.write_bytes(proof)
    assert _run(repo, segment, apply=True)["state"] == "segment_restored"
    assert len(_operations(repo)) == 2


def test_native_publisher_appended_lower_rowid_restores_with_original_offsets(tmp_path, monkeypatch):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    (tmp_path / "retention.json").write_text(json.dumps(MemoryRetentionPolicy().to_dict()))
    chain = repo.record_run_creation(owner_id="owner", run_id="reordered")
    monkeypatch.setattr(storage_migration, "DOMAIN_ORDER", ("runtime",))
    budget = {"max_bytes": 2 << 20, "slice_seconds": 5, "cpu_budget": 1, "cold_segment_period": "week"}
    assert storage_migration.run_storage_migration_slice(tmp_path, max_rows=1, **budget)["complete"] is True
    with repo.transaction() as conn:
        conn.execute("UPDATE agent_runs SET status='done'")
        conn.execute("UPDATE agent_attempts SET status='done', ended_at=2")
        conn.executemany(
            "INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
            "tool_operation_generation,operation_type,status,created_at,settled_at,updated_at) "
            "VALUES(?,?,?,1,?,'fixture',?,1,?,2)",
            [(f"op-{i}", chain["agent_run_id"], chain["attempt_id"], i,
              "CLAIMED" if i == 1 else "SUCCEEDED", 0 if i == 1 else 2) for i in (1, 2, 3)],
        )
    # Timestamps and large batch threshold leave the first real segment staged.
    for _ in range(5):
        first = storage_migration.run_storage_migration_slice(tmp_path, max_rows=1, **budget, now=time.time() + 8 * 86400)
        if first.get("rows"):
            break
    assert first["rows"] == 1 and first["complete"] is False
    with repo.transaction() as conn:
        conn.execute("UPDATE tool_operations SET status='SUCCEEDED',settled_at=3 WHERE operation_id='op-1'")
    for _ in range(5):
        receipt = storage_migration.run_storage_migration_slice(tmp_path, max_rows=2, **budget)
        assert receipt.get("error") is None
        if receipt.get("complete"):
            break
    view = runtime_archive.load_runtime_archive_view(tmp_path)
    assert view is not None and len(view.segments) == 1
    segment = view.segments[0]
    lines = (tmp_path / segment["relative_path"]).read_bytes().splitlines()
    assert [json.loads(raw)["source_offset"] for raw in lines] == [2, 1, 3]
    with repo.transaction() as conn:
        conn.execute(
            "INSERT INTO tool_operation_tombstones SELECT operation_id,agent_run_id,attempt_id,"
            "tool_operation_generation,status,?,settled_at,? FROM tool_operations WHERE operation_id='op-1'",
            (tool_operation_request_fingerprint("fixture", "", "", "", ""), time.time()),
        )
        conn.execute("DELETE FROM tool_operations WHERE operation_id='op-1'")
    result = _run(repo, segment, apply=True)
    assert result["state"] == "segment_restored" and result["missing_rows"] == 1
    assert [(rowid, key) for rowid, key, _ in _operations(repo)] == [(1, "op-1"), (2, "op-2"), (3, "op-3")]


def test_retry_after_real_legacy_blob_converter_keeps_converted_and_restores_missing(published):
    repo, _, segment, original_body = published
    owner = repo.db_path.parent
    records = [json.loads(line) for line in (owner / segment["relative_path"]).read_bytes().splitlines()]
    source = next(record for record in records if record["payload"]["operation_id"] == "op-1")
    _, blob = externalize_tool_result(original_body)
    assert blob is not None
    write_tool_result_blob(owner, blob)
    columns = runtime_archive._COLUMNS
    with repo.transaction() as conn:
        conn.execute(
            f"INSERT INTO tool_operations(rowid,{','.join(columns)}) VALUES ({','.join('?' for _ in range(len(columns) + 1))})",
            (source["source_offset"], *(source["payload"][name] for name in columns)),
        )
        commit_tool_result_blob(conn, owner, "op-1", blob, shard_locked=True)
    converted = prepare_runtime_db_rollback(owner, apply=True)
    assert converted["state"] == "ready", converted
    original = _operations(repo)
    assert len(original) == 1 and original[0][1] == "op-1"
    assert json.loads(original[0][2])["result"] == original_body
    result = _run(repo, segment, apply=True)
    assert result["state"] == "segment_restored" and result["missing_rows"] == 1
    assert _operations(repo)[1] == original[0]


@pytest.mark.parametrize("replace", [
    lambda raw: raw.replace('"legacy":true', '"legacy":1'),
    lambda raw: raw.replace('"legacy":true', '"legacy":false,"legacy":true'),
])
def test_retry_keeps_conflict_for_value_type_or_invalid_duplicate_key(published, replace):
    repo, _, segment, _ = published
    assert _run(repo, segment, apply=True)["state"] == "segment_restored"
    before = _operations(repo)
    changed = replace(before[1][2])
    assert changed != before[1][2]
    with repo.transaction() as conn:
        conn.execute("UPDATE tool_operations SET outcome_json=? WHERE operation_id='op-1'", (changed,))
    receipt = _run(repo, segment, apply=True)
    assert receipt["error_code"] == "ARCHIVE_RESTORE_OPERATION_CONFLICT"
    assert _operations(repo)[1][2] == changed


def test_native_supplement_provides_missing_body_for_atomic_whole_primary(tmp_path, monkeypatch):
    repo, _, primary, original_body, supplement = _publish(tmp_path, monkeypatch, with_supplement=True)
    args = {"supplement_relative_path": supplement["relative_path"], "supplement_sha256": supplement["sha256"]}
    missing = _run(repo, primary, apply=True)
    assert missing["error_code"] == "ARCHIVE_RESTORE_BLOB_MISSING"
    over_budget = _run(repo, primary, apply=True, max_rows=2, **args)
    assert over_budget["error_code"] == "ARCHIVE_RESTORE_SEGMENT_OVER_BUDGET"
    combined_bytes = storage_migration.manifest_path(tmp_path).stat().st_size + primary["bytes"] + supplement["bytes"]
    over_bytes = _run(repo, primary, apply=True, max_bytes=combined_bytes - 1, **args)
    assert over_bytes["error_code"] == "ARCHIVE_RESTORE_SEGMENT_OVER_BUDGET"
    wrong_digest = _run(repo, primary, apply=True, **{**args, "supplement_sha256": "f" * 64})
    assert wrong_digest["error_code"] == "ARCHIVE_RESTORE_UNREVIEWED_SEGMENT"
    assert _operations(repo) == []

    receipt = _run(repo, primary, apply=True, max_bytes=combined_bytes, max_rows=3, **args)
    assert receipt["state"] == "segment_restored" and receipt["missing_rows"] == 2
    assert receipt["supplement_rows_reviewed"] == receipt["supplement_rows_used"] == 1
    assert receipt["supplement_sha256"] == supplement["sha256"]
    operations = _operations(repo)
    assert [(rowid, op) for rowid, op, _ in operations] == [(1, "op-0"), (2, "op-1")]
    assert json.loads(operations[1][2])["result"] == original_body
    repeat = _run(repo, primary, apply=True, **args)
    assert repeat["state"] == "segment_restored" and repeat["missing_rows"] == 0
    assert _operations(repo) == operations


def test_native_supplement_with_changed_row_never_restores_earlier_primary_row(tmp_path, monkeypatch):
    repo, _, primary, _, supplement = _publish(
        tmp_path, monkeypatch, with_supplement=True, changed_before_supplement=True,
    )
    result = _run(repo, primary, apply=True,
                  supplement_relative_path=supplement["relative_path"], supplement_sha256=supplement["sha256"])
    assert result["error_code"] == "ARCHIVE_RESTORE_SUPPLEMENT_CONFLICT"
    assert _operations(repo) == []


@pytest.mark.parametrize(("same_segment", "changed"), [(True, False), (False, False), (True, True)],
                         ids=["same-segment", "two-supplements", "same-segment-conflict"])
def test_native_late_blob_publications_restore_all_original_rows(tmp_path, monkeypatch, same_segment, changed):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    (tmp_path / "retention.json").write_text(json.dumps(MemoryRetentionPolicy().to_dict()))
    chain = repo.record_run_creation(owner_id="owner", run_id="backfill")
    count = 2 if same_segment else 3
    bodies = [{"output": f"结果 {i}" * 20000} for i in range(count - 1)]
    blobs = [externalize_tool_result(body, min_chars=1) for body in bodies]
    with repo.transaction() as conn:
        conn.execute("UPDATE agent_runs SET status='done'")
        conn.execute("UPDATE agent_attempts SET status='done', ended_at=2")
        for i in range(count):
            outcome = {"schema": "managed_operation.v1", "result": blobs[i][0] if i < len(blobs) else {"output": "inline"}}
            conn.execute(
                "INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
                "tool_operation_generation,operation_type,status,created_at,settled_at,updated_at,outcome_json) "
                "VALUES(?,?,?,1,?,'fixture','SUCCEEDED',1,2,2,?)",
                (f"op-{i}", chain["agent_run_id"], chain["attempt_id"], i + 1, json.dumps(outcome)),
            )
            if i < len(blobs):
                commit_tool_result_blob(conn, tmp_path, f"op-{i}", blobs[i][1], shard_locked=True)

    monkeypatch.setattr(storage_migration, "DOMAIN_ORDER", ("runtime",))
    budget = {"max_bytes": 2 << 20, "slice_seconds": 5, "cpu_budget": 1, "cold_segment_period": "week"}
    first = storage_migration.run_storage_migration_slice(tmp_path, max_rows=1 if same_segment else 20, **budget)
    assert first["error"] is None and first["complete"] is not same_segment

    if changed:
        with repo.transaction() as conn:
            conn.execute("UPDATE tool_operations SET updated_at=3 WHERE operation_id='op-0'")
    for index, (_, blob) in enumerate(blobs):
        write_tool_result_blob(tmp_path, blob)
        expected = 1 if same_segment else index + 2
        for _ in range(6):
            receipt = storage_migration.run_storage_migration_slice(tmp_path, max_rows=20, **budget)
            assert receipt.get("error") is None
            view = runtime_archive.load_runtime_archive_view(tmp_path)
            if view is not None and len(view.segments) == expected:
                break
        else:
            pytest.fail("原生补封器未发布本轮正文")

    primary = view.segments[0]
    if same_segment:
        raw_lines = [json.loads(line) for line in (tmp_path / primary["relative_path"]).read_bytes().splitlines()]
        assert [row["source_offset"] for row in raw_lines] == [1, 2, 1]
        assert raw_lines[0]["result_blob"]["missing"] is True and "text" in raw_lines[2]["result_blob"]
        assert (raw_lines[0]["payload"] == raw_lines[2]["payload"]) is not changed
    else:
        assert [segment["rows"] for segment in view.segments] == [3, 1, 1]

    with repo.transaction() as conn:
        conn.execute(
            "INSERT INTO tool_operation_tombstones SELECT operation_id,agent_run_id,attempt_id,"
            "tool_operation_generation,status,?,settled_at,? FROM tool_operations",
            (tool_operation_request_fingerprint("fixture", "", "", "", ""), time.time()),
        )
        conn.execute("DELETE FROM tool_operation_result_blobs")
        conn.execute("DELETE FROM tool_operations")
    _remove_packed_bodies(tmp_path, *(blob.ref for _, blob in blobs))

    supplements = tuple((segment["relative_path"], segment["sha256"]) for segment in view.segments[1:])
    if supplements:
        refused = _run(repo, primary, apply=True, supplements=supplements[:1])
        assert refused["error_code"] == "ARCHIVE_RESTORE_SUPPLEMENT_INCOMPLETE"
        assert _operations(repo) == []
    physical_rows = sum(segment["rows"] for segment in view.segments)
    refused = _run(repo, primary, apply=True, supplements=supplements, max_rows=physical_rows - 1)
    assert refused["error_code"] == "ARCHIVE_RESTORE_SEGMENT_OVER_BUDGET"
    assert _operations(repo) == []

    restored = _run(repo, primary, apply=True, supplements=supplements, max_rows=physical_rows)
    if changed:
        assert restored["error_code"] == "ARCHIVE_RESTORE_DUPLICATE_ROWID"
        assert _operations(repo) == []
        return
    assert restored["state"] == "segment_restored" and restored["missing_rows"] == count, restored
    operations = _operations(repo)
    assert [(rowid, op) for rowid, op, _ in operations] == [(i + 1, f"op-{i}") for i in range(count)]
    assert [json.loads(row[2])["result"] for row in operations[:-1]] == bodies
    if supplements:
        assert restored["supplement_rows_used"] == 2


@pytest.mark.parametrize(("replacement", "equivalent"), [
    ("0.10000000000000000002", False),
    ("0.1000000000000000000100", True),
    ("1.0000000000000000001e-1", True),
])
def test_retry_compares_exact_fractional_value_from_native_archive(published, replacement, equivalent):
    repo, _, segment, _ = published
    assert _run(repo, segment, apply=True)["state"] == "segment_restored"
    original = _operations(repo)[0][2]
    changed = original.replace("0.10000000000000000001", replacement)
    assert changed != original and json.loads(changed) == json.loads(original)
    with repo.transaction() as conn:
        conn.execute("UPDATE tool_operations SET outcome_json=? WHERE operation_id='op-0'", (changed,))
    retry = _run(repo, segment, apply=True)
    if equivalent:
        assert retry["state"] == "segment_restored" and retry["missing_rows"] == 0
    else:
        assert retry["error_code"] == "ARCHIVE_RESTORE_OPERATION_CONFLICT"
    assert _operations(repo)[0][2] == changed


@pytest.mark.parametrize("with_supplement", [False, True], ids=["primary", "supplement"])
def test_restore_keeps_external_outcome_and_body_number_tokens(tmp_path, monkeypatch, with_supplement):
    body_number = "0.10000000000000000001"
    outer_number = "0.10000000000000000002"
    repo, _, primary, original_body, supplement = _publish(
        tmp_path, monkeypatch, with_supplement=with_supplement, external_number=body_number,
    )
    args = {"supplements": ((supplement["relative_path"], supplement["sha256"]),)} if supplement else {}
    applied = _run(repo, primary, apply=True, **args)
    assert applied["state"] == "segment_restored" and applied["missing_rows"] == 2

    restored = _operations(repo)[1][2]
    assert f'"measurement":{outer_number}' in restored
    assert f'"values":[{body_number},1,1e0,-0e0,true,null,"结果 {body_number}"]' in restored
    outcome = json.loads(restored, parse_float=Decimal)
    assert outcome["measurement"] == Decimal(outer_number)
    assert outcome["result"]["output"] == original_body["output"]
    values = outcome["result"]["result_envelope"]["values"]
    assert values[0] == Decimal(body_number)
    assert [type(value) for value in values] == [Decimal, int, Decimal, Decimal, bool, type(None), str]
    assert values[3].is_zero() and values[3].is_signed()

    equivalent = restored.replace(f'"measurement":{outer_number}', '"measurement":1.0000000000000000002e-1')
    equivalent = equivalent.replace(f'"values":[{body_number}', f'"values":[{body_number}00')
    with repo.transaction() as conn:
        conn.execute("UPDATE tool_operations SET outcome_json=? WHERE operation_id='op-1'", (equivalent,))
        conn.execute("DELETE FROM tool_operations WHERE operation_id='op-0'")
    retry = _run(repo, primary, apply=True, **args)
    assert retry["state"] == "segment_restored" and retry["missing_rows"] == 1
    assert _operations(repo)[1][2] == equivalent

    rounded = restored.replace(f'"values":[{body_number}', '"values":[0.1')
    with repo.transaction() as conn:
        conn.execute("UPDATE tool_operations SET outcome_json=? WHERE operation_id='op-1'", (rounded,))
    retry = _run(repo, primary, apply=True, **args)
    assert retry["error_code"] == "ARCHIVE_RESTORE_OPERATION_CONFLICT"
    assert _operations(repo)[1][2] == rounded
