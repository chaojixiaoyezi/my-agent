# 模块用途: G5a-R1/R2（MSG-022）回归。R1：暂停运行在范围移出/未分配或业务空间归档后，原生 workflow_runs.resume 在任何控制写入
#   与副作用前被拒且运行记录不变；范围恢复后同一运行可再续跑；撤销后取消仍可收口；运行中途撤销使后续步骤在副作用前被拒、
#   脚本不执行。R2：原生服务缓存按工作流端口稳定来源失效（无端口→显式覆盖、切换显式、缺一显式、清空）。只用 tmp 隔离 home；
#   空间归档的阻塞端口原生未接线（G4），测试只供空阻塞列表让真实归档转换运行。
#   R1补（MSG-027）：旧二参可调用上下文端口创建的运行同样以当前Actor复核冻结空间归档与项目撤销。
#   R3（MSG-027）：非allow策略（skip_if_running/queue）的续跑在撤销后于真实dispatcher首次claim绑定/排队写入前被拒，
#   运行账本与claim/队列字节不变且无瞬时写；有效对照经同一真实dispatcher建claim或排队后真实执行，排队/跳过准入
#   回执如实投影为202 accepted / 未开始拒绝 / blocked（原把准入字典当运行记录读而断连）。
#   FLAG-8（MSG-036/MSG-037/MSG-039）：排队或执行中的同键续跑与同键新运行重放沿用原准入身份（同回执、不增票据/等待线程、
#   零写入，原生入口不与活回调死锁），同键不同意图/修订在写入前幂等冲突（409未开始），同暂停运行异键竞争控制返回503未开始；
#   结清、取消或失败后均如实投影耐久终态且零写入。
from __future__ import annotations

import json
import threading
import time
from contextvars import copy_context
from pathlib import Path

import pytest

from agent_py_agent.agent.workflows import concurrency_policy
from agent_py_agent.agent.workflows import run_store as workflow_run_store
from agent_py_agent.tests.test_business_v12_background_scheduling import (  # noqa: F401 - pytest fixture
    call,
    native,
    ok,
)


# LLM: 两个空间都经原生spaces.create真实创建，不伪造空间记录。
# 函数用途: 创建一对测试空间（原空间与移出用空间）并返回其ID。
def _spaces(native, prefix):  # noqa: F811
    space = ok(native, 'spaces.create', {'name': prefix + '-a'}, idempotency_key=prefix + '-space-create-a')['space_id']
    other = ok(native, 'spaces.create', {'name': prefix + '-b'}, idempotency_key=prefix + '-space-create-b')['space_id']
    return space, other


# LLM: 范围变更走原生workflows.scope.set并带当前范围修订（CAS），不直写工作流存储。
# 函数用途: 以当前范围修订把工作流范围整体替换为给定范围。
def _set_scope(native, name, scope, key):  # noqa: F811
    revision = ok(native, 'workflows.get', {'workflow_ref': name})['workflow']['scope_revision']
    ok(native, 'workflows.scope.set', {'workflow_ref': name, 'scope': scope}, idempotency_key=key,
       expected_revision=revision)


# LLM: 间谍只记录并原样调用真实写口，不改变行为；证明拒绝或重放前后连瞬时写也没有。
# 函数用途: 经原生入口续跑一次，返回HTTP状态、回执与期间发生的账本/claim/队列写入。
def _resume_recording_writes(native, run_id, key, revision, *, params=None):  # noqa: F811
    """只记录并原样调用真实运行账本写口与claim/排队写口（不替换dispatcher），证明拒绝前连瞬时写也没有。"""
    writes = []
    request = {'workflow_run_id': run_id} if params is None else params
    with pytest.MonkeyPatch.context() as patch:
        for module, name in ((workflow_run_store, '_write_json'), (concurrency_policy, '_create_claim'),
                             (concurrency_policy, '_write_queue'), (concurrency_policy, '_unlink_same')):
            real = getattr(module, name)

            # LLM: 记录写口调用名并透传到原写口实现。
            # 函数用途: 在测试窗口内捕获所有账本与并发原语写动作。
            def spy(*args, _real=real, _name=name, **kwargs):
                writes.append(_name)
                return _real(*args, **kwargs)
            patch.setattr(module, name, spy)
        status, payload = call(native, 'workflow_runs.resume', request, idempotency_key=key,
                               expected_revision=revision)
    return status, payload, writes


# LLM: 只读原队列格式，不消费或改写票据；用于证明重放不增排队位。
# 函数用途: 返回本Owner全部工作流并发队列中的持久票据。
def _queue_tickets(agent):
    root = Path(agent.home_paths.owner_home_dir) / 'data' / 'workflow_concurrency'
    return [entry for path in sorted(root.glob('*/queue.json')) for entry in json.loads(path.read_text())['entries']]


# LLM: 等待线程按票据nonce命名；集合包含关系证明重放不新建等待线程。
# 函数用途: 返回当前存活的工作流排队等待线程标识集合。
def _queue_workers():
    return {thread.ident for thread in threading.enumerate() if thread.name.startswith('workflow-queue-')}


def _sample_native_run(store, run_id):
    # 检查器只读已稳定发表的版本，避开工作线程在同一运行锁内迁移 SQLite 的窗口。
    try:
        with store.execution_lock(run_id):
            return store.load_run(run_id)
    except workflow_run_store._RunBusy:
        return None


def test_repeat_successor_registration_preserves_takeover_wake(tmp_path, monkeypatch):
    arbiter = concurrency_policy._AssetQueueArbiter()
    # 由测试依次消费真实 ready 槽，不启动异步循环抢读本次探测。
    monkeypatch.setattr(arbiter, '_serve', lambda: None)
    scope = concurrency_policy._scope(tmp_path, 'workflow', 'cold-wire-flow', 'following')
    successor = concurrency_policy._QueuedCall({'nonce': 'following'}, copy_context(), lambda: None)
    duplicate = concurrency_policy._QueuedCall(dict(successor.ticket), copy_context(), lambda: None)
    predecessor = concurrency_policy._QueuedCall({'nonce': 'original'}, copy_context(), lambda: None)

    arbiter.add(scope, successor)
    assert scope in arbiter._ready
    assert arbiter._next() == scope
    takeover = time.monotonic() + arbiter._takeover_interval
    with arbiter._changed:
        arbiter._due[scope] = takeover
    arbiter.add(scope, duplicate)
    assert arbiter._tickets[scope]['following'] is successor
    assert arbiter._due.get(scope) == takeover and scope not in arbiter._ready

    arbiter.add(scope, predecessor)
    assert scope in arbiter._ready and scope not in arbiter._due
    assert arbiter._next() == scope
    assert arbiter._tickets[scope] == {'following': successor, 'original': predecessor}
