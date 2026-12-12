"""后台任务分页只读接管。"""
from types import SimpleNamespace


def test_retirement_pages_resume_read_only_without_creating_projection(tmp_path, monkeypatch):
    import json

    from agent_py_agent.agent.conversation import ConversationStore
    from agent_py_agent.agent.conversation.background_team_lifecycle import _retirement_task_scan
    from agent_py_agent.agent.conversation.session_tasks import SessionTask

    tasks = ConversationStore(tmp_path / "conversations").session_tasks
    for number in range(23):
        task = SessionTask(f"history-{number:02}", "sender", "target", "fixture", status="done")
        tasks._path(task.task_id).write_text(json.dumps(task.to_dict()))
    index_path = tasks._list_index().path
    assert not index_path.exists()

    config = SimpleNamespace(retention_scan_slice_entries=5, retention_scan_slice_ms=1000)
    observed = []
    page = tasks.list_page

    def observe(**options):
        assert options["read_only"] is True and options["limit"] <= 5
        result = page(**options)
        observed.extend(task.task_id for task in result["items"])
        return result

    monkeypatch.setattr(tasks, "list_page", observe)
    for _ in range(10):
        task, complete, _version = _retirement_task_scan(tasks, "target", config)
        assert task is None
        if complete:
            break
    assert complete and len(observed) == len(set(observed)) == 23
    assert not index_path.exists()
