import hashlib
import json
from dataclasses import replace

import pytest

from agent_py_agent.agent.conversation.retired_business import SESSION_SPACE_KEY
from agent_py_agent.agent.conversation.session_tasks import SessionTask
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
    resolve_owner_home,
)


@pytest.mark.parametrize("channel", ("chat", "feishu"))
def test_upgrade_archives_an_orphaned_assignment_and_keeps_original_session(tmp_path, channel):
    identity = (OwnerIdentity.local_main() if channel == "chat"
                else OwnerIdentity.provider_user("feishu", "ou_fixture"))
    home = home_paths_with_owner(home_paths(tmp_path), resolve_owner_home(tmp_path, identity))
    store = ConversationStore(home.owner_home_dir / "conversations")
    binding = {"channel": channel, "channel_conversation_id": "fixture-chat", "channel_user_id": "fixture-user",
               "owner_id": home.owner_id, "owner_home": str(home.owner_home_dir)}
    thread = store.threads.get_or_create(binding)
    data = {SESSION_SPACE_KEY: {"owner_id": home.owner_id, "actors": {"fixture": {"space_id": "old", "revision": 2}}},
            "route_mode.v1": {"owner_id": home.owner_id, "actors": {}}}
    saved = store.threads.update_atomic(thread.thread_id, lambda row: replace(row, metadata=data | row.metadata))
    task = SessionTask("old-assignment", thread.thread_id, "thread-bg-" + "a" * 32, "", status="accepted",
                       dedupe_key="original-key", task_run_id="original-run")
    store.storage.session_tasks_dir.mkdir(exist_ok=True)
    (store.storage.session_tasks_dir / "old-assignment.json").write_text(json.dumps(task.to_dict()))
    catalog = home.owner_home_dir / "data" / "business" / "catalog.json"
    catalog.parent.mkdir(parents=True)
    catalog.write_text(json.dumps({"owner_id": home.owner_id, "spaces": {"old": {"name": "Fixture"}}}))

    archive = home.owner_home_dir / "data" / "retired_business" / "v1"
    receipt = archive / "receipt.json"
    for _ in range(6):
        run_owner_retention_if_due(home)
        if receipt.exists() and json.loads(receipt.read_bytes())["state"] == "complete":
            break
    result = json.loads(receipt.read_bytes())
    assert result["state"] == "complete"
    assert result["session_selection"] == "default"
    assert store.threads.require(thread.thread_id) == saved
    closed = store.session_tasks.require(task.task_id)
    assert closed.status == "failed"
    assert closed.failure_code == "BUSINESS_RETIREMENT_EFFECT_UNKNOWN"
    assert closed.metadata["effect_outcome"] == "unknown"
    assert closed.task_run_id == task.task_run_id and closed.dedupe_key == task.dedupe_key
    records = [json.loads(path.read_bytes())["record"] for path in archive.glob("records/*/*.json")]
    assignment = next(row for row in records if row.get("task_id") == task.task_id)
    assert assignment["disposition"] == "orphaned"
    assert assignment["task_run_id"] == "original-run"
    assert assignment["dedupe_key"] == "original-key"
    assert any(row.get("selected_space") == data[SESSION_SPACE_KEY] for row in records)
    timestamp = receipt.stat().st_mtime_ns
    run_owner_retention_if_due(home)
    assert receipt.stat().st_mtime_ns == timestamp


# 下面用例覆盖 P1-1/P2-3：单条坏旧记录不能卡住 owner 维护，收口回报两条路径只发一次。
_NOW = 1_900_000_000.0
_DAY = 86400


def _owner_store(tmp_path, channel):
    identity = (OwnerIdentity.local_main() if channel == "chat"
                else OwnerIdentity.provider_user("feishu", "ou_fixture"))
    # 按真实安装播种 owner 目录与保留策略，保留阶段才会真正执行。
    home = home_paths_with_owner(home_paths(tmp_path), ensure_owner_home(tmp_path, identity))
    store = ConversationStore(home.owner_home_dir / "conversations")
    sender = store.threads.get_or_create({
        "channel": channel, "channel_conversation_id": "fixture-chat", "channel_user_id": "fixture-user",
        "owner_id": home.owner_id, "owner_home": str(home.owner_home_dir)})
    store.storage.session_tasks_dir.mkdir(exist_ok=True)
    return home, store, sender


def _retirement(home):
    archive = home.owner_home_dir / "data" / "retired_business" / "v1"
    return archive, json.loads((archive / "receipt.json").read_bytes())


def _legacy_worker(store, sender):
    """按旧命名后台代理的线程形状写一条记录，供唤醒路径收口。"""
    worker_id = "thread-bg-" + "c" * 32
    row = {**sender.to_dict(), "thread_id": worker_id, "metadata": {"background_agent": {"name": "旧工人"}}}
    (store.storage.threads_dir / (worker_id + ".json")).write_text(json.dumps(row))
    return store.threads.require(worker_id)


def _legacy_assignment(store, sender, target_id):
    task = SessionTask("old-assignment", sender.thread_id, target_id, "", status="accepted",
                       dedupe_key="original-key", task_run_id="original-run",
                       metadata={"business_context": {"space_id": "old", "task_id": "old-assignment"}})
    (store.storage.session_tasks_dir / "old-assignment.json").write_text(json.dumps(task.to_dict()))
    return task


def _reports(store, sender):
    rows, errors = store.guidance.pending_report("thread", sender.thread_id, limit=0)
    assert not errors
    return [row for row in rows if row.metadata.get("session_task_id") == "old-assignment"]


@pytest.mark.parametrize("fault", ("torn_thread", "torn_task", "task_id_mismatch"))
@pytest.mark.parametrize("channel", ("chat", "feishu"))
def test_bad_legacy_record_is_quarantined_and_owner_maintenance_keeps_running(tmp_path, channel, fault):
    home, store, _sender = _owner_store(tmp_path, channel)
    if fault == "torn_thread":
        bad, code = store.storage.threads_dir / "thread-torn.json", "BUSINESS_RETIREMENT_THREAD_UNREADABLE"
        bad.write_text('{"thread_id": "thread-to')
    elif fault == "torn_task":
        bad, code = store.storage.session_tasks_dir / "task-torn.json", "BUSINESS_RETIREMENT_TASK_UNREADABLE"
        bad.write_text('{"task_id": "task-to')
    else:
        bad, code = store.storage.session_tasks_dir / "task-renamed.json", "BUSINESS_RETIREMENT_TASK_ID_MISMATCH"
        bad.write_text(json.dumps(SessionTask("task-other", "thread-a", "thread-b", "").to_dict()))
    original = bad.read_bytes()
    state_path = home.owner_home_dir / "data" / "maintenance.json"

    results = [run_owner_retention_if_due(home, now=_NOW)]
    # 首拍即使迁移未完成，保留/FTS/存储维护也已照常落账（坏线程记录让保留按基线报 policy_unavailable）。
    assert json.loads(state_path.read_bytes())["apply_outcome"] == "applied"
    for step in range(1, 10):
        results.append(run_owner_retention_if_due(home, now=_NOW + step * 2 * _DAY))
        if _retirement(home)[1]["state"] == "complete":
            break
    archive, receipt = _retirement(home)
    assert receipt["state"] == "complete" and receipt["quarantined"] == {code: 1}
    assert all(result.ran for result in results)
    quarantined, = [json.loads(path.read_bytes()) for path in archive.glob("quarantine/*/*.json")]
    assert quarantined["code"] == code and quarantined["attempts"] == 3
    assert quarantined["source"][-1] == bad.name and quarantined["size"] == len(original)
    assert quarantined["sha256"] == hashlib.sha256(original).hexdigest()
    assert bad.read_bytes() == original
    assert json.loads(state_path.read_bytes())["apply_outcome"] == "applied"
    timestamp = (archive / "receipt.json").stat().st_mtime_ns
    run_owner_retention_if_due(home, now=_NOW + 30 * _DAY)
    assert (archive / "receipt.json").stat().st_mtime_ns == timestamp


@pytest.mark.parametrize("channel", ("chat", "feishu"))
def test_ownerless_sender_assignment_settles_and_reports_once(tmp_path, channel):
    home, store, sender = _owner_store(tmp_path, channel)
    path = store.storage.threads_dir / (sender.thread_id + ".json")
    raw = json.loads(path.read_bytes())
    raw.pop("owner_id")
    path.write_text(json.dumps(raw))
    assert store.threads.require(sender.thread_id).owner_id == ""
    _legacy_assignment(store, sender, "thread-bg-" + "b" * 32)

    for step in range(10):
        run_owner_retention_if_due(home, now=_NOW + step * 2 * _DAY)
        if _retirement(home)[1]["state"] == "complete":
            break
    assert _retirement(home)[1] == {**_retirement(home)[1], "state": "complete", "quarantined": {}}
    closed = store.session_tasks.require("old-assignment")
    assert (closed.status, closed.failure_code) == ("failed", "BUSINESS_RETIREMENT_EFFECT_UNKNOWN")
    report, = _reports(store, sender)
    assert "旧任务效果待核实" in report.message and "BUSINESS_RETIREMENT_EFFECT_UNKNOWN" in report.message


@pytest.mark.parametrize("first", ("maintenance", "wake"))
@pytest.mark.parametrize("channel", ("chat", "feishu"))
def test_legacy_assignment_reports_to_sender_exactly_once_on_both_paths(tmp_path, channel, first):
    from types import SimpleNamespace

    from agent_py_agent.agent.conversation.runtime import _retire_business_wake
    from agent_py_agent.agent.conversation.session_task_report import result_report_key

    home, store, sender = _owner_store(tmp_path, channel)
    worker = _legacy_worker(store, sender)
    _legacy_assignment(store, sender, worker.thread_id)
    runtime = SimpleNamespace(store=store, agent=SimpleNamespace(home_paths=home, conversation_store=store))
    request = SimpleNamespace(host_session_task_id="old-assignment", task_id="", reason="session_task", wake_signal={})

    def maintain():
        for step in range(10):
            run_owner_retention_if_due(home, now=_NOW + step * 2 * _DAY)
            if _retirement(home)[1]["state"] == "complete":
                return

    def wake():
        report = _retire_business_wake(runtime, worker, request)
        assert report.task_status == "failed" and report.wake_handled is True

    for path in ((maintain, wake) if first == "maintenance" else (wake, maintain)):
        path()
        # 先收口的一方就要告知发起会话；后到的一方不再重复。
        assert len(_reports(store, sender)) == 1
    closed = store.session_tasks.require("old-assignment")
    assert (closed.status, closed.failure_code) == ("failed", "BUSINESS_RETIREMENT_EFFECT_UNKNOWN")
    key = result_report_key(closed)
    wakes = [signal for signal in store.wakes.pending(limit=0) if signal.thread_id == sender.thread_id]
    assert [signal.dedupe_key for signal in wakes] == [key]
