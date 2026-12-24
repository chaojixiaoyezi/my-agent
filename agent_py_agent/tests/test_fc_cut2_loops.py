"""普通规划列表的读取次数和下次查询可见性。"""

import os
from math import inf
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent_py_agent.agent.conversation import runtime
from agent_py_agent.agent.conversation.store_progress import ProgressStore
from agent_py_agent.agent.user_space.directory_paging import directory_page


def _progress_page(tmp_path):
    policies = tmp_path / "policies"
    policies.mkdir()
    storage = SimpleNamespace(root=tmp_path, policies_dir=policies)
    progress = ProgressStore(storage, require_thread=lambda thread_id: thread_id)
    return SimpleNamespace(store=SimpleNamespace(progress=progress)), policies


def _due(scheduler):
    return runtime._gateway_due_progress_page(scheduler, current=100., deadline=inf)


def test_changed_progress_page_reads_one_start_and_one_end_stamp(tmp_path):
    scheduler, policies = _progress_page(tmp_path)
    rev = runtime.planning_dir_revision(policies)
    scheduler._gateway_progress_idle_state = (rev, None, inf, None)
    with patch.object(runtime, "_planner_dir_stat_stamp", wraps=runtime._planner_dir_stat_stamp) as stamp:
        assert _due(scheduler) == []
    assert set(call.args for call in stamp.call_args_list) == {(policies,)} and stamp.call_count == 3


def test_empty_policy_folder_is_not_listed_again_until_it_changes(tmp_path):
    scheduler, policies = _progress_page(tmp_path)
    os.utime(policies, (1_600_000_000, 1_600_000_000))
    with patch("agent_py_agent.agent.user_space.directory_paging.directory_page", wraps=directory_page) as listed:
        assert _due(scheduler) == [] == _due(scheduler)
        assert listed.call_count == 1
        (policies / "added.json").write_text("{}")
        policy = SimpleNamespace(policy_id="added", enabled=True, next_due_at=10.)
        with patch.object(scheduler.store.progress, "load", return_value=policy):
            assert _due(scheduler) == [policy]
        assert listed.call_count == 2


def test_policy_folder_that_changed_a_moment_ago_is_listed_again(tmp_path):
    scheduler, _policies = _progress_page(tmp_path)
    with patch("agent_py_agent.agent.user_space.directory_paging.directory_page", wraps=directory_page) as listed:
        assert _due(scheduler) == [] == _due(scheduler)
    assert listed.call_count == 2


def test_next_progress_page_sees_policy_added_without_in_process_notice(tmp_path):
    scheduler, policies = _progress_page(tmp_path)
    os.utime(policies, (1_600_000_000, 1_600_000_000))
    assert _due(scheduler) == []
    assert scheduler._gateway_progress_idle_state is not None
    (policies / "added.json").write_text("{}")
    policy = SimpleNamespace(policy_id="added", enabled=True, next_due_at=10.)
    with patch.object(scheduler.store.progress, "load", return_value=policy) as load:
        assert _due(scheduler) == [policy]
    load.assert_called_once_with("added")


def _observation_page(tmp_path, monkeypatch):
    revisions = tmp_path / "obs-generation"
    revisions.write_text("1")
    observations = Mock(spec=runtime.ObservationStore)
    observations.storage = SimpleNamespace(observations_dir=tmp_path / "observations")
    observations.planning_revision.side_effect = lambda *, db_stamp: int(revisions.read_text())
    observations.planning_pending_page.return_value = ([], None)
    scheduler = SimpleNamespace(store=SimpleNamespace(observations=observations), runtime=SimpleNamespace())
    stamp = ((1, 2, 3, 4, 5),)
    tick = runtime._OwnerRuntimeDbTickStamp(tmp_path / "sample.db", stamp, True, 0, False, True)
    scheduler._gateway_obs_clean_state = ("db", 0, 0, stamp)
    monkeypatch.setattr(runtime, "_owner_runtime_db_tick_stamp", lambda store: tick)
    monkeypatch.setattr(runtime, "_kept_db_family_stamp", lambda path: stamp)
    monkeypatch.setattr(runtime, "_runtime_wake_db_revision", lambda path: 0)
    monkeypatch.setattr(runtime, "_gateway_ready_wakes", Mock(return_value=[]))
    monkeypatch.setattr(runtime, "_gateway_due_progress_page", Mock(return_value=[]))
    return scheduler, observations, revisions


def _ready(scheduler):
    return runtime._ready_background_thread_ids(scheduler, current=100., limit=4, deadline=inf)


def test_changed_observation_revision_read_once_before_and_once_after_page(tmp_path, monkeypatch):
    scheduler, observations, _ = _observation_page(tmp_path, monkeypatch)
    assert _ready(scheduler) == ()
    assert observations.planning_revision.call_count == 2
    assert observations.planning_pending_page.call_count == 1
    assert scheduler._gateway_obs_clean_state[1] == 1


def test_next_observation_page_reads_external_generation_change(tmp_path, monkeypatch):
    scheduler, observations, revisions = _observation_page(tmp_path, monkeypatch)
    assert _ready(scheduler) == ()
    assert _ready(scheduler) == ()
    assert observations.planning_pending_page.call_count == 1
    revisions.write_text("2")
    assert _ready(scheduler) == ()
    assert observations.planning_pending_page.call_count == 2
    assert scheduler._gateway_obs_clean_state[1] == 2


def _legacy_observation_page(tmp_path, monkeypatch):
    scheduler, observations, _ = _observation_page(tmp_path, monkeypatch)
    directory = observations.storage.observations_dir
    directory.mkdir()
    journal = tmp_path / "sample-journal"
    journal.write_text("one")
    os.utime(directory, (1_600_000_000, 1_600_000_000))
    os.utime(journal, (1_600_000_000, 1_600_000_000))
    index_path = tmp_path / "sample-index"
    observations._index = SimpleNamespace(path=index_path, journal_path=journal)
    monkeypatch.setattr(runtime, "_owner_runtime_db_tick_stamp", lambda store: None)
    scheduler._gateway_obs_clean_state = (
        runtime.planning_dir_revision(directory), runtime._planner_dir_stat_stamp(directory),
        None, runtime._kept_db_family_stamp(index_path), None,
    )
    return scheduler, observations, journal


def test_changed_legacy_observation_journal_reads_both_sources_only_at_page_boundaries(tmp_path, monkeypatch):
    scheduler, observations, _ = _legacy_observation_page(tmp_path, monkeypatch)
    with (
        patch.object(runtime, "_planner_dir_stat_stamp", wraps=runtime._planner_dir_stat_stamp) as directory,
        patch.object(runtime, "_planner_regular_stat_stamp", wraps=runtime._planner_regular_stat_stamp) as journal,
    ):
        assert _ready(scheduler) == ()
    assert (directory.call_count, journal.call_count) == (2, 2)
    assert observations.planning_pending_page.call_count == 1


def test_next_legacy_observation_page_sees_journal_changed_by_another_writer(tmp_path, monkeypatch):
    scheduler, observations, journal = _legacy_observation_page(tmp_path, monkeypatch)
    assert _ready(scheduler) == ()
    assert _ready(scheduler) == ()
    assert observations.planning_pending_page.call_count == 1
    journal.write_text("external ordinary update")
    assert _ready(scheduler) == ()
    assert observations.planning_pending_page.call_count == 2


def _current_write_stamp(monkeypatch):
    recorded_at = 2_000_000_000
    monkeypatch.setattr(runtime.time, "time", lambda: recorded_at)
    stamp_ns = recorded_at * 1_000_000_000
    return ((1, 2, 3, stamp_ns, stamp_ns),)


def test_recent_observation_write_does_not_read_unusable_end_revision(tmp_path, monkeypatch):
    scheduler, observations, _ = _observation_page(tmp_path, monkeypatch)
    with patch.object(runtime, "_kept_db_family_stamp", return_value=_current_write_stamp(monkeypatch)) as end_stamp:
        assert _ready(scheduler) == ()
    assert end_stamp.call_count == 1
    assert observations.planning_revision.call_count == 1
    assert scheduler._gateway_obs_clean_state is None


def test_next_page_sees_new_revision_after_a_recent_write(tmp_path, monkeypatch):
    scheduler, observations, revisions = _observation_page(tmp_path, monkeypatch)
    with patch.object(runtime, "_kept_db_family_stamp", return_value=_current_write_stamp(monkeypatch)):
        assert _ready(scheduler) == ()
    revisions.write_text("3")
    assert _ready(scheduler) == ()
    assert observations.planning_pending_page.call_count == 2
    assert scheduler._gateway_obs_clean_state[1] == 3
