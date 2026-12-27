"""同一请求跨表取走和收尾，逐句回滚用的临时副本不应再写到盘上。"""
import os
import random
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts import queue_service, recovery
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import kept_exists, kept_json, put_kept
from scripts.history_gate.counter import CounterFile, compile_counter


def _run(root, count, owner):
    root.mkdir()
    paths = gateway_paths_from_root(root)
    key = "current"
    pending = paths.inbox / f"{key}.json"
    processing = paths.processing / pending.name
    with kept_files.writable_process_scope(True):
        kept_files.enable_gateway_on_startup(root)
        with kept_files.transaction(root) as db:
            original = db.execute("PRAGMA temp_store").fetchone()
            db.execute("""WITH RECURSIVE h(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM h WHERE i<?)
                INSERT INTO kept_files SELECT 'gateway_request_terminal',printf('old%d',i),
                CAST(json_object('id',printf('old%d',i),'status','done') AS BLOB),i,1,0 FROM h""", (count,))
            db.execute("INSERT INTO gateway_inbox_reservations VALUES(?,?,?,?,?)", (key, owner, "ask", 1.0, 123))
        body = random.Random(count).randbytes(7000).hex()
        put_kept(pending, {"id": key, "kind": "ask", "goal": body, "status": "pending",
                           "canonical_user_id": owner, "channel": owner.split("/")[0]})
        assert queue_service.claim_request(paths, pending) is not None
        assert not kept_exists(pending)
        payload = kept_json(processing)
        assert payload["id"] == key
        with kept_files.transaction(root) as db:
            assert db.execute("PRAGMA temp_store").fetchone() == original
            assert not db.execute("SELECT * FROM gateway_inbox_usage WHERE owner_key=?", (owner,)).fetchone()
            db.execute("""CREATE TRIGGER fail_display BEFORE INSERT ON kept_files
                WHEN NEW.family='gateway_request_done' BEGIN SELECT RAISE(ABORT, 'display interrupted'); END""")
        payload.update(status="done", terminal_response={"request_id": key, "content": body})
        with pytest.raises(sqlite3.IntegrityError, match="display interrupted"):
            recovery._commit_gateway_terminal_request(paths, processing, paths.done, key, payload)
        assert kept_exists(processing)
        assert not kept_exists(paths.terminal / pending.name)
        with kept_files.transaction(root) as db:
            assert db.execute("PRAGMA temp_store").fetchone() == original
            db.execute("DROP TRIGGER fail_display")
        canonical = recovery._commit_gateway_terminal_request(paths, processing, paths.done, key, payload)
        assert not kept_exists(processing)
        assert kept_json(canonical)["id"] == kept_json(paths.done / pending.name)["id"] == key
        with closing(sqlite3.connect(kept_files.db_path_for_root(root))) as peer:
            assert peer.execute("SELECT count(*) FROM kept_files WHERE family='gateway_request_terminal'").fetchone() == (count + 1,)
            assert not peer.execute("PRAGMA foreign_key_check").fetchall()
        kept_files.close_connections(root, scope="gateway")


@pytest.mark.parametrize("count", [4500, 45000])
@pytest.mark.parametrize("owner", ["local/main", "feishu/people/reader"])
def test_single_request_journal(tmp_path, count, owner):
    with CounterFile(tmp_path, compile_counter(tmp_path)) as counter:
        with counter.phase("plain.1"):
            subprocess.run([sys.executable, "-m", "agent_py_agent.tests.test_question_gateway_journal",
                            str(tmp_path / "gateway"), str(count), owner], env={**os.environ, **counter.env}, check=True)
        counter.rows()
        temporary = []
        for fn in ("queue_service.py:claim_request", "recovery.py:_commit_gateway_terminal_request"):
            writes = [(path, n) for _, _, _, op, path, stack, n in counter.detail
                      if fn in stack and op in ("pwrite", "pwrite64")]
            wal = sum(n for path, n in writes if path.endswith("-wal"))
            scratch = sum(n for path, n in writes if "etilqs_" in path)
            print(owner, count, fn, wal, scratch)
            assert wal > 0
            temporary.append(scratch)
        assert temporary == [0, 0]


if __name__ == "__main__":
    _run(Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3])
