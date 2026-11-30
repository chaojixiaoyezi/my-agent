# 模块用途: G7（MSG-017）回归：公开 tasks.get/TaskView/AssignmentView 的 result_refs 只给交付项自带的 owner 内产物登记 ID，
#   不给绝对路径、不截断、不补造；内部 SessionTask 路径与结果回报正文不变。覆盖短路径、长 ASCII、多字节（字符数与 UTF-8
#   字节数分别核对）、旧任务无交付身份、元数据损坏、重复与非法 ID。修复前长/多字节路径使 tasks.get 返回 503
#   DOMAIN_RESULT_INVALID、短路径泄露 owner 目录（见 evidence/g7-repro-before.txt）。只用 tmp 隔离 home。
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.business_observability import public_result_refs
from agent_py_agent.agent.conversation.runtime import delivery_result_artifacts
from agent_py_agent.agent.conversation.session_task_report import TaskTurnOutcome, close_out_turn
from agent_py_agent.tests.test_business_v12_background_scheduling import (  # noqa: F401 - pytest fixture
    assigned_task,
    native,
    ok,
    refresh_projections,
)

ART_A, ART_B = 'art_' + 'a' * 20, 'art_' + 'b' * 20
PATHS = {'short': '/srv/a/r.md', 'long_ascii': '/srv/' + 'x' * 140 + '.md', 'multibyte': '/srv/' + '报告' * 22 + '.md'}


def _item(path, artifact_id=ART_A):
    return {'path': path, 'artifact_id': artifact_id, 'sha256': 'c' * 64, 'size_bytes': 12}


def _finish(native, name, refs, artifacts=(), *, registry_root=None):  # noqa: F811
    _, host = native
    _, task_id = assigned_task(native, name=name)
    turn = 'g7-turn-' + task_id
    host.conversation_store.session_tasks.bind_turn(task_id, turn_id=turn)
    selected = host.conversation_store.session_tasks.require(task_id)
    link = {'thread_id': selected.target_thread_id, 'task_id': task_id, 'goal': '投影用例'}
    if registry_root is not None:
        link['task_path'] = str(registry_root)
    host.conversation_store.tasks.bind(link)
    host.conversation_store.tasks.update_status({'task_id': task_id, 'status': 'completed'})
    if registry_root is not None:
        from agent_py_agent.agent.artifacts.registry import (
            ArtifactRegistration,
            latest_artifact_records,
            register_artifact,
        )

        current = latest_artifact_records(registry_root)
        bound = []
        for item in artifacts:
            row = dict(item)
            record = current.get(row.get('artifact_id'))
            if record is not None and record.path == row.get('path'):
                # task受理后才有真实ID；夹具沿原登记口绑定本次真实归属，不用占位run/task签complete。
                register_artifact(ArtifactRegistration(workspace_root=registry_root, path=record.path,
                    artifact_id=record.artifact_id, task_id=task_id, run_id=task_id, status=record.status,
                    kind=record.kind, mime_type=record.mime_type, metadata=record.metadata))
                for field in ('task_id', 'run_id'):
                    if field in row:
                        row[field] = task_id
            bound.append(row)
        artifacts = tuple(bound)
    closed = close_out_turn(host, turn, TaskTurnOutcome(ok=True, summary='done', result_refs=tuple(refs),
                                                        result_artifacts=tuple(artifacts)))
    assert closed is not None and closed.status == 'done'
    refresh_projections(host)
    return task_id


# LLM: 验证短路径、超长ASCII与多字节UTF-8路径均只投影为稳定登记ID并含omitted_count=0，不泄露宿主绝对路径。
# 函数用途: 校验公开tasks.get/tasks.list的结果引用投影与内部路径保留合同。
@pytest.mark.parametrize('kind', list(PATHS))
def test_public_result_refs_are_registry_ids_and_internal_paths_stay(native, kind):  # noqa: F811
    from agent_py_agent.agent.artifacts.registry import ArtifactRegistration, register_artifact

    _, host = native
    name = Path(PATHS[kind]).name
    chars, size = len(name), len(name.encode('utf-8'))
    # pytest 临时目录长度因平台而异；文件名自身跨过相应阈值，完整内部路径也逐字检查。
    assert {'short': chars <= 128 and size <= 128, 'long_ascii': chars > 128,
            'multibyte': chars <= 128 < size}[kind]
    root = host.home_paths.owner_home_dir / 'runs' / 'g7' / kind
    target = root / name
    root.mkdir(parents=True)
    target.write_bytes(b'hello result')
    record = register_artifact(ArtifactRegistration(workspace_root=root, path=target, artifact_id=ART_A))
    path = record.path
    expected = {'artifact_id': ART_A, 'path': path, 'sha256': record.sha256, 'size_bytes': 12}
    task_id = _finish(native, 'g7-' + kind.replace('_', '-'), [path], [expected], registry_root=root)
    detail = ok(native, 'tasks.get', {'task_id': task_id})
    assert detail['result_refs'] == detail['task']['result_refs'] == detail['assignments'][0]['result_refs'] == [ART_A]
    assert detail['result_ref_coverage'] == detail['task']['result_ref_coverage'] == {
        'state': 'complete', 'unresolved_count': 0, 'omitted_count': 0}
    assert path not in json.dumps(detail, ensure_ascii=False)
    listed = [row for row in ok(native, 'tasks.list', {})['items'] if row['task_id'] == task_id]
    assert [row['result_refs'] for row in listed] == [[ART_A]]
    stored = host.conversation_store.session_tasks.require(task_id)
    assert stored.result_refs == (path,) and stored.metadata['result_artifacts'] == [expected]
    reports = [entry for entry in host.conversation_store.guidance.pending('thread', stored.sender_thread_id, limit=0)
               if entry.metadata.get('session_task_id') == task_id]
    assert len(reports) == 1 and path in reports[0].message


# LLM: 验证旧任务无映射、重复与非法ID均如实统计unresolved_count与omitted_count，绝不回退暴露绝对路径。
# 函数用途: 校验遗留未映射、重复项去重、非法ID过滤及空结果的覆盖状态。
def test_legacy_duplicate_and_invalid_results_are_counted_never_exposed_as_paths(native):  # noqa: F811
    one, two, three = '/srv/a/one.md', '/srv/a/two.md', '/srv/a/three.md'
    legacy = _finish(native, 'g7-legacy', [one, two])
    detail = ok(native, 'tasks.get', {'task_id': legacy})
    assert detail['result_refs'] == [] and detail['task']['result_refs'] == []
    assert detail['result_ref_coverage'] == {'state': 'legacy_unresolved', 'unresolved_count': 2, 'omitted_count': 0}
    mixed = _finish(native, 'g7-mixed', [one, two, one, three],
                    [_item(one), _item(two), _item(three, 'x' * 129), 'garbage', {'path': 5, 'artifact_id': ART_B}])
    detail = ok(native, 'tasks.get', {'task_id': mixed})
    assert detail['result_refs'] == [ART_A]
    assert detail['result_ref_coverage'] == {'state': 'partial', 'unresolved_count': 1, 'omitted_count': 0}
    text = json.dumps(detail, ensure_ascii=False)
    assert all(path not in text for path in (one, two, three))
    empty = _finish(native, 'g7-empty', [])
    detail = ok(native, 'tasks.get', {'task_id': empty})
    assert detail['result_refs'] == [] and 'result_ref_coverage' not in detail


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


def test_terminal_result_identity_is_write_once_and_report_stays_consistent(native):  # noqa: F811
    # G7-R2：新的非终态→终态写定映射与结果路径；同状态重放换成另一映射/路径被忽略（不报错），相同映射幂等，
    #   已发布的结果回报与公开ID保持一致。
    from agent_py_agent.agent.conversation.session_tasks import SessionTaskUpdate

    _, host = native
    first_path, other_path = PATHS['short'], '/srv/b/other.md'
    task_id = _finish(native, 'g7-write-once', [first_path], [_item(first_path)])
    store = host.conversation_store.session_tasks
    replay = store.advance(task_id, SessionTaskUpdate(status='done', result_refs=(other_path,),
                                                      result_artifacts=(_item(other_path, ART_B),)))
    stored = store.require(task_id)
    assert replay.metadata['result_artifacts'] == stored.metadata['result_artifacts'] == [_item(first_path)]
    assert replay.result_refs == stored.result_refs == (first_path,)
    same = store.advance(task_id, SessionTaskUpdate(status='done', result_refs=(first_path,),
                                                    result_artifacts=(_item(first_path),)))
    assert same.metadata['result_artifacts'] == [_item(first_path)] and same.result_refs == (first_path,)
    assert ok(native, 'tasks.get', {'task_id': task_id})['result_refs'] == [ART_A]
    reports = [entry for entry in host.conversation_store.guidance.pending('thread', stored.sender_thread_id, limit=0)
               if entry.metadata.get('session_task_id') == task_id]
    assert len(reports) == 1 and first_path in reports[0].message and other_path not in reports[0].message


def test_legacy_terminal_record_accepts_exactly_one_mapping_backfill(native):  # noqa: F811
    from agent_py_agent.agent.conversation.session_tasks import SessionTaskUpdate

    _, host = native
    path = PATHS['short']
    legacy = _finish(native, 'g7-legacy-backfill', [path])
    store = host.conversation_store.session_tasks
    assert 'result_artifacts' not in store.require(legacy).metadata
    filled = store.advance(legacy, SessionTaskUpdate(status='done', result_artifacts=(_item(path),)))
    assert filled.metadata['result_artifacts'] == [_item(path)]
    store.advance(legacy, SessionTaskUpdate(status='done', result_artifacts=(_item(path, ART_B),)))
    assert store.require(legacy).metadata['result_artifacts'] == [_item(path)]
    assert ok(native, 'tasks.get', {'task_id': legacy})['result_refs'] == [ART_A]



# LLM: 验证空结果终态（result_refs == ()）在同状态迟到重放时严格冻结为空，公开tasks.get/list与原结果回报保持一致。
# 函数用途: 校验G7-R2无交付终态任务拒绝迟到结果路径追加。
def test_empty_terminal_result_refs_stay_empty_on_replay_and_projection_matches_report(native):  # noqa: F811
    # G7-R2（MSG-031）：合法的无交付终态（result_refs为空元组）同样一次写定；同状态重放带来的迟到路径/映射不得改变
    #   内部路径、tasks.get/tasks.list公开ID与覆盖，也不得与已发布的那条无产物结果回报不一致。
    from agent_py_agent.agent.conversation.session_tasks import SessionTaskUpdate

    _, host = native
    task_id = _finish(native, 'g7-empty-terminal', [])
    store = host.conversation_store.session_tasks
    before = store.require(task_id)

    # LLM: 读取来源会话待处理结果回报正文列表。
    # 函数用途: 获取当前任务已发布的guidance结果回报消息。
    def reports():
        return [entry.message for entry in host.conversation_store.guidance.pending(
            'thread', before.sender_thread_id, limit=0) if entry.metadata.get('session_task_id') == task_id]

    # LLM: 查询tasks.get与tasks.list中的公开result_refs及result_ref_coverage。
    # 函数用途: 提取当前任务在公开详情与列表接口上的结果引用投影。
    def public():
        detail = ok(native, 'tasks.get', {'task_id': task_id})
        listed = [row['result_refs'] for row in ok(native, 'tasks.list', {})['items'] if row['task_id'] == task_id]
        return detail['result_refs'], detail.get('result_ref_coverage'), listed

    published, projected = reports(), public()
    assert before.status == 'done' and before.result_refs == () and len(published) == 1
    assert projected[0] == [] and projected[2] == [[]]
    late = '/srv/g7/late-result.md'
    replay = store.advance(task_id, SessionTaskUpdate(status='done', result_refs=(late,),
                                                      result_artifacts=(_item(late),)))
    assert replay.result_refs == store.require(task_id).result_refs == ()
    assert public() == projected and reports() == published


# LLM: 按确定性前缀批量生成合成交付路径与对应稳定产物登记ID。
# 函数用途: 构造超过100条的批量交付路径与登记ID测试样本。
def _many(prefix, count):
    return [f'/srv/{prefix}/r{index:03d}.md' for index in range(count)], [f'art_{prefix}{index:016d}' for index in range(count)]


# LLM: 验证超过100个已解析交付项时公开投影有界返回前100个唯一ID、omitted_count如实记录剩余数量且state为partial，内部账本不截断。
# 函数用途: 校验FLAG-7 B对100+已解析产物的有界投影与完整内部证据保留。
def test_more_than_one_hundred_resolved_ids_are_bounded_with_explicit_omitted_count(native):  # noqa: F811
    # FLAG-7 B（MSG-029）：105个已解析交付项——公开最多100个唯一ID（交付路径顺序，重复读取同序），omitted_count=5，
    #   partial；内部路径与映射完整保留、不截断。修复前公开数组超schema上限（maxItems 100）→ 503 DOMAIN_RESULT_INVALID。
    _, host = native
    paths, ids = _many('okay', 105)
    task_id = _finish(native, 'g7-many-resolved', paths, [_item(path, art) for path, art in zip(paths, ids)])
    coverage = {'state': 'partial', 'unresolved_count': 0, 'omitted_count': 5}
    for _ in range(2):
        detail = ok(native, 'tasks.get', {'task_id': task_id})
        assert detail['result_refs'] == detail['task']['result_refs'] == detail['assignments'][0]['result_refs'] == ids[:100]
        assert detail['result_ref_coverage'] == detail['task']['result_ref_coverage'] == coverage
        listed = [row for row in ok(native, 'tasks.list', {})['items'] if row['task_id'] == task_id]
        assert [(row['result_refs'], row['result_ref_coverage']) for row in listed] == [(ids[:100], coverage)]
    assert all(path not in json.dumps(detail, ensure_ascii=False) for path in paths)
    stored = host.conversation_store.session_tasks.require(task_id)
    assert stored.result_refs == tuple(paths)
    assert stored.metadata['result_artifacts'] == [_item(path, art) for path, art in zip(paths, ids)]


# LLM: 验证超过100个未解析路径及混合>100场景下unresolved_count与omitted_count均无人为100上限且公开schema校验通过。
# 函数用途: 校验FLAG-7 B对超过100条未解析路径与混合场景的诚实计数。
def test_more_than_one_hundred_unresolved_paths_keep_schema_valid_honest_counts(native):  # noqa: F811
    # FLAG-7 B：>100个无法解析的交付路径（旧记录无映射；或与>100个已解析混合）——计数无人为上限、公开响应合法；
    #   修复前 unresolved_count>100 超schema上限 → 503 DOMAIN_RESULT_INVALID。
    _, host = native
    legacy_paths, _ = _many('lgcy', 105)
    legacy = _finish(native, 'g7-many-legacy', legacy_paths)
    detail = ok(native, 'tasks.get', {'task_id': legacy})
    expected = {'state': 'legacy_unresolved', 'unresolved_count': 105, 'omitted_count': 0}
    assert detail['result_refs'] == [] and detail['result_ref_coverage'] == expected
    listed = [row for row in ok(native, 'tasks.list', {})['items'] if row['task_id'] == legacy]
    assert [(row['result_refs'], row['result_ref_coverage']) for row in listed] == [([], expected)]
    resolved, ids = _many('mixd', 103)
    unknown, _ = _many('none', 102)
    mixed = _finish(native, 'g7-many-mixed', resolved + unknown, [_item(path, art) for path, art in zip(resolved, ids)])
    detail = ok(native, 'tasks.get', {'task_id': mixed})
    assert detail['result_refs'] == ids[:100]
    assert detail['result_ref_coverage'] == {'state': 'partial', 'unresolved_count': 102, 'omitted_count': 3}
    stored = host.conversation_store.session_tasks.require(mixed)
    assert stored.result_refs == tuple(resolved + unknown) and len(stored.metadata['result_artifacts']) == 103
    assert host.conversation_store.session_tasks.require(legacy).result_refs == tuple(legacy_paths)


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


# LLM: 验证真实本地产物登记簿往返投影稳定ID，且同路径重登记导致sha256漂移后覆盖状态如实变为partial而不声称complete。
# 函数用途: 校验真实登记簿往返、稳定ID投影及sha256版本漂移后的partial覆盖检测。
def test_real_registry_id_round_trips_to_public_ref_and_ids_are_not_version_pins(native):  # noqa: F811
    # MSG-024 / MSG-029 证据：真实本地登记簿→原交付投影→运行时提取→终态→公开ID→按ID回读；登记ID按(run,task,agent,path)稳定，
    #   同路径重登记不换ID但sha256变，故公开ID不是版本钉；可读登记簿发生sha256漂移后coverage降为partial，不冒充complete。
    from agent_py_agent.agent.agent_core._finalization_service import (
        _delivery_artifact_from_registry_ref,
    )
    from agent_py_agent.agent.artifacts.registry import (
        ArtifactRegistration,
        register_artifact,
        resolve_artifact_record,
    )

    _, host = native
    workspace = host.home_paths.owner_home_dir / 'runs' / 'g7' / 'delivery-ws'
    target = workspace / 'out' / '季度报告.md'
    target.parent.mkdir(parents=True)
    target.write_text('v1', encoding='utf-8')
    registration = ArtifactRegistration(workspace_root=workspace, path=target, run_id='run-g7', task_id='g7-real',
                                         agent_id='worker')
    record = register_artifact(registration)
    item = _delivery_artifact_from_registry_ref(record.to_dict(), (workspace.resolve(),), frozenset())
    artifacts = delivery_result_artifacts(SimpleNamespace(delivery_artifacts=[item]))
    task_id = _finish(native, 'g7-real-registry', [item['path']], artifacts, registry_root=workspace)
    detail = ok(native, 'tasks.get', {'task_id': task_id})
    assert detail['result_refs'] == [record.artifact_id] and record.artifact_id.startswith('art_')
    assert detail['result_ref_coverage'] == {'state': 'complete', 'unresolved_count': 0, 'omitted_count': 0}
    readback = resolve_artifact_record(workspace, record.artifact_id)
    persisted = host.conversation_store.session_tasks.require(task_id).metadata['result_artifacts']
    assert (readback.path, readback.sha256) == (item['path'], item['sha256']) == (persisted[0]['path'],
                                                                                 persisted[0]['sha256'])
    target.write_text('v2 changed', encoding='utf-8')
    second = register_artifact(registration)
    assert second.artifact_id == record.artifact_id and second.sha256 != record.sha256
    assert resolve_artifact_record(workspace, record.artifact_id).sha256 == second.sha256
    drifted = ok(native, 'tasks.get', {'task_id': task_id})
    assert drifted['result_refs'] == [record.artifact_id]
    assert drifted['result_ref_coverage'] == {'state': 'partial', 'unresolved_count': 0, 'omitted_count': 0}
    assert host.conversation_store.session_tasks.require(task_id).metadata['result_artifacts'][0]['sha256'] == record.sha256


def test_external_delivery_checks_original_task_registry_not_nearest_owner_registry(native):  # noqa: F811
    from agent_py_agent.agent.artifacts.registry import ArtifactRegistration, register_artifact

    _, host = native
    owner = host.home_paths.owner_home_dir
    archive = owner / 'runs' / 'test-date' / 'registry-origin'
    archive.mkdir(parents=True)
    output = owner / 'tasks' / 'test-date' / 'delivery' / 'result.json'
    output.parent.mkdir(parents=True)
    output.write_text('{"total":4200}')
    unrelated = owner / 'unrelated.txt'
    unrelated.write_text('unrelated')
    register_artifact(ArtifactRegistration(workspace_root=owner, path=unrelated))
    record = register_artifact(ArtifactRegistration(workspace_root=archive, path=output,
                                                    task_id='registered-task', run_id='registered-run'))
    task_id = _finish(native, 'external-delivery', [str(output)], [record.to_dict()], registry_root=archive)
    detail = ok(native, 'tasks.get', {'task_id': task_id})
    assert detail['result_refs'] == [record.artifact_id]
    assert detail['result_ref_coverage']['state'] == 'complete'
    output.write_text('{"total":999}')
    register_artifact(ArtifactRegistration(workspace_root=archive, path=output,
                                           task_id='registered-task', run_id='registered-run'))
    assert ok(native, 'tasks.get', {'task_id': task_id})['result_ref_coverage']['state'] == 'partial'


def test_corrupt_task_link_cannot_borrow_matching_owner_registry(native, monkeypatch):  # noqa: F811
    from agent_py_agent.agent.artifacts.registry import ArtifactRegistration, register_artifact

    _, host = native
    owner = host.home_paths.owner_home_dir
    output = owner / 'matching.json'
    output.write_text('{"total":4200}')
    record = register_artifact(ArtifactRegistration(workspace_root=owner, path=output))
    # 保留 owner 根中相同的记录。破坏任务链接后不能借它给任务签发完整覆盖。
    workspace = owner / 'runs' / 'g7' / 'broken'
    workspace.mkdir(parents=True)
    register_artifact(ArtifactRegistration(workspace_root=workspace, path=output, artifact_id=record.artifact_id))
    tid = _finish(native, 'broken-registry-link', [str(output)], [record.to_dict()], registry_root=workspace)
    assert ok(native, 'tasks.get', {'task_id': tid})['result_ref_coverage']['state'] == 'complete'
    monkeypatch.setattr(host.conversation_store.tasks, 'link_report', lambda *_: (None, {'code': 'CORRUPT'}))
    result = ok(native, 'tasks.get', {'task_id': tid})
    assert result['result_refs'] == [record.artifact_id]
    assert result['result_ref_coverage']['state'] == 'partial'


def test_large_registry_read_is_bounded_once_and_keeps_frozen_refs(native, monkeypatch):  # noqa: F811
    from agent_py_agent.agent.artifacts import registry
    from agent_py_agent.agent.conversation import business_observability as observation

    _, host = native
    workspace = host.home_paths.owner_home_dir / 'runs' / 'bounded-refs'
    workspace.mkdir(parents=True)
    items = []
    for name in ('alpha', 'beta'):
        target = workspace / name
        target.write_text(name)
        items.append(registry.register_artifact(registry.ArtifactRegistration(
            workspace_root=workspace, path=target)).to_dict())
    task_id = _finish(native, 'bounded-results', [row['path'] for row in items], items, registry_root=workspace)
    with registry.registry_path(workspace).open('ab') as ledger:
        ledger.write(b' ' * observation._RESULT_REGISTRY_MAX_BYTES)
    read = registry.latest_artifact_records_report
    calls = []

    def counted(root, *, max_bytes, max_rows=None, max_diagnostics=None):
        result = read(root, max_bytes=max_bytes, max_rows=max_rows, max_diagnostics=max_diagnostics)
        calls.append((root, max_bytes, result.bytes_read))
        return result

    monkeypatch.setattr(registry, 'latest_artifact_records_report', counted)
    result = ok(native, 'tasks.get', {'task_id': task_id})
    coverage = result['result_ref_coverage']
    assert result['result_refs'] == [row['artifact_id'] for row in items]
    assert (coverage['state'], coverage['unresolved_count'], coverage['omitted_count']) == ('partial', 0, 0)
    assert [issue['error_code'] for issue in coverage['diagnostics']] == ['ARTIFACT_REGISTRY_READ_BUDGET_EXCEEDED']
    assert calls == [(workspace, observation._RESULT_REGISTRY_MAX_BYTES, observation._RESULT_REGISTRY_MAX_BYTES + 1)]


def test_registry_budget_survives_observation_cache_eviction(tmp_path):
    from agent_py_agent.agent.artifacts import registry
    from agent_py_agent.agent.conversation import business_observability as observation
    from agent_py_agent.tests.test_public_result_registry_scope import delivered

    setups = [delivered(tmp_path / name, legacy=True) for name in ('first', 'second')]
    first = setups[0][4]
    def read(item):
        return public_result_refs(item[1], store=item[0].store, owner_root=item[0].source.home)

    # 恰好够读第一本登记簿和一个哨兵，缓存替换不能重置同一请求的剩余字节。
    first_size = registry.registry_path(first).stat().st_size
    with observation.observation_request():
        observation._observation_request_data.get().registry_budget.remaining = first_size + 1
        assert read(setups[0])[1]['state'] == 'complete'
        for key in range(1100):
            observation._observation_cached(('eviction', key), lambda: None)
        second_coverage = read(setups[1])[1]
        assert second_coverage['state'] == 'partial'
        assert second_coverage['diagnostics'][0]['error_code'] == 'ARTIFACT_REGISTRY_READ_BUDGET_EXCEEDED'
    assert read(setups[1])[1]['state'] == 'complete'
