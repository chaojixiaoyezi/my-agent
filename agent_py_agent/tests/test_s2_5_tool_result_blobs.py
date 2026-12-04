"""S2-5：tool_operations 大结果外置成内容寻址 blob。

锁定：
- 不到阈值的结果原样内联；到阈值时 output、result_envelope、redacted_input 外置，outcome_json 只留回执，
  还原后与原结果逐字段相同。
- 受管结算：blob 在写事务之外落盘，结算事务登记引用；查询原操作与重放都还原原结果，handler 不重跑。
- blob 缺失或损坏：返回结构化占位，ok 与副作用事实不变，重放仍不重跑 handler。
- blob 在写入与结算提交之间被删：结算持段锁补写，再在写事务登记引用；
  blob 写不进时照旧内联，结算结果不变。
- 瘦身、删除行、人工核对改写结果时同事务撤引用并记入待回收队列；人工核对 abandoned（仍是 UNKNOWN）保留引用。
- 清扫时在 runtime 写事务外复核并删旧副本：引用、入队和 mtime 依原宽限期判断，已校验合包后才能删旧正文；
  引用表缺失的存量库一个都不删。runtime_history 车道只在 blob 目录存在时加这一步。
- 业务读方读到外置行时照常投影；宿主路径策略把 blob 目录列为业务聚合，模型文件工具不能直接读。
- outcome_json 的 p99 行大小不超过阈值。
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.runtime_db import history_retention as retention
from agent_py_agent.agent.runtime_db import managed_operation_store as managed
from agent_py_agent.agent.runtime_db import tool_result_blobs as blobs
from agent_py_agent.agent.runtime_db.managed_operation_store import (
    ManagedOperationStore,
    settle_pending_verification,
)
from agent_py_agent.agent.runtime_db.operation_reconciliation_authority import (
    pending_operation_revision,
)
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.settings.defaults import default_config_int
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.agent.tooling.tool_operation_coordinator import (
    ToolOperationExecutionRequest,
    execute_tool_operation,
)
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget, StorageLaneRequest
from agent_py_agent.tests import test_v13_w0_observation_readers as observation

# 业务读方用例沿用观察夹具：真实 Gateway、隔离 HOME（autouse）。
background_http = observation.background_http
isolated_home = observation.isolated_home
LIMIT = default_config_int("tool_output_externalize_min_chars")
BIG = "大结果" * (LIMIT // 2)
DAY = 86400


def _chain(tmp_path, *, owner_id="owner-a", owner_home="home"):
    repo = RuntimeRepository(tmp_path / owner_home / "runtime.db")
    chain = repo.record_run_creation(owner_id=owner_id, goal="s2-5", conversation_task_id="task-a",
                                     thread_id="thread-a", run_id="run-a", role="assistant")
    return repo, ManagedOperationStore(repo), str(chain["attempt_id"])


def _request(store, attempt_id, operation_id, invoke, *, owner_id="owner-a"):
    return ToolOperationExecutionRequest(
        store=store, store_required=True, owner_id=owner_id, run_id="run-a", task_id="task-a",
        operation_id=operation_id, tool_name="synthetic_write", args_hash="args-" + operation_id,
        idempotency_key="key-" + operation_id, idempotency_scope="operation", idempotency_namespace="ns",
        timeout_seconds=30, invoke=invoke, attempt_id=attempt_id)


def _big():
    return ToolHandlerOutcome("synthetic_write", True, BIG)


def _small():
    return ToolHandlerOutcome("synthetic_write", True, "小")


def _unexpected():
    raise AssertionError("已结算的操作重放时不应重跑 handler")


def _outcome(repo, operation_id):
    with sqlite3.connect(repo.db_path) as conn:
        return conn.execute("SELECT outcome_json FROM tool_operations WHERE operation_id=?",
                            (operation_id,)).fetchone()[0]


def _refs(repo):
    with sqlite3.connect(repo.db_path) as conn:
        return (dict(conn.execute("SELECT operation_id, blob_ref FROM tool_operation_result_blobs").fetchall()),
                dict(conn.execute("SELECT blob_ref, orphaned_at FROM tool_operation_result_blob_orphans").fetchall()))


def _generation_metadata(conn):
    return dict(conn.execute("SELECT key, value FROM metadata WHERE key IN "
        "('schema_generation', 'tool_result_blob_generation_owner', 'tool_result_blob_prior_schema_generation')"))


def _legacy_path(home, ref):
    digest = ref.removeprefix("sha256:")
    return Path(home).joinpath(*blobs._parts(digest))


def _packed_location(home, ref):
    digest = ref.removeprefix("sha256:")
    root = blobs.tool_result_blob_root(home) / "segments"
    with closing(sqlite3.connect((root / "index.sqlite3").as_uri() + "?mode=ro", uri=True)) as index:
        segment, offset, last_use = index.execute(
            "SELECT segment, offset, last_use FROM blobs JOIN segments USING(segment) WHERE sha256=?", (digest,),
        ).fetchone()
    return root / segment, offset, last_use


def _read_body(home, ref):
    return blobs.read_tool_result_body(home, ref.removeprefix("sha256:"))


def _legacy_written(home, text):
    _, blob = blobs.externalize_tool_result({"output": text}, min_chars=1)
    path = _legacy_path(home, blob.ref)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(blob.data)
    return blob


def _discover_legacy(home, *bodies):
    # 发现阶段先校验并合包。即使旧文件 mtime 很新，也单独验证清扫的保留与延期规则。
    discovered_at = time.time() - 60 * DAY
    for _ in range(100):
        facts = blobs.compact_legacy_tool_result_blobs_slice(home, now=discovered_at)
        assert "error" not in facts, facts
        if facts["complete"]:
            break
    else:
        pytest.fail("旧副本发现未完成")
    for blob in bodies:
        assert blobs.read_packed(home, blob.digest) == blob.data
        # 复用段内正文延长段本身的寿命，便于独立观察旧副本的队列和轮转行为。
        blobs.write_tool_result_blob(home, blob)


def _age(home, blob, seconds):
    stamp = time.time() - seconds
    os.utime(Path(home).joinpath(*blobs._parts(blob.digest)), (stamp, stamp))


def test_small_results_stay_inline_and_large_ones_round_trip(tmp_path):
    small = {"ok": True, "output": "x" * 100, "result_envelope": {"a": 1}}
    assert blobs.externalize_tool_result(small, min_chars=1000) == (small, None)
    large = {"schema_version": "tool_execution_result.v1", "tool": "t", "ok": True, "handler_executed": True,
             "output": "输出" * 2000, "result_envelope": {"rows": list(range(300))}, "redacted_input": {"path": "a"}}
    slim, blob = blobs.externalize_tool_result(large, min_chars=1000)
    assert blob is not None
    assert (slim["output"], slim["result_envelope"], slim["redacted_input"]) == ("", {}, {})
    receipt = slim["externalized"]
    assert receipt == {"schema": blobs.TOOL_RESULT_BLOB_SCHEMA, "ref": "sha256:" + hashlib.sha256(blob.data).hexdigest(),
                       "bytes": len(blob.data), "fields": ["output", "result_envelope", "redacted_input"],
                       "preview": large["output"][:blobs.TOOL_RESULT_PREVIEW_CHARS]}
    assert {key: slim[key] for key in ("schema_version", "tool", "ok", "handler_executed")} == {
        key: large[key] for key in ("schema_version", "tool", "ok", "handler_executed")}
    # 已外置的结果不会再外置一次。
    assert blobs.externalize_tool_result(slim, min_chars=1) == (slim, None)
    blobs.write_tool_result_blob(tmp_path, blob)
    path, offset, last_use = _packed_location(tmp_path, receipt["ref"])
    original = path.read_bytes()
    assert original[offset:] == blob.data and path.stat().st_mode & 0o077 == 0
    assert blobs.rehydrate_tool_result(slim, tmp_path) == large
    # 同内容再写只续索引保留期，正文位置和段字节不变。
    blobs.write_tool_result_blob(tmp_path, blob)
    same_path, same_offset, refreshed = _packed_location(tmp_path, receipt["ref"])
    assert same_path == path and same_offset == offset and refreshed > last_use and path.read_bytes() == original


@pytest.mark.parametrize("generation", [None, "0", "1"])
def test_managed_settle_externalizes_large_results_and_replays_them(tmp_path, generation):
    repo, store, attempt = _chain(tmp_path)
    if generation is not None:
        with closing(sqlite3.connect(repo.db_path)) as conn, conn:
            conn.execute("INSERT INTO metadata VALUES ('schema_generation', ?)", (generation,))
    repo = RuntimeRepository(repo.db_path)
    store = ManagedOperationStore(repo)
    # 旧代库先正常写入内联结果，只有首次实际提交外置结果才升代。
    assert execute_tool_operation(_request(store, attempt, "op-small", _small)).ok
    assert "externalized" not in json.loads(_outcome(repo, "op-small"))["result"]
    with closing(sqlite3.connect(repo.db_path)) as conn:
        assert _generation_metadata(conn) == ({} if generation is None else {"schema_generation": generation})
    assert _refs(repo) == ({}, {})

    first = execute_tool_operation(_request(store, attempt, "op-big", _big))
    assert first.ok and first.output == BIG
    raw = _outcome(repo, "op-big")
    assert len(raw) < 4_000
    receipt = json.loads(raw)["result"]["externalized"]
    assert _refs(repo) == ({"op-big": receipt["ref"]}, {})
    assert _read_body(repo.db_path.parent, receipt["ref"]) is not None
    reader = ManagedOperationStore(RuntimeRepository(repo.db_path, read_only=True))
    record = reader.get_tool_operation(owner_id="owner-a", run_id="run-a", operation_id="op-big")
    assert record.result["output"] == BIG and "externalized" not in record.result
    repo = RuntimeRepository(repo.db_path)
    store = ManagedOperationStore(repo)
    replay = execute_tool_operation(_request(store, attempt, "op-big", _unexpected))
    assert replay.ok and replay.output == BIG and replay.handler_executed is False
    assert execute_tool_operation(_request(store, attempt, "op-big-next", _big)).ok
    assert set(_refs(repo)[0]) == {"op-big", "op-big-next"}
    with closing(sqlite3.connect(repo.db_path)) as conn:
        assert _generation_metadata(conn) == {
            "schema_generation": "2", "tool_result_blob_generation_owner": "tool_result_blob.v1",
            "tool_result_blob_prior_schema_generation": generation if generation is not None else "absent",
        }


@pytest.mark.parametrize("entry", ["current_schema", "migrate_schema", "first_write"])
def test_adopts_legacy_tool_result_blobs_from_the_original_reference(tmp_path, entry):
    repo, store, attempt = _chain(tmp_path)
    assert execute_tool_operation(_request(store, attempt, "op-existing-blob", _big)).ok
    outcome = _outcome(repo, "op-existing-blob")
    refs = _refs(repo)

    # 将段展开为旧版的散文件，模拟已写入正文和引用但尚未发布围栏的库。
    _switch_to_legacy(repo.db_path.parent, refs[0]["op-existing-blob"])
    with closing(sqlite3.connect(repo.db_path)) as conn, conn:
        conn.executemany("DELETE FROM metadata WHERE key=?", [(key,) for key in _generation_metadata(conn)])
        if entry == "migrate_schema":
            conn.execute("DELETE FROM metadata WHERE key='sqlite_schema_fingerprint'")
        assert not _generation_metadata(conn)
    if entry == "first_write":
        repo.create_task(owner_id="owner-a", goal="同库首次写入")
    else:
        repo = RuntimeRepository(repo.db_path)

    with closing(sqlite3.connect(repo.db_path)) as conn:
        assert _generation_metadata(conn) == {
            "schema_generation": "2", "tool_result_blob_generation_owner": "tool_result_blob.v1",
            "tool_result_blob_prior_schema_generation": "absent",
        }
    assert _outcome(repo, "op-existing-blob") == outcome and _refs(repo) == refs
    replay = execute_tool_operation(_request(ManagedOperationStore(repo), attempt, "op-existing-blob", _unexpected))
    assert replay.ok and replay.output == BIG and replay.handler_executed is False


def test_blob_generation_and_reference_roll_back_together(tmp_path):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    _, blob = blobs.externalize_tool_result({"output": "atomic"}, min_chars=1)
    assert blob is not None

    with pytest.raises(RuntimeError, match="abort blob settlement"), blobs.locked_tool_result_blob_commit(tmp_path, blob):
        with repo.transaction() as conn:
            blobs.commit_tool_result_blob(conn, tmp_path, "op-aborted", blob, shard_locked=True)
            assert _generation_metadata(conn)["schema_generation"] == "2"
            assert conn.execute("SELECT blob_ref FROM tool_operation_result_blobs").fetchone()[0] == blob.ref
            with closing(sqlite3.connect(repo.db_path)) as observer:
                assert not _generation_metadata(observer)
                assert not observer.execute("SELECT 1 FROM tool_operation_result_blobs").fetchone()
            raise RuntimeError("abort blob settlement")

    with closing(sqlite3.connect(repo.db_path)) as conn:
        assert not _generation_metadata(conn)
    assert _refs(repo) == ({}, {})


def _switch_to_legacy(home, ref):
    path = _legacy_path(home, ref)
    segment, _, _ = _packed_location(home, ref)
    assert blobs.unpack_segments_to_legacy(home)["restored"] == 1
    segment.unlink()
    (segment.parent / "index.sqlite3").unlink()
    return path


@pytest.mark.parametrize(("layout", "damage", "reason"), [
    ("legacy", "missing", "missing"), ("legacy", "corrupt", "corrupt"),
    ("pack", "missing", "corrupt"), ("pack", "corrupt", "corrupt"),
])
def test_a_missing_or_corrupt_blob_replays_a_placeholder_without_rerunning(tmp_path, layout, damage, reason):
    repo, store, attempt = _chain(tmp_path)
    assert execute_tool_operation(_request(store, attempt, "op-big", _big)).ok
    slim = json.loads(_outcome(repo, "op-big"))["result"]
    receipt = slim["externalized"]
    home, ref = repo.db_path.parent, receipt["ref"]
    path = _switch_to_legacy(home, ref) if layout == "legacy" else _packed_location(home, ref)[0]
    if damage == "missing":
        path.unlink()
    else:
        path.write_bytes(b"{}")
    record = store.get_tool_operation(owner_id="owner-a", run_id="run-a", operation_id="op-big")
    facts = ("schema_version", "tool", "ok", "handler_executed", "effect_outcome", "error_code")
    assert record.status == "succeeded" and record.result["ok"] is True
    assert {key: record.result.get(key) for key in facts} == {key: slim.get(key) for key in facts}
    assert record.result["result_envelope"] == {"externalized_unavailable": {
        "reason": reason, "ref": receipt["ref"], "bytes": receipt["bytes"]}}
    assert record.result["output"].endswith(BIG[:blobs.TOOL_RESULT_PREVIEW_CHARS])
    assert record.result["externalized"] == receipt
    replay = execute_tool_operation(_request(store, attempt, "op-big", _unexpected))
    assert replay.ok and replay.handler_executed is False and reason in replay.output


def test_settle_rewrites_a_blob_removed_before_the_commit(tmp_path, monkeypatch):
    repo, store, attempt = _chain(tmp_path)

    def write_then_lose(owner_home, blob):
        blobs.write_tool_result_blob(owner_home, blob)
        # 清扫或外部删除落在写入与结算提交之间。
        _packed_location(Path(owner_home), blob.ref)[0].unlink()

    monkeypatch.setattr(managed, "write_tool_result_blob", write_then_lose)
    assert execute_tool_operation(_request(store, attempt, "op-big", _big)).ok
    receipt = json.loads(_outcome(repo, "op-big"))["result"]["externalized"]
    assert _read_body(repo.db_path.parent, receipt["ref"]) is not None
    record = store.get_tool_operation(owner_id="owner-a", run_id="run-a", operation_id="op-big")
    assert record.result["output"] == BIG


def test_a_blob_that_cannot_be_written_falls_back_to_inline(tmp_path, monkeypatch):
    repo, store, attempt = _chain(tmp_path)

    def full_disk(owner_home, blob):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(managed, "write_tool_result_blob", full_disk)
    assert execute_tool_operation(_request(store, attempt, "op-big", _big)).ok
    stored = json.loads(_outcome(repo, "op-big"))["result"]
    # 外置失败不改变结算：结果照旧内联、状态是成功，也不登记引用。
    assert stored["output"] == BIG and "externalized" not in stored
    assert _refs(repo) == ({}, {})
    record = store.get_tool_operation(owner_id="owner-a", run_id="run-a", operation_id="op-big")
    assert record.status == "succeeded" and record.result["output"] == BIG


@pytest.mark.parametrize("owner_id", ["local/main", "providers/feishu/users/ou_packing"])
@pytest.mark.parametrize("fault", ["missing", "corrupt_after_write"])
def test_damaged_blob_index_preserves_definitive_tool_outcome(tmp_path, monkeypatch, caplog, owner_id, fault):
    repo, store, attempt = _chain(tmp_path, owner_id=owner_id, owner_home=f"owners/{owner_id}")
    seed = _request(store, attempt, "op-seed", _big, owner_id=owner_id)
    assert execute_tool_operation(seed).ok
    segment_dir = blobs.tool_result_blob_root(repo.db_path.parent) / "segments"
    index = segment_dir / "index.sqlite3"
    packed = {part.name: part.read_bytes() for part in segment_dir.glob("*.pack")}
    assert packed
    expected_error = "DamagedFrame"
    if fault == "missing":
        index.unlink()
    else:
        expected_error = "DatabaseError"

        def corrupt_after_write(owner_home, blob):
            blobs.write_tool_result_blob(owner_home, blob)
            packed.update((part.name, part.read_bytes()) for part in segment_dir.glob("*.pack"))
            index.write_bytes(b"invalid sqlite header")

        monkeypatch.setattr(managed, "write_tool_result_blob", corrupt_after_write)

    handler_calls = []
    output = BIG + ":已完成"

    def handle():
        handler_calls.append("returned")
        return ToolHandlerOutcome("synthetic_write", True, output, result_envelope={"proof": "effect-complete"},
                                  handler_executed=True)

    request = _request(store, attempt, "op-definitive", handle, owner_id=owner_id)
    result = execute_tool_operation(request)
    assert result.ok and result.handler_executed and result.output == output
    with closing(sqlite3.connect(repo.db_path)) as conn:
        row = conn.execute("SELECT status, outcome_json FROM tool_operations WHERE operation_id=?",
                           (request.operation_id,)).fetchone()
    assert row[0] == "SUCCEEDED"
    outcome = json.loads(row[1])
    assert outcome["result"]["output"] == output
    assert outcome["result"]["result_envelope"]["proof"] == "effect-complete"
    assert "externalized" not in outcome["result"] and outcome["unknown_reason"] == ""
    assert "_inline_result" not in outcome
    assert set(_refs(repo)[0]) == {"op-seed"}
    assert {part.name: part.read_bytes() for part in segment_dir.glob("*.pack")} == packed
    assert "TOOL_RESULT_BLOB_WRITE_FAILED" in caplog.text and f"error_type={expected_error}" in caplog.text
    if fault == "missing":
        assert not index.exists() and "工具结果索引缺失" in caplog.text
    else:
        assert index.read_bytes() == b"invalid sqlite header" and "SQLITE_NOTADB" in caplog.text

    reader = ManagedOperationStore(RuntimeRepository(repo.db_path))
    record = reader.get_tool_operation(owner_id=owner_id, run_id="run-a", operation_id=request.operation_id)
    assert record.status == "succeeded" and record.result["output"] == output
    replay = execute_tool_operation(_request(reader, attempt, request.operation_id, handle, owner_id=owner_id))
    assert replay.ok and not replay.handler_executed and replay.output == output
    assert handler_calls == ["returned"]


def _settle_run(repo):
    with repo.transaction() as conn:
        conn.execute("UPDATE agent_runs SET status='done' WHERE run_id='run-a'")
        conn.execute("UPDATE agent_attempts SET status='done', ended_at=? WHERE agent_run_id IN "
                     "(SELECT agent_run_id FROM agent_runs WHERE run_id='run-a')", (time.time(),))


def test_slimming_and_retirement_queue_the_blob_for_sweeping(tmp_path):
    repo, store, attempt = _chain(tmp_path)
    for operation_id in ("op-slim", "op-retire"):
        assert execute_tool_operation(_request(store, attempt, operation_id, lambda: ToolHandlerOutcome(
            "synthetic_write", True, BIG + operation_id))).ok
    assert execute_tool_operation(_request(store, attempt, "op-tail", _small)).ok
    refs, _ = _refs(repo)
    _settle_run(repo)
    conn = sqlite3.connect(repo.db_path)
    try:
        # 瘦身按 rowid 先到 op-slim（一条额度）；随后删除合同删掉表尾以外的两行（op-slim 已没有引用）。
        slimmed = retention.slim_terminal_tool_outcomes_step(conn, cutoff=time.time() + 10, max_rows=1)
        assert slimmed["slimmed"] == 1
        assert _refs(repo)[0] == {"op-retire": refs["op-retire"]}
        assert set(_refs(repo)[1]) == {refs["op-slim"]}
        conn.execute("INSERT INTO metadata(key,value) VALUES(?, 'enforce') "
                     "ON CONFLICT(key) DO UPDATE SET value='enforce'", (retention._RETIRE_MODE_KEY,))
        conn.commit()
        retired = retention.retire_terminal_tool_operations_step(conn, cutoff=time.time() + 10, max_rows=100,
                                                                 now=time.time())
        assert retired["retired_tool_operations"] == 2
        assert {row[0] for row in conn.execute("SELECT operation_id FROM tool_operations")} == {"op-tail"}
    finally:
        conn.close()
    assert _refs(repo)[0] == {}
    assert set(_refs(repo)[1]) == {refs["op-slim"], refs["op-retire"]}
    # 引用撤了，blob 仍在盘上，等清扫按宽限期回收。
    assert all(_read_body(repo.db_path.parent, ref) is not None for ref in refs.values())


def _isolated_pending_operation(repo, operation_id, text):
    run = repo.record_run_creation(owner_id="local/main", run_id="run-" + operation_id, role="main", thread_id="")
    slim, blob = blobs.externalize_tool_result({
        "schema_version": "tool_execution_result.v1", "tool": "fixture", "ok": False, "handler_executed": True,
        "output": text, "effect_outcome": "unknown"}, min_chars=1)
    blobs.write_tool_result_blob(repo.db_path.parent, blob)
    with repo.transaction() as conn:
        conn.execute(
            "INSERT INTO tool_operations(operation_id, agent_run_id, attempt_id, attempt_generation, "
            "tool_operation_generation, operation_type, status, handler_started_at, settled_at, outcome_json, "
            "created_at, updated_at) VALUES(?,?,?,1,1,'fixture','FAILED',1,1,?,1,1)",
            (operation_id, run["agent_run_id"], run["attempt_id"],
             json.dumps({"args_hash": "original", "result": slim}, ensure_ascii=False)))
        blobs.commit_tool_result_blob(conn, repo.db_path.parent, operation_id, blob)
    return blob


def _revision(repo, operation_id):
    with sqlite3.connect(repo.db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT o.*, ar.current_attempt_id, ar.current_attempt_generation, ar.workspace_epoch "
            "FROM tool_operations o JOIN agent_runs ar ON ar.agent_run_id=o.agent_run_id WHERE o.operation_id=?",
            (operation_id,)).fetchone()
    return pending_operation_revision(row)


def test_manual_verification_releases_the_reference_unless_the_operation_stays_unknown(tmp_path):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    recorded = _isolated_pending_operation(repo, "op-recorded", "已执行" * LIMIT)
    abandoned = _isolated_pending_operation(repo, "op-abandoned", "未知" * LIMIT)
    for operation_id, disposition in (("op-recorded", "recorded"), ("op-abandoned", "abandoned")):
        outcome = settle_pending_verification(repo, owner_id="local/main", operation_id=operation_id,
                                              disposition=disposition, expected_revision=_revision(repo, operation_id))
        assert outcome["settled"] is True, outcome
    references, orphans = _refs(repo)
    # recorded 用人工结论替换了原结果；abandoned 仍是 UNKNOWN，原结果与引用都保留。
    assert references == {"op-abandoned": abandoned.ref}
    assert set(orphans) == {recorded.ref}
    assert "externalized" not in json.loads(_outcome(repo, "op-recorded"))["result"]
    assert json.loads(_outcome(repo, "op-abandoned"))["result"]["externalized"]["ref"] == abandoned.ref


def _sweep(conn, home, *, cursor=0, max_files=100):
    result = blobs.sweep_tool_result_blobs(conn, home, cursor=cursor, max_files=max_files, now=time.time())
    assert not conn.in_transaction
    return result


def test_sweep_deletes_only_unreferenced_blobs_past_the_grace_period(tmp_path):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    home, grace = tmp_path, blobs.TOOL_RESULT_BLOB_GRACE_SECONDS
    referenced, queued, reused, fresh_queue, requeued = (_legacy_written(home, name * 9) for name in "abcde")
    stray_old, stray_new = _legacy_written(home, "f" * 9), _legacy_written(home, "g" * 9)
    for blob in (referenced, queued, fresh_queue, requeued, stray_old):
        _age(home, blob, grace + 60)
    _discover_legacy(home, referenced, queued, reused, fresh_queue, requeued, stray_old, stray_new)
    with repo.transaction() as conn:
        for operation_id, blob in (("op-ref", referenced), ("op-requeued", requeued)):
            blobs.commit_tool_result_blob(conn, home, operation_id, blob)
        old, recent = time.time() - grace - 60, time.time()
        conn.executemany("INSERT INTO tool_operation_result_blob_orphans(blob_ref, orphaned_at) VALUES(?,?)",
                         [(queued.ref, old), (reused.ref, old), (fresh_queue.ref, recent), (requeued.ref, old)])
    conn = sqlite3.connect(repo.db_path)
    try:
        cursor, complete, items, deleted, released = _sweep(conn, home, cursor=int(stray_old.digest[:2], 16))
        remaining = {row[0] for row in conn.execute("SELECT blob_ref FROM tool_operation_result_blob_orphans")}
    finally:
        conn.close()
    present = {blob.ref for blob in (referenced, queued, reused, fresh_queue, requeued, stray_old, stray_new)
               if _legacy_path(home, blob.ref).is_file()}
    # 过期孤儿（队列里的与从未登记的）被删；有引用、mtime 新（刚被复用）、入队未满宽限期的都留下。
    assert present == {referenced.ref, reused.ref, fresh_queue.ref, requeued.ref, stray_new.ref}
    assert deleted == 2 and released == len(queued.data) + len(stray_old.data)
    # 刚被复用的留在队列等下一轮；已被重新引用的出队；未满宽限期的本轮不看。
    assert remaining == {reused.ref, fresh_queue.ref}
    assert complete and cursor == int(stray_old.digest[:2], 16) + 1 and items >= 4


def test_sweep_is_bounded_and_drains_the_queue_before_rotating(tmp_path):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    home, grace = tmp_path, blobs.TOOL_RESULT_BLOB_GRACE_SECONDS
    queued = [_legacy_written(home, f"q{index}" * 9) for index in range(5)]
    for blob in queued:
        _age(home, blob, grace + 60)
    _discover_legacy(home, *queued)
    with repo.transaction() as conn:
        conn.executemany("INSERT INTO tool_operation_result_blob_orphans(blob_ref, orphaned_at) VALUES(?,?)",
                         [(blob.ref, time.time() - grace - 60 + index) for index, blob in enumerate(queued)])
    conn = sqlite3.connect(repo.db_path)
    try:
        cursor, complete, items, deleted, _ = _sweep(conn, home, cursor=7, max_files=3)
        assert (cursor, complete, items, deleted) == (7, False, 3, 3)
        # 队列余 2 条：清空后剩下的 1 条额度轮转检查一个分片，游标前进。
        cursor, complete, items, deleted, _ = _sweep(conn, home, cursor=cursor, max_files=3)
        assert (cursor, complete, deleted) == (8, True, 2) and items >= 2
    finally:
        conn.close()
    assert not any(_legacy_path(home, blob.ref).exists() for blob in queued)


# 双轨审查 D-P1-4：一批孤儿在宽限期内被复用刷新了 mtime（复用方崩溃、没提交引用），入队时刻却还是旧的；
#   不顺延就一直排在队首占满每片额度，后面真正过期的孤儿与分片清扫都轮不到。
def test_refreshed_orphans_leave_the_head_of_the_queue(tmp_path):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    home, grace = tmp_path, blobs.TOOL_RESULT_BLOB_GRACE_SECONDS
    refreshed = [_legacy_written(home, f"r{index}" * 9) for index in range(4)]
    expired = [_legacy_written(home, f"x{index}" * 9) for index in range(3)]
    for blob in refreshed:
        _age(home, blob, 60)
    for blob in expired:
        _age(home, blob, grace + 60)
    _discover_legacy(home, *refreshed, *expired)
    now = time.time()
    with repo.transaction() as conn:
        conn.executemany("INSERT INTO tool_operation_result_blob_orphans(blob_ref, orphaned_at) VALUES(?,?)",
                         [(blob.ref, now - 2 * grace) for blob in refreshed]
                         + [(blob.ref, now - grace - 10) for blob in expired])
    conn = sqlite3.connect(repo.db_path)
    try:
        first = _sweep(conn, home, cursor=7, max_files=4)
        second = _sweep(conn, home, cursor=first[0], max_files=4)
        queue = dict(conn.execute("SELECT blob_ref, orphaned_at FROM tool_operation_result_blob_orphans").fetchall())
    finally:
        conn.close()
    # 刷新过的留在盘上与队列里，入队时刻顺延到 mtime；真正过期的第二片全部删掉，队列清空、分片游标前进。
    assert all(_legacy_path(home, blob.ref).is_file() for blob in refreshed)
    assert not any(_legacy_path(home, blob.ref).exists() for blob in expired)
    assert set(queue) == {blob.ref for blob in refreshed}
    assert all(queue[blob.ref] >= now - grace for blob in refreshed)
    assert second[1] is True and second[0] == first[0] + 1


def test_the_sweep_step_deletes_without_holding_runtime_db_write_lock(tmp_path, monkeypatch):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    stray = _legacy_written(tmp_path, "h" * 9)
    _age(tmp_path, stray, blobs.TOOL_RESULT_BLOB_GRACE_SECONDS + 60)
    _discover_legacy(tmp_path, stray)
    original, probes = blobs._unlink_stale, []

    def probe(home, digest, cutoff, **kwargs):
        other = sqlite3.connect(repo.db_path, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
        finally:
            other.close()
        probes.append(digest)
        return original(home, digest, cutoff, **kwargs)

    monkeypatch.setattr(blobs, "_unlink_stale", probe)
    conn = sqlite3.connect(repo.db_path)
    try:
        conn.execute("INSERT INTO metadata(key,value) VALUES('history_retention_cursor:tool_result_blobs', ?)",
                     (str(int(stray.digest[:2], 16)),))
        conn.commit()
        result = retention.sweep_tool_result_blobs_step(conn, cutoff=0, max_rows=10, now=time.time(),
                                                        owner_home=tmp_path)
        assert not conn.in_transaction
    finally:
        conn.close()
    assert probes == [stray.digest] and result["deleted_result_blobs"] == 1
    assert not _legacy_path(tmp_path, stray.ref).exists()


def test_databases_without_the_reference_table_never_delete_blobs(tmp_path):
    stray = _legacy_written(tmp_path, "i" * 9)
    _age(tmp_path, stray, blobs.TOOL_RESULT_BLOB_GRACE_SECONDS + 60)
    with sqlite3.connect(tmp_path / "legacy.db") as conn:
        conn.execute("CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT)")
        blobs.forget_tool_result_blobs(conn, ("op",))
        assert _sweep(conn, tmp_path, cursor=int(stray.digest[:2], 16)) == (
            int(stray.digest[:2], 16), True, 0, 0, 0)
    assert _legacy_path(tmp_path, stray.ref).is_file()


def _lane(home, now):
    return StorageLaneRequest("runtime_history", home, now, {}, StorageLaneBudget(None, None, None),
                              False, False, None, None)


def test_the_runtime_history_lane_sweeps_only_when_the_blob_directory_exists(tmp_path):
    home = home_paths(tmp_path / "isolated")
    home.owner_home_dir.mkdir(parents=True)
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy().to_dict()), encoding="utf-8")
    RuntimeRepository(home.owner_home_dir / "runtime.db")
    receipt = retention.maintain_runtime_history_lane(_lane(home, time.time()))
    assert "deleted_result_blobs" not in receipt and "tool_result_blobs" not in receipt["cursor"]
    stray = _legacy_written(home.owner_home_dir, "j" * 9)
    _age(home.owner_home_dir, stray, blobs.TOOL_RESULT_BLOB_GRACE_SECONDS + 60)
    _discover_legacy(home.owner_home_dir, stray)
    with sqlite3.connect(home.owner_home_dir / "runtime.db") as conn:
        conn.execute("INSERT INTO metadata(key,value) VALUES('history_retention_cursor:tool_result_blobs', ?)",
                     (str(int(stray.digest[:2], 16)),))
    receipt = retention.maintain_runtime_history_lane(_lane(home, time.time()))
    assert receipt["deleted_result_blobs"] == 1
    assert receipt["cursor"]["tool_result_blobs"] == int(stray.digest[:2], 16) + 1
    assert not _legacy_path(home.owner_home_dir, stray.ref).exists()


def test_business_readers_rehydrate_externalized_operations(background_http):
    from agent_py_agent.agent.conversation.business_access import BusinessActor
    from agent_py_agent.agent.local_storage.tool_operations import (
        ToolOperationClaimRequest,
        ToolOperationCompletionRequest,
        new_tool_operation_holder,
    )
    from agent_py_agent.agent.tooling.tool_operation_coordinator import _result_payload

    services, task = observation.observed_task(background_http)
    runtime, run = observation.seed_observed_runtime(services, task)
    operations, run_id, operation_id = ManagedOperationStore(runtime), "observed-" + task.task_id, "op-large-reader"
    claimed = operations.claim_tool_operation(ToolOperationClaimRequest(
        owner_id=services.owner_id, run_id=run_id, task_id=run["task_id"], operation_id=operation_id,
        tool="scripts", args_hash="args", idempotency_key=operation_id, idempotency_scope="operation",
        idempotency_namespace="roundtrip", holder=new_tool_operation_holder(), lease_expires_at=time.time() + 900,
        attempt_id=run["attempt_id"]))
    assert claimed.action == "execute"
    redacted = {"action": "run", "script_id": "collect"}
    payload = _result_payload(ToolHandlerOutcome(
        "scripts", True, "z" * LIMIT, call_id=operation_id, handler_executed=True, duration_ms=17,
        result_envelope={"tool_operation": {"result_ref": "tool-operation:" + operation_id},
                         "redacted_input": redacted}))
    operations.finish_tool_operation(ToolOperationCompletionRequest(
        services.owner_id, run_id, operation_id, claimed.record.holder_id, claimed.record.generation,
        "succeeded", payload))
    with runtime._runtime_connection() as conn:
        stored = json.loads(conn.execute("SELECT outcome_json FROM tool_operations WHERE operation_id=?",
                                         (operation_id,)).fetchone()[0])
    # 输入随大字段外置：库里只剩回执，读方要按回执还原才看得到。
    assert stored["result"]["redacted_input"] == {} and "externalized" in stored["result"]
    observation.wire(services, runtime)
    actor = BusinessActor(services.owner_id, "roundtrip", services.observation, lambda action, facts: True)
    data = services.observation.query("tool_calls.get", {"operation_id": operation_id}, actor=actor)
    assert data["redacted_input"] == redacted
    assert data["result_ref"] == payload["result_ref"] and data["tool_call"]["duration_ms"] == 17


def test_the_blob_directory_is_a_business_aggregate(tmp_path):
    from agent_py_agent.agent.path_access_policy import PathAccessPolicy, business_aggregate_paths

    owner = (tmp_path / "home/owners/local/main").resolve()
    roots = business_aggregate_paths(owner)
    assert blobs.tool_result_blob_root(owner) in roots
    policy = PathAccessPolicy.from_values(mode="full", owner_scope_root=owner, business_aggregate_roots=roots)
    blocked = policy.check(blobs.tool_result_blob_root(owner) / "ab" / ("ab" + "0" * 62 + ".json"))
    assert blocked.code == "PATH_HOST_MANAGED_STORE_BLOCKED"


def test_outcome_json_p99_stays_under_the_threshold(tmp_path):
    repo, store, attempt = _chain(tmp_path)
    rng = random.Random(25)
    # 大多数结果很小，少数巨大；外加阈值两侧的边界长度。
    sizes = [int(rng.lognormvariate(6, 2)) for _ in range(96)] + [LIMIT - 1, LIMIT, LIMIT + 1, LIMIT * 10]
    for index, size in enumerate(sizes):
        text = "y" * size
        assert execute_tool_operation(_request(store, attempt, f"op-{index}", lambda text=text: ToolHandlerOutcome(
            "synthetic_write", True, text))).ok
    with sqlite3.connect(repo.db_path) as conn:
        lengths = sorted(row[0] for row in conn.execute("SELECT length(outcome_json) FROM tool_operations"))
    assert len(lengths) == len(sizes)
    assert lengths[int(0.99 * (len(lengths) - 1))] <= LIMIT
    # 外置只看三项大字段，其余结算元数据有界：最大行也只比阈值多出这一点。
    assert lengths[-1] <= LIMIT + 4_096
