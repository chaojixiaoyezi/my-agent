"""总控事实只从持久线程取得，默认目录只增加一个业务动作。"""
from types import SimpleNamespace

from agent_py_agent.agent.conversation.background_context import tool_policy_request
from agent_py_agent.agent.conversation.background_tool_policy import (
    BackgroundToolPolicyRequest,
    background_allowed_tools,
)
from agent_py_agent.agent.conversation.models import SESSION_TASK_WAKE_REASON


def test_configured_replacement_and_scheduled_profile_do_not_gain_create():
    config = SimpleNamespace(background_main_agent_allowed_tools=['read_file'])
    assert background_allowed_tools(request=BackgroundToolPolicyRequest(
        reason=SESSION_TASK_WAKE_REASON, business_controller=True, config=config)) == ['read_file']
    assert 'business_execution:background_agents.create' not in background_allowed_tools(
        request=BackgroundToolPolicyRequest(reason='scheduled_job_due', business_controller=True))




from agent_py_agent.tests.test_mega_business_api_actions import background_http  # noqa: E402

_FIXTURES = (background_http,)
