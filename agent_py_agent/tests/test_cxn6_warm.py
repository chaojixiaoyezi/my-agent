"""启动归档和空闲复查。用同一批真实段正文覆盖两个渠道的 owner。"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from collections import Counter
from contextlib import closing, contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery as wake
from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.runtime_db import runtime_archive as archive
from agent_py_agent.agent.runtime_db import tool_result_blobs as blobs
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.agent.user_space.storage_lane_proof import LegacySweep, StorageLaneProofs
from agent_py_agent.tests.test_b2_rtdb_runtime_archive import _tool
from agent_py_agent.tests.test_hist_people import _links


@pytest.fixture(params=[OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_warm")])
def home(tmp_path, request):
    return ensure_owner_home(tmp_path.resolve(), request.param).home_dir


def _external(index):
    return blobs.externalize_tool_result({"ok": True, "output": str(index), "result_envelope": {"text": "x" * 4096}})


def _seed(home, count, *, legacy=False):
    """按标准帧批量放入一个不足 50 MiB 的段。旧副本保留迁移时刻和分片布局。"""
    now = time.time()
    bucket = blobs.cold_segment_bucket("day", now)
    name = blobs.segment_name(bucket, ".pack")
    segment = home.joinpath(*blobs.SEGMENTS, name)
    segment.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    runtime = home / "runtime.db"
    RuntimeRepository(runtime)
    with (blobs._index(home, write=True) as db, db, segment.open("xb") as stream,
          closing(sqlite3.connect(runtime)) as source, source):
        source.execute("INSERT INTO tasks(task_id,owner_id,created_at,updated_at) VALUES('task',?,?,?)",
                       (home.name, now, now))
        source.execute("INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at) "
                       "VALUES('tr','task','done',?,?)", (now, now))
        source.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,status,current_attempt_id,created_at,updated_at) "
                       "VALUES('run','tr','done','attempt-run',?,?)", (now, now))
        source.execute("INSERT INTO agent_attempts(attempt_id,agent_run_id,attempt_generation,status,started_at,ended_at) "
                       "VALUES('attempt-run','run',1,'done',?,?)", (now, now))
        for i in range(count):
            slim, blob = _external(i)
            start = stream.tell()
            header = blobs._header(blob.digest, len(blob.data), now)
            stream.write(blobs.encode_json_frame(header))
            db.execute("INSERT INTO blobs VALUES(?,?,?,?,?,?,?,?)", (
                blob.digest, header["original_relpath"], name, start, stream.tell(), len(blob.data),
                now, now if legacy else None))
            stream.write(blob.data)
            if legacy:
                path = home / header["original_relpath"]
                path.parent.mkdir(mode=0o700, exist_ok=True)
                path.write_bytes(blob.data)
            _tool(source, i, created=now, outcome=json.dumps({"result": slim}))
            source.execute("INSERT INTO tool_operation_result_blobs VALUES(?,?,?)",
                           (f"op-{i:04d}", blob.ref, len(blob.data)))
        assert stream.tell() <= blobs.MAX_BYTES
        db.execute("INSERT INTO segments(segment,bucket,end_pos,last_use) VALUES(?,?,?,?)",
                   (name, bucket, stream.tell(), now))
    return segment


def _slice(home, count, state=None):
    return archive.prepare_runtime_archive_slice(
        home, state=state or {}, max_rows=count, max_bytes=1 << 30,
        deadline=float("inf"), should_yield=lambda: False)


@pytest.mark.parametrize("count", [1_000, 10_000])
def test_archive_borrows_index_only_for_this_slice(home, count, monkeypatch):
    _seed(home, count)
    calls = Counter()
    connect, directory = blobs.open_budgeted_sqlite, blobs._projection_directory

    def count_open(*args, **kwargs):
        calls["opens"] += 1
        return connect(*args, **kwargs)

    def count_dir(*args, **kwargs):
        calls["chains"] += 1
        return directory(*args, **kwargs)

    monkeypatch.setattr(blobs, "open_budgeted_sqlite", count_open)
    monkeypatch.setattr(blobs, "_projection_directory", count_dir)
    receipt = _slice(home, count)
    assert receipt["rows"] == receipt["source_highwater"] == count
    for _, data in receipt["retained_segments"]:
        for raw in data.splitlines():
            row = json.loads(raw)
            assert json.loads(row["result_blob"]["text"])["output"] == str(row["source_offset"] - 1)
    print(home.name, count, calls)
    assert calls == {"opens": 1, "chains": 1}


@pytest.mark.skipif(os.name != "posix", reason="目录模式为 POSIX 权限")
@pytest.mark.parametrize("change", ["mode", "replace", "segment", "permission"])
def test_archive_rechecks_inside_slice(home, monkeypatch, change):
    segment = _seed(home, 1_000)
    index = segment.parent / "index.sqlite3"
    read = archive.read_tool_result_body
    connect = blobs.open_budgeted_sqlite
    opens = 0
    reads = 0

    def count_opens(*args, **kwargs):
        nonlocal opens
        opens += 1
        return connect(*args, **kwargs)

    def after_read(root, digest):
        nonlocal reads
        data = read(root, digest)
        reads += 1
        if reads == 500:
            if change == "mode":
                segment.parent.chmod(0o755)
            elif change == "permission":
                index.chmod(0)
            elif change == "replace":
                index.rename(index.with_suffix(".saved"))
                index.write_bytes(b"damaged")
            else:
                segment.rename(segment.with_suffix(".saved"))
        return data

    monkeypatch.setattr(archive, "read_tool_result_body", after_read)
    monkeypatch.setattr(blobs, "open_budgeted_sqlite", count_opens)
    first = _slice(home, 1_000)
    assert first["rows"] == first["source_highwater"] == 500
    assert opens <= 2
    paused = _slice(home, 1_000, first)
    assert paused["error"]["code"] == "RUNTIME_ARCHIVE_RESULT_BODY_UNAVAILABLE"
    assert paused["source_highwater"] == 500
    if change == "mode":
        segment.parent.chmod(0o700)
    elif change == "permission":
        index.chmod(0o600)
    elif change == "replace":
        index.with_suffix(".saved").replace(index)
    else:
        segment.with_suffix(".saved").replace(segment)
    final = _slice(home, 1_000, paused)
    assert final["rows"] == 500 and final["source_highwater"] == 1_000


def _cold_rows(home, count, backfill=False):
    """旧清单没有 missing_blobs 清单项，原件 1 和最后一件缺失，后补的 1 可以排在原段之前。"""
    generation = archive.runtime_archive_generation(home)
    segments = []
    lines = []
    with closing(sqlite3.connect(home / "runtime.db")) as db:
        for offset, row in enumerate(db.execute(
                f"SELECT {','.join(archive._COLUMNS)} FROM tool_operations ORDER BY rowid"), 1):
            payload = dict(zip(archive._COLUMNS, row, strict=True))
            _, blob = _external(offset - 1)
            body = {"ref": blob.ref}
            body.update({"missing": True} if offset in (1, count) else {"text": blob.data.decode()})
            record = {"payload": payload, "source_offset": offset, "result_blob": body}
            lines.append((offset, json.dumps(record, separators=(",", ":")).encode() + b"\n"))
            if backfill and offset == 1:
                record["result_blob"] = {"ref": blob.ref, "text": blob.data.decode()}
                full = [(offset, json.dumps(record).encode() + b"\n")]
            if offset in (count // 2, count):
                segments.extend(archive._prepare_segments(generation, {"2026-01": lines}))
                lines = []
    if backfill:
        segments[:0] = archive._prepare_segments(generation, {"2026-02": full})
    for info, raw in segments:
        path = home / info["relative_path"]
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_bytes(raw)
    manifest = home.joinpath(*archive._MANIFEST_PARTS)
    manifest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    domain = {"source_generation": generation, "source_highwater": count, "sealed_segments": [s for s, _ in segments]}
    manifest.write_text(json.dumps({"schema": archive._MANIFEST_SCHEMA, "domains": {"runtime": domain}}))
    return [s for s, _ in segments]


@pytest.mark.parametrize("count", [1_000, 10_000])
def test_missing_scan_reads_only_affected_hot_rows(home, count, monkeypatch):
    _seed(home, count)
    segments = _cold_rows(home, count)
    original = RuntimeRepository._runtime_connection
    seen = Counter()

    @contextmanager
    def instrument(self, *args, **kwargs):
        with original(self, *args, **kwargs) as db:
            old = db.row_factory

            def observe(cursor, row):
                if "blob_ref" in (col[0] for col in cursor.description):
                    seen["references"] += 1
                return row

            db.row_factory = observe
            try:
                yield db
            finally:
                db.row_factory = old

    monkeypatch.setattr(RuntimeRepository, "_runtime_connection", instrument)

    def scan(state, revision, budget):
        return archive.scan_legacy_missing_blobs_slice(
            home, scan_state=state, revision=revision, manifest_id=[revision],
            max_bytes=budget, deadline=float("inf"))

    first, missing = scan(None, 1, segments[0]["bytes"])
    assert not first["done"] and first["next_idx"] == 1 and missing == {"1": _external(0)[1].ref}
    n = seen["references"]
    last, missing = scan(json.loads(json.dumps(first)), 1, segments[1]["bytes"])
    assert last["done"] and missing == {"1": _external(0)[1].ref, str(count): _external(count - 1)[1].ref}
    print(home.name, count, "缺正文核对每片读取热引用", n, seen["references"] - n, "已记完整", len(first["verified_full"]))
    assert n == seen["references"] - n == 1 and first["verified_full"] == []
    # 清单换代即失效。先见完整补段再见旧缺口，不能再补一次。
    updated = _cold_rows(home, count, backfill=True)
    state, _ = scan(first, 2, updated[0]["bytes"])
    assert not state["done"]
    end, missing = scan(json.loads(json.dumps(state)), 2, 1 << 30)
    assert end["done"] and missing == {str(count): _external(count - 1)[1].ref}


def _complete_sweep(home, policy):
    proofs = StorageLaneProofs("migration")
    proof = proofs.begin(home, policy)
    if proof is None:
        return 0
    sweep = LegacySweep(home)
    total = 0
    for _ in range(200):
        result = blobs.compact_legacy_tool_result_blobs_slice(
            home, max_entries=128, max_ms=5_000, idle_sweep=sweep)
        assert not result.get("error") and not result["skipped"]
        total += result["scanned"]
        if result["complete"]:
            sweep.seal(proof)
            proofs.finish(proof, policy)
            return total
    pytest.fail("合包没有按游标收到末页")


@pytest.mark.parametrize("count", [1_000, 10_000])
def test_completed_copies_do_not_restart_a_scan(home, count, monkeypatch):
    segment = _seed(home, count, legacy=True)
    source = blobs._locked_source
    opened = 0

    def observe(root, digest):
        nonlocal opened
        opened += 1
        return source(root, digest)

    monkeypatch.setattr(blobs, "_locked_source", observe)
    with blobs.legacy_lock(home, _external(0)[1].digest[:2]):
        pass
    policy = (7, True)
    assert _complete_sweep(home, policy) == opened == count
    opened = 0
    scanned = _complete_sweep(home, policy)
    print(home.name, count, "重新打开旧件", opened)
    assert opened == scanned == 0
    assert StorageLaneProofs("migration").begin(home, (0, True)) is not None
    # 段被改动会让证明失效，不能把它当作对永久可靠性的保证。
    segment.touch()
    assert StorageLaneProofs("migration").begin(home, policy) is not None
    assert _complete_sweep(home, policy) == count
    _, extra = _external(count)
    path = home.joinpath(*blobs.legacy_parts(extra.digest))
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.write_bytes(extra.data)
    assert _complete_sweep(home, policy) == count + 1
    assert blobs.read_packed(home, extra.digest) == path.read_bytes()


@pytest.mark.parametrize("count", [1_000, 10_000])
def test_retirement_proves_all_terminal_pages_then_notices_replacement(home, count, monkeypatch):
    folder = _links(home, count)
    clock = SimpleNamespace(time=lambda: time.time() + 10, time_ns=lambda: time.time_ns() + 10**10,
                            monotonic=time.monotonic)
    for module in (wake, cache_freshness):
        monkeypatch.setattr(module, "time", clock)

    original = wake._RetirementRead.json_object
    reads = 0

    def observe(self, parent, parts, *, witness=False):
        nonlocal reads
        reads += parent == folder
        return original(self, parent, parts, witness=witness)

    monkeypatch.setattr(wake._RetirementRead, "json_object", observe)

    def check():
        return wake.owner_retirement_readiness(home, current_store=folder.parent)

    def finish():
        for _ in range(count // wake.STORAGE_LANE_SLICE_ENTRIES + 2):
            if check() is states.SETTLED:
                return
        pytest.fail("终态链接没有核对到末页")

    states = wake.OwnerRetirementState
    assert check() is states.UNKNOWN
    assert not wake._closed_links(home, folder, folder.lstat()).complete
    finish()
    assert reads == count
    reads = 0
    finish()
    print(home.name, count, "退役再查读链接", reads)
    assert reads == 0
    name = "srun_00000"
    pending = folder / "replacement"
    pending.write_text(json.dumps({"task_id": name, "status": "active"}))
    pending.replace(folder / f"{name}.json")
    assert not wake._closed_links(home, folder, folder.lstat()).complete
    for _ in range(count // wake.STORAGE_LANE_SLICE_ENTRIES + 1):
        assert check() is not states.SETTLED
    assert reads >= count and not wake._closed_links(home, folder, folder.lstat()).complete
