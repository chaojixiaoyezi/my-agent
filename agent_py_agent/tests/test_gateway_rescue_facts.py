"""共享库的独立记录，不能靠重新读请求正文猜出来。"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing

import pytest

from agent_py_agent.agent.gateway_parts import GatewayAskParams, recovery, submit_gateway_ask
from agent_py_agent.agent.gateway_parts.gateway_history_index import GatewayHistoryIndex
from agent_py_agent.agent.gateway_parts.inbox_fairness import track_gateway_inbox_requeue
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import claim_request
from agent_py_agent.agent.gateway_parts.request_worker import wait_for_gateway_response
from agent_py_agent.agent.user_space import gateway_db_rescue, kept_files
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
    if kind == "terminal":
        expected["settled"] = 1  # 空凭据无法确认终答的两份展示，收据仍按原决定。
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


# 在坏件已移开、新库已有写入的边界模拟重启。
def _start_replacement(paths):
    db = kept_files.db_path_for_root(paths.root)
    pending = db.with_name(db.name + ".damaged-pending")
    kept_files.close_connections()
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    _wipe_a_middle_leaf(db, "kept_files")
    gateway_db_rescue._set_aside(paths.root, db, pending)
    kept_files.enable_gateway_on_startup(paths.root)
    return pending, db.with_name(f"{db.name}.damaged-{pending.stat().st_ino}")


@pytest.mark.parametrize(("old", "new", "expected", "kept", "moved", "present"), [
    ([(7, "A")], [(7, "B")], [(7, "B"), (8, "A")], 0, 1, 0),
    ([(7, "A")], [(7, "A")], [(7, "A")], 0, 0, 1),
    ([(7, "A"), (8, "C"), (9, "D"), (10, "E"), (11, "X"), (12, "A")],
     [(7, "B"), (9, "X")], [(7, "B"), (8, "C"), (9, "X"), (10, "E"), (11, "A"), (12, "D")], 2, 2, 2),
])
# 同请求只抄一次，异请求撞号时先保留空位，再按原序追加。重复接同一份坏件也一样。
def test_history_merge_on_restart(opened, caplog, old, new, expected, kept, moved, present):
    insert = "INSERT INTO gateway_history_waiting(seq,request_id) VALUES (?,?)"
    with kept_files.transaction(opened.root) as db:
        db.executemany(insert, old)
    pending, aside = _start_replacement(opened)
    with kept_files.transaction(opened.root) as db:
        db.executemany(insert, new)
    for repeat in (False, True):
        if repeat:
            kept_files.close_connections()
            gateway_db_rescue._move_together(aside, pending)
        caplog.clear()
        open_gateway_records(opened.root)
        with kept_files.read_connection(opened.root) as db:
            assert [tuple(r) for r in db.execute("SELECT seq,request_id FROM gateway_history_waiting ORDER BY seq")] == expected
        line, = [r.getMessage() for r in caplog.records if r.getMessage().startswith("GATEWAY_DATABASE_RESCUED ")]
        duplicate = len(old) if repeat else present
        if duplicate:
            assert f"gateway_history_waiting.key_present={duplicate}" in line
        else:
            assert "gateway_history_waiting.key_present=" not in line
        assert f"history_kept={0 if repeat else kept} " in line
        assert f"history_renumbered={0 if repeat else moved} " in line


# 让正常写入口为压缩后的三份原件签出凭据，避免测试自行定义怎样才算齐全。
def _finished(paths, rid, *, ok=True):
    response = dict(drain._response(rid), ok=ok, status="done" if ok else "failed", response="留存原答" * 200)
    canonical = recovery._terminal_gateway_request_payload(rid, {"id": rid, "prompt": "原问题"}, response)
    for folder, item in ((paths.terminal, canonical), (paths.done if ok else paths.failed, canonical),
                         (paths.responses, response)):
        kept_files.write(folder / (rid + ".json"), json.dumps(item, ensure_ascii=False).encode())
    marker = recovery.mark_gateway_terminal_projection_complete(paths, rid, response, settlement_pending=False)
    assert recovery._terminal_projection_marker_matches(paths, paths.terminal / (rid + ".json"))
    return marker


# 缺响应或展示只唤醒已有修复页，完整的成功和失败凭据、隔离决定和待核决定各自保留。
@pytest.mark.parametrize("absent", ["gateway_response", "gateway_request_done", "gateway_request_failed"])
def test_rescued_terminal_uses_the_existing_display_repair_page(opened, caplog, absent):
    from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex

    paths = opened
    with kept_files.transaction(paths.root) as db:
        db.execute("UPDATE kept_files SET family='gateway_input_receipt' WHERE family='gateway_request_done'")
    keys = ("success", "failure", "review", "held", "missing")
    for rid in keys:
        _finished(paths, rid, ok=absent != "gateway_request_failed" if rid == "missing" else rid != "failure")
    index = RecoveryPendingIndex(paths.root)
    versions = {k: rev for k, rev, _ in index.versions("terminal", keys)}
    assert index.quarantine("terminal", "held", versions["held"], "unreadable")
    index.wake("terminal", "review", versions["review"])
    answer = read_json_file(paths.responses / "missing.json")
    original = kept_files.read(paths.terminal / "missing.json")
    projection = (paths.done if answer["ok"] else paths.failed) / "missing.json"
    lost = paths.responses / "missing.json" if absent == "gateway_response" else projection
    with kept_files.transaction(paths.root) as db:
        db.execute("DELETE FROM kept_files WHERE family='gateway_response' AND key='held.json'")
        db.execute("DELETE FROM kept_files WHERE family=? AND key='missing.json'", (absent,))
    _break_elsewhere(paths)
    index = RecoveryPendingIndex(paths.root)
    assert {k: state for k, _, state in index.versions("terminal", keys)} == {
        "success": 0, "failure": 0, "held": 2, "review": 1, "missing": 1}
    reason = "missing_response" if absent == "gateway_response" else "missing_projection"
    assert f"{reason}=1" in caplog.text
    assert {k for k, _ in index.page("terminal")} == {"review", "missing"}
    assert not kept_files.exists(lost)
    assert recovery.repair_gateway_terminal_projections(paths, agent=None) == (1, [])
    assert read_json_file(paths.responses / "missing.json") == answer
    assert read_json_file(projection)["id"] == "missing"
    assert kept_files.read(paths.terminal / "missing.json") == original
    assert not kept_files.exists(paths.responses / "held.json")
    assert not index.page("terminal")
    assert recovery.repair_gateway_terminal_projections(paths, agent=None) == (0, [])


# 同名旧件不得改变新库已有的终答。即使副本齐全，目标代次改变或仍欠能力收尾也必须待核。
def test_settlement_only_checks_newly_restored_zeroes(opened, caplog):
    from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex

    paths = opened
    _finished(paths, "stale")
    _finished(paths, "existing")
    pending = _finished(paths, "capability")
    old = read_json_file(pending)
    with kept_files.transaction(paths.root) as db:
        db.execute("UPDATE kept_files SET body=? WHERE family='gateway_terminal_complete' AND key=?",
                   (json.dumps(dict(old, capability_closeout_pending=True)).encode(), pending.name))
    _start_replacement(paths)
    path = paths.terminal / "existing.json"
    body = b'{"id":"existing","new":true}'
    kept_files.write(path, body)
    assert kept_files.set_pending_cas(path, 0)
    open_gateway_records(paths.root)
    index = RecoveryPendingIndex(paths.root)
    assert {k: state for k, _, state in index.versions("terminal", ("stale", "existing", "capability"))} == {
        "stale": 1, "existing": 0, "capability": 1}
    assert kept_files.read(path) == body
    assert "stamp_mismatch=" in caplog.text and "capability_pending=1" in caplog.text


# 还没有待核列的旧表也可能留下凭据，单独接回一份旧凭据不得唤醒目标已有的新终答。
def test_legacy_marker_does_not_reopen_an_existing_answer(opened):
    from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex

    kept_files.write(opened.root / "projection_state/terminal_complete/existing.json", b'{}')
    with kept_files.transaction(opened.root) as db:
        db.execute("DROP INDEX idx_kept_files_pending")
        db.execute("DROP INDEX idx_kept_files_quarantined")
        db.execute("ALTER TABLE kept_files DROP COLUMN pending")
    _start_replacement(opened)
    path = opened.terminal / "existing.json"
    kept_files.write(path, b'{"id":"existing"}')
    assert kept_files.set_pending_cas(path, 0)
    index = RecoveryPendingIndex(opened.root)
    before = index.versions("terminal", ("existing",))
    open_gateway_records(opened.root)
    assert index.versions("terminal", ("existing",)) == before


# 每份终答按旧版无提交令牌的合法格式写三份正文，偶数项有完整凭据，奇数项丢失凭据。
def _many_finished(n):
    for i in range(1, n + 1):
        rid = f"gwreq-{i:06d}"
        key = rid + ".json"
        response = drain._response(rid)
        canonical = {"id": rid, "terminal_response": response, "status": "done"}
        proof = {"request_id": rid, "projection_folder": "done", "settlement_pending": False,
                 "schema_version": recovery._TERMINAL_PROJECTION_MARKER_SCHEMA,
                 "display_derivation_version": 1, "capability_closeout_pending": False, "kept_revisions": {}}
        for field, family, record in (("canonical_stamp", "gateway_request_terminal", canonical),
                                      ("projection_stamp", "gateway_request_done", canonical),
                                      ("response_stamp", "gateway_response", response)):
            body = json.dumps(record).encode()
            proof[field] = {"size": len(body), "mtime_ns": i}
            proof["kept_revisions"][field] = i
            yield family, key, body, i, i
        if i % 2 == 0:
            yield "gateway_terminal_complete", key, json.dumps(proof).encode(), i, i


# 在真实接续事务里跟踪所有 SQL，并单列原有逐行写入和完成后整批核对的开销。
def _measure_restore(tmp_path, n, monkeypatch):
    root = tmp_path / str(n) / "owners/local/main/workspace/runtime/services/gateway"
    root.mkdir(parents=True)
    open_gateway_records(root)
    with kept_files.transaction(root) as db:
        db.executemany("INSERT INTO kept_files(family,key,body,mtime_ns,revision) VALUES (?,?,?,?,?)", _many_finished(n))
    db_path = kept_files.db_path_for_root(root)
    gateway_db_rescue._set_aside(root, db_path, db_path.with_name(db_path.name + ".damaged-pending"))
    connect, put = sqlite3.connect, kept_files.put_back_rows
    total = in_tx = imported = settled = 0
    check_start = check_elapsed = 0.0

    # 只跟踪真实 SQLite 语句，不计建库和验收查询。
    def count(conn, sql):
        nonlocal total, in_tx, settled, check_start, check_elapsed
        total += 1
        in_tx += conn.in_transaction
        if "rescue_settled" in sql:
            settled += 1
            if "UPDATE kept_files" in sql:
                check_start = time.perf_counter()
            if "DROP TABLE" in sql:
                check_elapsed = time.perf_counter() - check_start

    # 给本次恢复打开的实际连接装计数器。
    def traced(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(lambda sql: count(conn, sql))
        return conn

    # 原来的逐行写入随记录数增长，单独统计，避免掩盖新增的逐条查询。
    def measured_put(root, rows, *, families):
        nonlocal imported
        before = total
        added = put(root, rows, families=families)
        imported += total - before
        return added

    with monkeypatch.context() as trace:
        trace.setattr(sqlite3, "connect", traced)
        trace.setattr(kept_files, "put_back_rows", measured_put)
        start = time.perf_counter()
        open_gateway_records(root)
        elapsed = time.perf_counter() - start
        kept_files.close_connections()
    with closing(connect(db_path)) as db:
        due = db.execute("SELECT count(*) FROM kept_files WHERE family='gateway_request_terminal' AND pending=1").fetchone()[0]
    return total, in_tx, imported, settled, due, elapsed, check_elapsed


# 规模放大十倍，新增核对语句数固定，缺凭据的半数终答必须全部排回待核。
def test_terminal_recheck_statement_count_is_fixed(tmp_path, monkeypatch, capsys):
    results = []
    for n in (4500, 45000):
        total, in_tx, imported, settled, due, elapsed, check_elapsed = _measure_restore(tmp_path, n, monkeypatch)
        with capsys.disabled():
            print(f"\n终答={n} 总SQL={total} 事务内={in_tx} 原逐行导入={imported} 核对SQL={settled} 待核={due} "
                  f"全程秒={elapsed:.6f} 集合更新秒={check_elapsed:.6f}")
        results.append((in_tx - imported, settled, due))
    assert [r[2] for r in results] == [2250, 22500]
    assert results[0][:2] == results[1][:2]
    assert 0 < results[0][1] <= 5
