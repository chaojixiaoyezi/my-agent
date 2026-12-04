"""只验证放大算法与隔离边界。生产兼容性和压力验收另用真实数据。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from scripts.prod_scale_fixture.build import build
from scripts.prod_scale_fixture.snapshot import clone_database


def _json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value) + "\n", encoding="utf-8")


def test_scale_fixture_materializes_joined_historical_rows(tmp_path):
    source = tmp_path / "source"
    owner = source / "owners/local/main"
    owner.mkdir(parents=True)
    runtime = owner / "runtime.db"
    with closing(sqlite3.connect(runtime)) as conn:
        conn.executescript("""
            CREATE TABLE tasks(task_id TEXT PRIMARY KEY, thread_id TEXT, conversation_task_id TEXT);
            CREATE TABLE task_runs(task_run_id TEXT PRIMARY KEY, task_id TEXT REFERENCES tasks, status TEXT);
            CREATE TABLE agent_runs(agent_run_id TEXT PRIMARY KEY, task_run_id TEXT REFERENCES task_runs);
            CREATE TABLE agent_attempts(attempt_id TEXT PRIMARY KEY, agent_run_id TEXT REFERENCES agent_runs);
            CREATE TABLE tool_operations(operation_id TEXT PRIMARY KEY, attempt_id TEXT REFERENCES agent_attempts,
                                         status TEXT, outcome_json TEXT);
            INSERT INTO tasks VALUES ('task-x', 'thread-x', 'task-x');
            INSERT INTO task_runs VALUES ('run-x', 'task-x', 'RUNNING');
            INSERT INTO agent_runs VALUES ('agent-x', 'run-x');
            INSERT INTO agent_attempts VALUES ('attempt-x','agent-x');
            INSERT INTO tool_operations VALUES ('op-x','attempt-x','EXECUTING','{"task_id":"task-x"}');
        """)
    store = owner / "workspace/runtime/workspaces/main/local_store"
    store.mkdir(parents=True)
    with closing(sqlite3.connect(store / "local.db")) as conn:
        conn.executescript("""
            PRAGMA auto_vacuum=0;
            CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO metadata VALUES ('events_db_identity','fixture-source-id');
            CREATE TABLE records(id TEXT PRIMARY KEY, content_path TEXT);
            CREATE TABLE events(seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT UNIQUE,
                                record_id TEXT REFERENCES records);
            CREATE VIRTUAL TABLE records_fts USING fts5(id UNINDEXED, body);
            INSERT INTO records VALUES ('record-x','files/8a/record-x.txt');
            INSERT INTO events(event_id,record_id) VALUES ('event-x','record-x');
            INSERT INTO records_fts VALUES ('record-x','searchable original content');
            CREATE TABLE maintenance_fts_delta(seq INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, rid INTEGER);
            CREATE TABLE maintenance_fts_delta_pending(rid INTEGER PRIMARY KEY, seq INTEGER NOT NULL);
            CREATE TRIGGER clear_pending AFTER DELETE ON maintenance_fts_delta
              BEGIN DELETE FROM maintenance_fts_delta_pending WHERE rid=OLD.rid AND seq=OLD.seq; END;
            CREATE TRIGGER add_pending AFTER INSERT ON maintenance_fts_delta
              BEGIN INSERT INTO maintenance_fts_delta_pending VALUES(NEW.rid,NEW.seq); END;
            INSERT INTO maintenance_fts_delta(job_id,rid) VALUES('job',1);
            CREATE TABLE ballast(content BLOB);
            INSERT INTO ballast VALUES (zeroblob(163840));
            DROP TABLE ballast;
        """)
    _json(store / "events-daily/2026-12-01.jsonl", {"event_id": "event-x", "record_id": "record-x", "event_type": "add", "created_at": 1796083200})
    (store / "files/8a").mkdir(parents=True)
    (store / "files/8a/record-x.txt").write_bytes(b"searchable original content")
    _json(owner / "conversations/messages/thread-x.jsonl", {"thread_id": "thread-x", "task_id": "task-x", "message_id": "msg-x", "role": "user"})
    _json(owner / "tasks/2026-12-01/task-x/work/state.json", {"task_id": "task-x", "status": "running"})
    _json(owner / "runs/2026-12-01/run-x/work/state.json", {"task_id": "task-x", "run_id": "run-x", "status": "done"})
    _json(owner / "data/scheduler/store.json", {
        "jobs": {"job-x": {"job_id": "job-x", "status": "enabled", "next_run_at": 1}},
        "runs": {"run-x": {"run_id": "run-x", "job_id": "job-x", "status": "waiting"}},
    })
    _json(owner / "data/scheduler/history.jsonl", {"job_id": "job-x", "run_id": "other-run", "status": "done"})
    _json(owner / "data/scheduler/store.preimage.json", {
        "jobs": {"job-old": {"job_id": "job-old", "status": "enabled"}}, "runs": {},
    })
    gateway = owner / "workspace/runtime/services/gateway"
    _json(gateway / "input_receipts/request-x.json", {
        "request_id": "request-x", "target_turn_id": "turn-x", "state": "queued", "access_token": "omit",
        "schema_version": "gateway_input_receipt.v2", "client_input_digest": "digest",

    })
    _json(gateway / "responses/request-x.json", {"id": "request-x", "task_id": "task-x", "status": "done"})
    (source / "secrets").mkdir()
    (source / "secrets/ignored").write_text("omit")
    (owner / "tasks/2026-12-01/task-x/secret.json").write_text("omit")
    (owner / "tasks/2026-12-01/task-x/escape").symlink_to(source / "secrets/ignored")
    original_hash = hashlib.sha256(runtime.read_bytes()).digest()

    output = tmp_path / "output"
    report = build(source, output, 2, portable=True, allow_partial=False, log=lambda _: None)
    assert report["missing_families"] == []
    assert report["dual_owner_source_coverage"] is False
    assert report["overall_source_coverage"] == "incomplete"
    assert report["owner_coverage"]["owners/local/main"]["missing_families"] == []
    assert hashlib.sha256(runtime.read_bytes()).digest() == original_hash
    scaled_owner = output / owner.relative_to(source)
    scaled_store = output / store.relative_to(source)
    scaled_gateway = output / gateway.relative_to(source)
    assert not (output / "secrets").exists()
    assert not list(output.rglob("secret.json"))
    assert not list(output.rglob("escape"))
    for connection_path in (scaled_owner / "runtime.db", scaled_store / "local.db"):
        with closing(sqlite3.connect(connection_path)) as conn:
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    with closing(sqlite3.connect(scaled_owner / "runtime.db")) as conn:
        assert conn.execute("SELECT status FROM task_runs").fetchall() == [("cancelled",), ("cancelled",)]
        assert conn.execute("SELECT status FROM tool_operations").fetchall() == [("UNKNOWN",), ("UNKNOWN",)]
        outcome = conn.execute("SELECT outcome_json FROM tool_operations WHERE operation_id='op-x-scale2'").fetchone()[0]
        assert json.loads(outcome)["task_id"] == "task-x-scale2"
    with closing(sqlite3.connect(scaled_store / "local.db")) as conn:
        paths = conn.execute("SELECT content_path FROM records").fetchall()
        new_bucket = hashlib.sha256(b"record-x-scale2").hexdigest()[:2]
        assert (f"files/{new_bucket}/record-x-scale2.txt",) in paths
        pending = conn.execute(
            "SELECT p.rid,p.seq FROM maintenance_fts_delta_pending p "
            "JOIN maintenance_fts_delta d ON d.seq=p.seq AND d.rid=p.rid ORDER BY p.seq",
        ).fetchall()
        assert len(pending) == 2
        rid, seq = pending[1]
        conn.execute("DELETE FROM maintenance_fts_delta WHERE seq=?", (seq,))
        assert conn.execute("SELECT 1 FROM maintenance_fts_delta_pending WHERE rid=?", (rid,)).fetchone() is None
        conn.execute("INSERT INTO maintenance_fts_delta(job_id,rid) VALUES('job',?)", (rid,))
        assert conn.execute("SELECT seq FROM maintenance_fts_delta_pending WHERE rid=?", (rid,)).fetchone()[0] > seq
        assert all((scaled_store / path).read_text() == "searchable original content" for (path,) in paths)
        assert conn.execute("SELECT count(*) FROM records_fts WHERE records_fts MATCH 'searchable'").fetchone() == (2,)
    local_report = report["expansion"][str((store / "local.db").relative_to(source))]
    assert local_report["geometry"]["auto_vacuum"] == 0
    assert local_report["geometry"]["freelist_pages"] >= 2 * local_report["source_geometry"]["freelist_pages"]
    assert len((scaled_store / "events-daily/2026-12-01.jsonl").read_text().splitlines()) == 2
    proof = json.loads((scaled_store / "events-daily/2026-12-01.manifest.json").read_bytes())
    assert proof["db_identity"] == "fixture-source-id"
    assert proof["last_event_id"] == "event-x-scale2"
    tasks = scaled_owner / "tasks/2026-12-01/task-x-scale2/work/state.json"
    assert json.loads(tasks.read_bytes()) == {"task_id": "task-x-scale2", "status": "cancelled"}
    history = scaled_owner / "data/scheduler/history.jsonl"
    historical_rows = [json.loads(line) for line in history.read_text().splitlines()]
    assert len(historical_rows) == 4
    scheduler = json.loads((scaled_owner / "data/scheduler/store.json").read_bytes())
    assert scheduler["jobs"]["job-x-scale2"]["status"] == "paused"
    assert scheduler["runs"] == {}
    canceled = next(item for item in historical_rows if item["run_id"] == "run-x-scale2")
    assert canceled["job_id"] == "job-x-scale2"
    assert canceled["status"] == "cancelled"
    preimage = json.loads((history.parent / "store.preimage.json").read_bytes())
    assert preimage["jobs"]["job-old-scale2"]["status"] == "paused"
    assert preimage["runs"] == {}
    receipt = json.loads((scaled_gateway / "input_receipts/request-x-scale2.json").read_bytes())
    assert receipt["state"] == "terminal_unknown"
    assert "access_token" not in receipt
    assert len(list((scaled_gateway / "input_receipts/by_turn").glob("*/*.json"))) == 2
    replay = json.loads((scaled_gateway / "responses/request-x-scale2.json").read_bytes())
    assert replay == {"id": "request-x-scale2", "task_id": "task-x-scale2", "status": "done"}


def test_clone_database_preserves_committed_wal_without_touching_source(tmp_path):
    source = tmp_path / "source.sqlite3"
    target = tmp_path / "target.sqlite3"
    with closing(sqlite3.connect(source)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE records (id INTEGER PRIMARY KEY)")
        writer.execute("INSERT INTO records VALUES (1)")
        writer.commit()
        source_wal = source.with_name(source.name + "-wal")
        initial = source.read_bytes(), source_wal.read_bytes()
        clone_database(source, target, portable=True)
        assert not target.with_name(target.name + "-shm").exists()
        with closing(sqlite3.connect(target)) as clone:
            assert clone.execute("SELECT id FROM records").fetchall() == [(1,)]
        assert (source.read_bytes(), source_wal.read_bytes()) == initial


def test_build_rejects_existing_destination_and_unsafe_source(tmp_path):
    source, destination = tmp_path / "source", tmp_path / "dest"
    source.mkdir()
    destination.mkdir()
    with pytest.raises(FileExistsError):
        build(source, destination, 2, portable=True, allow_partial=True)
    with pytest.raises(ValueError, match="不相交"):
        build(source, source / "child", 2, portable=True, allow_partial=True)
    alias = tmp_path / "alias"
    alias.symlink_to(source, target_is_directory=True)
    with pytest.raises(OSError):
        build(alias, tmp_path / "new", 2, portable=True, allow_partial=True)
    assert not (tmp_path / "new").exists()


def test_segmented_transcript_is_reindexed_under_new_thread_identity(tmp_path):
    from agent_py_agent.agent.conversation.message_scan import (
        TranscriptReader,
        _save_transcript_segment,
        _transcript_frontier,
        _transcript_rotation_id,
        cold_message_lookup,
    )
    from agent_py_agent.agent.conversation.store_io import ImmutableJsonIndex
    from scripts.prod_scale_fixture.remap import Remap
    from scripts.prod_scale_fixture.transcripts import scale_segmented_transcript

    origin = tmp_path / "source/messages"
    output = tmp_path / "target/messages"
    origin.mkdir(parents=True)
    source = origin / "thread-x.jsonl"
    target = output / "thread-x-scale2.jsonl"
    row = {"thread_id": "thread-x", "message_id": "cold", "role": "user", "content": "record"}
    _json(source, row | {"message_id": "hot"})
    manifest = {
        "thread_id": "thread-x", "schema": "conversation_transcript_segments.v1",
        "generation": 1, "index": None, "segment_count": 0, "cold_message_count": 0,
        "chain_sha256": hashlib.sha256(b"").hexdigest(),
    }
    cold = json.dumps(row).encode() + b"\n"
    _save_transcript_segment(source, manifest, ImmutableJsonIndex(origin, ("archive", "thread-x", "index")), 0, cold)
    manifest["hot_base"] = len(cold)
    with source.open("rb") as handle:
        manifest["hot_frontier"] = _transcript_frontier(handle, source.stat().st_size)
    manifest["rotation_id"] = _transcript_rotation_id(manifest)
    _json(source.with_suffix(".manifest.json"), manifest)

    report = scale_segmented_transcript(source, target, 1, Remap(tmp_path / "source", tmp_path / "target"))
    assert report == {"cold_rows": 1, "hot_rows": 1, "segments": 1}
    with TranscriptReader(target, root=output) as reader:
        assert json.loads(reader.readline())["message_id"] == "cold-scale2"
        assert json.loads(reader.readline())["message_id"] == "hot-scale2"
    entry, position = cold_message_lookup(target, "id:cold-scale2")
    assert entry.thread_id == "thread-x-scale2"
    assert position["offset"] == 0


def test_owner_coverage_ignores_other_owner_and_projection_only(tmp_path):
    source = tmp_path / "source"
    main = "owners/local/main"
    feishu = "owners/providers/feishu/users/replay"
    (source / main / "data").mkdir(parents=True)
    (source / feishu).mkdir(parents=True)
    with closing(sqlite3.connect(source / main / "data/runtime.db")) as db:
        db.executescript("CREATE TABLE tool_operations(operation_id TEXT PRIMARY KEY);"
                         "INSERT INTO tool_operations VALUES('op')")
    with closing(sqlite3.connect(source / feishu / "runtime.db")) as db:
        db.executescript("CREATE TABLE metadata(key TEXT PRIMARY KEY); INSERT INTO metadata VALUES('schema');")
    _json(source / feishu / "input_receipts/by_turn/hash/123.json", {"request_id": "receipt"})
    _json(source / feishu / "conversations/channel_bindings.json", {"projection": True})
    _json(source / feishu / "runs/log-only.json", {"id": "log"})
    report = build(source, tmp_path / "out", 2, portable=True, allow_partial=True,
                   owners=(main, feishu), required_owners=(feishu,), log=lambda _: None)
    assert report["expansion"][f"{main}/data/runtime.db"]["owner"] == main
    assert "runtime.db" not in report["owner_coverage"][main]["missing_families"]
    assert {"runtime.db", "input_receipts", "conversations", "runs"} <= set(
        report["owner_coverage"][feishu]["missing_families"],
    )
    assert not report["dual_owner_source_coverage"]


def test_one_x_preserves_source_state_separately_from_execution_fixture(tmp_path):
    source, raw, sanitized = (tmp_path / name for name in ("source", "raw", "sanitized"))
    store = "data/scheduler/store.json"
    active = {"jobs": {"job": {"job_id": "job", "status": "enabled", "next_run_at": 1}}, "runs": {}}
    _json(source / store, active)
    original = build(source, raw, 1, portable=True, allow_partial=True, log=lambda _: None)
    execution = build(source, sanitized, 1, portable=True, allow_partial=True,
                      sanitized_execution=True, log=lambda _: None)
    assert original["execution_safe"] is False
    assert (raw / store).read_bytes() == (source / store).read_bytes()
    assert execution["execution_safe"] is True
    assert json.loads((sanitized / store).read_bytes())["jobs"]["job"]["status"] == "paused"


def test_content_addressed_tool_blob_is_never_reserialized(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    data = b'{"output":"sample"}'
    digest = hashlib.sha256(data).hexdigest()
    with closing(sqlite3.connect(source / "runtime.db")) as db:
        db.executescript("CREATE TABLE tool_operation_result_blobs(operation_id TEXT PRIMARY KEY,"
                         "blob_ref TEXT NOT NULL, bytes INTEGER NOT NULL);")
        db.execute("INSERT INTO tool_operation_result_blobs VALUES ('op',?,?)", (f"sha256:{digest}", len(data)))
        db.commit()
    file = Path("data/tool_operation_results") / digest[:2] / (digest + ".json")
    (source / file).parent.mkdir(parents=True)
    (source / file).write_bytes(data)
    output = tmp_path / "fixture"
    result = build(source, output, 2, portable=True, allow_partial=True, log=lambda _: None)
    assert (output / file).read_bytes() == data
    assert result["expansion"]["runtime.db"]["blob_refs"] == {"verified": 1, "missing_or_invalid": 0}


def test_protected_authority_is_proven_only_from_original_snapshot(tmp_path, capsys):
    source = tmp_path / "source"
    owner = source / "owners/local/main"
    thread = owner / "conversations/threads/thread-a.json"
    ledger = owner / "compact/conversations/thread-a.jsonl"
    summary = "private compact summary"
    sha = hashlib.sha256(summary.encode()).hexdigest()
    _json(thread, {"thread_id": "thread-a", "compact_checkpoint_id": "head-two",
                   "compact_generation": 2, "summary": summary, "compacted_through_byte_offset": 25})
    _json(ledger, {"schema": "conversation_compact_checkpoint.v2", "thread_id": "thread-a",
                   "checkpoint_id": "head-one", "generation": 1, "summary": summary, "summary_sha256": sha})
    with ledger.open("a", encoding="utf-8") as out:
        out.write(json.dumps({"schema": "conversation_compact_checkpoint.v2", "thread_id": "thread-a",
                              "checkpoint_id": "head-two", "previous_checkpoint_id": "head-one",
                              "generation": 2, "summary": summary, "summary_sha256": sha}) + "\n")
    for file in ("memory/long_term/example.md", "memory_archive/2026/example.md", "memory.md"):
        protected_path = owner / file
        protected_path.parent.mkdir(parents=True, exist_ok=True)
        protected_path.write_text("private memory", encoding="utf-8")

    preserved_root = tmp_path / "preserved"
    archived = build(source, preserved_root, 1, portable=True, allow_partial=True)
    archived_owner = preserved_root / owner.relative_to(source)
    archived_report = archived["protected_authority"]["owners/local/main"]
    assert archived_report["compact"]["verified_heads"] == 1
    assert archived_report["compact"]["verified_chain_rows"] == 2
    for file in ("memory/long_term/example.md", "memory_archive/2026/example.md", "memory.md"):
        assert (archived_owner / file).read_bytes() == (owner / file).read_bytes()
    assert (archived_owner / ledger.relative_to(owner)).read_bytes() == ledger.read_bytes()
    assert (archived_owner / thread.relative_to(owner)).read_bytes() == thread.read_bytes()
    assert not archived["execution_safe"]

    scaled_root = tmp_path / "scaled"
    scaled = build(source, scaled_root, 2, portable=True, allow_partial=True)
    scaled_owner = scaled_root / owner.relative_to(source)
    for blocked in ("compact", "memory", "memory_archive", "memory.md"):
        assert not (scaled_owner / blocked).exists()
    coverage = scaled["owner_coverage"]["owners/local/main"]["compact_checkpoint_coverage"]
    assert coverage["verified_heads"] == 1
    assert coverage["replica_authority"].startswith("blocked_")
    for name in ("thread-a.json", "thread-a-scale2.json"):
        rewritten = json.loads((scaled_owner / "conversations/threads" / name).read_bytes())
        assert not rewritten.get("compact_checkpoint_id")
        assert not rewritten.get("compact_generation")
        assert not rewritten.get("summary")
    shown = capsys.readouterr().out
    assert "private memory" not in shown
    assert "private compact summary" not in shown
    assert sha not in shown


def test_capture_entry_budget_refuses_publication(tmp_path):
    source = tmp_path / "source"
    _json(source / "memory/long_term/example.json", {"content": "protected"})
    with pytest.raises(ValueError, match="FIXTURE_SCAN_BUDGET_EXCEEDED"):
        build(source, tmp_path / "output", 1, portable=True, allow_partial=True, max_tree_entries=1)
    assert not (tmp_path / "output").exists()


def test_sealed_shards_resume_without_recapturing_completed_paths(tmp_path, monkeypatch):
    from scripts.prod_scale_fixture import build as builder

    source = tmp_path / "source"
    files = ["tasks/day-a/first.json", "tasks/day-b/second.json", "runs/day-c/third.json"]
    for number, name in enumerate(files):
        _json(source / name, {"number": number})
    plan = tmp_path / "plan.json"
    _json(plan, {"schema": "prod_scale_sealed_shards.v1", "source": str(source),
                 "seal": "isolated-test", "shards": ["tasks/day-a", "tasks/day-b", "runs/day-c"]})
    output = tmp_path / "published"
    actual_clone = builder.clone_tree
    visits = []

    def trace(src, *args, **kwargs):
        visits.append(src.relative_to(source).as_posix())
        return actual_clone(src, *args, **kwargs)

    monkeypatch.setattr(builder, "clone_tree", trace)
    options = dict(owners=(".",), portable=True, allow_partial=False, max_tree_entries=2,
                   shards_per_pass=1, log=lambda _: None)
    first = builder.capture_sealed_shards(source, output, plan, **options)
    assert first == {"status": "in_progress", "committed_shards": 1, "total_shards": 3, "next_shard_index": 2}
    assert not output.exists()
    assert builder.capture_sealed_shards(source, output, plan, **options)["committed_shards"] == 2
    assert not output.exists()
    assert builder.capture_sealed_shards(source, output, plan, **options)["status"] == "published"
    assert visits == ["runs/day-c", "tasks/day-a", "tasks/day-b"]
    for name in files:
        assert (output / name).read_bytes() == (source / name).read_bytes()


def test_sealed_shards_refuse_generation_change_and_incomplete_partition(tmp_path):
    from scripts.prod_scale_fixture.build import capture_sealed_shards

    source = tmp_path / "source"
    for day in ("day-a", "day-b"):
        _json(source / f"tasks/{day}/body.json", {"day": day})
    plan, output = tmp_path / "plan.json", tmp_path / "published"
    data = {"schema": "prod_scale_sealed_shards.v1", "source": str(source), "seal": "isolated-test"}
    options = dict(owners=(".",), portable=True, allow_partial=False, max_tree_entries=10,
                   shards_per_pass=1, log=lambda _: None)
    _json(plan, data | {"shards": ["tasks/day-a"]})
    with pytest.raises(ValueError, match="SEALED_PLAN_PARTITION_INCOMPLETE"):
        capture_sealed_shards(source, output, plan, **options)
    _json(plan, data | {"shards": ["tasks/day-a", "tasks/day-b"]})
    assert capture_sealed_shards(source, output, plan, **options)["status"] == "in_progress"
    _json(source / "tasks/day-b/late.json", {"late": True})
    with pytest.raises(ValueError, match="SEALED_SOURCE_CHANGED"):
        capture_sealed_shards(source, output, plan, **options)
    assert not output.exists()


def test_sealed_shards_recover_interrupted_assembly(tmp_path, monkeypatch):
    from scripts.prod_scale_fixture import build as builder

    source = tmp_path / "source"
    for day in ("day-a", "day-b"):
        _json(source / f"tasks/{day}/state.json", {"day": day})
    plan, output = tmp_path / "plan.json", tmp_path / "published"
    _json(plan, {"schema": "prod_scale_sealed_shards.v1", "source": str(source),
                 "seal": "isolated-test", "shards": ["tasks/day-a", "tasks/day-b"]})
    options = dict(owners=(".",), portable=True, allow_partial=False, max_tree_entries=2,
                   shards_per_pass=1, log=lambda _: None)
    assert builder.capture_sealed_shards(source, output, plan, **options)["status"] == "in_progress"
    rename = builder.os.rename

    def interrupt(src, dst, *args, **kwargs):
        if Path(dst).name == "day-b":
            raise InterruptedError("assembly interrupted")
        return rename(src, dst, *args, **kwargs)

    with monkeypatch.context() as reversible:
        reversible.setattr(builder.os, "rename", interrupt)
        with pytest.raises(InterruptedError):
            builder.capture_sealed_shards(source, output, plan, **options)
    assert not output.exists()
    report = builder.capture_sealed_shards(source, output, plan, **options)
    assert report["status"] == "published"
    assert (output / "tasks/day-a/state.json").is_file()
    assert (output / "tasks/day-b/state.json").is_file()


def test_capture_local_db_before_body_and_reject_concurrent_db_change(tmp_path, monkeypatch):
    from scripts.prod_scale_fixture import build as builder

    source = tmp_path / "source"
    root = source / "local_store"
    root.mkdir(parents=True)
    db = root / "local.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript("CREATE TABLE records(id TEXT PRIMARY KEY); INSERT INTO records VALUES('initial');")
    _json(root / "files/one.json", {"body": "original"})
    actual_clone = builder.clone_tree

    def mutate_after_body_capture(*args, **kwargs):
        captured = actual_clone(*args, **kwargs)
        assert (args[1].parent / "local.db").is_file()
        with closing(sqlite3.connect(db)) as writer:
            writer.execute("INSERT INTO records VALUES('new')")
            writer.commit()
        return captured

    monkeypatch.setattr(builder, "clone_tree", mutate_after_body_capture)
    output = tmp_path / "output"
    with pytest.raises(ValueError, match="LOCAL_STORE_CAPTURE_CHANGED"):
        builder.build(source, output, 2, portable=True, allow_partial=True, log=lambda _: None)
    assert not output.exists()


@pytest.mark.parametrize("phase", ["copy", "verify"])
def test_scaled_fts_adopts_clone_inode_and_can_resume_native_job(tmp_path, phase):
    from agent_py_agent.agent.local_storage.store import LocalStore

    source = tmp_path / "source"
    db = source / "local_store/local.db"
    store = LocalStore(db)
    for identifier in ("one", "two", "three"):
        store.upsert_record(source_type="memory", source_id=identifier, record_id=identifier,
                            title=identifier, content=f"searchable {identifier}")
    store.rebuild_fts_step(max_rows=1, max_ms=1000, start_new=True)
    for _ in range(15):
        with store._connection() as conn:
            old = dict(conn.execute("SELECT * FROM maintenance_fts_job").fetchone())
        if old["phase"] == phase:
            break
        store.rebuild_fts_step(max_rows=1, max_ms=1000)
    assert old["phase"] == phase
    output = tmp_path / "output"
    result = build(source, output, 2, portable=True, allow_partial=True, log=lambda _: None)
    details = result["expansion"]["local_store/local.db"]["fts_job"]
    assert details["copied_documents"] == 2 * old["copied"]
    assert details["resume_phase"] == ("delta" if phase == "verify" else "copy")
    reopened = LocalStore(output / "local_store/local.db")
    with reopened._connection() as conn:
        cloned = dict(conn.execute("SELECT * FROM maintenance_fts_job").fetchone())
        assert cloned["job_id"] == old["job_id"]
        assert cloned["ack"] == old["ack"]
        info = reopened.db_path.stat()
        assert json.loads(cloned["identity"]) == [info.st_dev, info.st_ino]
        assert cloned["cursor"] == old["cursor"]
    for _ in range(40):
        outcome = reopened.rebuild_fts_step(max_rows=4, max_ms=1000)
        if outcome["status"] == "complete":
            break
    assert outcome["status"] == "complete"
    with reopened._connection() as conn:
        assert conn.execute("SELECT count(*) FROM records_fts WHERE records_fts MATCH 'searchable'").fetchone()[0] == 6


def test_scheduler_fixture_uses_native_terminal_parser_and_preserves_raw_preimage(tmp_path):
    from agent_py_agent.agent.scheduler.repository import _SchedulerRecordParsing

    source = tmp_path / "source"
    scheduler = source / "data/scheduler"
    owner = {"id": "local/main"}
    actual_job = {"job_id": "job_example", "status": "enabled"}
    run = {"schema_version": "scheduler_run.v1", "owner": owner, "run_id": "srun_example",
           "job_id": "job_example", "status": "waiting"}
    store = {"jobs": {"job_example": actual_job}, "runs": {"srun_example": run}}
    _json(scheduler / "store.json", store)
    _json(scheduler / "store.preimage.json", store)
    _json(scheduler / "history.jsonl", run | {"status": "done"})
    parser = _SchedulerRecordParsing()
    parser.owner = owner
    assert parser._parse_run(run)[1] == ""

    original = tmp_path / "original"
    build(source, original, 1, portable=True, allow_partial=True, log=lambda _: None)
    assert (original / "data/scheduler/store.preimage.json").read_bytes() == (
        scheduler / "store.preimage.json"
    ).read_bytes()

    target = tmp_path / "scaled"
    result = build(source, target, 2, portable=True, allow_partial=True, log=lambda _: None)
    scaled = target / "data/scheduler"
    assert json.loads((scaled / "store.json").read_bytes())["runs"] == {}
    rows = [json.loads(line) for line in (scaled / "history.jsonl").read_text().splitlines()]
    assert len(rows) == 2
    assert all(parser._parse_run(row, terminal=True)[1] == "" for row in rows)
    record = result["expansion"]["data/scheduler"]["scheduler_store"]
    assert record["historical_runs_added"] == 0
    assert record["historical_runs_already_present"] == 2


def test_localstore_routing_manifest_stays_single_and_exact(tmp_path):
    from hashlib import sha256

    from agent_py_agent.agent.common.sharded_dir_routing import (
        ROUTING_MANIFEST_NAME,
        read_routing_state,
    )
    from scripts.prod_scale_fixture.files import scale_tree
    from scripts.prod_scale_fixture.remap import Remap

    source, target = tmp_path / "source", tmp_path / "target"
    bucket = sha256(b"record").hexdigest()[:2]
    (source / bucket).mkdir(parents=True)
    (source / bucket / "record.txt").write_bytes(b"body")
    raw = b'{"schema":"sharded_dir_routing.v1","version":2,"strategy":"hash_prefix_2","legacy_flat_empty":true,"marked_empty_at":1}\n'
    (source / ROUTING_MANIFEST_NAME).write_bytes(raw)
    metrics = scale_tree(source, target, "files", 2, Remap(source, target), portable=True)
    assert metrics["files"] == 3
    assert (target / ROUTING_MANIFEST_NAME).read_bytes() == raw
    assert read_routing_state(target)["legacy_flat_empty"] is True
    scaled_bucket = sha256(b"record-scale2").hexdigest()[:2]
    assert (target / scaled_bucket / "record-scale2.txt").read_bytes() == b"body"


def test_localstore_body_proof_streams_multiple_sql_pages(tmp_path):
    from scripts.prod_scale_fixture.build import _local_body_coverage
    from scripts.prod_scale_fixture.remap import Remap

    (tmp_path / "files").mkdir()
    (tmp_path / "files/body").write_bytes(b"body")
    db = tmp_path / "local.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE records(content_path TEXT)")
        conn.executemany("INSERT INTO records VALUES(?)", [("files/body",)] * 2050)
        conn.commit()
    mapper = Remap(tmp_path, tmp_path)
    assert _local_body_coverage(db, tmp_path, mapper, original=False, expected_rows=2050) == {
        "managed": 2050, "present": 2050, "unmanaged": 0,
    }
    with pytest.raises(ValueError, match="LOCAL_STORE_BODY_COVERAGE_CHANGED"):
        _local_body_coverage(db, tmp_path, mapper, original=False, expected_rows=2049)
