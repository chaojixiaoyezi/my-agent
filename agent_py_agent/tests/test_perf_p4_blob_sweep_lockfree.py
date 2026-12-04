"""P1-04：生产清扫入口 sweep_tool_result_blobs_step 写锁外置与同 digest 复用并发互斥回归。"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.local_storage.tool_operations import (
    ToolOperationClaimRequest,
    ToolOperationCompletionRequest,
    new_tool_operation_holder,
)
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.runtime_db import history_retention as hr
from agent_py_agent.agent.runtime_db import managed_operation_store as managed
from agent_py_agent.agent.runtime_db import recovery_guard
from agent_py_agent.agent.runtime_db import tool_result_blobs as blobs
from agent_py_agent.agent.runtime_db.managed_operation_store import ManagedOperationStore
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.settings.defaults import default_config_int
from agent_py_agent.agent.tooling import tool_operation_coordinator as coordinator
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.agent.tooling.tool_operation_coordinator import (
    ToolOperationExecutionRequest,
    _result_payload,
    execute_tool_operation,
)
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


@pytest.mark.parametrize("owner_parts", [("local", "main"), ("feishu", "ou_retention")])
def test_runtime_blob_sweep_adopts_live_grace_and_defers_on_invalid_source(tmp_path, monkeypatch, owner_parts):
    from agent_py_agent.agent.settings.config import load_config
    from agent_py_agent.agent.settings.defaults import DEFAULT_LEGACY_SEGMENT_UNLINK_GRACE_DAYS
    from agent_py_agent.agent.settings.live_switches import live_config_write_scope

    home = home_paths(tmp_path.joinpath("owners", *owner_parts))
    home.owner_home_dir.mkdir(parents=True)
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy().to_dict()), encoding="utf-8")
    repo = RuntimeRepository(home.owner_home_dir / "runtime.db")
    with repo.transaction():
        pass
    blobs.tool_result_blob_root(home.owner_home_dir).mkdir(parents=True)

    config_path = tmp_path / "agent.yaml"
    config_key = "legacy_segment_unlink_grace_days"
    config_path.write_text(f"{config_key}: '14'\n", encoding="utf-8")
    config = load_config(config_path)
    observed = []

    def sweep(conn, owner_home, *, cursor, max_files, now, **options):
        assert not conn.in_transaction
        assert owner_home == home.owner_home_dir
        observed.append((cursor, options))
        return cursor + 1, cursor % 2 == 1, 1, 0, 0

    monkeypatch.setattr(hr, "sweep_tool_result_blobs", sweep)
    request = StorageLaneRequest(
        "runtime_history", home, time.time(), {}, StorageLaneBudget(None, None, None),
        False, False, None, None, config=config,
    )
    initial = hr.maintain_runtime_history_lane(request, report_pacing=True)
    assert initial["catchup_rounds"] >= 1
    assert observed == [(0, {"unlink_grace_seconds": 14 * 86400}), (1, {"unlink_grace_seconds": 14 * 86400})]
    assert initial["cursor"]["tool_result_blobs"] == 2

    with live_config_write_scope([config_path]):
        config_path.write_text(f"{config_key}: 0\n", encoding="utf-8")
    zero = hr.maintain_runtime_history_lane(replace(request, cursor=initial["cursor"]))
    assert zero["cursor"]["tool_result_blobs"] == 4
    assert observed[2:] == [(2, {"unlink_grace_seconds": 0}), (3, {"unlink_grace_seconds": 0})]

    for content, error_type in (("invalid", "ValueError"), (None, "FileNotFoundError")):
        with live_config_write_scope([config_path]):
            if content is None:
                config_path.unlink()
            else:
                config_path.write_text(f"{config_key}: {content}\n", encoding="utf-8")
        blocked = hr.maintain_runtime_history_lane(replace(request, cursor=zero["cursor"]))
        assert not blocked["complete"]
        assert blocked["deferred_reason"] == "blob_unlink_grace_unavailable"
        assert blocked["cursor"]["tool_result_blobs"] == 4
        assert blocked["deleted_result_blobs"] == 0
        assert blocked["errors"][0]["code"] == "LEGACY_BLOB_UNLINK_GRACE_UNAVAILABLE"
        assert blocked["errors"][0]["error_type"] == error_type
        assert blocked["errors"][0]["effect_outcome"] == "not_started"
    assert len(observed) == 4

    hr.maintain_runtime_history_lane(replace(request, config=SimpleNamespace()))
    default = {"unlink_grace_seconds": DEFAULT_LEGACY_SEGMENT_UNLINK_GRACE_DAYS * 86400}
    assert observed[4:] == [(4, default), (5, default)]
    hr.maintain_runtime_history_lane(replace(request, config=None))
    assert observed[6:] == [(6, {}), (7, {})]


@pytest.mark.parametrize("invalid", ["-1", "false", "invalid", "[]", '""', "1.5"])
def test_explicit_invalid_legacy_grace_is_not_normalized_to_default(tmp_path, invalid):
    from agent_py_agent.agent.settings.config import load_config

    path = tmp_path / "agent.yaml"
    path.write_text(f"legacy_segment_unlink_grace_days: {invalid}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="legacy_segment_unlink_grace_days"):
        load_config(path)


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


def test_same_shard_settlement_during_slow_sweep_unlink_never_blocks_unrelated_tool(tmp_path, monkeypatch):
    """R2-04 三方交错：清扫在 _unlink_stale 暂停删 B，同分片工具 A 结算等待分片锁期间，无关工具 C 零阻塞零重试立即成功。"""
    repo, store, attempt_id = _seed_chain(tmp_path)
    threshold = default_config_int("tool_output_externalize_min_chars")
    payload_text = "A" * max(2048, threshold + 300)
    data = _result_payload(ToolHandlerOutcome("synthetic_write", True, payload_text, handler_executed=True))
    _, live_blob = blobs.externalize_tool_result(data)
    assert live_blob is not None

    orphan_blob = None
    for idx in range(10000):
        _, candidate = blobs.externalize_tool_result({"output": f"orphan.{idx}"}, min_chars=1)
        if candidate is not None and candidate.digest[:2] == live_blob.digest[:2] and candidate.digest != live_blob.digest:
            orphan_blob = candidate
            break
    assert orphan_blob is not None

    blobs.write_tool_result_blob(tmp_path, orphan_blob)
    orphan_path = tmp_path.joinpath(*blobs._parts(orphan_blob.digest))
    old_stamp = time.time() - blobs.TOOL_RESULT_BLOB_GRACE_SECONDS - 80
    os.utime(orphan_path, (old_stamp, old_stamp))
    with repo.transaction() as cx:
        cx.execute(
            "INSERT INTO tool_operation_result_blob_orphans(blob_ref, orphaned_at) VALUES(?, ?)",
            (orphan_blob.ref, old_stamp),
        )

    prewritten = threading.Event()
    sweep_in_unlink = threading.Event()
    tool_a_at_shard_lock = threading.Event()
    release_sweep = threading.Event()

    orig_write = managed.write_tool_result_blob
    orig_lock = blobs._blob_shard_lock
    orig_unlink_stale = blobs._unlink_stale

    def ordered_write(owner_home, blob):
        orig_write(owner_home, blob)
        prewritten.set()
        assert sweep_in_unlink.wait(timeout=10.0)

    @contextmanager
    def traced_shard_lock(owner_home: Path, shard: str):
        if threading.current_thread().name == "tool-a-settle" and prewritten.is_set() and shard == live_blob.digest[:2]:
            tool_a_at_shard_lock.set()
        with orig_lock(owner_home, shard):
            yield

    def paused_unlink_stale(home: Path, digest: str, cutoff: float):
        if digest == orphan_blob.digest:
            sweep_in_unlink.set()
            assert release_sweep.wait(timeout=15.0)
        return orig_unlink_stale(home, digest, cutoff)

    monkeypatch.setattr(managed, "write_tool_result_blob", ordered_write)
    monkeypatch.setattr(blobs, "_blob_shard_lock", traced_shard_lock)
    monkeypatch.setattr(blobs, "_unlink_stale", paused_unlink_stale)

    sweep_errors: list[BaseException] = []
    sweep_receipt: dict = {}
    tool_a_errors: list[BaseException] = []
    tool_a_result: dict = {}

    def run_sweep():
        try:
            assert prewritten.wait(timeout=10.0)
            with closing(sqlite3.connect(repo.db_path)) as conn:
                sweep_receipt.update(
                    hr.sweep_tool_result_blobs_step(
                        conn,
                        cutoff=0,
                        max_rows=8,
                        owner_home=tmp_path,
                        now=time.time(),
                    )
                )
        except BaseException as exc:
            sweep_errors.append(exc)

    def run_tool_a():
        try:
            settled = _claim_and_settle_same_payload(store, attempt_id, "op-tool-a", data)
            tool_a_result["status"] = settled.status
        except BaseException as exc:
            tool_a_errors.append(exc)

    t_sweep = threading.Thread(target=run_sweep, name="sweep-blob-b")
    t_tool_a = threading.Thread(target=run_tool_a, name="tool-a-settle")
    t_sweep.start()
    t_tool_a.start()

    try:
        assert tool_a_at_shard_lock.wait(timeout=10.0), (sweep_errors, tool_a_errors)
        # 给工具 A 一点时间推进到 flock 等待，确认它未持 runtime.db BEGIN IMMEDIATE 写锁。
        time.sleep(0.05)
        assert _admit_independent_write(repo.db_path) == "admitted"

        claim_attempts = 0
        busy_checks = 0
        real_claim = store.claim_tool_operation
        real_busy_check = coordinator.is_transient_sqlite_busy_error

        def counted_claim(req):
            nonlocal claim_attempts
            claim_attempts += 1
            return real_claim(req)

        def counted_busy_check(exc):
            nonlocal busy_checks
            busy_checks += 1
            return real_busy_check(exc)

        monkeypatch.setattr(store, "claim_tool_operation", counted_claim)
        monkeypatch.setattr(coordinator, "is_transient_sqlite_busy_error", counted_busy_check)

        invoked: list[int] = []
        request_c = ToolOperationExecutionRequest(
            store=store,
            store_required=True,
            owner_id="owner-r4",
            run_id="run-r4",
            task_id="task-r4",
            operation_id=f"tool_call:{attempt_id}:other",
            tool_name="synthetic_write",
            args_hash="sha256:other",
            idempotency_key="unrelated-tool-c",
            idempotency_scope="operation",
            idempotency_namespace="ns",
            timeout_seconds=30,
            invoke=lambda: (
                invoked.append(1),
                ToolHandlerOutcome("synthetic_write", True, "ok", handler_executed=True),
            )[1],
            attempt_id=attempt_id,
        )
        result_c = execute_tool_operation(request_c)
        assert result_c.ok is True
        assert result_c.output == "ok"
        assert result_c.error_code == ""
        assert result_c.handler_executed is True
        assert invoked == [1]
        assert claim_attempts == 1
        assert busy_checks == 0
    finally:
        release_sweep.set()
        t_sweep.join(timeout=10.0)
        t_tool_a.join(timeout=10.0)

    assert not t_sweep.is_alive() and not t_tool_a.is_alive()
    assert not sweep_errors, sweep_errors
    assert not tool_a_errors, tool_a_errors
    assert sweep_receipt.get("deleted_result_blobs") == 1
    assert not orphan_path.exists()
    assert tool_a_result.get("status") == "succeeded"

    with closing(sqlite3.connect(repo.db_path)) as check_conn:
        ref_count = check_conn.execute(
            "SELECT COUNT(*) FROM tool_operation_result_blobs WHERE blob_ref = ?",
            (live_blob.ref,),
        ).fetchone()[0]
    assert ref_count == 1
    live_path = tmp_path.joinpath(*blobs._parts(live_blob.digest))
    assert live_path.is_file()

    rehydrated = store.get_tool_operation(owner_id="owner-r4", run_id="run-r4", operation_id="op-tool-a")
    assert rehydrated is not None
    assert rehydrated.result["output"] == payload_text

    replay = execute_tool_operation(
        ToolOperationExecutionRequest(
            store=store,
            store_required=True,
            owner_id="owner-r4",
            run_id="run-r4",
            task_id="task-r4",
            operation_id="op-tool-a",
            tool_name="synthetic_write",
            args_hash="args-op-tool-a",
            idempotency_key="key-op-tool-a",
            idempotency_scope="operation",
            idempotency_namespace="ns",
            timeout_seconds=30,
            invoke=lambda: (_ for _ in ()).throw(AssertionError("replay must not rerun handler")),
            attempt_id=attempt_id,
        )
    )
    assert replay.ok is True
    assert replay.handler_executed is False
    assert replay.output == payload_text


def test_settlement_releases_shard_lock_across_admission_retry_backoff(tmp_path, monkeypatch):
    """R2-04：BEGIN IMMEDIATE 遇 SQLITE_BUSY / 准入延后时，每次尝试退出即释放分片锁，绝不持锁睡眠退避。"""
    repo, store, attempt_id = _seed_chain(tmp_path)
    threshold = default_config_int("tool_output_externalize_min_chars")
    payload_text = "B" * max(2048, threshold + 300)
    data = {"ok": True, "output": payload_text}
    _, live_blob = blobs.externalize_tool_result(data)
    assert live_blob is not None

    claim = store.claim_tool_operation(
        ToolOperationClaimRequest(
            owner_id="owner-r4",
            run_id="run-r4",
            task_id="task-r4",
            operation_id="op-retry-lock",
            tool="synthetic_write",
            args_hash="args-op-retry-lock",
            idempotency_key="key-op-retry-lock",
            idempotency_scope="operation",
            idempotency_namespace="ns",
            holder=new_tool_operation_holder(),
            lease_expires_at=time.time() + 300,
            attempt_id=attempt_id,
        )
    )
    assert claim.action == "execute"

    active_locks = 0
    lock_events: list[str] = []
    orig_lock = blobs._blob_shard_lock

    @contextmanager
    def tracked_lock(owner_home: Path, shard: str):
        nonlocal active_locks
        with orig_lock(owner_home, shard):
            active_locks += 1
            lock_events.append("enter")
            try:
                yield
            finally:
                active_locks -= 1
                lock_events.append("exit")

    real_conn_fn = repo._runtime_connection
    injected = {"done": False}
    seen_lock_depth_during_sleep: list[int] = []

    @contextmanager
    def busy_once_conn():
        with real_conn_fn() as conn:
            if not injected["done"]:
                # 模拟连接准入延后（同 SQLITE_BUSY 触发 retry_settlement_admission 退避路径）。
                injected["done"] = True
                raise RuntimeDatabaseDeferred(
                    "sqlite_connection_capacity_database",
                    effect_scope="database_connection_admission",
                    effect_outcome="not_started",
                )
            yield conn

    orig_sleep = recovery_guard.time.sleep

    def spy_sleep(seconds: float):
        seen_lock_depth_during_sleep.append(active_locks)
        orig_sleep(min(seconds, 0.01))

    monkeypatch.setattr(blobs, "_blob_shard_lock", tracked_lock)
    monkeypatch.setattr(repo, "_runtime_connection", busy_once_conn)
    monkeypatch.setattr(recovery_guard.time, "sleep", spy_sleep)

    settled = store.finish_tool_operation(
        ToolOperationCompletionRequest(
            owner_id="owner-r4",
            run_id="run-r4",
            operation_id="op-retry-lock",
            holder_id=claim.record.holder_id,
            generation=claim.record.generation,
            status="succeeded",
            result=data,
        )
    )
    assert settled.status == "succeeded"
    assert seen_lock_depth_during_sleep == [0]
    assert active_locks == 0
    assert lock_events.count("enter") == lock_events.count("exit")
    rehydrated = store.get_tool_operation(owner_id="owner-r4", run_id="run-r4", operation_id="op-retry-lock")
    assert rehydrated is not None
    assert rehydrated.result["output"] == payload_text
