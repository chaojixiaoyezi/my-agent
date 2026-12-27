"""引用构建期间的真实通道、策略和日轮次。"""
import hashlib
import io
import json
import os
import sys
import time
from collections import Counter
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter.delivery import PendingGatewayReply, _record_key
from agent_py_agent.agent.conversation.immutable_node_store import ImmutableNodeStore
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.conversation.store_claims import BackgroundClaimPayload, _new_claim
from agent_py_agent.agent.conversation.store_usage import _thread_model_usage_event
from agent_py_agent.agent.conversation.thread_read_index import ThreadReadIndex
from agent_py_agent.agent.conversation.transcript_position_index import positions_name
from agent_py_agent.agent.conversation.usage_index import serialize_usage_event_line
from agent_py_agent.agent.gateway_parts import gateway_history_index as history
from agent_py_agent.agent.gateway_parts import input_delivery_service as inputs
from agent_py_agent.agent.gateway_parts.io import update_json_file_atomic, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.memory_store import retention_scan as scan
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.observability.task_call_retention import PARTS
from agent_py_agent.agent.user_space import kept_files, owner_maintenance, storage_lanes
from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
from agent_py_agent.tests import test_issues_w14_lane_wiring_e2e as wiring
from agent_py_agent.tests.kept_helpers import kept_exists, put_kept
from agent_py_agent.tests.test_fc_fix_usage import request
from agent_py_agent.tests.test_fr_compact_legacy_pointers import _owner, _row
from agent_py_agent.tests.test_hist_index import _seed, _state, _status
from agent_py_agent.tests.test_uwave_w18_retention_pins import converge, runtime

_DAY = 86400


def _tick(home, now, state, partial=True):
    retention = SimpleNamespace(applied=True, scan_partial=partial, load_errors=[], legal_hold=False)
    marker = dict(storage_maintenance=json.loads(json.dumps(state)), maintenance_partial=True, legal_hold=False,
                  last_attempt_at=now, last_daily_cleanup_at=now,
                  retention_policy_fingerprint=scan.file_fingerprint(home.owner_retention_json))
    result = owner_maintenance.run_owner_storage_maintenance_slice(home, marker if state else {}, retention, now=now,
        state_locked=True, include_global_indexes=True, quota_max_entries=4096, quota_max_ms=5000)
    assert not result["errors"], result["errors"]
    return result


def _turn(paths, key, stamp):
    turn = "turn-" + key
    payload = {"id": key, "kind": "ask", "goal": "输入", "metadata": {"client_input_digest": key}}
    receipt = inputs.GatewayInputReceipt(request_id=key, client_input_digest=inputs._prepared_request_digest(payload),
        client_message_id=key, state=key, prepared_request=payload, target_turn_id=turn, updated_at=stamp,
        prepared_payload_digest=inputs._prepared_payload_digest(payload), guidance_dedupe_key=key)
    write_json_file_atomic(inputs.gateway_input_receipt_path(paths, key), receipt.to_dict())
    inputs._write_active_turn_ref(paths, receipt)
    ref = paths.root / "input_receipts/by_turn" / hashlib.sha256(turn.encode()).hexdigest() / (
        hashlib.sha256(key.encode()).hexdigest() + ".json")
    os.utime(str(ref) + ".lock", (1, 1))
    write_json_file_atomic(paths.terminal / (turn + ".json"), dict(schema_version="gateway_terminal_request.v1",
        id=turn, turn_phase="closed", status="done", completed_at=stamp))
    return ref


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_real_lanes_under_partial_scan(tmp_path, channel, monkeypatch):
    home = _owner(tmp_path / "home", channel, new=True)
    now = time.time()
    live = wiring._live_owner(home, now)
    store, tid = live.store, live.thread.thread_id
    due = [wiring._process_log(home, now, session_id="bg-due", terminal=True)]
    wake = store.wakes.raise_signal(dict(thread_id=tid, reason="agent_event", dedupe_key="old",
                                         summary="已处理", now=now - 15 * _DAY))
    store.wakes.mark_handled(wake.wake_signal_id)
    due.append(store.storage.wake_handled_dir / (wake.wake_signal_id + ".json"))
    update_json_file_atomic(due[-1], lambda row: {**row, "handled_at": now - 15 * _DAY}, require_existing=True)
    paths = gateway_paths_from_root(runtime_paths_for_agent(None, home.owner_home_dir, home)["gateway_workspace"])
    due.append(_turn(paths, "consumed", now - 10 * _DAY))
    keep = [_turn(paths, "pending", now - 10 * _DAY)]
    index = history.GatewayHistoryIndex(paths)
    spool = home.owner_data_dir / "channel-delivery"
    for i, target in enumerate((due, keep), 1):
        hot = store.storage.message_path("gone" if i == 1 else tid)
        hot.parent.mkdir(parents=True, exist_ok=True)
        pos = hot.with_name(positions_name(hot))
        pos.write_bytes(b"old")
        target.append(wiring._age(pos, now, 3))
        pointer = home.owner_compact_dir / "by_task" / f"task-{i}.json"
        put_kept(pointer, _row("by_task", i) | ({} if i == 1 else {"extra": "keep"}))
        target.append(pointer)
        stamp = now - (MemoryRetentionPolicy().audit_days + 10) * _DAY if i == 1 else now
        key = f"host-delivery:notice-{i}"
        sent = spool / "sent" / (_record_key(key) + ".json")
        put_kept(sent, dict(request_id=key, disposition="discarded", reason="DELIVERY_RECIPIENT_REJECTED",
                            sent_at=stamp), mtime_ns=int(stamp * 1e9))
        target.append(sent)
        summary = home.owner_home_dir.joinpath(*PARTS) / f"task_calls_index.{int(stamp * 1e9):019d}.jsonl"
        put_kept(summary, '{"task_id":"task-1"}\n')
        target.append(summary)
        with monkeypatch.context() as patch:
            patch.setattr(history, "time", SimpleNamespace(time=lambda: stamp))
            patch.setattr(history, "_EXPORT_GROUP_ROWS", 1)
            assert index.append(dict(id=f"history-{i}", status="done", ended_at=stamp))
    pending = PendingGatewayReply("host-delivery:waiting", "feishu", "user", "message", created_at=now - 90 * _DAY)
    keep.append(spool / "pending" / (_record_key(pending.request_id) + ".json"))
    put_kept(keep[-1], pending.to_dict())
    usage = store.model_usage
    usage.append_once(request(tid, 2))
    due.append(usage._path(tid))
    put_kept(due[-1], serialize_usage_event_line(_thread_model_usage_event(request(tid, 1))))
    kept_files.close_connections(home.owner_home_dir, scope="user")
    _state(_seed(home, 1), "done")
    thread = store.storage.thread_path("unlisted")
    put_kept(thread, ConversationThread("unlisted", "新会话", owner_id=home.owner_id).to_dict())
    assert all(map(kept_exists, due + keep))
    for policy in (MemoryRetentionPolicy(legal_hold=True), MemoryRetentionPolicy(legal_hold_task_ids=("task-1",)),
                   None, MemoryRetentionPolicy(maintenance_enabled=False), MemoryRetentionPolicy()):
        home.owner_retention_json.write_text(json.dumps(policy.to_dict()) if policy else "{")
        state, finished = {}, set()
        for _ in range(96):
            state = _tick(home, now, state)
            ran = set(state["preservation_lanes"]["ran"])
            assert ran.isdisjoint(owner_maintenance._PIN_READING_LANES)
            if policy == MemoryRetentionPolicy():
                assert ran.isdisjoint(finished)
                finished.update(state["completed"])
            if not state["pending_kinds"]:
                break
        assert not state["pending_kinds"]
        if policy != MemoryRetentionPolicy():
            assert all(map(kept_exists, due)) and index.get("history-1")
        else:
            assert not [p for p in due if kept_exists(p)] and not index.get("history-1")
            assert usage.summary(tid)["event_count"] == 2
        assert all(map(kept_exists, keep)) and index.get("history-2")
        wiring._assert_live(live)
    assert finished == storage_lanes.LANE_BINDINGS.keys() - owner_maintenance._PIN_READING_LANES
    assert [_status(home, key, 0) for key in ("t0", "t1")] == ["done", "done"]
    target = ThreadReadIndex(store.threads)._rt_info
    with kept_files._borrow_read_connection(target.owner_root, "user") as db:
        rows = db.execute(f"SELECT path FROM {target.item_table} WHERE conv_scope=?", (target.conv_scope,))
        assert {thread.name, store.storage.thread_path(tid).name} <= {r[0] for r in rows}


def test_no_second_visit_and_policy_change_between_lanes(tmp_path, monkeypatch):
    home = _owner(tmp_path / "home", "local", new=True)
    calls, now, hold = [], time.time(), False

    def resolve(kind, *, projection_only=False):
        if hold:
            home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy(legal_hold=True).to_dict()))
        def run(req):
            if not projection_only:
                calls.append(kind)
            return dict(cursor={}, complete=True, items=0, bytes=0)
        return run

    monkeypatch.setattr(storage_lanes, "resolve_storage_lane", resolve)
    state = _tick(home, now, {})
    done = set(calls)
    calls.clear()
    for n in range(1, 101):
        _tick(home, now + n, state, partial=False)
        if n in {10, 100}:
            print(n, "重复入口", sum(k in done for k in calls))
    assert set(calls) == owner_maintenance._PIN_READING_LANES
    calls.clear()
    hold = True
    assert _tick(home, now, {})["pending_kinds"] and not calls


@pytest.mark.parametrize("kind", ["conversation_messages", "conversation_ledgers"])
@pytest.mark.parametrize("channel", ["local", "feishu"])
@pytest.mark.parametrize("n", [200, 2000])
def test_backlog(tmp_path, kind, channel, n):
    home = _owner(tmp_path / "home", channel, new=True)
    now = time.time() + 31 * _DAY
    conv = home.owner_home_dir / "conversations"
    if kind == "conversation_messages":
        root = conv / "messages"
        root.mkdir(parents=True, exist_ok=True)
        nodes = ImmutableNodeStore(root, ("archive", "history", "index"))
        (root / "history.manifest.json").write_text(json.dumps(dict(schema="conversation_transcript_segments.v1",
            thread_id="history", hot_base=0, segment_count=0, cold_message_count=0, index=None)))
        with nodes.connection(write=True) as db:
            for i in range(n + 1):
                data = json.dumps({"entries": {str(i): i}}).encode()
                name = hashlib.sha256(data).hexdigest() + ".json"
                nodes._insert(db, name, data, (), now - 10 * _DAY if i < n else now)
    else:
        folder = conv / ".ledger_archive/claims"
        folder.mkdir(parents=True, exist_ok=True)
        for i in range(n + 1):
            record = _new_claim(BackgroundClaimPayload(f"history-{i}", "agent_event", now - 40 * _DAY, 60))
            record.update(status="done", finished_at=now - 40 * _DAY + 100)
            keep = folder / f"history-{i}.json"
            keep.write_text(json.dumps(record))
        os.utime(keep, (now, now))

    lane = storage_lanes.resolve_storage_lane(kind)
    calls, cursor = Counter(), {}
    ignored = {"fspath", "_path_splitroot_ex", "_path_normpath", "getpid", "geteuid", "__enter__", "fileno"}

    def count(frame, event, op):
        if event == "c_call" and op.__name__ not in ignored and (op.__module__ in {"posix", "nt", "_io", "_sqlite3"}
                                  or isinstance(op.__self__, io.IOBase)):
            calls[op.__name__] += 1

    start, pages, previous = time.monotonic(), 0, sys.getprofile()
    sys.setprofile(count)
    try:
        for moment in ([now, now + 7 * _DAY] if kind == "conversation_messages" else [now]):
            for _ in range(n):
                pages += 1
                budget = storage_lanes.StorageLaneBudget(storage_lanes.STORAGE_LANE_SLICE_ENTRIES, storage_lanes.STORAGE_LANE_SLICE_BYTES,
                                                 time.monotonic() + storage_lanes.STORAGE_LANE_SLICE_MS / 1000)
                result = lane(storage_lanes.StorageLaneRequest(kind, home, moment, cursor, budget, False, False, None, None))
                assert result["items"] <= budget.max_items and not result.get("errors"), str(result)[:500]
                cursor = json.loads(json.dumps(result["cursor"]))
                if result["complete"]:
                    break
            assert result["complete"], str(result)[:500]
    finally:
        sys.setprofile(previous)
    print(channel, kind, n, pages, round(time.monotonic() - start, 4), calls.total(), calls.total() / n, calls)
    if kind == "conversation_messages":
        with nodes.connection() as db:
            assert db.execute("SELECT name FROM nodes").fetchall() == [(name,)]
    else:
        assert list(folder.iterdir()) == [keep]
    assert calls.total() <= 40 * n


@pytest.mark.parametrize("n", [128, 1280])
def test_candidate_directory_checks(tmp_path, monkeypatch, n):
    home, service = runtime(tmp_path, n)
    parent = scan.candidate_records_directory(service.path)
    original, checks = os.stat, 0

    def observe(path, **options):
        nonlocal checks
        checks += path == parent
        return original(path, **options)

    monkeypatch.setattr(os, "stat", observe)
    pins, ticks = converge(home, entries=128, size=8 << 20)
    print(n, "父目录核对", checks, "切片", ticks + 1)
    assert home.owner_home_dir / f"assets/pin-{n - 1}.bin" in pins.paths
    assert checks <= 7 * n
