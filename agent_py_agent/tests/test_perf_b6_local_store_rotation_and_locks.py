"""B6 回归测试：同日 64 MiB 事件流轮转与派生记录读写锁并发序列化。"""
from __future__ import annotations

import gc
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.local_storage import events as events_module
from agent_py_agent.agent.local_storage import records as records_module
from agent_py_agent.agent.local_storage.events import (
    EVENT_JSONL_SAME_DAY_ROTATE_BYTES,
    event_segment_manifest_path,
    event_segments_dir,
    iter_event_jsonl_paths,
)
from agent_py_agent.agent.user_space.storage_lanes import STORAGE_LANE_SLICE_BYTES


@pytest.fixture
def fixed_event_clock(monkeypatch):
    now = datetime(2026, 11, 7, 12, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(events_module, "time", SimpleNamespace(time=lambda: now))
    with events_module._EVENT_FIRST_DAY_CACHE_LOCK:
        events_module._event_first_day_cache = {}
    yield
    with events_module._EVENT_FIRST_DAY_CACHE_LOCK:
        events_module._event_first_day_cache = {}


def _event_line(event_id: str, created_at: str, payload_size: int = 0) -> bytes:
    record = {"event_id": event_id, "created_at": created_at, "payload": "x" * payload_size}
    return (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")


def _seed_same_day_file(path: Path, *, target_bytes: int, day: str, prefix: str) -> tuple[bytes, str, str]:
    first_id = f"{prefix}-first"
    last_id = f"{prefix}-last"
    first = _event_line(first_id, f"{day}T01:00:00Z")
    last = _event_line(last_id, f"{day}T02:00:00Z")
    filler_base = _event_line(f"{prefix}-mid", f"{day}T01:30:00Z")
    needed = max(0, target_bytes - len(first) - len(last) - len(filler_base))
    middle = _event_line(f"{prefix}-mid", f"{day}T01:30:00Z", payload_size=needed)
    content = first + middle + last
    assert len(content) >= target_bytes
    path.write_bytes(content)
    path.chmod(0o600)
    return content, first_id, last_id


def test_same_day_8mib_stays_active_and_64mib_threshold_rotates_with_manifest(tmp_path, monkeypatch, fixed_event_clock):
    assert EVENT_JSONL_SAME_DAY_ROTATE_BYTES == STORAGE_LANE_SLICE_BYTES * 8 == 64 * 1024 * 1024

    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    # 8 MiB 同日活跃文件保持不轮转，并复用首行日期缓存。
    small_same_day, _, _ = _seed_same_day_file(
        store.events_path,
        target_bytes=STORAGE_LANE_SLICE_BYTES,
        day="2026-11-07",
        prefix="s8m",
    )
    assert len(small_same_day) < EVENT_JSONL_SAME_DAY_ROTATE_BYTES
    e0 = store.record_event("stay_active")
    assert not event_segments_dir(store.events_path).exists()
    assert store.events_path.read_bytes().startswith(small_same_day)
    info = store.events_path.stat()
    with events_module._EVENT_FIRST_DAY_CACHE_LOCK:
        assert events_module._event_first_day_cache == {(info.st_dev, info.st_ino): "2026-11-07"}

    # 用较小的同日阈值验证 >= EVENT_JSONL_SAME_DAY_ROTATE_BYTES 时连续两次同日轮转。
    same_day_threshold = STORAGE_LANE_SLICE_BYTES + 4096
    monkeypatch.setattr(events_module, "EVENT_JSONL_SAME_DAY_ROTATE_BYTES", same_day_threshold)

    seg1_bytes, seg1_first, seg1_last = _seed_same_day_file(
        store.events_path,
        target_bytes=same_day_threshold,
        day="2026-11-07",
        prefix="rot1",
    )
    e1 = store.record_event("same_day_rotate_1")

    seg_dir = event_segments_dir(store.events_path)
    seg1 = seg_dir / "2026-11-07.jsonl"
    assert seg1.read_bytes() == seg1_bytes
    m1 = json.loads(event_segment_manifest_path(seg1).read_text(encoding="utf-8"))
    assert m1["db_identity"] == store._events_db_identity
    assert m1["segment"] == "2026-11-07.jsonl"
    assert (m1["first_event_id"], m1["last_event_id"]) == (seg1_first, seg1_last)
    assert (m1["first_day"], m1["last_day"]) == ("2026-11-07", "2026-11-07")
    assert m1["bytes"] == seg1.stat().st_size
    assert m1["mtime_ns"] == seg1.stat().st_mtime_ns
    with events_module._EVENT_FIRST_DAY_CACHE_LOCK:
        assert (info.st_dev, info.st_ino) not in events_module._event_first_day_cache

    # 第二次在同日再次超过同日上限时，切分到 2026-11-07.1.jsonl。
    seg2_bytes, seg2_first, seg2_last = _seed_same_day_file(
        store.events_path,
        target_bytes=same_day_threshold,
        day="2026-11-07",
        prefix="rot2",
    )
    e2 = store.record_event("same_day_rotate_2")

    seg2 = seg_dir / "2026-11-07.1.jsonl"
    assert seg1.read_bytes() == seg1_bytes
    assert seg2.read_bytes() == seg2_bytes
    m2 = json.loads(event_segment_manifest_path(seg2).read_text(encoding="utf-8"))
    assert m2["segment"] == "2026-11-07.1.jsonl"
    assert (m2["first_event_id"], m2["last_event_id"]) == (seg2_first, seg2_last)
    assert (m2["first_day"], m2["last_day"]) == ("2026-11-07", "2026-11-07")

    active_records = [json.loads(line) for line in store.events_path.read_bytes().splitlines()]
    assert [row["event_id"] for row in active_records] == [e2.event_id]

    with store._connection() as conn:
        sql_ids = [row[0] for row in conn.execute("SELECT event_id FROM events ORDER BY seq").fetchall()]
    assert sql_ids == [e0.event_id, e1.event_id, e2.event_id]

    assert iter_event_jsonl_paths(store.events_path) == [seg2, seg1, store.events_path]


def test_distinct_record_upserts_run_concurrently_under_shared_lock(tmp_path, monkeypatch):
    from agent_py_agent.agent.local_storage import PREVIEW_CHARS

    db_path = tmp_path / "local.db"
    store_a = LocalStore(db_path, enable_fts=False)
    store_b = LocalStore(db_path, enable_fts=False)
    body_a = "body-a-" + ("A" * (PREVIEW_CHARS + 128))
    body_b = "body-b-" + ("B" * (PREVIEW_CHARS + 128))

    entered_a = threading.Event()
    release_a = threading.Event()
    finished_b = threading.Event()
    errors: list[BaseException] = []

    orig_write_a = store_a._write_digest_body_if_absent

    def paused_write_a(path: Path, body: str) -> None:
        entered_a.set()
        assert release_a.wait(5), "timed out waiting to release first writer"
        orig_write_a(path, body)

    monkeypatch.setattr(store_a, "_write_digest_body_if_absent", paused_write_a)

    def run_a() -> None:
        try:
            store_a.upsert_record(
                source_type="note",
                source_id="a",
                title="A",
                content=body_a,
                record_id="rec-a",
            )
        except BaseException as exc:
            errors.append(exc)

    def run_b() -> None:
        try:
            store_b.upsert_record(
                source_type="note",
                source_id="b",
                title="B",
                content=body_b,
                record_id="rec-b",
            )
        except BaseException as exc:
            errors.append(exc)
        finally:
            finished_b.set()

    thread_a = threading.Thread(target=run_a)
    thread_b = threading.Thread(target=run_b)
    thread_a.start()
    try:
        assert entered_a.wait(5), "store_a did not pause inside _write_digest_body_if_absent"
        thread_b.start()
        # 共享锁下不同 record_id 的 upsert 必须无需等待 store_a 即可完成。
        assert finished_b.wait(5), "distinct record_id upsert blocked on another upsert"
        assert LocalStore(db_path, enable_fts=False).get_record("rec-b").content == body_b
    finally:
        release_a.set()
        thread_a.join(5)
        thread_b.join(5)

    assert not errors, errors
    reader = LocalStore(db_path, enable_fts=False)
    assert reader.get_record("rec-a").content == body_a
    assert reader.get_record("rec-b").content == body_b


def test_delete_exclusive_blocks_upsert_and_writer_preference_blocks_new_readers(tmp_path, monkeypatch):
    from agent_py_agent.agent.local_storage import PREVIEW_CHARS

    db_path = tmp_path / "local.db"
    deleter = LocalStore(db_path, enable_fts=False)
    upserter = LocalStore(db_path, enable_fts=False)
    secret_body = "secret-" + ("S" * (PREVIEW_CHARS + 128))
    fresh_body = "fresh-body-" + ("F" * (PREVIEW_CHARS + 128))
    deleter.upsert_record(source_type="note", source_id="target", title="t", content=secret_body, record_id="rec-target")

    before_unlink = threading.Event()
    allow_unlink = threading.Event()
    unlink_done = threading.Event()
    upsert_body_started = threading.Event()
    upsert_finished = threading.Event()
    errors: list[BaseException] = []

    orig_unlink = deleter._unlink_body
    orig_write = upserter._write_digest_body_if_absent

    def paused_unlink(path: Path) -> None:
        before_unlink.set()
        assert allow_unlink.wait(5), "timed out waiting for delete unlink release"
        orig_unlink(path)
        unlink_done.set()

    def observed_write(path: Path, body: str) -> None:
        assert unlink_done.is_set(), "upsert wrote body before exclusive delete finished unlink"
        upsert_body_started.set()
        orig_write(path, body)

    monkeypatch.setattr(deleter, "_unlink_body", paused_unlink)
    monkeypatch.setattr(upserter, "_write_digest_body_if_absent", observed_write)

    def run_delete() -> None:
        try:
            assert deleter.delete_record("rec-target") is True
        except BaseException as exc:
            errors.append(exc)

    def run_upsert() -> None:
        try:
            upserter.upsert_record(
                source_type="note",
                source_id="target",
                title="recreated",
                content=fresh_body,
                record_id="rec-target",
            )
        except BaseException as exc:
            errors.append(exc)
        finally:
            upsert_finished.set()

    t_del = threading.Thread(target=run_delete)
    t_ups = threading.Thread(target=run_upsert)
    t_del.start()
    try:
        assert before_unlink.wait(5)
        t_ups.start()
        assert not upsert_body_started.wait(0.15)
        allow_unlink.set()
        assert upsert_finished.wait(5)
    finally:
        allow_unlink.set()
        t_del.join(5)
        t_ups.join(5)

    assert not errors, errors
    assert upsert_body_started.is_set()
    assert LocalStore(db_path, enable_fts=False).get_record("rec-target").content == fresh_body


def test_same_record_id_concurrent_upserts_keep_hash_and_body_consistent(tmp_path, monkeypatch):
    from agent_py_agent.agent.local_storage import PREVIEW_CHARS

    db_path = tmp_path / "local.db"
    store_1 = LocalStore(db_path, enable_fts=False)
    store_2 = LocalStore(db_path, enable_fts=False)

    body_1 = "first-payload-" + ("A" * (PREVIEW_CHARS + 1000))
    body_2 = "second-payload-" + ("B" * (PREVIEW_CHARS + 1000))

    first_writing = threading.Event()
    second_entered = threading.Event()
    allow_first = threading.Event()
    errors: list[BaseException] = []

    orig_write_1 = store_1._write_digest_body_if_absent
    orig_lock = records_module._derived_mutation_lock

    def paused_write_1(path: Path, body: str) -> None:
        first_writing.set()
        assert allow_first.wait(5)
        orig_write_1(path, body)

    def observed_lock(store, *, blocking: bool = True, create_file: bool = True):
        if store is store_2:
            second_entered.set()
        return orig_lock(store, blocking=blocking, create_file=create_file)

    monkeypatch.setattr(store_1, "_write_digest_body_if_absent", paused_write_1)
    monkeypatch.setattr(records_module, "_derived_mutation_lock", observed_lock)

    def run_1() -> None:
        try:
            store_1.upsert_record(
                source_type="note",
                source_id="same",
                title="one",
                content=body_1,
                record_id="rec-same",
            )
        except BaseException as exc:
            errors.append(exc)

    def run_2() -> None:
        try:
            store_2.upsert_record(
                source_type="note",
                source_id="same",
                title="two",
                content=body_2,
                record_id="rec-same",
            )
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=run_1)
    t2 = threading.Thread(target=run_2)
    t1.start()
    try:
        assert first_writing.wait(5)
        t2.start()
        assert second_entered.wait(5)
        allow_first.set()
    finally:
        allow_first.set()
        t1.join(5)
        t2.join(5)

    assert not errors, errors
    final = LocalStore(db_path, enable_fts=False).get_record("rec-same")
    assert final is not None
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute("SELECT content_hash FROM records WHERE id = ?", ("rec-same",)).fetchone()
    assert row is not None
    assert hashlib.sha256(final.content.encode("utf-8")).hexdigest() == row[0]
    assert final.content in (body_1, body_2)


def test_parallel_80_distinct_upserts_and_weak_lock_reclamation(tmp_path):
    db_path = tmp_path / "local.db"
    LocalStore(db_path, enable_fts=True)

    count = 80
    barrier = threading.Barrier(count)
    errors: list[BaseException] = []

    def worker(idx: int) -> None:
        try:
            store = LocalStore(db_path, enable_fts=True)
            barrier.wait(timeout=10)
            store.upsert_record(
                source_type="note",
                source_id=f"src-{idx}",
                title=f"title-{idx}",
                content=f"content-{idx}-" + ("Z" * 128),
                record_id=f"rec-par-{idx:03d}",
            )
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(15)

    assert not errors, errors
    reader = LocalStore(db_path, enable_fts=True)
    for idx in range(count):
        rec = reader.get_record(f"rec-par-{idx:03d}")
        assert rec is not None and rec.title == f"title-{idx}"

    gc.collect()
    with records_module._RECORD_ID_LOCKS_GUARD:
        assert len(records_module._RECORD_ID_LOCKS) == 0


@pytest.mark.skipif(os.name == "nt", reason="验证 POSIX 跨进程 flock 共享/排他协调")
def test_cross_process_flock_shared_and_exclusive_coordination(tmp_path):
    db_path = tmp_path / "local.db"
    store = LocalStore(db_path, enable_fts=False)
    store.upsert_record(source_type="note", source_id="x", title="x", content="x", record_id="rec-x")
    lock_base = db_path.with_name(db_path.name + ".derived-records")
    repo_root = str(Path(__file__).resolve().parents[2])

    # 子进程持有共享文件锁时，本进程 upsert(SH) 不阻塞，delete(EX) 必须阻塞至子进程释放。
    shared_script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from agent_py_agent.agent.common.json_io import shared_json_file_lock\n"
        "with shared_json_file_lock(Path(sys.argv[1])):\n"
        "    print('LOCKED', flush=True)\n"
        "    sys.stdin.readline()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", shared_script, str(lock_base)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=repo_root,
    )
    try:
        assert proc.stdout.readline().strip() == "LOCKED"
        res = store.upsert_record(
            source_type="note",
            source_id="concurrent",
            title="concurrent",
            content="ok-under-shared",
            record_id="rec-concurrent",
        )
        assert res.content == "ok-under-shared"

        deleted = threading.Event()
        errors: list[BaseException] = []

        def run_del() -> None:
            try:
                store.delete_record("rec-x")
            except BaseException as exc:
                errors.append(exc)
            finally:
                deleted.set()

        t = threading.Thread(target=run_del)
        t.start()
        assert not deleted.wait(0.2)
        proc.stdin.write("release\n")
        proc.stdin.flush()
        assert deleted.wait(5)
        t.join(5)
        assert not errors, errors
        assert proc.wait(5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(5)

    # 子进程持有排他文件锁时，本进程 upsert(SH) 必须阻塞至子进程释放。
    excl_script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from agent_py_agent.agent.common.json_io import locked_json_path\n"
        "with locked_json_path(Path(sys.argv[1])):\n"
        "    print('LOCKED', flush=True)\n"
        "    sys.stdin.readline()\n"
    )
    proc_ex = subprocess.Popen(
        [sys.executable, "-c", excl_script, str(lock_base)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=repo_root,
    )
    try:
        assert proc_ex.stdout.readline().strip() == "LOCKED"
        upserted = threading.Event()
        ex_errors: list[BaseException] = []

        def run_ups() -> None:
            try:
                store.upsert_record(
                    source_type="note",
                    source_id="after-ex",
                    title="after-ex",
                    content="ok-after-ex",
                    record_id="rec-after-ex",
                )
            except BaseException as exc:
                ex_errors.append(exc)
            finally:
                upserted.set()

        t2 = threading.Thread(target=run_ups)
        t2.start()
        assert not upserted.wait(0.2)
        proc_ex.stdin.write("release\n")
        proc_ex.stdin.flush()
        assert upserted.wait(5)
        t2.join(5)
        assert not ex_errors, ex_errors
        assert proc_ex.wait(5) == 0
        assert store.get_record("rec-after-ex").content == "ok-after-ex"
    finally:
        if proc_ex.poll() is None:
            proc_ex.kill()
            proc_ex.wait(5)
