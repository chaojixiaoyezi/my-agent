"""V06-07 回归：退休前的人工审批义务必须真的被读到，未知覆盖不得放行退休。

修复点（agent/conversation/background_team_lifecycle.py）：
- 审批读口 `list_pending_agent_tool_approvals` 只接受 root_task_id，原实现多传 thread_id 触发 TypeError；
- 原实现 deadline=0 让预算扫描直接跳过，等于从不查审批；
- 原实现 `except Exception: pass` 把读失败当成"没有审批"，于是 retiring 错误地变成 retired。

本测试使用真实会话任务目录、分页和版本核对，替换其余宿主读口与审批读口。
identity_outstanding 与 _reconcile_background_identity_locked 原样执行。
"""
import inspect
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import agent_tool_approval
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.conversation.session_tasks import SessionTaskStore
from agent_py_agent.agent.conversation.store_layout import ConversationStorage


def _host(root, *, active_roots=()):
    thread = ConversationThread(thread_id='worker', owner_id='local/test',
        canonical_user_id='local/test', metadata={'background_agent': {
            'agent_id': 'worker', 'managed_by_thread_id': 'controller',
            'space_id': None, 'project_ref': None, 'identity_state': 'retiring',
            'after_task': 'reuse', 'identity_revision': 1}})

    class Threads:
        current = thread

        def require(self, _thread_id):
            return self.current

        def update_atomic(self, _thread_id, update):
            self.current = update(self.current)
            return self.current

    links = [SimpleNamespace(thread_id='worker', task_id=root) for root in active_roots]
    store = SimpleNamespace(
        threads=Threads(),
        session_tasks=SessionTaskStore(ConversationStorage(root)),
        tasks=SimpleNamespace(active_report=lambda _tid: (list(links), [])),
        claims=SimpleNamespace(load_report=lambda _tid: ({}, None)),
        wakes=SimpleNamespace(pending_report=lambda **kw: ([], [])),
        progress=SimpleNamespace(list_report=lambda **kw: ([], [])),
        guidance=SimpleNamespace(pending_report=lambda *args, **kw: ([], [])),
    )
    return SimpleNamespace(conversation_store=store,
        business_spaces_catalog=SimpleNamespace(_read=lambda: {'subscriptions': {}}))


def _patch_reader(monkeypatch, *, rows=(), error=None, complete=True, seen=None):
    def reader(*args, **kwargs):
        if seen is not None:
            seen.append(kwargs)
        progress = kwargs.get('scan_progress')
        if isinstance(progress, dict):
            progress['entries'] = len(rows)
            if complete:
                progress['complete'] = True
        if error is not None:
            raise error
        return list(rows), complete

    monkeypatch.setattr(agent_tool_approval, 'list_pending_agent_tool_approvals_report', reader)


def test_reader_signature_has_no_thread_id():
    # 读口合同：只有 root_task_id；再传 thread_id 会 TypeError，不能靠吞异常掩盖。
    for fn in (
        agent_tool_approval.list_pending_agent_tool_approvals,
        agent_tool_approval.list_pending_agent_tool_approvals_report,
    ):
        params = inspect.signature(fn).parameters
        assert 'root_task_id' in params and 'thread_id' not in params
