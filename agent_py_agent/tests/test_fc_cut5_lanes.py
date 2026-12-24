"""正常任务列表维护的回执：保持代次和发表位置，只数最后拼回执的页头 SQL。"""
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.agent.user_space import kept_files


@pytest.fixture
def store(tmp_path):
    owner = tmp_path / "owners" / "local" / "alice"
    owner.mkdir(parents=True)
    with kept_files.writable_process_scope():
        try:
            yield owner, ConversationStore(owner / "conversations").session_tasks
        finally:
            kept_files.close_connections(owner, scope="user")


@contextmanager
def _traced(conn):
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        yield statements
    finally:
        conn.set_trace_callback(None)


def _check_count(statements, after):
    mark = next(i for i, query in enumerate(statements) if query.startswith(after))
    reads = [query for query in statements[mark + 1:] if " FROM conv_list_meta " in query]
    assert len(reads) == 1, reads


def _budget():
    return RetentionScanBudget(max_entries=128, max_bytes=1048576, deadline=float("inf"))


def test_first_empty_task_list_receipt(store):
    owner, tasks = store
    index = tasks._list_index()
    with kept_files.transaction(owner, scope="user", durable=False) as conn:
        with _traced(conn) as statements:
            receipt = index.refresh_page(budget=_budget())
    page = index.page(projection_only=True)
    assert page["items"] == []
    assert receipt == {"coverage": "complete", "generation": page["generation"], "publication_position": 0}
    _check_count(statements, "DELETE FROM sessiontasklist_publications WHERE conv_scope=")


@pytest.mark.parametrize("kind", ["session_task", "learning_pending"])
def test_settled_receipt_after_new_task(store, kind):
    owner, tasks = store
    first = tasks.create(SessionTaskDraft("sender", "reader", "ordinary"), now=1.0)
    index = tasks._list_index() if kind == "session_task" else tasks._learning_index()
    index.refresh_page(budget=_budget())
    with kept_files.transaction(owner, scope="user", durable=False) as conn:
        with _traced(conn) as statements:
            receipt = index._rt_finished_page()
    page = index.page(projection_only=True)
    assert receipt == {"coverage": "complete", "generation": page["generation"],
                       "publication_position": page["publication_position"]}
    if kind == "session_task":
        assert [item["task_id"] for item in page["items"]] == [first.task_id]
        assert receipt["publication_position"] > 0
        _check_count(statements, "SELECT 1 FROM sessiontasklist_publications WHERE")
    else:
        assert page["items"] == [] and receipt["publication_position"] == 0
        _check_count(statements, "SELECT changes FROM kept_families WHERE")
