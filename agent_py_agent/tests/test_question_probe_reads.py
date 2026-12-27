"""探针按类点查，同一步里同一只读版本不反复读修订号和待办。"""
import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.conversation import observation_index as obs
from agent_py_agent.agent.conversation import usage_index
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import put_kept
from agent_py_agent.tests.test_hist_usage import _home
from agent_py_agent.tests.test_question_usage import _rows


@pytest.mark.parametrize("provider", ["local", "feishu"])
@pytest.mark.parametrize("n", [4500, 45000])
def test_step_probes(tmp_path, provider, n):
    root = _home(tmp_path / "home", provider).owner_home_dir
    path = kept_files.db_path_for_root(root, "user")
    queue = root / "conversations" / "wake_queue" / "urgent"
    family = kept_files.resolve_kept_dir_ref(queue).family.name
    marker = obs.observations_table_marker("conversations")
    sql = []
    work = 0

    def tick():
        nonlocal work
        work += 1
        return 0

    def read():
        with kept_files.readonly_probe_scope(root) as get:
            db = get()
            db.set_trace_callback(sql.append)
            db.set_progress_handler(tick, 100)
            try:
                return (kept_files.change_token(queue),
                        usage_index.query_thread_revision(root, "space", "thread"),
                        obs.query_conv_turn_flags(root, "conversations").has_unhandled_observations)
            finally:
                db.set_progress_handler(None, 0)
                db.set_trace_callback(None)

    with kept_files.writable_process_scope(), sqlite_connection_scope(True):
        put_kept(queue / "first.json", {"sequence": 1})
        with kept_files.transaction(root, scope="user") as db:
            db.executemany("INSERT INTO model_usage_events VALUES(?,?,?,?,?,?,?,?)", _rows(n))
            db.executemany("INSERT INTO kept_families(family,enabled,changes) VALUES(?,1,?)",
                           ((f"user_model_usage:workspace/runtime/workspaces/{i}/conversations/model_usage", i)
                            for i in range(n)))
            db.execute("DELETE FROM kept_families WHERE family=?", (marker,))
        with kept_files.working_on(root):
            first = read()
            assert first[2] and read() == read() == first
            counts = [sum(part in q for q in sql) for part in
                      ("FROM kept_families WHERE enabled=1", "ORDER BY byte_offset DESC", "FROM conversation_guidance_entries")]
            point_reads = sum("FROM kept_families WHERE family=" in q and "changes" in q for q in sql)
            print(n, provider, "全表、修订、待办", counts, "按类", point_reads, "指令百条", work)
            with closing(sqlite3.connect(path)) as peer, peer:
                peer.execute("UPDATE kept_families SET changes=changes+1 WHERE family=?", (family,))
                peer.execute("INSERT INTO kept_families(family,enabled,changes) VALUES(?,1,0)", (marker,))
                peer.execute("DELETE FROM model_usage_events WHERE event_id=?", (str(n - 1),))
            second = read()
            assert second[0] == first[0] + 1 and second[1][2] == first[1][1] and not second[2]
            with kept_files.transaction(root, scope="user") as db:
                db.execute("UPDATE kept_families SET enabled=0 WHERE family=?", (family,))
                db.execute("DELETE FROM kept_families WHERE family=?", (marker,))
                db.execute("DELETE FROM model_usage_events WHERE event_id=?", (str(n - 2),))
            third = read()
            assert third[0] is None and third[1][2] == second[1][1] and third[2]
            assert counts == [0, 1, 1] and point_reads == 1 and work < 100
