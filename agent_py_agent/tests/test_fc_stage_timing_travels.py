"""派发时记下的阶段时间跟着执行绑定那一笔落盘；收尾再对一次时已经都在，就不再提交。"""
import json

from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_binding import (
    GatewayTaskBindingWriter,
    flush_gateway_request_stages,
    note_gateway_request_stage,
)
from agent_py_agent.agent.runtime_db.repository import request_stage_timing_scope
from agent_py_agent.agent.user_space import kept_files


def _claimed(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    kept_files.enable_gateway_on_startup(paths.root)
    path = paths.processing / "req.json"
    row = {"id": "req", "kind": "ask", "status": "processing", "execution_attempt_id": "gateway-attempt", "lease_epoch": 1,
           "created_at": 1.0, "first_claimed_at": 1.5, "lease_started_at": 1.5}
    write_json_file_atomic(path, row)
    return paths, path, row


def _changes(paths):
    return kept_files.change_token(paths.processing)


def test_stages_of_the_dispatcher_are_written_with_the_binding_and_not_once_more(tmp_path):
    paths, path, row = _claimed(tmp_path)
    dispatched = dict(row)  # 派发方手里的那一份；执行方另外从库里读一份
    before = _changes(paths)
    timing = note_gateway_request_stage(path, dispatched, "dispatched_at", at=2.0)
    timing.update(note_gateway_request_stage(path, dispatched, "owner_agent_ready_at", at=3.0))
    assert _changes(paths) == before  # 只记在手里
    with request_stage_timing_scope(timing):
        executing = read_json_file(path)
        writer = GatewayTaskBindingWriter(request_path=path, request_id="req", request=executing,
                                          execution_attempt_id="gateway-attempt")
        assert writer.bind_conversation_claim("thread-1", wait_started_at=4.0)
        note_gateway_request_stage(path, executing, "lock_acquired_at", at=5.0)
        assert writer.bind_runtime_authority({"invocation_run_id": "req", "task_id": "t", "run_id": "r",
                                              "agent_run_id": "ar", "attempt_id": "a"})
    stored = read_json_file(path)["request_stage_timing"]
    assert {key: stored[key] for key in ("dispatched_at", "owner_agent_ready_at", "lock_wait_started_at", "lock_acquired_at")} == {
        "dispatched_at": 2.0, "owner_agent_ready_at": 3.0, "lock_wait_started_at": 4.0, "lock_acquired_at": 5.0}
    assert (stored["agent_init_ms"], stored["lock_wait_ms"]) == (1000.0, 1000.0)
    bound = _changes(paths)
    assert bound == before + 2
    flush_gateway_request_stages(path, dispatched)
    assert _changes(paths) == bound
    assert read_json_file(path)["request_stage_timing"] == stored


def test_a_turn_that_ends_before_its_binding_still_keeps_its_stages(tmp_path):
    paths, path, row = _claimed(tmp_path)
    dispatched = dict(row)
    note_gateway_request_stage(path, dispatched, "dispatched_at", at=2.0)
    before = _changes(paths)
    flush_gateway_request_stages(path, dispatched)
    assert _changes(paths) == before + 1
    assert read_json_file(path)["request_stage_timing"]["dispatched_at"] == 2.0


def test_stages_of_an_earlier_attempt_are_not_carried_over(tmp_path):
    _, path, row = _claimed(tmp_path)
    timing = note_gateway_request_stage(path, dict(row), "dispatched_at", at=2.0)
    write_json_file_atomic(path, {**row, "execution_attempt_id": "next-attempt", "lease_epoch": 2})
    with request_stage_timing_scope(timing):
        executing = read_json_file(path)
        writer = GatewayTaskBindingWriter(request_path=path, request_id="req", request=executing,
                                          execution_attempt_id="next-attempt")
        assert writer.bind_conversation_claim("thread-1", wait_started_at=4.0)
    stored = read_json_file(path)["request_stage_timing"]
    assert "dispatched_at" not in json.loads(json.dumps(stored)) and stored["execution_attempt_id"] == "next-attempt"
