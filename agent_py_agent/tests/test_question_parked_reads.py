"""交错归还两条连接后仍能复用有写入的页，读到外部提交的变更。"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.io.sqlite_lease import SQLiteLeaseExpiredError
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.runtime_db.recovery_guard import retire_parked_runtime_connections
from agent_py_agent.agent.runtime_db.schema import parked_runtime_connection_reuse
from agent_py_agent.tests.test_hist_question import _finished_runs, _runtime_db
from scripts.history_gate.counter import CounterFile, compile_counter


def _parents(repo, owner, n):
    for i in range(n, 0, -(n // 6)):
        ref = repo.parent_execution_ref(owner_id=owner, run_id=f"run-{i}", attempt_id=f"at-{i}")
        assert ref.agent_run_id == f"ar-{i}"


def _resume(repo, owner, n):
    with parked_runtime_connection_reuse():
        _parents(repo, owner, n)


def _exercise(path, owner, n):
    with _runtime_db(path) as (repo, peer):
        _finished_runs(peer, n)
        peer.execute("UPDATE tasks SET owner_id=?", (owner,))
        peer.commit()
        # 短读先取、后还。另一条连接独立提交，中途不持读快照。
        with repo._short_parked_runtime_connection() as reader:
            assert reader.execute("SELECT 1").fetchone()[0] == 1
            with sqlite_connection_scope(False), parked_runtime_connection_reuse():
                with repo._runtime_connection() as writer:
                    writer.execute("UPDATE agent_runs SET updated_at=updated_at+1 WHERE agent_run_id=?", (f"ar-{n}",))
                    writer.commit()
                _parents(repo, owner, n)
        with pytest.raises(SQLiteLeaseExpiredError):
            writer.execute("SELECT 1")
        _resume(repo, owner, n)
        peer.execute("UPDATE agent_runs SET current_attempt_id='changed' WHERE agent_run_id=?", (f"ar-{n}",))
        peer.commit()
        with parked_runtime_connection_reuse(), pytest.raises(ValueError, match="attempt mismatch"):
            repo.parent_execution_ref(owner_id=owner, run_id=f"run-{n}", attempt_id=f"at-{n}")
        assert retire_parked_runtime_connections(path) == 2


@pytest.mark.parametrize("n", (4500, 45000))
@pytest.mark.parametrize("owner", ("local/main", "providers/feishu/users/reading"))
def test_resume_after_overlap(tmp_path, owner, n):
    with CounterFile(tmp_path, compile_counter(tmp_path)) as counter:
        with counter.phase("plain.1"):
            subprocess.run([sys.executable, "-m", "agent_py_agent.tests.test_question_parked_reads",
                            str(tmp_path / owner / "runtime.db"), owner, str(n)],
                           check=True, env={**os.environ, **counter.env})
        counter.rows()
        reads = [(stack, count) for _, _, _, op, _, stack, count in counter.detail
                 if op in ("pread", "pread64") and "test_question_parked_reads.py:_parents" in stack]
        cold = sum(count for stack, count in reads if "test_question_parked_reads.py:_resume" not in stack)
        resumed = sum(count for stack, count in reads if "test_question_parked_reads.py:_resume" in stack)
        print(owner, n, "首次与交错归还后读取", cold, resumed)
        assert cold > 20 and resumed < 10


if __name__ == "__main__":
    _exercise(Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]))
