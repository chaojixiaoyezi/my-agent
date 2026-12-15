"""真实本地模型执行与物理 owner 资源来源的组合回归；经业务 HTTP 的用量读口用例已随业务空间移除。"""
from __future__ import annotations

import gc
import inspect
import json
import os
import subprocess
import sys
import threading
import time
import weakref
from contextlib import contextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

import pytest

from agent_py_agent.agent.backends.base import EchoBackend, ModelResponse
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig


class _UsageBackend(EchoBackend):
    """仅替代离线供应商输出；执行、调用账和用量保存均使用生产入口。"""

    # LLM: 后端只在隔离测试构造，不创建执行账或用量事件。
    # 函数用途: 记录实际收到的生成次数。
    def __init__(self):
        self.calls = 0

    # LLM: 仅替代供应商响应；原SimpleAgent负责调用、用量和持久化。
    # 函数用途: 返回带明确token数的离线模型结果。
    def generate(self, prompt, on_chunk=None, tools=None, tool_choice=None, messages=None,
                 on_thinking_delta=None, request_options=None):
        self.calls += 1
        return ModelResponse(text='本地模型已完成。', backend=self.name,
            usage={'input_tokens': 37, 'output_tokens': 5})


# LLM: 身份与HTTP夹具的feishu通道一致，所有目录显式落在测试根。
# 函数用途: 创建真实而非手工补标签的owner执行Agent。
def _agent(root, *, owner='business-alice'):
    """显式指定合成 owner，不读取或重绑实际宿主目录。"""
    return SimpleAgent(AgentConfig(model_backend='echo', prompt_files=[], enable_self_learning=False,
        my_agent_home=str(root), my_agent_owner_provider='feishu',
        my_agent_owner_kind='user', my_agent_owner_id=owner,
        memory_path='memory.jsonl'), root / 'workspace')


# LLM: 环境只在每个用例内替换，子进程继承同一隔离边界。
# 函数用途: 避免测试读取真实用户资料。
@pytest.fixture(autouse=True)
def _isolated_owner_home(tmp_path, monkeypatch):
    """所有真实构造与子进程均只能看见当前用例的隔离目录。"""
    monkeypatch.setenv('HOME', str(tmp_path / 'os-home'))
    monkeypatch.setenv('MY_AGENT_HOME', str(tmp_path / 'home'))


# LLM: 只通过公开工厂按物理owner取源，不用私有gauge构造成功数据。
# 函数用途: 为实际Agent取得可调用的只读来源。
def _provider(agent):
    from agent_py_agent.agent.observability import concurrency_metrics as counters

    factory = getattr(counters, 'owner_model_activity_provider', None)
    assert callable(factory), '需要公开的物理 owner 活动来源，而不是私有全局 gauge'
    provider = factory(agent.home_paths.owner_home_dir, agent.home_paths.owner_id)
    assert callable(provider), '实际 Agent 初始化后应有本地执行来源'
    return provider


# LLM: 不发模型请求也须有可信idle0，别名归一且调用方不能篡改快照。
# 函数用途: 验证初始化、物理路径和不可变合同。
def test_initialized_source_is_idle_immutable_and_canonical(tmp_path):
    agent = _agent(tmp_path / 'home')
    provider = _provider(agent)
    snapshot = provider()
    assert snapshot['active_model_calls'] == 0
    assert snapshot['owner_id'] == agent.home_paths.owner_id
    assert snapshot['owner_home'] == str(agent.home_paths.owner_home_dir.resolve())
    assert snapshot['process_id'] == os.getpid()
    with pytest.raises(TypeError):
        snapshot['active_model_calls'] = 4
    alias = tmp_path / 'owner-alias'
    alias.symlink_to(agent.home_paths.owner_home_dir, target_is_directory=True)
    from agent_py_agent.agent.observability.concurrency_metrics import owner_model_activity_provider
    assert owner_model_activity_provider(alias, agent.home_paths.owner_id)() == snapshot


# LLM: 使用四个真实构造覆盖同根同owner聚合、不同owner及相同ID不同根隔离。
# 函数用途: 验证重入、异常退出和准确聚合边界。
def test_multiple_real_agents_share_only_the_same_physical_owner(tmp_path):
    from agent_py_agent.agent.observability import concurrency_metrics as counters

    first = _agent(tmp_path / 'home')
    second = _agent(tmp_path / 'home')
    other = _agent(tmp_path / 'home', owner='business-bob')
    elsewhere = _agent(tmp_path / 'other-home')
    a, b, foreign, remote = map(_provider, (first, second, other, elsewhere))
    scope = getattr(counters, 'owner_model_activity_scope', None)
    assert callable(scope)
    with scope(first):
        assert a()['active_model_calls'] == b()['active_model_calls'] == 1
        assert foreign()['active_model_calls'] == remote()['active_model_calls'] == 0
        with scope(second), scope(first), scope(elsewhere):
            assert a()['active_model_calls'] == b()['active_model_calls'] == 3
            assert remote()['active_model_calls'] == 1
        assert a()['active_model_calls'] == 1
    assert a()['active_model_calls'] == b()['active_model_calls'] == 0
    with pytest.raises(RuntimeError, match='synthetic failure'), scope(first):
        assert a()['active_model_calls'] == 1
        raise RuntimeError('synthetic failure')
    assert a()['active_model_calls'] == 0


# LLM: 失效绑定/PID错配必须未知；新解释器无父进程执行来源，不能借用idle0。
# 函数用途: 验证缺源、改绑和跨进程的失败关闭。
def test_missing_stale_and_different_process_sources_stay_unavailable(tmp_path, monkeypatch):
    from agent_py_agent.agent.observability import concurrency_metrics as counters

    agent = _agent(tmp_path / 'home')
    provider = _provider(agent)
    factory = counters.owner_model_activity_provider
    assert factory(tmp_path / 'missing', agent.home_paths.owner_id) is None
    assert factory(agent.home_paths.owner_home_dir, 'local/user/unrelated') is None
    original_paths = agent.home_paths
    agent.home_paths = replace(original_paths, owner_id='local/user/changed')
    assert provider() is None
    agent.home_paths = original_paths
    assert provider()['active_model_calls'] == 0
    with monkeypatch.context() as patch:
        original_pid = os.getpid()
        patch.setattr(counters.os, 'getpid', lambda: original_pid + 1)
        assert provider() is None
        assert factory(original_paths.owner_home_dir, original_paths.owner_id) is None
    # 新进程没有该 owner 的执行对象；不能把父进程的 idle 值冒充子进程事实。
    code = ('import json,sys; from agent_py_agent.agent.observability.concurrency_metrics '
            'import owner_model_activity_provider; '
            'print(json.dumps(owner_model_activity_provider(sys.argv[1],sys.argv[2]) is None))')
    child = subprocess.run([sys.executable, '-c', code, str(original_paths.owner_home_dir),
        original_paths.owner_id], cwd=Path(__file__).resolve().parents[2],
        text=True, capture_output=True, timeout=15, check=True)
    assert json.loads(child.stdout) is True


# LLM: 观察provider可长寿，但不能强引用执行者或让已回收来源保持就绪。
# 函数用途: 验证真实Agent回收后的旧provider失效。
def test_provider_does_not_keep_an_execution_agent_alive(tmp_path):
    agent = _agent(tmp_path / 'home')
    provider = _provider(agent)
    reference = weakref.ref(agent)
    del agent
    gc.collect()
    assert reference() is None
    assert provider() is None


# LLM: 所有旧成员已改绑时，新的实际执行者必须创建新来源；缓存的旧provider不能借它复活。
# 函数用途: 验证同一物理namespace重新初始化后的失效代次隔离。
def test_new_execution_source_does_not_revive_a_stale_provider(tmp_path):
    stale = _agent(tmp_path / 'home')
    old_provider = _provider(stale)
    old_paths = stale.home_paths
    stale.home_paths = replace(old_paths, owner_id='local/user/changed')
    assert old_provider() is None
    current = _agent(tmp_path / 'home')
    assert _provider(current)()['active_model_calls'] == 0
    assert old_provider() is None










class _BlockingUsageBackend(_UsageBackend):
    # LLM: 事件仅控制离线供应商阻塞，不修改模型账或占用计数。
    # 函数用途: 准备可释放的真实生成调用。
    def __init__(self, *, failure=False):
        super().__init__()
        self.entered, self.release = threading.Event(), threading.Event()
        self.failure = failure

    # LLM: 进入后由测试查询实际owner来源，退出仍交生产finally处理。
    # 函数用途: 保持一次物理生成在途，并可用明确异常结束。
    def generate(self, prompt, on_chunk=None, tools=None, tool_choice=None, messages=None,
                 on_thinking_delta=None, request_options=None):
        self.entered.set()
        assert self.release.wait(10), '测试未能释放离线 worker'
        if self.failure:
            raise RuntimeError('synthetic provider failure')
        return super().generate(prompt, on_chunk, tools, tool_choice, messages,
            on_thinking_delta, request_options)


# LLM: 捕获工作线程的原异常供主测试断言，不把线程结束当成成功。
# 函数用途: 在finally释放测试线程后核对完整结果。
def _capture(target, errors):
    try:
        target()
    except BaseException as error:
        errors.append(error)


# LLM: 辅助入口实际阻塞生成，成功和异常都由同一物理栈平衡。
# 函数用途: 验证辅助生成的owner活动接线。
@pytest.mark.parametrize('failure', [False, True])
def test_auxiliary_scope_tracks_only_the_actual_generate_worker(tmp_path, failure):
    from agent_py_agent.agent.conversation.auxiliary_model_call import (
        AuxiliaryModelCallRequest,
        generate_auxiliary_model_response,
    )
    agent = _agent(tmp_path / 'home')
    provider = _provider(agent)
    backend = _BlockingUsageBackend(failure=failure)
    agent.backend = backend
    request = AuxiliaryModelCallRequest(agent, '本地辅助请求', request_id='aux-request', run_id='aux-run')
    errors = []
    worker = threading.Thread(target=_capture, args=(lambda: generate_auxiliary_model_response(request), errors))
    worker.start()
    try:
        assert backend.entered.wait(5)
        assert provider()['active_model_calls'] == 1
    finally:
        backend.release.set()
        worker.join(10)
    assert not worker.is_alive()
    assert provider()['active_model_calls'] == 0
    if failure:
        assert len(errors) == 1 and isinstance(errors[0], RuntimeError)
    else:
        assert not errors


# LLM: 原有界调用使caller先终态，真实worker仍阻塞；必须保持1直到后者退出。
# 函数用途: 验证取消与超时不提前释放物理占用。
@pytest.mark.parametrize('terminal', ['cancelled', 'timed_out'])
def test_decision_terminal_caller_keeps_still_running_physical_worker_counted(tmp_path, terminal):
    from agent_py_agent.agent.backends.bounded_call import BoundedCallStillRunningError
    from agent_py_agent.agent.concurrency.interrupt import InterruptHandle
    from agent_py_agent.agent.conversation import decision_model_call as decision
    from agent_py_agent.tests.test_decision_model_call import _Backend, _params, _request, _result

    agent = _agent(tmp_path / 'home')
    provider = _provider(agent)
    entered, release = threading.Event(), threading.Event()
    handle, errors = InterruptHandle(), []

    # LLM: 仅替代离线决策供应商，所有准入、有界worker和ledger沿原生产入口。
    # 函数用途: 让caller终态与worker实际退出可独立观察。
    def operation(request, deadline):
        entered.set()
        assert release.wait(10), '测试未能释放决策 worker'
        return _result(request)

    backend = _Backend(operation)
    deadline = time.monotonic() + (1 if terminal == 'timed_out' else 5)
    caller = threading.Thread(target=_capture, args=(lambda: decision.invoke_decision_model_call(
        agent, _params(), _request(), backend, deadline=deadline,
        resource_key=('owner-resource-test', str(tmp_path)), interrupt_handle=handle), errors))
    caller.start()
    try:
        assert entered.wait(5)
        assert provider()['active_model_calls'] == 1
        if terminal == 'cancelled':
            handle.cancel()
        caller.join(3)
        assert not caller.is_alive() and len(errors) == 1
        expected = InterruptedError if terminal == 'cancelled' else BoundedCallStillRunningError
        assert isinstance(errors[0], expected)
        assert backend.threads[0].is_alive()
        record = agent._model_call_ledger.records()[0]
        assert record.status == ('failed' if terminal == 'cancelled' else 'timed_out')
        assert provider()['active_model_calls'] == 1
    finally:
        release.set()
        caller.join(5)
        for worker in backend.threads:
            worker.join(5)
    assert not caller.is_alive() and all(not worker.is_alive() for worker in backend.threads)
    assert provider()['active_model_calls'] == 0




# LLM: 用可控的原准入门检查三条实际入口，等待准入时不得计作物理在途。
# 函数用途: 防止owner scope被移到准入前或caller包装层。
@pytest.mark.parametrize('path', ['main', 'auxiliary', 'decision'])
def test_waiting_for_admission_is_not_counted_as_provider_activity(tmp_path, monkeypatch, path):
    from agent_py_agent.agent.conversation import decision_model_call as decision
    from agent_py_agent.agent.conversation.auxiliary_model_call import (
        AuxiliaryModelCallRequest,
        generate_auxiliary_model_response,
    )
    from agent_py_agent.agent.llm_scale import hot_path
    from agent_py_agent.tests.test_decision_model_call import _Backend, _params, _request, _result

    agent = _agent(tmp_path / 'home')
    provider = _provider(agent)
    admission_entered, allow_admission = threading.Event(), threading.Event()
    backend, errors = _BlockingUsageBackend(), []
    agent.backend = backend

    # LLM: 只替代准入等待，不直接操作owner计数，scope仍由生产worker进入。
    # 函数用途: 把准入前和供应商执行中的观察点拆开。
    @contextmanager
    def admission(*, optional=False, after_wait=None):
        admission_entered.set()
        assert allow_admission.wait(10), '测试未能释放准入等待'
        if after_wait is not None:
            after_wait()
        yield

    monkeypatch.setattr(hot_path, 'global_llm_admission_slot', admission)
    monkeypatch.setattr(decision, 'global_llm_admission_slot', admission)
    if path == 'main':
        target = partial(agent.run, '本地准入检查。', source='cli_run', save=False,
            request_id='admission-request', run_id='admission-run', task_id='admission-task')
    elif path == 'auxiliary':
        request = AuxiliaryModelCallRequest(agent, '本地准入检查', request_id='admission-request', run_id='admission-run')
        target = partial(generate_auxiliary_model_response, request)
    else:
        # LLM: 决策的等待发生在真实有界worker内，生成结果由原ledger收口。
        # 函数用途: 提供可观察进入和退出的离线决策调用。
        def operation(request, deadline):
            backend.entered.set()
            assert backend.release.wait(10), '测试未能释放决策生成'
            return _result(request)

        decision_backend = _Backend(operation)
        target = partial(decision.invoke_decision_model_call, agent, _params(), _request(), decision_backend,
            deadline=time.monotonic() + 5, resource_key=('admission-owner', str(tmp_path)))
    worker = threading.Thread(target=_capture, args=(target, errors))
    worker.start()
    try:
        assert admission_entered.wait(5)
        assert not backend.entered.is_set()
        assert provider()['active_model_calls'] == 0
        allow_admission.set()
        assert backend.entered.wait(5)
        assert provider()['active_model_calls'] == 1
    finally:
        allow_admission.set()
        backend.release.set()
        worker.join(10)
    assert not worker.is_alive() and not errors
    assert provider()['active_model_calls'] == 0
