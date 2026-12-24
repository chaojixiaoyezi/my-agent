"""Ordinary WAL commits in one synthetic workspace. A selector never borrows another view's absence."""
from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

from agent_py_agent.agent.local_storage import body_chunks
from agent_py_agent.agent.local_storage import short_body_inventory as inventory
from agent_py_agent.tests.test_fr_ls_body_read import (
    LONG,
    OLD,
    OWNERS,
    _insert_chunks,
    _observe_reads,
    _store,
    _write,
)
from agent_py_agent.tests.test_fr_ls_body_read import (
    old_tree as old_tree,
)


def _attach(conn, row, text):
    data = text.encode()
    revision = inventory.version(row)
    conn.execute("DELETE FROM ls_body WHERE record_id=?", (row["id"],))
    conn.execute("DELETE FROM ls_body_revision WHERE record_id=?", (row["id"],))
    conn.execute("INSERT INTO ls_body_revision VALUES (?,?,?,?,?,?,?)",
                 (row["id"], revision, len(data), len(text), hashlib.sha256(data).hexdigest(), 1, "committed"))
    conn.execute("INSERT INTO ls_body VALUES (?,?,?,?)", (row["id"], revision, 0, data))


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("change", ("added", "removed"))
def test_committed_source_presence_changes_between_snapshots(tmp_path, monkeypatch, owner, change):
    s = _store(tmp_path.resolve() / "owners" / owner)
    text = "body" * 4000
    item = _write(s, text)
    other = s.upsert_record(record_id="other", source_type="note", source_id="other", title="other", content="other")
    with s._connection() as conn, conn:
        row = conn.execute("SELECT * FROM records WHERE id=?", (item.id,)).fetchone()
        flag = conn.execute("SELECT * FROM records WHERE id=?", (other.id,)).fetchone()
        _attach(conn, flag, "other")   # The global body store is nonempty in both snapshots.
        if change == "removed":
            _attach(conn, row, text)
    s._resolve_content_path(item.content_path).unlink()
    original, transitions = s._passive_connection, []

    def next_snapshot():
        if not transitions:
            with closing(sqlite3.connect(s.db_path)) as writer, writer:
                if change == "added":
                    _attach(writer, row, text)
                else:
                    writer.execute("DELETE FROM ls_body WHERE record_id=?", (item.id,))
                    writer.execute("DELETE FROM ls_body_revision WHERE record_id=?", (item.id,))
            transitions.append(change)
        return original()

    monkeypatch.setattr(s, "_passive_connection", next_snapshot)
    from agent_py_agent.agent.local_storage import records as records_module
    # 私有目录普通路径已复用同事务连接，通过未核实目录分支触发被动连接快照比对。
    monkeypatch.setattr(records_module, "body_folder_private", lambda _folder: None)
    with pytest.raises(BlockingIOError, match="LS_BODY_READ_SNAPSHOT_CHANGED"):
        s.get_record(item.id)
    assert transitions == [change]
    assert s.get_record(item.id).content == (text if change == "added" else text[:12000])


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("mode", ("private-empty", "private-body", "legacy-folder"))
def test_fts_prepare_uses_its_own_store_and_selection(tmp_path, monkeypatch, owner, mode):
    s = _store(tmp_path.resolve() / "owners" / owner)
    item = _write(s)
    if mode == "private-body":
        _insert_chunks(s, LONG.encode())
    s._resolve_content_path(item.content_path).unlink()
    if mode == "legacy-folder":
        s.root.chmod(0o755)
    obs = _observe_reads(s, monkeypatch)
    result = s._prepare_fts_rebuild()
    assert result.contents == ((item.id, item.title, LONG if mode == "private-body" else LONG[:12000]),)
    assert obs.opens == 1
    if mode != "private-body":
        assert obs.passive == 0
    if mode == "legacy-folder":
        assert not any("ls_body" in q.lower() for q in obs.trace)


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("layout", ("current", "unknown", "unstamped", "other-spelling"))
def test_absent_or_unrecognized_body_catalog_is_not_a_legacy_preview(tmp_path, owner, layout):
    store = _store(tmp_path / "owners" / owner)
    item = _write(store)
    store._resolve_content_path(item.content_path).unlink()
    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.row_factory = sqlite3.Row
        with conn:
            conn.execute("DROP TABLE ls_body_revision")
            conn.execute("DROP TABLE ls_body")
            if layout == "unknown":
                conn.execute("UPDATE metadata SET value='an-unrecognized-release' WHERE key='sqlite_schema_fingerprint'")
            elif layout == "unstamped":
                conn.execute("DELETE FROM metadata WHERE key='sqlite_schema_fingerprint'")
            elif layout == "other-spelling":
                # An ordinary schema import can spell the same SQLite identifier differently.
                # Even a known historical stamp cannot make such a catalog a pre-extension store.
                conn.execute("CREATE TABLE LS_BODY_REVISION(marker)")
                conn.execute("CREATE TABLE LS_BODY(marker)")
                conn.execute("UPDATE metadata SET value=? WHERE key='sqlite_schema_fingerprint'",
                             ("9d20fc6bb4bfb4ac60e418cdba8bbbcd9d4496aac3293bea0ea8f6c1e973a61b",))
        conn.execute("BEGIN")
        row = conn.execute("SELECT * FROM records WHERE id=?", (item.id,)).fetchone()
        with pytest.raises(body_chunks.BodyReadError, match="LS_BODY_SCHEMA_UNSUPPORTED"):
            body_chunks.read_stored_body(conn, row)
    if layout == "current":
        with pytest.raises(body_chunks.BodyReadError, match="LS_BODY_SCHEMA_UNSUPPORTED"):
            store.get_record(item.id)


@pytest.mark.parametrize("rev", OLD)
@pytest.mark.parametrize("fts", (False, True))
def test_real_pre_extension_catalog_is_identified_by_known_release_stamp(tmp_path, old_tree, rev, fts):
    tree, db = old_tree(rev), tmp_path / "owned" / "local.db"
    script = """from pathlib import Path
import sys
from agent_py_agent.agent.local_storage import LocalStore, schema
assert Path(schema.__file__).resolve().is_relative_to(Path.cwd())
store = LocalStore(Path(sys.argv[1]), enable_fts=sys.argv[2] == 'True')
store.upsert_record(record_id='known', source_type='note', source_id='known', title='known', content='preview')
"""
    subprocess.run([sys.executable, "-X", "gil=0", "-c", script, str(db), str(fts)], cwd=tree,
                   env=dict(os.environ, PYTHONPATH=str(tree)), capture_output=True, text=True, check=True, timeout=90)
    with closing(sqlite3.connect(db)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        assert not conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name IN ('ls_body','ls_body_revision')").fetchone()
        stamp, = conn.execute("SELECT value FROM metadata WHERE key='sqlite_schema_fingerprint'").fetchone()
        row = conn.execute("SELECT * FROM records WHERE id='known'").fetchone()
        if sqlite3.sqlite_version == "3.53.1":
            assert stamp == ("9d20fc6bb4bfb4ac60e418cdba8bbbcd9d4496aac3293bea0ea8f6c1e973a61b" if fts
                             else "33554b99372e8d8d5079b15501949b765f69430bc8c0f848921a060427a590eb")
        assert body_chunks.read_stored_body(conn, row) is None
