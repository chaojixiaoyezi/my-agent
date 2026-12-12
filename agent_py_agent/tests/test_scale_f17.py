"""固定窗口的调查数量不能放大真实用量账本读取。"""
from contextlib import contextmanager

from agent_py_agent.agent.conversation.business_contracts import (
    BusinessContextIntent,
    BusinessExecutionContext,
)
from agent_py_agent.agent.conversation.owner_usage_index import owner_usage_db_path
from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft
from agent_py_agent.agent.io.sqlite_pool import _fd_path, held_connections_by_db
from agent_py_agent.agent.runtime_db.recovery_guard import retire_parked_runtime_connections
from agent_py_agent.tests import test_v13_w12_metrics as baseline
from agent_py_agent.tests.test_scale_f01 import _fds

metrics_case = baseline.metrics_case
usage_case = baseline.usage_case
v13_host = baseline.v13_host


@contextmanager
def _assert_usage_request_releases_fds(case):
    """核对本测试 owner 的请求租约及物理 FD，允许受管的 SQLite 闲置复用。"""
    usage = case.host.conversation_store.model_usage
    databases = (usage._source_index().path, owner_usage_db_path(usage._directory))
    owner_prefix = str(case.home.resolve()) + '/'

    def owner_fds():
        paths = {fd: _fd_path(fd) for fd in _fds()}
        return {fd: path for fd, path in paths.items() if path.startswith(owner_prefix)}

    # 按库走原停放退役入口，先排除夹具留下的闲置句柄，再核对本次读请求的归还。
    for path in databases:
        retire_parked_runtime_connections(path)
    before = owner_fds()
    try:
        yield
        in_use = {path: counts['in_use'] for path, counts in held_connections_by_db().items()
                  if path.startswith(owner_prefix) and counts['in_use']}
        assert not in_use
    finally:
        for path in databases:
            retire_parked_runtime_connections(path)
    assert owner_fds() == before


# LLM: 所有事件、任务、调查和查询都走真实原入口；计量包装只转发已有读口。
# 函数用途: 对 1/5/10 个调查验证结果、未知费用、重复 task 与单窗口 I/O。
def test_investigation_reads_one_usage_window(usage_case, monkeypatch):
    case = usage_case
    store = case.host.conversation_store
    tasks = [case.task_ids['agent-a']]
    for index in range(1, 10):
        task = store.session_tasks.create(SessionTaskDraft('controller', 'agent-a', '独立用量任务',
            dedupe_key=f'batch-{index}'),
            business_context_intent=BusinessContextIntent(case.owner, case.space, None, None),
            business_context_factory=lambda tid: BusinessExecutionContext(
                case.owner, case.space, None, tid, 1, None, (), (), 'business-context.v1'))
        tasks.append(task.task_id)
        baseline._append_usage(case, 'agent-a', task.task_id, f'batch-event-{index}', 10)
    baseline._settle_usage(store)
    original = store.model_usage.events_window_report
    values = {'bytes': 0, 'reads': 0}

    def events(thread_id, **window):
        result = original(thread_id, **window)
        values['reads'] += 1
        path = store.model_usage._path(thread_id)
        values['bytes'] += path.stat().st_size if path.exists() else 0
        return result

    monkeypatch.setattr(store.model_usage, 'events_window_report', events)
    observed = []
    for count in (1, 5, 10):
        # 每轮仅变更有限调查集；同一真实事件窗口和三份来源账本保持不变。
        rows = [baseline._investigation(case, f'run-{index:02}', tasks[index]) for index in range(count)]
        case.store.transaction('soc_investigations',
            lambda records: records.clear() or records.update({row['run_id']: row for row in rows}) or {},
            idempotency_key=f'runs-{count}', params_digest=f'runs-{count}')
        values.update(bytes=0, reads=0)
        with _assert_usage_request_releases_fds(case):
            result = baseline._data(case, 'costs.investigations_aggregate', {'space_id': case.space})
        assert result['totals']['input_tokens'] == 123 + (count - 1) * 10
        assert result['investigations'] == count and len(result['top']) == count
        assert result['totals']['cost'] is None and 'cost' in result['unknown']
        observed.append(dict(values))
    print('usage source bytes/reads for R=1,5,10:', observed)
    assert observed[1] == observed[0] and observed[2] == observed[0]
    assert 0 < observed[0]['reads'] <= 3
    duplicate = baseline._investigation(case, 'duplicate-task', tasks[0])
    baseline._seed(case, 'soc_investigations', [duplicate])
    result = baseline._data(case, 'costs.investigations_aggregate', {'space_id': case.space})
    assert result['totals']['input_tokens'] == 213 and 'duplicate_tasks' in result['unknown']








# LLM: 多个事件引用相同task/thread，原列表和点读包装只计量真实I/O入口，不替换事实。
# 函数用途: 验证一次usage请求内distinct身份复用，下一请求仍重新取规范事实。
def test_usage_identity_reads_are_request_local_and_distinct(usage_case, monkeypatch):
    from collections import Counter

    case = usage_case
    store = case.host.conversation_store
    for index in range(4):
        baseline._append_usage(case, 'agent-a', case.task_ids['agent-a'], f'identity-event-{index}', 10)
    baseline._settle_usage(store)
    points, lists = Counter(), Counter()
    original_task_load = store.session_tasks.load
    original_thread_require = store.threads.require
    original_task_list = store.session_tasks.list_report
    original_thread_list = store.threads.list_report

    # LLM: 缺失/失败保持原返回或异常，不改变读语义。
    # 函数用途: 计量准确task点读。
    def task_load(task_id):
        points[('task', task_id)] += 1
        return original_task_load(task_id)

    # LLM: 原线程归属校验仍由生产reader执行。
    # 函数用途: 计量准确thread点读。
    def thread_require(thread_id):
        points[('thread', thread_id)] += 1
        return original_thread_require(thread_id)

    # LLM: 不用索引或替身替换原历史任务来源。
    # 函数用途: 计量真实task列表读取。
    def task_list(*, limit=100):
        lists['tasks'] += 1
        return original_task_list(limit=limit)

    # LLM: 所有reader对同一次列表的数据复用不能扩张授权。
    # 函数用途: 计量真实thread列表读取。
    def thread_list(*, limit=100, workspace_dir=None):
        lists['threads'] += 1
        return original_thread_list(limit=limit, workspace_dir=workspace_dir)

    monkeypatch.setattr(store.session_tasks, 'load', task_load)
    monkeypatch.setattr(store.threads, 'require', thread_require)
    monkeypatch.setattr(store.session_tasks, 'list_report', task_list)
    monkeypatch.setattr(store.threads, 'list_report', thread_list)
    filters = {'since': baseline._at(case, -86400), 'until': baseline._at(case, 0), 'space_id': case.space}
    for _request_index in range(2):
        points.clear()
        lists.clear()
        status, body = baseline._request(case, 'usage.get', {'filter': filters})
        assert status == 200, body
        assert body['data']['actual']['input_tokens'] == 240
        assert lists == {'tasks': 1} and lists['threads'] == 0
        assert points and all(count == 1 for count in points.values())


# LLM: 公共聚合DTO无法反推成员归属，内部端口缺失应只禁用成本分组，不修改usage.get合同。
# 函数用途: 验证显式宿主缺分组能力时readiness诚实且公共原读口仍正常。
def test_missing_grouped_source_does_not_claim_costs_ready(usage_case):
    case = usage_case
    case.services.observation.readers.pop('usage.batch')
    assert case.services.ready('usage.get')
    assert not case.services.ready('costs.dashboard')
    assert not case.services.ready('costs.investigations_aggregate')
    filters = {'space_id': case.space, 'since': baseline._at(case, -86400), 'until': baseline._at(case, 0)}
    status, body = baseline._request(case, 'usage.get', {'filter': filters})
    assert status == 200, body
    assert body['data']['actual']['input_tokens'] == 200














def test_batch_rechecks_source_revision_after_last_single_pass(usage_case, monkeypatch):
    from agent_py_agent.agent.conversation.usage_sources import UsageSourcePlan

    case = usage_case
    original, appended = UsageSourcePlan.rows, []
    def changed_after_sources(plan):
        yield from original(plan)
        if not appended:
            # 真实末源消费后发表新事件；不能把新revision贴到已经读取的旧窗口上。
            baseline._append_usage(case, 'agent-a', case.task_ids['agent-a'], 'late-batch-revision', 10)
            appended.append(True)
    monkeypatch.setattr(UsageSourcePlan, 'rows', changed_after_sources)
    status, body = baseline._request(case, 'costs.dashboard', {'space_id': case.space})
    assert appended == [True]
    assert status == 503 and body['error']['code'] == 'HOST_NOT_READY'
