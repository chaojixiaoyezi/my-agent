"""Ordinary WAL commits in one synthetic workspace. A selector never borrows another view's absence."""
from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.local_storage import short_body_inventory as inventory
from agent_py_agent.tests.test_fr_ls_body_read import (
    LONG,
    OWNERS,
    _insert_chunks,
    _observe_reads,
    _store,
    _write,
)


def _attach(conn, row, text):
    data = text.encode()
    revision = inventory.version(row)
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
    s._content_file(item.id).unlink()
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
    s._content_file(item.id).unlink()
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
