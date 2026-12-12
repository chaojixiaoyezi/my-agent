"""R2：真实调度工具栈不得把历史正文当作当前授权记录。"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import time
from dataclasses import replace
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.assets.descriptor import (
    AccessTarget,
    AssetDescriptor,
    CredentialBindingRef,
    DataSourceSpec,
)
from agent_py_agent.agent.assets.revision_history import blob_get, latest_version, record_version
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.scheduler.execution import _bind_pinned_tool, _execute_target_tool
from agent_py_agent.agent.scheduler.execution_policy import (
    ExecutionTargetError,
    resolve_execution_target,
)
from agent_py_agent.agent.scheduler.schedule import ScheduleValidationError
from agent_py_agent.agent.workflows import script_runner
from agent_py_agent.agent.workflows.datasource_runtime import (
    bind_script_execution_record,
    script_execution_record,
    script_history_record,
)
from agent_py_agent.agent.workflows.script_runner import ScriptRunner
from agent_py_agent.tests.test_schedule_control import _agent

SOURCE = 'import json\nprint(json.dumps({"version": 1}))\n'


# LLM: 发布、历史与工具运行均用原实现；计数包装只观察并委托真实进程执行。
# 函数用途: 构建隔离的原宿主和首发 revision=1 脚本。
@pytest.fixture
def case(tmp_path, monkeypatch):
    agent = _agent(tmp_path)
    home = agent.home_paths.owner_home_dir
    tool = agent.tools.runtime_snapshot(allowed_tools=['scripts']).runtime('scripts').handler
    store = ScriptStore(home, workspace_root=tool._workspace_root())
    descriptor = AssetDescriptor(id='binding', kind='script', name='调度绑定')
    current = store.save_script(descriptor, SOURCE)
    assert current['revision'] == 1
    version = latest_version(home, 'script', 'binding')
    assert version['version'] == version['storage_revision'] == 1
    payload = json.loads(blob_get(home, version['payload_blob']))
    assert 'revision' not in payload
    calls, processes = [], []
    original = ScriptRunner.run_script
    execute_process = script_runner._execute

    # LLM: 记录原数据源 resolver 绑定的执行记录，不替代 runner 或进程边界。
    # 函数用途: 观察 runner 次数、有效权限和历史身份。
    def counted(runner, script_id, inputs=None, **options):
        calls.append((script_execution_record(home, script_id, runner.workspace_root),
                      script_history_record(home, script_id, runner.workspace_root), options))
        return original(runner, script_id, inputs, **options)

    monkeypatch.setattr(ScriptRunner, 'run_script', counted)

    # LLM: 不替代子进程或返回码，所有业务输出仍由真实脚本产生。
    # 函数用途: 区分 runner 准备次数和真正进程执行次数。
    def counted_process(*args, **kwargs):
        processes.append(args[1])
        return execute_process(*args, **kwargs)

    monkeypatch.setattr(script_runner, '_execute', counted_process)
    yield SimpleNamespace(agent=agent, home=home, tool=tool, store=store,
        descriptor=descriptor, version=version, calls=calls, processes=processes,
        target={'kind': 'script', 'asset_id': 'binding', 'pinned_version': 1,
                'input_ref': {'inputs': {}}})
    agent.scheduler_service.monitor_pool.shutdown()


# LLM: 真实宿主轮创建并结算准确 attempt；目标和输入经过真实 runtime/handler。
# 函数用途: 调用与生产相同的定时工具入口。
def _execute(case, *, request_id='r2-first', target=None, workdir=None):
    return _execute_target_tool(case.agent, RunParams(request_id=request_id,
        run_id=request_id, task_id=request_id,
        root_user_prompt='固定脚本执行', source='scheduler_tool',
        write_boundary={'execution_cwd': str(workdir)} if workdir else None), target or case.target)


def test_first_publication_reaches_runner_once_through_runtime(case):
    execution, output = _execute(case)
    data = json.loads(output)
    assert execution.result.ok and data['ok'] and data['exit_code'] == 0, data
    assert data['output_data'] == {'version': 1}
    assert data['source_check']['pin_resolution'] == {'mode': 'current'}
    assert len(case.calls) == len(case.processes) == 1
    current, history, _options = case.calls[0]
    assert current['revision'] == 1 and history is None


# LLM: runtime 的 owner 校验必须先于执行，不能把另一 Owner 的 handler 与本地历史拼装。
# 函数用途: 核对跨 Owner 的负例在真实调度入口被拒绝。
def test_foreign_owner_handler_is_rejected(case, tmp_path, monkeypatch):
    monkeypatch.setattr(case.tool, 'owner_home', tmp_path / 'foreign')
    with pytest.raises(ScheduleValidationError, match='owner'):
        _execute(case)
    assert not case.calls and not case.processes


# 逐个识别仍打开的 FD，其他测试遗留 FD 的关闭不会掩盖新泄漏。
def _fd_snapshot():
    root = '/proc/self/fd' if Path('/proc/self/fd').is_dir() else '/dev/fd'
    descriptors = set()
    for name in os.listdir(root):
        fd = int(name)
        try:
            entry = os.fstat(fd)
        except OSError as exc:
            # listdir 自身使用的 FD 已随目录读取结束关闭。
            if exc.errno != errno.EBADF:
                raise
            continue
        descriptors.add((fd, entry.st_dev, entry.st_ino))
    return descriptors


# LLM: 检查原 ExitStack/当前 prompt/ContextVar 的收尾，不以成功返回代替资源核验。
# 函数用途: 验证成功、当前停用及进程准备异常均无新 FD 残留，并清理本栈绑定。
@pytest.mark.parametrize('mode', ['success', 'disabled', 'process_error'])
def test_runtime_cleanup_has_zero_fd_delta(case, monkeypatch, mode):
    execution, _output = _execute(case, request_id='r2-warm')
    assert execution.result.ok
    case.store.save_script(case.descriptor, SOURCE.replace('1', '2'))
    if mode == 'disabled':
        case.store.set_enabled('binding', False)
    elif mode == 'process_error':
        # LLM: 此反例只替换进程启动边界，真实 resolver、runner 准备与 finally 全部保留。
        # 函数用途: 在已经创建 staging 后产生一次可复现的 I/O 失败。
        def unavailable(*args, **kwargs):
            raise OSError('simulated I/O error')

        monkeypatch.setattr(script_runner, '_execute', unavailable)
    before_params = getattr(case.agent, '_current_run_params', None)
    before = _fd_snapshot()
    for index in range(3):
        execution, output = _execute(case, request_id=f'r2-{mode}-{index}')
        data = json.loads(output)
        assert execution.result.ok is (mode == 'success'), data
        if mode != 'success':
            expected = 'ASSET_DISABLED_BY_OWNER' if mode == 'disabled' else 'SCRIPT_CONFIGURATION_ERROR'
            assert data['error_code'] == expected
        assert script_execution_record(case.home, 'binding', case.tool._workspace_root()) is None
        assert script_history_record(case.home, 'binding', case.tool._workspace_root()) is None
        assert getattr(case.agent, '_current_run_params', None) is before_params
    leaked = _fd_snapshot() - before
    assert not leaked, {'mode': mode, 'new_fds': sorted(leaked)}
    assert not list((case.home / 'tmp/script_exec').iterdir())


# LLM: 在 scheduler 已选当前内容、实际执行前变更目标并丢失原 blob，原数据源 resolver 仍须再次失败关闭。
# 函数用途: 核对 ExitStack 内后段失败不执行代码、不漏 FD、不留下可信绑定。
def test_selected_content_lost_after_scheduler_resolution_is_closed_and_clean(case, monkeypatch):
    from agent_py_agent.agent.tooling.registry import ToolRegistry

    assert _execute(case, request_id='r2-warm')[0].result.ok
    original = ToolRegistry.execute_tool
    removed = []

    # LLM: 执行器保持原实现，只控制既存发布 blob 在真实模块边界消失的时机。
    # 函数用途: 给第二次历史读取制造确定性的缺失反例。
    def remove_before_handler(registry, call, **kwargs):
        if call.tool_name == 'scripts' and not removed:
            case.store.save_script(case.descriptor, SOURCE.replace('1', '2'))
            digest = case.version['code_sha256']
            (case.home / 'data/asset_evolution/blobs' / digest[:2] / digest).unlink()
            removed.append(digest)
        return original(registry, call, **kwargs)

    monkeypatch.setattr(ToolRegistry, 'execute_tool', remove_before_handler)
    before = _fd_snapshot()
    execution, output = _execute(case, request_id='r2-lost')
    data = json.loads(output)
    assert removed and not execution.result.ok and data['error_code'] == 'SCRIPT_REVISION_DRIFT', data
    assert data['source_check']['pin_resolution']['mode'] == 'missing'
    assert len(case.calls) == len(case.processes) == 1  # 只有预热实际运行。
    assert not (_fd_snapshot() - before)
    assert script_execution_record(case.home, 'binding', case.tool._workspace_root()) is None


# LLM: Event 控制真实 runner 返回后的晚到窗口；只包原 runner，不生成替代业务结果。
# 函数用途: 验证取消终态不可逆、同 scope 活跃数不重叠、宿主 attempt 收口和本栈清理。
def test_cancelled_late_result_cannot_revive_task_or_overlap_scope(case, monkeypatch):
    from agent_py_agent.agent.concurrency.interrupt import InterruptHandle, register_interruptible

    completed, release = Event(), Event()
    original = ScriptRunner.run_script
    cleaned = []
    identifier = 'r2-late'
    thread = case.agent.conversation_store.threads.get_or_create({'channel': 'local',
        'channel_user_id': 'r2', 'canonical_user_id': 'r2',
        'owner_id': case.agent.home_paths.owner_id, 'owner_home': str(case.home)})
    tasks = case.agent.conversation_store.tasks
    tasks.bind({'thread_id': thread.thread_id, 'task_id': identifier, 'goal': '晚到结果', 'status': 'active'})

    # LLM: 原进程已退出、结果尚未交给工具时等待显式释放，不使用固定 sleep 猜时序。
    # 函数用途: 固定一次取消与结果交付的交错。
    def delayed(runner, script_id, inputs=None, **options):
        result = original(runner, script_id, inputs, **options)
        completed.set()
        assert release.wait(10)
        return result

    monkeypatch.setattr(ScriptRunner, 'run_script', delayed)
    handle = InterruptHandle()
    handle.claim()

    # LLM: 使用原中断登记，退出核验 ContextVar 已恢复；取消事实不由返回值决定。
    # 函数用途: 在真实监控池里执行同一个目标。
    def dispatch():
        with register_interruptible(identifier, handle=handle):
            try:
                return _execute(case, request_id=identifier)
            finally:
                cleaned.append((script_execution_record(case.home, 'binding', case.tool._workspace_root()),
                                script_history_record(case.home, 'binding', case.tool._workspace_root())))

    pool = case.agent.scheduler_service.monitor_pool
    future = pool.submit(case.home, 'same-monitor', identifier, dispatch)
    try:
        assert completed.wait(10)
        duplicate = pool.submit(case.home, 'same-monitor', 'r2-duplicate', dispatch)
        assert duplicate.result(timeout=2)['reason'] == 'already_running'
        tasks.update_status({'task_id': identifier, 'status': 'cancelled', 'expected_status': 'active'})
        handle.cancel()
        release.set()
        with pytest.raises(InterruptedError):
            future.result(timeout=10)
        assert handle.wait_cleanup_until(time.monotonic() + 5)
        assert handle.cleanup_pending is False
        assert tasks.load(identifier).status == 'cancelled'
        repo = case.agent.subagents.runtime_db
        row = repo.agent_run_for_run_id(identifier)
        attempt_id = row['current_attempt_id']
        assert row['status'] == repo.get_attempt(attempt_id)['status'] == 'cancelled'
        with pytest.raises(InterruptedError):
            _execute(case, request_id=identifier)
        assert repo.agent_run_for_run_id(identifier)['current_attempt_id'] == attempt_id
        assert tasks.load(identifier).status == 'cancelled'
        assert len(case.calls) == len(case.processes) == 1
        assert cleaned == [(None, None)]
        assert not list((case.home / 'tmp/script_exec').iterdir())
    finally:
        release.set()
        pool.shutdown()


# LLM: 仅替换外发回执和尝试记账时钟；真实脚本、原 TaskLink/outbox 与恢复均走产品实现。
# 函数用途: 覆盖快慢首轮的退避边界、冻结重投和欠发期间取消，原终态绝不复活，业务不重跑。
@pytest.mark.parametrize('cancel_after_freeze', [False, True])
@pytest.mark.parametrize('attempt_elapsed', [0.0, 2.0])
def test_scheduler_notification_retry_never_reexecutes_script(case, monkeypatch, cancel_after_freeze, attempt_elapsed):
    from agent_py_agent.agent.conversation import (
        BackgroundMainAgentRuntime,
        BackgroundMainAgentScheduler,
    )
    from agent_py_agent.agent.conversation.wake_attempt_tracking import WakeAttemptTracker
    from agent_py_agent.agent.scheduler.execution_policy import execution_definition_ref
    from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
    from agent_py_agent.tests.test_scheduler_runtime import _RetryDelivery

    # 真实脚本照常启动；只把尝试完成时刻设为快、慢两种确定性输入。
    monkeypatch.setattr(WakeAttemptTracker, '_clock', lambda tracker: tracker._now + attempt_elapsed)
    now = time.time()
    store = case.agent.conversation_store
    thread = store.threads.get_or_create({'channel': 'feishu', 'channel_user_id': 'ou_r2_actor',
        'channel_conversation_id': 'oc_r2_chat', 'canonical_user_id': 'ou_r2_actor',
        'owner_id': case.agent.home_paths.owner_id, 'owner_home': str(case.home), 'now': now - 100})
    target = {**case.target, 'execution_definition_ref': execution_definition_ref('script', 'binding',
        case.store.get_script('binding'))}
    repo, service = case.agent.scheduler_repository, case.agent.scheduler_service
    service.monitor_jitter_window_seconds = 0
    job = repo.create_job(SchedulerJobCreateRequest(name='通知恢复', prompt='', thread_id=thread.thread_id,
        execution_target=target, delivery={'mode': 'origin'}, creator={'local': True},
        schedule={'kind': 'every', 'every_seconds': 600, 'anchor_at': now, 'timezone': 'UTC'}, now=now - 100))[0]
    channels = _RetryDelivery()
    # 工具型调度交付直接使用宿主服务；与 runtime 共用同一个外发边界替身。
    case.agent.delivery_service = channels
    runtime = BackgroundMainAgentRuntime(agent=case.agent, store=store, channels=channels)
    scheduler = BackgroundMainAgentScheduler({'runtime': runtime, 'store': store, 'scheduler_service': service})
    service.enqueue_ready_runs(now=now)
    signal = store.wakes.pending()[0]
    scheduler.tick(now=now)
    assert len(case.calls) == len(case.processes) == len(channels.attempts) == 1
    assert store.tasks.load(signal.root_task_id).status == 'completed'
    pending = store.wakes.pending_one(signal.wake_signal_id)
    assert pending.metadata['owner_delivery']['external_sent'] is False
    # P1-1（01f1a9234）：投递失败不再占住本轮——run 按执行结果收口为 done、历史投递记 pending，
    #   同一唤醒只重投冻结结果（同一幂等键、不再执行脚本）。
    assert repo.get_active_run(signal.root_task_id) is None
    rows, errors = repo.history(job_id=job['job_id'])
    assert not errors and [(row['status'], row['delivery_status']) for row in rows] == [('done', 'pending')]
    assert rows[0]['structured_result']['output_data'] == {'version': 1}
    retry_state, error = store.wakes.attempts.state_report(signal.wake_signal_id)
    assert error is None
    retry_at = retry_state.next_attempt_at
    assert retry_at == now + attempt_elapsed + 30
    # 期限前不可重投，也不能重新执行真实脚本；之后两分支共用原持久期限。
    assert scheduler.tick(now=retry_at - 0.001) == []
    assert len(case.calls) == len(case.processes) == len(channels.attempts) == 1
    if cancel_after_freeze:
        from agent_py_agent.agent.scheduler.control import cancel_monitor

        current = repo.get_job(job['job_id'])
        cancelled = cancel_monitor(case.agent, repo, job['job_id'], current['version'])
        assert cancelled['cancellation_status'] == 'stopped', cancelled
        # P1-1：这一轮在取消前已收口为 done，取消只停后续轮次，不改写已结束的一轮；监控未删除时
        #   （_scheduled_delivery_pending）冻结结果仍由原唤醒按原幂等键送达一次，脚本不重跑、终态不变。
        rows, errors = repo.history(job_id=job['job_id'])
        assert not errors and [(row['status'], row['delivery_status']) for row in rows] == [('done', 'pending')], rows
        assert repo.get_active_run(signal.root_task_id) is None
        channels.status = 'sent'
        scheduler.tick(now=retry_at)
        assert len(case.calls) == len(case.processes) == 1 and len(channels.attempts) == 2
        assert channels.attempts[0][0].idempotency_key == channels.attempts[1][0].idempotency_key
        assert store.tasks.load(signal.root_task_id).status == 'completed'
        assert repo.release_run_claim(signal.root_task_id, 'obsolete-claim', now=retry_at + 1) is False
        rows, errors = repo.history(job_id=job['job_id'])
        assert not errors and [(row['status'], row['delivery_status']) for row in rows] == [('done', 'sent')], rows
        assert store.wakes.pending_one(signal.wake_signal_id) is None
        return
    channels.status = 'sent'
    reports = scheduler.tick(now=retry_at)
    assert len(case.calls) == len(case.processes) == 1
    retry_history = [(row['status'], row.get('delivery_status'), row.get('delivery_reason'), row.get('error_code'))
                     for row in repo.history(job_id=job['job_id'])[0]]
    assert len(channels.attempts) == 2, (retry_history, reports)
    assert channels.attempts[0][1] == channels.attempts[1][1]
    assert channels.attempts[0][0].idempotency_key == channels.attempts[1][0].idempotency_key
    assert store.tasks.load(signal.root_task_id).status == 'completed'
    assert store.wakes.pending_one(signal.wake_signal_id) is None
    rows, errors = repo.history(job_id=job['job_id'])
    assert not errors and len(rows) == 1 and rows[0]['status'] == 'done', rows
    assert rows[0]['delivery_status'] == 'sent'
    assert rows[0]['model_call_count'] == 0


def test_distinct_pinned_scripts_reach_real_tool_execution_concurrently(case, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    case.store.save_script(
        AssetDescriptor(id="binding-second", kind="script", name="独立调度"),
        SOURCE.replace('"version": 1', '"version": 2'),
    )
    second_target = {**case.target, "asset_id": "binding-second"}
    first_started, second_started, release = Event(), Event(), Event()
    runner = ScriptRunner.run_script

    def hold_while_operation_is_claimed(instance, script_id, inputs=None, **options):
        (first_started if script_id == "binding" else second_started).set()
        assert release.wait(10)
        return runner(instance, script_id, inputs, **options)

    monkeypatch.setattr(ScriptRunner, "run_script", hold_while_operation_is_claimed)
    with ThreadPoolExecutor(2) as workers:
        first = workers.submit(_execute, case, request_id="r2-overlap-first")
        try:
            assert first_started.wait(8)
            second = workers.submit(_execute, case, request_id="r2-overlap-second", target=second_target)
            assert second_started.wait(8), "独立脚本在执行器内被另一运行的资源作用域阻塞"
        finally:
            release.set()
        outcomes = [first.result(12), second.result(12)]
    assert all(execution.result.ok for execution, _ in outcomes)
    assert [json.loads(output)["output_data"] for _, output in outcomes] == [{"version": 1}, {"version": 2}]
    assert len(case.processes) == 2
