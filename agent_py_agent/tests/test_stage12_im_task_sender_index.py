"""来源线程活跃定位的组件回归。真实生产规模验收由 Stage 12 双渠道实验单独执行。"""

import json
import time
from types import SimpleNamespace

from agent_py_agent.agent.conversation.im_task_status import (
    _im_task_status_facts,
    snapshot_im_task_status,
)
from agent_py_agent.agent.conversation.session_tasks import (
    SessionTask,
    SessionTaskDraft,
    SessionTaskUpdate,
)
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget


def _refresh(tasks):
    return tasks.refresh_list_index(budget=RetentionScanBudget(128, 8 * 1024 * 1024, time.monotonic() + 5))


def _finish_refresh(tasks):
    for _ in range(64):
        if _refresh(tasks)["coverage"] == "complete":
            return
    raise AssertionError("有界回填未推进到完整覆盖")


def test_sent_tasks_old_projection_backfills_and_reads_only_exact_active_sources(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path)
    tasks = store.session_tasks
    root = tasks.storage.session_tasks_dir
    root.mkdir(exist_ok=True)
    for number in range(2048):
        task = SessionTask(f"history-{number}", "sender", "receiver", "历史任务", status="done")
        (root / f"{task.task_id}.json").write_text(json.dumps(task.to_dict()), encoding="utf-8")

    own = tasks.create(SessionTaskDraft("sender", "outbound", "本会话发出的任务"))
    tasks.create(SessionTaskDraft("another-sender", "sender", "只发给本会话的任务"))
    _finish_refresh(tasks)

    index = tasks._list_index()
    with index._connection() as conn:
        conn.execute("DELETE FROM sent_task_sources")
        conn.execute("DELETE FROM meta WHERE key='sent_active_directory'")

    assert tasks.active_sent_tasks("sender", limit=1) == {
        "items": [], "complete": False, "unreadable": False, "reason": "projection_stale",
    }
    assert _refresh(tasks)["coverage"] == "partial"
    assert not tasks.active_sent_tasks("sender", limit=1)["complete"]
    _finish_refresh(tasks)

    canonical_reads = []
    original = index.reader

    def observe(path):
        canonical_reads.append(path.stem)
        return original(path)

    monkeypatch.setattr(index, "reader", observe)
    monkeypatch.setattr(tasks, "_list_index", lambda: index)
    assert tasks.active_sent_tasks("sender", limit=1) == {
        "items": [own], "complete": True, "unreadable": False,
    }
    assert canonical_reads == [own.task_id]

    home = SimpleNamespace(owner_id="providers/feishu/users/ou_sender")
    thread = SimpleNamespace(thread_id="sender", owner_id=home.owner_id, metadata={})
    config = SimpleNamespace(timezone="UTC", max_subagents=8)
    scope = SimpleNamespace(user_id="ou_sender", channel="feishu")
    facts = _im_task_status_facts(
        home, config, store, None, thread, scope, inputs=None,
        owner_policy=lambda: SimpleNamespace(max_subagents=4), read_only=True,
    )
    assert (facts["queued"], facts["running"], facts["waiting_input"]) == (1, 0, 0)
    assert facts["route_mode"] is False
    assert snapshot_im_task_status(None, None, None, None, None, SimpleNamespace(channel="chat")) == {}

    accepted = tasks.advance(own.task_id, SessionTaskUpdate("accepted", conversation_request_id="accepted-turn"))
    assert tasks.active_sent_tasks("sender", limit=1)["items"] == [accepted]
    assert tasks.active_sent_tasks("outbound", limit=1)["items"] == []

    second = tasks.create(SessionTaskDraft("sender", "outbound", "第二个待派发任务"))
    assert not tasks.active_sent_tasks("sender", limit=1)["complete"]
    tasks.advance(own.task_id, SessionTaskUpdate("done"))
    assert tasks.active_sent_tasks("sender", limit=1)["items"] == [second]


def test_sent_tasks_withdraw_count_until_external_change_is_reconciled(tmp_path):
    tasks = ConversationStore(tmp_path).session_tasks
    task = tasks.create(SessionTaskDraft("sender", "receiver", "待派发任务"))
    _finish_refresh(tasks)
    task_path = tasks.storage.session_tasks_dir / f"{task.task_id}.json"
    replacement = tmp_path / "replacement.json"
    replacement.write_text("{", encoding="utf-8")
    replacement.replace(task_path)

    assert not tasks.active_sent_tasks("sender", limit=1)["complete"]
    _finish_refresh(tasks)
    assert tasks.active_sent_tasks("sender", limit=1) == {
        "items": [], "complete": False, "unreadable": True, "reason": "canonical_task_unreadable",
    }


def test_small_cold_sender_source_proves_counts_without_creating_projection(tmp_path):
    store = ConversationStore(tmp_path)
    tasks = store.session_tasks
    index = tasks._list_index()
    index.root.mkdir(exist_ok=True)
    own = SessionTask("mine", "sender", "receiver", "待派发", status="queued")
    foreign = SessionTask("other", "another-sender", "sender", "其他会话", status="accepted")
    for task in (own, foreign):
        (index.root / f"{task.task_id}.json").write_text(json.dumps(task.to_dict()), encoding="utf-8")
    assert not index.path.exists()
    assert tasks.active_sent_tasks("sender", limit=1) == {
        "items": [own], "complete": True, "unreadable": False,
    }
    assert not index.path.exists()


def test_small_cold_sender_does_not_claim_complete_after_canonical_replacement(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path)
    index = store.session_tasks._list_index()
    index.root.mkdir(exist_ok=True)
    path = index.root / "a.json"
    task = SessionTask("a", "sender", "receiver", "待派发", status="queued")
    path.write_text(json.dumps(task.to_dict()), encoding="utf-8")
    original = index.reader

    def replace_during_read(candidate):
        payload, error = original(candidate)
        replacement = index.root / ".replacement"
        replacement.write_text(json.dumps({**payload, "status": "done"}), encoding="utf-8")
        replacement.replace(path)
        return payload, error

    monkeypatch.setattr(index, "reader", replace_during_read)
    result = index.active_sent_tasks("sender", limit=1)
    assert result == {"items": [], "complete": False, "unreadable": False, "reason": "publication_changed"}
    assert not index.path.exists()


def test_large_cold_sender_reports_missing_projection_without_decoding_history(tmp_path, monkeypatch):
    tasks = ConversationStore(tmp_path).session_tasks
    index = tasks._list_index()
    index.root.mkdir(exist_ok=True)
    for number in range(256):
        (index.root / f"{number}.json").write_text("{}", encoding="utf-8")

    def reject_decode(_path):
        raise AssertionError("大目录未覆盖时不得继续读取原文")

    monkeypatch.setattr(index, "reader", reject_decode)
    assert index.active_sent_tasks("sender", limit=100) == {
        "items": [], "complete": False, "unreadable": False, "reason": "projection_missing",
    }
