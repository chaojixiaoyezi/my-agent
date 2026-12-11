"""R3：真实 claim → MonitorPool → 固定脚本进程的停止和复用合同。"""
from __future__ import annotations

import json
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread, get_ident
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.concurrency.interrupt import interrupt_by_name
from agent_py_agent.agent.contracts.owner_capacity_residual import OWNER_CAPACITY_DATABASE_NAME
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.conversation.claim_execution_binding import current_claim_execution
from agent_py_agent.agent.conversation.control_commands import conversation_request_interrupt_name
from agent_py_agent.agent.conversation.run_claim import conversation_claim_interrupt_name
from agent_py_agent.agent.io.sqlite_pool import held_connections_by_db, retire_idle_connections
from agent_py_agent.agent.runtime_db.recovery_guard import retire_parked_runtime_connections
from agent_py_agent.agent.scheduler.execution_policy import execution_definition_ref
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.agent.subagents.services.persistence.owner_capacity import owner_capacity_dir
from agent_py_agent.agent.workflows import script_runner
from agent_py_agent.agent.workflows.script_runner import ScriptRunner
from agent_py_agent.tests.test_schedule_control import _agent
from agent_py_agent.tests.test_scheduler_runtime import _RetryDelivery


# Re-exported for test_v15_final_r3_cancel_lock_release.py
def _retire_idle_projections(case):
    # 等待原用量写者退出，再退役两个派生库的停放连接。
    usage = case.store.model_usage
    assert usage.wait_window_sources(5)
    paths = (usage._source_index().path, case.store.observations._index.path)
    held = held_connections_by_db()
    for path in paths:
        assert not held.get(str(path.resolve()), {}).get("in_use"), (path, held.get(str(path.resolve())))
        retire_parked_runtime_connections(path)


@pytest.fixture
def case(tmp_path, monkeypatch):
    from agent_py_agent.agent.scheduler import monitor_pool

    # 此处验证同一物理 worker 清除取消标志；固定真实单工位池，排除宿主自动扩容和线程分派顺序。
    pool = monitor_pool.MonitorPool(max_workers=1)
    monkeypatch.setattr(monitor_pool, 'shared_monitor_pool', lambda **_limits: pool)
    monitor_workers = {}
    execute_monitor = pool._execute

    def observed_monitor(owner_home, monitor_id, run_id, *args, **kwargs):
        monitor_workers[monitor_id] = get_ident()
        return execute_monitor(owner_home, monitor_id, run_id, *args, **kwargs)

    monkeypatch.setattr(pool, '_execute', observed_monitor)
    agent = _agent(tmp_path)
    home = agent.home_paths.owner_home_dir
    scripts = ScriptStore(home, workspace_root=tmp_path)
    code = '''import json, os, sys, time
from pathlib import Path
inputs = json.load(sys.stdin)
root = Path(os.environ['MY_AGENT_SCRIPT_DATA_DIR']) / inputs['run_label']
root.mkdir(parents=True, exist_ok=True)
(root / 's1.started').write_text('started')
(root / 's1').write_text('finished')
if inputs.get('fail'):
    sys.exit(3)
print(json.dumps({'step': 1}))
'''
    scripts.save_script(AssetDescriptor(id='r3_s1', kind='script', name='步骤1'), code)
    channels = _RetryDelivery()
    channels.status = 'sent'
    agent.delivery_service = channels
    store, service = agent.conversation_store, agent.scheduler_service
    service.monitor_jitter_window_seconds = 0
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=channels)
    scheduler = BackgroundMainAgentScheduler({'runtime': runtime, 'store': store, 'scheduler_service': service})
    calls, threads, markers, completed = [], [], {}, {}
    original = ScriptRunner.run_script
    execute_process = script_runner._execute
    cleanup_process = script_runner._cleanup_process
    process_exits = []
    hold_cleanup, cleanup_entered, release_cleanup = Event(), Event(), Event()

    def observed_cleanup(process, **facts):
        if hold_cleanup.is_set():
            cleanup_entered.set()
            assert release_cleanup.wait(20), 'test did not release the real script cleanup'
        result = cleanup_process(process, **facts)
        # 只记录原执行器持有的 Popen；不补信号、不用 PID 消失替代原 wait。
        process_exits.append((process.pid, process.returncode, process.poll(), result))
        return result

    monkeypatch.setattr(script_runner, '_cleanup_process', observed_cleanup)

    # 只观察真实 runner；不在测试 callback 中补注册，不替代进程或执行结果。
    def observed(runner, script_id, inputs=None, **options):
        calls.append((script_id, get_ident(), current_claim_execution()))
        return original(runner, script_id, inputs, **options)

    monkeypatch.setattr(ScriptRunner, 'run_script', observed)

    # 标记只写原 script data 隔离目录，进程副作用由真实脚本退出后观察。
    def observed_process(command, folder, environment, input_json, timeout, capture):
        label = json.loads(input_json)['run_label']
        scratch = Path(environment['MY_AGENT_SCRIPT_DATA_DIR']) / label
        markers[label].append(('s1', scratch, None))
        try:
            return execute_process(command, folder, environment, input_json, timeout, capture)
        finally:
            files = {}
            path = scratch / 's1'
            if path.is_file():
                files[path.name] = path.read_text()
            completed[label].append(SimpleNamespace(step_id='s1',
                exit_code=capture.get('exit_code'), cleanup=capture.get('cleanup_error'), markers=files))

    monkeypatch.setattr(script_runner, '_execute', observed_process)
    value = SimpleNamespace(agent=agent, home=home, store=store, service=service,
        repo=agent.scheduler_repository, scheduler=scheduler, channels=channels,
        scripts=scripts, root=tmp_path, calls=calls, threads=threads, markers=markers, completed=completed,
        process_exits=process_exits, monitor_workers=monitor_workers,
        hold_cleanup=hold_cleanup, cleanup_entered=cleanup_entered, release_cleanup=release_cleanup)
    try:
        yield value
    finally:
        for thread in threads:
            thread.join(timeout=30)
            assert not thread.is_alive(), 'scheduler tick did not release its claim'
        service.monitor_pool.shutdown()
        retire_idle_connections(now=float('inf'), path=agent.subagents.persistence.run_index.path)
        capacity_directory = owner_capacity_dir(agent)
        if capacity_directory is not None:
            retire_idle_connections(now=float('inf'), path=capacity_directory / OWNER_CAPACITY_DATABASE_NAME)


@contextmanager
def _hold_script_cleanup(case):
    # 检查取消后的占位时，阻止当前 worker 越过真正的进程回收边界。
    case.hold_cleanup.set()
    try:
        yield
    finally:
        case.hold_cleanup.clear()
        case.release_cleanup.set()


def _schedule(case, name, *, fail=False):
    now = time.time()
    markers = case.markers[name] = []
    completed = case.completed[name] = []
    thread = case.store.threads.get_or_create({'channel': 'feishu', 'channel_user_id': 'ou_r3',
        'channel_conversation_id': 'oc_' + name, 'canonical_user_id': 'ou_r3',
        'owner_id': case.agent.home_paths.owner_id, 'owner_home': str(case.home),
        'cwd': str(case.root), 'now': now - 100})
    job = case.repo.create_job(SchedulerJobCreateRequest(name=name, prompt='', thread_id=thread.thread_id,
        execution_target={'kind': 'script', 'asset_id': 'r3_s1',
            'execution_definition_ref': execution_definition_ref('script', 'r3_s1',
                case.scripts.get_script('r3_s1')),
            'input_ref': {'inputs': {'run_label': name, 'fail': fail}}},
        delivery={'mode': 'origin'}, creator={'local': True},
        schedule={'kind': 'every', 'every_seconds': 600, 'anchor_at': now, 'timezone': 'UTC'},
        now=now - 100))[0]
    case.service.enqueue_ready_runs(now=now)
    runs = case.repo.queued_runs(now=now)
    run_id = next(row['run_id'] for row in runs if row['job_id'] == job['job_id'])
    signals = [signal for signal in case.store.wakes.pending() if signal.root_task_id == run_id]
    assert len(signals) == 1
    return SimpleNamespace(job=job, signal=signals[0], markers=markers, completed=completed,
        now=now)


def _start(case, run, *, thread_only=False):
    errors = []

    def tick():
        try:
            if thread_only:
                case.scheduler.tick_thread(run.signal.thread_id, now=run.now)
            else:
                case.scheduler.tick(now=run.now)
        except BaseException as exc:
            errors.append(exc)

    thread = Thread(target=tick, name='r3-scheduler-tick')
    case.threads.append(thread)
    thread.start()
    return thread, errors


def _join(thread, errors):
    thread.join(timeout=30)
    assert not thread.is_alive(), 'scheduler tick is still running'
    assert not errors, errors


def _await_step(run, thread, errors):
    deadline = time.monotonic() + 20
    while not any((scratch / 's1.started').exists() for step, scratch, _ in run.markers if step == 's1') and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.01)
    scratch = next((scratch for step, scratch, _ in run.markers if step == 's1'), None)
    assert scratch is not None and (scratch / 's1.started').exists(), errors
    assert not (scratch / 's1').exists(), 'stop must land during the real first process'


def _markers(run):
    return ['s1'] if any(process.markers.get('s1') == 'finished' for process in run.completed) else []


def _claim(binding):
    assert binding is not None, 'the real claim ContextVar must cross the pool boundary'
    return binding.claims.load(binding.thread_id, claim_scope_id=binding.claim_scope_id)


def _assert_occupied(case, run, binding):
    assert _claim(binding)['status'] == 'running'
    active = case.repo.get_active_run(run.signal.root_task_id)
    assert active is not None and active['claim_id']
    unexpected = Event()
    duplicate = case.service.monitor_pool.submit(case.home, run.job['job_id'], 'r3-duplicate', unexpected.set)
    assert duplicate.result(timeout=2)['reason'] == 'already_running'
    assert not unexpected.is_set()


def _assert_done(case, run):
    history, errors = case.repo.history(job_id=run.job['job_id'])
    assert not errors and len(history) == 1
    assert history[0]['status'] == 'done', history[0]
    assert _markers(run) == ['s1']
    assert [process.exit_code for process in run.completed] == [0]
    assert case.store.tasks.load(run.signal.root_task_id).status == 'completed'


@pytest.mark.parametrize('sender', ['request', 'claim'])
def test_stop_while_queued_keeps_claim_until_worker_acknowledges(case, monkeypatch, sender):
    pool = case.service.monitor_pool
    release, submitted = Event(), Event()
    started = Event()
    bindings = []
    submit = pool.submit

    def occupied():
        started.set()
        assert release.wait(20)

    def observed_submit(*args, **kwargs):
        bindings.append(current_claim_execution())
        future = submit(*args, **kwargs)
        submitted.set()
        return future

    run = _schedule(case, 'queued')
    # 夹具固定单工位；真实占满后，本次业务才会留在原有界队列。
    worker = submit(case.home, 'occupied', 'occupied-run', occupied)
    try:
        assert started.wait(5)
        monkeypatch.setattr(pool, 'submit', observed_submit)
        thread, errors = _start(case, run)
        assert submitted.wait(10)
        binding = bindings[0]
        _assert_occupied(case, run, binding)
        name = (conversation_request_interrupt_name(run.signal.root_task_id) if sender == 'request'
            else conversation_claim_interrupt_name(binding.claim_id))
        assert interrupt_by_name(name)
        _assert_occupied(case, run, binding)
        assert not case.calls and not run.markers
        release.set()
        _join(thread, errors)
        assert not case.calls
        assert _claim(binding)['status'] == 'cancelled'
        assert case.store.tasks.load(run.signal.root_task_id).status == 'active'
        assert case.store.wakes.pending_one(run.signal.wake_signal_id) is not None
        assert case.repo.history(job_id=run.job['job_id']) == ([], [])
        assert not case.channels.attempts
    finally:
        release.set()
        worker.result(timeout=20)


def test_stop_after_worker_exit_is_rechecked_before_parent_records_or_delivers(case, monkeypatch):
    ready, release = Event(), Event()
    submit = case.service.monitor_pool.submit

    def held_result(*args, **kwargs):
        future = submit(*args, **kwargs)
        result = future.result

        def after_worker(*args, **kwargs):
            value = result(*args, **kwargs)
            ready.set()
            assert release.wait(20)
            return value

        monkeypatch.setattr(future, 'result', after_worker)
        return future

    monkeypatch.setattr(case.service.monitor_pool, 'submit', held_result)
    run = _schedule(case, 'late')
    thread, errors = _start(case, run)
    try:
        assert ready.wait(20)
        # 脚本的成功已在停止之前完成；本例只禁止父线程在晚到停止之后记成功或外发。
        assert _markers(run) == ['s1']
        assert interrupt_by_name(conversation_request_interrupt_name(run.signal.root_task_id))
        release.set()
        _join(thread, errors)
        assert case.repo.history(job_id=run.job['job_id']) == ([], [])
        assert case.store.tasks.load(run.signal.root_task_id).status == 'active'
        assert case.store.wakes.pending_one(run.signal.wake_signal_id) is not None
        assert not case.channels.attempts
    finally:
        release.set()


def test_interrupt_names_follow_real_claim_binding_and_bound_turn_precedence(case):
    from agent_py_agent.agent.conversation.claim_execution_binding import bind_claim_execution
    from agent_py_agent.agent.conversation.control_commands import session_task_interrupt_name
    from agent_py_agent.agent.scheduler.execution import _claim_interrupt_names

    run = _schedule(case, 'names')
    _join(*_start(case, run))
    _assert_done(case, run)
    binding = case.calls[0][2]
    with bind_claim_execution(binding):
        claim_name = conversation_claim_interrupt_name(binding.claim_id)
        assert _claim_interrupt_names({'task_id': '  ' + run.signal.root_task_id + '  '}) == (
            conversation_request_interrupt_name(run.signal.root_task_id), claim_name)
        assert _claim_interrupt_names({'task_id': run.signal.root_task_id,
            'host_session_task_id': run.signal.root_task_id}) == (
                session_task_interrupt_name(run.signal.root_task_id), claim_name)
        assert _claim_interrupt_names({}) == (claim_name,)
    assert _claim_interrupt_names({'task_id': ' '}) == ()
