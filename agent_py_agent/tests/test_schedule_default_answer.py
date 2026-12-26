"""只在新监控默认留档时明确提醒，并能原样提交回执里的更新。"""
import json

import pytest

from agent_py_agent.agent.scheduler.tool import ScheduleTool, _settings_summary
from agent_py_agent.agent.tooling.input_schema import validate_tool_input
from agent_py_agent.tests.test_schedule_minimal_tool import _agent_for_owner


@pytest.mark.parametrize(("provider", "kind", "owner", "default", "explicit", "expected", "warn"), [
    ("feishu", "user", "ou_synth_1", "local", None, "local", True),
    ("feishu", "user", "ou_synth_1", "local", "local", "local", False),
    ("feishu", "user", "ou_synth_1", "local", "origin", "origin", False),
    ("feishu", "user", "ou_synth_1", "origin", None, "origin", False),
    ("local", "main", "main", "local", None, "origin", False),
])
def test_new_monitor_default_notice(tmp_path, provider, kind, owner, default, explicit, expected, warn):
    agent, _, repository, _, _ = _agent_for_owner(tmp_path, provider, kind, owner)
    agent.config.scheduler_im_default_delivery_mode = default
    tool = ScheduleTool(agent)
    params = {"action": "create", "name": "队列巡检", "description": "每十分钟检查队列",
              "prompt": "检查队列", "schedule_kind": "every", "every_seconds": 600}
    if explicit:
        params["delivery"] = {"mode": explicit}
    result = tool.execute(params)
    assert result.ok, result.output
    answer = json.loads(result.output)
    job_id = answer["job"]["job_id"]
    assert repository.get_job(job_id)["delivery"]["mode"] == expected
    notice = "普通结果只留档，不会发回当前聊天。"
    assert (notice in result.output.splitlines()[0]) is warn
    if not warn:
        assert "next_call" not in answer
        return
    assert next(iter(answer)) == "hint"
    assert answer["hint"].startswith(notice) and "必须告诉用户" in answer["hint"]
    assert result.output.count(notice) == 1 and "settings_summary" in answer["hint"]
    assert answer["settings_summary"] == _settings_summary(agent, repository.get_job(job_id))
    assert result.result_envelope["settings_summary"] == answer["settings_summary"]
    replay = json.loads(tool.execute(params).output)
    assert replay["deduplicated"] and "next_call" not in replay
    call = answer["next_call"]
    assert call == {"action": "update", "job_id": job_id, "delivery": {"mode": "origin"}}
    assert validate_tool_input(call, tool.model_spec.input_schema).ok
    updated = tool.execute(call)
    assert updated.ok, updated.output
    assert repository.get_job(job_id)["delivery"]["mode"] == "origin"
    assert notice not in updated.output


@pytest.mark.parametrize("explicit", [False, True])
def test_local_result_does_not_silence_requested_notifications(tmp_path, monkeypatch, explicit):
    from types import SimpleNamespace

    from agent_py_agent.agent.adapter import feishu_people
    from agent_py_agent.agent.scheduler.delivery_extras import extras_text

    agent, _, repository, _, _ = _agent_for_owner(tmp_path, "feishu", "user", "ou_synth_1")
    agent.config.scheduler_im_default_delivery_mode = "local"
    agent.delivery_service = SimpleNamespace(registry=SimpleNamespace(
        capabilities_for=lambda channel: SimpleNamespace(urgent=("app",))))
    person = feishu_people.Person("union_private", "值班甲", "directory")
    monkeypatch.setattr(feishu_people, "notify_access", lambda agent: (True, ""))
    monkeypatch.setattr(feishu_people, "resolve_people", lambda agent, refs: feishu_people.PeopleResolution((person,)))
    delivery = {"notify": {"people": ["值班甲"], "urgent": ["app"]}}
    if explicit:
        delivery["mode"] = "local"
    result = ScheduleTool(agent).execute({
        "action": "create", "name": "队列巡检", "description": "检查队列并另行提醒值班人",
        "prompt": "检查队列", "schedule_kind": "every", "every_seconds": 600, "delivery": delivery,
    })
    assert result.ok, result.output
    data = json.loads(result.output)
    job = repository.get_job(data["job"]["job_id"])
    saved = extras_text(job)
    assert job["delivery"]["mode"] == "local" and "值班甲" in saved
    assert saved in data["settings_summary"] and "union_private" not in result.output
    if not explicit:
        assert data["hint"].startswith("普通结果只留档，不会发回当前聊天")
        summary = _settings_summary(agent, job)
        assert result.output.count(summary) == 1
        assert saved not in data["hint"] and data["job"]["notice_summary"] == saved
        assert "settings_summary" in data["hint"] and "必须告诉用户" in data["hint"]
        assert data["settings_summary"] == result.result_envelope["settings_summary"] == summary
    assert "不会发消息" not in result.output
    assert "next_call" not in data and "delivery.mode=origin" not in result.output
