"""同批一个任务超出段上限，不能只推进它的轮次水位。"""
import pytest

from agent_py_agent.agent.observability import waiting_rounds
from agent_py_agent.agent.observability.task_call_inspector import TaskCallInspector
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_fc_model_rounds_waiting import _inspector, _round, _rounds


@pytest.mark.parametrize("parts", ["local/main", "providers/feishu/users/alice"])
def test_oversize_frame_rolls_back_its_task_only(tmp_path, parts, caplog):
    root = tmp_path / "owners" / parts
    root.mkdir(mode=0o700, parents=True)
    with kept_files.writable_process_scope():
        try:
            _inspector(root).append_round("ask", _round("ask", 1), create_if_missing=True)
            small = TaskCallInspector(root, owner_id="o1", cold_segment_max_bytes=8192)
            small.note_round("ask", _round("ask", 2))
            small.note_round("ask", _round("ask", 3, model="长" * 8192))
            small.note_round("other", _round("other", 1))
            waiting_rounds.take(root)
            assert "TASK_ROUNDS_NOT_KEPT task=ask" in caplog.text
            assert _rounds(root, "other") == ["other-1"]
            with kept_files.read_connection(root, scope="user") as conn:
                tails = conn.execute("SELECT last_seq FROM telemetry_rounds WHERE task_id='ask'").fetchall()
                assert [row[0] for row in tails] == [1]
            small.note_round("ask", _round("ask", 4))
            assert _rounds(root, "ask") == ["ask-1", "ask-4"]
        finally:
            kept_files.close_connections(root)
