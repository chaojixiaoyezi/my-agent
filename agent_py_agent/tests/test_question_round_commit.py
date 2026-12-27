"""一个首终态两份同户明细只提交一次。回滚、错户和可选明细失败保持分离。"""
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.model import llm_metrics
from agent_py_agent.agent.common.packed_body import unpack
from agent_py_agent.agent.contracts.model_call_ledger import (
    ModelCallLedger,
    ModelCallLedgerOptions,
    ModelCallStartedParams,
)
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.observability import task_call_inspector, waiting_rounds
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import put_kept
from agent_py_agent.tests.test_hist_usage import _home
from agent_py_agent.tests.test_telemetry_ledger_and_inspector import _end_model_call


@pytest.mark.parametrize("n", [4500, 45000])
@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_join_round(tmp_path, monkeypatch, provider, n):
    home = _home(tmp_path / "home", provider)
    root = home.owner_home_dir
    path = kept_files.db_path_for_root(root, "user")
    agent = SimpleNamespace(home_paths=home, config=SimpleNamespace(llm_call_records_enabled=True))
    ledger = agent._model_call_ledger = ModelCallLedger(ModelCallLedgerOptions(record_sink=llm_metrics.make_record_sink(agent)))
    params = SimpleNamespace(task_id="task", run_id="run", thread_id="thread")
    commits = []
    drains = []

    def finish(call, status="finished", *, bound=agent):
        ledger.started(ModelCallStartedParams(call_id=call, run_id="run", backend="echo", model="m", input_tokens=10))
        task_call_inspector.bind_model_call_telemetry(ledger, call, bound, params)
        _end_model_call(ledger, call, status)
        _end_model_call(ledger, call, status)

    def take(place):
        drains.append((place, kept_files.open_transaction(path) is None))

    def rounds(peer):
        return [json.loads(unpack(body))["round"]["round_id"] for body, in peer.execute(
            "SELECT body FROM telemetry_rounds_waiting ORDER BY seq")]

    monkeypatch.setattr(waiting_rounds, "take", take)
    with kept_files.writable_process_scope(), sqlite_connection_scope(True), closing(sqlite3.connect(path)) as peer:
        put_kept(root / "conversations" / "wake_queue" / "urgent" / "first.json", {"n": n})
        with kept_files.transaction(root, scope="user") as db:
            db.execute("WITH RECURSIVE h(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM h WHERE i<?) "
                       "INSERT INTO llm_call_records(record_id,call_id,owner_id,status,started_at,created_at) "
                       "SELECT 'r-'||i,'c-'||i,?,'completed',0,i FROM h", (n, home.owner_id))
        with kept_files.read_leaf(root, "user") as db:
            db.set_trace_callback(commits.append)
        try:
            for status in ("finished", "failed", "timed_out"):
                finish(status, status)
        finally:
            with kept_files.read_leaf(root, "user") as db:
                db.set_trace_callback(None)
        print(provider, n, commits.count("COMMIT"), "确认")
        assert rounds(peer) == ["finished", "failed", "timed_out"]
        assert peer.execute("SELECT count(*) FROM llm_call_records").fetchone() == (n + 3,)
        with peer:
            peer.execute("UPDATE telemetry_rounds_waiting SET seq=31 WHERE seq=3")
        finish("boundary")
        assert drains == [(root, True)]
        agent.config.llm_call_records_enabled = False
        finish("disabled")
        assert rounds(peer)[-1] == "disabled"
        assert not peer.execute("SELECT 1 FROM llm_call_records WHERE call_id='disabled'").fetchone()
        agent.config.llm_call_records_enabled = True
        with peer:
            peer.execute("""CREATE TRIGGER fail_round BEFORE INSERT ON telemetry_rounds_waiting
                        BEGIN SELECT RAISE(ABORT,'round unavailable'); END""")
        finish("round-failed")
        assert peer.execute("SELECT status FROM llm_call_records WHERE call_id='round-failed'").fetchone() == ("completed",)
        with peer:
            peer.execute("DROP TRIGGER fail_round")
            peer.execute("""CREATE TRIGGER fail_call BEFORE INSERT ON llm_call_records
                        BEGIN SELECT RAISE(ABORT,'call unavailable'); END""")
        finish("call-failed")
        assert rounds(peer)[-1] == "call-failed"
        with peer:
            peer.execute("DROP TRIGGER fail_call")
        other = _home(tmp_path / "other", "feishu" if provider == "local" else "local")
        put_kept(other.owner_home_dir / "conversations" / "wake_queue" / "urgent" / "first.json", {"n": n})
        finish("split", bound=SimpleNamespace(home_paths=other, config=agent.config))
        assert "split" not in rounds(peer)
        with closing(sqlite3.connect(kept_files.db_path_for_root(other.owner_home_dir, "user"))) as foreign:
            assert rounds(foreign) == ["split"]
        assert commits.count("COMMIT") == 3
