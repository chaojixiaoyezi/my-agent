"""S1-1（V2-W1）：会话判空只对候选记录计数。

杂项文件（锁、分块、审批目录）不占核读名额；候选记录超过上限时仍 fail-closed，并在 coverage_gaps 里给出缺口诊断码。
"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.gateway_parts import control_service
from agent_py_agent.agent.gateway_parts.control_service import (
    GatewayControlScope,
    build_gateway_status_snapshot,
)
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

KEPT_VIEW = False


@pytest.fixture(autouse=True)
def _legacy_disk_layout():
    with kept_files.writable_process_scope(False):
        yield

_CAP = control_service._STATUS_VIEW_MAX_QUEUE_ENTRIES


def _record(request_id, actor, conversation, *, status):
    return {"id": request_id, "kind": "ask", "status": status, "user_id": actor, "prompt": request_id,
            "conversation": {"channel": "feishu", "channel_conversation_id": conversation,
                             "canonical_user_id": actor, "channel_user_id": actor}}


@pytest.fixture(params=["processing", "inbox"])
def spool(request, tmp_path):
    paths = gateway_paths_from_root(tmp_path / "spool")
    for folder in (paths.inbox, paths.processing):
        folder.mkdir(parents=True, exist_ok=True)
    processing = request.param == "processing"
    folder = paths.processing if processing else paths.inbox
    status = "processing" if processing else "pending"
    source = "PROCESSING" if processing else "QUEUE"
    return paths, folder, status, source, tmp_path


def _junk(folder, count):
    (folder / ".approvals").mkdir(exist_ok=True)
    for index in range(count):
        (folder / f"junk-{index:04d}{'.chunks' if index % 2 else '.lock'}").write_text("")


def _foreign(folder, count, status):
    for index in range(count):
        actor, conversation = ("bob", "session") if index % 2 else ("alice", "other-session")
        write_json_file_atomic(folder / f"foreign-{index:04d}.json",
                               _record(f"foreign-{index:04d}", actor, conversation, status=status))


def _snapshot(paths, root):
    scope = GatewayControlScope("alice", "feishu", "session")
    return build_gateway_status_snapshot(paths, scope, AgentConfig(), root / "cold-home",
                                         OwnerIdentity.provider_user("feishu", "alice"))


def test_non_json_entries_do_not_consume_the_candidate_cap(spool):
    paths, folder, status, _source, root = spool
    _junk(folder, 300)
    _foreign(folder, 40, status)
    result, coverage = _snapshot(paths, root)
    assert result["ok"] is True and result["task_status"]["state"] == "idle", result
    assert coverage == "partial" and "coverage_gaps" not in result


def test_more_candidates_than_the_cap_stay_fail_closed_with_a_gap_code(spool):
    paths, folder, status, _source, root = spool
    # S5-1：判空只读本 owner 分片，别人的在途记录超过上限也不再使本会话变成未知。
    for index in range(_CAP + 1):
        write_json_file_atomic(folder / f"foreign-{index:04d}.json",
                               _record(f"foreign-{index:04d}", f"bob-{index}", "session", status=status))
    result, coverage = _snapshot(paths, root)
    assert result["ok"] is True and result["task_status"]["state"] == "idle", result
    # 本会话自己的候选超过上限仍 fail-closed，并给出分片截断缺口码。
    for index in range(_CAP + 1):
        write_json_file_atomic(folder / f"own-{index:04d}.json",
                               _record(f"own-{index:04d}", "alice", "other-session", status=status))
    result, coverage = _snapshot(paths, root)
    assert coverage == "unknown" and result["error_code"] == "CONVERSATION_STATUS_COVERAGE_UNKNOWN", result
    assert result["coverage_gaps"] == ["STATUS_ACTIVE_INDEX_SHARD_TRUNCATED"]


def test_own_record_behind_many_non_json_entries_is_found(spool):
    paths, folder, status, _source, root = spool
    _junk(folder, 200)
    write_json_file_atomic(folder / "mine.json", _record("mine", "alice", "session", status=status))
    result, _coverage = _snapshot(paths, root)
    expected = "running" if status == "processing" else "queued"
    assert result["ok"] is True and result["task_status"]["state"] == expected, result


def test_unreadable_candidate_names_its_gap(spool):
    paths, folder, status, source, root = spool
    # S5-1：认不出 owner 的坏直投不属于任何会话，不再拖累别人的判空；本会话自己的记录坏了仍给原缺口码。
    (folder / "broken.json").write_text("{not json")
    result, coverage = _snapshot(paths, root)
    assert result["ok"] is True and result["task_status"]["state"] == "idle", result
    write_json_file_atomic(folder / "mine.json", _record("mine", "alice", "session", status=status))
    (folder / "mine.json").write_text("{not json")
    result, coverage = _snapshot(paths, root)
    assert coverage == "unknown" and result["coverage_gaps"] == [f"STATUS_{source}_RECORD_UNREADABLE"], result


def test_two_active_records_and_store_failures_name_their_gaps(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / "spool")
    for request_id in ("first", "second"):
        write_json_file_atomic(paths.processing / f"{request_id}.json",
                               _record(request_id, "alice", "session", status="processing"))
    result, coverage = _snapshot(paths, tmp_path)
    assert coverage == "unknown" and result["coverage_gaps"] == ["STATUS_PROCESSING_MULTIPLE_ACTIVE"], result

    for request_id in ("first", "second"):
        (paths.processing / f"{request_id}.json").unlink()

    def unavailable(*_args, **_kwargs):
        raise OSError("fixture: control store unavailable")

    monkeypatch.setattr(control_service, "authenticated_control_store", unavailable)
    result, coverage = _snapshot(paths, tmp_path)
    assert coverage == "unknown" and result["coverage_gaps"] == ["STATUS_STORE_UNAVAILABLE"], result
    # 缺口只随本次快照返回，不留在调用线程的上下文里。
    assert control_service._STATUS_COVERAGE_GAPS.get() is None
