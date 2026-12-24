"""普通同一用户的任务保全、会话写入与分页。只使用临时合成数据。"""
from agent_py_agent.agent.conversation.session_task_retention import maintain_session_task_payloads_lane
from agent_py_agent.agent.memory_store import retention_scan
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import kept_bytes
from agent_py_agent.tests.test_issues_w8_session_task_payloads import _fixture, _request


def test_kept_retention_waits_at_original_cursor_for_reference_index(tmp_path, monkeypatch):
    home, conversation, task, _, now = _fixture(tmp_path, sender="")
    path = conversation.session_tasks._path(task.task_id)
    assert kept_files.active_ref(path) is not None
    before = kept_bytes(path)
    pins = retention_scan._RetentionPins(home.owner_home_dir, complete=False)
    monkeypatch.setattr(retention_scan, "current_retention_pins", lambda *a, **kw: (pins, False))
    result = maintain_session_task_payloads_lane(_request(home, now))
    assert result["deferred_reason"] == "pins_incomplete"
    assert result["cursor"]["directory"] == {}
    assert result["skipped"] == {"pins_incomplete": 1}
    assert kept_bytes(path) == before


def test_claim_small_directory_probe_reads_same_number_in_20_and_2000(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation.claim_activity_projection import _small_proof

    monkeypatch.setattr(kept_files, "change_token", lambda directory: 1)
    reads = []
    for total in (20, 2000):
        def listing(directory, pattern, *, limit=None, page_size=None):
            length = total if limit is None else min(total, limit)
            reads.append(length)
            return tuple(f"claim-{index:04}.json" for index in range(length))

        monkeypatch.setattr(kept_files, "listing", listing)
        assert _small_proof(tmp_path) == (None, 17, None)
    assert reads == [17, 17]
