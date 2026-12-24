"""同一合成 owner 的两个合法定时轮：只注入一个原件的普通 EIO。"""
from __future__ import annotations

import errno
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter import feishu
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.conversation.channels import LOCAL_AGENT_USER_ID, LOCAL_CHAT_CHANNEL
from agent_py_agent.agent.conversation.host_actor import actor_from_scope
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.delivery import DeliveryService, build_default_channel_registry
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.identity_store import remember_feishu_display_name
from agent_py_agent.tests.test_scheduler_claim_projection_receipts import claim_projected_wake

KEPT_VIEW = False


@pytest.fixture(autouse=True)
def _legacy_loose_wake_files():
    with kept_files.writable_process_scope(False):
        yield

_FIRST, _PEER = "首轮自己的例行检查", "同户另一项例行检查"
_OWNER_ID = "ou_own_scope_synthetic"


def _setup(tmp_path, monkeypatch, owner):
    external = owner == "feishu"
    options = (dict(my_agent_owner_provider="feishu", my_agent_owner_kind="user", my_agent_owner_id=_OWNER_ID)
               if external else {})
    agent = SimpleAgent(AgentConfig(model_backend="echo", enable_tools=False, enable_plugins=False,
                                    my_agent_home=str(tmp_path / "home"), **options), tmp_path)
    registry = build_default_channel_registry(agent.config)
    sent = []
    if external:
        assert remember_feishu_display_name(agent.home_paths, open_id=_OWNER_ID, display_name="单个合成户")
        adapter = feishu.FeishuAdapter({"feishu_session_lock_enabled": False})
        monkeypatch.setattr(adapter, "_get_tenant_access_token", lambda: "synthetic-recording-only")

        def record(_method, _path, body, _token):
            assert body["receive_id"] == _OWNER_ID
            sent.append(json.loads(body["content"])["text"])
            return {"code": 0, "data": {"message_id": f"om_synthetic_{len(sent)}"}}

        monkeypatch.setattr(feishu, "_feishu_msg_api_with_retry", record)
        registry.register_adapter("feishu", adapter, capabilities=registry.capabilities_for("feishu"))
    agent.delivery_service = DeliveryService(registry)
    channel = "feishu" if external else LOCAL_CHAT_CHANNEL
    user = _OWNER_ID if external else LOCAL_AGENT_USER_ID
    conversation = _OWNER_ID if external else "default"
    source = agent.conversation_store.threads.get_or_create({
        "channel": channel, "channel_conversation_id": conversation, "channel_user_id": user,
        "canonical_user_id": user, "owner_id": agent.home_paths.owner_id,
        "owner_home": str(agent.home_paths.owner_home_dir),
    })
    scope = SimpleNamespace(channel=channel, channel_conversation_id=conversation, channel_user_id=user)

    def notices():
        return list(sent) if external else [
            m.content for m in agent.conversation_store.messages.recent(source.thread_id) if m.role == "assistant"
        ]

    return agent, source, scope, notices


def _due_wait(agent, thread, scope, name):
    repo, service = agent.scheduler_repository, agent.scheduler_service
    params = RunParams(request_id=name, task_attributes={"conversation_thread_id": thread.thread_id})
    if scope.channel == "feishu":
        params.host_channel_actor = actor_from_scope(agent, scope, thread.thread_id, name)
        params.task_attributes["host_channel_actor"] = {"channel": scope.channel, "actor_id": scope.channel_user_id,
                                                     "conversation_id": scope.channel_conversation_id}
    agent._current_run_params = params
    result = ScheduleTool(agent).execute({"action": "create", "name": name, "description": "固定测试",
                                          "prompt": "读合成状态", "schedule_kind": "every", "every_seconds": 600})
    assert result.ok, result.output
    job_id = json.loads(result.output)["job"]["job_id"]
    job = repo.get_job(job_id)
    due = job["next_run_at"] + 1
    service.enqueue_ready_runs(now=due)
    (run,) = (r for r in repo.queued_runs(now=due + 300) if r["job_id"] == job_id)
    ready = max(due, run["dispatch_after"])
    service.enqueue_ready_runs(now=ready)
    wake = next(r for r in agent.conversation_store.wakes.pending() if r.root_task_id == run["run_id"])
    claim = claim_projected_wake(service, wake, now=ready)
    repo.mark_run_running(run["run_id"], claim.claim_id)
    service.park_waiting(claim)
    # 固化只读测试策略，不改唤醒原件、不构造其他归属的执行。
    with repo._mutation_scope() as (store, admission):
        store["runs"][run["run_id"]]["effect_policy"] = "read_only"
        repo._write_store_unlocked(store, admission)
    run = repo.get_active_run(run["run_id"])
    assert (run["status"], run["trigger"]) == ("waiting", "due")
    return run


def _advance(agent, start):
    for step in range(10):
        for _ in range(4):
            service = agent.scheduler_service
            service.prepare_tick_slice(
                now=start + step * 305, deadline=time.monotonic() + .075, limit=16, notify=lambda: None,
            )
            future = service.round_supervision.future
            if future is not None:
                future.result(timeout=10)


def _run_rows(repo, runs):
    summaries = []
    for run in runs:
        live = repo.get_active_run(run["run_id"])
        if live is not None:
            watch = live["watchdog"]
            summaries.append((live["status"], watch.get("state"), watch.get("wake_read_failures", 0),
                              bool(watch.get("wake_decision")), bool(live.get("cancel_requested_at"))))
        else:
            history, errors = repo.history(job_id=run["job_id"])
            assert not errors
            (terminal,) = (r for r in history if r["run_id"] == run["run_id"])
            summaries.append((terminal["status"], terminal["error_code"]))
    return summaries


@pytest.mark.parametrize("owner", ["tui", "feishu"])
@pytest.mark.parametrize("ownership", ["attributed", "unattributed", "attributed-warm", "receipt-unreadable"])
def test_wake_eio_is_local_to_a_proven_owner_round_or_one_owner_notice(
    tmp_path, monkeypatch, capsys, caplog, owner, ownership,
):
    agent, thread, scope, notices = _setup(tmp_path, monkeypatch, owner)
    repo, store = agent.scheduler_repository, agent.conversation_store
    runs = (_due_wait(agent, thread, scope, _FIRST), _due_wait(agent, thread, scope, _PEER))
    first, peer = runs
    attributed = ownership in ("attributed", "attributed-warm")
    with_receipt = ownership != "unattributed"
    request = {"thread_id": first["thread_id"], "reason": "session_task", "urgency": "normal",
               "root_task_id": first["run_id"], "metadata": {"session_task_id": first["run_id"]}}
    if with_receipt:
        request["dedupe_key"] = "legitimate-published-wake-732"
    signal = store.wakes.raise_signal(request)
    source = store.storage.wake_signal_path(signal)
    originals = {source: source.read_bytes()}
    fault_path = source
    if with_receipt:
        receipt = store.storage.wake_dedupe_path(signal.thread_id, signal.dedupe_key)
        originals[receipt] = receipt.read_bytes()
        if ownership == "receipt-unreadable":
            fault_path = receipt
    index = store.storage.wake_task_index_path
    original_inode = index.stat().st_ino
    if ownership != "attributed-warm":
        # 普通投影遗失；所有原件与发布回执保留。
        index.unlink()
    read = Path.read_text
    fault = OSError(errno.EIO, "a single synthetic wake is unreadable", str(fault_path))
    failures = []

    def read_fault(path, *args, **kwargs):
        if path == fault_path:
            failures.append(path)
            raise fault
        return read(path, *args, **kwargs)

    start = max(run["watchdog"]["check_at"] for run in runs) + 1
    with monkeypatch.context() as failing:
        failing.setattr(Path, "read_text", read_fault)
        _advance(agent, start)
        rows = _run_rows(repo, runs)
        delivered = notices()
    assert failures and all(path.read_bytes() == raw for path, raw in originals.items())
    assert "WAKE_LOCATOR_SOURCE_UNREADABLE" in caplog.text and "errno=5" in caplog.text
    if ownership == "attributed-warm":
        assert index.stat().st_ino == original_inode
    with capsys.disabled():
        print(f"OWNER_WAKE_732 owner={owner} proof={ownership} rows={rows} "
              f"notices={len(delivered)} source_io=EIO originals_unchanged=True"
              f"{' same_projection=True' if ownership == 'attributed-warm' else ''}", flush=True)
    assert len(delivered) == 1 and _PEER not in delivered[0] and peer["run_id"] not in delivered[0]
    if attributed:
        assert rows == [("waiting", "awaiting_decision", 3, True, False), ("failed", "SCHEDULER_OUTPUT_STALLED")]
        assert first["run_id"] in delivered[0]
    else:
        assert rows == [("waiting", "unknown", 0, False, False)] * 2
        assert "有一条唤醒记录未核实" in delivered[0] and first["run_id"] not in delivered[0]

    _advance(agent, start + 3100)
    assert _run_rows(repo, runs)[-1] == ("failed", "SCHEDULER_OUTPUT_STALLED")
    assert notices() == delivered
    assert all(path.read_bytes() == raw for path, raw in originals.items())


def test_hot_attribution_preserves_the_original_eio_if_its_receipt_is_also_unreadable(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation import ConversationStore
    from agent_py_agent.agent.conversation import store_wake_publication as publication

    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": LOCAL_AGENT_USER_ID}).thread_id
    signal = store.wakes.raise_signal({"thread_id": thread, "reason": "session_task", "urgency": "normal",
                                      "metadata": {"session_task_id": "one-synthetic-task"}, "dedupe_key": "legitimate"})
    original = store.storage.wake_signal_path(signal)
    receipt = store.storage.wake_dedupe_path(thread, signal.dedupe_key)
    saved = original.read_bytes(), receipt.read_bytes()
    cause = OSError(errno.EIO, "synthetic original read", str(original))
    second = OSError(errno.EIO, "synthetic receipt read", str(receipt))
    read = Path.read_text

    def unreadable(path, *args, **kwargs):
        if path == original:
            raise cause
        if path == receipt:
            raise second
        return read(path, *args, **kwargs)

    with monkeypatch.context() as failing:
        failing.setattr(Path, "read_text", unreadable)
        with pytest.raises(publication.WakeIndexRepairRequired, match="synthetic receipt read") as caught:
            publication.root_wake_pending(store.storage, ("one-synthetic-task",), "", 32, scoped=True)
    assert not isinstance(caught.value, publication.WakeRootSourceUnavailable)
    assert caught.value.__cause__.__cause__ is cause
    assert (original.read_bytes(), receipt.read_bytes()) == saved
