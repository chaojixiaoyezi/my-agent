"""日常整理只用同户、同会话、同一次运行的事实补回活动任务。"""
import json

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_ask_repairs import _OWNERS, _person
from agent_py_agent.tests.test_fr_monitor_task_record_pack import CHANNELS, _home


@pytest.mark.parametrize("owner", _OWNERS)
def test_repair_active_links_from_exact_owner_run(tmp_path, owner):
    with kept_files.writable_process_scope(True):
        root, store, thread = _person(tmp_path, owner)
        repo = RuntimeRepository(root / "runtime.db")
        keys = ("finished", "child", "elsewhere", "foreign", "unproven", "another", "located")
        for key in keys:
            store.tasks.bind({"thread_id": thread.thread_id, "task_id": key, "goal": "原登记"})
            path = store.storage.task_path(key)
            if key in ("child", "foreign", "unproven"):
                path.write_bytes(b"")
            else:
                path.unlink()
            if key in ("unproven", "located"):
                continue
            run = repo.record_run_creation(
                owner_id="other" if key == "foreign" else owner, goal=key, role="general",
                thread_id="other" if key == "elsewhere" else thread.thread_id,
                run_id="different" if key == "another" else key, conversation_task_id=key,
            )
            if key == "finished":
                repo.settle_agent_run(agent_run_id=run["agent_run_id"], status="done")
        task = root / "subagents/located/task.json"
        task.parent.mkdir(parents=True)
        canonical = root / "runs/project/work/agents/located/canonical_state.json"
        canonical.parent.mkdir(parents=True)
        task.write_text(json.dumps({"run_id": "located", "schema_version": "subagent-state-locator.v1",
                                    "agent_run_workspace_dir": str(canonical.parent),
                                    "canonical_state_ref": str(canonical), "status_mirror": "DONE"}))
        canonical.write_text(json.dumps({"id": "located", "owner": owner, "goal": "继续",
                                    "attributes": {"conversation_thread_id": thread.thread_id},
                                    "status": "RUNNING", "runner_active_attempt_id": "current"}))
        gc = ConversationStore(root / "conversations", initialize=False)
        # 第一页会缩短活动列表，下一页不能跳过刚挪到首位的孩子。
        current = gc.threads.require(thread.thread_id)
        stamp = current.updated_at
        page = gc.tasks.heal_broken_links(current, limit=1)
        current = gc.threads.require(thread.thread_id)
        assert current.active_task_ids == keys[1:]
        assert current.updated_at == stamp
        gc.tasks.heal_broken_links(current, cursor=page["cursor"], limit=1)
        assert gc.tasks.load("child").goal == "child"
        report = gc.gc_stale_ledger_records(owner_root=root)
        assert report["unresolved_task_links"] == 4
        assert report["rebuilt_task_links"] == 1
        assert gc.tasks.load("located").goal == "继续"
        assert gc.threads.require(thread.thread_id).active_task_ids == keys[1:]
        assert all(gc.tasks.load(key) is None for key in keys[2:6])
        assert gc.storage.task_path("foreign").read_bytes() == b""


@pytest.mark.parametrize("channel", CHANNELS)
def test_scoped_repair_rechecks_link_before_retiring(tmp_path, monkeypatch, channel):
    from agent_py_agent.agent.conversation import runtime_reconciliation

    env = _home(tmp_path, channel, "workspace")
    store = env.store
    repo = RuntimeRepository(env.root / "runtime.db")
    for key in ("live", "ended"):
        store.tasks.bind({"thread_id": env.thread, "task_id": key, "goal": "原登记"})
        store.storage.task_path(key).write_bytes(b"")
        run = repo.record_run_creation(owner_id=env.home.owner_id, goal="原账", thread_id=env.thread,
                                       run_id=key, conversation_task_id=key)
        if key == "ended":
            repo.settle_agent_run(agent_run_id=run["agent_run_id"], status="done")
    original = runtime_reconciliation.link_from_run

    def publish_before_repair(tasks, thread, run_id, remaining, costs):
        proof = original(tasks, thread, run_id, remaining, costs)
        if run_id == "ended":
            assert proof.status == "done"
            tasks.bind({"thread_id": env.thread, "task_id": run_id, "goal": "并发登记"})
        return proof

    monkeypatch.setattr(runtime_reconciliation, "link_from_run", publish_before_repair)
    result = store.tasks.heal_broken_links(store.threads.require(env.thread))
    assert result["rebuilt_task_links"] == result["unresolved_task_links"] == 1
    assert store.tasks.load("live").goal == "原账"
    assert store.tasks.load("ended").goal == "并发登记"
    assert store.threads.require(env.thread).active_task_ids == ("live", "ended")
