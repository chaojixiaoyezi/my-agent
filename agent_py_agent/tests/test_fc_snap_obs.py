"""普通本地显示在一次提交前后仍取到一致的一份。"""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from agent_py_agent.agent.local_storage import waiting_rows
from agent_py_agent.agent.local_storage.records import LocalRecordInput
from agent_py_agent.agent.local_storage.store import LocalStore
from agent_py_agent.agent.observability import task_call_retention as pack
from agent_py_agent.agent.observability.task_call_inspector import TaskCallInspector, TaskCallRecord
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path


@pytest.mark.parametrize('group_size', [1, 2])
@pytest.mark.parametrize('explicit_id', [None, 42])
def test_direct_edit_committed_before_queue_write_keeps_body_and_title(tmp_path, monkeypatch, group_size, explicit_id):
    home = tmp_path / 'owners/local/main'
    home.mkdir(parents=True)
    RuntimeRepository(runtime_db_path(home))
    store = LocalStore(home / 'workspace/runtime/workspaces/demo/local_store/local.db')
    old = [LocalRecordInput('note', str(number), '旧标题', '旧正文', record_id=explicit_id if number == 0 else None)
           for number in range(group_size)]
    record_id = str(explicit_id) if explicit_id is not None else store.make_record_id('note', '0')
    assert waiting_rows.hold(store, old)
    original = store.upsert_records

    def publish_after_direct_edit(queued):
        store.upsert_record(source_type='note', source_id='0', title='新标题', content='新正文', record_id=record_id)
        return original(queued)

    monkeypatch.setattr(store, 'upsert_records', publish_after_direct_edit)
    waiting_rows.take(store)
    result = store.get_record(record_id)
    assert (result.title, result.content) == ('新标题', '新正文')
    with closing(sqlite3.connect(runtime_db_path(home))) as db:
        assert db.execute('SELECT count(*) FROM search_rows_waiting').fetchone() == (0,)
    if group_size == 2:
        assert store.get_record(store.make_record_id('note', '1')).content == '旧正文'
    store.upsert_record(source_type='note', source_id='0', title='再改', content='第三版', record_id=record_id)
    assert store.get_record(record_id).content == '第三版'


def test_an_id_first_indexed_during_a_list_occupies_one_slot(tmp_path, monkeypatch):
    home = tmp_path / 'owners/local/main'
    home.mkdir(parents=True)
    inspector = TaskCallInspector(home, owner_id='fixture-owner')
    inspector.upsert_task_call(dict(task_id='first', started_at=1.0))
    extra = TaskCallRecord('second', started_at=2.0, owner_id='fixture-owner').to_dict()
    original = pack._RuntimePackIndex.execute

    def execute(index, sql, parameters=()):
        if sql.startswith('SELECT task_calls.*,'):
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(inspector.upsert_task_call, extra).result()
        return original(index, sql, parameters)

    monkeypatch.setattr(pack._RuntimePackIndex, 'execute', execute)
    rows, partial = pack.indexed_task_page(
        home, 'fixture-owner', {}, 5, 0, {'second': []}, {'skipped_tasks': 0, 'errors': []},
        merge_task=lambda native, _calls: native if native is not None else extra)
    assert [row['task_id'] for row in rows] == ['first', 'second']
    assert partial == 0

