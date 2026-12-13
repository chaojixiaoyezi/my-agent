"""合成单一会话的日程证据、准入提示和多轮续跑。"""
import json
import time
from collections import OrderedDict
from dataclasses import asdict
from types import SimpleNamespace as NS

import pytest

from agent_py_agent.agent import owner_wake_discovery as wake
from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
from agent_py_agent.agent.conversation import input_dependencies, process_events, runtime
from agent_py_agent.agent.conversation.models import WakeSignal
from agent_py_agent.agent.gateway_parts import io, request_context
from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
from agent_py_agent.agent.local_storage import owner_read_index as index
from agent_py_agent.agent.user_space.owner_resolver import owner_identity_from_owner_id


@pytest.fixture(params=("local/main", "providers/feishu/users/synthetic"))
def layout(tmp_path, request, monkeypatch):
    home = tmp_path / "owners" / request.param
    root = home / "conversations"
    root.mkdir(parents=True)
    monkeypatch.setattr(wake, "_PLANNER_SCHEDULES", OrderedDict())
    monkeypatch.setattr(index, "_PENDING_DIRTY", OrderedDict())
    return NS(home=home, owner=request.param, root=root)


def _read(layout):
    return wake.owner_wake_schedule(layout.home, layout.owner, layout.root, planner_deadline=time.monotonic() + 5)


def _policy(layout, due, name="p"):
    directory = layout.root / "progress_policies"
    directory.mkdir(exist_ok=True)
    (directory / f"{name}.json").write_text(json.dumps({
        "policy_id": name, "thread_id": "topic", "next_due_at": due,
    }), encoding="utf-8")


def test_unverified_directory_is_not_idle_even_after_a_verified_empty_read(layout, monkeypatch):
    assert _read(layout) == (True, False, None)

    def refuse(*args, **kwargs):
        raise NoFollowPathError("synthetic directory unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(wake, "open_directory_beneath", refuse)
        assert _read(layout) == (False, False, None)
        assert not wake._PLANNER_SCHEDULES
    assert _read(layout) == (True, False, None)


def test_changed_processing_observation_rechecks_ordinary_record(layout, monkeypatch):
    identity = owner_identity_from_owner_id(layout.owner)
    path = layout.home / "request.json"
    path.write_text(json.dumps({
        "id": path.stem, "status": "processing", "turn_phase": "open",
        REQUEST_OWNER_KEY: asdict(identity), "conversation": {"thread_id": "topic"},
    }), encoding="utf-8")
    # 路径与内容始终不变；只给目录项一个较早的元数据观察。
    current = path.lstat()
    prior = NS(st_mode=current.st_mode, st_dev=current.st_dev, st_ino=current.st_ino,
               st_size=current.st_size, st_ctime_ns=current.st_ctime_ns, st_mtime_ns=current.st_mtime_ns - 1)
    reads = []
    original = io.read_json_file_report

    def counted(path, **kwargs):
        reads.append(kwargs["blocking"])
        return original(path, **kwargs)

    monkeypatch.setattr(io, "read_json_file_report", counted)
    monkeypatch.setattr(request_context, "_ADMITTED_LANES", OrderedDict())
    expected = identity, "topic", ()
    assert request_context._processing_lane(NS(path=path, stat=lambda **kw: prior)) == expected
    assert request_context._processing_lane(NS(path=path, stat=lambda **kw: current)) == expected
    assert reads == [False, False]


def test_eviction_cannot_restore_old_due_or_partial_coverage(layout, monkeypatch):
    monkeypatch.setattr(index, "_MAX_MEMO_ENTRIES", 1)
    _policy(layout, 1004)
    assert _read(layout) == (True, False, 1004)
    _policy(layout, 1001)
    index.note_pending_projection_dirty(layout.root, "schedule")
    index.note_pending_projection_dirty(layout.home, "wake")
    assert not index.pending_projection_changes(layout.root, "schedule")
    assert _read(layout) == (True, False, 1001)
    for i in range(36):
        _policy(layout, 1100 + i, f"extra{i}")
    assert _read(layout) == (False, False, None)
    _policy(layout, 1010)
    index.note_pending_projection_dirty(layout.root, "schedule")
    index.note_pending_projection_dirty(layout.home, "wake")
    results = [_read(layout) for _ in range(5)]
    assert results[-1] == (True, False, 1010)
    assert set(results) == {(False, False, None), (True, False, 1010)}


def test_retirement_and_cold_discovery_consume_the_same_complete_schedule(layout, monkeypatch):
    due = time.time() + 600
    _policy(layout, due)
    assert _read(layout) == (True, False, due)

    def unexpected(*args, **kwargs):
        pytest.fail("verified schedule must not open an index or scan another page")

    monkeypatch.setattr(wake, "OwnerReadIndex", unexpected)
    monkeypatch.setattr(wake, "directory_page", unexpected)
    monkeypatch.setattr(wake, "_retirement_links_present", lambda *args: False)
    read = NS(stamp=lambda *args, **kw: 1, deadline=time.monotonic() + 5, future_due=float("inf"), names=unexpected)
    assert not wake._retirement_conversation_present(layout.home, layout.root, read, due - 10)
    assert read.future_due == due
    monkeypatch.setattr(process_events, "owner_has_pending_process_completions", lambda *a: False)
    for name in ("_owner_runtime_wake_due", "_has_unfinished_subagent_run", "_has_due_scheduler_fact",
                 "_has_unfinished_task_ledger"):
        monkeypatch.setattr(wake, name, lambda *args, **kwargs: False)
    deadlines = []
    assert wake._owner_has_hard_facts(layout.home, deadline_out=deadlines) is False
    assert deadlines == [due]


def test_yielded_due_llm_keeps_its_age_at_each_clean_turn_boundary(monkeypatch):
    run = dict(run_id="run", job_id="job", thread_id="topic", status="waiting", trigger="due", use_llm=True,
               scheduled_for=1000., started_at=1001., wake_signal_id="initial")
    claim = [None, None]
    link = NS(status="active", thread_id="topic", superseded_by_task_id="", cancellation_scope="")
    store = NS(tasks=NS(load=lambda key: link, link_report=lambda *a: (link, None)),
               claims=NS(load_report=lambda thread: tuple(claim), foreground_blocks_background=lambda *a, **kw: False))
    repo = NS(get_active_run=lambda key, **kw: run, owner={"id": "synthetic"})
    service = NS(repository=repo, monitor_jitter_window_seconds=30, slow_transition_seconds=lambda: 5.)
    scheduler = NS(runtime=NS(agent=NS()), scheduler_service=service, store=store, _wake_retry_after={},
                   _recovery_guard=NS(block_for_task=lambda key: None))
    monkeypatch.setattr(runtime, "user_input_turn_on_lane", lambda *a, **kw: True)
    monkeypatch.setattr(input_dependencies, "task_has_waiting_input", lambda *a: False)
    monkeypatch.setattr(runtime, "wake_attempt_deferred", lambda *a: False)
    monkeypatch.setattr(runtime, "wake_attempt_waiting", lambda *a: False)
    monkeypatch.setattr(runtime, "_wake_signal_root_is_inactive", lambda *a, **kw: False)

    def waits(now, previous):
        successor = WakeSignal(
            wake_signal_id=f"{previous}-next", thread_id="topic", root_task_id="run",
            reason=runtime.USER_INPUT_YIELD_WAKE_REASON, created_at=now,
            dedupe_key=f"user-input-yield:run:{previous}",
            metadata={"scheduler_run_id": "run", "scheduler_job_id": "job", "yielded_wake_signal_id": previous},
        )
        skipped = runtime._skip_pending_wake_signal(
            scheduler, successor, current=now, reported=set(), handled=set(), attempted=set(),
        )
        return skipped, runtime._wake_waits_this_tick(scheduler, successor, now)

    assert waits(1006., "initial") == (False, False)
    assert waits(1007., "initial-next") == (False, False)
    assert waits(1005., "initial") == (True, True)
    claim[0] = {"status": "running", "recover_same_task_only": True}
    assert waits(1010., "initial") == (True, True)
    claim[:] = [None, {"error": "unavailable"}]
    assert waits(1010., "initial") == (True, True)
    claim[:] = [{"status": "finished"}, None]
    for field, value in (("trigger", "manual"), ("cancel_requested_at", 1003), ("status", "running"),
                         ("use_llm", False)):
        with monkeypatch.context() as patch:
            patch.setitem(run, field, value)
            assert waits(1010., "initial") == (True, True)
