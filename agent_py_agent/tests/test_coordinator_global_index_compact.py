"""全局索引预览和单进程压缩的隔离。"""
import json

from agent_py_agent.agent.user_space import home_index_compact as compact
from agent_py_agent.agent.user_space.home_layout import home_paths


def write_index(home):
    path = home.global_index_active_tasks_jsonl
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps({'owner_id': 'original-owner', 'task_id': 'same-task', 'status': s})+'\n'
                            for s in ('RUNNING', 'DONE')))
    return path


# LLM: 只读本次临时目录名与字节，发现原guard前发生的锁、tmp、sidecar写；不输出正文。
# 函数用途: 保存共享索引目录的完整物理快照。
def physical(root):
    return {str(p.relative_to(root)): None if p.is_dir() else p.read_bytes() for p in root.rglob('*')}


def test_original_rebuild_preview_stays_readonly(tmp_path):
    from agent_py_agent.agent.user_space.home_index_rebuild import rebuild_home_indexes

    home = home_paths(tmp_path/'home')
    write_index(home)
    before = physical(home.root)
    assert rebuild_home_indexes(home, apply=False).applied is False
    assert physical(home.root) == before


def test_ordinary_same_code_error_keeps_original_per_file_io_isolation(tmp_path, monkeypatch):
    home = home_paths(tmp_path/'home')
    path = write_index(home)
    monkeypatch.setattr(compact, 'COMPACT_MIN_BYTES', 1)
    error = RuntimeError('ordinary failure')
    error.error_code = 'ACTIVE_TURN_OUTCOME_UNCERTAIN'
    def ordinary(*_args, **_kwargs):
        raise error
    monkeypatch.setattr(compact, 'compact_index_file', ordinary)
    before = physical(home.root)
    results = compact.compact_global_indexes_if_due(home)
    row = next(item for item in results if item.path == path)
    assert not row.compacted and row.reason == 'io_error'
    assert physical(home.root) == before
