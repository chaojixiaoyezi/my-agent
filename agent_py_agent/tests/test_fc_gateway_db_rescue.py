"""网关自己的主库坏了：网关照样起得来，坏件整份留着，读得出来的记录（包括还没回答的问题）都放回去。

12-25 实测：把 gateway_state.sqlite3 切掉一截再起网关，直接退出，所有人都用不了；人工把文件移走能起来，但断电前刚收下的
10 句里有 5 句再没人回答。飞书转接进程活着时库被换掉，还会在新库里留下“已接手”而没有表，从此送不出去。
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.adapter.delivery import GatewayReplyDeliveryStore
from agent_py_agent.agent.user_space import gateway_db_rescue, kept_files
from agent_py_agent.agent.user_space.gateway_db_rescue import open_gateway_records

_REPO, _MANY = Path(__file__).resolve().parents[2], 300


@pytest.fixture
def gateway(tmp_path: Path):
    root = tmp_path / "owners/local/main/workspace/runtime/services/gateway"
    root.mkdir(parents=True)
    kept_files.close_connections()
    open_gateway_records(root)
    for number in range(_MANY):  # 内容压不小，库才有几百页，切掉一半时前半截里真有记录
        body = json.dumps({"n": number, "pad": os.urandom(2000).hex()}).encode()
        kept_files.write(root / f"requests/done/gwreq-{number:04d}.json", body)
    yield root
    kept_files.close_connections()


def _done(root: Path) -> list[int]:
    return sorted(json.loads(kept_files.read(root / "requests/done" / name))["n"]
                  for name in kept_files.listing(root / "requests/done"))


def _damage(db: Path, how: str) -> None:
    size = db.stat().st_size
    if how == "half":
        os.truncate(db, size // 2)
    elif how == "head":
        with db.open("r+b") as handle:
            handle.write(b"\0" * 100)
    else:
        db.write_bytes(os.urandom(size))


def _sudden_end(root: Path) -> Path:
    db = kept_files.db_path_for_root(root, "gateway")
    kept_files.close_connections()
    (root / "gateway_state.json").write_text('{"status": "running"}', encoding="utf-8")
    return db


@pytest.mark.parametrize("how, least", [("half", 80), ("head", 0), ("rubbish", 0)])
def test_a_damaged_database_never_keeps_the_gateway_down(gateway: Path, how: str, least: int, caplog) -> None:
    db = _sudden_end(gateway)
    _damage(db, how)
    before = db.read_bytes()
    open_gateway_records(gateway)
    (aside,) = [path for path in db.parent.glob(db.name + ".damaged-*") if not path.name.endswith(("-wal", "-shm"))]
    assert aside.read_bytes() == before
    assert "GATEWAY_DATABASE_DAMAGED" in caplog.text and "GATEWAY_DATABASE_RESCUED" in caplog.text
    assert least <= len(_done(gateway)) < _MANY
    kept_files.write(gateway / "requests/done/gwreq-new.json", b'{"n": 999}')
    assert 999 in _done(gateway)
    with sqlite3.connect(db) as conn:
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"


def test_one_unreadable_name_costs_that_record_only(gateway: Path) -> None:
    db = _sudden_end(gateway)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE kept_files SET key=CAST(? AS TEXT) WHERE key='gwreq-0100.json'", (b"gwreq-0\xc400.json",))
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        page = conn.execute("PRAGMA page_size").fetchone()[0]
    os.truncate(db, db.stat().st_size - page)
    open_gateway_records(gateway)
    assert _MANY - 20 <= len(_done(gateway)) < _MANY


def test_a_damaged_directory_page_never_keeps_the_gateway_down(gateway: Path) -> None:
    db = _sudden_end(gateway)
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    whole = db.read_bytes()
    assert b"CREATE TABLE kept_files" in whole
    db.write_bytes(whole.replace(b"CREATE TABLE kept_files", b"CREATE T\xc4BLE kept_files"))  # SQLite 的报错里也带着这个坏字节
    open_gateway_records(gateway)
    kept_files.write(gateway / "requests/done/gwreq-new.json", b'{"n": 999}')
    assert 999 in _done(gateway)


def test_a_healthy_database_is_left_alone_after_a_sudden_end(gateway: Path, caplog) -> None:
    db = _sudden_end(gateway)
    before = db.stat().st_ino
    open_gateway_records(gateway)
    assert (db.stat().st_ino, len(_done(gateway)), list(db.parent.glob("*.damaged-*"))) == (before, _MANY, [])
    assert "GATEWAY_DATABASE" not in caplog.text


def _marks(db: Path) -> list[str]:
    return sorted(path.name.removeprefix(db.name) for path in db.parent.glob(f"{db.name}.*")
                  if not path.name.endswith(gateway_db_rescue._SIDECARS))


def test_a_bad_page_the_quick_look_misses_is_repaired_at_the_next_start(gateway: Path, monkeypatch, caplog) -> None:
    monkeypatch.setattr(kept_files, "_LISTING_DEFAULT_PAGE_ROWS", 32)  # 抽查只读两头和中间各这么多条
    db = _sudden_end(gateway)
    with closing(sqlite3.connect(db)) as conn:
        size = conn.execute("PRAGMA page_size").fetchone()[0]
    whole = db.read_bytes()
    page = next(page for page in range(len(whole) // size * 2 // 5, len(whole) // size)
                if whole.startswith(b"\r\0\0\0\3", page * size))  # 表的叶子页，装着三条正文
    db.write_bytes(whole[:page * size] + b"\xff" * size + whole[(page + 1) * size:])
    before = db.stat().st_ino
    open_gateway_records(gateway)
    assert (db.stat().st_ino, _marks(db)) == (before, [".check-due"])  # 不让大家等：先开门，欠着一次核对
    gateway_db_rescue.check_whole_database(gateway, threading.Event())
    assert "GATEWAY_DATABASE_PAGES_DAMAGED" in caplog.text and _marks(db) == [".damage-found"]
    _sudden_end(gateway)
    (gateway / "gateway_state.json").write_text('{"status": "stopped"}')  # 正常重启也要先抢救
    open_gateway_records(gateway)
    assert db.stat().st_ino != before and _marks(db) == [f".damaged-{before}"]
    assert len(_done(gateway)) == _MANY - 3
    gateway_db_rescue.check_whole_database(gateway, threading.Event())
    assert _marks(db) == [f".damaged-{before}"]


def test_a_stop_during_the_full_check_leaves_it_for_the_next_start(gateway: Path) -> None:
    class Stopping:
        looks = 0

        def is_set(self) -> bool:
            self.looks += 1
            return True

    db, stopping = _sudden_end(gateway), Stopping()
    open_gateway_records(gateway)
    gateway_db_rescue.check_whole_database(gateway, stopping)
    assert stopping.looks and _marks(db) == [".check-due"]
    kept_files.close_connections()
    (gateway / "gateway_state.json").write_text('{"status": "stopped"}')
    open_gateway_records(gateway)
    gateway_db_rescue.check_whole_database(gateway, threading.Event())
    assert (_marks(db), len(_done(gateway))) == ([], _MANY)


def test_a_question_waiting_in_the_queue_is_still_there_after_the_repair(gateway: Path) -> None:
    waiting = gateway / "requests/pending/gwreq-waiting.json"
    question = {"id": "gwreq-waiting", "status": "pending", "created_at": time.time(), "prompt": "还没回答的一句"}
    kept_files.write(waiting, json.dumps(question).encode())
    db = _sudden_end(gateway)
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        page = conn.execute("PRAGMA page_size").fetchone()[0]
        (stored,) = conn.execute("SELECT body FROM kept_files WHERE key='gwreq-0100.json'").fetchone()
    body = bytearray(db.read_bytes())  # 只毁掉另一条记录所在的一页；排队的那一句在别的页上
    spot = body.index(bytes(stored[:200])) // page * page
    body[spot:spot + page] = b"\xff" * page
    db.write_bytes(body)
    open_gateway_records(gateway)
    assert json.loads(kept_files.read(waiting))["prompt"] == "还没回答的一句"
    assert _MANY - 20 <= len(_done(gateway)) < _MANY


def test_the_feishu_adapter_goes_on_after_the_database_was_replaced_under_it(gateway: Path) -> None:
    store = GatewayReplyDeliveryStore(gateway / "channel-delivery")
    assert store.pending_page(limit=5) == ([], None)
    db = kept_files.db_path_for_root(gateway, "gateway")
    for suffix in ("-wal", "-shm", ""):
        if os.path.lexists(f"{db}{suffix}"):
            os.rename(f"{db}{suffix}", f"{db}.gone{suffix}")
    start = ("import sys; from pathlib import Path; from agent_py_agent.agent.user_space.gateway_db_rescue import open_gateway_records;"
             "open_gateway_records(Path(sys.argv[1]))")
    subprocess.run([sys.executable, "-c", start, str(gateway)], check=True, cwd=_REPO, env={**os.environ, "PYTHONPATH": str(_REPO)})
    answers = []
    for _ in range(3):
        time.sleep(kept_files.CACHE_TRUST_AGE_SECONDS)
        try:
            answers.append(store.pending_page(limit=5))
        except sqlite3.OperationalError as error:
            answers.append(str(error))
    assert answers[1:] == [([], None)] * 2, answers


def test_reused_pages_and_unmerged_wal_keep_every_readable_question(tmp_path):
    root = tmp_path / "owners/local/main/workspace/runtime/services/gateway"
    root.mkdir(parents=True)
    open_gateway_records(root)
    db = _sudden_end(root)
    with closing(sqlite3.connect(db)) as conn:
        def append(first, last):
            conn.executemany("INSERT INTO kept_files VALUES('gateway_request_pending',?,?,?,1,1)", (
                (f"gwreq-{i}.json", json.dumps({"id": f"gwreq-{i}", "status": "pending", "created_at": i,
                 "source": "feishu" if i % 2 else "tui", "prompt": "问题" * 40}).encode(), i)
                for i in range(first, last)))
            conn.commit()

        append(0, 6000)
        conn.execute("DELETE FROM kept_files WHERE rowid BETWEEN 1001 AND 3100")
        conn.commit()
        freed = conn.execute("PRAGMA freelist_count").fetchone()[0]
        append(6000, 10600)
        assert conn.execute("PRAGMA freelist_count").fetchone()[0] < freed
        page = conn.execute("PRAGMA page_size").fetchone()[0]
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        conn.execute("UPDATE kept_files SET mtime_ns=123456 WHERE rowid=1")
        conn.commit()
        numbers = [r[0] for r in conn.execute("SELECT rowid FROM kept_files NOT INDEXED")]
    wal = Path(f"{db}-wal").read_bytes()
    assert wal
    os.truncate(db, (db.stat().st_size // (2 * page)) * page)
    expected = set()
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as source:
        source.execute("PRAGMA writable_schema=ON")
        for number in numbers:
            try:
                row = source.execute("SELECT key,body,mtime_ns FROM kept_files WHERE rowid=?", (number,)).fetchone()
            except sqlite3.DatabaseError as error:
                assert (error.sqlite_errorcode & 255) == sqlite3.SQLITE_CORRUPT or error.sqlite_errorcode == sqlite3.SQLITE_IOERR_SHORT_READ
                continue
            if row:
                expected.add(row)
    assert len(expected) > 3000 and any(row[2] == 123456 for row in expected)
    try:
        open_gateway_records(root)
        with kept_files.read_connection(root, scope="gateway") as conn:
            assert set(conn.execute("SELECT key,body,mtime_ns FROM kept_files")) == expected
        aside, = db.parent.glob(db.name + ".damaged-*-wal")
        assert aside.read_bytes() == wal
    finally:
        kept_files.close_connections()


@pytest.mark.parametrize("column, replacement", [(b"body", b"cody"), (b"mtime_ns", b"ntime_ns"), (b"mtime_ns", b"\xedtime_ns")])
def test_a_changed_column_name_does_not_hide_rows(gateway, column, replacement):
    db = _sudden_end(gateway)
    data = db.read_bytes()
    pos = data.index(column + b" ", data.index(b"CREATE TABLE kept_files"))
    db.write_bytes(data[:pos] + replacement + data[pos + len(column):])
    open_gateway_records(gateway)
    assert _done(gateway) == list(range(_MANY))


def test_unfinished_import_is_resumed_once_without_overwriting_new_data(gateway, monkeypatch, caplog):
    db = _sudden_end(gateway)
    _damage(db, "half")
    original = gateway_db_rescue.rowid_batches
    first = []

    def interrupted(conn, schema, table, batch_rows, *, positions):
        with closing(original(conn, schema, table, batch_rows, positions=positions)) as batches:
            rows, error = next(batches)
            first.extend(row[2] for row in rows)
            yield rows, error
        full = sqlite3.OperationalError("磁盘写满")
        full.sqlite_errorcode = sqlite3.SQLITE_FULL
        raise full

    with monkeypatch.context() as patch:
        patch.setattr(gateway_db_rescue, "rowid_batches", interrupted)
        with pytest.raises(sqlite3.OperationalError, match="磁盘写满"):
            open_gateway_records(gateway)
    pending = db.with_name(db.name + ".damaged-pending")
    assert first and pending.is_file() and not _done(gateway)
    changed = gateway / "requests/done" / first[0]
    kept_files.write(changed, b'{"n":9999}')
    kept_files.close_connections()
    (gateway / "gateway_state.json").write_text('{"status":"stopped"}')
    open_gateway_records(gateway)
    assert not pending.exists() and len(_done(gateway)) >= len(first) and 9999 in _done(gateway)
    assert "kept_files.key_present=1" in caplog.text
    kept_files.remove(changed)
    kept_files.close_connections()
    open_gateway_records(gateway)
    assert not kept_files.exists(changed)


@pytest.mark.parametrize("count", [4500, 45000])
def test_one_bad_page_needs_no_per_row_queries(tmp_path, monkeypatch, count):
    from agent_py_agent.tests.test_rdb_w3_runtime_db_salvage import _wipe_a_middle_leaf

    root = tmp_path / "owners/local/main/workspace/runtime/services/gateway"
    root.mkdir(parents=True)
    open_gateway_records(root)
    db = _sudden_end(root)
    with closing(sqlite3.connect(db)) as conn:
        # 跨过零且相邻行号间隔超过万亿，逐号探测在这里无法结束。
        conn.executemany("INSERT INTO kept_files(rowid,family,key,body,mtime_ns,revision,pending) "
                         "VALUES(?,'gateway_request_done',?,?,1,1,0)",
                         (((i - count // 2) << 42, f"gwreq-{i}.json", b'{"n": 1}') for i in range(count)))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()

    connect, seen = sqlite3.connect, []

    def traced(*args, **options):
        conn = connect(*args, **options)
        conn.set_trace_callback(seen.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced)
    for status in ("running", "stopped"):
        (root / "gateway_state.json").write_text(json.dumps({"status": status}))
        kept_files.enable_gateway_on_startup(root)
        kept_files.close_connections()
        baseline = len(seen)
        seen.clear()
        open_gateway_records(root)
        kept_files.close_connections()
        assert len(seen) == baseline + 2 * (status == "running")
        assert not any("quick_check" in sql for sql in seen)
        assert sum("SELECT min(rowid)" in sql for sql in seen) == (status == "running")
        assert sum("WITH first_keys AS" in sql for sql in seen) == (status == "running")
        assert "PRAGMA integrity_check(1)" not in seen
        seen.clear()
    _wipe_a_middle_leaf(db, "kept_files")
    seen.clear()
    copied = sum(1 for _ in gateway_db_rescue._readable_rows(db, gateway_db_rescue._RescueCounts()))
    assert count - 250 < copied < count
    assert len(seen) < 2 * 64 + 10  # 最宽的 64 位行号空洞也只倍增、二分各一趟


@pytest.mark.parametrize("stopped", [False, True])
def test_an_index_key_can_be_wrong_even_when_quick_check_says_ok(gateway, monkeypatch, stopped):
    db = _sudden_end(gateway)
    with closing(sqlite3.connect(db)) as conn:
        page = conn.execute("PRAGMA page_size").fetchone()[0]
        number = conn.execute("SELECT rootpage FROM sqlite_master WHERE name='sqlite_autoindex_kept_files_1'").fetchone()[0]
    data = bytearray(db.read_bytes())
    start = (number - 1) * page
    while data[start] == 2:  # 索引内页的最右子页
        start = (int.from_bytes(data[start + 8:start + 12]) - 1) * page
    assert data[start] == 10
    # 空闲区可能留着过去的键，按槽位只改第一条在用的索引项。
    cell = start + int.from_bytes(data[start + 8:start + 10])
    data[data.index(b".json", cell, start + page) + 1] ^= 1
    db.write_bytes(data)
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA quick_check(1)").fetchone() == ("ok",)
    assert not gateway_db_rescue._intact(db, full=True)
    if not stopped:
        open_gateway_records(gateway)
        assert _done(gateway) == list(range(_MANY))
        return
    (gateway / "gateway_state.json").write_text('{"status":"stopped"}')
    enable = kept_files.enable_gateway_on_startup
    errors = []

    def touch_index(root):
        if db.is_file():
            # 让 SQLite 在按原行维护索引时实际遇到缺键。关闭时回滚，旧库仍可逐行核对。
            with closing(sqlite3.connect(db)) as conn:
                try:
                    conn.execute("UPDATE kept_files NOT INDEXED SET key=key")
                except sqlite3.DatabaseError as error:
                    errors.append(error.sqlite_errorcode & 255)
                    raise
        enable(root)

    monkeypatch.setattr(kept_files, "enable_gateway_on_startup", touch_index)
    open_gateway_records(gateway)
    assert errors == [sqlite3.SQLITE_CORRUPT]
    assert _done(gateway) == list(range(_MANY))
