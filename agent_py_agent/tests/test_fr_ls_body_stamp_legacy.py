"""Cold, offline LocalStore catalogs. No gateway, installation, or inherited real owner state."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.local_storage import body_chunks
from agent_py_agent.agent.local_storage import shadow_rebuild as shadow
from agent_py_agent.agent.local_storage import short_body_export as export
from agent_py_agent.agent.local_storage import short_body_inventory as inventory
from agent_py_agent.agent.local_storage.short_body_schema import INVENTORY_SQL
from agent_py_agent.agent.local_storage.short_body_ticket import (
    CLOSED_KEY,
    EXPORT_KEY,
    SHORT_BODY_CURSOR,
)
from agent_py_agent.tests.test_fr_compat_1117 import (
    old_source as old_source,  # shared Git-verified 1117 fixture
)

# Golden values from the frozen releases' own _local_schema_fingerprint(True), not the new reader.
# 1117's source does not include _EVENTS_IDENTITY_SQL in its declarations. 1203/1208/1217.1 do.
CASES = {
    "1117": "ec66d646dc9073a4fbc1dc9f695e75bbae8c9475ec3318363840a60b256b7cf5",
    "1203": "e8a90be9ef4b1f377dc7ab6f90591c15c547c1e1908fc83a4560811a0a1f33d0",
    "other-build": "88d528bb107e64734b4c93b2be2816d82a8503e0f6ae11733f2a106c67350da0",
}
OWNERS = ("local/main", "providers/feishu/users/cold")
DDL = (Path(__file__).parent / "fixtures/ls_prebody_catalog.sql").read_text(encoding="utf-8")
TEXT = "既有正文\nlegacy sample"
RAW = TEXT.encode()
DIGEST = hashlib.sha256(RAW).hexdigest()
KEY = "sqlite_schema_fingerprint"


def _seed(tmp_path, owner, release, *, schema=(), metadata=(), stamp=True, migrated=False):
    root = tmp_path.resolve() / "owners" / owner
    db = root / "local_store/local.db"
    db.parent.mkdir(mode=0o700, parents=True)
    db.touch(mode=0o600)
    relative = ("files/cold.txt" if release == "1117"
                else f"files/{hashlib.sha256(b'cold').hexdigest()[:2]}/cold.txt")
    leaf = db.parent / relative
    leaf.parent.mkdir(mode=0o700, parents=True)
    with closing(sqlite3.connect(db)) as c, c:
        c.execute("PRAGMA journal_mode=WAL")
        if migrated:
            # Ordinary old-release upgrade, not an alternate reader: 2d207d3ad's tool table
            # gained those three columns; the legacy run table was renamed in place.
            added = ("attempt_id TEXT NOT NULL DEFAULT ''", "first_dispatch_at REAL",
                     "component_receipts_json TEXT NOT NULL DEFAULT '[]'")
            old = DDL.replace("legacy_agent_runs", "agent_runs")
            for definition in added:
                old = old.replace("        " + definition + ",\n", "")
            c.executescript(old)
            for definition in added:
                c.execute("ALTER TABLE tool_operations ADD COLUMN " + definition)
            c.execute("ALTER TABLE agent_runs RENAME TO legacy_agent_runs")
        else:
            c.executescript(DDL)
        if release != "1117":
            c.execute("INSERT INTO metadata VALUES ('local_db_epoch','1')")
            c.execute("INSERT INTO metadata VALUES ('events_db_identity',lower(hex(randomblob(16))))")
        c.execute("CREATE VIRTUAL TABLE records_fts USING fts5(id UNINDEXED, title, content, tokenize='trigram')")
        c.execute("INSERT INTO metadata VALUES ('records_fts_schema_version','2')")
        if stamp:
            c.execute("INSERT INTO metadata VALUES (?,?)", (KEY, CASES[release] if stamp is True else stamp))
        c.execute("INSERT INTO records VALUES ('cold','note','cold','Cold row',?,?,?,'{}','private',1,2)",
                  (relative, DIGEST, TEXT))
        c.execute("INSERT INTO records_fts(id,title,content) VALUES ('cold','Cold row',?)", (TEXT,))
        for sql in schema:
            c.execute(sql)
        c.executemany("INSERT INTO metadata VALUES (?,?)", metadata)
        # A small but genuinely fragmented WAL-mode, auto_vacuum=NONE source.
        c.execute("CREATE TABLE expired_fixture(pages BLOB)")
        c.execute("INSERT INTO expired_fixture VALUES (zeroblob(131072))")
        c.execute("DROP TABLE expired_fixture")
    return root, db, leaf


def _step(db):
    return shadow.automatic_shadow_rebuild_step(
        db, min_free_page_ratio=0, deadline=time.monotonic() + 60, is_idle=lambda: True,
        shadow_owner_quiet_seconds=0, disk_free_fn=lambda _: 10**12)


def _readonly(db):
    conn = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("BEGIN")
    return closing(conn)


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("release", CASES)
def test_historical_shadow_retains_exact_fts_without_leaf(tmp_path, monkeypatch, owner, release):
    _, db, leaf = _seed(tmp_path, owner, release)
    assert not leaf.exists()
    monkeypatch.setattr(shadow, "SHADOW_REBUILD_AUTO_MIN_FILE_BYTES", 0)
    result = _step(db)
    assert result["status"] == "switched", result
    with _readonly(db) as c:
        assert c.execute("SELECT content FROM records_fts WHERE records_fts MATCH 'legacy'").fetchone()[0] == TEXT
        assert not c.execute("SELECT 1 FROM sqlite_schema WHERE name GLOB 'ls_body*'").fetchone()
    assert not _step(db)["performed"]


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("release", CASES)
def test_cold_export_source_is_byte_exact_but_is_not_a_restore_grant(tmp_path, owner, release):
    root, db, leaf = _seed(tmp_path, owner, release)
    leaf.write_bytes(RAW)
    leaf.chmod(0o600)
    with _readonly(db) as c:
        row = c.execute("SELECT * FROM records WHERE id='cold'").fetchone()
        assert export._export_source(c, row, size_only=True) == len(RAW)
        assert export._export_source(c, row) == RAW
        # An unregistered workspace never gets to the write phase. 1117 even lacks a binding identity.
        if release == "1117":
            with pytest.raises(ValueError, match="LOCAL_STORE_EXPORT_DATABASE"):
                export.workspace_value(db, c)
        else:
            ws = SimpleNamespace(key=export.workspace_key(root, db), revision=1, value=export.workspace_value(db, c))
            with pytest.raises(ValueError, match="LOCAL_STORE_EXPORT_INVENTORY_REQUIRED"):
                export.workspace_capacity(root, ws, "test", lambda _: None)
    assert leaf.read_bytes() == RAW


@pytest.mark.parametrize("owner", OWNERS)
def test_stamped_short_only_inventory_uses_its_own_existing_grant(tmp_path, owner):
    # Historical short-only K2a is NOT an inactive catalog. Model its explicit inventory enrollment
    # separately; export must recheck the binding, epoch, record version, complete preview and receipt.
    root, db, leaf = _seed(tmp_path, owner, "other-build", schema=(INVENTORY_SQL,))
    with closing(sqlite3.connect(db)) as c, c:
        c.row_factory = sqlite3.Row
        cursor = dict(epoch="test", inventory=1, entries=0, pending=None, skipped={}, samples={})
        row = c.execute("SELECT rowid,* FROM records WHERE id='cold'").fetchone()
        inventory._track_version(c, cursor, row["rowid"], inventory.version(row))
        c.execute("INSERT INTO metadata VALUES (?,?)", (SHORT_BODY_CURSOR, json.dumps(cursor)))
        ws = SimpleNamespace(key=export.workspace_key(root, db), revision=1, value=export.workspace_value(db, c))
    assert not leaf.exists()
    sizes = []
    export.workspace_capacity(root, ws, "test", lambda _: SimpleNamespace(add_file=sizes.append))
    assert len(RAW) in sizes
    assert export.export_workspace(root, ws, "restore-test", epoch="test", verify_only=False)["restored"] == 1
    export.export_workspace(root, ws, "restore-test", epoch="test", verify_only=True)
    export.export_workspace(root, ws, "restore-test", epoch="test", lowered=True, cleanup=True, verify_only=True)
    assert leaf.read_bytes() == RAW


@pytest.mark.parametrize("key", (SHORT_BODY_CURSOR, EXPORT_KEY, CLOSED_KEY))
def test_unenrolled_activation_remnant_does_not_authorize_old_fallback(tmp_path, key):
    native_stamp = "9d20fc6bb4bfb4ac60e418cdba8bbbcd9d4496aac3293bea0ea8f6c1e973a61b"
    _, db, _ = _seed(tmp_path, OWNERS[0], "1203", metadata=((key, ""),), stamp=native_stamp)
    with _readonly(db) as c:
        with pytest.raises(body_chunks.BodyReadError, match="LS_BODY_SCHEMA_UNSUPPORTED"):
            body_chunks.read_stored_body(c, c.execute("SELECT * FROM records").fetchone())


def test_unstamped_preidentity_catalog_needs_complete_historical_shape(tmp_path):
    _, db, _ = _seed(tmp_path, OWNERS[0], "1117", stamp=False)
    with _readonly(db) as c:
        assert body_chunks.read_stored_body(c, c.execute("SELECT * FROM records").fetchone()) is None
    with closing(sqlite3.connect(db)) as c, c:
        c.execute("DROP TABLE task_rollups")
    with _readonly(db) as c:
        with pytest.raises(body_chunks.BodyReadError, match="LS_BODY_SCHEMA_UNSUPPORTED"):
            body_chunks.read_stored_body(c, c.execute("SELECT * FROM records").fetchone())


def test_existing_chunk_pair_keeps_authority(tmp_path):
    _, db, _ = _seed(tmp_path, OWNERS[0], "1203", schema=body_chunks.BODY_SCHEMA_SQL)
    with closing(sqlite3.connect(db)) as c, c:
        c.row_factory = sqlite3.Row
        row = c.execute("SELECT * FROM records").fetchone()
        rev = body_chunks.row_revision(row)
        c.execute("INSERT INTO ls_body_revision VALUES(?,?,?,?,?,?,?)",
                  (row["id"], rev, len(RAW), len(TEXT), DIGEST, 1, "committed"))
        c.execute("INSERT INTO ls_body VALUES(?,?,0,?)", (row["id"], rev, RAW))
    with _readonly(db) as c:
        assert body_chunks.read_stored_body(c, c.execute("SELECT * FROM records").fetchone(), raw=True).raw == RAW


@pytest.mark.parametrize("owner", OWNERS)
def test_partial_layout_blocks_one_copy_then_recovers_from_original_file(tmp_path, monkeypatch, owner):
    _, db, leaf = _seed(tmp_path, owner, "1203", schema=(body_chunks.BODY_SCHEMA_SQL[0],))
    monkeypatch.setattr(shadow, "SHADOW_REBUILD_AUTO_MIN_FILE_BYTES", 0)
    first = _step(db)
    assert first["reason"] == "LS_BODY_CHUNK_MISSING" and not first["performed"], first
    marker = shadow._body_block_stamp(db)
    assert marker.is_file()
    before = marker.stat().st_mtime_ns
    due = shadow._load_automatic_state(db)["next_attempt_at"]
    monkeypatch.setattr(shadow.time, "time", lambda: due + 1)
    with monkeypatch.context() as check:
        check.setattr(shadow, "_build", lambda *a, **k: pytest.fail("repeated full copy on the same blocked input"))
        for _ in range(3):
            assert _step(db)["body_block_reused"]
    assert marker.stat().st_mtime_ns == before
    # The normal file gains precedence without changing the database.
    leaf.write_bytes(RAW)
    leaf.chmod(0o600)
    assert _step(db)["status"] == "switched"
    assert not marker.exists()


@pytest.mark.parametrize("release", ("1117", "1203"))
def test_known_ordinary_renamed_table_and_added_columns(tmp_path, release):
    _, db, _ = _seed(tmp_path, OWNERS[0], release, migrated=True)
    with _readonly(db) as c:
        assert body_chunks.read_stored_body(c, c.execute("SELECT * FROM records").fetchone()) is None


@pytest.mark.parametrize("variant", ("unregistered-table", "unwitnessed-stamp", "unstamped-later"))
def test_no_authority_from_incomplete_or_unwitnessed_layout(tmp_path, variant):
    native_stamp = "9d20fc6bb4bfb4ac60e418cdba8bbbcd9d4496aac3293bea0ea8f6c1e973a61b"
    _, db, _ = _seed(tmp_path, OWNERS[0], "1203", schema=(INVENTORY_SQL,) if variant == "unregistered-table" else (),
                     stamp={"unregistered-table": native_stamp, "unwitnessed-stamp": "8" * 64,
                            "unstamped-later": False}[variant])
    with _readonly(db) as c:
        row = c.execute("SELECT * FROM records").fetchone()
        with pytest.raises(body_chunks.BodyReadError, match="LS_BODY_SCHEMA_UNSUPPORTED.*不会用预览代替全文"):
            body_chunks.read_stored_body(c, row)


def test_inline_catalog_block_survives_present_file_until_database_changes(tmp_path, monkeypatch):
    _, db, leaf = _seed(tmp_path, OWNERS[0], "other-build", schema=(INVENTORY_SQL, body_chunks.BODY_SCHEMA_SQL[0]),
                        metadata=((SHORT_BODY_CURSOR, json.dumps(dict(inventory=1, epoch="test"))),))
    leaf.write_bytes(RAW)
    leaf.chmod(0o600)
    monkeypatch.setattr(shadow, "SHADOW_REBUILD_AUTO_MIN_FILE_BYTES", 0)
    first = _step(db)
    assert first["reason"] == "LS_BODY_CHUNK_MISSING" and not first["performed"], first
    due = shadow._load_automatic_state(db)["next_attempt_at"]
    monkeypatch.setattr(shadow.time, "time", lambda: due + 1)
    with monkeypatch.context() as check:
        check.setattr(shadow, "_build", lambda *a, **k: pytest.fail("same incomplete inline catalog was recopied"))
        assert _step(db)["body_block_reused"]
    with closing(sqlite3.connect(db)) as c, c:
        c.execute(body_chunks.BODY_SCHEMA_SQL[1])
    assert _step(db)["status"] == "switched"


def test_offline_shadow_observer_needs_only_sql_and_close(tmp_path, monkeypatch):
    _, db, _ = _seed(tmp_path, OWNERS[0], "1203")
    opened, targets = shadow._open, []

    def monitored(path, *, writable=False):
        conn = opened(path, writable=writable)
        if path != db or writable:
            return conn

        def execute(sql, params=()):
            if sql == "VACUUM INTO ?":
                target, = params
                assert not Path(target).exists()
                targets.append(target)
            return conn.execute(sql, params)

        return SimpleNamespace(execute=execute, close=conn.close)

    monkeypatch.setattr(shadow, "_open", monitored)
    result = shadow.shadow_rebuild_local_store(db)
    assert result["status"] == "switched", result
    assert len(targets) == 1


def test_cross_build_shadow_is_readable_after_reopen_without_restamping_source(tmp_path, monkeypatch):
    binary = Path("/usr/bin/sqlite3")
    if not binary.is_file():
        pytest.skip("OS SQLite 3.51.0 not present")
    version = subprocess.check_output([str(binary), "-batch", ":memory:", "SELECT sqlite_version()"], text=True).strip()
    if version != "3.51.0" or version == sqlite3.sqlite_version:
        pytest.skip("different OS writer 3.51.0 not present")
    stamp = "4f6da5c7d5194eeab4b4f712673949a7025727d9e63be61995ea79888b97a4fe"
    hint = "sqlite_schema_fingerprint_writer_hint"
    # One native writer creates page one, the frozen release catalog, and the record. Updating a
    # metadata row in another engine's WAL file need not touch page one or its writer version.
    db = tmp_path.resolve() / "owners" / OWNERS[0] / "local_store/local.db"
    relative = f"files/{hashlib.sha256(b'cold').hexdigest()[:2]}/cold.txt"
    db.parent.mkdir(mode=0o700, parents=True)
    (db.parent / relative).parent.mkdir(mode=0o700, parents=True)
    db.touch(mode=0o600)
    seed = f"""PRAGMA journal_mode=WAL;
        BEGIN;
        {DDL}
        INSERT INTO metadata VALUES ('local_db_epoch','1'),('events_db_identity',lower(hex(randomblob(16)))),
            ('records_fts_schema_version','2'),('sqlite_schema_fingerprint','{stamp}');
        CREATE VIRTUAL TABLE records_fts USING fts5(id UNINDEXED, title, content, tokenize='trigram');
        INSERT INTO records VALUES ('cold','note','cold','Cold row','{relative}','{DIGEST}',
            CAST(X'{RAW.hex()}' AS TEXT),'{{}}','private',1,2);
        INSERT INTO records_fts(id,title,content) SELECT id,title,content_preview FROM records;
        CREATE TABLE expired_fixture(pages BLOB);
        INSERT INTO expired_fixture VALUES (zeroblob(131072));
        DROP TABLE expired_fixture;
        COMMIT;
        PRAGMA wal_checkpoint(TRUNCATE);
        """
    subprocess.run([str(binary), "-batch", "-bail", str(db)], input=seed, text=True, capture_output=True, check=True)
    # Prove the fixture's physical provenance independently of the reader we are about to exercise.
    with db.open("rb") as f:
        header = f.read(100)
    assert header[:16] == b"SQLite format 3\0" and header[24:28] == header[92:96]
    assert int.from_bytes(header[96:100], "big") == 3_051_000
    monkeypatch.setattr(shadow, "SHADOW_REBUILD_AUTO_MIN_FILE_BYTES", 0)
    with _readonly(db) as c:
        from agent_py_agent.agent.local_storage.body_legacy import verified_pre_body_writer

        assert verified_pre_body_writer(SimpleNamespace(execute=c.execute), version) == version
        assert c.in_transaction  # probing the source must not release the caller's snapshot
        assert export._export_source(c, c.execute("SELECT * FROM records").fetchone()) == RAW
        assert c.execute("SELECT value FROM metadata WHERE key=?", (hint,)).fetchone() is None
    result = _step(db)
    assert result["status"] == "switched", result
    with _readonly(Path(result["backup_path"])) as original:
        assert original.execute("SELECT value FROM metadata WHERE key=?", (KEY,)).fetchone()[0] == stamp
        assert original.execute("SELECT value FROM metadata WHERE key=?", (hint,)).fetchone() is None
    with _readonly(db) as c:
        assert c.execute("SELECT value FROM metadata WHERE key=?", (hint,)).fetchone()[0] == version
        assert c.execute("SELECT value FROM metadata WHERE key=?", (KEY,)).fetchone()[0] == stamp
        assert c.execute("SELECT content FROM records_fts WHERE records_fts MATCH 'legacy'").fetchone()[0] == TEXT
        assert c.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert export._export_source(c, c.execute("SELECT * FROM records").fetchone()) == RAW


def test_writer_hint_alone_does_not_classify_unknown_catalog_stamp(tmp_path):
    _, db, _ = _seed(tmp_path, OWNERS[0], "1203", stamp="8" * 64,
                     metadata=(("sqlite_schema_fingerprint_writer_hint", "3.51.0"),))
    with _readonly(db) as c:
        row = c.execute("SELECT * FROM records").fetchone()
        with pytest.raises(body_chunks.BodyReadError, match="LS_BODY_SCHEMA_UNSUPPORTED"):
            body_chunks.read_stored_body(c, row)


@pytest.fixture(scope="module", params=OWNERS)
def native_1117(request, tmp_path_factory):
    # Normal Linux/CI installs need neither this historical interpreter nor an external release export.
    configured = os.getenv("MY_AGENT_B2_LEGACY_EXPORT")
    if not configured or not Path(configured).is_dir():
        pytest.skip("requires MY_AGENT_B2_LEGACY_EXPORT pointing to the exact 1117 source")
    custom = os.getenv("MY_AGENT_B2_LEGACY_PYTHON")
    binary = Path(custom) if custom else Path.home() / (".local/share/uv/python/"
        "cpython-3.14.3+freethreaded-macos-aarch64-none/bin/python3.14t")
    if not binary.is_file():
        pytest.skip("requires native 3.14.3t/SQLite 3.50.4 (set MY_AGENT_B2_LEGACY_PYTHON)")
    source = request.getfixturevalue("old_source")  # validates all tracked package bytes, not just schema.py
    owner = request.param
    sandbox = tmp_path_factory.mktemp("native1117").resolve()
    scratch = sandbox / "system"
    scratch.mkdir(mode=0o700)
    env = dict(PATH=os.defpath, HOME=str(scratch), TMPDIR=str(scratch), PYTHONPATH=str(source))
    facts = {}
    for mode in ("fresh", "existing-empty"):
        base = sandbox / mode
        result = subprocess.run(
            [str(binary), "-B", "-X", "gil=0", str(Path(__file__).parent / "fixtures/ls_1117_native_writer.py"),
             str(source), str(base), owner, mode], cwd=scratch, env={**env, "MY_AGENT_HOME": str(base)},
            capture_output=True, text=True, timeout=120, check=True)
        facts[mode] = base, json.loads(result.stdout)
        assert facts[mode][1]["stamp"] == CASES["1117"]
    return owner, facts


def _native_copy(case, mode, tmp_path):
    owner, seeds = case
    seed, facts = seeds[mode]
    base = tmp_path.resolve() / "copy"
    shutil.copytree(seed, base)
    root = base / "owners" / owner
    db = root / "workspace/runtime/workspaces/fixture/local_store/local.db"
    return base, root, db, facts


_NATIVE_TEXTS = ("cedar needle one", "cedar needle two 中文", "cedar needle three")


def _native_rows(conn, facts):
    return [conn.execute("SELECT * FROM records WHERE id=?", (rid,)).fetchone() for rid in facts["records"]]


def test_native_1117_cold_export_and_shadow_from_old_fts(tmp_path, native_1117):
    _, _, db, facts = _native_copy(native_1117, "existing-empty", tmp_path)
    with _readonly(db) as conn:
        rows = _native_rows(conn, facts)
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
        assert conn.execute("SELECT value FROM metadata WHERE key=?", (KEY,)).fetchone()[0] == CASES["1117"]
        for row, text in zip(rows, _NATIVE_TEXTS, strict=True):
            assert export._export_source(conn, row) == text.encode()
            assert export._export_source(conn, row, size_only=True) == len(text.encode())
        with pytest.raises(ValueError, match="LOCAL_STORE_EXPORT_DATABASE"):
            export.workspace_value(db, conn)  # a valid cold source still is not an enrolled workspace
    # Force the read that matters in this independent copy; the original writer created all three leaves.
    (db.parent / rows[0]["content_path"]).unlink()
    phases = []
    result = shadow.shadow_rebuild_local_store(db, phase_hook=phases.append)
    assert result["status"] == "switched" and phases.count("after_vacuum_into") == 1, result
    for path, vacuum in ((db, 2), (Path(result["backup_path"]), 0)):
        with _readonly(path) as conn:
            assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == vacuum
            assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            assert conn.execute("SELECT value FROM metadata WHERE key=?", (KEY,)).fetchone()[0] == CASES["1117"]
            expected = dict(zip(facts["records"], _NATIVE_TEXTS, strict=True))
            assert dict(conn.execute("SELECT id,content FROM records_fts WHERE records_fts MATCH 'cedar'")) == expected
            assert [export._export_source(conn, row) for row in _native_rows(conn, facts)] == [
                t.encode() for t in _NATIVE_TEXTS]


def test_native_1117_unknown_source_is_refused_and_not_recopied(tmp_path, native_1117, monkeypatch):
    _, _, db, facts = _native_copy(native_1117, "existing-empty", tmp_path)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE metadata SET value=? WHERE key=?", ("8" * 64, KEY))
        # Size-scaled fixture only. Disk space, WAL state, generation, catalog and hash checks stay real.
        conn.execute("CREATE TABLE discarded_native_fixture(x BLOB)")
        conn.execute("INSERT INTO discarded_native_fixture VALUES(zeroblob(131072))")
        conn.execute("DROP TABLE discarded_native_fixture")
    with _readonly(db) as conn:
        row = _native_rows(conn, facts)[0]
        with pytest.raises(body_chunks.BodyReadError, match="LS_BODY_SCHEMA_UNSUPPORTED"):
            export._export_source(conn, row)
    (db.parent / row["content_path"]).unlink()
    phases = []
    original = shadow.shadow_rebuild_local_store
    monkeypatch.setattr(shadow, "shadow_rebuild_local_store",
                        lambda *a, **kw: original(*a, phase_hook=phases.append, **kw))
    monkeypatch.setattr(shadow, "SHADOW_REBUILD_AUTO_MIN_FILE_BYTES", 0)
    reused = []
    for _ in range(4):
        time.sleep(max(0, shadow._load_automatic_state(db)["next_attempt_at"] - time.time()) + 0.002)
        result = shadow.automatic_shadow_rebuild_step(
            db, min_free_page_ratio=0.1, deadline=time.monotonic() + 60, is_idle=lambda: True,
            shadow_owner_quiet_seconds=0, shadow_backoff_initial_seconds=0.01, shadow_backoff_max_seconds=0.01)
        assert result["reason"] == "LS_BODY_SCHEMA_UNSUPPORTED" and not result["performed"], result
        reused.append(bool(result.get("body_block_reused")))
    assert phases.count("after_vacuum_into") == 1 and reused == [False, True, True, True]


def test_native_1117_default_database_opens_without_a_retirement_grant(tmp_path, native_1117):
    from agent_py_agent.agent.conversation.store import ConversationStore
    from agent_py_agent.agent.local_storage import LocalStore
    from agent_py_agent.agent.runtime_db.offline_generation_adoption import (
        adopt_offline_runtime_db_generations,
    )
    from agent_py_agent.agent.user_space.local_store_short_body import retire_owner_short_bodies
    from agent_py_agent.agent.user_space.owner_resolver import (
        owner_identity_from_owner_id,
        resolve_owner_home,
    )

    base, root, db, facts = _native_copy(native_1117, "fresh", tmp_path)
    owner = native_1117[0]
    # A fresh 1117 store is already incremental; do not report that as a completed shadow rebuild.
    assert shadow.shadow_rebuild_local_store(db)["status"] == "already_incremental"
    change = adopt_offline_runtime_db_generations(base)
    assert change["state"] == "completed" and change["activation"]["state"] == "not_required", change
    assert any(row.get("owner") == owner for row in change["owners"])
    store = LocalStore(db)
    home = resolve_owner_home(base, owner_identity_from_owner_id(owner))
    chat = ConversationStore(db.parent.parent / "conversations", compact_root=home.compact_dir)
    assert [(row.message_id, row.content) for row in chat.messages.recent(facts["thread"], limit=8)] == list(
        zip(facts["messages"], _NATIVE_TEXTS, strict=True))
    assert [store.get_record(rid).content for rid in facts["records"]] == list(_NATIVE_TEXTS)
    assert {row.id for row in store.search("cedar", limit=8)} == set(facts["records"])
    # The public component must retain files even after seven days without installation/generation authority.
    now = datetime.fromtimestamp(time.time() + 8 * 86400, timezone.utc)
    assert retire_owner_short_bodies(root, store, now=now) == {"state": "dormant", "reason": "LOCAL_STORE_NOT_ACTIVATED"}
    with _readonly(db) as conn:
        assert [(db.parent / row["content_path"]).read_bytes() for row in _native_rows(conn, facts)] == [
            t.encode() for t in _NATIVE_TEXTS]
