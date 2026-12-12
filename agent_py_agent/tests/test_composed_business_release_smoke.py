from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from agent_py_agent.cli.space_commands import BusinessClient

from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.backends.base import EchoBackend
from agent_py_agent.agent.conversation import FakeDeliveryService
from agent_py_agent.cli.chat_client_context import (
    _gateway_request_identity,
    owner_identity_from_config,
)
from agent_py_agent.tests.test_business_v12_background_scheduling import native
from agent_py_agent.tests.test_mega_business_api_actions import native_request

_FIXTURES = (native,)
class _Wire:
    """只使用原凭据和真实Client/Server，保留原请求/响应以便失败定位。"""

    def __init__(self, native):
        self.native, self.receipts = native, []
        self.identity = _gateway_request_identity(owner_identity_from_config(native[1].config))
        self.client = BusinessClient(self.transport)

    def raw(self, method, path, data=None, **headers):
        return native_request(self.native, method, path, data, user=self.identity['user_id'],
            headers={'X-Channel': self.identity['channel'], **headers})

    def transport(self, path, payload, *, timeout):
        status, _, raw = self.raw('POST', path, payload)
        receipt = json.loads(raw)
        self.receipts.append({'request': payload, 'status': status, 'receipt': receipt})
        return status, receipt

    def call(self, action, params=None, **options):
        receipt = self.client.send(self.client.prepare(action, params or {}, **options))
        assert receipt['ok'], (action, receipt)
        return receipt['data']


def test_managed_order_closeout_requires_original_link_completion(monkeypatch):
    from agent_py_agent.agent.conversation import session_task_report

    closed = []
    task = SimpleNamespace(task_id='original-order', target_thread_id='controller', metadata={'business_context':{}})
    monkeypatch.setattr(session_task_report, 'task_for_turn', lambda *_a: task)
    tasks = SimpleNamespace(advance=lambda *_a: closed.append(True))
    for status, error, expected in [('active', None, False), (None, None, False),
                                    ('completed', ValueError('unreadable'), False), ('completed', None, True)]:
        def link_report(thread_id, task_id):
            assert (thread_id, task_id) == ('controller', 'original-order')
            return (SimpleNamespace(status=status) if status is not None else None), error
        agent = SimpleNamespace(conversation_store=SimpleNamespace(session_tasks=tasks, tasks=SimpleNamespace(link_report=link_report)))
        before = len(closed)
        session_task_report.finish_task_for_turn(agent, 'original-turn', session_task_report.TaskTurnOutcome(ok=True))
        assert (len(closed) == before + 1) is expected
    task.metadata = {}
    session_task_report.finish_task_for_turn(agent, 'original-turn', session_task_report.TaskTurnOutcome(ok=True))
    assert len(closed) == 2
