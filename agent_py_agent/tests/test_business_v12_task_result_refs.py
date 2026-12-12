# 模块用途: G7（MSG-017）回归：会话任务终态的结果路径与交付项身份一次写定，迟到重放不改写，结果回报正文与之一致；
#   内部 SessionTask 路径与结果回报正文不变。另核对结果引用投影函数对元数据损坏、冲突登记 ID 与缺失版本摘要的诚实
#   计数，以及运行时交付项提取。公开 tasks.get/TaskView 投影随业务空间 API 一并移除。只用 tmp 隔离 home。
from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.runtime import delivery_result_artifacts
from agent_py_agent.agent.conversation.session_task_report import (
    TaskTurnOutcome,
    close_out_turn,
    public_result_refs,
)
from agent_py_agent.tests.test_business_v12_background_scheduling import (  # noqa: F401 - pytest fixture
    native,
    ordinary_session_task,
)

ART_A, ART_B = 'art_' + 'a' * 20, 'art_' + 'b' * 20
PATHS = {'short': '/srv/a/r.md'}


def _item(path, artifact_id=ART_A):
    return {'path': path, 'artifact_id': artifact_id, 'sha256': 'c' * 64, 'size_bytes': 12}


def _finish(host, refs, artifacts=()):
    task_id = ordinary_session_task(host).task_id
    turn = 'g7-turn-' + task_id
    host.conversation_store.session_tasks.bind_turn(task_id, turn_id=turn)
    selected = host.conversation_store.session_tasks.require(task_id)
    host.conversation_store.tasks.bind({'thread_id': selected.target_thread_id, 'task_id': task_id, 'goal': '投影用例'})
    host.conversation_store.tasks.update_status({'task_id': task_id, 'status': 'completed'})
    closed = close_out_turn(host, turn, TaskTurnOutcome(ok=True, summary='done', result_refs=tuple(refs),
                                                        result_artifacts=tuple(artifacts)))
    assert closed is not None and closed.status == 'done'
    return task_id


# LLM: 验证损坏的result_artifacts结构显式标记unreadable，且运行时提取仅保留合法登记项。
# 函数用途: 校验损坏元数据覆盖投影与delivery_result_artifacts提取过滤。
def test_unreadable_metadata_and_runtime_extraction_are_explicit():
    task = SimpleNamespace(result_refs=('/srv/a/one.md',), metadata={'result_artifacts': 'corrupt'})
    assert public_result_refs(task) == ([], {'state': 'unreadable', 'unresolved_count': 1, 'omitted_count': 0})
    assert public_result_refs(SimpleNamespace(result_refs=(), metadata={})) == ([], None)
    execution = SimpleNamespace(delivery_artifacts=[
        {'path': '/srv/a/one.md', 'artifact_id': ART_A, 'sha256': 'c' * 64, 'size_bytes': 12, 'ok': True},
        {'path': '/srv/a/raw.md', 'artifact_id': '', 'ok': True}, {'artifact_id': ART_B}, 'garbage'])
    assert delivery_result_artifacts(execution) == (
        {'path': '/srv/a/one.md', 'artifact_id': ART_A, 'sha256': 'c' * 64, 'size_bytes': 12},)
    assert delivery_result_artifacts(SimpleNamespace()) == ()


# LLM: 验证同一路径存在多个不同登记ID时与元数据顺序无关，一律计入unresolved_count并标记partial。
# 函数用途: 校验冲突登记ID在任意顺序下都不会被挑选冒充complete。
@pytest.mark.parametrize('order', ['a_first', 'b_first'])
def test_conflicting_ids_for_one_path_stay_unresolved_in_either_order(order):
    # G7-R1：同一路径两个不同登记ID不按元数据顺序挑选；完全相同的重复项仍去重。
    one, two, art_c = '/srv/a/one.md', '/srv/a/two.md', 'art_' + 'c' * 20
    conflict = [_item(one, ART_A), _item(one, ART_B)]
    items = (conflict if order == 'a_first' else conflict[::-1]) + [_item(two, art_c), _item(two, art_c)]
    task = SimpleNamespace(result_refs=(one, two), metadata={'result_artifacts': items})
    refs, coverage = public_result_refs(task)
    assert refs == [art_c]
    assert {key: coverage[key] for key in ('state', 'unresolved_count', 'omitted_count')} == {
        'state': 'partial', 'unresolved_count': 1, 'omitted_count': 0}
    assert coverage['diagnostics'][0]['error_code'] == 'RESULT_ARTIFACT_SOURCE_UNPROVEN'
    only = SimpleNamespace(result_refs=(one,), metadata={'result_artifacts': items})
    assert public_result_refs(only) == ([], {'state': 'partial', 'unresolved_count': 1, 'omitted_count': 0})


# LLM: 验证缺少sha256版本摘要或同一(path, artifact_id)存在不一致sha256时覆盖状态降为partial，绝不冒充complete。
# 函数用途: 校验未知或冲突版本摘要钉时public_result_refs不会声称complete。
def test_unknown_or_conflicting_pin_marks_coverage_partial():
    path = '/srv/a/unknown-pin.md'
    missing_pin = SimpleNamespace(result_refs=(path,), metadata={'result_artifacts': [
        {'path': path, 'artifact_id': ART_A, 'sha256': '', 'size_bytes': 12}]})
    assert public_result_refs(missing_pin) == ([ART_A], {'state': 'partial', 'unresolved_count': 0, 'omitted_count': 0})
    conflicting_pin = SimpleNamespace(result_refs=(path,), metadata={'result_artifacts': [
        {'path': path, 'artifact_id': ART_A, 'sha256': 'a' * 64, 'size_bytes': 12},
        {'path': path, 'artifact_id': ART_A, 'sha256': 'b' * 64, 'size_bytes': 12}]})
    assert public_result_refs(conflicting_pin) == ([ART_A], {'state': 'partial', 'unresolved_count': 0, 'omitted_count': 0})


def test_terminal_result_identity_is_write_once_and_report_stays_consistent(native):  # noqa: F811
    # G7-R2：新的非终态→终态写定映射与结果路径；同状态重放换成另一映射/路径被忽略（不报错），相同映射幂等，
    #   已发布的结果回报保持一致。
    from agent_py_agent.agent.conversation.session_tasks import SessionTaskUpdate

    _, host = native
    first_path, other_path = PATHS['short'], '/srv/b/other.md'
    task_id = _finish(host, [first_path], [_item(first_path)])
    store = host.conversation_store.session_tasks
    replay = store.advance(task_id, SessionTaskUpdate(status='done', result_refs=(other_path,),
                                                      result_artifacts=(_item(other_path, ART_B),)))
    stored = store.require(task_id)
    assert replay.metadata['result_artifacts'] == stored.metadata['result_artifacts'] == [_item(first_path)]
    assert replay.result_refs == stored.result_refs == (first_path,)
    same = store.advance(task_id, SessionTaskUpdate(status='done', result_refs=(first_path,),
                                                    result_artifacts=(_item(first_path),)))
    assert same.metadata['result_artifacts'] == [_item(first_path)] and same.result_refs == (first_path,)
    reports = [entry for entry in host.conversation_store.guidance.pending('thread', stored.sender_thread_id, limit=0)
               if entry.metadata.get('session_task_id') == task_id]
    assert len(reports) == 1 and first_path in reports[0].message and other_path not in reports[0].message


def test_legacy_terminal_record_accepts_exactly_one_mapping_backfill(native):  # noqa: F811
    from agent_py_agent.agent.conversation.session_tasks import SessionTaskUpdate

    _, host = native
    path = PATHS['short']
    legacy = _finish(host, [path])
    store = host.conversation_store.session_tasks
    assert 'result_artifacts' not in store.require(legacy).metadata
    filled = store.advance(legacy, SessionTaskUpdate(status='done', result_artifacts=(_item(path),)))
    assert filled.metadata['result_artifacts'] == [_item(path)]
    store.advance(legacy, SessionTaskUpdate(status='done', result_artifacts=(_item(path, ART_B),)))
    assert store.require(legacy).metadata['result_artifacts'] == [_item(path)]


# LLM: 验证空结果终态（result_refs == ()）在同状态迟到重放时严格冻结为空，原结果回报保持一致。
# 函数用途: 校验G7-R2无交付终态任务拒绝迟到结果路径追加。
def test_empty_terminal_result_refs_stay_empty_on_replay_and_report_is_unchanged(native):  # noqa: F811
    # G7-R2（MSG-031）：合法的无交付终态（result_refs为空元组）同样一次写定；同状态重放带来的迟到路径/映射不得改变
    #   内部路径，也不得与已发布的那条无产物结果回报不一致。
    from agent_py_agent.agent.conversation.session_tasks import SessionTaskUpdate

    _, host = native
    task_id = _finish(host, [])
    store = host.conversation_store.session_tasks
    before = store.require(task_id)

    # LLM: 读取来源会话待处理结果回报正文列表。
    # 函数用途: 获取当前任务已发布的guidance结果回报消息。
    def reports():
        return [entry.message for entry in host.conversation_store.guidance.pending(
            'thread', before.sender_thread_id, limit=0) if entry.metadata.get('session_task_id') == task_id]

    published = reports()
    assert before.status == 'done' and before.result_refs == () and len(published) == 1
    late = '/srv/g7/late-result.md'
    replay = store.advance(task_id, SessionTaskUpdate(status='done', result_refs=(late,),
                                                      result_artifacts=(_item(late),)))
    assert replay.result_refs == store.require(task_id).result_refs == ()
    assert reports() == published
