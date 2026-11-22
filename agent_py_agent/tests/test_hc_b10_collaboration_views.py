import subprocess
import sys
import threading
import time
from dataclasses import asdict
from textwrap import dedent
from uuid import uuid4

import pytest

from agent_py_agent.agent.collaboration.handoff_board import HandoffBoardService
from agent_py_agent.agent.collaboration.history_index import HandoffCoverageError
from agent_py_agent.agent.collaboration.store import CollaborationStore
from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.tests.test_plugin_host_gateway_composition import (
    production_call,
    production_host,  # noqa: F401 pytest fixture
)


def _board(tmp_path):
    store = CollaborationStore(tmp_path / "collaboration")
    board = HandoffBoardService(store, workspace_root=tmp_path)
    return store, board, store.open_case({"thread_id": "thread"}).case_id


def _publish(board, case_id, actor, item_id):
    return board.publish_item(case_id=case_id, request_id="request", responsible_actor=actor,
                              frozen_input_version="v1", item_id=item_id)


def test_handoff_read_does_not_wait_for_write_locks_or_replay(tmp_path, monkeypatch):
    store, board, case_id = _board(tmp_path)
    for item_id in ("one", "two", "three"):
        _publish(board, case_id, "actor", item_id)
    _publish(board, case_id, "other", "elsewhere")
    store_history = store.history_index
    inventory = set(store.root.rglob("*"))

    def fail(*args, **kwargs):
        pytest.fail("交接板读调用进入修复或原账本回放")

    monkeypatch.setattr(store, "case_handoff_items_report", fail)
    monkeypatch.setattr(store_history, "connect", fail)
    with store.handoff_case_lock(case_id):
        path = store._case_path(case_id)
        with locked_json_path(path):
            results = board.list_items(case_id=case_id, state="published", responsible_actor="actor", limit=2)
            assert [item["item_id"] for item in results["items"]] == ["one", "two"]
            assert results["total_count"] == 3
            second = board.list_items(case_id=case_id, state="published", responsible_actor="actor", limit=2,
                                      cursor=results["next_cursor"])
            assert [item["item_id"] for item in second["items"]] == ["three"]
            assert second["next_cursor"] is None
    # 测试持有的是原写锁，读端不创建任何额外文件。
    assert set(store.root.rglob("*")) == inventory


def test_handoff_failed_projection_reports_pending_until_writer_repairs(tmp_path, monkeypatch):
    store, board, case_id = _board(tmp_path)
    _publish(board, case_id, "actor", "open")
    def interrupted(*args, **kwargs):
        raise OSError("publication interrupted after canonical append")

    with monkeypatch.context() as scope:
        scope.setattr(store.history_index, "publish_handoffs", interrupted)
        with pytest.raises(OSError, match="publication interrupted"):
            _publish(board, case_id, "actor", "remaining")
        with pytest.raises(HandoffCoverageError, match="HANDOFF_COVERAGE_UNAVAILABLE"):
            board.list_items(state="published")
    store.repair_handoff_projection()
    assert [item["item_id"] for item in board.list_items(state="published")["items"]] == ["open", "remaining"]


def test_cold_missing_index_read_never_repairs(tmp_path):
    store, board, case_id = _board(tmp_path)
    _publish(board, case_id, "actor", "open")
    store.history_index.path.unlink()
    with pytest.raises(HandoffCoverageError, match="HANDOFF_COVERAGE_UNAVAILABLE"):
        board.list_items(case_id=case_id)
    assert not store.history_index.path.exists()
    store.repair_handoff_projection()
    assert [item["item_id"] for item in board.list_items()["items"]] == ["open"]


def test_mixed_writer_lock_keeps_legacy_inode(tmp_path):
    store, _, case_id = _board(tmp_path)
    path = store.handoff_items_dir / f"{case_id}.lock"
    attempted = threading.Event()
    entered = threading.Event()

    def enter_with_new_writer():
        attempted.set()
        with store.handoff_case_lock(case_id):
            entered.set()

    store.handoff_items_dir.mkdir()
    code = dedent("""
        import pathlib
        import sys
        sys.path.insert(0, ".")
        from agent_py_agent.agent.common.json_io import locked_json_path
        with locked_json_path(pathlib.Path(sys.argv[1])):
            print("locked", flush=True)
            sys.stdin.readline()
    """)
    with subprocess.Popen([sys.executable, "-c", code, str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True) as old:
        try:
            assert old.stdout.readline().strip() == "locked"
            sidecar = path.with_name(path.name + ".lock")
            inode = sidecar.stat().st_ino
            worker = threading.Thread(target=enter_with_new_writer)
            worker.start()
            assert attempted.wait(2)
            assert not entered.wait(0.05)
        finally:
            old.stdin.close()
            old.wait(timeout=10)
    worker.join(2)
    assert entered.is_set()
    assert sidecar.stat().st_ino == inode


def test_plugin_pending_inputs_pages_over_1025_unrelated_records(request, monkeypatch):
    from agent_py_agent.agent.gateway_parts.model_control_cards import (
        _record_path,
        _write_model_control_record,
    )
    from agent_py_agent.agent.path_access_policy import PRIVATE_INTERACTIONS_OWNER_PARTS
    from agent_py_agent.agent.plugin_host import gateway_pending
    from agent_py_agent.agent.user_space.interaction_refs import sign_interaction_reference
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    host = request.getfixturevalue("production_host")
    target = production_call(host, "conversations.threads.create", {"title": "目标线程"},
                             key="b10_create_thread_target", status=201)["thread_id"]
    other = production_call(host, "conversations.threads.create", {"title": "无关线程"},
                            key="b10_create_thread_other", status=201)["thread_id"]
    home = host[2].home_dir
    card_dir = home.joinpath(*PRIVATE_INTERACTIONS_OWNER_PARTS)
    card_dir.mkdir(parents=True, exist_ok=True)
    expires_at = time.time() + 3600
    # 真实生产先发签名，随后提交首张卡，key.json 不能被视为遗留私卡。
    from agent_py_agent.agent.user_space.interaction_refs import interaction_key
    interaction_key(home, create=True)
    def write(path, row):
        with locked_json_path(path):
            _write_model_control_record(path, row)

    for index in range(1025):
        row = {"kind": "model_configuration", "thread_id": other, "expires_at": expires_at, "status": "active"}
        write(card_dir / f"unrelated-{index}.json", row)
    targets = {}
    for identifier in (str(uuid4()), str(uuid4())):
        payload = {"kind": "model_configuration", "owner": asdict(OwnerIdentity.local_main()),
                   "thread_id": target, "channel": "feishu", "actor_id": "actor", "expires_at": expires_at,
                   "control_id": identifier}
        row = {**payload, "reference": sign_interaction_reference(home, payload), "status": "active"}
        path = _record_path(home, identifier)
        targets[path] = row
        write(path, row)

    def unexpected_scan(*args, **kwargs):
        pytest.fail("正确覆盖的目标线程读取了旧目录")

    monkeypatch.setattr(gateway_pending, "runtime_rows", unexpected_scan)
    action = "interactions.pending_inputs.list"
    query = {"thread_id": target, "limit": 1}
    first = production_call(host, action, query)
    assert len(first["items"]) == 1 and first["next_cursor"] and first["complete"] is False, first
    second = production_call(host, action, {**query, "cursor": first["next_cursor"]})
    assert len(second["items"]) == 1 and not second["next_cursor"] and second["complete"] is True, second
    assert second["items"][0]["interaction_id"] != first["items"][0]["interaction_id"]
    assert second["snapshot_id"] == first["snapshot_id"]
    for row in first["items"] + second["items"]:
        assert row["thread_id"] == target and row["kind"] == "model_selection"
        assert "reference" not in row and "payload" not in row
    # 每张单独可读，两张同页超过原记录累计预算，继续游标保留第二张。
    with monkeypatch.context() as scope:
        scope.setattr(gateway_pending, "RUNTIME_RECORD_MAX_BYTES", max(path.stat().st_size for path in targets))
        bytes_query = {"thread_id": target, "limit": 2}
        bounded = production_call(host, action, bytes_query)
        assert len(bounded["items"]) == 1 and bounded["next_cursor"], bounded
        resumed = production_call(host, action, {**bytes_query, "cursor": bounded["next_cursor"]})
        assert len(resumed["items"]) == 1 and resumed["complete"], resumed

    from agent_py_agent.tests.test_plugin_host_v2_grants import http_request

    path, row = next(iter(targets.items()))
    write(path, {**row, "status": "cancelled"})
    code, failure = http_request(host[0], host[1], {
        "schema": "plugin_host_call.v2", "action": action, "payload": {**query, "cursor": first["next_cursor"]},
    })
    assert code == 409 and failure["error"]["code"] == "CURSOR_EXPIRED", failure
