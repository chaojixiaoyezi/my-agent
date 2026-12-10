"""验证旧提醒信号面对持久历史坏行时能按既有上限结案。"""
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import BackgroundMainAgentScheduler
from agent_py_agent.agent.conversation.wake_poison import WAKE_POISON_SAME_CAUSE_LIMIT_COUNT
from agent_py_agent.tests.test_scheduler_str3_review import _commit_settlement
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import (
    OWNERS,
    _notices,
    _publish_legacy_attention,
    _stuck_round,
)


@pytest.mark.parametrize("owner", OWNERS)
def test_permanent_history_parse_error_retires_legacy_attention(tmp_path, owner, monkeypatch, capsys):
    agent, repo, job, run, _child = _stuck_round(tmp_path, owner)
    _clock, current = _commit_settlement(agent, repo, job, run, monkeypatch)
    store = agent.conversation_store
    store.wakes.mark_handled(run["wake_signal_id"])
    with repo.history_path.open("ab") as handle:
        handle.write(b"{malformed_history_run\n")
    assert repo._history_index.maintain(max_bytes=1024 * 1024, deadline=time.monotonic() + 10)["complete"]
    legacy = _publish_legacy_attention(store, job["thread_id"], "srun_synthetic_missing")
    assert repo._history_index.read(run_id=legacy.root_task_id) == ([], ["JSONDecodeError"])
    assert repo.effect_run(run["run_id"])["status"] == "unknown"

    for step in range(WAKE_POISON_SAME_CAUSE_LIMIT_COUNT + 2):
        # 模拟重启后仍从持久化尝试账判断已有失败次数。
        worker = BackgroundMainAgentScheduler({"runtime": SimpleNamespace(agent=agent), "store": store})
        assert worker.tick_thread(legacy.thread_id, now=current + step * 3600) == []
        if step + 1 < WAKE_POISON_SAME_CAUSE_LIMIT_COUNT:
            assert store.wakes.pending_one(legacy.wake_signal_id) is not None

    assert store.wakes.pending_one(legacy.wake_signal_id) is None
    rows, errors = store.wakes.attempts.quarantined()
    assert not errors
    receipt, = rows
    assert receipt["wake_signal_id"] == legacy.wake_signal_id
    assert (receipt["reason_code"], receipt["same_cause_count"]) == (
        "error:SCHEDULER_HISTORY_READ_FAILED", WAKE_POISON_SAME_CAUSE_LIMIT_COUNT,
    )
    diagnostics = [line for line in capsys.readouterr().out.splitlines()
                   if legacy.wake_signal_id in line and "SCHEDULER_HISTORY_READ_FAILED" in line]
    assert len(diagnostics) == 1 and "wake_quarantined" in diagnostics[0]
    assert _notices(agent, job) == []
