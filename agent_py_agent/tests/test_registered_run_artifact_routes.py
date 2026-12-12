"""已登记子产物沿真实业务Client/HTTP获取、列表和下载，不借父结果登记扩大权限。"""
import hashlib
import json

import pytest

from agent_py_agent.agent.artifacts.registry import ArtifactRegistration, register_artifact
from agent_py_agent.tests.test_mega_business_api_actions import native_request


def publish_child(services, task, runtime, parent):
    root = services.owner_home / 'runs' / 'registered-child'
    root.mkdir(parents=True)
    path = root / 'order.json'
    path.write_text(json.dumps({'grand_total_cents': 3000, 'row_count': 3}))
    runtime.record_run_creation(owner_id=services.owner_id, run_id='registered-child',
        thread_id=task.target_thread_id, host_parent_execution=runtime.parent_execution_ref(
            owner_id=services.owner_id, run_id='observed-' + task.task_id))
    services.host.conversation_store.tasks.bind({'thread_id': task.target_thread_id, 'task_id': 'registered-child',
        'task_path': str(root), 'goal': '原子产物'})
    record = register_artifact(ArtifactRegistration(root, path, run_id='registered-child', task_id=task.task_id,
        agent_id=services.owner_id, source='tool_result', created_by_tool='write_file', status='ready'))
    return root, path, record




def test_legacy_locator_progress_is_bounded_no_eof_rescan_and_new_highwater(tmp_path, monkeypatch):
    from agent_py_agent.agent.artifacts import registry_locator
    from agent_py_agent.agent.conversation import ConversationStore
    from agent_py_agent.agent.subagents.models import SubAgentTask, TaskStatus
    from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex

    owner = (tmp_path / 'app/owners/local/main').resolve()
    store = ConversationStore(owner / 'workspace/conversations')
    workspace = store.storage.root.parent / 'subagents'
    index = SubagentRunIndex(workspace)
    records = []
    for number in range(7):
        run_id = f'legacy-{number}'
        root = owner / 'runs' / run_id
        root.mkdir(parents=True)
        path = root / 'result.txt'
        path.write_text(str(number))
        task = SubAgentTask(id=run_id, goal='legacy', thought='', plan=[], owner='local/main',
            status=TaskStatus.DONE, agent_run_workspace_dir=str(root))
        index.upsert(task)
        directory = workspace / run_id
        directory.mkdir()
        (directory / 'task.json').write_text(json.dumps({'id': run_id, 'owner': 'local/main', 'agent_run_workspace_dir': str(root)}))
        if number == 0:
            (directory / 'task.json').write_text('{broken')
        record = register_artifact(ArtifactRegistration(root, path, run_id=run_id, task_id='parent',
            agent_id='local/main', metadata={'display_name': '原\u0085产\u2028物\u2029登记'}))
        records.append(record)
    # 模拟升级前登记：清除派生定位，不碰原registry或内容。
    with registry_locator.connection(owner) as db:
        db.execute('DELETE FROM refs')
    reads = []
    original_read = registry_locator.read_object
    monkeypatch.setattr(registry_locator, 'read_object', lambda home, path: (reads.append(path), original_read(home, path))[1])
    registry_locator.discover(owner, store, 'local/main')
    assert len(reads) == 4 and registry_locator.lookup(owner, records[-1].artifact_id) is None
    registry_locator.discover(owner, store, 'local/main')
    assert len(reads) == 7 and registry_locator.lookup(owner, records[-1].artifact_id) is not None
    registry_locator.discover(owner, store, 'local/main')
    assert len(reads) == 7  # EOF持久高水位，不在每次GET从头扫。
    new = SubAgentTask(id='new-after-eof', goal='new', thought='', plan=[], owner='local/main', status=TaskStatus.DONE)
    index.upsert(new)
    registry_locator.discover(owner, store, 'local/main')
    assert len(reads) == 8 and str(reads[-1]).endswith('new-after-eof/task.json')
