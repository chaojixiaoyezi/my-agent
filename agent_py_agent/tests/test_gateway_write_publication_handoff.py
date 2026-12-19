"""网关正常写文件：已领取的连接在发布证明时不排到同户后台建连之后。"""

import json
import sqlite3
import threading
from contextlib import closing

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.gateway_parts import read_json_file, request_worker
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.runtime_db import managed_operation_store, recovery_guard
from agent_py_agent.tests.test_decisive_gateway_stop_restart import _ask, _owner_agent, http
from agent_py_agent.tests.test_gateway_restart_writes import _Append


def _write_turn(tmp_path, monkeypatch, channel):
    monkeypatch.setattr(http, "post_json", _Append(["A"]))
    agent = _owner_agent(tmp_path, channel)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    _, pending, _ = _ask(paths, agent, channel, "向 fixture.txt 追加 A。")
    claim = claim_request(paths, pending)
    assert claim is not None
    assert request_worker._process_claimed_gateway_request_path(agent, paths, claim.path, "fixture", claim=claim)
    return read_json_file(paths.terminal / claim.path.name)["terminal_response"]


@pytest.mark.parametrize("channel", ["tui", "feishu"])
def test_write_publishes_on_claim_connection_while_generation_gate_is_occupied(tmp_path, monkeypatch, channel):
    original = managed_operation_store.record_publication
    observed = []

    def overlapping_publication(store, record, target, installed):
        db = store._repo.db_path
        take = json_io.path_thread_lock
        gate = take(db.with_name(db.name + ".generation.lock"))
        writer = threading.get_ident()
        handoffs = 0
        check = json_io.check_io_deadline

        def handoff(path):
            nonlocal handoffs
            actual = take(path)
            if actual is gate and threading.get_ident() == writer and handoffs == 0:
                # 旧写口需要同一门时让后台交接；新写口则在后台仍持门时完成。
                handoffs += 1
                gate.lock.release()
            return actual

        def during_background_open(deadline):
            check(deadline)
            if threading.get_ident() != writer:
                return
            assert gate.locked()
            with monkeypatch.context() as foreground:
                foreground.setattr(json_io, "check_io_deadline", check)
                foreground.setattr(json_io, "path_thread_lock", handoff)
                try:
                    original(store, record, target, installed)
                finally:
                    if handoffs:
                        gate.lock.acquire()  # 把临界区还给原后台读者，由它正常释放

        with monkeypatch.context() as background:
            background.setattr(json_io, "check_io_deadline", during_background_open)
            with recovery_guard.runtime_db_generation_guard(db, readonly_existing=True):
                pass
        # 独立读者在 handler 返回前看到的是已提交的证明，不是复用连接中尚未提交的行。
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as reader:
            row, = reader.execute("SELECT outcome_json FROM tool_operations WHERE operation_id=?", (record.operation_id,))
        proof = json.loads(row[0])["atomic_publication"]
        assert proof["path"] == str(target) and proof["stamp"] == managed_operation_store.publication_stamp(installed)
        assert target.read_text() == "A\n"
        observed.append(handoffs)

    monkeypatch.setattr(managed_operation_store, "record_publication", overlapping_publication)
    assert _write_turn(tmp_path, monkeypatch, channel)["ok"]
    assert observed == [0]


def test_publication_commit_failure_is_returned_and_proof_is_rolled_back(tmp_path, monkeypatch):
    original = managed_operation_store.record_publication
    observed = []

    def fail_commit(store, record, target, installed):
        # 真 SQLite 外键在 COMMIT 而非 UPDATE 时报错，另一个连接读到的旧行必须仍无发布证明。
        with closing(sqlite3.connect(store._repo.db_path)) as witness:
            witness.executescript("""
                CREATE TABLE fixture_parent(id INTEGER PRIMARY KEY);
                CREATE TABLE fixture_child(id INTEGER REFERENCES fixture_parent(id) DEFERRABLE INITIALLY DEFERRED);
                CREATE TRIGGER fixture_publication_failure AFTER UPDATE OF outcome_json ON tool_operations
                WHEN json_type(NEW.outcome_json, '$.atomic_publication') = 'object'
                BEGIN INSERT INTO fixture_child VALUES(1); END;
            """)
            with pytest.raises(sqlite3.IntegrityError) as failure:
                original(store, record, target, installed)
            proof, = witness.execute(
                "SELECT json_type(outcome_json, '$.atomic_publication') FROM tool_operations WHERE operation_id=?",
                (record.operation_id,),
            ).fetchone()
            observed.append((failure.value.sqlite_errorname, proof, witness.execute("SELECT count(*) FROM fixture_child").fetchone()[0]))
        raise failure.value

    monkeypatch.setattr(managed_operation_store, "record_publication", fail_commit)
    _write_turn(tmp_path, monkeypatch, "tui")
    assert observed == [("SQLITE_CONSTRAINT_FOREIGNKEY", None, 0)]
