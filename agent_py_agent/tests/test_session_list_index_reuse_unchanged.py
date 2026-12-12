"""验证 SessionListIndex._refresh 重建时复用未变化文件 stamp 跳过 reader，同时保留其它路径全量重读与 artifact_refs。"""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent.conversation.session_list_index import SessionListIndex


def _make_task_payload(task_id: str, created_at: float, *, artifact_id: str | None = None) -> dict:
    metadata = {}
    if artifact_id is not None:
        metadata["result_artifacts"] = [{"artifact_id": artifact_id, "path": f"out/{artifact_id}.txt"}]
    return {
        "task_id": task_id,
        "created_at": created_at,
        "target_thread_id": "owner",
        "metadata": metadata,
    }


def test_rebuild_after_single_addition_reads_only_new_file_and_preserves_artifact_tasks(tmp_path: Path) -> None:
    root = tmp_path / "tasks"
    root.mkdir()
    total = 512
    for n in range(total):
        art_id = f"art-{n:03}" if n in {0, total - 1} else None
        (root / f"t{n:04}.json").write_text(
            json.dumps(_make_task_payload(f"t{n:04}", float(n + 1), artifact_id=art_id)),
            encoding="utf-8",
        )

    read_calls: list[str] = []

    def reader(path: Path):
        read_calls.append(path.name)
        try:
            return json.loads(path.read_text(encoding="utf-8")), None
        except (OSError, ValueError) as exc:
            return {}, {"code": "READ_ERROR", "detail": str(exc)}

    index = SessionListIndex(root, kind="session_task", reader=reader)
    for _ in range(16):
        page = index.page(limit=5, filter_key="owner")
        if page["coverage"] == "complete":
            break
    else:
        pytest.fail("initial 512-file rebuild did not complete")

    for _ in range(20):
        if index.artifact_tasks("art-000")["coverage"] == "complete":
            break
    else:
        pytest.fail("initial artifact backfill did not complete")
    assert index.artifact_tasks("art-000")["items"][0]["task_id"] == "t0000"
    assert index.artifact_tasks("art-511")["items"][0]["task_id"] == "t0511"

    # 新增一个非首页排名的任务文件（created_at=0.0，不会落在每页返回的 top-1 项内）。
    (root / "t_new.json").write_text(
        json.dumps(_make_task_payload("t_new", 0.0, artifact_id="art-new")),
        encoding="utf-8",
    )

    read_calls.clear()
    refresh_reads: list[str] = []
    in_refresh = False
    original_refresh = index._refresh

    def tracked_refresh(conn):
        nonlocal in_refresh
        in_refresh = True
        try:
            return original_refresh(conn)
        finally:
            in_refresh = False

    def tracked_reader(path: Path):
        if in_refresh:
            refresh_reads.append(path.name)
        return reader(path)

    index.reader = tracked_reader
    index._refresh = tracked_refresh  # type: ignore[method-assign]

    batches = 0
    for _ in range(16):
        batches += 1
        page = index.page(limit=1, filter_key="owner")
        if page["coverage"] == "complete":
            break
    else:
        pytest.fail("post-addition rebuild did not complete")

    # 重建批次仅对新增的 1 个文件调用 reader；512 个未改文件全靠 stamp 命中复用。
    assert refresh_reads == ["t_new.json"]
    assert len(read_calls) == 1 + batches

    # pre-existing 与新文件的 artifact_tasks 索引均完整可用。
    read_calls.clear()
    for art_id, expected_task in (("art-000", "t0000"), ("art-511", "t0511"), ("art-new", "t_new")):
        res = index.artifact_tasks(art_id)
        assert res["coverage"] == "complete"
        assert res["load_errors"] == []
        assert [item["task_id"] for item in res["items"]] == [expected_task]
    # 仅每条返回的候选重读一次原正文，无全量重读。
    assert len(read_calls) == 3


def test_rebuild_rereads_modified_file_and_prunes_deleted_file(tmp_path: Path) -> None:
    root = tmp_path / "tasks"
    root.mkdir()
    for n in range(10):
        (root / f"t{n:02}.json").write_text(
            json.dumps(_make_task_payload(f"t{n:02}", float(n))),
            encoding="utf-8",
        )

    refresh_reads: list[str] = []
    in_refresh = False

    def reader(path: Path):
        if in_refresh:
            refresh_reads.append(path.name)
        return json.loads(path.read_text(encoding="utf-8")), None

    index = SessionListIndex(root, kind="session_task", reader=reader)
    original_refresh = index._refresh

    def tracked_refresh(conn):
        nonlocal in_refresh
        in_refresh = True
        try:
            return original_refresh(conn)
        finally:
            in_refresh = False

    index._refresh = tracked_refresh  # type: ignore[method-assign]
    assert index.page(limit=10)["coverage"] == "complete"

    refresh_reads.clear()
    # 原位改写 t03.json（改变尺寸和内容/时间戳）、删除 t01.json、新增 t10.json。
    (root / "t03.json").write_text(
        json.dumps(_make_task_payload("t03", 999.0, artifact_id="art-updated") | {"extra": "padding-to-change-stamp"}),
        encoding="utf-8",
    )
    (root / "t01.json").unlink()
    (root / "t10.json").write_text(
        json.dumps(_make_task_payload("t10", 100.0)),
        encoding="utf-8",
    )

    page = index.page(limit=10)
    assert page["coverage"] == "complete"
    assert set(refresh_reads) == {"t03.json", "t10.json"}
    returned_ids = [item["task_id"] for item in page["items"]]
    assert returned_ids[0] == "t03"
    assert "t01" not in returned_ids
    assert "t10" in returned_ids
    assert index.artifact_tasks("art-updated")["items"][0]["task_id"] == "t03"


def test_rebuild_reusing_unchanged_rows_still_bumps_revision_and_expires_old_cursor(tmp_path: Path) -> None:
    root = tmp_path / "tasks"
    root.mkdir()
    for n in range(260):
        (root / f"t{n:04}.json").write_text(
            json.dumps(_make_task_payload(f"t{n:04}", float(n + 1))),
            encoding="utf-8",
        )

    index = SessionListIndex(root, kind="session_task", reader=lambda p: (json.loads(p.read_text()), None))
    for _ in range(10):
        if index.page(limit=5)["coverage"] == "complete":
            break

    # 新增一个文件触发新一轮全量重建，第 1 批含大量未变化行，依然必须推进 revision 并使旧分页游标失效。
    (root / "t_extra.json").write_text(
        json.dumps(_make_task_payload("t_extra", 0.5)),
        encoding="utf-8",
    )
    p1 = index.page(limit=5)
    assert p1["coverage"] == "partial"
    assert p1["next_cursor"] is not None
    with index._connection() as conn:
        rev_before = int(index._meta(conn, "revision", "0"))

    p2 = index.page(limit=5, cursor=p1["next_cursor"])
    assert p2["coverage"] == "expired"
    with index._connection() as conn:
        rev_after = int(index._meta(conn, "revision", "0"))
    assert rev_after > rev_before


def test_non_refresh_callers_still_reread_and_artifact_errors_survive_unchanged_rebuild(tmp_path: Path) -> None:
    root = tmp_path / "tasks"
    root.mkdir()
    p0 = root / "t0.json"
    p0.write_text(json.dumps(_make_task_payload("t0", 1.0, artifact_id="art-0")), encoding="utf-8")
    p_bad = root / "t_bad.json"
    p_bad.write_text("{corrupt", encoding="utf-8")

    reads: list[str] = []

    def reader(path: Path):
        reads.append(path.name)
        try:
            return json.loads(path.read_text(encoding="utf-8")), None
        except (OSError, ValueError) as exc:
            return {}, {"code": "READ_ERROR", "detail": str(exc)}

    index = SessionListIndex(root, kind="session_task", reader=reader)
    assert index.page(limit=10)["coverage"] == "complete"
    assert index.artifact_tasks("art-0")["coverage"] == "partial"  # 存在 t_bad 的 artifact_errors

    # 1. publish() 即使在文件 stamp 相同的情况下也保持默认 reuse_unchanged=False 全量重读。
    reads.clear()
    index.publish(p0)
    assert reads == ["t0.json"]

    # 2. _probe_file_identities() 在 stamp 不变时不读，stamp 变化时走默认全量重读。
    # 3. artifact_tasks() 回填（artifact_backfill_complete != '1'）仍以默认 reuse_unchanged=False 全量重读。
    with index._connection() as conn:
        conn.execute("DELETE FROM meta WHERE key IN ('artifact_backfill_complete', 'artifact_backfill_after')")
    reads.clear()
    art_page = index.artifact_tasks("art-0")
    assert set(reads) >= {"t0.json", "t_bad.json"}
    assert art_page["coverage"] == "partial"

    # 4. 添加新文件触发重建：未变化的健康文件（t0.json）不重读，位于 artifact_errors 的记录（t_bad.json）每轮重建重读一次并在仍不可解析时保留其错误行。
    (root / "t1.json").write_text(
        json.dumps(_make_task_payload("t1", 2.0, artifact_id="art-1")),
        encoding="utf-8",
    )
    in_refresh = False
    refresh_reads: list[str] = []
    original_refresh = index._refresh

    def tracked_refresh(conn):
        nonlocal in_refresh
        in_refresh = True
        try:
            return original_refresh(conn)
        finally:
            in_refresh = False

    def spy_reader(path: Path):
        if in_refresh:
            refresh_reads.append(path.name)
        return reader(path)

    index._refresh = tracked_refresh  # type: ignore[method-assign]
    index.reader = spy_reader
    assert index.page(limit=10)["coverage"] == "complete"
    assert sorted(refresh_reads) == ["t1.json", "t_bad.json"]
    assert index.artifact_tasks("art-0")["coverage"] == "partial"
    assert index.artifact_tasks("art-1")["items"][0]["task_id"] == "t1"
    with index._connection() as conn:
        assert conn.execute("SELECT task_path FROM artifact_errors").fetchall()[0][0] == "t_bad.json"




def test_single_transient_read_error_on_final_publish_heals_on_next_rebuild(tmp_path: Path) -> None:
    root = tmp_path / "tasks"
    root.mkdir()
    payload = _make_task_payload("t0", 1.0, artifact_id="art-0")
    (root / "t0.json").write_text(json.dumps(payload), encoding="utf-8")
    (root / "t1.json").write_text(json.dumps(_make_task_payload("t1", 2.0, artifact_id="art-1")), encoding="utf-8")
    fail_once: set[str] = set()
    reads: list[str] = []

    def reader(path: Path):
        reads.append(path.name)
        if path.name in fail_once:
            fail_once.discard(path.name)  # one simulated I/O error; the file is readable afterwards
            return {}, {"code": "SESSION_TASK_READ_FAILED", "path": str(path)}
        return json.loads(path.read_text(encoding="utf-8")), None

    index = SessionListIndex(root, kind="session_task", reader=reader)
    assert index.artifact_tasks("art-0")["coverage"] == "complete"

    # Final canonical write (atomic replace, as SessionTaskStore does); its list-index publish hits one read error.
    staged = root / "t0.json.tmp"
    staged.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(staged, root / "t0.json")
    fail_once.add("t0.json")
    index.publish(root / "t0.json")
    with index._connection() as conn:
        assert [row[0] for row in conn.execute("SELECT task_path FROM artifact_errors")] == ["t0.json"]
    info = root.stat()  # deterministic rebuild trigger on coarse-timestamp filesystems
    os.utime(root, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000))

    reads.clear()
    healed = index.artifact_tasks("art-0")
    assert healed["coverage"] == "complete"
    assert [item["task_id"] for item in healed["items"]] == ["t0"]
    assert "t1.json" not in reads  # the healthy unchanged row is still not re-read
    assert index.artifact_tasks("art-1")["coverage"] == "complete"
    with index._connection() as conn:
        assert conn.execute("SELECT 1 FROM artifact_errors LIMIT 1").fetchone() is None




def test_published_pages_keep_generation_and_cursor_while_writer_holds_gate(tmp_path):
    import time
    from concurrent.futures import ThreadPoolExecutor

    from agent_py_agent.agent.common.json_io import locked_json_path
    from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget

    root = tmp_path / "tasks"
    index = SessionListIndex(root, kind="session_task", reader=lambda path: (json.loads(path.read_bytes()), None))
    assert index.page(projection_only=True)["coverage"] == "initializing"
    assert not list(tmp_path.iterdir())
    root.mkdir()
    for name, position in (("second", 1), ("first", 2)):
        (root / f"{name}.json").write_text(json.dumps(_make_task_payload(name, position)), encoding="utf-8")
    before = index.refresh_page(budget=RetentionScanBudget(128, 1048576, time.monotonic() + 5))
    assert before["coverage"] == "complete"
    with ThreadPoolExecutor(1) as readers, locked_json_path(index.path):
        schema_time = index.path.stat().st_mtime_ns
        first = readers.submit(index.page, projection_only=True, limit=1).result(timeout=1)
        assert first["coverage"] == "complete"
        assert first["generation"] == before["generation"]
        assert [item["task_id"] for item in first["items"]] == ["first"]
        second = readers.submit(index.page, projection_only=True, limit=1,
                                cursor=first["next_cursor"]).result(timeout=1)
        assert [item["task_id"] for item in second["items"]] == ["second"]
        assert second["next_cursor"] is None
        assert index.path.stat().st_mtime_ns == schema_time
        assert not index.path.with_suffix(index.path.suffix + "-wal").exists()
