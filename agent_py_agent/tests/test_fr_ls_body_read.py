"""J4: the legacy file wins; only a verified current SQLite body can replace it."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.io.sqlite_schema import stamp_schema
from agent_py_agent.agent.local_storage import (
    LocalRecordInput,
    LocalStore,
    schema,
    short_body_export,
)
from agent_py_agent.agent.local_storage import short_body_inventory as inventory
from agent_py_agent.agent.local_storage.records import SHORT_BODY_CURSOR
from agent_py_agent.cli.local_doctor import _check_content_files
from agent_py_agent.cli.local_status_snapshot import _local_store_status

ROOT = Path(__file__).resolve().parents[2]
OWNERS = ("local/main", "providers/feishu/users/synthetic_j4")
OLD = ("155d6e71a514093a82a6c9c988487b53176a606f", "1c0e8c325dd6332915bf5089c6e300bef8e35d44")
LONG = ("needle正文🙂\U0001f984" * 8000)[:60000]


@pytest.fixture(params=OWNERS)
def owner(tmp_path, request):
    return tmp_path.resolve() / "owners" / request.param


def _store(owner):
    return LocalStore(owner / "workspace/runtime/workspaces/synthetic/local_store/local.db")


def _write(s, content=LONG):
    return s.upsert_record(record_id="rec-j4-keep", source_type="note", source_id="keep",
                           title="FindableFixture", content=content)


def _row(s):
    with s._connection() as c:
        return c.execute("SELECT rowid,* FROM records WHERE id='rec-j4-keep'").fetchone()


def _insert_chunks(s, raw, *, issue="", chunk_bytes=30001):
    # Simulate a future J5 fixture on BASE as well as the candidate. The product J4 never writes chunks.
    row = _row(s)
    rev = inventory.version(row) if issue != "revision" else b"other synthetic revision"
    expected = raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    parts = [raw[i:i + chunk_bytes] for i in range(0, len(raw), chunk_bytes)]
    with s._connection() as c, c:
        if c.execute("SELECT 1 FROM sqlite_schema WHERE name='ls_body_revision'").fetchone() is None:
            # Fresh DBs must separately pass test_native_schema. These two prototype tables model
            # the forward fixture without changing the implementation or a historical child.
            c.execute("CREATE TABLE ls_body_revision(record_id,revision,total_length_bytes,total_chars,"
                      "sha256,chunk_count,state,PRIMARY KEY(record_id,revision)) WITHOUT ROWID")
            c.execute("CREATE TABLE ls_body(record_id,revision,chunk_no,bytes,"
                      "PRIMARY KEY(record_id,revision,chunk_no)) WITHOUT ROWID")
            stamp_schema(c, hashlib.sha256(b"j4-forward-fixture").hexdigest())
        c.execute("DELETE FROM ls_body WHERE record_id=?", (row["id"],))
        c.execute("DELETE FROM ls_body_revision WHERE record_id=?", (row["id"],))
        sha = "0" * 64 if issue == "hash" else hashlib.sha256(raw).hexdigest()
        c.execute("INSERT INTO ls_body_revision VALUES(?,?,?,?,?,?,?)", (
            row["id"], rev, len(raw) + (issue == "length"), len(expected) + (issue == "chars"),
            sha, len(parts), "staging" if issue == "state" else "committed"))
        c.executemany("INSERT INTO ls_body VALUES(?,?,?,?)", (
            (row["id"], rev, i, item) for i, item in enumerate(parts) if not (issue == "chunk" and i == 1)))
    return expected


def _status(s):
    session = SimpleNamespace(runtime_paths={"local_store_path": s.db_path, "local_store_files_dir": s.files_dir,
                                             "local_store_events_path": s.events_path})
    coverage = {}
    stats, _ = _local_store_status(session, 1, coverage)
    assert stats["record_count"] == 1 and "local_store" not in coverage


def _doctor(s):
    checks = []
    _check_content_files(checks, [], s.missing_content_files(), 20)
    return checks[0]


def _positive_export(owner, s):
    # Only an explicitly registered current row is ever a source. Do not infer an export grant
    # from an ls_body row or change which rows normal maintenance records.
    cursor = dict(epoch="test", pending=None)
    row = _row(s)
    with s._connection() as c, c:
        inventory.start(c, cursor)
        inventory._track_version(c, cursor, row["rowid"], inventory.version(row))
        schema._write_local_state(c, SHORT_BODY_CURSOR, json.dumps(cursor))
        witness = short_body_export.workspace_value(s.db_path, c)
    workspace = SimpleNamespace(key=short_body_export.workspace_key(owner, s.db_path), revision=1, value=witness)
    sizes = []
    body_path = s._content_file(row["id"])
    short_body_export.workspace_capacity(owner, workspace, "test", lambda path: SimpleNamespace(add_file=sizes.append))
    assert not body_path.exists()
    assert short_body_export.export_workspace(owner, workspace, "j4fixture", epoch="test",
                                             verify_only=False)["restored"] == 1
    short_body_export.export_workspace(owner, workspace, "j4fixture", epoch="test", verify_only=True)
    return body_path.read_bytes(), sizes


def test_native_schema_empty_file_writes_unchanged(owner):
    s = _store(owner)
    result = _write(s)
    assert s._resolve_content_path(result.content_path).read_bytes() == LONG.encode()
    with s._connection() as c:
        tables = [r[0] for r in c.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name GLOB 'ls_body*'")]
        assert set(tables) == {"ls_body", "ls_body_revision"}
        assert all(c.execute("SELECT COUNT(*) FROM " + t).fetchone()[0] == 0 for t in tables)
        assert schema._local_schema_fingerprint(True) == c.execute(
            "SELECT value FROM metadata WHERE key='sqlite_schema_fingerprint'").fetchone()[0]


def test_exact_chunk_text_across_all_foreground_readers_and_doctor(owner):
    s = _store(owner)
    p = _write(s)
    _insert_chunks(s, LONG.encode())
    body_file = s._resolve_content_path(p.content_path)
    body_file.unlink()
    result = s.get_record(p.id)
    assert len(LONG) == 60000 and result.content == LONG and result.content_path == ""
    assert s.record_matches(LocalRecordInput("note", "keep", "FindableFixture", LONG, record_id=p.id))
    assert [(v.content, v.content_path) for v in s.search("needle")] == [(LONG, "")]
    assert [(v.content, v.content_path) for v in s.list_recent()] == [(LONG, "")]
    assert _doctor(s)["ok"]
    _status(s)
    assert not body_file.exists()


def test_positive_inventory_export_supplies_original_bytes_and_capacity(owner):
    s = _store(owner)
    raw = ("开头\r\n" + LONG + "\r结尾").encode()
    p = _write(s, raw.decode())
    s._resolve_content_path(p.content_path).unlink()
    with s._connection() as c, c:
        c.execute("UPDATE records SET content_path=? WHERE id=?", (s._stored_path(s._content_file(p.id)), p.id))
    _insert_chunks(s, raw)
    read = s.get_record(p.id)
    assert read.content == raw.decode().replace("\r\n", "\n").replace("\r", "\n") and not read.content_path
    data, sizes = _positive_export(owner, s)
    assert data == raw and len(raw) in sizes


@pytest.mark.parametrize("size", (12000, 12001))
def test_four_byte_character_boundary(owner, size):
    s = _store(owner)
    body = "🙂" * size
    p = _write(s, body)
    _insert_chunks(s, body.encode(), chunk_bytes=16001)
    if p.content_path:
        s._resolve_content_path(p.content_path).unlink()
    assert (s.get_record(p.id).content, s.get_record(p.id).content_path) == (body, "")
    assert not s.missing_content_files()


@pytest.mark.parametrize(("issue", "reason"), (
    ("revision", "LS_BODY_REVISION_MISMATCH"), ("chunk", "LS_BODY_CHUNK_MISSING"),
    ("hash", "LS_BODY_HASH_MISMATCH"), ("length", "LS_BODY_HASH_MISMATCH"),
    ("chars", "LS_BODY_HASH_MISMATCH"), ("state", "LS_BODY_REVISION_MISMATCH"),
))
def test_bad_body_never_returns_preview(owner, issue, reason):
    s = _store(owner)
    # Include a complete preview: it still must not mask a broken positive manifest.
    body = ("needle界🙂" * 1500)[:12000]
    p = _write(s, body)
    _insert_chunks(s, body.encode(), issue=issue, chunk_bytes=512)
    if p.content_path:
        s._resolve_content_path(p.content_path).unlink()
    for read in (lambda: s.get_record(p.id), lambda: s.search("needle"),
                 lambda: s.record_matches(LocalRecordInput("note", "keep", "FindableFixture", body, record_id=p.id))):
        with pytest.raises(ValueError, match=reason):
            read()
    diagnostic = _doctor(s)
    assert not diagnostic["ok"] and diagnostic["details"]["missing"][0]["reason"] == reason


def test_body_file_wins_even_over_invalid_manifest_then_error_if_gone(owner):
    s = _store(owner)
    p = _write(s)
    _insert_chunks(s, LONG.encode(), issue="hash")
    # 新布局读取顺序为先库后盘，坏库清单立即暴露而不是被旧盘文件掩盖。
    with pytest.raises(ValueError, match="LS_BODY_HASH_MISMATCH"):
        s.get_record(p.id)
    assert not _doctor(s)["ok"]
    s._resolve_content_path(p.content_path).unlink()
    with pytest.raises(ValueError, match="LS_BODY_HASH_MISMATCH"):
        s.get_record(p.id)


def test_no_manifest_keeps_existing_preview_and_path_contract(owner):
    s = _store(owner)
    p = _write(s)
    assert s.get_record(p.id).content_path == p.content_path and s.search("needle")[0].content == LONG
    s._resolve_content_path(p.content_path).unlink()
    assert s.get_record(p.id).content == LONG[:12000] and not s.get_record(p.id).content_path
    assert s.missing_content_files()[0]["id"] == p.id
    _status(s)


def test_legacy_replacement_and_universal_newlines_match_file(owner):
    s = _store(owner)
    p = _write(s)
    raw = b"header\xff\r\n" + LONG.encode() + b"\rend"
    file = s._resolve_content_path(p.content_path)
    # A pre-existing raw-bytes record: bind its actual hash, not the result of replacement decoding.
    file.write_bytes(raw)
    with s._connection() as c, c:
        c.execute("UPDATE records SET content_hash=? WHERE id=?", (hashlib.sha256(raw).hexdigest(), p.id))
    from_file = s.get_record(p.id).content
    assert "\ufffd" in from_file and "\r" not in from_file
    _insert_chunks(s, raw)
    file.unlink()
    assert s.get_record(p.id).content == from_file

    # A Windows-produced physical CRLF crosses the exact chunk boundary. Its physical digest
    # differs from records.content_hash (which covers the writer's input); both must verify.
    s = _store(owner / "windows")
    canonical = "a" * 32767 + "\n" + LONG
    p = _write(s, canonical)
    file = s._resolve_content_path(p.content_path)
    raw = canonical.replace("\n", "\r\n").encode()
    file.write_bytes(raw)
    assert s.get_record(p.id).content == canonical
    _insert_chunks(s, raw, chunk_bytes=32768)
    file.unlink()
    assert s.get_record(p.id).content == canonical
    assert s.record_matches(LocalRecordInput("note", "keep", "FindableFixture", canonical, record_id=p.id))


def test_same_id_new_row_revision_cannot_reuse_old_body(owner):
    s = _store(owner)
    p = _write(s)
    _insert_chunks(s, LONG.encode())
    with s._connection() as c, c:
        c.execute("UPDATE records SET updated_at=updated_at+1 WHERE id=?", (p.id,))
    s._resolve_content_path(p.content_path).unlink()
    with pytest.raises(ValueError, match="LS_BODY_REVISION_MISMATCH"):
        s.get_record(p.id)


def test_explicit_no_file_does_not_open_the_workspace_directory(owner):
    s = _store(owner)
    p = _write(s)
    s._resolve_content_path(p.content_path).unlink()
    with s._connection() as c, c:
        c.execute("UPDATE records SET content_path='' WHERE id=?", (p.id,))
    _insert_chunks(s, LONG.encode())
    assert (s.get_record(p.id).content, s.get_record(p.id).content_path) == (LONG, "")
    assert s.record_matches(LocalRecordInput("note", "keep", "FindableFixture", LONG, record_id=p.id))
    assert _doctor(s)["ok"]
    with s._connection() as c, c:
        c.execute("DELETE FROM ls_body WHERE record_id=? AND chunk_no=1", (p.id,))
    missing = _doctor(s)["details"]["missing"][0]
    assert (missing["reason"], missing["content_path"]) == ("LS_BODY_CHUNK_MISSING", "")


def test_offline_shadow_preserves_its_original_file_decoding(owner):
    from agent_py_agent.agent.local_storage import shadow_rebuild as shadow

    text = "needle\r\n" + LONG + "\rtrailer"
    values = []
    for kind in ("on-disk", "in-db"):
        s = _store(owner / kind)
        p = _write(s, text)
        body_file = s._resolve_content_path(p.content_path)
        raw = body_file.read_bytes()
        _insert_chunks(s, raw)
        if kind == "in-db":
            body_file.unlink()
        with s._connection() as c:
            records = shadow._OfflineRecords(s.root, s.files_dir)
            shadow._prepare_realign(c, True)
            c.execute("DELETE FROM shadow_source_records_fts")
            shadow._index_fts_page(c, records, None, None)
            values.append(c.execute("SELECT content FROM records_fts WHERE id=?", (p.id,)).fetchone()[0])
    assert values[0] == values[1] == text


def test_offline_shadow_uses_db_snapshot_not_historical_fts_or_preview(owner):
    from agent_py_agent.agent.local_storage import shadow_rebuild as shadow

    s = _store(owner)
    p = _write(s)
    _insert_chunks(s, LONG.encode())
    s._resolve_content_path(p.content_path).unlink()
    with s._connection() as c:
        records = shadow._OfflineRecords(s.root, s.files_dir)
        shadow._prepare_realign(c, True)
        shadow._index_fts_page(c, records, None, None)
        got = c.execute("SELECT content FROM records_fts WHERE id=?", (p.id,)).fetchone()
        assert got and got[0] == LONG
        # Old FTS is an optional derived copy; the new index must still get the full text when absent.
        c.execute("DELETE FROM records_fts WHERE id=?", (p.id,))
        c.execute("DELETE FROM shadow_source_records_fts WHERE id=?", (p.id,))
        shadow._index_fts_page(c, records, None, None)
        assert c.execute("SELECT content FROM records_fts WHERE id=?", (p.id,)).fetchone()[0] == LONG


def _observe_reads(store, monkeypatch):
    """Observe the real connections without manufacturing a failed open or a body read."""
    observed = SimpleNamespace(opens=0, passive=0, active=None, trace=[])
    open_query, open_passive = store._connection, store._passive_connection

    @contextmanager
    def selecting():
        with open_query() as conn:
            observed.opens += 1
            observed.active = conn
            conn.set_trace_callback(observed.trace.append)
            try:
                yield conn
            finally:
                conn.set_trace_callback(None)
                observed.active = None

    def passive():
        observed.passive += 1
        return open_passive()

    monkeypatch.setattr(store, "_connection", selecting)
    monkeypatch.setattr(store, "_passive_connection", passive)
    return observed


@pytest.mark.parametrize("when", ("already_missing", "after_selection"))
def test_private_missing_uses_record_selection_snapshot(owner, monkeypatch, when):
    s = _store(owner)
    p = _write(s)
    path = s._resolve_content_path(p.content_path)
    original_open, live = s._open_content, []
    if when == "already_missing":
        path.unlink()
    obs = _observe_reads(s, monkeypatch)

    def open_body(stored):
        live.append(obs.active is not None and obs.active.in_transaction)
        if when == "after_selection":
            path.unlink()
        return original_open(stored)

    monkeypatch.setattr(s, "_open_content", open_body)
    got = s.get_record(p.id)
    assert (got.content, got.content_path) == (LONG[:12000], "")
    assert (live, obs.opens, obs.passive) == ([True], 1, 0)
    selected = next(i for i, q in enumerate(obs.trace) if "select * from records where id" in q.lower())
    assert any(q.strip().upper() == "BEGIN" for q in obs.trace[:selected])
    body_probes = [q for q in obs.trace[selected + 1:] if "ls_body" in q.lower()]
    assert len(body_probes) == 1 and "ls_body_revision" in body_probes[0].lower()


def test_nonprivate_keeps_legacy_results_without_any_table_lookup(owner, monkeypatch):
    from agent_py_agent.agent.local_storage import shadow_rebuild as shadow

    s = _store(owner)
    p = _write(s)
    s._resolve_content_path(p.content_path).unlink()
    s.root.chmod(0o755)
    obs = _observe_reads(s, monkeypatch)
    assert (s.get_record(p.id).content, s.list_recent()[0].content) == (LONG[:12000], LONG[:12000])
    assert not s.record_matches(LocalRecordInput("note", "keep", "FindableFixture", LONG, record_id=p.id))
    assert [r["id"] for r in s.missing_content_files()] == [p.id]
    with s._connection() as conn:
        row = conn.execute("SELECT * FROM records WHERE id=?", (p.id,)).fetchone()
        records = shadow._OfflineRecords(s.root, s.files_dir)
        assert shadow._shadow_source_body(conn, records, row, None) == (None, None)
    assert obs.passive == 0 and not any("ls_body" in q.lower() for q in obs.trace)
    assert s.root.stat().st_mode & 0o777 == 0o755


def test_nonprivate_export_retains_existing_directory_refusal(owner):
    s = _store(owner)
    p = _write(s)
    with s._connection() as conn:
        witness = short_body_export.workspace_value(s.db_path, conn)
    ws = SimpleNamespace(key=short_body_export.workspace_key(owner, s.db_path), revision=1, value=witness)
    s.root.chmod(0o755)
    for run in (lambda: short_body_export.workspace_capacity(owner, ws, "test", lambda _: None),
                lambda: short_body_export.export_workspace(owner, ws, "test", epoch="test", verify_only=True)):
        with pytest.raises(OSError):
            run()
    assert s._resolve_content_path(p.content_path).exists() and s.root.stat().st_mode & 0o777 == 0o755


@pytest.mark.parametrize("damage", ("orphan_chunk", "incomplete_schema"))
def test_uncertain_chunk_store_is_not_an_empty_store(owner, damage):
    s = _store(owner)
    p = _write(s)
    s._resolve_content_path(p.content_path).unlink()
    with s._connection() as conn, conn:
        if damage == "orphan_chunk":
            conn.execute("INSERT INTO ls_body VALUES (?,?,?,?)", (p.id, b"fixture", 0, b"chunk"))
        else:
            conn.execute("DROP TABLE ls_body")
    with pytest.raises((ValueError, sqlite3.DatabaseError)):
        s.get_record(p.id)


def test_only_background_workspace_observation_counts_nonprivate_store(owner):
    from agent_py_agent.agent.observability import health_metrics
    from agent_py_agent.agent.user_space.local_store_short_body import WorkspacePass

    s = _store(owner)
    p = _write(s)
    s._resolve_content_path(p.content_path).unlink()
    s.root.chmod(0o755)

    def count():
        return health_metrics.MAINTENANCE.snapshot().get("local_store_long_body", {}).get(
            "deferred_reasons", {}).get("LS_BODY_STORE_NOT_PRIVATE", 0)

    before = count()
    assert s.get_record(p.id).content == LONG[:12000]
    assert count() == before
    work = WorkspacePass()
    work.check(owner)
    assert count() == before + 1
    work.check(owner)  # Existing backoff: an unvisited store is not another observation.
    assert count() == before + 1


@pytest.fixture(scope="module")
def old_tree(tmp_path_factory):
    exports = {}
    def resolve(commit):
        if commit in exports:
            return exports[commit]
        if not (ROOT / ".git").exists():
            pytest.skip("requires a Git worktree with both exact release objects")
        if subprocess.run(["git", "cat-file", "-e", commit + "^{commit}"], cwd=ROOT, capture_output=True).returncode:
            pytest.skip("exact local release object unavailable: " + commit)
        path = tmp_path_factory.mktemp("j4-" + commit[:9])
        bundle = path / "runtime.tar"
        with bundle.open("wb") as f:
            subprocess.run(["git", "archive", "--format=tar", commit, "agent_py_agent/__init__.py", "agent_py_agent/agent",
                            "agent_py_agent/cli", "agent_py_agent/config", "agent_py_agent/vendor", "pyproject.toml"],
                           cwd=ROOT, stdout=f, check=True)
        with tarfile.open(bundle, "r:") as archive:
            archive.extractall(path, filter="data")
        bundle.unlink()
        exports[commit] = path
        return path
    return resolve


@pytest.mark.parametrize("rev", OLD)
def test_old_release_keeps_extension_and_legacy_operations(owner, rev, old_tree):
    tree = old_tree(rev)
    s = _store(owner)
    body = "FindableFixture" + "正文🙂" * 7000
    _write(s, body)
    _insert_chunks(s, body.encode())
    p = subprocess.run([sys.executable, "-X", "gil=0", "-c", OLD_CHECK, str(s.db_path)], cwd=tree,
                       env=dict(os.environ, PYTHONPATH=str(tree)), capture_output=True, text=True, timeout=90)
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout)["doctor"]


OLD_CHECK = r'''
import hashlib, json, sqlite3, sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from agent_py_agent.agent.local_storage import LocalStore, schema
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.cli.local_doctor import build_local_doctor_report
from agent_py_agent.cli.local_status_snapshot import _local_store_status
assert Path(schema.__file__).resolve().is_relative_to(Path.cwd())
db = Path(sys.argv[1])
original = "FindableFixture" + "正文🙂" * 7000
with closing(sqlite3.connect(db)) as c:
    before = c.execute("SELECT value FROM metadata WHERE key='sqlite_schema_fingerprint'").fetchone()
    attached = [(q, c.execute(q).fetchall()) for q in ("SELECT * FROM ls_body_revision ORDER BY record_id, revision",
                                                          "SELECT * FROM ls_body ORDER BY record_id, revision, chunk_no")]
    assert all(rows for q, rows in attached)
s = LocalStore(db)
assert s.get_record("rec-j4-keep").content == original
assert any(hit.id == "rec-j4-keep" and hit.content == original for hit in s.search("FindableFixture"))
s.upsert_record(record_id="rec-j4-old", source_type="note", source_id="old", title="old", content="ordinary old write")
assert s.get_record("rec-j4-old").content == "ordinary old write"
assert s.delete_record("rec-j4-old") and s.get_record("rec-j4-old") is None
s = LocalStore(db)
assert s.get_record("rec-j4-keep").content == original
agent = SimpleNamespace(root=db.parent, config=AgentConfig(gateway_workspace="gateway"),
    local_store=s, runtime_paths={"local_store_path":db, "local_store_files_dir":s.files_dir,
                                  "local_store_events_path":s.events_path},
    memory=SimpleNamespace(path=db.parent / "memory.jsonl", all=lambda: [],
                           runtime_snapshot=lambda: {"read_index_coverage":{"status":"complete","indexed_records":0}}),
    subagents=SimpleNamespace(workspace=db.parent/"workers", list_runs=lambda: []))
coverage = {}
stats, _ = _local_store_status(agent, 1, coverage)
assert stats["record_count"] == 1 and "local_store" not in coverage, coverage
report = build_local_doctor_report(agent)
assert report["ok"], [(r["name"],r["ok"]) for r in report["checks"]]
with closing(sqlite3.connect(db)) as c:
    after = c.execute("SELECT value FROM metadata WHERE key='sqlite_schema_fingerprint'").fetchone()
    assert before and after and before != after and after[0] == schema._local_schema_fingerprint(True), (before, after)
    assert all(c.execute(q).fetchall() == rows for q, rows in attached)
    assert c.execute('PRAGMA quick_check').fetchone()[0] == 'ok'
print(json.dumps(dict(schema_before=before[0], schema_after=after[0], tables=len(attached),
                      chunks=len(attached[1][1]), records=stats["record_count"], doctor=report["ok"])))
'''
