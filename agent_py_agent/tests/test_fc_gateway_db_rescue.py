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
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.adapter.delivery import GatewayReplyDeliveryStore
from agent_py_agent.agent.user_space import kept_files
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
