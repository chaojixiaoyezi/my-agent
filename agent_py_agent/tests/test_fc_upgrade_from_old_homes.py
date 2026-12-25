"""1117 旧终态与 1208 续写的监控、投递，接管后及重开时都能读到。"""

import os
import tarfile
from decimal import Decimal
from pathlib import Path

import pytest

from agent_py_agent.agent.adapter.delivery import GatewayReplyDeliveryStore
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts import io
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
