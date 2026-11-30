"""P1-04：生产清扫入口 sweep_tool_result_blobs_step 写锁外置与同 digest 复用并发互斥回归。"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

from agent_py_agent.agent.local_storage.tool_operations import (
    ToolOperationClaimRequest,
    ToolOperationCompletionRequest,
    new_tool_operation_holder,
)
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.runtime_db import history_retention as hr
from agent_py_agent.agent.runtime_db import tool_result_blobs as blobs
from agent_py_agent.agent.runtime_db.managed_operation_store import ManagedOperationStore
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.settings.defaults import default_config_int
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget, StorageLaneRequest


def _seed_chain(home_dir: Path):
    repo = RuntimeRepository(home_dir / "runtime.db")
    chain = repo.record_run_creation(
        owner_id="owner-r4",
        goal="blob-lockfree",
        conversation_task_id="task-r4",
        thread_id="thread-r4",
        run_id="run-r4",
        role="assistant",
    )
    return repo, ManagedOperationStore(repo), str(chain["attempt_id"])


def _admit_independent_write(db_path: Path) -> str:
    with closing(sqlite3.connect(db_path, timeout=0)) as other:
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute(
                "INSERT INTO metadata(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("probe_concurrent_write", "ok"),
            )
            other.commit()
            return "admitted"
        except sqlite3.Error as exc:
            return getattr(exc, "sqlite_errorname", str(exc))


def test_production_sweep_step_admits_concurrent_writes_during_slow_listdir_and_unlink(tmp_path, monkeypatch):
    """Astra checks.py 复现：生产入口 sweep_tool_result_blobs_step 在慢 listdir/unlink 期间不阻塞同库写事务。"""
    repo = RuntimeRepository(tmp_path / "runtime.db")
    _, orphaned_blob = blobs.externalize_tool_result({"output": "orphan-" * 600}, min_chars=1)
    _, stray_blob = blobs.externalize_tool_result({"output": "stray-" * 600}, min_chars=1)
    assert orphaned_blob is not None and stray_blob is not None

    blobs.write_tool_result_blob(tmp_path, orphaned_blob)
    blobs.write_tool_result_blob(tmp_path, stray_blob)
    old_stamp = time.time() - blobs.TOOL_RESULT_BLOB_GRACE_SECONDS - 60
    for blob in (orphaned_blob, stray_blob):
        os.utime(tmp_path.joinpath(*blobs._parts(blob.digest)), (old_stamp, old_stamp))

    with repo.transaction() as cx:
        cx.execute(
            "INSERT INTO tool_operation_result_blob_orphans(blob_ref, orphaned_at) VALUES(?, ?)",
            (orphaned_blob.ref, old_stamp),
        )
        cx.execute(
            "INSERT INTO metadata(key, value) VALUES('history_retention_cursor:tool_result_blobs', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(int(stray_blob.digest[:2], 16)),),
        )

    observed: dict[str, str] = {}
    real_listdir = blobs.os.listdir
    real_lstat = blobs.os.lstat
    real_unlink = blobs.os.unlink
    stray_path = tmp_path.joinpath(*blobs._parts(stray_blob.digest))

    def probed_listdir(path, *args, **kwargs):
        if Path(path).parent == blobs.tool_result_blob_root(tmp_path):
            observed["listdir"] = _admit_independent_write(repo.db_path)
        return real_listdir(path, *args, **kwargs)

    def probed_lstat(path, *args, **kwargs):
        if Path(path) == stray_path:
            observed["lstat"] = _admit_independent_write(repo.db_path)
        return real_lstat(path, *args, **kwargs)

    def probed_unlink(path, *args, **kwargs):
        if Path(path) == stray_path:
            observed["unlink"] = _admit_independent_write(repo.db_path)
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(blobs.os, "listdir", probed_listdir)
    monkeypatch.setattr(blobs.os, "lstat", probed_lstat)
    monkeypatch.setattr(blobs.os, "unlink", probed_unlink)

    with closing(sqlite3.connect(repo.db_path)) as conn:
        receipt = hr.sweep_tool_result_blobs_step(
            conn,
            cutoff=0,
            max_rows=30,
            owner_home=tmp_path,
            now=time.time(),
        )
        assert not conn.in_transaction
        orphans_left = conn.execute("SELECT blob_ref FROM tool_operation_result_blob_orphans").fetchall()

    assert observed == {"listdir": "admitted", "lstat": "admitted", "unlink": "admitted"}
    assert receipt["deleted_result_blobs"] == 2
    assert receipt["complete"] is True
    assert orphans_left == []
    assert not tmp_path.joinpath(*blobs._parts(orphaned_blob.digest)).exists()
    assert not stray_path.exists()


def test_maintain_runtime_history_lane_blob_sweep_is_nonblocking_for_writers(tmp_path, monkeypatch):
    """完整 maintain_runtime_history_lane 调度路径同样不在 listdir/unlink 期间持 BEGIN IMMEDIATE。"""
    home = home_paths(tmp_path / "owner")
    home.owner_home_dir.mkdir(parents=True)
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy().to_dict()), encoding="utf-8")
    repo = RuntimeRepository(home.owner_home_dir / "runtime.db")

    _, blob = blobs.externalize_tool_result({"output": "lane-stray-" * 500}, min_chars=1)
    assert blob is not None
    blobs.write_tool_result_blob(home.owner_home_dir, blob)
    old_stamp = time.time() - blobs.TOOL_RESULT_BLOB_GRACE_SECONDS - 60
    target = home.owner_home_dir.joinpath(*blobs._parts(blob.digest))
    os.utime(target, (old_stamp, old_stamp))

    with repo.transaction() as cx:
        cx.execute(
            "INSERT INTO metadata(key, value) VALUES('history_retention_cursor:tool_result_blobs', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(int(blob.digest[:2], 16)),),
        )

    observed: dict[str, str] = {}
    real_listdir = blobs.os.listdir
    real_unlink = blobs.os.unlink

    def probed_listdir(path, *args, **kwargs):
        if Path(path).parent == blobs.tool_result_blob_root(home.owner_home_dir):
            observed["listdir"] = _admit_independent_write(repo.db_path)
        return real_listdir(path, *args, **kwargs)

    def probed_unlink(path, *args, **kwargs):
        if Path(path) == target:
            observed["unlink"] = _admit_independent_write(repo.db_path)
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(blobs.os, "listdir", probed_listdir)
    monkeypatch.setattr(blobs.os, "unlink", probed_unlink)

    req = StorageLaneRequest(
        "runtime_history",
        home,
        time.time(),
        {},
        StorageLaneBudget(None, None, None),
        False,
        False,
        None,
        None,
    )
    receipt = hr.maintain_runtime_history_lane(req)

    assert observed == {"listdir": "admitted", "unlink": "admitted"}
    assert receipt["deleted_result_blobs"] == 1
    assert not target.exists()


def _claim_and_settle_same_payload(
    store: ManagedOperationStore,
    attempt_id: str,
    operation_id: str,
    payload: dict,
):
    claim = store.claim_tool_operation(
        ToolOperationClaimRequest(
            owner_id="owner-r4",
            run_id="run-r4",
            task_id="task-r4",
            operation_id=operation_id,
            tool="synthetic_write",
            args_hash="args-" + operation_id,
            idempotency_key="key-" + operation_id,
            idempotency_scope="operation",
            idempotency_namespace="ns",
            holder=new_tool_operation_holder(),
            lease_expires_at=time.time() + 300,
            attempt_id=attempt_id,
        )
    )
    assert claim.action == "execute"
    return store.finish_tool_operation(
        ToolOperationCompletionRequest(
            owner_id="owner-r4",
            run_id="run-r4",
            operation_id=operation_id,
            holder_id=claim.record.holder_id,
            generation=claim.record.generation,
            status="succeeded",
            result=payload,
        )
    )


def test_concurrent_same_digest_reuse_during_sweep_unlink_never_loses_blob(tmp_path, monkeypatch):
    """写方在 sweep 持锁准备 unlink 同 digest 时并发复用并结算：写方在锁后补写，ref=1 且文件与还原完好。"""
    repo, store, attempt_id = _seed_chain(tmp_path)
    min_chars = default_config_int("tool_output_externalize_min_chars")
    payload_text = "same-digest-payload-" * (min_chars // 10 + 10)
    shared_payload = {"ok": True, "output": payload_text}

    seed_settled = _claim_and_settle_same_payload(store, attempt_id, "op-seed", shared_payload)
    assert seed_settled.status == "succeeded"

    with closing(sqlite3.connect(repo.db_path)) as cx:
        blob_ref = cx.execute(
            "SELECT blob_ref FROM tool_operation_result_blobs WHERE operation_id = ?",
            ("op-seed",),
        ).fetchone()[0]
    digest = blob_ref.removeprefix("sha256:")
    blob_path = tmp_path.joinpath(*blobs._parts(digest))
    assert blob_path.is_file()

    old_stamp = time.time() - blobs.TOOL_RESULT_BLOB_GRACE_SECONDS - 100
    os.utime(blob_path, (old_stamp, old_stamp))
    with repo.transaction() as cx:
        blobs.forget_tool_result_blobs(cx, ("op-seed",), now=old_stamp)

    unlink_entered = threading.Event()
    writer_started = threading.Event()
    release_unlink = threading.Event()
    real_unlink = blobs.os.unlink

    def paused_unlink(path, *args, **kwargs):
        if Path(path) == blob_path:
            unlink_entered.set()
            writer_started.wait(timeout=10.0)
            release_unlink.wait(timeout=10.0)
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(blobs.os, "unlink", paused_unlink)

    sweep_errors: list[BaseException] = []
    sweep_receipt: dict = {}

    def run_sweep():
        try:
            with closing(sqlite3.connect(repo.db_path)) as conn:
                sweep_receipt.update(
                    hr.sweep_tool_result_blobs_step(
                        conn,
                        cutoff=0,
                        max_rows=32,
                        owner_home=tmp_path,
                        now=time.time(),
                    )
                )
        except BaseException as exc:
            sweep_errors.append(exc)

    writer_errors: list[BaseException] = []
    writer_result = {}

    def run_writer():
        try:
            assert unlink_entered.wait(timeout=10.0)
            writer_started.set()
            # 让写方先推进到分片互斥边界等待 sweep 释放，再放行 sweep 的 unlink。
            timer = threading.Timer(0.05, release_unlink.set)
            timer.start()
            try:
                settled = _claim_and_settle_same_payload(store, attempt_id, "op-reuse-unlink", shared_payload)
                writer_result["status"] = settled.status
            finally:
                timer.join(timeout=5.0)
        except BaseException as exc:
            release_unlink.set()
            writer_errors.append(exc)

    t_sweep = threading.Thread(target=run_sweep)
    t_writer = threading.Thread(target=run_writer)
    t_sweep.start()
    t_writer.start()
    t_sweep.join(timeout=15.0)
    t_writer.join(timeout=15.0)

    assert not sweep_errors, sweep_errors
    assert not writer_errors, writer_errors
    assert writer_result.get("status") == "succeeded"

    with closing(sqlite3.connect(repo.db_path)) as check_conn:
        ref_count = check_conn.execute(
            "SELECT COUNT(*) FROM tool_operation_result_blobs WHERE blob_ref = ?",
            (blob_ref,),
        ).fetchone()[0]
    assert ref_count == 1
    assert blob_path.is_file()

    record = store.get_tool_operation(owner_id="owner-r4", run_id="run-r4", operation_id="op-reuse-unlink")
    assert record is not None
    assert "externalized_unavailable" not in record.result.get("result_envelope", {})
    assert record.result["output"] == payload_text


def test_concurrent_same_digest_commit_before_sweep_lock_prevents_unlink(tmp_path, monkeypatch):
    """sweep 在候选筛选阶段先看到 0 引用，进入分片锁前写方完成同 digest 复用提交；sweep 持锁复查后不删文件。"""
    repo, store, attempt_id = _seed_chain(tmp_path)
    payload_text = "same-digest-prelock-" * 500
    slim, blob = blobs.externalize_tool_result({"output": payload_text}, min_chars=1)
    assert blob is not None
    blobs.write_tool_result_blob(tmp_path, blob)
    blob_path = tmp_path.joinpath(*blobs._parts(blob.digest))
    old_stamp = time.time() - blobs.TOOL_RESULT_BLOB_GRACE_SECONDS - 100
    os.utime(blob_path, (old_stamp, old_stamp))

    with repo.transaction() as cx:
        cx.execute(
            "INSERT INTO tool_operation_result_blob_orphans(blob_ref, orphaned_at) VALUES(?, ?)",
            (blob.ref, old_stamp),
        )

    orig_lock = blobs._blob_shard_lock
    injected = {"done": False}

    def commit_before_sweep_acquires_lock(owner_home: Path, shard: str):
        if not injected["done"] and shard == blob.digest[:2]:
            injected["done"] = True
            with repo.transaction() as writer:
                blobs.commit_tool_result_blob(writer, owner_home, "op-prelock-reuse", blob)
        return orig_lock(owner_home, shard)

    monkeypatch.setattr(blobs, "_blob_shard_lock", commit_before_sweep_acquires_lock)

    with closing(sqlite3.connect(repo.db_path)) as conn:
        receipt = hr.sweep_tool_result_blobs_step(
            conn,
            cutoff=0,
            max_rows=32,
            owner_home=tmp_path,
            now=time.time(),
        )
        ref_count = conn.execute(
            "SELECT COUNT(*) FROM tool_operation_result_blobs WHERE blob_ref = ?",
            (blob.ref,),
        ).fetchone()[0]
        orphan_count = conn.execute(
            "SELECT COUNT(*) FROM tool_operation_result_blob_orphans WHERE blob_ref = ?",
            (blob.ref,),
        ).fetchone()[0]

    assert injected["done"] is True
    assert receipt["deleted_result_blobs"] == 0
    assert ref_count == 1
    assert orphan_count == 0
    assert blob_path.is_file()
    rehydrated = blobs.rehydrate_tool_result(slim, tmp_path)
    assert rehydrated["output"] == payload_text


def test_shard_max_files_selection_skips_full_sort_and_advances_cursor(tmp_path, monkeypatch):
    """分片文件数超过 max_files 时不调用全目录 sorted()，按游标截断且游标与孤儿清理语义保持一致。"""
    repo = RuntimeRepository(tmp_path / "runtime.db")
    old_stamp = time.time() - blobs.TOOL_RESULT_BLOB_GRACE_SECONDS - 60

    target_shard = None
    created = []
    for idx in range(60):
        _, blob = blobs.externalize_tool_result({"output": f"item-{idx}-" * 300}, min_chars=1)
        assert blob is not None
        if target_shard is None:
            target_shard = blob.digest[:2]
        if blob.digest[:2] == target_shard:
            blobs.write_tool_result_blob(tmp_path, blob)
            os.utime(tmp_path.joinpath(*blobs._parts(blob.digest)), (old_stamp, old_stamp))
            created.append(blob)
            if len(created) >= 6:
                break

    # 若 target_shard 样本不足 6 个，用合规命名在同一个分片补足文件以验证 max_files 截断。
    assert target_shard is not None
    shard_dir = blobs.tool_result_blob_root(tmp_path) / target_shard
    shard_dir.mkdir(parents=True, exist_ok=True)
    while len(created) < 6:
        digest = target_shard + f"{len(created):062x}"
        p = shard_dir / f"{digest}.json"
        p.write_text('{"output":"x"}', encoding="utf-8")
        os.utime(p, (old_stamp, old_stamp))
        created.append(blobs.ToolResultBlob(digest, b'{"output":"x"}'))

    def forbid_sort(*_args, **_kwargs):
        raise AssertionError("sweep_tool_result_blobs 不得对整分片目录列表调用 sorted()")

    monkeypatch.setattr(blobs, "sorted", forbid_sort, raising=False)

    with closing(sqlite3.connect(repo.db_path)) as conn:
        conn.execute(
            "INSERT INTO metadata(key, value) VALUES('history_retention_cursor:tool_result_blobs', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(int(target_shard, 16)),),
        )
        conn.commit()
        first = hr.sweep_tool_result_blobs_step(conn, cutoff=0, max_rows=2, owner_home=tmp_path, now=time.time())
        assert first["deleted_result_blobs"] == 2
        assert first["items"] == 2
        assert first["cursor"] == int(target_shard, 16) + 1

        # 再拨回同一分片，下一轮继续清理剩余过期文件直到清空。
        conn.execute(
            "UPDATE metadata SET value = ? WHERE key = 'history_retention_cursor:tool_result_blobs'",
            (str(int(target_shard, 16)),),
        )
        conn.commit()
        second = hr.sweep_tool_result_blobs_step(conn, cutoff=0, max_rows=10, owner_home=tmp_path, now=time.time())
        assert second["deleted_result_blobs"] == 4
        assert second["cursor"] == int(target_shard, 16) + 1
        assert list(shard_dir.glob("*.json")) == []
