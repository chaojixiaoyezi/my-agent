"""单进程 owner 维护保留显式索引范围、错误身份和诊断。"""
import json
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due
from agent_py_agent.tests.test_owner_maintenance import _home_with_old_cache


def test_owner_maintenance_can_skip_shared_indexes_without_changing_retention(tmp_path, monkeypatch):
    from agent_py_agent.agent.user_space import owner_maintenance

    home, stale = _home_with_old_cache(tmp_path)

    def forbidden(*_args, **_kwargs):
        raise AssertionError('explicit private maintenance must not compact shared indexes')

    monkeypatch.setattr(owner_maintenance, '_advance_cli_global_index_compaction', forbidden)
    result = run_owner_retention_if_due(home, now=200_000, include_global_indexes=False)
    assert result.ran is True and result.status == 'success'
    assert result.apply_outcome == 'applied' and not stale.exists()
    marker = json.loads((home.owner_data_dir / 'maintenance.json').read_text())
    assert marker['schema_version'] == 'owner-maintenance.v1'
    assert marker['indexes_compacted'] == marker['indexes_compact_failed'] == []
    assert 'memory_archive_permissions' in marker and 'run_closeout_backfill' in marker
    assert 'text_vector_cache_reclaimed' in marker and 'text_vector_cache_reclaim_error' in marker


# LLM: 纯catch合同使用实际异常类；bounded从真实原Thread尾部取得并真实join，不编造physical call_id或claim。
# 函数用途: 为来源未知与普通同码对照提供单个原异常对象。
@contextmanager
def _failure(kind, monkeypatch):
    from agent_py_agent.agent.common.owner_write_errors import ToolWriteContextUnavailable
    from agent_py_agent.tests.test_bounded_call_error_origin import held_call

    if kind == 'bounded':
        with held_call(monkeypatch) as (error, _):
            yield error
        return
    if kind == 'tool':
        error = ToolWriteContextUnavailable('original tool claim missing')
    else:
        error = RuntimeError('ordinary maintenance fault')
        error.error_code = 'ACTIVE_TURN_OUTCOME_UNCERTAIN'
    yield error


# LLM: 只替换实际业务被调用叶子的故障，真实维护wrapper/catch不替换；不是权限门替身。
# 函数用途: 对各辅助业务入口注入一个原异常对象以核错误分类。
def _aux_fault(home, stage, error, monkeypatch):
    from agent_py_agent.agent.user_space import owner_maintenance

    def refuse(*_args, **_kwargs):
        raise error

    if stage == 'cache':
        from agent_py_agent.agent.memory_store import jsonl
        home.owner_memory_long_term_jsonl.write_text('')
        monkeypatch.setattr(jsonl, 'JsonlMemory', refuse)
        return lambda: owner_maintenance._reclaim_text_vector_cache_orphans(home)
    if stage == 'archive':
        from agent_py_agent.agent.memory_archive import storage
        monkeypatch.setattr(storage, 'tighten_memory_archive_permissions', refuse)
        return lambda: owner_maintenance._tighten_archive_permissions(home)
    if stage == 'global':
        from agent_py_agent.agent.user_space import home_index_compact
        monkeypatch.setattr(home_index_compact, 'run_global_index_compaction_slice', refuse)
        return lambda: owner_maintenance._advance_cli_global_index_compaction(home, now=200_000, config=None)
    from agent_py_agent.agent.runtime_db import run_closeout_backfill
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
    from agent_py_agent.agent.runtime_db.schema import runtime_db_path
    RuntimeRepository(runtime_db_path(home.owner_home_dir))
    monkeypatch.setattr(run_closeout_backfill, 'apply_run_closeout_backfill', refuse)
    return lambda: owner_maintenance._backfill_hung_runs(home, now=200_000)


@pytest.mark.parametrize('stage', ['cache', 'archive', 'backfill', 'global'])
@pytest.mark.parametrize('kind', ['tool', 'bounded'])
def test_unknown_is_not_downgraded_by_maintenance_auxiliary(tmp_path, monkeypatch, stage, kind):
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    home = ensure_my_agent_home(tmp_path)
    with _failure(kind, monkeypatch) as error:
        operation = _aux_fault(home, stage, error, monkeypatch)
        with pytest.raises(type(error)) as raised:
            operation()
        assert raised.value is error


@pytest.mark.parametrize('stage', ['cache', 'archive', 'backfill', 'global'])
def test_ordinary_same_code_preserves_auxiliary_diagnostics(tmp_path, monkeypatch, stage):
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    home = ensure_my_agent_home(tmp_path)
    with _failure('ordinary', monkeypatch) as error:
        result = _aux_fault(home, stage, error, monkeypatch)()
    if stage == 'cache':
        assert result[0] == 0 and 'RuntimeError' in result[1]
    elif stage == 'archive':
        assert 'RuntimeError' in result['error']
    elif stage == 'global':
        assert result is None
    else:
        assert result == {'executed': False, 'reason': 'error', 'error_type': 'RuntimeError'}


@pytest.mark.parametrize('kind', ['tool', 'bounded'])
def test_original_jsonl_cache_callback_keeps_actual_error(tmp_path, monkeypatch, kind):
    from agent_py_agent.agent.memory_store.jsonl import JsonlMemory

    path = tmp_path / 'memory.jsonl'
    path.write_text('')
    memory = JsonlMemory(path)
    with _failure(kind, monkeypatch) as error:
        def refuse(_operation):
            raise error

        with pytest.raises(type(error)) as raised:
            memory.reclaim_text_cache_orphans(commit_transition=refuse)
        assert raised.value is error and path.read_text() == ''
