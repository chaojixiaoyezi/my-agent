"""1117 旧终态与 1208 续写的监控、投递，接管后及重开时都能读到。"""

import json
import os
import tarfile
from decimal import Decimal
from pathlib import Path

import pytest

from agent_py_agent.agent.adapter.delivery import GatewayReplyDeliveryStore
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts import io, recovery, runtime_file_retention
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.scheduler.repository import SchedulerRepository
from agent_py_agent.agent.user_space import kept_files

ARCHIVE = Path(__file__).with_name("fixtures") / "upgrade_1208.tar.xz"
LOCAL = "local/main"
BLUE = "providers/feishu/users/ou_blue"
REQUEST = "gwreq-msg-57635883c66890f58bb32537756767ac"


@pytest.fixture
def recorded(tmp_path):
    assert ARCHIVE.stat().st_size < 1_000_000
    with tarfile.open(ARCHIVE, "r:xz") as archive:
        archive.extractall(tmp_path, filter="data")
        # tarfile 解包使用浮点秒，完成凭据逐纳秒核对三个文件。
        for entry in archive:
            stamp = int(Decimal(entry.pax_headers["mtime"]) * 10**9)
            os.utime(tmp_path / entry.name, ns=(stamp, stamp))
    paths = gateway_paths_from_root(tmp_path / "owners" / LOCAL / "workspace/runtime/services/gateway")
    with kept_files.writable_process_scope(True):
        try:
            yield tmp_path / "owners", paths
        finally:
            kept_files.close_connections()


def _conversation(owners, identity, count, last):
    (work,) = (owners / identity / "workspace/runtime/workspaces").iterdir()
    store = ConversationStore(work / "conversations", initialize=False)
    threads, errors = store.threads.list_report(limit=0)
    assert not errors
    (thread,) = threads
    assert thread.owner_id == identity
    messages = []
    assert not store.messages.visit_all_report(thread.thread_id, messages.append)
    assert len(messages) == len({m.message_id for m in messages}) == count
    assert messages[-1].content == last
    return thread.thread_id


def test_recorded_home_after_takeover_and_reopen(recorded):
    owners, paths = recorded
    for _ in range(2):
        kept_files.enable_gateway_on_startup(paths.root)
        local = _conversation(owners, LOCAL, 6, "已核对样本 main-early")
        blue = _conversation(owners, BLUE, 8, "已核对样本 ou_blue-mon-later")
        terminal = io.read_json_file_report(paths.terminal / f"{REQUEST}.json")
        assert not terminal.load_error
        assert terminal.payload["conversation_claim"]["thread_id"] == local
        response = io.read_json_file_report(io.gateway_response_path(paths, REQUEST))
        assert not response.load_error
        assert response.payload == terminal.payload["terminal_response"]
        assert response.payload["status"] == "done" and response.payload["response"] == "已核对样本 main-aged"
        data = owners / BLUE / "data"
        repo = SchedulerRepository(data / "scheduler", owner_provider="feishu", owner_kind="user",
                                   owner_id=BLUE, default_timezone="UTC")
        jobs, errors = repo.list_jobs()
        assert not errors
        (job,) = jobs
        assert job["name"] == "ou_blue-mon-later" and job["thread_id"] == blue
        assert job["status"] == "paused" and job["run_count"] == 4
        replies = GatewayReplyDeliveryStore(data / "channel-delivery")
        (waiting,) = replies.pending()
        assert waiting.user_id == "ou_blue" and waiting.delivery_attempts == 1
        assert waiting.request_id.startswith("host-delivery:send_message:135692ef")
        assert not replies.was_sent(waiting.stable_id)
        kept_files.close_connections()


@pytest.mark.parametrize("invalid", [None, "response", "projection_stamp", "kept_revisions", "settlement_pending"])
def test_imported_completion_requires_all_original_evidence(recorded, monkeypatch, invalid):
    _, paths = recorded
    name = REQUEST + ".json"
    canonical, shown, response = paths.terminal / name, paths.done / name, paths.responses / name
    marker = paths.root / "projection_state/terminal_complete" / name
    proof = json.loads(marker.read_bytes())
    assert "kept_revisions" not in proof
    now = proof["updated_at"] + 14 * 86400
    monkeypatch.setattr(recovery.time, "time", lambda: now)
    if invalid == "response":
        raw = response.read_bytes()
        response.write_bytes(raw.replace(b"main-aged", b"main-edit"))
        assert len(raw) == response.stat().st_size and raw != response.read_bytes()
        stamp = proof["response_stamp"]["mtime_ns"]
        os.utime(response, ns=(stamp, stamp))
    elif invalid:
        if invalid == "projection_stamp":
            proof[invalid]["mtime_ns"] += 1
        elif invalid == "kept_revisions":
            proof[invalid] = {key: 0 for key in proof if key.endswith("_stamp")}
        else:
            proof[invalid] = True
        marker.write_text(json.dumps(proof))
    original = {path: path.read_bytes() for path in (canonical, shown, response)}
    kept_files.enable_gateway_on_startup(paths.root)
    assert recovery._terminal_projection_current_marker(paths, canonical) is None
    projected, errors = recovery.repair_gateway_terminal_projections(paths, agent=None)
    assert projected == 0
    assert all(kept_files.read(path) == raw for path, raw in original.items())
    pending = kept_files.row_versions(paths.root, "gateway_request_terminal", [name])[name][-1]
    if invalid:
        assert [error["error_code"] for error in errors] == ["GATEWAY_OLD_TERMINAL_PROJECTION_UNPROVEN"]
        assert pending == 2 and json.loads(kept_files.read(marker)) == proof
        return
    assert not errors
    assert pending == 0
    bound = recovery._terminal_projection_current_marker(paths, canonical)
    assert bound.pop("kept_revisions") and bound == proof
    result = runtime_file_retention.compact_legacy_gateway_terminal_slice(paths, unlink_grace_seconds=0, now=now)
    assert not result["errors"] and result["unlinked"] == 4
    kept_files.close_connections()
    for path, raw in original.items():
        assert not kept_files.exists(path)
        assert io.read_json_snapshot(path).payload == json.loads(raw)


def test_imported_proof_cannot_bind_concurrently_replaced_response(recorded, monkeypatch):
    from agent_py_agent.agent.gateway_parts import response_renderer

    _, paths = recorded
    name = REQUEST + ".json"
    marker = paths.root / "projection_state/terminal_complete" / name
    proof = marker.read_bytes()
    monkeypatch.setattr(recovery.time, "time", lambda: json.loads(proof)["updated_at"] + 14 * 86400)
    kept_files.enable_gateway_on_startup(paths.root)
    response = paths.responses / name
    before = kept_files.stat_file(response)
    project = response_renderer.project_gateway_terminal_display

    def replace_between_read_and_commit(record):
        kept_files.write(response, kept_files.read(response), mtime_ns=before.st_mtime_ns)
        return project(record)

    monkeypatch.setattr(response_renderer, "project_gateway_terminal_display", replace_between_read_and_commit)
    recovery.repair_gateway_terminal_projections(paths, agent=None)
    assert kept_files.stat_file(response).revision != before.revision
    assert kept_files.read(marker) == proof
    assert kept_files.row_versions(paths.root, "gateway_request_terminal", [name])[name][-1] == 1
