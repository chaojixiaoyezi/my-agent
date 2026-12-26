"""旧任务一份原件坏掉，只用可核实的编号归属诊断。"""
from types import SimpleNamespace

import pytest

from agent_py_agent.cli.resume_loop import run_manual_resume
from agent_py_agent.tests.test_fr_monitor_task_record_pack import CHANNELS, _home
from agent_py_agent.tests.test_resume_complete_search import _card


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("damage", [
    "missing_card", "bad_card", "missing_workspace", "bad_workspace", "no_identity", "invalid_id",
])
def test_resume_diagnosis_follows_id(tmp_path, channel, damage):
    env = _home(tmp_path, channel)
    agent = SimpleNamespace(home_paths=env.home)
    work = _card(env.root / "tasks/2025-12-01/project", "original")
    card, frozen = work / "task.yaml", work / "run_workspace.json"
    if damage == "missing_card":
        card.unlink()
    elif damage == "bad_card":
        card.write_bytes(b"\xff")
    elif damage == "missing_workspace":
        frozen.unlink()
    elif damage == "bad_workspace":
        frozen.write_bytes(b"{")
    elif damage == "invalid_id":
        card.write_text("task_id: 5")
    else:
        card.unlink()
        frozen.write_bytes(b"{}")
    for ref in ("other", "original", str(work)):
        outcome = run_manual_resume(agent, task_ref=ref)
        assert outcome.rounds == 0 and outcome.status == "unresumable"
        if damage == "no_identity" and ref != str(work):
            assert outcome.reason == "task_search_incomplete"
        elif ref == "other":
            assert outcome.reason == "task_facts_not_found"
        else:
            assert outcome.reason == "task_facts_unreadable"
