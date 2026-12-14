"""直接执行目标（use_llm=false）在 delivery={mode:origin, reply_policy:explicit} 下：干净轮次是内部成功（不是
delivery_status=failed），失败轮次真的通知原会话。TUI（local 来源）与飞书来源会话各跑一遍。"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests import test_plan_w8_schedule_target as w8

EXPLICIT = {"mode": "origin", "reply_policy": "explicit"}
FAILING_SCRIPT = 'import sys\nsys.stderr.write("upstream host down\\n")\nsys.exit(3)'


@pytest.fixture
def asset_case(monkeypatch, origin_channel):
    # 飞书私聊用自己的普通用户空间；不把未绑定的飞书身份当成 local/main 的管理员。
    if origin_channel == "feishu":
        monkeypatch.setattr(w8, "_agent", lambda path: SimpleAgent(AgentConfig(
            model_backend="echo", my_agent_home=str(path / "home"), my_agent_owner_provider="feishu",
            my_agent_owner_kind="user", my_agent_owner_id="synthetic", enable_plugins=False), path))
    return w8.asset_case


def _round(case):
    case.agent.delivery_service.status = "sent"
    case.agent.scheduler_service.enqueue_ready_runs(now=1000)
    case.scheduler.tick(now=1001)
    case.scheduler.tick(now=1002)
    history, errors = case.agent.scheduler_repository.history()
    assert errors == [] and len(history) == 1, history
    return history[0]


@pytest.mark.parametrize("origin_channel", ["local", "feishu"])
def test_clean_direct_round_with_explicit_policy_is_internal_success(tmp_path, origin_channel, asset_case):
    case = asset_case(tmp_path, "script", origin_channel=origin_channel, delivery=dict(EXPLICIT))
    row = _round(case)
    assert row["status"] == "done", row
    assert row["delivery_status"] == "suppressed", row
    assert row["error_code"] == ""
    assert case.agent.delivery_service.attempts == []


@pytest.mark.parametrize("origin_channel", ["local", "feishu"])
def test_failed_direct_round_with_explicit_policy_notifies(tmp_path, origin_channel, asset_case):
    # 脚本只读（只写 stderr）：按 effects 声明，失败是确定失败；未声明的脚本失败会另有一条"结果未确认"裁决提醒。
    case = asset_case(tmp_path, "script", origin_channel=origin_channel, delivery=dict(EXPLICIT), script_code=FAILING_SCRIPT,
                      script_effects="read_only")
    row = _round(case)
    assert row["status"] == "failed", row
    # 失败必须对外：不能再被显式回执合同挡成 failed 而一条消息都没有。MN P-1 起由监控的首次失败提醒告知（人话、带原因，
    #   同因后续轮次不再逐轮贴原始回执），本轮结果按内部收口（suppressed）。
    assert row["delivery_status"] == "suppressed", row
    attempts = case.agent.delivery_service.attempts
    assert len(attempts) == 1, attempts
    assert attempts[0][0].channel == origin_channel and attempts[0][1].content.startswith("监控「")
    assert "upstream host down" in attempts[0][1].content and '{"' not in attempts[0][1].content
