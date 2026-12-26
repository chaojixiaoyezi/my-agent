"""库文件被截掉一截，里面又存着长正文：照样要能自己修好，读得出来的一条都不少。

12-25 正式包实测：长正文的后半截存在文件末尾，截掉以后 SQLite 报的是“读到的比要的短”，不报“坏了”。修复程序以为是一时的
读盘故障，每次打开都推迟，这个人的库永远修不好；坏的是主账号时网关也起不来。修好以后还只救回 2 条，碰到第一条读不出的就停了。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from agent_py_agent.agent.io.sqlite_connection import sqlite_error_details
from agent_py_agent.agent.runtime_db.identity import runtime_db_identity
from agent_py_agent.agent.runtime_db.recovery_guard import retire_idle_runtime_connections
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.salvage import recover_runtime_database
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.gateway_db_rescue import open_gateway_records

_MANY = 150  # 正文要比表结构占的页多得多，截掉一半时结构还在，和真实的库一样
_READ = "SELECT key,body FROM kept_files WHERE rowid=?"


def _text(number: int) -> bytes:
    """每三条里一条长的（压不小，要占好几页），另外两条短。"""
    return json.dumps({"n": number, "pad": os.urandom(20_000 if number % 3 == 0 else 100).hex()}).encode()


def _cut(db: Path) -> set[str]:
    """像被杀掉那样留下 WAL（里面记着库原来有多大），再截掉主文件后一半；返回一条条读还读得出来的。"""
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        conn.execute("UPDATE kept_files SET mtime_ns=mtime_ns+1 WHERE rowid=(SELECT max(rowid) FROM kept_files)")
        conn.commit()
    os.truncate(db, db.stat().st_size // 2)
    look, readable, codes = db.with_name("look.sqlite3"), set(), set()
    for suffix in ("", "-wal"):
        shutil.copy(f"{db}{suffix}", f"{look}{suffix}")  # 看的是副本，原件要留着一动没动的样子
    with closing(sqlite3.connect(look)) as conn:
        conn.execute("PRAGMA writable_schema=ON")
        for number in range(1, 5 * _MANY):
            try:
                readable.update(key for key, _body in conn.execute(_READ, (number,)))
            except sqlite3.DatabaseError as error:
                codes.add(error.sqlite_errorname)
                assert sqlite_error_details(error)["category"] == "structural"
    assert "SQLITE_IOERR_SHORT_READ" in codes
    return {key for key in readable if key.startswith("note-")}


def test_a_person_gets_every_readable_record_back(tmp_path: Path) -> None:
    db = tmp_path / "runtime.db"
    RuntimeRepository(db)
    assert retire_idle_runtime_connections(db)
    with closing(sqlite3.connect(db)) as conn:
        conn.executemany("INSERT INTO kept_files(family,key,body,mtime_ns,revision) VALUES('fixture',?,?,1,1)",
                         ((f"note-{number:03d}", _text(number)) for number in range(_MANY)))
        conn.commit()
    readable = _cut(db)
    report = recover_runtime_database(db, expected_identity=runtime_db_identity(db))
    assert report["status"] == "recovered"
    with closing(sqlite3.connect(db)) as conn:
        back = {key for (key,) in conn.execute("SELECT key FROM kept_files WHERE key LIKE 'note-%'")}
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert back == readable and 10 < len(back) < _MANY
    RuntimeRepository(db)  # 下一次打开就是平常的打开


def test_the_gateway_starts_and_keeps_every_readable_record(tmp_path: Path) -> None:
    root = tmp_path / "owners/local/main/workspace/runtime/services/gateway"
    root.mkdir(parents=True)
    kept_files.close_connections()
    open_gateway_records(root)
    for number in range(_MANY):
        kept_files.write(root / f"requests/done/note-{number:03d}.json", _text(number))
    kept_files.close_connections()
    (root / "gateway_state.json").write_text(json.dumps({"status": "running"}), encoding="utf-8")
    readable = _cut(kept_files.db_path_for_root(root, "gateway"))
    open_gateway_records(root)
    back = set(kept_files.listing(root / "requests/done"))
    kept_files.close_connections()
    assert readable <= back and 10 < len(back) < _MANY
