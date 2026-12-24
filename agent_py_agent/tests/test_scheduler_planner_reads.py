"""规划读取的证据、失效和操作数；不启动 Gateway。"""
import json
import os
from dataclasses import asdict
from types import SimpleNamespace as NS

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.gateway_parts import io, paths, request_context
from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
from agent_py_agent.agent.local_storage.owner_read_index import note_pending_projection_dirty
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli import gateway_loops as loops


def _agent(identity):
    return NS(config=NS(gateway_workspace="gateway"), home_paths=NS(identity=identity))


def _request(path, identity, **fields):
    path.write_text(json.dumps({
        "id": path.stem, "status": "processing", "turn_phase": "open",
        REQUEST_OWNER_KEY: asdict(identity), "conversation": {"thread_id": "busy"}, **fields,
    }), encoding="utf-8")


def test_processing_read_cost_tracks_changed_files_not_owner_count(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "gateway_paths", lambda agent: NS(processing=tmp_path))
    owners = [OwnerIdentity.local_main(), *(OwnerIdentity.provider_user("feishu", f"user-{n}") for n in range(39))]
    for n, identity in enumerate(owners[:14]):
        _request(tmp_path / f"r{n}.json", identity)
    read, calls = io.read_json_file_report, []

    def counted(path, **kwargs):
        calls.append(kwargs.get("blocking", True))
        return read(path, **kwargs)

    monkeypatch.setattr(io, "read_json_file_report", counted)
    admitted = request_context.admitted_user_input_on_lane
    counts = []
    for _ in range(2):
        before = len(calls)
        assert not any(admitted(_agent(owner), "free") for owner in owners)
        counts.append(len(calls) - before)
    print("40 owners, 14 processing: cold/warm reads", counts, "blocking", sum(calls))
    assert counts == [14, 0] and not any(calls)
    assert [admitted(_agent(owner), "busy") for owner in owners] == [True] * 14 + [False] * 26
    changed = tmp_path / "r0.json"
    _request(changed, owners[0], cancel_requested=True)
    assert not admitted(_agent(owners[0]), "busy")
    _request(tmp_path / "replacement", owners[0], id="r0", conversation={"thread_id": "new"})
    (tmp_path / "replacement").replace(changed)
    assert admitted(_agent(owners[0]), "new")
    assert not admitted(_agent(owners[1]), "new")
    assert len(calls) == 16


def test_processing_busy_snapshot_does_not_freeze_channel_mapping(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "gateway_paths", lambda agent: NS(processing=tmp_path))
    owner = OwnerIdentity.local_main()
    agent = _agent(owner)
    route = NS(thread_id="before")
    agent.conversation_store = NS(threads=NS(resolve_report=lambda **kw: (route, None)))
    _request(tmp_path / "r.json", owner, conversation={"channel_conversation_id": "c"})

    def busy(path, **kwargs):
        assert kwargs["blocking"] is False
        return io.GatewayJsonReadReport({}, {"reason": "busy"}, lock_busy=True)

    monkeypatch.setattr(io, "read_json_file_report", busy)
    admitted = request_context.admitted_user_input_on_lane
    assert admitted(agent, "before")
    route.thread_id = "after"
    assert not admitted(agent, "before") and admitted(agent, "after")
    _request(tmp_path / "r.json", owner, conversation_claim={"thread_id": "busy"})
    assert not admitted(agent, "busy")


def _planner_delay(home, owner):
    agent = NS(home_paths=NS(owner_home_dir=home, owner_id=owner))
    scheduler = NS(runtime=NS(agent=agent), store=NS(storage=NS(root=home / "store")))
    supervisor = object.__new__(loops._BackgroundMainSupervisor)
    return supervisor._owner_plan_idle_delay(scheduler, 16, 1000, frozenset(), paged=True)


@pytest.mark.parametrize("owner", ["local/main", "feishu/users/u"])
def test_planner_schedule_never_builds_sqlite_and_rechecks_evidence(tmp_path, monkeypatch, owner):
    root = tmp_path / "store"
    policies = root / "progress_policies"
    policies.mkdir(parents=True)
    policy = policies / "p.json"
    policy.write_text('{"policy_id":"p","thread_id":"t","next_due_at":1004}')
    pages, indexes = [], []
    original, index = discovery.directory_page, discovery.OwnerReadIndex

    def page(*args, **kwargs):
        pages.append(1)
        return original(*args, **kwargs)

    def counted(*args, **kwargs):
        indexes.append(1)
        return index(*args, **kwargs)

    monkeypatch.setattr(discovery, "directory_page", page)
    monkeypatch.setattr(discovery, "OwnerReadIndex", counted)
    assert _planner_delay(tmp_path, owner) == 4
    cold = len(pages)
    assert _planner_delay(tmp_path, owner) == 4
    print("schedule indexes/cold/warm pages", len(indexes), cold, len(pages) - cold)
    assert not indexes and len(pages) == cold
    policy.write_text('{"policy_id":"p","thread_id":"t","next_due_at":1002}')
    note_pending_projection_dirty(root, "schedule", "p")
    assert _planner_delay(tmp_path, owner) == 2
    policy.unlink()
    assert _planner_delay(tmp_path, owner) == 16
    policy.write_text("not json")
    # 目录时间按内核时钟走，两次改动可能落在同一格里；这里只考"目录变了就重读"，所以把时间明确拨开。
    changed = policies.stat()
    os.utime(policies, ns=(changed.st_atime_ns, changed.st_mtime_ns + 10_000_000))
    assert _planner_delay(tmp_path, owner) == 0
    assert not indexes


def test_unfinished_schedule_pages_never_grant_backoff_or_lose_earliest_due(tmp_path, monkeypatch):
    root = tmp_path / "store" / "progress_policies"
    root.mkdir(parents=True)
    for i in range(38):
        (root / f"p{i}.json").write_text(json.dumps({"policy_id": f"p{i}", "thread_id": "t", "next_due_at": 1001 + i}))
    monkeypatch.setattr(discovery, "OwnerReadIndex", lambda *a, **kw: pytest.fail("planner opened SQLite"))
    delays = [_planner_delay(tmp_path, "local/main") for _ in range(5)]
    assert delays[0] == 0 and delays[-1] == 1 and set(delays) == {0, 1}


def test_same_root_owner_key_and_limits_prevent_cache_aliases(tmp_path, monkeypatch):
    from collections import OrderedDict

    policy_dir = tmp_path / "store" / "progress_policies"
    policy_dir.mkdir(parents=True)
    (policy_dir / "p.json").write_text('{"policy_id":"p","thread_id":"t","next_due_at":1004}')
    monkeypatch.setattr(discovery, "_FACT_MAX_ENTRY_COUNT", 2)
    monkeypatch.setattr(discovery, "_PLANNER_SCHEDULES", OrderedDict(), raising=False)
    monkeypatch.setattr(request_context, "_HISTORY_REPAIR_LIMIT", 2)
    monkeypatch.setattr(request_context, "_ADMITTED_LANES", OrderedDict(), raising=False)
    monkeypatch.setattr(paths, "gateway_paths", lambda agent: NS(processing=tmp_path))
    owners = [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "a"),
              OwnerIdentity.provider_user("feishu", "b")]
    for index, owner in enumerate(owners):
        _request(tmp_path / f"r{index}.json", owner)
        assert not request_context.admitted_user_input_on_lane(_agent(owner), "free")
        assert _planner_delay(tmp_path, owner.owner_id) == 4
    assert len(request_context._ADMITTED_LANES) == len(discovery._PLANNER_SCHEDULES) == 2
    assert {key[1] for key in discovery._PLANNER_SCHEDULES} == {"a", "b"}


def test_mid_read_change_is_not_an_idle_proof(tmp_path, monkeypatch):
    root = tmp_path / "store"
    policy_dir = root / "progress_policies"
    policy_dir.mkdir(parents=True)
    policy = policy_dir / "p.json"
    policy.write_text('{"policy_id":"p","thread_id":"t","next_due_at":1004}')
    read = discovery._wake_source_json

    def update(path, home):
        row = read(path, home)
        policy.write_text('{"policy_id":"p","thread_id":"t","next_due_at":1001}')
        note_pending_projection_dirty(root, "schedule")
        return row

    with monkeypatch.context() as patch:
        patch.setattr(discovery, "_wake_source_json", update)
        assert _planner_delay(tmp_path, "local/main") == 0
    assert _planner_delay(tmp_path, "local/main") == 1
