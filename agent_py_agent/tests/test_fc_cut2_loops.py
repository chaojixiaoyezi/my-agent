"""普通进度列表的读取次数和下次查询可见性。"""

import os
from math import inf
from types import SimpleNamespace
from unittest.mock import patch

from agent_py_agent.agent.conversation import runtime
from agent_py_agent.agent.conversation.store_progress import ProgressStore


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
    assert [call.args for call in stamp.call_args_list] == [(policies,), (policies,)]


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
