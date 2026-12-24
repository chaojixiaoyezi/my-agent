"""普通合成数据：调用索引、快照及受支持的读取窗口。"""
import sqlite3
from contextlib import closing, contextmanager
from types import SimpleNamespace

from agent_py_agent.agent.observability import task_call_retention as calls
from agent_py_agent.agent.user_space import kept_files


def test_pack_adoption_preserves_original_until_outer_commit(tmp_path):
    root = tmp_path / "owners/local/main"
    index = root.joinpath(*calls._PACK_INDEX)
    index.parent.mkdir(parents=True, mode=0o700)
    with closing(sqlite3.connect(index)) as db:
        db.executescript(calls._SCHEMA)
        db.execute("INSERT INTO progress VALUES ('batch', 'normal-1')")
        db.commit()
    with kept_files.writable_process_scope(), kept_files.transaction(root, scope="user") as conn:
        assert calls._migrate_legacy_pack_index_if_present(root, timeout=1)
        assert index.is_file()
        assert conn.execute("SELECT value FROM telemetry_progress WHERE key='batch'").fetchone()[0] == "normal-1"
    assert not index.exists()


def test_pack_first_write_uses_remaining_budget_for_each_transaction(tmp_path, monkeypatch):
    root = tmp_path / "owners/local/main"
    index = root.joinpath(*calls._PACK_INDEX)
    index.parent.mkdir(parents=True, mode=0o700)
    with closing(sqlite3.connect(index)) as db:
        db.executescript(calls._SCHEMA)
    now = [0.0]
    waits = []
    transaction = kept_files.transaction

    @contextmanager
    def observed(root, *, scope, durable, wait_ms=None):
        waits.append(wait_ms)
        with transaction(root, scope=scope, durable=durable, wait_ms=wait_ms) as conn:
            yield conn
        now[0] += 0.25

    monkeypatch.setattr(calls, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(kept_files, "transaction", observed)
    with kept_files.writable_process_scope(), calls._runtime_pack_db(root, write=True, timeout=1) as pack:
        pack.execute("INSERT INTO progress VALUES ('normal', 'first-write')")
    assert waits == [1000, 750]
