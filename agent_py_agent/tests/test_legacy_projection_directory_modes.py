"""只读投影的目录权限合同，覆盖本地与飞书使用的同一规范 owner 路径。"""

import os
import stat
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import append_private_jsonl_records_unlocked
from agent_py_agent.agent.conversation.background_agent_quota import BackgroundAgentQuota
from agent_py_agent.agent.conversation.background_idle_evidence import (
    _child_evidence,
)
from agent_py_agent.agent.conversation.models import MessageLogEntry
from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts.history_ledger import GatewayHistoryLedger
from agent_py_agent.agent.gateway_parts.input_delivery_service import (
    GatewayInputReceipt,
    _steer_replay_user_message_committed,
)
from agent_py_agent.agent.io.readonly_sqlite import ProjectionReadUnavailableError
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.scheduler.repository import SchedulerRepository
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space.home_indexes import (
    _read_current_task_ref,
    lookup_task_ref,
    task_ref_lookup_scope,
)
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.tests.test_p0_background_agent_quota_tiers import _create, _service
from agent_py_agent.tests.test_res_w14_scheduler_history_self_heal import (
    _create_job,
    _finish_due_run,
    _maintain_until_complete,
)
from agent_py_agent.tests.test_stage12_im_task_sender_index import _finish_refresh

pytestmark = pytest.mark.skipif(os.name != "posix", reason="该合同使用 POSIX 目录权限")


@pytest.fixture(params=(OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_legacy")),
                ids=("local-main", "feishu-user"))
def owner(request, tmp_path):
    return ensure_owner_home(tmp_path / ".my-agent", request.param)


@pytest.fixture(params=(0o755, 0o775), ids=("legacy-0755", "group-writable-0775"))
def read_mode(request):
    return request.param


def _legacy(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o755)


def _set_read_mode(directory, read_mode):
    assert stat.S_IMODE(directory.stat().st_mode) == 0o755
    directory.chmod(read_mode)


def _assert_refused(error):
    assert error.reason in {"projection_permission_repair_required", "projection_path_access_denied"}
    assert error.effect_outcome == "not_started"


def test_steer_replay_reads_committed_history(owner, read_mode):
    directory = owner.home_dir / "conversations"
    _legacy(directory)
    store = ConversationStore(directory)
    thread = store.threads.create(owner_id=owner.owner_id, canonical_user_id="sender")
    receipt = GatewayInputReceipt(
        request_id="steer-replay-legacy",
        client_input_digest="input-digest",
        client_message_id="committed-message",
        state="terminal_unknown",
        prepared_request={"metadata": {"thread_id": thread.thread_id}},
        prepared_payload_digest="payload-digest",
        guidance_dedupe_key="guidance-key",
    )
    entry = MessageLogEntry(
        receipt.client_message_id, thread.thread_id, "user", "续跑原消息",
        channel=owner.identity.provider, channel_message_id=receipt.client_message_id,
        metadata={"gateway_request_id": receipt.request_id},
    )
    append_private_jsonl_records_unlocked(store.storage.message_path(thread.thread_id), [entry.to_dict()], sort_keys=True)
    ledger = GatewayHistoryLedger(store)
    with ledger.connection() as conn:
        assert ledger.catch_up(conn, thread.thread_id)
    assert stat.S_IMODE(ledger.path.stat().st_mode) == 0o600

    _set_read_mode(directory, read_mode)
    if read_mode == 0o755:
        assert _steer_replay_user_message_committed(receipt, store)
    else:
        with pytest.raises(ProjectionReadUnavailableError) as caught:
            _steer_replay_user_message_committed(receipt, store)
        _assert_refused(caught.value)
    assert stat.S_IMODE(directory.stat().st_mode) == read_mode


def test_published_session_task_pages_and_sent_lookup(owner, read_mode):
    directory = owner.home_dir / "conversations"
    _legacy(directory)
    tasks = ConversationStore(directory).session_tasks
    task = tasks.create(SessionTaskDraft("sender", "receiver", "当前待派发任务"))
    _finish_refresh(tasks)
    _set_read_mode(directory, read_mode)

    page = tasks.list_page(target_thread_id="receiver", projection_only=True)
    sent = tasks.active_sent_tasks("sender", limit=1)
    if read_mode == 0o755:
        assert page["coverage"] == "complete" and page["items"] == [task]
        assert sent == {"items": [task], "complete": True, "unreadable": False}
    else:
        assert page["coverage"] == "unavailable" and not page["items"]
        assert sent["unreadable"] and not sent["complete"] and not sent["items"]
    assert stat.S_IMODE(directory.stat().st_mode) == read_mode


def test_background_quota_observation(owner, read_mode):
    directory = owner.home_dir / "conversations"
    _legacy(directory)
    service, actor, _ = _service(owner.root, owner.identity, AgentConfig(), channel=owner.identity.provider)
    _create(service, actor, "live-background-agent")
    _set_read_mode(directory, read_mode)

    projection = service._read_quota_projection()
    if read_mode == 0o755:
        assert projection["coverage"] == "complete" and projection["used"] == 1
    else:
        assert projection["coverage"] == "unknown" and projection["used"] is None
    assert stat.S_IMODE(BackgroundAgentQuota(service).path.parent.stat().st_mode) == read_mode


def test_scheduler_terminal_proof(owner, read_mode):
    directory = owner.scheduler_dir
    _legacy(directory)
    repository = SchedulerRepository(
        directory, owner_provider=owner.identity.provider, owner_kind=owner.identity.owner_kind, owner_id=owner.owner_id,
    )
    _create_job(repository, now=1_000, name="before-cutoff")
    run_id = _finish_due_run(repository, now=1_061, delivery_status="local_only")
    _maintain_until_complete(repository)
    _set_read_mode(directory, read_mode)

    proof = repository._history_index.terminal_run_proof(run_id, thread_id="thread-res-w14", cutoff=2_000)
    if read_mode == 0o755:
        assert proof["status"] == "settled", proof
        assert proof["owner"]["id"] == owner.owner_id
    else:
        assert proof["status"] == "unknown" and proof["reason"] == "SCHEDULER_PROOF_READ_FAILED"
        assert proof["error_type"] == "ProjectionReadUnavailableError"
        assert proof["side_effects"] == "not_started"
    assert stat.S_IMODE(directory.stat().st_mode) == read_mode


def test_runtime_idle_child_proof(owner, read_mode):
    directory = owner.home_dir
    _legacy(directory)
    path = runtime_db_path(directory)
    runtime = RuntimeRepository(path)
    task = runtime.create_task(owner_id=owner.owner_id, thread_id="unrelated-thread")
    run = runtime.create_task_run(task_id=task["task_id"])
    runtime.create_agent_run(task_run_id=run["task_run_id"], run_id="live-unrelated-root")
    thread = SimpleNamespace(owner_id=owner.owner_id, thread_id="candidate-thread")
    host = SimpleNamespace(
        home_paths=SimpleNamespace(owner_home_dir=directory),
        idle_subagent_workspace=directory / "subagents",
    )
    # 先缓存已完成证明，再只改目录权限。缓存不得跳过对新权限的核验。
    accepted = _child_evidence(host, thread)
    assert any(source == path and stamp is not None for source, stamp in accepted)
    _set_read_mode(directory, read_mode)

    if read_mode == 0o755:
        assert _child_evidence(host, thread)
    else:
        with pytest.raises(ProjectionReadUnavailableError) as caught:
            _child_evidence(host, thread)
        _assert_refused(caught.value)
    assert stat.S_IMODE(directory.stat().st_mode) == read_mode


def test_task_reference_cache_read(owner, read_mode):
    directory = owner.cache_dir
    _legacy(directory)
    task_id = "absent-task-in-current-projection"
    result = lookup_task_ref(owner, task_id)
    assert result["coverage"]["index_complete"]
    _set_read_mode(directory, read_mode)

    cached = _read_current_task_ref(task_ref_lookup_scope(owner), task_id)
    if read_mode == 0o755:
        assert cached is not None and cached["coverage"]["index_complete"]
        assert cached["status"] == result["status"] and cached["paths"] == result["paths"]
    else:
        assert cached is None
    assert stat.S_IMODE(directory.stat().st_mode) == read_mode
