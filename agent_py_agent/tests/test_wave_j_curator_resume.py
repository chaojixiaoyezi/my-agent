"""Curator 末页未完成项与正式提交后工作区绑定的双渠道恢复回归。"""

from collections import Counter
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from agent_py_agent.agent.capability.memory_tool import _prepare_observations
from agent_py_agent.agent.conversation.host_actor import actor_from_scope
from agent_py_agent.agent.conversation.learning_source import user_dialogue_projection
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.request_worker import _resolve_request_agent
from agent_py_agent.agent.memory_store import project_bindings
from agent_py_agent.agent.memory_store.curator import MemoryCuratorService
from agent_py_agent.agent.memory_store.curator_inputs import CuratorInputBatch
from agent_py_agent.agent.memory_store.curator_state import MemoryCuratorStateStore
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.tooling.registry_workspace import freeze_workspace_ref
from agent_py_agent.tests._hashing_embedder import LocalHashingEmbedder


@pytest.fixture(params=["local/main", "feishu"], ids=["tui-local-main", "feishu-scoped"])
def owner(tmp_path, request, monkeypatch):
    main = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"),
                                   prompt_files=[]), tmp_path / "workspace")
    with ExitStack() as leases:
        if request.param == "feishu":
            user = "ou-wave-j"
            main.config.gateway_per_user_owner_scoping = True
            agent = _resolve_request_agent(main, {
                "user_id": user, "metadata": {"channel": "feishu", "user_id": user},
            }, leases)
            assert agent.home_paths.owner_home_dir != main.home_paths.owner_home_dir
            assert agent.home_paths.owner_provider == "feishu"
            assert agent.home_paths.owner_id == f"providers/feishu/users/{user}"
            channel = "feishu"
        else:
            agent = main
            assert (agent.home_paths.owner_provider, agent.home_paths.owner_id) == ("local", "local/main")
            user = "main"
            channel = "internal"
        monkeypatch.setattr(agent.memory, "_embedder", LocalHashingEmbedder(dim=8))
        yield agent, channel, user


def _project_candidate(owner, project, workspace):
    agent, channel, user = owner
    inbound = SimpleNamespace(channel=channel, channel_conversation_id="wave-j-thread", channel_user_id=user)
    thread = agent.conversation_store.threads.get_or_create({
        **vars(inbound), "canonical_user_id": user, "owner_id": agent.home_paths.owner_id,
        "owner_home": str(agent.home_paths.owner_home_dir), "learning_source": user_dialogue_projection(),
    })
    content = f"项目 {project} 的发布清单使用 UTC 时间。"
    request_id = f"request-{project}"
    message = agent.conversation_store.messages.append({
        "thread_id": thread.thread_id, "role": "user", "content": content,
        "metadata": {"gateway_request_id": request_id},
    })
    agent._current_run_params = SimpleNamespace(
        request_id=request_id, task_id="", run_id=f"run-{project}",
        task_attributes={"conversation_thread_id": thread.thread_id},
        workspace_ref=freeze_workspace_ref(workspace),
        host_channel_actor=actor_from_scope(agent, inbound, thread.thread_id, request_id),
    )
    [draft] = _prepare_observations(agent, agent.memory, [{
        "action": "add", "kind": "project", "origin": "user_explicit", "content": content,
        "subject_key": f"{project}.release-time", "scope": {"scope_type": "project", "scope_key": project},
    }])
    candidate = agent.memory_candidates.observe(draft)
    [source] = candidate.source_message_refs
    assert (source["thread_id"], source["message_id"]) == (thread.thread_id, message.message_id)
    assert candidate.promotion_mode == "auto_eligible"
    return candidate


def _curator(agent, monkeypatch):
    wired = agent.memory_curator
    state_store = MemoryCuratorStateStore(wired.state_store.path)
    state_store.bind_compact_repository(wired.state_store.runtime_repository)
    dependencies = replace(wired.dependencies, state_store=state_store, config_provider=None)
    config = replace(wired.config, enabled=True, interval_seconds=60, daily_finalize_hour=23)
    curator = MemoryCuratorService(config=config, dependencies=dependencies)
    monkeypatch.setattr(curator, "_collect", lambda *args, **kwargs: CuratorInputBatch(messages=(), audit_events=()))
    monkeypatch.setattr(curator, "_extract_for_route", lambda *args, **kwargs: pytest.fail("续办不应调用提取模型"))
    return curator


def _receipts(result):
    assert result.status == "succeeded", result
    return {row["candidate_id"]: row for row in result.promotion_results}


def _now(curator):
    zone = ZoneInfo(curator.timezone_name) if curator.timezone_name else None
    return datetime.now(zone).replace(hour=12, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def test_last_page_read_failure_keeps_exact_candidate_after_restart(owner, tmp_path, monkeypatch):
    agent, _, _ = owner
    first_workspace = tmp_path / "first"
    second_workspace = tmp_path / "second"
    first_workspace.mkdir()
    second_workspace.mkdir()
    candidates = [_project_candidate(owner, "project:first", first_workspace),
                  _project_candidate(owner, "project:second", second_workspace)]
    healthy, failed = sorted(candidates, key=lambda row: (row.created_at, row.candidate_id))
    curator = _curator(agent, monkeypatch)
    start = _now(curator)
    original_get = agent.memory_candidates.get
    failures = []

    def reread(candidate_id):
        if candidate_id == failed.candidate_id and not failures:
            failures.append(candidate_id)
            raise OSError("候选索引选中后的复读短暂失败")
        return original_get(candidate_id)

    with monkeypatch.context() as fault:
        fault.setattr(agent.memory_candidates, "get", reread)
        initial = curator.run_if_due(now=start)
    assert failures == [failed.candidate_id]
    assert initial.formal_commits == 1
    assert _receipts(initial)[healthy.candidate_id]["formal_memory_changed"] is True
    assert original_get(failed.candidate_id).status == "pending_review"
    assert {row.source for row in agent.memory.all()} == {f"candidate:{healthy.candidate_id}"}

    restarted = _curator(agent, monkeypatch)
    assert restarted.state_store is not curator.state_store
    state = restarted.state_store.load()
    cursor = state.candidate_scan_cursor
    assert cursor["scan"]["wrapped"] is True and not state.pending_reasons
    assert cursor["active"] and not cursor["scan_active"]
    assert set(cursor["retry"]) == {failed.candidate_id}
    [retry] = cursor["retry"].values()
    assert not retry["binding_only"]
    retry_at = datetime.fromisoformat(retry["retry_at"])
    assert retry_at > start
    assert restarted.run_if_due(now=start + timedelta(seconds=1)).status == "not_due"
    assert restarted.state_store.load().candidate_scan_cursor == cursor

    final = restarted.run_if_due(now=retry_at + timedelta(seconds=1))
    receipts = _receipts(final)
    assert set(receipts) == {failed.candidate_id}
    assert final.formal_commits == 1 and receipts[failed.candidate_id]["formal_memory_changed"] is True
    assert Counter(row.source for row in agent.memory.all()) == Counter(
        f"candidate:{row.candidate_id}" for row in candidates
    )
    finished = restarted.state_store.load().candidate_scan_cursor
    assert not finished.get("retry") and not finished["active"]


def test_background_replays_only_original_workspaces_after_formal_commit(owner, tmp_path, monkeypatch):
    agent, _, _ = owner
    home = agent.home_paths.owner_home_dir
    repair, rebind, unrelated = (tmp_path / name for name in ("repair", "rebind", "unrelated"))
    for workspace in (repair, rebind, unrelated):
        workspace.mkdir()
    original = _project_candidate(owner, "project:original", repair)
    superseded = _project_candidate(owner, "project:superseded", rebind)
    for workspace in (repair, rebind, unrelated):
        project_bindings.record(home, "project:old", workspace)
    unrelated_generation = project_bindings.generation(home, unrelated)
    curator = _curator(agent, monkeypatch)
    start = _now(curator)
    real_record = project_bindings.record
    failed = {}

    def interrupted(owner_home, project, workspace, **kwargs):
        assert owner_home == home
        _, candidate_id = kwargs["publication"]
        failed[candidate_id] = (workspace, project)
        assert f"candidate:{candidate_id}" in {row.source for row in agent.memory.all()}
        raise OSError("正式记忆落盘后工作区绑定发布短暂失败")

    with monkeypatch.context() as fault:
        fault.setattr(project_bindings, "record", interrupted)
        first = curator.run_if_due(now=start)
    initial = _receipts(first)
    assert first.formal_commits == 2
    expected = {
        original.candidate_id: (repair.resolve(), "project:original"),
        superseded.candidate_id: (rebind.resolve(), "project:superseded"),
    }
    assert failed == expected
    assert set(initial) == set(expected)
    assert all(row["project_binding_status"] == "pending" and row["formal_memory_changed"]
               for row in initial.values())
    assert all(agent.memory_candidates.get(cid).status == "promoted" for cid in expected)

    project_bindings.record(home, "project:newer", rebind)
    newer_generation = project_bindings.generation(home, rebind)
    formal_path = agent.memory.path
    formal_before = formal_path.read_bytes()
    stat_before = formal_path.stat()
    attempts = []

    def observe_binding(owner_home, project, workspace, **kwargs):
        _, candidate_id = kwargs["publication"]
        attempts.append((candidate_id, workspace, project))
        return real_record(owner_home, project, workspace, **kwargs)

    monkeypatch.setattr(project_bindings, "record", observe_binding)
    agent._current_run_params.workspace_ref = freeze_workspace_ref(unrelated)
    restarted = _curator(agent, monkeypatch)
    cursor = restarted.state_store.load().candidate_scan_cursor
    assert set(cursor["retry"]) == set(expected)
    assert all(value["binding_only"] for value in cursor["retry"].values())
    retry_at = max(datetime.fromisoformat(value["retry_at"]) for value in cursor["retry"].values())
    assert restarted.run_if_due(now=start + timedelta(seconds=1)).status == "not_due"
    assert attempts == []
    result = restarted.run_if_due(now=retry_at + timedelta(seconds=1))
    receipts = _receipts(result)
    assert set(receipts) == set(expected)
    assert receipts[original.candidate_id]["project_binding_status"] == "settled"
    assert receipts[superseded.candidate_id]["project_binding_status"] == "superseded"
    assert result.formal_commits == 0
    assert not any(row["formal_memory_changed"] for row in receipts.values())
    assert Counter(attempts) == Counter((cid, *target) for cid, target in expected.items())
    assert project_bindings.lookup(home, repair) == ("project:original",)
    assert project_bindings.lookup(home, rebind) == ("project:newer",)
    assert project_bindings.generation(home, rebind) == newer_generation
    assert project_bindings.generation(home, unrelated) == unrelated_generation
    assert formal_path.read_bytes() == formal_before
    stat_after = formal_path.stat()
    assert (stat_after.st_ino, stat_after.st_mtime_ns) == (stat_before.st_ino, stat_before.st_mtime_ns)
    finished = restarted.state_store.load().candidate_scan_cursor
    assert not finished.get("retry") and not finished["active"]


def test_candidate_intent_survives_interruption_before_final_cursor(owner, tmp_path, monkeypatch):
    agent, _, _ = owner
    workspace = tmp_path / "publication"
    workspace.mkdir()
    candidate = _project_candidate(owner, "project:publication", workspace)
    cid = candidate.candidate_id
    curator = _curator(agent, monkeypatch)
    start = _now(curator)
    advance = curator.state_store.advance_candidate_scan
    persisted = []

    class Interrupted(BaseException):
        pass

    def fail_publication(*args, **kwargs):
        raise OSError("正式提交后短暂无法发布绑定")

    def interrupt_final_cursor(lease_id, cursor):
        if persisted:
            assert cursor["retry"][cid]["binding_only"]
            assert agent.memory_candidates.get(cid).status == "promoted"
            assert {row.source for row in agent.memory.all()} == {f"candidate:{cid}"}
            raise Interrupted("晋升已返回，最终游标尚未持久化")
        result = advance(lease_id, cursor)
        persisted.append(curator.state_store.load().candidate_scan_cursor)
        return result

    with monkeypatch.context() as fault:
        fault.setattr(project_bindings, "record", fail_publication)
        fault.setattr(curator.state_store, "advance_candidate_scan", interrupt_final_cursor)
        with pytest.raises(Interrupted, match="最终游标尚未持久化"):
            curator.run_if_due(now=start)

    [intent] = persisted
    assert intent["active"] and set(intent["retry"]) == {cid}
    assert not intent["retry"][cid]["binding_only"]
    home = agent.home_paths.owner_home_dir
    assert project_bindings.lookup(home, workspace) == ()
    formal_before = agent.memory.path.read_bytes()

    restarted = _curator(agent, monkeypatch)
    state = restarted.state_store.load()
    assert state.candidate_scan_cursor == intent
    assert state.active_lease["phase"] == "interrupted"
    retry_at = datetime.fromisoformat(intent["retry"][cid]["retry_at"])
    assert retry_at > start
    lease_expires_at = datetime.fromisoformat(state.active_lease["expires_at"])
    assert restarted.run_if_due(now=start + timedelta(seconds=1)).status == "busy"
    assert restarted.state_store.load().candidate_scan_cursor == intent

    # 测试进程仍在，按正式租约规则等到原租约和候选退避都到期后再接管。
    monkeypatch.setattr(restarted, "learning_exclusions", lambda: (frozenset(), True))
    result = restarted.run_if_due(now=max(retry_at, lease_expires_at) + timedelta(seconds=1))
    receipts = _receipts(result)
    assert set(receipts) == {cid} and receipts[cid]["project_binding_status"] == "settled"
    assert result.formal_commits == 0 and not receipts[cid]["formal_memory_changed"]
    assert project_bindings.lookup(home, workspace) == ("project:publication",)
    assert agent.memory.path.read_bytes() == formal_before
    cursor = restarted.state_store.load().candidate_scan_cursor
    assert not cursor["active"] and not cursor.get("retry")
