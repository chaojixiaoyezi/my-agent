"""跨进程首读与退休续点必须共同保住尚在使用的旧偏移库。"""
import hashlib
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

from agent_py_agent.agent.memory_store.retired_thread_journal import append_retired_thread
from agent_py_agent.agent.runtime_db.recovery_guard import runtime_db_generation_guard
from agent_py_agent.agent.user_space.storage_lanes import (
    resolve_storage_lane,
    validate_lane_receipt,
)
from agent_py_agent.tests.test_compact_lane_offsets import _pass
from agent_py_agent.tests.test_compact_lane_offsets import owner as owner
from agent_py_agent.tests.test_fr_cp_j1_no_offset_db import _line, _row
from agent_py_agent.tests.test_issues_w3_compact_reachability import request_for


def _legacy(owner, wal):
    log = owner.owner_compact_dir / "conversations/fixture.jsonl"
    log.parent.mkdir(parents=True)
    rows = []
    with log.open("wb") as out:
        for i in range(1, 1025):
            raw = _line(_row(i))
            rows.append((out.tell(), f"legacy-{i}", len(raw), hashlib.sha256(raw).digest()))
            out.write(raw)
    db = log.with_name("." + log.name + ".offsets.sqlite3")
    with runtime_db_generation_guard(db), closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE offsets (offset INTEGER PRIMARY KEY, identity TEXT NOT NULL, "
                     "length INTEGER NOT NULL, digest BLOB NOT NULL)")
        conn.executemany("INSERT INTO offsets VALUES (?,?,?,?)", rows)
        conn.commit()
    if wal:
        # 已提交后退出，保留真实 WAL、SHM。
        subprocess.run([sys.executable, "-c", """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("CREATE INDEX offsets_identity ON offsets(identity,offset DESC)")
db.commit()
os._exit(0)
""", str(db)], check=True)
    return log, db


_READER = """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1] + '?mode=ro', uri=True)
print('open', flush=True)
assert sys.stdin.readline()
print(db.execute('SELECT count(*) FROM offsets').fetchone()[0])
db.close()
"""


@pytest.mark.parametrize("wal", [False, True])
def test_open_in_other_process_before_first_query(owner, wal):
    log, db = _legacy(owner, wal)

    def members():
        return {p.name: (p.stat().st_ino, p.stat().st_size) for p in log.parent.iterdir() if p != log}

    before = members()
    assert len(before) == (4 if wal else 2)
    with subprocess.Popen([sys.executable, "-c", _READER, db.as_uri()], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as child:
        assert child.stdout.readline().strip() == "open"
        deleted = _pass(owner)
        after = members()
        answer, _ = child.communicate("query\n", timeout=30)
    assert (deleted, after == before, child.returncode, answer.strip()) == (0, True, 0, "1024")
    remaining = len(members())
    assert _pass(owner) == remaining and not members()


def _round(owner, cursor):
    while True:
        req = request_for(owner, cursor=cursor)
        result = validate_lane_receipt(resolve_storage_lane(req.kind)(req))
        assert not result["errors"], result
        if result["complete"]:
            return result["cursor"]
        assert result["deferred_reason"] == "budget_exhausted"
        cursor = result["cursor"]


@pytest.mark.parametrize("phase,remaining", [
    ("live", ""), ("retired", ""), ("retired", "-wal"), ("retired", "-shm"), ("retired", ".generation.lock"),
])
def test_retirement_keeps_discovery_point_until_cleanup_finishes(owner, phase, remaining):
    log, db = _legacy(owner, wal=bool(remaining))
    append_retired_thread(owner, thread_id=log.stem, conversation_root="conversations", action_id="retired",
                          trash_container="trash/fixture", retired_at=1.0)
    if remaining:
        # 主库已摘除，恢复退休片时可能只剩一件尚未处理的旁件。
        for suffix in ("", "-wal", "-shm", ".generation.lock"):
            if suffix != remaining:
                db.with_name(db.name + suffix).unlink()
        cursor = _round(owner, {"phase": phase})
    else:
        with runtime_db_generation_guard(db), closing(sqlite3.connect(db)) as conn:
            conn.execute("BEGIN")
            assert conn.execute("SELECT count(*) FROM offsets").fetchone()[0] == 1024
            cursor = _round(owner, {"phase": phase})
    assert (log.exists(), db.with_name(db.name + remaining).exists(), cursor["journal_offset"], cursor["phase"]) == (
        True, True, 0, "live")
    cursor = _round(owner, cursor)
    assert cursor["journal_offset"] > 0 and not list(log.parent.iterdir())
