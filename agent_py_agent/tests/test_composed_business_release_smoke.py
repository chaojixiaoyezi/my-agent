"""带原业务上下文的旧任务收口仍须原链接完成，不因结果正常就提前结案。"""
from __future__ import annotations

from types import SimpleNamespace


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
