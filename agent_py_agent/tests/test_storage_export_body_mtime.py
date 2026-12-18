"""只用临时文件和内存中的页行，核验回导时间；不启动库或模拟整次升代。"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.local_storage import records, short_body_export, short_body_inventory
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget


@pytest.fixture(autouse=True)
def _no_body_chunks(monkeypatch):
    # 这些行只有完整预览正文，没有正文分块；意图登记连接是替身，不读分块表。
    monkeypatch.setattr(short_body_export, "read_stored_body", lambda conn, row, **kwargs: None)


@pytest.fixture
def store(tmp_path):
    helpers = records.LocalStoreRecordMixin()
    helpers.root = tmp_path.resolve()
    helpers.files_dir = helpers.root / "files"
    return helpers


def _row(store, rid, updated_at, *, flat=False):
    source = f"sample-{rid}"
    ident = store.make_record_id("memory", source)
    path = store._legacy_content_file(ident) if flat else store._content_file(ident)
    text = f"短文 {rid}"
    row = dict(rowid=rid, id=ident, source_type="memory", source_id=source, metadata_json="{}",
               content_path=store._stored_path(path), content_preview=text,
               content_hash=hashlib.sha256(text.encode()).hexdigest(), present=None,
               created_at=1_600_000_000, updated_at=updated_at)
    row["version"] = short_body_inventory.version(row)
    return row, path


def _intent_connection():
    # 7bb31275c 的正文读取复用调用方事务；意图登记替身也应显式声明已在事务内。
    return Mock(spec_set=["execute", "commit", "in_transaction"], in_transaction=True)


def _restore(store, rows, *, conn=None, pending=None):
    # 只替代意图登记的连接；正文路径、摘要、临时文件、发布与旁锁全部走真实回导。
    if conn is None:
        conn = _intent_connection()
    short_body_export._restore_page(conn, store, rows, "batch", pending, True, hashlib.sha256(), {"restored": 0})


def test_stamped_before_publish_and_resumed_per_row(store, monkeypatch):
    first, path = _row(store, 1, 1_700_000_000.1234567)
    second, flat = _row(store, 2, "1700000001.987654321", flat=True)
    conn = _intent_connection()
    link = short_body_export._link

    def pause(fd, temp, name):
        assert os.stat(temp, dir_fd=fd).st_mtime_ns == 1_700_000_000_123_456_700
        link(fd, temp, name)
        raise InterruptedError

    with monkeypatch.context() as step, pytest.raises(InterruptedError):
        step.setattr(short_body_export, "_link", pause)
        _restore(store, [first, second], conn=conn)
    published = path.stat()
    assert not path.with_suffix(".txt.lock").exists()
    intent = json.loads(conn.execute.call_args.args[1][1])
    _restore(store, [first, second], pending=intent)
    assert os.path.samestat(published, path.stat())
    assert path.stat().st_mtime_ns == 1_700_000_000_123_456_700
    assert flat.stat().st_mtime_ns == 1_700_000_001_987_654_321
    for body in (path, flat):
        lock = body.with_suffix(".txt.lock").stat()
        assert lock.st_size == 0 and lock.st_mtime_ns > body.stat().st_mtime_ns
        assert body.stat().st_nlink == 1


@pytest.mark.parametrize("value", [None, "bad", "NaN", "Infinity", "1e1000000", -1, 0, 4_000_000_000])
def test_invalid_or_future_time_keeps_write_time(store, value):
    row, path = _row(store, 1, value)
    before = time.time_ns()
    _restore(store, [row])
    assert before - 2_000_000_000 <= path.stat().st_mtime_ns <= time.time_ns() + 2_000_000_000


def test_restored_age_at_first_inventory(store):
    # 模拟回导当日的盘点，不把时钟调到回导八天后。只核真实抽样谓词，不代替升代与退役。
    now = int(time.time())
    old, path = _row(store, 1, now - 10 * 86400)
    recent, other = _row(store, 2, now - 86400)
    _restore(store, [old, recent])
    plan = records._DerivedPrunePlan(now - 7 * 86400, frozenset(), frozenset(), frozenset(), 0)
    pins = SimpleNamespace(home=store.root, protects=lambda *_: False)
    proof = ({records._body_key(p).casefold(): 1 for p in (path, other)}, {}, set())
    budget = RetentionScanBudget(2, 1024, time.monotonic() + 1)
    assert records._matching_bytes(store, None, old, plan, proof, pins, budget) == len(old["content_preview"].encode())
    assert records._matching_bytes(store, None, recent, plan, proof, pins, budget) is None


@pytest.mark.parametrize("error", [NotImplementedError(), OSError(errno.ENOSYS, "stub"), OSError(errno.ENOTSUP, "stub")])
def test_unsupported_utime_keeps_write_time(store, monkeypatch, error):
    row, path = _row(store, 1, 1_700_000_000)
    fs = SimpleNamespace(**vars(os))
    fs.utime = Mock(side_effect=error)
    monkeypatch.setattr(short_body_export, "os", fs)
    before = time.time_ns()
    _restore(store, [row])
    fs.utime.assert_called_once()
    assert path.stat().st_mtime_ns >= before - 2_000_000_000


@pytest.mark.parametrize("code", [errno.EIO, errno.EPERM])
def test_timestamp_error_stops_before_publication_then_resumes(store, monkeypatch, code):
    row, path = _row(store, 1, 1_700_000_000)
    conn = _intent_connection()
    fs = SimpleNamespace(**vars(os))
    fs.utime = Mock(side_effect=OSError(code, "stub"))
    with monkeypatch.context() as step, pytest.raises(OSError) as failure:
        step.setattr(short_body_export, "os", fs)
        _restore(store, [row], conn=conn)
    assert failure.value.errno == code
    assert not path.exists() and not path.with_suffix(".txt.lock").exists()
    _restore(store, [row], pending=json.loads(conn.execute.call_args.args[1][1]))
    assert path.stat().st_mtime_ns == 1_700_000_000_000_000_000
    assert path.read_text(encoding="utf-8") == row["content_preview"]
