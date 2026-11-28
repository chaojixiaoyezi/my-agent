"""直接出站入口读取当前 owner 策略，原调用和持久规则仍有自己的授权上界。"""

import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts.remote_push_service import RemotePushError
from agent_py_agent.agent.ingestion.watch_tool import _source_network_allowed
from agent_py_agent.agent.scheduler.source_authorization import (
    SourceAuthorityDenied,
    personal_source_revalidator,
)
from agent_py_agent.agent.tooling.remote_agent_push_tool import assert_push_network
from agent_py_agent.agent.user_space.feishu_oauth import FeishuOAuthError, _assert_network
from agent_py_agent.agent.user_space.owner_policy import resolve_effective_owner_policy
from agent_py_agent.tests.test_r10_feishu_personal_event_sources import case as case


def test_direct_consumers_follow_hot_owner_while_preserving_frozen_grants(case):
    actor = "ou_a"
    agent = case.agents[actor]
    path = agent.home_paths.owner_permissions_json
    policy = json.loads(path.read_text())

    def set_network(enabled):
        policy["network"]["enabled"] = enabled
        path.write_text(json.dumps(policy), encoding="utf-8")

    set_network(False)
    root_policy = resolve_effective_owner_policy(agent.home_paths)
    root = SimpleNamespace(home_paths=agent.home_paths, owner_policy=root_policy, config=agent.config)
    child = SimpleNamespace(home_paths=agent.home_paths, config=agent.config,
                            owner_policy=resolve_effective_owner_policy(agent.home_paths, parent_policy=root_policy))
    job = case.jobs[actor]
    repository = agent.scheduler_repository
    generation = job["event_source_state"][""]["generation"]
    source = job["schedule"]["source"]
    root_rule = personal_source_revalidator(root, repository, job, "", generation, source)
    child_rule = personal_source_revalidator(child, repository, job, "", generation, source)

    def assert_denied(caller, rule):
        with pytest.raises(RemotePushError, match="REMOTE_AGENT_PUSH_NETWORK_DISABLED"):
            assert_push_network(caller, None)
        with pytest.raises(FeishuOAuthError) as error:
            _assert_network(caller)
        assert error.value.reason_code == "NETWORK_DISABLED"
        assert not _source_network_allowed(SimpleNamespace(agent=caller), None)
        with pytest.raises(SourceAuthorityDenied, match="EVENT_SOURCE_NETWORK_REVOKED"):
            rule()

    assert_denied(root, root_rule)
    set_network(True)
    assert_push_network(root, None)
    _assert_network(root)
    root_rule()
    assert _source_network_allowed(SimpleNamespace(agent=root), None)
    assert_denied(child, child_rule)
    with pytest.raises(RemotePushError, match="REMOTE_AGENT_PUSH_NETWORK_DISABLED"):
        assert_push_network(root, SimpleNamespace(execution_permission_context={"network_enabled": False}))
    with pytest.raises(FeishuOAuthError) as error:
        _assert_network(root, invocation_mode="disabled")
    assert error.value.reason_code == "NETWORK_DISABLED"
    assert not _source_network_allowed(None, SimpleNamespace(agent=root, network_enabled=False))
    with pytest.raises(SourceAuthorityDenied, match="EVENT_SOURCE_RULE_RETIRED"):
        personal_source_revalidator(root, repository, job, "", generation + 1, source)()
    set_network(False)
    assert_denied(root, root_rule)


def test_managed_consumers_require_owner_identity_even_without_a_policy():
    orphan = SimpleNamespace(config=SimpleNamespace())
    with pytest.raises(RemotePushError, match="REMOTE_AGENT_PUSH_NETWORK_DISABLED"):
        assert_push_network(orphan, None)
    with pytest.raises(FeishuOAuthError) as error:
        _assert_network(orphan)
    assert error.value.reason_code == "NETWORK_DISABLED"
    job = {"job_id": "synthetic", "status": "active", "creator": {"channel": "feishu", "actor_id": "actor"}}
    repository = SimpleNamespace(get_job=lambda _job_id: job)
    with pytest.raises(SourceAuthorityDenied, match="EVENT_SOURCE_NETWORK_REVOKED"):
        personal_source_revalidator(orphan, repository, job, "", 1, {"subscriber_actor_id": "actor"})()
    assert _source_network_allowed(SimpleNamespace(agent=orphan), None)
