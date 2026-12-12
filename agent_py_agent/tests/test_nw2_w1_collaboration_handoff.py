from __future__ import annotations

import errno
import json
import logging
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.tools.handoff_board_tool import (
    ManageHandoffBoardTool,
)
from agent_py_agent.agent.collaboration import (
    CollaborationCoordinator,
    CollaborationStore,
)
from agent_py_agent.agent.collaboration import (
    external_mailbox_adapter as mailbox_adapter_mod,
)
from agent_py_agent.agent.collaboration import (
    store_common as collab_store_common_mod,
)
from agent_py_agent.agent.collaboration.external_mailbox_adapter import (
    ExternalMailboxAdapter,
    create_external_mailbox_layout,
)
from agent_py_agent.agent.collaboration.handoff_board import HandoffBoardService
from agent_py_agent.agent.collaboration.history_index import HandoffCoverageError
from agent_py_agent.agent.common.opaque_id import OpaqueIdError
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.tests.collaboration_fixtures import seed_request


def _make_conversation_thread(tmp_path: Path):
    conversation = ConversationStore(tmp_path / "conversations")
    thread = conversation.threads.get_or_create(
        {
            "canonical_user_id": "user-nw2",
            "channel": "internal",
            "channel_conversation_id": "thread-nw2",
            "channel_user_id": "user-nw2",
            "now": 1.0,
        }
    )
    conversation.tasks.bind(
        {
            "thread_id": thread.thread_id,
            "task_id": "task-nw2",
            "goal": "NW2 W1 coordination regression",
            "now": 2.0,
        }
    )
    return conversation, thread


def test_handoff_coverage_survives_persisted_device_renumbering(tmp_path):
    root = tmp_path / "collaboration"
    store = CollaborationStore(root)
    service = HandoffBoardService(store=store, workspace_root=tmp_path / "workspace")
    case = store.open_case({"title": "Handoff", "created_by": "coord"})
    item = service.publish_item(
        case_id=case.case_id, request_id="", responsible_actor="worker",
        frozen_input_version="v1", idempotency_key="handoff-remount",
    )
    with store.history_index.connect() as db:
        previous, = db.execute("SELECT signature FROM handoff_sources WHERE case_id=?", (case.case_id,)).fetchone()
        saved = json.loads(previous)
        saved[0] += 1
        db.execute("UPDATE handoff_sources SET signature=? WHERE case_id=?", (json.dumps(saved), case.case_id))

    reopened = CollaborationStore(root)
    for scope in (None, case.case_id):
        rows, total, _ = reopened.history_index.handoff_page(
            case_id=scope, state="published", actor=None, after=("", 0), limit=200,
        )
        assert total == 1 and [row["item_id"] for row in rows] == [item.item_id]

    source = store._handoff_items_path(case.case_id)
    replacement = source.with_suffix(".replacement")
    replacement.write_bytes(source.read_bytes())
    replacement.replace(source)
    for scope in (None, case.case_id):
        with pytest.raises(HandoffCoverageError):
            reopened.history_index.handoff_page(
                case_id=scope, state="published", actor=None, after=("", 0), limit=200,
            )


def test_roster_device_renumbering_keeps_committed_checkpoint(tmp_path, monkeypatch):
    root = tmp_path / "collaboration"
    store = CollaborationStore(root)
    path = root / "agent_capabilities.json"
    expected = {f"legacy-{i}" for i in range(2048)}
    path.write_text(json.dumps({ident: {"agent_id": ident} for ident in sorted(expected)}))
    commit = store.history_index._roster_page
    page_size = store.history_index.PAGE_SIZE

    def interrupt_after_checkpoint(page, offset):
        commit(page, offset)
        raise OSError("interrupted after committed page")

    monkeypatch.setattr(store.history_index, "_roster_page", interrupt_after_checkpoint)
    with pytest.raises(OSError, match="interrupted after committed page"):
        store.history_index.migrate_roster()
    with store.history_index.connect() as db:
        assert db.execute("SELECT value FROM meta WHERE key='roster_offset'").fetchone() == (str(page_size),)
        stored, = db.execute("SELECT value FROM meta WHERE key='roster_work'").fetchone()
        signature = json.loads(stored)
        signature[0] += 1
        db.execute("UPDATE meta SET value=? WHERE key='roster_work'", (json.dumps(signature),))

    reopened = CollaborationStore(root)
    offsets = []
    commit = reopened.history_index._roster_page

    def record_page(page, offset):
        offsets.append(offset)
        commit(page, offset)

    monkeypatch.setattr(reopened.history_index, "_roster_page", record_page)
    assert {row.agent_id for row in reopened.history_index.agents()} == expected
    assert offsets == list(range(2 * page_size, len(expected) + 1, page_size))
    with reopened.history_index.connect() as db:
        db.execute("UPDATE meta SET value=? WHERE key='roster_complete'", (json.dumps(signature),))
    offsets.clear()
    assert {row.agent_id for row in reopened.history_index.agents()} == expected
    assert offsets == []
    with reopened.history_index.connect() as db:
        assert db.execute("SELECT value FROM meta WHERE key='roster_complete'").fetchone() == (stored,)


def test_nw01_coordinator_tick_queries_index_only_open_non_dirty_cases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    conversation, thread = _make_conversation_thread(tmp_path)
    store = CollaborationStore(tmp_path / "collaboration")

    for idx in range(40):
        closed_case = store.open_case(
            {
                "thread_id": thread.thread_id,
                "task_id": "task-nw2",
                "title": f"Closed case {idx}",
                "summary": "Already closed",
                "priority": "normal",
                "created_by": "source-a",
                "now": float(idx + 1),
            }
        )
        store.update_case_status(
            closed_case.case_id,
            status="closed",
            now=float(idx + 2),
        )

    open_case = store.open_case(
        {
            "thread_id": thread.thread_id,
            "task_id": "task-nw2",
            "title": "Active expired request case",
            "summary": "Needs timeout handling on tick",
            "priority": "normal",
            "created_by": "source-a",
            "now": 100.0,
        }
    )
    seed_request(
        store,
        {
            "case_id": open_case.case_id,
            "requester_agent_id": "source-a",
            "target_agent_ids": ("source-b",),
            "question": "Provide status",
            "deadline_at": 110.0,
            "now": 101.0,
        }
    )

    loaded_ids: list[str] = []
    orig_load_case = store.load_case

    def tracked_load_case(case_id: str):
        loaded_ids.append(case_id)
        return orig_load_case(case_id)

    def fail_list_cases(**_kwargs):
        raise AssertionError("tick() must not call store.list_cases() full scan")

    monkeypatch.setattr(store, "load_case", tracked_load_case)
    monkeypatch.setattr(store, "list_cases", fail_list_cases)

    coordinator = CollaborationCoordinator(store=store, conversation_store=conversation)
    decisions = coordinator.tick(now=120.0)

    assert len(decisions) == 1
    assert decisions[0].case_id == open_case.case_id
    assert set(loaded_ids) == {open_case.case_id}

    # Open a second case and simulate a dirty index entry + partial index meta flag.
    open_two = store.open_case(
        {
            "thread_id": thread.thread_id,
            "task_id": "task-nw2",
            "title": "Healthy second open case",
            "summary": "Should still be processed",
            "priority": "normal",
            "created_by": "source-a",
            "now": 130.0,
        }
    )
    seed_request(
        store,
        {
            "case_id": open_two.case_id,
            "requester_agent_id": "source-a",
            "target_agent_ids": ("source-b",),
            "question": "Pending timeout",
            "deadline_at": 135.0,
            "now": 131.0,
        }
    )
    dirty_case = store.open_case(
        {
            "thread_id": thread.thread_id,
            "task_id": "task-nw2",
            "title": "Dirty open case",
            "summary": "Recovery fails temporarily",
            "priority": "normal",
            "created_by": "source-a",
            "now": 132.0,
        }
    )
    seed_request(
        store,
        {
            "case_id": dirty_case.case_id,
            "requester_agent_id": "source-a",
            "target_agent_ids": ("source-b",),
            "question": "Pending dirty",
            "deadline_at": 135.0,
            "now": 133.0,
        }
    )
    store.history_index.mark_dirty(dirty_case.case_id, published=True)
    with store.history_index.connect() as db:
        db.execute("BEGIN")
        db.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('cases_complete', '0')"
        )
    monkeypatch.setattr(
        store,
        "_start_history_maintenance",
        lambda **kwargs: None,
    )

    loaded_ids.clear()
    with caplog.at_level(logging.WARNING, logger="agent_py_agent.agent.collaboration.coordinator"):
        decisions_partial = coordinator.tick(now=150.0)

    assert any("COLLABORATION_INDEX_DEFERRED" in rec.message for rec in caplog.records)
    assert dirty_case.case_id not in loaded_ids
    assert open_two.case_id in loaded_ids
    assert any(dec.case_id == open_two.case_id for dec in decisions_partial)

    # Corrupt index -> logs COLLABORATION_INDEX_UNAVAILABLE and returns [] with zero fallback scan.
    caplog.clear()
    with monkeypatch.context() as index_fault:
        index_fault.setattr(
            store.history_index,
            "tick_page",
            lambda **kwargs: (_ for _ in ()).throw(sqlite3.OperationalError("index unavailable")),
        )
        with caplog.at_level(logging.WARNING, logger="agent_py_agent.agent.collaboration.coordinator"):
            assert coordinator.tick(now=160.0) == []
    assert any("COLLABORATION_INDEX_UNAVAILABLE" in rec.message for rec in caplog.records)

    # Verify per-case load error logs COLLABORATION_CASE_DEFERRED after restoring the index.
    case_three = store.open_case(
        {
            "thread_id": thread.thread_id,
            "task_id": "task-nw2",
            "title": "Third open case",
            "summary": "Simulates per-case load error during tick",
            "priority": "normal",
            "created_by": "source-a",
            "now": 165.0,
        }
    )
    caplog.clear()

    def flaky_load_case(case_id: str):
        if case_id == case_three.case_id:
            raise OSError(errno.EIO, "case json temporarily unreadable")
        return orig_load_case(case_id)

    monkeypatch.setattr(store, "load_case", flaky_load_case)
    with caplog.at_level(logging.WARNING, logger="agent_py_agent.agent.collaboration.coordinator"):
        coordinator.tick(now=170.0)
    assert any("COLLABORATION_CASE_DEFERRED" in rec.message for rec in caplog.records)


def test_nw02_active_cases_index_validates_opaque_ids_and_repairs_without_nested_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = CollaborationStore(tmp_path / "collaboration")
    service = HandoffBoardService(store=store, workspace_root=tmp_path / "workspace")

    c_active = store.open_case({"title": "Active", "summary": "s", "created_by": "coord"})
    c_closed = store.open_case({"title": "Closed", "summary": "s", "created_by": "coord"})
    c_corrupt_tail = store.open_case(
        {"title": "Corrupt tail", "summary": "s", "created_by": "coord"}
    )

    pub_item = service.publish_item(
        case_id=c_active.case_id,
        request_id="",
        responsible_actor="worker-1",
        frozen_input_version="v1",
        idempotency_key="pub-active",
    )
    closed_item = service.publish_item(
        case_id=c_closed.case_id,
        request_id="",
        responsible_actor="worker-2",
        frozen_input_version="v1",
        idempotency_key="pub-closed",
    )
    service.close_item(case_id=c_closed.case_id, item_id=closed_item.item_id, reason="done")

    tail_item = service.publish_item(
        case_id=c_corrupt_tail.case_id,
        request_id="",
        responsible_actor="worker-3",
        frozen_input_version="v1",
        idempotency_key="pub-tail",
    )
    service.close_item(case_id=c_corrupt_tail.case_id, item_id=tail_item.item_id, reason="done")
    with store._handoff_items_path(c_corrupt_tail.case_id).open("a", encoding="utf-8") as handle:
        handle.write("{broken json tail\n")

    idx_path = store.handoff_items_dir / ".active_cases.json"
    orig_handoff_lock = store.handoff_case_lock
    in_active_read = {"flag": False}

    def guarded_case_lock(case_id: str):
        if in_active_read["flag"]:
            raise AssertionError("handoff query must never acquire the case writer lock")
        return orig_handoff_lock(case_id)

    monkeypatch.setattr(store, "handoff_case_lock", guarded_case_lock)

    corrupt_variants = [
        json.dumps({"active_cases": ["../outside", c_active.case_id]}),
        "{unclosed-json",
        json.dumps({"unexpected_key": [c_active.case_id]}),
        json.dumps(["bad/path"]),
        json.dumps([12345]),
    ]

    for raw_text in corrupt_variants:
        idx_path.write_text(raw_text, encoding="utf-8")
        in_active_read["flag"] = True
        try:
            items = store.list_all_handoff_items(state="published")
        finally:
            in_active_read["flag"] = False

        assert [item.item_id for item in items] == [pub_item.item_id]
        assert idx_path.read_text(encoding="utf-8") == raw_text

    # 旧 JSON 无权威。真正的 SQLite 覆盖缺失须由原 case 写侧恢复。
    idx_path.unlink()
    store.history_index.mark_handoff_dirty(c_active.case_id)
    in_active_read["flag"] = True
    try:
        with pytest.raises(HandoffCoverageError):
            store.list_all_handoff_items(state="published")
    finally:
        in_active_read["flag"] = False
    store.repair_handoff_projection()
    assert [item.item_id for item in store.list_all_handoff_items(state="published")] == [pub_item.item_id]
    assert not idx_path.exists()
    closed_items, errors = store.case_handoff_items_report(c_corrupt_tail.case_id)
    assert [item.item_id for item in closed_items if item.state == "closed"] == [tail_item.item_id]
    assert errors

    with pytest.raises(OpaqueIdError):
        store.case_handoff_items_report("../outside")

    monkeypatch.setattr(store, "handoff_case_lock", orig_handoff_lock)

    # 并发发表、关闭和查询不会死锁，写入中的短暂覆盖缺失保持显式。
    extra_cases = [
        store.open_case({"title": f"Concurrent {i}", "summary": "s", "created_by": "coord"})
        for i in range(4)
    ]

    def worker(idx: int) -> None:
        cid = extra_cases[idx].case_id
        published = service.publish_item(
            case_id=cid,
            request_id="",
            responsible_actor=f"w-{idx}",
            frozen_input_version="v1",
            idempotency_key=f"conc-{idx}",
        )
        if idx % 2 == 0:
            service.close_item(case_id=cid, item_id=published.item_id, reason="finished")
        try:
            store.list_all_handoff_items(state="published")
        except HandoffCoverageError:
            pass

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(worker, idx) for idx in range(4)]
        for fut in futures:
            fut.result(timeout=15)

    final_index = {item.case_id for item in store.list_all_handoff_items(state="published")}
    assert final_index == {c_active.case_id, extra_cases[1].case_id, extra_cases[3].case_id}


def test_nw03_external_mailbox_holds_cursor_on_retryable_apply_io_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = CollaborationStore(tmp_path / "collaboration")
    service = HandoffBoardService(store=store, workspace_root=tmp_path / "workspace")
    case = store.open_case({"title": "Mailbox case", "summary": "s", "created_by": "coord"})

    item_ack = service.publish_item(
        case_id=case.case_id,
        request_id="",
        item_id="item_mailbox_ack",
        responsible_actor="ext_worker",
        actor_kind="external_assistant",
        frozen_input_version="v1",
        idempotency_key="mb-1",
    )
    item_sub = service.publish_item(
        case_id=case.case_id,
        request_id="",
        item_id="item_mailbox_sub",
        responsible_actor="ext_worker",
        actor_kind="external_assistant",
        frozen_input_version="v1",
        idempotency_key="mb-2",
    )
    service.record_ack(
        case_id=case.case_id,
        item_id=item_sub.item_id,
        recipient_ack={"actor_id": "ext_worker", "status": "claimed"},
        frozen_input_version="v1",
        ack_id="pre-ack-sub",
    )

    coord_root = tmp_path / "mailbox_root"
    coord_root.mkdir(parents=True, exist_ok=True)
    layout = create_external_mailbox_layout(coord_root, "ext_worker")
    adapter = ExternalMailboxAdapter(allowed_roots=[coord_root], max_file_bytes=262144)

    # First sync writes initial outbox items.
    adapter.sync_external_mailbox(service, layout)

    # Simulate pre-existing cursor for an earlier line, then append two inbox messages.
    prior_msg = json.dumps({"action": "noop", "case_id": "", "item_id": ""})
    ack_msg = json.dumps(
        {
            "action": "ack",
            "case_id": case.case_id,
            "item_id": item_ack.item_id,
            "ack_id": "ext-ack-1",
            "frozen_input_version": "v1",
            "recipient_ack": {"actor_id": "ext_worker", "status": "accepted"},
        }
    )
    submit_msg = json.dumps(
        {
            "action": "submit",
            "case_id": case.case_id,
            "item_id": item_sub.item_id,
            "submission_id": "ext-sub-1",
            "evidence_ids": ["ev-1"],
        }
    )
    inbox_path = layout.actor_inbox_path
    cursor_path = inbox_path.parent / ".coordinator_cursor.json"
    inbox_path.parent.mkdir(parents=True, exist_ok=True)
    inbox_path.write_text(f"{prior_msg}\n", encoding="utf-8")
    adapter.sync_external_mailbox(service, layout)
    cursor_before = json.loads(cursor_path.read_text(encoding="utf-8"))
    assert cursor_before["offset"] == len(f"{prior_msg}\n".encode())

    with inbox_path.open("a", encoding="utf-8") as handle:
        handle.write(f"{ack_msg}\n{submit_msg}\n")

    # Inject OSError when applying submit (ack succeeds, submit hits OSError).
    orig_submit = service.submit_handoff

    def failing_submit(**_kwargs):
        raise OSError(errno.EIO, "simulated write fault during mailbox apply")

    monkeypatch.setattr(service, "submit_handoff", failing_submit)
    report_fail = adapter.sync_external_mailbox(service, layout)

    assert item_ack.item_id in report_fail["acked_item_ids"]
    assert report_fail["submitted_item_ids"] == []
    assert len(report_fail["errors"]) == 1
    err = report_fail["errors"][0]
    assert err["error_code"] == "MAILBOX_APPLY_IO_ERROR"
    assert err["effect_outcome"] == "unknown"
    assert err["retryable"] is True
    assert err["exception_type"] == "OSError"
    assert err["errno"] == errno.EIO
    assert str(layout.root_dir) in err["next_action"]
    assert layout.actor_id in err["next_action"]

    # Cursor MUST stay pinned at prior position so retry can re-process failed messages.
    cursor_after_fail = json.loads(cursor_path.read_text(encoding="utf-8"))
    assert cursor_after_fail == cursor_before

    # Retry succeeds idempotently on ack and applies submit cleanly, then advances cursor.
    monkeypatch.setattr(service, "submit_handoff", orig_submit)
    report_retry = adapter.sync_external_mailbox(service, layout)
    assert report_retry["errors"] == []
    assert item_sub.item_id in report_retry["submitted_item_ids"]

    cursor_after_retry = json.loads(cursor_path.read_text(encoding="utf-8"))
    assert cursor_after_retry["offset"] == inbox_path.stat().st_size
    assert store.load_handoff_item(case.case_id, item_ack.item_id).state == "acked"
    assert store.load_handoff_item(case.case_id, item_sub.item_id).state == "submitted"


def test_nw2_p7_01_handoff_board_tool_effect_outcome_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = CollaborationStore(tmp_path / "collaboration")
    service = HandoffBoardService(store=store, workspace_root=tmp_path / "workspace")
    tool = ManageHandoffBoardTool(agent=None, service=service)

    open_res = tool.execute({"action": "open_case", "title": "Tool case", "summary": "s"})
    assert open_res.ok
    case_id = open_res.result_envelope["case"]["case_id"]

    pub_res = tool.execute(
        {
            "action": "publish_item",
            "case_id": case_id,
            "responsible_actor": "worker-a",
            "frozen_input_version": "v1",
            "idempotency_key": "tool-pub-1",
        }
    )
    assert pub_res.ok
    item_id = pub_res.result_envelope["item"]["item_id"]

    # 1. Pre-effect validation & missing resources keep effect_outcome == "not_started".
    for bad_params in (
        {"action": "unknown_action"},
        {"action": "publish", "case_id": ""},
        {"action": "publish", "case_id": "case_missing_999", "responsible_actor": "w", "frozen_input_version": "v1"},
        {"action": "publish", "case_id": "../bad", "responsible_actor": "w", "frozen_input_version": "v1"},
        {"action": "read", "limit": "not-an-int"},
        {"action": "decide_acceptance", "case_id": case_id, "item_id": item_id, "verdict": "accepted"},
    ):
        outcome = tool.execute(bad_params)
        assert not outcome.ok
        assert outcome.effect_outcome == "not_started"

    # 2. Read-only action raising OSError preserves effect_outcome == "not_started".
    monkeypatch.setattr(
        service,
        "list_items",
        lambda **_kw: (_ for _ in ()).throw(OSError(errno.EIO, "read fault")),
    )
    read_err = tool.execute({"action": "list_items", "case_id": case_id})
    assert not read_err.ok
    assert read_err.error_code == "TOOL_PERSISTENCE_FAILED"
    assert read_err.effect_outcome == "not_started"
    assert read_err.result_envelope["details"]["exception_type"] == "OSError"

    # 3. Mutating actions raising OSError / RuntimeError report effect_outcome == "unknown"
    # with exception_type, optional errno, known case_id/item_id, and read-before-retry next_action.
    mutating_cases = [
        (
            store,
            "open_case",
            {"action": "open_case", "title": "Fail open", "summary": "s"},
            OSError(errno.EIO, "open_case write error"),
            False,
            False,
        ),
        (
            service,
            "publish_item",
            {
                "action": "publish",
                "case_id": case_id,
                "item_id": "item_pub_fail",
                "responsible_actor": "worker-b",
                "frozen_input_version": "v1",
            },
            OSError(errno.EIO, "publish write error"),
            True,
            True,
        ),
        (
            service,
            "record_ack",
            {"action": "claim", "case_id": case_id, "item_id": item_id},
            RuntimeError("unexpected ack failure"),
            True,
            True,
        ),
        (
            service,
            "submit_handoff",
            {"action": "submit_handoff", "case_id": case_id, "item_id": item_id},
            OSError(errno.ENOSPC, "submit disk full"),
            True,
            True,
        ),
        (
            service,
            "decide_acceptance",
            {
                "action": "decide_acceptance",
                "case_id": case_id,
                "item_id": item_id,
                "verdict": "accepted",
            },
            OSError(errno.EIO, "decide error"),
            True,
            True,
        ),
        (
            service,
            "close_item",
            {"action": "close_item", "case_id": case_id, "item_id": item_id, "reason": "done"},
            OSError(errno.EIO, "close error"),
            True,
            True,
        ),
    ]

    for target_obj, attr_name, req_params, raised_exc, expect_case, expect_item in mutating_cases:
        with monkeypatch.context() as mp:
            def _raiser(*_a, _exc=raised_exc, **_kw):
                raise _exc

            mp.setattr(target_obj, attr_name, _raiser)
            res = tool.execute(req_params)

        assert not res.ok
        assert res.error_code == ("TOOL_PERSISTENCE_FAILED" if isinstance(raised_exc, OSError) else "TOOL_OPERATION_OUTCOME_UNKNOWN")
        assert res.effect_outcome == "unknown"
        assert res.result_envelope["effect_outcome"] == "unknown"
        det = res.result_envelope["details"]
        assert det["exception_type"] == type(raised_exc).__name__
        if isinstance(raised_exc, OSError):
            assert det["errno"] == raised_exc.errno
        else:
            assert "errno" not in det
        if expect_case:
            assert det["case_id"] == case_id
        if expect_item:
            assert det["item_id"] == req_params["item_id"]
        assert "list_items" in det["next_action"] or "list_cases" in det["next_action"]
        assert res.result_envelope["next_action"] == det["next_action"]

    # sync_external_mailbox OSError inside adapter.sync_external_mailbox also yields unknown.
    mb_root = tmp_path / "tool_mb"
    mb_root.mkdir(parents=True, exist_ok=True)
    tool_with_ws = ManageHandoffBoardTool(
        agent=SimpleNamespace(root=tmp_path, workspace_root=tmp_path),
        service=HandoffBoardService(store=store, workspace_root=tmp_path),
    )
    with monkeypatch.context() as mp:
        mp.setattr(
            ExternalMailboxAdapter,
            "sync_external_mailbox",
            lambda *_a, **_kw: (_ for _ in ()).throw(OSError(errno.EIO, "mailbox sync fault")),
        )
        mb_err = tool_with_ws.execute(
            {
                "action": "sync_external_mailbox",
                "root_dir": str(mb_root),
                "actor_id": "ext_worker",
            }
        )
    assert not mb_err.ok
    assert mb_err.error_code == "TOOL_PERSISTENCE_FAILED"
    assert mb_err.effect_outcome == "unknown"
    assert mb_err.result_envelope["details"]["errno"] == errno.EIO

    # Explicit exception.effect_outcome == "not_started" is respected even for mutating actions.
    class PreEffectError(RuntimeError):
        effect_outcome = "not_started"

    with monkeypatch.context() as mp:
        mp.setattr(
            service,
            "publish_item",
            lambda **_kw: (_ for _ in ()).throw(PreEffectError("refused before write")),
        )
        explicit_res = tool.execute(
            {
                "action": "publish",
                "case_id": case_id,
                "responsible_actor": "worker-b",
                "frozen_input_version": "v1",
            }
        )
    assert not explicit_res.ok
    assert explicit_res.error_code == "TOOL_RUNTIME_ERROR"
    assert explicit_res.effect_outcome == "not_started"


def test_nw2r1_p1_01_canonical_handoff_read_eio_holds_cursor_during_ack_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = CollaborationStore(tmp_path / "collaboration")
    service = HandoffBoardService(store=store, workspace_root=tmp_path / "workspace")
    case = store.open_case({"title": "Canonical EIO ACK", "summary": "s", "created_by": "coord"})
    item = service.publish_item(
        case_id=case.case_id,
        request_id="",
        item_id="item_canon_eio_ack",
        responsible_actor="ext_worker",
        actor_kind="external_assistant",
        frozen_input_version="v1",
        idempotency_key="canon-eio-ack",
    )

    coord_root = tmp_path / "mailbox_root"
    coord_root.mkdir(parents=True, exist_ok=True)
    layout = create_external_mailbox_layout(coord_root, "ext_worker")
    adapter = ExternalMailboxAdapter(allowed_roots=[coord_root], max_file_bytes=262144)
    first_sync = adapter.sync_external_mailbox(service, layout, now=10.0)
    assert first_sync["delivered_item_ids"] == [item.item_id]

    inbox_path = layout.actor_inbox_path
    cursor_path = inbox_path.parent / ".coordinator_cursor.json"
    prior_msg = json.dumps({"action": "noop", "case_id": "", "item_id": ""})
    inbox_path.write_text(f"{prior_msg}\n", encoding="utf-8")
    adapter.sync_external_mailbox(service, layout, now=11.0)
    cursor_before = json.loads(cursor_path.read_text(encoding="utf-8"))
    assert cursor_before["offset"] == len(f"{prior_msg}\n".encode())

    ack_msg = json.dumps(
        {
            "action": "ack",
            "case_id": case.case_id,
            "item_id": item.item_id,
            "ack_id": "ack-eio-1",
            "frozen_input_version": "v1",
            "recipient_ack": {"actor_id": "ext_worker", "status": "accepted"},
        }
    )
    with inbox_path.open("a", encoding="utf-8") as handle:
        handle.write(f"{ack_msg}\n")

    target_handoff_path = store._handoff_items_path(case.case_id)
    orig_cached_read = collab_store_common_mod.read_text_lines_cached
    fault = {"active": True}

    def flaky_read_text_lines_cached(path: Path) -> tuple[str, ...]:
        if path == target_handoff_path and fault["active"]:
            raise OSError(errno.EIO, "simulated canonical handoff ledger read EIO")
        return orig_cached_read(path)

    monkeypatch.setattr(collab_store_common_mod, "read_text_lines_cached", flaky_read_text_lines_cached)

    fail_report = adapter.sync_external_mailbox(service, layout, now=12.0)
    assert fail_report["acked_item_ids"] == []
    assert len(fail_report["errors"]) == 1
    err = fail_report["errors"][0]
    assert err["error_code"] == "MAILBOX_APPLY_IO_ERROR"
    assert err["effect_outcome"] == "unknown"
    assert err["retryable"] is True
    assert json.loads(cursor_path.read_text(encoding="utf-8")) == cursor_before

    # Fault clears -> next clean sync applies ACK and advances cursor 1 -> 2.
    fault["active"] = False
    clean_report = adapter.sync_external_mailbox(service, layout, now=13.0)
    assert clean_report["errors"] == []
    assert clean_report["acked_item_ids"] == [item.item_id]
    assert json.loads(cursor_path.read_text(encoding="utf-8"))["offset"] == inbox_path.stat().st_size
    assert store.load_handoff_item(case.case_id, item.item_id).state == "acked"


def _inbox_io_error(*_args):
    raise OSError(errno.EIO, "simulated mailbox I/O error")


def _fail_inbox_fstat(inbox_path):
    inbox_identity = inbox_path.stat()
    fstat = os.fstat

    def failing_fstat(fd):
        info = fstat(fd)
        if os.path.samestat(info, inbox_identity):
            _inbox_io_error()
        return info

    return failing_fstat


def _assert_inbox_io_report(report, phase):
    assert report["acked_item_ids"] == []
    error, = report["quarantined"]
    assert error["error_code"] == "MAILBOX_INBOX_IO_ERROR"
    assert error["retryable"] is True
    assert error["errno"] == errno.EIO
    assert error["exception_type"] == "OSError"
    assert phase in error["reason"]


def test_nw2r1_p1_01_inbox_read_eio_after_stat_holds_cursor_and_recovers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = CollaborationStore(tmp_path / "collaboration")
    service = HandoffBoardService(store=store, workspace_root=tmp_path / "workspace")
    case = store.open_case({"title": "Inbox EIO", "summary": "s", "created_by": "coord"})
    item = service.publish_item(
        case_id=case.case_id,
        request_id="",
        item_id="item_inbox_eio",
        responsible_actor="ext_worker",
        actor_kind="external_assistant",
        frozen_input_version="v1",
        idempotency_key="inbox-eio-1",
    )

    coord_root = tmp_path / "mailbox_root"
    coord_root.mkdir(parents=True, exist_ok=True)
    layout = create_external_mailbox_layout(coord_root, "ext_worker")
    adapter = ExternalMailboxAdapter(allowed_roots=[coord_root], max_file_bytes=262144)
    adapter.sync_external_mailbox(service, layout, now=20.0)

    inbox_path = layout.actor_inbox_path
    cursor_path = inbox_path.parent / ".coordinator_cursor.json"
    prior_msg = json.dumps({"action": "noop", "case_id": "", "item_id": ""})
    inbox_path.write_text(f"{prior_msg}\n", encoding="utf-8")
    adapter.sync_external_mailbox(service, layout, now=21.0)
    cursor_before = json.loads(cursor_path.read_text(encoding="utf-8"))
    assert cursor_before["offset"] == len(f"{prior_msg}\n".encode())

    ack_msg = json.dumps(
        {
            "action": "ack",
            "case_id": case.case_id,
            "item_id": item.item_id,
            "ack_id": "ack-inbox-eio",
            "frozen_input_version": "v1",
            "recipient_ack": {"actor_id": "ext_worker", "status": "accepted"},
        }
    )
    with inbox_path.open("a", encoding="utf-8") as handle:
        handle.write(f"{ack_msg}\n")

    with monkeypatch.context() as mp:
        mp.setattr(mailbox_adapter_mod, "_read_window", _inbox_io_error)
        fail_report = adapter.sync_external_mailbox(service, layout, now=22.0)
    _assert_inbox_io_report(fail_report, "read_failed")
    assert json.loads(cursor_path.read_text(encoding="utf-8")) == cursor_before

    with monkeypatch.context() as mp:
        mp.setattr(os, "fstat", _fail_inbox_fstat(inbox_path))
        stat_fail_report = adapter.sync_external_mailbox(service, layout, now=22.5)
    _assert_inbox_io_report(stat_fail_report, "stat_failed")
    assert json.loads(cursor_path.read_text(encoding="utf-8")) == cursor_before

    clean_report = adapter.sync_external_mailbox(service, layout, now=23.0)
    assert clean_report["errors"] == []
    assert clean_report["quarantined"] == []
    assert clean_report["acked_item_ids"] == [item.item_id]
    assert json.loads(cursor_path.read_text(encoding="utf-8"))["offset"] == inbox_path.stat().st_size
    assert store.load_handoff_item(case.case_id, item.item_id).state == "acked"


def test_nw2r1_p1_01_publish_item_idempotent_retry_raises_on_read_eio_and_preserves_item_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = CollaborationStore(tmp_path / "collaboration")
    service = HandoffBoardService(store=store, workspace_root=tmp_path / "workspace")
    case = store.open_case({"title": "Publish EIO", "summary": "s", "created_by": "coord"})

    orig_item = service.publish_item(
        case_id=case.case_id,
        request_id="req-1",
        responsible_actor="worker-1",
        frozen_input_version="v1",
        exclusive_write_set=("a.py",),
        idempotency_key="stable-pub-key",
    )

    target_handoff_path = store._handoff_items_path(case.case_id)
    orig_cached_read = collab_store_common_mod.read_text_lines_cached
    fault = {"active": True}

    def flaky_read_text_lines_cached(path: Path) -> tuple[str, ...]:
        if path == target_handoff_path and fault["active"]:
            raise OSError(errno.EIO, "simulated canonical read EIO during idempotent publish")
        return orig_cached_read(path)

    monkeypatch.setattr(collab_store_common_mod, "read_text_lines_cached", flaky_read_text_lines_cached)

    with pytest.raises(OSError):
        service.publish_item(
            case_id=case.case_id,
            request_id="req-1",
            responsible_actor="worker-1",
            frozen_input_version="v1",
            exclusive_write_set=("a.py",),
            idempotency_key="stable-pub-key",
        )

    fault["active"] = False
    replayed = service.publish_item(
        case_id=case.case_id,
        request_id="req-1",
        responsible_actor="worker-1",
        frozen_input_version="v1",
        exclusive_write_set=("a.py",),
        idempotency_key="stable-pub-key",
    )
    assert replayed.item_id == orig_item.item_id
    all_items = store.case_handoff_items(case.case_id)
    assert [it.item_id for it in all_items] == [orig_item.item_id]


def test_nw2r1_p1_01_close_one_of_two_items_with_read_eio_does_not_evict_active_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = CollaborationStore(tmp_path / "collaboration")
    service = HandoffBoardService(store=store, workspace_root=tmp_path / "workspace")
    case = store.open_case({"title": "Two items close EIO", "summary": "s", "created_by": "coord"})

    first = service.publish_item(
        case_id=case.case_id,
        request_id="",
        responsible_actor="worker-1",
        frozen_input_version="v1",
        idempotency_key="two-1",
    )
    second = service.publish_item(
        case_id=case.case_id,
        request_id="",
        responsible_actor="worker-2",
        frozen_input_version="v1",
        idempotency_key="two-2",
    )

    assert {item.item_id for item in store.list_all_handoff_items(state="published")} == {first.item_id, second.item_id}

    def fail_projection(*_args, **_kwargs):
        raise OSError(errno.EIO, "simulated EIO reading previous projection after canonical close")

    with monkeypatch.context() as patch:
        patch.setattr(store.history_index, "publish_handoffs", fail_projection)
        with pytest.raises(OSError) as exc:
            service.close_item(case_id=case.case_id, item_id=first.item_id, reason="first done")
        assert exc.value.errno == errno.EIO

    assert store.load_handoff_item(case.case_id, first.item_id).state == "closed"
    assert store.load_handoff_item(case.case_id, second.item_id).state == "published"
    assert store.history_index.handoff_coverage() == (True, [case.case_id])
    with pytest.raises(HandoffCoverageError):
        store.list_all_handoff_items(state="published")

    store.repair_handoff_projection()
    published = store.list_all_handoff_items(state="published")
    assert [it.item_id for it in published] == [second.item_id]


def test_nw2r1_p1_02_active_index_write_ordering_and_idempotent_replay_heal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = CollaborationStore(tmp_path / "collaboration")
    service = HandoffBoardService(store=store, workspace_root=tmp_path / "workspace")
    case_ordered = store.open_case({"title": "Ordered write", "summary": "s", "created_by": "coord"})

    # SQLite 先标未决覆盖，然后才允许 canonical JSONL append。
    original_mark = store.history_index.mark_handoff_dirty
    fault = {"active": True}

    def flaky_write_index(case_id):
        if case_id == case_ordered.case_id and fault["active"]:
            fault["active"] = False
            raise OSError(errno.EIO, "simulated active index write EIO")
        return original_mark(case_id)

    monkeypatch.setattr(store.history_index, "mark_handoff_dirty", flaky_write_index)

    with pytest.raises(OSError):
        service.publish_item(
            case_id=case_ordered.case_id,
            request_id="",
            responsible_actor="ext_ordered",
            actor_kind="external_assistant",
            frozen_input_version="v1",
            idempotency_key="ordered-key",
        )

    assert not store._handoff_items_path(case_ordered.case_id).exists()
    assert store.history_index.handoff_coverage() == (True, [])

    published_ordered = service.publish_item(
        case_id=case_ordered.case_id,
        request_id="",
        responsible_actor="ext_ordered",
        actor_kind="external_assistant",
        frozen_input_version="v1",
        idempotency_key="ordered-key",
    )
    assert [it.item_id for it in store.list_all_handoff_items(state="published")] == [published_ordered.item_id]

    # Part B: Pre-existing unindexed canonical non-closed item healed by idempotent publish retry.
    case_heal = store.open_case({"title": "Heal unindexed", "summary": "s", "created_by": "coord"})
    orig_heal = service.publish_item(
        case_id=case_heal.case_id,
        request_id="",
        responsible_actor="ext_heal",
        actor_kind="external_assistant",
        frozen_input_version="v1",
        idempotency_key="heal-key",
    )
    store.history_index.mark_handoff_dirty(case_heal.case_id)
    with pytest.raises(HandoffCoverageError):
        store.list_all_handoff_items(state="published", responsible_actor="ext_heal")

    coord_root = tmp_path / "mailbox_heal"
    coord_root.mkdir(parents=True, exist_ok=True)
    layout = create_external_mailbox_layout(coord_root, "ext_heal")
    adapter = ExternalMailboxAdapter(allowed_roots=[coord_root], max_file_bytes=262144)
    with pytest.raises(HandoffCoverageError):
        adapter.sync_external_mailbox(service, layout, now=30.0)
    assert not layout.coordinator_outbox_path.exists()

    replayed_heal = service.publish_item(
        case_id=case_heal.case_id,
        request_id="",
        responsible_actor="ext_heal",
        actor_kind="external_assistant",
        frozen_input_version="v1",
        idempotency_key="heal-key",
    )
    assert replayed_heal.item_id == orig_heal.item_id
    assert [it.item_id for it in store.list_all_handoff_items(state="published", responsible_actor="ext_heal")] == [orig_heal.item_id]

    sync_heal = adapter.sync_external_mailbox(service, layout, now=31.0)
    assert sync_heal["delivered_item_ids"] == [orig_heal.item_id]
    assert layout.coordinator_outbox_path.exists()

    # 已关闭的交接在同键重放后仍不可发布。
    case_closed = store.open_case({"title": "Closed replay", "summary": "s", "created_by": "coord"})
    closed_pub = service.publish_item(
        case_id=case_closed.case_id,
        request_id="",
        responsible_actor="worker-closed",
        frozen_input_version="v1",
        idempotency_key="closed-replay-key",
    )
    service.close_item(case_id=case_closed.case_id, item_id=closed_pub.item_id, reason="done")
    assert not store.list_all_handoff_items(state="published", responsible_actor="worker-closed")
    closed_replayed = service.publish_item(
        case_id=case_closed.case_id,
        request_id="",
        responsible_actor="worker-closed",
        frozen_input_version="v1",
        idempotency_key="closed-replay-key",
    )
    assert closed_replayed.item_id == closed_pub.item_id
    assert closed_replayed.state == "closed"
    assert not store.list_all_handoff_items(state="published", responsible_actor="worker-closed")


def test_nw2r2_p1_01_reader_stat_and_lstat_eio_after_preflight_holds_cursor_and_recovers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = CollaborationStore(tmp_path / "collaboration")
    service = HandoffBoardService(store=store, workspace_root=tmp_path / "workspace")
    case = store.open_case({"title": "Reader stat EIO", "summary": "s", "created_by": "coord"})
    item = service.publish_item(
        case_id=case.case_id,
        request_id="",
        item_id="item_reader_stat_eio",
        responsible_actor="ext_worker",
        actor_kind="external_assistant",
        frozen_input_version="v1",
        idempotency_key="reader-stat-eio",
    )

    coord_root = tmp_path / "mailbox_root"
    coord_root.mkdir(parents=True, exist_ok=True)
    layout = create_external_mailbox_layout(coord_root, "ext_worker")
    adapter = ExternalMailboxAdapter(allowed_roots=[coord_root], max_file_bytes=262144)

    first_sync = adapter.sync_external_mailbox(service, layout, now=10.0)
    assert first_sync["delivered_item_ids"] == [item.item_id]

    inbox_path = layout.actor_inbox_path
    cursor_path = inbox_path.parent / ".coordinator_cursor.json"
    assert not cursor_path.exists()

    ack_record = json.dumps(
        {
            "action": "ack",
            "case_id": case.case_id,
            "item_id": item.item_id,
            "ack_id": "ack-r2-stat-1",
            "frozen_input_version": "v1",
            "recipient_ack": {"actor_id": "ext_worker", "status": "accepted"},
        }
    )
    inbox_path.write_text(f"{ack_record}\n", encoding="utf-8")

    original_lstat = os.lstat

    def failing_lstat(path_arg, *args, **kwargs):
        if isinstance(path_arg, (str, os.PathLike)) and Path(path_arg) == inbox_path:
            _inbox_io_error()
        return original_lstat(path_arg, *args, **kwargs)

    for stat_name, simulated_error in (("fstat", _fail_inbox_fstat(inbox_path)), ("lstat", failing_lstat)):
        with monkeypatch.context() as mp:
            mp.setattr(os, stat_name, simulated_error)
            report = adapter.sync_external_mailbox(service, layout, now=11.0)
        _assert_inbox_io_report(report, "stat_failed")
        assert not cursor_path.exists()
        assert store.load_handoff_item(case.case_id, item.item_id).state == "delivered"

    clean_report = adapter.sync_external_mailbox(service, layout, now=13.0)
    assert clean_report["errors"] == []
    assert clean_report["quarantined"] == []
    assert clean_report["acked_item_ids"] == [item.item_id]
    assert json.loads(cursor_path.read_text(encoding="utf-8"))["offset"] == inbox_path.stat().st_size
    assert store.load_handoff_item(case.case_id, item.item_id).state == "acked"

    repeat_report = adapter.sync_external_mailbox(service, layout, now=14.0)
    assert repeat_report["errors"] == []
    assert repeat_report["quarantined"] == []
    assert repeat_report["acked_item_ids"] == []
    assert json.loads(cursor_path.read_text(encoding="utf-8"))["offset"] == inbox_path.stat().st_size


def test_nw2r2_p1_01_preflight_stat_or_open_eio_holds_cursor_without_reset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = CollaborationStore(tmp_path / "collaboration")
    service = HandoffBoardService(store=store, workspace_root=tmp_path / "workspace")
    case = store.open_case({"title": "Preflight EIO", "summary": "s", "created_by": "coord"})
    item_zero = service.publish_item(
        case_id=case.case_id,
        request_id="",
        item_id="item_preflight_zero",
        responsible_actor="ext_worker",
        actor_kind="external_assistant",
        frozen_input_version="v1",
        idempotency_key="preflight-zero",
    )
    item_one = service.publish_item(
        case_id=case.case_id,
        request_id="",
        item_id="item_preflight_one",
        responsible_actor="ext_worker",
        actor_kind="external_assistant",
        frozen_input_version="v1",
        idempotency_key="preflight-one",
    )

    coord_root = tmp_path / "mailbox_root"
    coord_root.mkdir(parents=True, exist_ok=True)
    layout = create_external_mailbox_layout(coord_root, "ext_worker")
    adapter = ExternalMailboxAdapter(allowed_roots=[coord_root], max_file_bytes=262144)
    adapter.sync_external_mailbox(service, layout, now=10.0)

    inbox_path = layout.actor_inbox_path
    cursor_path = inbox_path.parent / ".coordinator_cursor.json"

    # Case A: Cursor already persisted at line 0 with an unconsumed ACK in inbox.
    ack_zero = json.dumps(
        {
            "action": "ack",
            "case_id": case.case_id,
            "item_id": item_zero.item_id,
            "ack_id": "ack-preflight-0",
            "frozen_input_version": "v1",
            "recipient_ack": {"actor_id": "ext_worker", "status": "accepted"},
        }
    )
    inbox_path.write_text(f"{ack_zero}\n", encoding="utf-8")
    cursor_zero = {"processed_lines": 0, "file_size": 0}
    cursor_path.write_text(json.dumps(cursor_zero), encoding="utf-8")

    original_open = mailbox_adapter_mod._mailbox_file

    def failing_open(root, parts, flags):
        if root.joinpath(*parts) == inbox_path:
            _inbox_io_error()
        return original_open(root, parts, flags)

    with monkeypatch.context() as mp:
        mp.setattr(os, "fstat", _fail_inbox_fstat(inbox_path))
        stat_fail_zero = adapter.sync_external_mailbox(service, layout, now=11.0)
    _assert_inbox_io_report(stat_fail_zero, "stat_failed")
    assert json.loads(cursor_path.read_text(encoding="utf-8")) == cursor_zero
    assert store.load_handoff_item(case.case_id, item_zero.item_id).state == "delivered"

    with monkeypatch.context() as mp:
        mp.setattr(mailbox_adapter_mod, "_mailbox_file", failing_open)
        open_fail_zero = adapter.sync_external_mailbox(service, layout, now=12.0)
    _assert_inbox_io_report(open_fail_zero, "open_or_stat_failed")
    assert json.loads(cursor_path.read_text(encoding="utf-8")) == cursor_zero

    clean_zero = adapter.sync_external_mailbox(service, layout, now=13.0)
    assert clean_zero["errors"] == []
    assert clean_zero["acked_item_ids"] == [item_zero.item_id]
    assert json.loads(cursor_path.read_text(encoding="utf-8"))["offset"] == inbox_path.stat().st_size
    assert store.load_handoff_item(case.case_id, item_zero.item_id).state == "acked"

    # Case B: Cursor already at line 1 (skipping an already-quarantined corrupt line),
    # then line 2 carries an unconsumed ACK.
    inbox_path.write_text("{corrupt_line_already_processed\n", encoding="utf-8")
    first_bad = adapter.sync_external_mailbox(service, layout, now=14.0)
    assert len(first_bad["quarantined"]) == 1
    cursor_one = json.loads(cursor_path.read_text(encoding="utf-8"))
    assert cursor_one["offset"] == inbox_path.stat().st_size

    ack_one = json.dumps(
        {
            "action": "ack",
            "case_id": case.case_id,
            "item_id": item_one.item_id,
            "ack_id": "ack-preflight-1",
            "frozen_input_version": "v1",
            "recipient_ack": {"actor_id": "ext_worker", "status": "accepted"},
        }
    )
    with inbox_path.open("a", encoding="utf-8") as handle:
        handle.write(f"{ack_one}\n")

    with monkeypatch.context() as mp:
        mp.setattr(os, "fstat", _fail_inbox_fstat(inbox_path))
        stat_fail_one = adapter.sync_external_mailbox(service, layout, now=15.0)
    _assert_inbox_io_report(stat_fail_one, "stat_failed")
    assert json.loads(cursor_path.read_text(encoding="utf-8")) == cursor_one
    assert store.load_handoff_item(case.case_id, item_one.item_id).state == "delivered"

    with monkeypatch.context() as mp:
        mp.setattr(mailbox_adapter_mod, "_mailbox_file", failing_open)
        open_fail_one = adapter.sync_external_mailbox(service, layout, now=16.0)
    _assert_inbox_io_report(open_fail_one, "open_or_stat_failed")
    assert json.loads(cursor_path.read_text(encoding="utf-8")) == cursor_one

    clean_one = adapter.sync_external_mailbox(service, layout, now=17.0)
    assert clean_one["errors"] == []
    assert clean_one["quarantined"] == []
    assert json.loads(cursor_path.read_text(encoding="utf-8"))["offset"] == inbox_path.stat().st_size
    assert store.load_handoff_item(case.case_id, item_one.item_id).state == "acked"


def test_nw2r2_p1_01_missing_inbox_returns_empty_with_zero_errors(
    tmp_path: Path,
) -> None:
    store = CollaborationStore(tmp_path / "collaboration")
    service = HandoffBoardService(store=store, workspace_root=tmp_path / "workspace")
    coord_root = tmp_path / "mailbox_root"
    coord_root.mkdir(parents=True, exist_ok=True)
    layout = create_external_mailbox_layout(coord_root, "ext_worker")
    adapter = ExternalMailboxAdapter(allowed_roots=[coord_root], max_file_bytes=262144)

    assert not layout.actor_inbox_path.exists()
    msgs, quarantined, _ = adapter._read_actor_batch(layout, {})
    assert msgs == []
    assert quarantined == []

    report = adapter.sync_external_mailbox(service, layout, now=50.0)
    assert report["acked_item_ids"] == []
    assert report["submitted_item_ids"] == []
    assert report["quarantined"] == []
    assert report["errors"] == []
    assert not (layout.actor_inbox_path.parent / ".coordinator_cursor.json").exists()

    # Dangling symlink must still be rejected as SYMLINK_FORBIDDEN rather than treated as missing.
    os.symlink(str(tmp_path / "missing_target.jsonl"), str(layout.actor_inbox_path))
    sym_msgs, sym_quarantined, _ = adapter._read_actor_batch(layout, {})
    assert sym_msgs == []
    assert len(sym_quarantined) == 1
    assert sym_quarantined[0]["error_code"] == "SYMLINK_FORBIDDEN"
