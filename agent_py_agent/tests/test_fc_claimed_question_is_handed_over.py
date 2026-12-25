"""问题已经写成“处理中”，后面的记账或通知出了错（例如系统一时打不开文件）：照常交给执行器，不能停在“处理中”没人接。"""
from __future__ import annotations

import errno

import pytest

from agent_py_agent.agent.gateway_parts import queue_service, request_event_hub, request_timeline
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_gateway_request
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred
from agent_py_agent.agent.user_space import kept_files

NOTES = {
    "notify": (request_event_hub, "notify_committed", lambda: RuntimeDatabaseDeferred("fd_reserve_exhausted")),
    "timeline": (request_timeline, "stamp_claim", lambda: RuntimeDatabaseDeferred("fd_reserve_exhausted")),
    "old lock file": (queue_service, "release_moved_lock_sidecar", lambda: OSError(errno.EMFILE, "too many open files")),
}


@pytest.mark.parametrize("kept", [True, False])
@pytest.mark.parametrize("note", NOTES)
def test_a_claimed_question_is_returned_although_a_note_fails(tmp_path, monkeypatch, capsys, kept, note):
    with kept_files.writable_process_scope(kept):
        paths = gateway_paths_from_root(tmp_path / "gateway")
        queue_service.ensure_gateway_folders(paths)
        queued = write_gateway_request(paths, {"id": "gwreq-claimed", "kind": "ask", "prompt": "在吗", "save": False})
        module, name, error = NOTES[note]

        def fails(*_, **__):
            raise error()

        with monkeypatch.context() as patch:
            patch.setattr(module, name, fails)
            claim = queue_service.claim_request(paths, queued)
        assert claim is not None and claim.request_id == "gwreq-claimed"
        stored = read_json_file(claim.path)
        assert (stored["status"], stored["execution_attempt_id"]) == ("processing", claim.execution_attempt_id)
        assert "note_claimed_gateway_request" in "".join(capsys.readouterr())


# 函数用途: 领取人核对用的身份和写进去的那一份是同一版，后面的核对不会把刚领的问题当成别人的。
@pytest.mark.parametrize("kept", [True, False])
def test_the_identity_of_the_claim_is_the_one_that_was_stored(tmp_path, kept):
    with kept_files.writable_process_scope(kept):
        paths = gateway_paths_from_root(tmp_path / "gateway")
        queue_service.ensure_gateway_folders(paths)
        claim = queue_service.claim_request(paths, write_gateway_request(paths, {
            "id": "gwreq-identity", "kind": "ask", "prompt": "在吗", "save": False}))
        assert claim.source_identity == queue_service.claimed_file_identity(claim.path)
