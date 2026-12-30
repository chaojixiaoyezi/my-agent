"""复核退役分页和归档切片，共用原来的双渠道隔离样本。"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from collections import Counter
from contextlib import ExitStack, closing, contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery as wake
from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.runtime_db import runtime_archive as archive
from agent_py_agent.agent.runtime_db import tool_result_blobs as blobs
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import storage_migration
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.tests import test_cxn6_warm as warm
from agent_py_agent.tests.test_hist_people import _finish_links, _links

home = warm.home


@pytest.mark.parametrize("size", [100, wake.STORAGE_LANE_SLICE_ENTRIES])
def test_shared_retirement_budget_preserves_in_place_recovery(home, monkeypatch, size):
    clock = SimpleNamespace(time=lambda: time.time() + 10, time_ns=lambda: time.time_ns() + 10**10,
                            monotonic=time.monotonic)
    for module in (wake, cache_freshness):
        monkeypatch.setattr(module, "time", clock)
    legacy = home / "conversations/tasks"
    legacy.mkdir(parents=True)
    for index in range(1_000):
        key = f"past_{index:05}"
        (legacy / f"{key}.json").write_text(json.dumps({"task_id": key, "status": "completed"}))
    folder = _links(home, size)
    states = wake.OwnerRetirementState

    def finish():
        for _ in range(16):
            state = wake.owner_retirement_readiness(home, current_store=folder.parent)
            if state is not states.UNKNOWN:
                return state
        pytest.fail("退役检查未能走完全部目录")

    assert finish() is states.SETTLED
    stamp = wake._directory_metadata(folder.lstat())
    receipt = wake._closed_links(home, folder, folder.lstat())
    task = "tasks/2026-12-24/srun_00000"
    source = home / task / "work/state.json"
    source.parent.mkdir(parents=True)
    source.write_text('{"task_id":"srun_00000","status":"RUNNING"}')
    (folder / "srun_00000.json").write_text(json.dumps(
        {"task_id": "srun_00000", "status": "active", "task_path": task}))
    assert wake._directory_metadata(folder.lstat()) == stamp
    result = finish(), _finish_links(home)
    print(home.name, size, "已签目录", receipt.complete, "原地恢复", result)
    assert result == (states.PRESENT, True)
    assert not receipt.complete and not receipt.cursor

    # 相同的首片余量，目录真正跨页时仍须保留全终态的核验进度。
    source.write_text('{"task_id":"srun_00000","status":"DONE"}')
    _links(home, wake.STORAGE_LANE_SLICE_ENTRIES + 1)
    assert finish() is states.SETTLED
    assert wake._closed_links(home, folder, folder.lstat()).complete


def _scan(home, monkeypatch, *, revision=1, state=None, budget=8 << 20):
    original = RuntimeRepository._runtime_connection
    returned = 0

    @contextmanager
    def measure(repo, *args, **kwargs):
        with original(repo, *args, **kwargs) as db:
            previous = db.row_factory

            def observe(cursor, row):
                nonlocal returned
                if any(col[0] == "blob_ref" for col in cursor.description):
                    returned += 1
                return previous(cursor, row)

            db.row_factory = observe
            try:
                yield db
            finally:
                db.row_factory = previous

    with monkeypatch.context() as patch:
        patch.setattr(RuntimeRepository, "_runtime_connection", measure)
        progress, missing = archive.scan_legacy_missing_blobs_slice(
            home, scan_state=state, revision=revision, manifest_id=[revision],
            max_bytes=budget, deadline=float("inf"))
    return progress, missing, returned


def _next_runtime_slice(home):
    # 外源变化时每域可以先交还一片，再继续原来的轮转。
    for _ in range(2 * len(storage_migration.DOMAIN_ORDER)):
        receipt = storage_migration.run_storage_migration_slice(
            home, max_rows=128, max_bytes=8 << 20, slice_seconds=5, cpu_budget=1,
            cold_segment_period="day", cold_segment_max_bytes=50 << 20)
        if receipt.get("reason") == "foreground":
            assert receipt["yielded"]
            continue
        assert receipt["error"] is None, receipt
        if receipt["domain"] == "runtime":
            return receipt
    pytest.fail("轮转一圈没有到达运行域")


def test_same_segment_recovery_is_not_packed_twice(home, monkeypatch):
    warm._seed(home, 1_000)
    _, blob = warm._external(0)
    with blobs._index(home, write=True) as db, db:
        row = db.execute("SELECT * FROM blobs WHERE sha256=?", (blob.digest,)).fetchone()
        db.execute("DELETE FROM blobs WHERE sha256=?", (blob.digest,))
    assert _next_runtime_slice(home)["rows"] == 128
    # 首片已经记缺，等原索引恢复，由迁移器将补件并入同一个尚未封口的日段。
    with blobs._index(home, write=True) as db, db:
        db.execute("INSERT INTO blobs VALUES(?,?,?,?,?,?,?,?)", tuple(row))
    for _ in range(10):
        if _next_runtime_slice(home)["complete"]:
            break
    segment, = archive.load_runtime_archive_view(home).segments
    assert segment["rows"] == 1_001
    proof, error, _, deferred = archive.verify_runtime_segment_slice(home, segment)
    assert not deferred and error is None
    assert 1 in proof.incomplete_bodies and proof.verified_blobs[1] == blob.ref
    scan, missing, returned = _scan(home, monkeypatch)
    following = _next_runtime_slice(home)
    counts = [s["rows"] for s in archive.load_runtime_archive_view(home).segments]
    print(home.name, "同段缺口", list(missing), "再封行数", following["rows"], counts, "热引用", returned)
    assert scan["done"] and (missing, following["rows"], counts) == ({}, 0, [1_001])
    assert returned <= 1

    # 仅同一行的相同热引用可以抵消缺口。
    other = warm._external(1)[1].ref
    with closing(sqlite3.connect(home / "runtime.db")) as db, db:
        db.execute("UPDATE tool_operation_result_blobs SET blob_ref=? WHERE operation_id='op-0000'", (other,))
    assert _scan(home, monkeypatch, revision=2)[1] == {"1": other}


@pytest.mark.parametrize("count", [1_000, 10_000])
def test_reversed_range_cannot_cancel_prior_backfill(home, monkeypatch, count):
    warm._seed(home, count)
    segments = warm._cold_rows(home, count, backfill=True)
    path = storage_migration.manifest_path(home)
    manifest = json.loads(path.read_bytes())
    manifest["domains"]["runtime"]["sealed_segments"].append({
        **segments[-1], "relative_path": "data/runtime/archive/2026-01/broken.jsonl", "end_offset": 0})
    path.write_text(json.dumps(manifest))
    # 先看到补件。大档将首片限制在补件的段尾，后续从序列化后的旧游标继续。
    budget = 8 << 20 if count == 1_000 else segments[0]["bytes"]
    scan, missing, returned = _scan(home, monkeypatch, budget=budget)
    first = scan.get("verified_full")
    for _ in range(10):
        if scan["done"]:
            break
        scan, missing, reads = _scan(home, monkeypatch, state=json.loads(json.dumps(scan)))
        returned += reads
    print(home.name, count, "跨段补件", first, "仍缺", list(missing), "热引用", returned)
    assert scan["done"] and missing == {str(count): warm._external(count - 1)[1].ref}
    if count > 1_000:
        assert first == [1]
    assert returned <= len(segments)


def _scan_cost(home, monkeypatch, **limits):
    costs = Counter()
    connect, open_fd = sqlite3.connect, os.open

    def tick():
        costs["steps"] += 100
        return 0

    def count_connect(*args, **kwargs):
        costs["connect"] += 1
        db = connect(*args, **kwargs)
        db.set_progress_handler(tick, 100)
        return db

    def count_open(*args, **kwargs):
        costs["open"] += 1
        return open_fd(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", count_open)
        patch.setattr(sqlite3, "connect", count_connect)
        scan, missing, costs["refs"] = _scan(home, monkeypatch, **limits)
    return scan, missing, costs


@pytest.mark.parametrize("count", [1_000, 10_000])
def test_scan_cost_for_dense_and_sparse_references(home, monkeypatch, count):
    warm._seed(home, count)
    segments = warm._cold_rows(home, count)
    first, missing, dense = _scan_cost(home, monkeypatch, budget=segments[0]["bytes"])
    assert first["next_idx"] == 1 and missing == {"1": warm._external(0)[1].ref}

    # 同一批操作改为只有最后一条外置，每千行单独归档，仍须发现末段的缺件。
    inline = json.dumps({"schema": "managed_operation.v1", "result": {
        "output": "行内结果", "ok": True, "effect_outcome": "confirmed"}})
    with closing(sqlite3.connect(home / "runtime.db")) as db, db:
        db.execute("UPDATE tool_operations SET created_at=1699999999+rowid, handler_started_at=1699999999+rowid,"
                   " settled_at=1700000000+rowid, updated_at=1700000001+rowid")
        db.execute("UPDATE tool_operations SET outcome_json=? WHERE rowid<?", (inline, count))
        db.execute("DELETE FROM tool_operation_result_blobs WHERE operation_id<>?", (f"op-{count-1:04d}",))
    last = warm._external(count - 1)[1]
    with blobs._index(home, write=True) as index, index:
        index.execute("DELETE FROM blobs WHERE sha256=?", (last.digest,))
    state, sealed = {}, []
    for _ in range(count // 1_000):
        state = warm._slice(home, 1_000, state)
        assert state["rows"] == 1_000
        (info, raw), = state["retained_segments"]
        path = home / info["relative_path"]
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_bytes(raw)
        sealed.append(info)
    path = storage_migration.manifest_path(home)
    manifest = json.loads(path.read_bytes())
    manifest["domains"]["runtime"]["sealed_segments"] = sealed
    path.write_text(json.dumps(manifest))
    end, missing, sparse = _scan_cost(home, monkeypatch, revision=2)
    print(home.name, count, "密集首片", dense, "仅末行有引用", sparse)
    assert end["done"] and missing == {str(count): last.ref}
    # 同库、同样一个缺件，包含开库和读 schema 的固定成本。稀疏片不应比密集片多扫历史。
    assert 0 < sparse["steps"] <= dense["steps"]
    assert dense["connect"] == sparse["connect"] == 1
    assert dense["open"] == sparse["open"]
    assert dense["refs"] == sparse["refs"] == 1


@pytest.mark.parametrize("identity", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_warm")])
@pytest.mark.parametrize("count", [1_000, 10_000])
def test_archive_uses_one_stack_through_linked_root(tmp_path, identity, count, monkeypatch):
    prior, moved = tmp_path / "prior", tmp_path / "moved"
    prior.mkdir(mode=0o700)
    prior.rename(moved)
    prior.symlink_to(moved, target_is_directory=True)
    owner = ensure_owner_home(prior, identity)
    assert owner.root == moved.resolve()
    warm._seed(owner.home_dir, count)
    calls = Counter()
    connect = blobs.open_budgeted_sqlite

    class MeasuredStack(ExitStack):
        def __init__(self):
            super().__init__()
            calls["stacks"] += 1

        def __exit__(self, *args):
            calls["exits"] += 1
            if not self._exit_callbacks:
                calls["empty"] += 1
            return super().__exit__(*args)

    def count_open(*args, **kwargs):
        calls["opens"] += 1
        return connect(*args, **kwargs)

    monkeypatch.setattr(blobs, "ExitStack", MeasuredStack, raising=False)
    monkeypatch.setattr(blobs, "open_budgeted_sqlite", count_open)
    result = warm._slice(owner.home_dir, count)
    print(owner.owner_id, count, "链接根归档", calls)
    assert result["complete"] and result["rows"] == result["source_highwater"] == count
    assert not result["domain_state"].get("missing_blobs")
    assert calls["opens"] == 1
    assert calls["stacks"] == calls["exits"] <= 1 and not calls["empty"]
