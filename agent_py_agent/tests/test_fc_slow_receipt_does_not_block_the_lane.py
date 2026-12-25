"""回执对账车道：一条办得慢、或者前面几条一直办不完，都不能让后面的永远轮不到。"""
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import input_delivery_service as inputs
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli.gateway_loops import LoopErrorBackoff, _RequestDispatcher
from agent_py_agent.tests.test_pp1118_w2_receipt_diagnostics import _valid_receipt_dict
from agent_py_agent.tests.test_steer_delivery_recovery import _background_input

SLICE_MS = 75


@pytest.fixture
def lane(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    dispatcher = object.__new__(_RequestDispatcher)
    dispatcher.paths = paths
    dispatcher.bootstrap_agent = SimpleNamespace(
        config=SimpleNamespace(retention_scan_slice_ms=SLICE_MS, retention_scan_slice_entries=64))
    dispatcher._reconcile_backoff = LoopErrorBackoff()
    yield dispatcher
    kept_files.close_connections(paths.root, scope="gateway")


def _receipts(paths, *rows):
    for name, state in rows:
        path = inputs.gateway_input_receipt_path(paths, name)
        payload = _valid_receipt_dict(name, state=state)
        write_json_file_atomic(path, payload)
        kept_files.set_pending_cas(path, 1)
        if state == "queued":  # 请求还排着队：这张回执要等它答完才能结清
            write_json_file_atomic(paths.inbox / path.name, payload["prepared_request"])


def _open(paths):
    return {rid for rid, _version in RecoveryPendingIndex(paths.root).page("receipt")}


def _slow(monkeypatch, name, seconds, *, never_done=False):
    """让办理这一条回执的时间走得比一片还长；每次核对时限都看这只钟。"""
    clock = [time.monotonic()]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    read = inputs.read_gateway_input_receipt

    def slow_read(paths, request_id, **kwargs):
        if request_id == name:
            clock[0] += seconds
            if never_done:
                raise BlockingIOError("another writer still holds it")
        return read(paths, request_id, **kwargs)

    monkeypatch.setattr(inputs, "read_gateway_input_receipt", slow_read)


@pytest.mark.parametrize("startup", [True, False])
def test_a_receipt_slower_than_one_slice_is_settled_and_the_rest_follows(lane, monkeypatch, startup):
    names = ["a", *(f"b{i:02d}" for i in range(12))]
    _receipts(lane.paths, *((name, "consumed") for name in names))
    lane._input_reconcile_startup = startup
    _slow(monkeypatch, "a", 0.65)

    for _ in range(6):
        lane._reconcile_lane_step(woken=True)

    assert _open(lane.paths) == set()


def test_a_receipt_that_never_gets_done_gives_way_to_the_others(lane, monkeypatch):
    names = ["a", *(f"b{i:02d}" for i in range(12))]
    _receipts(lane.paths, *((name, "consumed") for name in names))
    lane._input_reconcile_startup = True
    _slow(monkeypatch, "a", 30, never_done=True)

    for _ in range(6):
        lane._reconcile_lane_step(woken=True)

    assert _open(lane.paths) == {"a"}


def test_receipts_still_waiting_in_front_do_not_hide_the_ones_behind(lane):
    waiting = [f"a{i:02d}" for i in range(9)]
    done = [f"z{i:02d}" for i in range(5)]
    _receipts(lane.paths, *((name, "queued") for name in waiting), *((name, "consumed") for name in done))

    for _ in range(4):
        lane._reconcile_lane_step(woken=True)

    assert _open(lane.paths) == set(waiting)


@pytest.mark.parametrize("count", [1, 8, 9, 40])
def test_open_receipts_are_named_only_when_all_of_them_are_named(lane, count):
    names = [f"r{i:02d}" for i in range(count)]
    _receipts(lane.paths, *((name, "queued") for name in names))

    known, named = RecoveryPendingIndex(lane.paths.root).inproc_pending_state("receipt", check_identity=True)

    assert known is True
    assert named == (tuple(names) if count <= 8 else ())


DAY = 86400


def _asked(paths, name, state, days_ago):
    path = inputs.gateway_input_receipt_path(paths, name)
    payload = _valid_receipt_dict(name, state=state)
    payload["prepared_request"]["created_at"] = time.time() - days_ago * DAY
    payload["prepared_payload_digest"] = inputs._prepared_payload_digest(payload["prepared_request"])
    write_json_file_atomic(path, payload)
    kept_files.set_pending_cas(path, 1)
    return payload["prepared_request"]


@pytest.mark.parametrize("state", ["pending", "queued"])
@pytest.mark.parametrize(("days_ago", "runs"), [(0.01, True), (2.6, True), (3.5, False), (20, False)])
def test_an_old_question_is_not_suddenly_run_after_many_days(lane, tmp_path, state, days_ago, runs):
    paths = lane.paths
    asked = _asked(paths, "a", state, days_ago)
    lane.bootstrap_agent = SimpleAgent(
        AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"), prompt_files=[],
                    gateway_per_user_owner_scoping=False), tmp_path / "workspace")

    for _ in range(3):
        lane._reconcile_lane_step(woken=True)

    receipt = inputs.read_gateway_input_receipt(paths, "a")
    assert kept_files.exists(paths.inbox / "a.json") is runs
    assert receipt.state == ("queued" if runs else "terminal_unknown")
    assert _open(paths) == ({"a"} if runs else set())
    assert receipt.prepared_request == asked


def test_an_old_question_that_still_waits_in_the_queue_is_left_alone(lane):
    paths = lane.paths
    write_json_file_atomic(paths.inbox / "a.json", _asked(paths, "a", "queued", 20))

    for _ in range(3):
        lane._reconcile_lane_step(woken=True)

    assert kept_files.exists(paths.inbox / "a.json")
    assert inputs.read_gateway_input_receipt(paths, "a").state == "queued"


@pytest.mark.parametrize(("days_ago", "state", "guidance"), [
    (1, "active_pending", "pending"), (4, "terminal_unknown", "rejected")])
def test_a_message_for_a_task_that_never_reported_its_end_is_settled_after_days(tmp_path, days_ago, state, guidance):
    agent, paths, _other = _background_input(tmp_path, "persistent-task")
    metadata = {"expected_turn_id": "gwreq-later", "channel_message_id": "old", "gateway_input_request_id": "gwreq-msg-old",
                "client_input_digest": "old"}
    agent.conversation_store.guidance.append_once({
        "target_type": "task", "target_id": "persistent-task", "message": "补充要求", "sender": "local-agent",
        "metadata": metadata}, dedupe_key="old")
    asked = {"id": "gwreq-msg-old", "request_id": "gwreq-msg-old", "kind": "ask", "goal": "补充要求",
             "user_id": "local-agent", "metadata": metadata, "created_at": time.time() - days_ago * DAY}
    with inputs.gateway_input_transition(paths, "gwreq-msg-old"):
        receipt, _ = inputs.load_or_prepare_gateway_input_locked(
            paths, request_id="gwreq-msg-old", client_input_digest="old", client_message_id="old",
            guidance_dedupe_key="old", prepared_request=asked)
        inputs.bind_gateway_input_active_locked(paths, receipt, target_turn_id="gwreq-later", guidance_dedupe_key="old")

    inputs.reconcile_gateway_input_receipts(paths, agent)

    assert inputs.read_gateway_input_receipt(paths, "gwreq-msg-old").state == state
    assert agent.conversation_store.guidance.receipt("old").status == guidance
    assert not (paths.inbox / "gwreq-msg-old.json").exists()
    assert not kept_files.exists(paths.inbox / "gwreq-msg-old.json")
