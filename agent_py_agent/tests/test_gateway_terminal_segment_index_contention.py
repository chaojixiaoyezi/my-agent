"""终态封存索引写者提交与 Gateway 热路径读者并发：读者有界等完提交，活跃回合转移不读封存索引。"""
from __future__ import annotations

import logging
import os
import random
import sqlite3
import subprocess
import threading
import time
from contextlib import ExitStack, closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import capacity_profile
from agent_py_agent.agent.common.json_io import serialize_private_json_no_newline
from agent_py_agent.agent.common.subprocess_admission import (
    SubprocessAdmissionGate,
    canonical_admission_owner_key,
)
from agent_py_agent.agent.gateway_parts import (
    input_delivery_service as delivery,
)
from agent_py_agent.agent.gateway_parts import (
    kept_archive,
    owner_retention,
    recovery,
    request_execution,
)
from agent_py_agent.agent.gateway_parts import runtime_file_retention as segments
from agent_py_agent.agent.gateway_parts.io import write_gateway_request, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.owner_retention import (
    gateway_terminal_exists,
    sealed_receipt_exists,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_binding import (
    GatewayActiveTurnTransition,
    gateway_turn_transition,
)
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.io.readonly_sqlite import (
    ProjectionReadUnavailableError,
    readonly_sqlite_connection,
)
from agent_py_agent.agent.io.sqlite_pool import SQLITE_READ_CAPACITY_REASONS
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import kept_bytes, kept_paths, put_kept
from agent_py_agent.tests.test_stage12_gateway_loose_file_packing import (
    _NOW,
    _values,
)

# 与现网 26 个 TUI 并发的规模一致。
_READERS = 26
# 写者持提交锁的时长：远长于一次真实 fullfsync 提交，仍短于读者等锁上限。
_COMMIT_HOLD_SECONDS = 0.25
# 满期归档时间偏移（超过 7 天热留存窗口）。
_ARCHIVE_OFFSET_SECONDS = 8 * 86400
# 回合转移在各阶段的名字（reserve/submit 要求 open，其余同样经 scope 校验原回合）。
_PHASES = ("reserve", "submit", "acknowledge", "task_promotion", "tool_wait_input")


@pytest.fixture(params=["local/main", "providers/feishu/users/segbusy-user"])
def paths(tmp_path, request):
    root = tmp_path / "owners" / request.param / "workspace/runtime/services/gateway"
    root.mkdir(parents=True, mode=0o700)
    paths = gateway_paths_from_root(root)
    ensure_gateway_folders(paths)
    kept_archive._ROUNDS.pop(str(paths.root), None)
    return paths


def _index(paths) -> Path:
    return kept_files.db_path_for_root(paths.root, "gateway")


def _sweep_archive(paths, *, now: float) -> None:
    for _ in range(10):
        report = segments.compact_legacy_gateway_terminal_slice(
            paths, max_ms=5000, unlink_grace_seconds=0, now=now,
        )
        assert not report["errors"], report
        if report["complete"]:
            return
    raise AssertionError("归档分片未在有界轮次内完成")


def _finish(paths, key, *, new):
    submitted, response, receipt = _values(paths, key)
    name = key + ".json"
    terminal = recovery._terminal_gateway_request_payload(key, submitted, response)
    canonical = paths.terminal / name
    target = recovery.gateway_terminal_projection_folder(paths, response)
    if new:
        recovery._commit_gateway_terminal_request(paths, paths.processing / name, target, key, terminal)
    else:
        write_json_file_atomic(canonical, terminal)
        write_json_file_atomic(target / name, terminal)
    write_json_file_atomic(paths.responses / name, response)
    result = {p.relative_to(paths.root).as_posix(): kept_bytes(p) for p in (canonical, paths.responses / name)}
    recovery.mark_gateway_terminal_projection_complete(paths, key, response)
    receipt_path = delivery.gateway_input_receipt_path(paths, key)
    if new:
        with gateway_turn_transition(paths, key):
            delivery._commit_consumed_input_locked(paths, receipt)
    else:
        write_json_file_atomic(receipt_path, receipt.to_dict())
    result[f"input_receipts/{name}"] = serialize_private_json_no_newline(receipt.to_dict()).encode()
    return result


def _archive_turn(paths, key, *, now: float | None = None):
    expected = _finish(paths, key, new=True)
    kept_archive._ROUNDS.pop(str(paths.root), None)
    _sweep_archive(paths, now=max(_NOW, time.time()) + _ARCHIVE_OFFSET_SECONDS if now is None else now)
    return expected


def _hot_files(paths):
    items = []
    for folder in (paths.terminal, paths.responses, paths.root / "input_receipts"):
        items.extend(kept_paths(folder, "*.json"))
    return items


def _claims(paths, count, prefix="turn"):
    ensure_gateway_folders(paths)
    transitions = []
    for index in range(count):
        path = write_gateway_request(paths, {"id": f"{prefix}-{index:02d}", "kind": "ask", "goal": "并发插话"})
        claim = claim_request(paths, path)
        assert claim is not None
        transitions.append(GatewayActiveTurnTransition(claim.path, claim.request_id, claim.execution_attempt_id))
    return transitions


class _CommitLock:
    """模拟跨进程独占写锁临界区（WAL 模式下需 locking_mode=EXCLUSIVE 阻塞读者），直到 release。"""

    def __init__(self, index: Path):
        # 仅归还本进程连接池里占着 WAL 共享锁的空闲连接，保留已启用与归档就绪缓存，贴近真实运行态。
        pool = kept_files._IDLE_POOLS.pop(str(index), None)
        if pool is not None:
            kept_files._drain_pool(pool)
        sqlite_pool.invalidate(index)
        self.db = sqlite3.connect(index, isolation_level=None, timeout=5)
        self.db.execute("PRAGMA locking_mode=EXCLUSIVE")
        self.db.execute("BEGIN EXCLUSIVE")
        self.db.execute("INSERT OR REPLACE INTO gw_seg_policy VALUES(1, 'day', ?)", (segments._DEFAULT_BYTES,))

    def release(self):
        self.db.execute("COMMIT")
        self.db.execute("PRAGMA locking_mode=NORMAL")
        self.db.execute("SELECT 1 FROM gw_seg_policy LIMIT 1").fetchone()
        self.db.close()


class _WriteLock:
    """模拟 WAL 模式下真实打包写事务（BEGIN IMMEDIATE），持写权但不阻塞并发读者。"""

    def __init__(self, index: Path):
        self.db = sqlite3.connect(index, isolation_level=None, timeout=5)
        self.db.execute("BEGIN IMMEDIATE")
        self.db.execute("INSERT OR REPLACE INTO gw_seg_policy VALUES(1, 'day', ?)", (segments._DEFAULT_BYTES,))

    def release(self):
        self.db.execute("COMMIT")
        self.db.close()


def _run_threads(count, work):
    barrier = threading.Barrier(count)
    errors, results = [], [None] * count

    def run(slot):
        barrier.wait()
        try:
            results[slot] = work(slot)
        except BaseException as exc:  # 并发失败逐个收集后统一断言
            errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=run, args=(slot,), daemon=True) for slot in range(count)]
    for thread in threads:
        thread.start()
    return threads, errors, results


_STALLED = object()


class _IndexStalls:
    """自由并发压测只豁免一种情形：写者提交（IO 停顿）超过有界等锁窗口，读者等满窗口后上报可重试的忙或额度满。

    零等待即判忙（原缺陷）仍然失败；豁免次数与等待时长记入报告。
    """

    def __init__(self):
        self.waits: list[float] = []
        self.lock = threading.Lock()

    def read(self, operation):
        started = time.monotonic()
        try:
            return operation()
        except (BlockingIOError, ProjectionReadUnavailableError) as exc:
            waited = time.monotonic() - started
            window = getattr(segments, "_ARCHIVE_INDEX_LOCK_WAIT_SECONDS", 1.0)
            transient = "index_busy" in str(exc) or getattr(exc, "reason", "") in SQLITE_READ_CAPACITY_REASONS
            if not transient or waited < window:
                raise
            with self.lock:
                self.waits.append(round(waited, 3))
            return _STALLED


def test_hot_path_readers_wait_out_a_pack_commit(paths):
    """零等待时读者撞上提交即 gateway_terminal_segment_index_busy；有界等锁后 26 个读者全部读到真值。"""
    expected = _archive_turn(paths, "packed")
    assert not _hot_files(paths)
    lock = _CommitLock(_index(paths))
    try:
        def read(slot):
            found = gateway_terminal_exists(paths, "packed.json")
            missing = gateway_terminal_exists(paths, f"never-{slot}.json")
            raw = segments.lookup_gateway_terminal_segment(paths, "requests/terminal", "packed.json")
            return found, missing, raw

        threads, errors, results = _run_threads(_READERS, read)
        time.sleep(_COMMIT_HOLD_SECONDS)
    finally:
        lock.release()
    for thread in threads:
        thread.join(30)
    assert errors == []
    assert results == [(True, False, expected["requests/terminal/packed.json"])] * _READERS


def test_active_turn_transitions_never_touch_the_sealed_index(paths, monkeypatch):
    """原请求仍在 processing 时，所有阶段的回合转移只查热终态、不碰封存索引，打包写事务占锁也不受影响。"""
    _archive_turn(paths, "packed")
    transitions = _claims(paths, _READERS)
    sealed_reads, index_reads = [], []
    original_sealed = owner_retention.sealed_receipt_exists
    original_index = segments._segment_index
    monkeypatch.setattr(
        owner_retention,
        "sealed_receipt_exists",
        lambda *args, **kwargs: sealed_reads.append(args) or original_sealed(*args, **kwargs),
    )
    monkeypatch.setattr(
        segments,
        "_segment_index",
        lambda *args, **kwargs: index_reads.append(args) or original_index(*args, **kwargs),
    )
    lock = _WriteLock(_index(paths))
    try:
        def transition(slot):
            return [transitions[slot](phase, lambda phase=phase: phase) for phase in _PHASES]

        threads, errors, results = _run_threads(_READERS, transition)
        for thread in threads:
            thread.join(10)
        assert not any(thread.is_alive() for thread in threads)
    finally:
        lock.release()
    assert errors == [] and sealed_reads == [] and index_reads == []
    assert results == [list(_PHASES)] * _READERS
    # 热终态出现即关闭原回合，存在性核对仍然有效。
    put_kept(paths.terminal / "turn-00.json", "{}")
    with pytest.raises(InterruptedError):
        transitions[0]("submit", lambda: pytest.fail("终态后仍开始了新的模型提交"))


def test_bounded_wait_still_reports_busy_without_masking(paths, monkeypatch):
    """等锁有上限：超过上限仍是可重试的忙，不判不存在也不冒充损坏；调用方截止更紧时按截止返回。"""
    _archive_turn(paths, "packed")
    monkeypatch.setattr(segments, "_ARCHIVE_INDEX_LOCK_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(kept_files, "_GATEWAY_SQLITE_TIMEOUT_SECONDS", 0.05)
    lock = _CommitLock(_index(paths))
    try:
        started = time.monotonic()
        with pytest.raises(BlockingIOError, match="gateway_terminal_segment_index_busy"):
            sealed_receipt_exists(paths, "requests/terminal/missing.json")
        with pytest.raises((BlockingIOError, sqlite3.OperationalError), match="index_busy|locked"):
            gateway_terminal_exists(paths, "missing.json")
        assert time.monotonic() - started < 5
        monkeypatch.setattr(segments, "_ARCHIVE_INDEX_LOCK_WAIT_SECONDS", 30.0)
        started = time.monotonic()
        with pytest.raises(OSError):
            segments.lookup_gateway_terminal_segment(paths, "requests/terminal", "packed.json",
                                                     deadline=time.monotonic() + 0.1)
        assert time.monotonic() - started < 5
    finally:
        lock.release()
    assert gateway_terminal_exists(paths, "packed.json")


def test_reader_waits_out_a_full_connection_budget(paths):
    """等提交的读者各占一条单库连接额度；额度满过连接池单轮等候上限时，读者仍在同一有界窗口内拿到连接。"""
    expected = _archive_turn(paths, "packed")
    opened, release = threading.Event(), threading.Event()

    def hold_every_slot():
        with ExitStack() as held:
            while True:
                try:
                    held.enter_context(readonly_sqlite_connection(_index(paths), blocking=False,
                                                                  require_private_directory=False))
                except ProjectionReadUnavailableError as exc:
                    assert exc.reason == "sqlite_connection_capacity_database"
                    break
            opened.set()
            release.wait(10)

    holder = threading.Thread(target=hold_every_slot, daemon=True)
    holder.start()
    assert opened.wait(30)
    # 连接池单轮等候上限 0.5 秒；这里 0.7 秒后才归还，仍在 1 秒读窗口内。
    started = time.monotonic()
    threading.Timer(0.7, release.set).start()
    with segments._archive_index_connection(_index(paths), readonly_sqlite_connection) as db:
        row = db.execute(segments._ROW, ("requests/terminal", "packed.json")).fetchone()
    raw = segments._read_row(paths, row, "requests/terminal/packed.json")
    assert raw == expected["requests/terminal/packed.json"] and time.monotonic() - started >= 0.5
    holder.join(10)


def test_only_capacity_refusals_retry_and_the_window_still_bounds_them(paths, monkeypatch):
    expected = _archive_turn(paths, "packed")["requests/terminal/packed.json"]
    real, calls = readonly_sqlite_connection, []

    def refusing(reason, count):
        def connect(path, **options):
            calls.append(options)
            if len(calls) <= count:
                raise ProjectionReadUnavailableError("refused", reason=reason, retryable=True)
            return real(path, **options)
        return connect

    def lookup(connect):
        with segments._archive_index_connection(_index(paths), connect) as db:
            row = db.execute(segments._ROW, ("requests/terminal", "packed.json")).fetchone()
        return segments._read_row(paths, row, "requests/terminal/packed.json")

    assert lookup(refusing("sqlite_connection_capacity_database", 2)) == expected and len(calls) == 3
    calls.clear()
    with pytest.raises(ProjectionReadUnavailableError):
        lookup(refusing("projection_path_unverified", 1))
    assert len(calls) == 1
    calls.clear()
    monkeypatch.setattr(segments, "_ARCHIVE_INDEX_LOCK_WAIT_SECONDS", 0.1)
    started = time.monotonic()
    with pytest.raises(ProjectionReadUnavailableError):
        lookup(refusing("sqlite_connection_capacity_database", 10**6))
    assert time.monotonic() - started < 5 and 1 < len(calls) < 100


@pytest.mark.timeout(180)
def test_concurrent_packing_and_26_hot_path_readers(paths, record_property):
    """真实生产提交（fullfsync 封段）与 26 个读者/回合转移并发：不零等待判忙、0 中断，完成件全部封入不留热散件。"""
    transitions = _claims(paths, _READERS)
    stalls = _IndexStalls()
    done: list[str] = []
    finished = threading.Event()
    writer_errors: list[str] = []
    base_now = max(_NOW, time.time()) + _ARCHIVE_OFFSET_SECONDS

    def write():
        try:
            for index in range(20):
                key = f"live-{index:03d}"
                _archive_turn(paths, key, now=base_now + index * 4000)
                done.append(key)
        except BaseException as exc:
            writer_errors.append(f"{type(exc).__name__}: {exc}")
        finally:
            finished.set()

    def read(slot):
        rounds = 0
        rng = random.Random(slot)
        while not finished.is_set() or rounds < 3:
            rounds += 1
            assert stalls.read(lambda: gateway_terminal_exists(paths, f"never-{slot}-{rounds}.json")) in (False, _STALLED)
            if done:
                key = rng.choice(done)
                assert stalls.read(lambda: gateway_terminal_exists(paths, key + ".json")) in (True, _STALLED)
                assert stalls.read(lambda: segments.lookup_gateway_terminal_segment(
                    paths, "responses", key + ".json")) is not None
            # 回合转移不读封存索引，不享受任何停顿豁免。
            assert transitions[slot](_PHASES[rounds % len(_PHASES)], lambda: rounds) == rounds
        return rounds

    writer = threading.Thread(target=write, daemon=True)
    threads, errors, results = _run_threads(_READERS, read)
    writer.start()
    writer.join(600)
    for thread in threads:
        thread.join(60)
    record_property("index_stalls", len(stalls.waits))
    record_property("index_stall_max_wait", max(stalls.waits, default=0))
    assert writer_errors == [] and errors == []
    assert len(done) == 20 and all(results)
    assert not _hot_files(paths)
    with closing(sqlite3.connect(_index(paths))) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute(
            "SELECT count(*) FROM gw_seg_files "
            "WHERE directory IN ('requests/terminal', 'responses', 'input_receipts') AND name LIKE 'live-%'"
        ).fetchone() == (3 * 20,)


def test_unknown_error_logs_full_traceback(tmp_path, monkeypatch, caplog):
    path = tmp_path / "processing.json"
    path.write_text('{"id": "req-unknown", "execution_attempt_id": "attempt"}')
    context = {"request_id": "req-unknown", "request": {"id": "req-unknown"}, "request_path": path}
    monkeypatch.setattr(request_execution, "_gateway_user_error", lambda *_: "失败提示")

    def _raise_index_busy():
        raise BlockingIOError("gateway_terminal_segment_index_busy")

    try:
        _raise_index_busy()
    except BlockingIOError as exc:
        error = exc
    response = {}
    with caplog.at_level(logging.ERROR, logger=request_execution.__name__):
        assert request_execution._observe_gateway_execution_failure(SimpleNamespace(), context, response, error) is False
    assert response["error_code"] == "UNKNOWN_ERROR"
    records = [record for record in caplog.records if "GATEWAY_REQUEST_UNKNOWN_ERROR" in record.getMessage()]
    assert len(records) == 1 and "req-unknown" in records[0].getMessage()
    assert records[0].exc_info[1] is error
    assert "_raise_index_busy" in caplog.text and "gateway_terminal_segment_index_busy" in caplog.text

    class _Coded(Exception):
        error_code = "WORKER_FAILURE"

    caplog.clear()
    coded = {}
    with caplog.at_level(logging.ERROR, logger=request_execution.__name__):
        request_execution._observe_gateway_execution_failure(SimpleNamespace(), context, coded, _Coded("已登记"))
    assert coded["error_code"] == "WORKER_FAILURE"
    assert "GATEWAY_REQUEST_UNKNOWN_ERROR" not in caplog.text


@pytest.mark.parametrize("raw,expected", [
    (None, "local/main"),
    ("", "local/main"),
    ("local/main", "local/main"),
    ("/Users/u/.my-agent/owners/local/main", "local/main"),
    ("/Users/u/.my-agent/owners/local/main/workspace/project", "local/main"),
    ("/Users/u/.my-agent/owners/local/users/u_17/workspace", "u_17"),
    ("u_17", "u_17"),
    ("/Users/u/.my-agent/owners/providers/feishu/users/ou_1/workspace/x",
     "providers/feishu/users/ou_1"),
    # 工作区里叫 owners 的目录不能被当成数据根。
    ("/Users/u/.my-agent/owners/local/main/workspace/owners/local/other", "local/main"),
    ("/srv/owners/agent-home/owners/local/main", "local/main"),
    ("/Users/u/projects/demo", "/Users/u/projects/demo"),
    ("feishu/user/ou_1", "feishu/user/ou_1"),
])
def test_canonical_admission_owner_key(raw, expected):
    assert canonical_admission_owner_key(raw) == expected


@pytest.mark.parametrize("home", ["owners/local/main", "owners/providers/feishu/users/ou_parity"])
def test_admission_gate_counts_one_owner_once(tmp_path, home):
    """同一 owner 的短名、home 与工作目录路径只记一个公平份额键（active/occupied/waiting 同源）。"""
    capacity_profile.reset_gateway_hosted_for_tests()
    owner_home = tmp_path / ".my-agent" / home
    short = canonical_admission_owner_key(owner_home)
    gate = SubprocessAdmissionGate(capacity=4)
    leases, ready, release = [], threading.Barrier(4), threading.Event()

    def hold(key):
        lease = gate.acquire(key, kind="shell", timeout_seconds=5)
        leases.append(lease)
        ready.wait(10)
        release.wait(10)
        gate.release(lease, exit_confirmed=True)

    keys = (short, str(owner_home), str(owner_home / "workspace" / "proj"))
    with capacity_profile.gateway_hosted_scope():
        threads = [threading.Thread(target=hold, args=(key,), daemon=True) for key in keys]
        for thread in threads:
            thread.start()
        ready.wait(10)
        try:
            snapshot = gate.snapshot()
            assert snapshot["by_owner_active"] == {short: 3} and snapshot["by_owner_total"] == 1
            assert {lease.owner_key for lease in leases} == {short}
        finally:
            release.set()
            for thread in threads:
                thread.join(10)
    assert gate.snapshot()["by_owner_active"] == {}
    capacity_profile.reset_gateway_hosted_for_tests()


_REAL_INDEX = os.environ.get("MY_AGENT_SEGBUSY_REAL_INDEX", "")


def _real_row(paths, directory, name):
    with segments._segment_index(paths) as db:
        return db.execute(segments._ROW, (directory, name)).fetchone()


@pytest.mark.skipif(not _REAL_INDEX or not Path(_REAL_INDEX).is_file(), reason="需要隔离的真实终态封存索引克隆")
@pytest.mark.parametrize("layout", ["local/main", "providers/feishu/users/real-clone"])
@pytest.mark.parametrize("amplify", [1, 3])
def test_real_index_clone_concurrent_pack_read_and_transitions(tmp_path, layout, amplify, record_property):
    """真实生产索引隔离克隆（及 3 倍放大）上并发封段写、索引读与回合转移：不零等待判忙，库完整。"""
    root = tmp_path / "owners" / layout / "workspace/runtime/services/gateway"
    (root / "archive").mkdir(parents=True, mode=0o700)
    index = root / "archive" / "terminal-segments.sqlite3"
    subprocess.run(["cp", "-c", _REAL_INDEX, str(index)], check=True)
    os.chmod(index, 0o600)
    with closing(sqlite3.connect(index)) as db:
        base_rows = db.execute("SELECT count(*) FROM files").fetchone()[0]
        if amplify > 1:
            # 放大只在克隆上做：按真实行复制出等形的定位行（新主键），覆盖 2–10 倍规模的索引读写。
            db.execute("CREATE TEMP TABLE real_rows AS SELECT * FROM files")
            with db:
                for copy in range(1, amplify):
                    db.execute("INSERT INTO files SELECT directory, ? || name, segment, offset, length, sha256,"
                               " original_relpath, packed_at, is_legacy FROM real_rows", (f"amp{copy}-",))
        rows = db.execute("SELECT count(*) FROM files").fetchone()[0]
        sample = db.execute("SELECT directory, name FROM files ORDER BY random() LIMIT 256").fetchall()
        assert db.execute("PRAGMA user_version").fetchone() == (2,)
    assert rows == base_rows * amplify
    paths = gateway_paths_from_root(root)
    transitions = _claims(paths, _READERS)
    stalls = _IndexStalls()
    # 克隆只含索引，不含段文件：写到未来分桶，写者开新段，读者只读真实行的索引定位。
    future = time.time() + 40 * 86400
    finished, packed, writer_errors = threading.Event(), [], []

    def write():
        try:
            for number in range(30):
                key = f"clone-{number:03d}"
                _finish(paths, key, new=False)
                assert segments.pack_completed_gateway_terminal(paths, key, now=future)[0] == 2
                packed.append(key)
        except BaseException as exc:
            writer_errors.append(f"{type(exc).__name__}: {exc}")
        finally:
            finished.set()

    def read(slot):
        rounds = 0
        rng = random.Random(slot)
        while not finished.is_set() or rounds < 3:
            rounds += 1
            directory, name = rng.choice(sample)
            assert stalls.read(lambda: _real_row(paths, directory, name)) is not None
            assert stalls.read(lambda: gateway_terminal_exists(paths, f"absent-{slot}-{rounds}.json")) in (False, _STALLED)
            if packed:
                key = rng.choice(packed)
                assert stalls.read(lambda: segments.lookup_gateway_terminal_segment(
                    paths, "requests/terminal", key + ".json"))
            assert transitions[slot](_PHASES[rounds % len(_PHASES)], lambda: rounds) == rounds
        return rounds

    writer = threading.Thread(target=write, daemon=True)
    threads, errors, results = _run_threads(_READERS, read)
    started = time.monotonic()
    writer.start()
    writer.join(600)
    for thread in threads:
        thread.join(60)
    record_property("index_rows", rows)
    record_property("reader_rounds", sum(result or 0 for result in results))
    record_property("seconds", round(time.monotonic() - started, 2))
    record_property("index_stalls", len(stalls.waits))
    record_property("index_stall_max_wait", max(stalls.waits, default=0))
    assert writer_errors == [] and errors == []
    assert len(packed) == 30
    with closing(sqlite3.connect(index)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("SELECT count(*) FROM files").fetchone() == (rows + 2 * 30,)
