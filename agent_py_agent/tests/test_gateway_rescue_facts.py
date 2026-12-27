"""共享库的独立记录，不能靠重新读请求正文猜出来。"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.gateway_parts import GatewayAskParams, recovery, submit_gateway_ask
from agent_py_agent.agent.gateway_parts.gateway_history_index import GatewayHistoryIndex
from agent_py_agent.agent.gateway_parts.inbox_fairness import track_gateway_inbox_requeue
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import claim_request
from agent_py_agent.agent.gateway_parts.request_worker import wait_for_gateway_response
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.gateway_db_rescue import open_gateway_records
from agent_py_agent.tests import test_deferred_terminal_closeout_drain as drain
from agent_py_agent.tests.test_rdb_w3_runtime_db_salvage import _wipe_a_middle_leaf


@pytest.fixture
def opened(tmp_path):
    root = tmp_path / "owners/local/main/workspace/runtime/services/gateway"
    paths = gateway_paths_from_root(root)
    drain._ensure_gateway_dirs(paths)
    kept_files.close_connections()
    open_gateway_records(root)
    with kept_files.transaction(root) as db:
        db.execute("""WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<4500)
                    INSERT INTO kept_files(family,key,body,mtime_ns,revision)
                    SELECT 'gateway_request_done',printf('older-%05d.json',i),CAST('{"ok":true}' AS BLOB),i,i FROM n""")
    try:
        yield paths
    finally:
        kept_files.close_connections()


def _break_elsewhere(paths):
    db = kept_files.db_path_for_root(paths.root)
    kept_files.close_connections()
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    _wipe_a_middle_leaf(db, "kept_files")
    paths.state.write_text('{"status":"running"}')
    open_gateway_records(paths.root)


def test_original_answer_is_delivered_once_after_damage_elsewhere(opened, tmp_path):
    paths = opened
    agent = drain._make_recovery_agent(tmp_path / "worker")
    request_id, inbox, _ = submit_gateway_ask(paths, params=GatewayAskParams(prompt="请给我原来的答复", save=False))
    claim = claim_request(paths, inbox)
    request = drain._retained(paths, claim)
    assert drain.read_terminal_closeout(paths, request)[1] == drain._response(request_id)
    _break_elsewhere(paths)
    assert drain.read_terminal_closeout(paths, request) is not None
    assert drain.recover_deferred_terminal_closeouts(paths, drain._context(agent)) is None
    assert wait_for_gateway_response(paths, request_id, 0)["response"] == "原终答"
    path = paths.terminal / claim.path.name
    token = read_json_file(path)[drain.TERMINAL_COMMIT_TOKEN]
    assert token and drain.read_terminal_closeout(paths, request) is None
    assert not kept_files.exists(claim.path) and not drain._due_files(paths)
    assert recovery.recover_gateway_processing_requests(paths, agent=agent)["archived"] == 0
    assert read_json_file(path)[drain.TERMINAL_COMMIT_TOKEN] == token


def test_queue_sequence_and_reserved_quota_survive_but_projections_are_rebuilt(opened):
    paths = opened
    request_id, inbox, _ = submit_gateway_ask(paths, params=GatewayAskParams(prompt="配额与排队", save=False))
    assert track_gateway_inbox_requeue(paths, read_json_file(inbox))
    history = GatewayHistoryIndex(paths)
    for rid in ("gwreq-closed", "gwreq-another"):
        kept_files.write(paths.terminal / f"{rid}.json", json.dumps({"id": rid, "terminal_response": drain._response(rid)}).encode())
        history.hold(rid)
    with kept_files.transaction(paths.root) as conn:
        waiting = [tuple(row) for row in conn.execute("SELECT seq,request_id FROM gateway_history_waiting ORDER BY seq")]
        reservation = tuple(conn.execute("SELECT * FROM gateway_inbox_reservations WHERE request_id=?", (request_id,)).fetchone())
        conn.execute("UPDATE gateway_inbox_usage SET active_count=700")
        conn.execute("DELETE FROM gateway_record_lookup")
        conn.execute("INSERT INTO gateway_history_waiting(request_id) VALUES ('../invalid')")
    _break_elsewhere(paths)
    with kept_files.read_connection(paths.root) as conn:
        assert [tuple(row) for row in conn.execute("SELECT seq,request_id FROM gateway_history_waiting ORDER BY seq")] == waiting
        assert [tuple(row) for row in conn.execute("SELECT * FROM gateway_inbox_reservations")] == [reservation]
        assert tuple(conn.execute("SELECT * FROM gateway_inbox_usage").fetchone()) == (reservation[1], 1, reservation[-1])
        assert conn.execute("SELECT 1 FROM gateway_record_lookup WHERE key=?", (inbox.name,)).fetchone()
    history.take()
    with kept_files.read_connection(paths.root) as conn:
        assert not conn.execute("SELECT 1 FROM gateway_history_waiting").fetchone()


def test_kept_independent_work_survives_without_trusting_old_coverage(opened):
    from agent_py_agent.agent.adapter.delivery import GatewayReplyDeliveryStore
    from agent_py_agent.agent.adapter.ingress import GatewayIngressStore
    from agent_py_agent.agent.gateway_parts.runtime_file_retention import _ensure_gw_seg_ready
    from agent_py_agent.agent.owner_activity_index import OwnerActivityIndex, _write_orphan_marks

    root = opened.root
    spool = root / "channel-delivery"
    GatewayIngressStore(spool)._resolve_kept()
    GatewayReplyDeliveryStore(spool).pending_page(limit=5)
    _ensure_gw_seg_ready(opened)
    activity = OwnerActivityIndex(kept_files.db_path_for_root(root))
    owner = ("feishu", "user", "ou_sample")
    activity.note_activity(owner, 500.0)
    activity.note_deadline(owner, "scheduler_due", 700.0, revision=83)
    _write_orphan_marks(root, ["local/main", "providers/feishu/users/ou_sample"])
    kept_files.write(spool / "pending/item.json", b'{"id":"item"}')
    kept_files.write(spool / "ingress/quarantine/bad.json", b'{"id":"bad"}')
    with kept_files.transaction(root) as db:
        db.execute("INSERT OR REPLACE INTO ch_delivery_meta VALUES('retained_pending:item','receipt_key_present')")
        db.execute("INSERT OR REPLACE INTO gw_ingress_meta VALUES('auth_cursor:feishu','ou_sample')")
        db.execute("INSERT OR REPLACE INTO gw_ingress_quarantine VALUES('bad.json',888)")
        db.execute("INSERT INTO gw_seg_cohort VALUES('closed.json',333,1)")
        db.execute("INSERT INTO gw_seg_files(directory,name) VALUES ('requests/terminal','invented.json')")
        db.execute("UPDATE gw_owner_activity SET hard_facts=0,soft_facts=0,facts_checked_at=1000")
    _break_elsewhere(opened)
    with kept_files.read_connection(root) as db:
        assert db.execute("SELECT seq FROM gw_orphan_meta").fetchone()[0] == 2
        assert [tuple(r) for r in db.execute("SELECT * FROM gw_orphan_changes ORDER BY seq")] == [
            ("local/main", 1), ("providers/feishu/users/ou_sample", 2)]
        assert tuple(db.execute("SELECT last_activity_at,next_job_due_at,facts_checked_at FROM gw_owner_activity").fetchone()) == (
            500, 700, None)
        assert db.execute("SELECT revision FROM gw_deadline_revisions").fetchone()[0] == 83
        assert dict(db.execute("SELECT * FROM ch_delivery_meta")) == {"retained_pending:item": "receipt_key_present"}
        assert dict(db.execute("SELECT * FROM gw_ingress_meta")) == {"auth_cursor:feishu": "ou_sample"}
        assert dict(db.execute("SELECT * FROM gw_ingress_quarantine")) == {"bad.json": 888}
        assert tuple(db.execute("SELECT * FROM gw_seg_cohort").fetchone()) == ("closed.json", 333, 1)
        assert db.execute("SELECT 1 FROM gw_seg_files").fetchone() is None
        assert db.execute("SELECT 1 FROM gw_seg_scan").fetchone() is None


@pytest.mark.parametrize(("kind", "folder"), [("terminal", "requests/terminal"), ("receipt", "input_receipts")])
def test_pending_and_quarantined_versions_keep_their_original_state(opened, kind, folder):
    from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex

    root = opened.root
    index = RecoveryPendingIndex(root)
    keys = ("kept", "review", "settled")
    for key in keys:
        path = root / folder / (key + ".json")
        kept_files.write(path, json.dumps({"id": key, "request_id": key}).encode())
    versions = {k: rev for k, rev, _ in index.versions(kind, keys)}
    assert index.quarantine(kind, "kept", versions["kept"], "unreadable")
    assert kept_files.set_pending_cas(root / folder / "settled.json", 0, expected_revision=versions["settled"])
    if kind == "terminal":
        kept_files.write(root / "projection_state/terminal_complete/settled.json", b'{}')
        assert kept_files.set_pending_cas(root / folder / "settled.json", 0, expected_revision=versions["settled"])
    expected = {"kept": 2, "review": 1, "settled": 0}
    assert {k: state for k, _, state in index.versions(kind, keys)} == expected
    _break_elsewhere(opened)
    again = RecoveryPendingIndex(root)
    assert {k: state for k, _, state in again.versions(kind, keys)} == expected
    assert [k for k, _ in again.quarantined_page(kind)] == ["kept"]
    assert again.quarantined_count(kind) == 1


def test_bad_old_revision_and_derived_columns_do_not_hide_a_readable_record(opened):
    from agent_py_agent.agent.owner_activity_index import OwnerActivityIndex

    root = opened.root
    activity = OwnerActivityIndex(kept_files.db_path_for_root(root))
    owner = ("feishu", "user", "ou_timing")
    activity.note_deadline(owner, "scheduler_due", 123.0, revision=7)
    path = root / "input_receipts/keep-me.json"
    kept_files.write(path, b'{"request_id":"keep-me"}')
    with kept_files.transaction(root) as conn:
        conn.execute("UPDATE kept_files SET revision=CAST(x'ff' AS TEXT) WHERE key=?", (path.name,))
        conn.execute("UPDATE gw_owner_activity SET facts_checked_at=CAST(x'fe' AS TEXT)")
        assert conn.execute("SELECT body FROM kept_files WHERE key=?", (path.name,)).fetchone()[0] == b'{"request_id":"keep-me"}'
    _break_elsewhere(opened)
    assert kept_files.read(path) == b'{"request_id":"keep-me"}'
    with kept_files.read_connection(root) as conn:
        assert tuple(conn.execute("SELECT next_job_due_at, facts_checked_at FROM gw_owner_activity").fetchone()) == (123, None)


@pytest.mark.parametrize("n", [4500, 45000])
def test_only_needed_kept_columns_cross_into_python(opened, monkeypatch, n):
    from agent_py_agent.agent.user_space import gateway_db_rescue

    root = opened.root
    path = kept_files.db_path_for_root(root)
    with kept_files.transaction(root) as conn:
        conn.execute("""WITH RECURSIVE n(i) AS (SELECT 4501 WHERE ?>4500 UNION ALL SELECT i+1 FROM n WHERE i<?)
                     INSERT INTO kept_files(family,key,body,mtime_ns,revision)
                     SELECT 'gateway_request_done',printf('older-%05d.json',i),CAST('{}' AS BLOB),i,i FROM n""", (n, n))
    kept_files.close_connections()
    connect, scalars = sqlite3.connect, 0

    def counted(cursor, row):
        nonlocal scalars
        if cursor.description[0][0] == "id":
            scalars += len(row) - 1
        return row

    def traced(*args, **options):
        conn = connect(*args, **options)
        conn.row_factory = counted
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced)
    assert sum(1 for _ in gateway_db_rescue._readable_rows(path, gateway_db_rescue._RescueCounts())) == n
    assert scalars == n * 5


def test_rescue_distinguishes_refusals_from_unverified_pages(opened, caplog, monkeypatch):
    from agent_py_agent.agent.io import sqlite_salvage

    root = opened.root
    with kept_files.transaction(root) as conn:
        conn.executemany("INSERT INTO kept_files(family,key,body,mtime_ns,revision,pending) VALUES (?,?,?,1,1,?)", (
            ("not_a_known_family", "unknown.json", b"{}", 0),
            ("gateway_request_done", "bad-type.json", "bad storage", 0),
            ("gateway_request_done", "broken.json", b"{", 0),
            ("gateway_input_receipt", "state.json", b"{}", 99),
        ))
        conn.execute("INSERT INTO gateway_history_waiting(request_id) VALUES ('../invalid')")
        conn.execute("INSERT INTO gateway_closeout_intents VALUES ('different','attempt',?,123)", (b'{}',))
    monkeypatch.setattr(sqlite_salvage, "_page_edges", lambda conn, schema, table: None)
    _break_elsewhere(opened)
    line, = [r.getMessage() for r in caplog.records if r.getMessage().startswith("GATEWAY_DATABASE_RESCUED ")]
    with kept_files.read_connection(root) as conn:
        restored = conn.execute("SELECT count(*) FROM kept_files").fetchone()[0]
        assert not conn.execute("SELECT 1 FROM gateway_closeout_intents").fetchone()
    assert 0 < restored < 4500
    assert f"records_back={restored} " in line and f"records_seen={restored + 6} " in line
    assert "records_refused=6 " in line and "unreadable_rows=unknown" in line and "未核实" in line
    for reason in ("kept_files.unknown_family", "kept_files.invalid_type", "kept_files.invalid_content",
                   "kept_files.invalid_pending", "gateway_history_waiting.invalid_record", "gateway_closeout_intents.invalid_record"):
        assert reason + "=1" in line


def test_first_adapter_read_rebuilds_from_bodies_without_resending_retained_reply(opened):
    import time

    from agent_py_agent.agent.adapter.delivery import (
        GatewayReplyDeliveryStore,
        PendingGatewayReply,
        _record_key,
    )
    from agent_py_agent.agent.adapter.ingress import (
        INGRESS_PENDING_AUTH,
        GatewayIngressRecord,
        GatewayIngressStore,
    )

    root = opened.root
    spool = root / "channel-delivery"
    ingress = GatewayIngressStore(spool)
    delivery = GatewayReplyDeliveryStore(spool)
    now = time.time()
    ready = GatewayIngressRecord("a" * 64, "feishu", "reader", "room", "msg", "b" * 64, "消息", {},
                                 created_at=now, updated_at=now)
    waiting = GatewayIngressRecord("c" * 64, "feishu", "reader", "room", "auth", "d" * 64, "消息", {},
                                   created_at=now, updated_at=now, state=INGRESS_PENDING_AUTH)
    assert ingress.put_if_absent(ready)[1]
    assert ingress.put_if_absent(waiting, auth_limits=(50, 1000))[1]
    send = PendingGatewayReply("gwreq-send", "feishu", "reader", "msg1", created_at=now)
    retained = PendingGatewayReply("gwreq-hold", "feishu", "reader", "msg2", created_at=now)
    for record in (send, retained):
        assert delivery.put_if_absent(record)[1]
    marker = "retained_pending:" + _record_key(retained.stable_id)
    damaged = "e" * 64
    kept_files.write(spool / "ingress/records" / f"{damaged}.json", b'{}')
    with kept_files.transaction(root) as db:
        db.execute("INSERT INTO ch_delivery_meta VALUES(?, 'receipt_key_present')", (marker,))
        db.execute("UPDATE gw_ingress_auth SET user_id='stale'")
        db.execute("INSERT INTO gw_ingress_auth VALUES(?, 'feishu','other',?)", (damaged, now))
        db.execute("DELETE FROM gw_ingress_lane_heads")
        db.execute("DELETE FROM ch_delivery_pending")
    _break_elsewhere(opened)
    with kept_files.read_connection(root) as db:
        assert [row[0] for row in db.execute("SELECT ingress_id FROM gw_ingress_auth")] == [damaged]
    assert [row.request_id for row in delivery.pending_page(limit=5)[0]] == [send.request_id]
    assert [r.ingress_id for r in ingress.due_lane_heads(now + 1, urgent=False, limit=5)] == [ready.ingress_id]
    assert [r.ingress_id for r in ingress.pending_auth("feishu", "reader", limit=5)] == [waiting.ingress_id]
    with kept_files.read_connection(root) as db:
        assert dict(db.execute("SELECT ingress_id,user_id FROM gw_ingress_auth")) == {
            damaged: "other", waiting.ingress_id: "reader"}
