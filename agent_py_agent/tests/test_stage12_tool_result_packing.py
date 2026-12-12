"""两种 owner 布局下的段写入、可逆迁移、故障边界及并发引用回收。"""

import hashlib
import json
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.runtime_db import runtime_archive as archive
from agent_py_agent.agent.runtime_db import tool_result_blobs as blobs

DAY = 86400
COUNT = 512


@pytest.fixture(params=["owners/local/main", "owners/providers/feishu/users/packing-test"])
def home(tmp_path, request):
    root = tmp_path / request.param
    root.mkdir(parents=True)
    return root


def body(i):
    result = {"output": f"{i}-" + "段正文" * 1600, "result_envelope": {"i": i}}
    receipt, blob = blobs.externalize_tool_result(result)
    assert blob
    return result, receipt, blob


def legacy_path(home, blob):
    return home.joinpath(*blobs.legacy_parts(blob.digest))


def legacy_batch(shard=0xab):
    # 刻意让一个分片跨过 4 KiB dirent 页，以捕获边遍历边删除导致的漏项。
    items = [body(i) for i in range(COUNT - 100)]
    prefix = b'{"output":"' + b'x' * 6000 + b'","result_envelope":{"i":'
    common = hashlib.sha256(prefix)
    index = 0
    while len(items) < COUNT:
        digest = common.copy()
        suffix = str(index).encode() + b"}}"
        digest.update(suffix)
        if digest.digest()[0] == shard:
            result = json.loads(prefix + suffix)
            receipt, blob = blobs.externalize_tool_result(result)
            assert blob.digest == digest.hexdigest()
            items.append((result, receipt, blob))
        index += 1
    return items


def cycle(home, now, grace, **options):
    totals = dict(packed=0, unlinked=0, skipped=0)
    for _ in range(4000):
        facts = blobs.compact_legacy_tool_result_blobs_slice(
            home, max_entries=31, unlink_grace_seconds=grace, now=now, **options)
        assert facts["scanned"] <= 31
        for key in totals:
            totals[key] += facts[key]
        if facts["complete"]:
            return totals
    pytest.fail("迁移游标未完成一轮")


@pytest.mark.parametrize("blocked_open", [1, 2])
def test_legacy_pack_defers_on_either_index_admission(home, monkeypatch, blocked_open):
    prior, legacy = (body(i)[2] for i in (190, 191))
    blobs.write_tool_result_blob(home, prior)
    source = legacy_path(home, legacy)
    source.parent.mkdir(parents=True)
    source.write_bytes(legacy.data)
    index = home.joinpath(*blobs.SEGMENTS, "index.sqlite3")
    wait_limits = []
    reserve = sqlite_pool.reserve_sqlite_connection_waiting

    def reserve_with_contention(path, *, wait_seconds=None):
        assert path == index
        wait_limits.append(wait_seconds)
        if len(wait_limits) != blocked_open:
            return reserve(path, wait_seconds=wait_seconds)
        ticket = sqlite_pool.reserve_sqlite_connection(path)
        try:
            return reserve(path, wait_seconds=wait_seconds)
        finally:
            ticket.release()

    with monkeypatch.context() as patch:
        patch.setattr(sqlite_pool, "_APPLIED_LIMITS", sqlite_pool._AppliedSqliteLimits())
        patch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_DB_COUNT", 1)
        patch.setattr(sqlite_pool, "reserve_sqlite_connection_waiting", reserve_with_contention)
        facts = blobs.compact_legacy_tool_result_blobs_slice(home, max_ms=250)
    assert len(wait_limits) == blocked_open and 0 <= wait_limits[-1] <= 0.25
    if blocked_open == 2:
        assert wait_limits[1] <= wait_limits[0]
    assert facts == dict(scanned=0, packed=0, unlinked=0, skipped=0, complete=False, deferred_reason="busy")
    with closing(sqlite3.connect(index)) as db:
        row = db.execute("SELECT shard,cursor FROM migration").fetchone()
        assert row == (None if blocked_open == 1 else (0, "{}"))
    assert source.read_bytes() == legacy.data
    assert blobs.read_packed(home, prior.digest) == prior.data
    assert cycle(home, time.time(), 0, allow_unlink=False)["packed"] == 1
    assert source.read_bytes() == blobs.read_packed(home, legacy.digest) == legacy.data


@pytest.mark.parametrize("expired_during_admission", [False, True])
def test_legacy_pack_rechecks_remaining_index_timeout(home, monkeypatch, expired_during_admission):
    blobs.write_tool_result_blob(home, body(192)[2])
    now = 100.0
    deadline = now + 0.075
    reserve = sqlite_pool.reserve_sqlite_connection_waiting
    connect = sqlite3.connect
    tickets = []
    opens = []

    def reserve_then_advance(path, *, wait_seconds=None):
        nonlocal now
        assert wait_seconds == pytest.approx(0.075)
        ticket = reserve(path, wait_seconds=wait_seconds)
        tickets.append(ticket)
        now = deadline if expired_during_admission else deadline - 0.008
        return ticket

    def track_connect(*args, **kwargs):
        opens.append(args[0])
        return connect(*args, **kwargs)

    monkeypatch.setattr(blobs, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(sqlite_pool, "reserve_sqlite_connection_waiting", reserve_then_advance)
    monkeypatch.setattr(sqlite3, "connect", track_connect)
    if expired_during_admission:
        with pytest.raises(TimeoutError, match="切片额度已用完"), blobs._index(home, write=True, deadline=deadline):
            pytest.fail("索引在切片期限后仍开放")
    else:
        with blobs._index(home, write=True, deadline=deadline) as db:
            assert 0 < db.execute("PRAGMA busy_timeout").fetchone()[0] <= 8
    ticket, = tickets
    assert ticket.state == "released"
    assert len(opens) == int(not expired_during_admission)


def test_legacy_pack_reports_native_sqlite_busy(home):
    blob = body(193)[2]
    blobs.write_tool_result_blob(home, blob)
    index = home.joinpath(*blobs.SEGMENTS, "index.sqlite3")
    with closing(sqlite3.connect(index)) as writer:
        with writer:
            writer.execute("BEGIN EXCLUSIVE")
            facts = blobs.compact_legacy_tool_result_blobs_slice(home, max_ms=250)
    assert facts == dict(scanned=0, packed=0, unlinked=0, skipped=0, complete=False, deferred_reason="busy")
    assert blobs.read_packed(home, blob.digest) == blob.data


@pytest.mark.parametrize("held_when_packed", [False, True])
def test_legacy_pack_can_copy_while_hold_preserves_the_original(home, held_when_packed):
    blob = body(197)[2]
    path = legacy_path(home, blob)
    path.parent.mkdir(parents=True)
    path.write_bytes(blob.data)
    packed_at = time.time() - 8 * DAY
    requests = []
    held = held_when_packed

    @contextmanager
    def guard(sealed_at):
        requests.append(sealed_at)
        yield not held

    first = cycle(home, packed_at, 0 if held_when_packed else 7 * DAY,
                  allow_unlink=not held_when_packed, unlink_guard=guard)
    assert first["packed"] == 1 and first["unlinked"] == 0
    assert requests == []
    held = True
    assert cycle(home, packed_at + 8 * DAY, 7 * DAY, unlink_guard=guard)["unlinked"] == 0
    assert requests == [packed_at]
    assert path.read_bytes() == blobs.read_packed(home, blob.digest) == blob.data
    held = False
    assert cycle(home, packed_at + 8 * DAY, 7 * DAY, unlink_guard=guard)["unlinked"] == 1
    assert not path.exists()


def test_legacy_due_cursor_advances_past_hold_during_discovery(home):
    def write(blob):
        path = legacy_path(home, blob)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(blob.data)
        return path

    now = time.time()
    oldest = now - 9 * DAY
    batch = legacy_batch(shard=0)
    held = write(batch[0][2])
    assert cycle(home, oldest, 7 * DAY)["packed"] == 1
    # 让目录续点落在到期页的中间，后面还有其他分片的到期项。
    later = [write(blob) for _, _, blob in batch[-100:] + batch[1:9]]
    assert cycle(home, oldest + DAY, 7 * DAY)["packed"] == len(later)
    fresh = [write(blob) for _, _, blob in batch[9:-100]]
    fresh.extend(write(body(i)[2]) for i in range(COUNT, 2 * COUNT))
    requests = []

    @contextmanager
    def guard(sealed_at):
        requests.append(sealed_at)
        yield sealed_at != oldest

    index = home.joinpath(*blobs.SEGMENTS, "index.sqlite3")
    # 每片最多处理 8 个到期项，必须跨页越过保全项，且不能等到分片 256 才删除。
    for page in range(32):
        facts = blobs.compact_legacy_tool_result_blobs_slice(
            home, now=now, max_entries=16, max_ms=5000, unlink_guard=guard)
        assert not facts["complete"] and facts["scanned"] <= 16
        if page == 0:
            with closing(sqlite3.connect(index)) as db:
                shard, saved = db.execute("SELECT shard,cursor FROM migration").fetchone()
            # 旧版直接把整个 JSON 交给目录分页，混合续点仍应从原偏移读完分片。
            names, _, done = blobs.directory_page(
                home, (*blobs.ROOT, "00"), json.loads(saved), COUNT, require_dir_fd=False)
            assert shard == 0 and done
            assert len(names) == len(list((index.parent.parent / "00").glob("*.json"))) - 8
        if all(not path.exists() for path in later):
            break
    with closing(sqlite3.connect(index)) as db:
        assert db.execute("SELECT shard FROM migration").fetchone()[0] < 256
    assert requests == [oldest] + [oldest + DAY] * len(later)
    assert all(not path.exists() for path in later)
    assert cycle(home, now, 7 * DAY, unlink_guard=guard)["unlinked"] == 0
    assert requests.count(oldest) == 1 and held.exists()
    assert cycle(home, now, 7 * DAY)["unlinked"] == 1
    assert not held.exists() and all(path.exists() for path in fresh)


def test_legacy_pack_uses_later_discovery_time_for_inflight_grace_change(home, monkeypatch):
    blob = body(198)[2]
    blobs.write_tool_result_blob(home, blob)
    path = legacy_path(home, blob)
    path.parent.mkdir(parents=True)
    path.write_bytes(blob.data)
    discovered_at = time.time() + 40 * DAY
    assert cycle(home, discovered_at, 7 * DAY)["unlinked"] == 0
    checked, published = Event(), Event()
    now = discovered_at + 8 * DAY
    live_grace = 7 * DAY
    guard_active = False
    unlinks = []
    original_unlink = blobs._unlink_checked

    @contextmanager
    def guard(sealed_at):
        nonlocal guard_active
        assert sealed_at == discovered_at
        checked.set()
        assert published.wait(5)
        guard_active = True
        try:
            yield now - sealed_at >= live_grace
        finally:
            guard_active = False

    def observe_unlink(*args):
        assert guard_active
        unlinks.append(args)
        return original_unlink(*args)

    monkeypatch.setattr(blobs, "_unlink_checked", observe_unlink)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(cycle, home, now, 7 * DAY, unlink_guard=guard)
        try:
            assert checked.wait(5)
            live_grace = 30 * DAY
        finally:
            published.set()
        assert pending.result(timeout=5)["unlinked"] == 0
    assert path.read_bytes() == blobs.read_packed(home, blob.digest) == blob.data
    assert unlinks == []
    now = discovered_at + 30 * DAY
    assert cycle(home, now, 30 * DAY, unlink_guard=guard)["unlinked"] == 1
    assert len(unlinks) == 1 and not path.exists()


@pytest.mark.parametrize("grace", [7 * DAY, 0])
def test_new_legacy_grace_and_reversible_unpack(home, grace):
    instant = time.time()
    old = legacy_batch()
    new = [body(i + COUNT) for i in range(COUNT)]
    root = blobs.tool_result_blob_root(home)
    with ThreadPoolExecutor(max_workers=4) as writers:
        list(writers.map(lambda item: blobs.write_tool_result_blob(home, item[2]), new))
    files = [p for p in root.rglob("*") if p.is_file()]
    assert len(files) <= 5 and len(new) / len(files) > 100
    assert {p.parent for p in files} == {root / "segments"}
    for _, _, blob in old:
        path = legacy_path(home, blob)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        path.write_bytes(blob.data)
    bad, busy = body(-1)[2], body(-2)[2]
    for blob, data in ((bad, b"damaged"), (busy, busy.data)):
        path = legacy_path(home, blob)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        path.write_bytes(data)
    with legacy_path(home, busy).open("rb") as active:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(active.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            blobs.fcntl.flock(active, blobs.fcntl.LOCK_EX)
        first = cycle(home, instant - 8 * DAY, 7 * DAY)
        assert first["packed"] == COUNT and first["unlinked"] == 0
        assert all(blobs.read_packed(home, blob.digest) == blob.data for _, _, blob in old)
        assert all(legacy_path(home, blob).read_bytes() == blob.data for _, _, blob in old)
        assert cycle(home, instant - DAY - 1, 7 * DAY)["unlinked"] == 0
        if grace:
            assert cycle(home, instant - DAY, 7 * DAY)["unlinked"] == COUNT
        else:
            assert cycle(home, instant - DAY - 1, 0)["unlinked"] == COUNT
        assert all(not legacy_path(home, blob).exists() for _, _, blob in old)
        assert legacy_path(home, bad).read_bytes() == b"damaged"
        assert legacy_path(home, busy).read_bytes() == busy.data
        assert all(blobs.rehydrate_tool_result(receipt, home) == result for result, receipt, _ in old + new)

    # 仅凭自描述段、无索引，在指定时间窗内独立展开，再展开全部并核验幂等。
    (root / "segments" / "index.sqlite3").unlink()
    assert blobs.unpack_segments_to_legacy(home, since_ts=instant)["restored"] == COUNT
    assert not any(legacy_path(home, blob).exists() for _, _, blob in old)
    assert blobs.unpack_segments_to_legacy(home)["restored"] == COUNT
    again = blobs.unpack_segments_to_legacy(home)
    assert again == dict(existing=2 * COUNT, restored=0, skipped=0, conflicts=0)
    assert all(legacy_path(home, blob).read_bytes() == blob.data for _, _, blob in new + old)


def test_rotation_dedup_fallback_and_damaged_segment(home):
    result, receipt, good = body(1)
    other = body(2)[2]
    for blob in (good, other, good):
        blobs.write_tool_result_blob(home, blob, period="week", max_bytes=len(blob.data) * 2)
    directory = blobs.tool_result_blob_root(home) / "segments"
    assert len(list(directory.glob("week-*.pack"))) == 2
    with closing(sqlite3.connect(directory / "index.sqlite3")) as db:
        assert db.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        assert db.execute("SELECT COUNT(*) FROM blobs").fetchone()[0] == 2
        name, offset = db.execute("SELECT segment,offset FROM blobs WHERE sha256=?", (good.digest,)).fetchone()
    path = legacy_path(home, good)
    path.parent.mkdir()
    path.write_bytes(good.data)
    with (directory / name).open("r+b") as stream:
        stream.seek(offset)
        stream.write(b"!")
    assert blobs.rehydrate_tool_result(receipt, home) == result
    assert archive._blob_record_with_status(home, good.ref)[0]["text"].encode() == good.data
    path.unlink()
    with pytest.raises(archive._BodyUnavailable):
        archive._blob_record_with_status(home, good.ref)[0]
    assert blobs.unpack_segments_to_legacy(home)["skipped"] == 1
    assert not path.exists()
    assert legacy_path(home, other).read_bytes() == other.data


def test_sweep_stops_at_live_refs_and_concurrent_reuse(home):
    one, two, three = (body(i)[2] for i in range(3))
    for blob in (one, two, three):
        blobs.write_tool_result_blob(home, blob)
    directory = blobs.tool_result_blob_root(home) / "segments"
    then = time.time() + 2 * DAY
    with closing(sqlite3.connect(home / "runtime.db")) as runtime:
        runtime.executescript("""
            CREATE TABLE tool_operation_result_blobs(operation_id TEXT PRIMARY KEY,blob_ref TEXT,bytes INTEGER);
            CREATE TABLE tool_operation_result_blob_orphans(blob_ref TEXT PRIMARY KEY,orphaned_at REAL);
        """)
        runtime.execute("INSERT INTO tool_operation_result_blobs VALUES('live',?,?)", (two.ref, len(two.data)))
        runtime.commit()

        def sweep(at, size=1):
            return blobs.sweep_tool_result_blobs(runtime, home, cursor=0, now=at, max_files=size)

        for _ in range(6):
            sweep(then)
        assert all(blobs.read_packed(home, blob.digest) == blob.data for blob in (one, two, three))
        with runtime:
            runtime.execute("DELETE FROM tool_operation_result_blobs")
        after = then + 2 * DAY
        sweep(after)
        blobs.write_tool_result_blob(home, one)
        with runtime:
            runtime.execute("INSERT INTO tool_operation_result_blobs VALUES('reuse',?,?)", (one.ref, len(one.data)))
        for _ in range(6):
            sweep(after)
        assert blobs.read_packed(home, one.digest) == one.data
        runtime.execute("DELETE FROM tool_operation_result_blobs")
        runtime.commit()
        released = sum(sweep(after + 2 * DAY)[4] for _ in range(6))
        assert released >= sum(len(blob.data) for blob in (one, two, three))
        assert not list(directory.glob("*.pack"))
        assert not (directory.parent / ".locks").exists()


def test_unpublished_tail_and_unsafe_entries_survive(home):
    _, _, first = body(11)
    _, _, second = body(12)
    blobs.write_tool_result_blob(home, first)
    root = blobs.tool_result_blob_root(home)
    (initial,) = (root / "segments").glob("*.pack")
    with initial.open("ab") as stream:
        stream.write(b'{"partial"')
    blobs.write_tool_result_blob(home, second)
    assert len(list((root / "segments").glob("*.pack"))) == 2
    path = legacy_path(home, first)
    path.parent.mkdir()
    target = home / "outside"
    target.write_bytes(first.data)
    path.symlink_to(target)
    hard = legacy_path(home, second)
    hard.parent.mkdir(exist_ok=True)
    os.link(target, hard)
    assert cycle(home, time.time(), 0)["skipped"] >= 2
    assert path.is_symlink() and hard.stat().st_nlink == 2
    assert blobs.unpack_segments_to_legacy(home)["skipped"] == 3
    assert hashlib.sha256(target.read_bytes()).hexdigest() == first.digest


def test_existing_segment_starts_legacy_grace_at_discovery_and_survives_sweep(home):
    _, _, blob = body(19)
    blobs.write_tool_result_blob(home, blob)
    path = legacy_path(home, blob)
    path.parent.mkdir()
    path.write_bytes(blob.data)
    old = time.time() - 20 * DAY
    os.utime(path, (old, old))
    start = time.time() + 10 * DAY
    with closing(sqlite3.connect(home / "runtime.db")) as runtime:
        runtime.executescript("""
            CREATE TABLE tool_operation_result_blobs(operation_id TEXT PRIMARY KEY,blob_ref TEXT,bytes INTEGER);
            CREATE TABLE tool_operation_result_blob_orphans(blob_ref TEXT PRIMARY KEY,orphaned_at REAL);
        """)
        runtime.execute("INSERT INTO tool_operation_result_blob_orphans VALUES(?,?)", (blob.ref, old))
        runtime.commit()
        shard = int(blob.digest[:2], 16)
        blobs.sweep_tool_result_blobs(runtime, home, cursor=shard, max_files=16, now=start)
        assert path.read_bytes() == blob.data
        assert cycle(home, start, 7 * DAY)["unlinked"] == 0
        for _ in range(3):
            blobs.sweep_tool_result_blobs(runtime, home, cursor=int(blob.digest[:2], 16), max_files=16,
                                         now=start + 6 * DAY)
        assert path.read_bytes() == blob.data and blobs.read_packed(home, blob.digest) == blob.data
        blobs.sweep_tool_result_blobs(runtime, home, cursor=shard, max_files=16, now=start + 7 * DAY)
    assert not path.exists() and blobs.read_packed(home, blob.digest) == blob.data


@pytest.mark.parametrize(("delete_day", "live_grace"), [(30, 30 * DAY), (8, 0)])
def test_sweep_uses_live_legacy_grace(home, delete_day, live_grace):
    queued, scanned = body(69)[2], body(70)[2]
    assert queued.digest[:2] != scanned.digest[:2]
    start = time.time()
    old = start - 2 * DAY
    for blob in (queued, scanned):
        path = legacy_path(home, blob)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(blob.data)
        os.utime(path, (old, old))
    assert cycle(home, start, 7 * DAY)["packed"] == 2
    with closing(sqlite3.connect(home / "runtime.db")) as runtime:
        runtime.executescript("""
            CREATE TABLE tool_operation_result_blobs(operation_id TEXT PRIMARY KEY,blob_ref TEXT,bytes INTEGER);
            CREATE TABLE tool_operation_result_blob_orphans(blob_ref TEXT PRIMARY KEY,orphaned_at REAL);
        """)

        def sweep(at, grace, unlink_guard=None):
            with runtime:
                runtime.execute("INSERT OR REPLACE INTO tool_operation_result_blob_orphans VALUES(?,?)",
                                (queued.ref, old))
            return blobs.sweep_tool_result_blobs(runtime, home, cursor=int(scanned.digest[:2], 16),
                                                 max_files=8, now=at, unlink_grace_seconds=grace,
                                                 unlink_guard=unlink_guard)

        # 合包切片仍记着 7 天。孤儿队列与目录扫描在同一拍都必须使用调用方的实时值。
        for invalid in (-1, float("nan"), float("inf")):
            with pytest.raises(ValueError, match="有限非负"):
                sweep(start + 8 * DAY, invalid)
        assert sweep(start + 8 * DAY, 30 * DAY)[3] == 0
        assert all(legacy_path(home, blob).read_bytes() == blob.data for blob in (queued, scanned))
        guard_calls = []

        @contextmanager
        def deny_unlink(sealed_at):
            guard_calls.append(sealed_at)
            yield False

        # Both paths must recheck after selecting an already eligible original.
        assert sweep(start + 8 * DAY, 7 * DAY, deny_unlink)[3] == 0
        assert guard_calls == [start, start]
        assert all(legacy_path(home, blob).read_bytes() == blob.data for blob in (queued, scanned))
        if delete_day == 30:
            assert sweep(start + delete_day * DAY - 1, live_grace)[3] == 0
        assert sweep(start + delete_day * DAY, live_grace)[3] == 2
    assert all(not legacy_path(home, blob).exists() for blob in (queued, scanned))
    assert all(blobs.read_packed(home, blob.digest) == blob.data for blob in (queued, scanned))
