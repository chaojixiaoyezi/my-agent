"""主回合等待输入时只结束本次执行，巡检也必须等最外层提交。"""
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime_mixin import _settle_main_agent_run
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.runtime_db import repository


@pytest.mark.parametrize(("owner", "status"), [
    ("local/main", "approval_required"),
    ("providers/feishu/users/alice", "needs_user_input"),
])
def test_recoverable_turn_notifies_after_attempt_commit(tmp_path, monkeypatch, owner, status):
    root = tmp_path / "owners" / owner
    root.mkdir(mode=0o700, parents=True)
    repo = repository.RuntimeRepository(root / "runtime.db")
    made = repo.record_run_creation(owner_id=owner, goal="等待输入", run_id="run-1", role="main")
    agent = SimpleNamespace(subagents=SimpleNamespace(runtime_db=repo),
                            conversation_store=ConversationStore(root / "conversations"))
    params = SimpleNamespace(run_id="run-1", attempt_id=made["attempt_id"], task_id=made["task_id"])
    observed = []
    with closing(sqlite3.connect(root / "runtime.db")) as other:
        def state():
            return other.execute("SELECT status FROM agent_attempts WHERE attempt_id=?",
                                 (made["attempt_id"],)).fetchone()[0]

        monkeypatch.setattr(repository, "note_orphan_change", lambda home: observed.append((home, state())))
        with pytest.raises(InterruptedError), repo.transaction():
            assert repo.settle_agent_attempt(agent_run_id=made["agent_run_id"], attempt_id=made["attempt_id"])["settled"]
            raise InterruptedError
        assert state() == "running"
        rolled_back = observed.copy()
        observed.clear()
        _settle_main_agent_run(agent, params, SimpleNamespace(runtime_status=status))
        assert state() == "done"
        assert (rolled_back, observed) == ([], [(root, "done")])
