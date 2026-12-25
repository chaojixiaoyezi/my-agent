"""两次查询同时收队，迟到的回执不能误删复用行号的新问题。"""
import pytest

from agent_py_agent.agent.local_storage import waiting_rows
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_fc_search_rows_waiting import _ask, _store, _stored, _waiting


@pytest.mark.parametrize("parts", ["local/main", "providers/feishu/users/alice"])
def test_acknowledge_only_the_rows_that_were_stored(tmp_path, monkeypatch, parts):
    root = tmp_path / "owners" / parts
    with kept_files.writable_process_scope():
        try:
            first, second = _store(root), _store(root)
            _ask(first, 1)
            upsert = first.upsert_records
            writes = []

            def interleave(rows):
                writes.append(len(rows))
                result = upsert(rows)
                if len(writes) == 1:
                    waiting_rows.take(second)
                    assert _waiting(root) == 0
                    _ask(second, 2)
                return result

            monkeypatch.setattr(first, "upsert_records", interleave)
            waiting_rows.take(first)
            assert set(_stored(second)) == {"t1:user-1", "ask-1", "t1:user-2", "ask-2"}
            assert writes == [2, 2]
            assert _waiting(root) == 0
        finally:
            kept_files.close_connections(root)
