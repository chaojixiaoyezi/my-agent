"""通知使用实际领取的同一租约，宿主发布真实主运行与尝试身份。"""
from agent_py_agent.agent.conversation.claim_execution_binding import current_claim_execution
from agent_py_agent.agent.conversation.host_notification_scope import notification_scope
from agent_py_agent.tests.test_host_notification_scope import notification_case as notification_case


def test_notification_publishes_attempt_to_original_claim(notification_case):
    case, request = notification_case
    original = current_claim_execution()
    with notification_scope(case.agent, request) as turn:
        assert current_claim_execution() is original
        row = case.store.claims.load(request.thread_id, claim_scope_id=original.claim_scope_id)
        authority = row["runtime_authority"]
        assert row["claim_id"] == authority["claim_id"] == original.claim_id
        assert authority["invocation_run_id"] == turn.params.request_id
        assert authority["attempt_id"] == turn.params.attempt_id
        assert row["status"] == "running"
