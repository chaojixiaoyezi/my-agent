"""监控先跑脚本：没打印安静结束，不叫模型；有输出或出错才交给模型；重启后不重跑脚本。"""
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.scheduler import execution, pre_script
from agent_py_agent.agent.scheduler.execution import with_scheduled_work
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.agent.scheduler.schedule import ScheduleValidationError
from agent_py_agent.tests.test_pp1118_w7b_failure_investigation import (
    _claim,
    _ScheduledDeps,
    _setup_service,
)


def _create(repository, **fields):
    job, _ = repository.create_job(SchedulerJobCreateRequest(
        name="alert patrol", prompt="判定告警真假，真的通知我", thread_id="thread-1",
        schedule={"kind": "every", "every_seconds": 600, "anchor_at": 1000.0}, now=1000.0, **fields))
    return job


def _round(tmp_path, monkeypatch, observation, *, seed=None):
    from agent_py_agent.agent.conversation import required_user_action

    _workspace, _store, repository, service, agent = _setup_service(tmp_path)
    agent.home_paths = SimpleNamespace(owner_id=repository.owner["id"], owner_home_dir=tmp_path / "owner")
    job = _create(repository, pre_script="alert_pull", pre_script_inputs={"limit": 50})
    run = repository.reserve_manual_run(job["job_id"], now=1010.0)
    claim = _claim(repository, run["run_id"], now=1011.0)
    if seed is not None:
        repository.record_pre_script(claim.run_id, claim.claim_id, seed)
        claim = SimpleNamespace(run_id=claim.run_id, claim_id=claim.claim_id,
                                run=repository.get_active_run(claim.run_id))
    calls = {"observe": 0, "model": [], "finished": []}
    original_finish = service.finish

    def finish(*args, **kwargs):
        terminal = original_finish(*args, **kwargs)
        calls["finished"].append(terminal)
        return terminal

    monkeypatch.setattr(service, "finish", finish)

    def observe(*_args, **_kwargs):
        calls["observe"] += 1
        return observation

    monkeypatch.setattr(execution, "observe_pre_script", observe)
    monkeypatch.setattr(execution, "scheduled_direct_model_scope", lambda *_a, **_k: nullcontext())
    monkeypatch.setattr(required_user_action, "required_notice", lambda *_: None)
    deps = _ScheduledDeps(run_once=lambda kwargs: calls["model"].append(kwargs), terminal_task=lambda _: False)
    scheduled = with_scheduled_work(deps, agent, service, claim, SimpleNamespace(wake_signal_id="wake-1"), now=1012.0)
    wake = {"wake_signal_id": "wake-1", "metadata": {"scheduler_prompt": "判定告警真假，真的通知我"}}
    scheduled.run_once({"thread_id": run["thread_id"], "task_id": run["run_id"], "reason": "scheduled_job_due",
                        "wake_signal": wake})
    return repository, claim, calls


def _prompt(calls):
    return calls["model"][0]["wake_signal"]["metadata"]["scheduler_prompt"]


def test_quiet_pre_script_ends_round_without_model(tmp_path, monkeypatch):
    repository, claim, calls = _round(tmp_path, monkeypatch, pre_script.observation_from_result(
        True, {"ok": True, "exit_code": 0, "stdout": "", "stderr": ""}))
    assert calls["observe"] == 1
    assert calls["model"] == []
    assert repository.get_active_run(claim.run_id) is None
    terminal = calls["finished"][-1]
    assert terminal["status"] == "done"
    assert terminal["delivery_status"] == "suppressed"
    assert terminal["delivery_reason"] == "pre_script_quiet"
    assert int(terminal.get("model_call_count") or 0) == 0


def test_output_goes_to_the_model_with_the_monitor_paragraph(tmp_path, monkeypatch):
    _repository, _claim_row, calls = _round(tmp_path, monkeypatch, pre_script.observation_from_result(
        True, {"ok": True, "exit_code": 0, "stdout": "新告警 4 条待判定"}))
    assert len(calls["model"]) == 1
    prompt = _prompt(calls)
    assert prompt.startswith("判定告警真假，真的通知我")
    assert "[先跑脚本 alert_pull 的结果]" in prompt
    assert "新告警 4 条待判定" in prompt
    assert "请按上面监控的说明处理" in prompt


def test_failure_asks_the_model_to_diagnose(tmp_path, monkeypatch):
    _repository, _claim_row, calls = _round(tmp_path, monkeypatch, pre_script.observation_from_result(
        False, {"ok": False, "error_code": "CREDENTIAL_MISSING", "error_message": "凭据缺失：https://b.example 没有可用的卡片凭据"}))
    prompt = _prompt(calls)
    assert "CREDENTIAL_MISSING" in prompt and "https://b.example" in prompt
    assert "脚本出错了" in prompt


def test_restart_after_started_never_reruns_the_script(tmp_path, monkeypatch):
    repository, claim, calls = _round(tmp_path, monkeypatch, {"status": "quiet"},
                                      seed={"status": "started", "observed_at": 1011.5})
    assert calls["observe"] == 0
    assert "中途中断，结果未知" in _prompt(calls)
    assert repository.get_active_run(claim.run_id)["pre_script_observation"]["status"] == "interrupted"


def test_only_an_explicit_clean_exit_without_output_is_quiet():
    first = pre_script.observation_from_result(True, {"ok": True, "exit_code": 0, "stdout": "x"})
    assert first["status"] == "output"
    assert pre_script.observation_from_result(True, {"ok": True, "exit_code": 3, "stdout": ""})["status"] == "failed"
    assert pre_script.observation_from_result(True, "not json")["status"] == "output"
    assert pre_script.observation_from_result(True, {"ok": True, "stdout": ""})["status"] == "output"
    assert pre_script.observation_from_result(True, {"ok": True, "exit_code": 0, "stdout_preview": "",
                                                     "output_data": {}})["status"] == "quiet"
    assert pre_script.observation_from_result(True, {"ok": True, "exit_code": 0, "stdout_preview": "",
                                                     "output_data": {"n": 2}})["status"] == "output"


def test_pre_script_storage_create_update_and_clear(tmp_path):
    _workspace, _store, repository, _service, _agent = _setup_service(tmp_path)
    job = _create(repository, pre_script="alert_pull")
    assert job["pre_script"] == "alert_pull" and job["pre_script_inputs"] == {}
    updated = repository.update_job(job["job_id"], patch={"pre_script_inputs": {"limit": 5}},
                                    expected_version=job["version"], now=1001.0)
    assert updated["pre_script"] == "alert_pull" and updated["pre_script_inputs"] == {"limit": 5}
    assert updated["definition_generation"] != job["definition_generation"]
    cleared = repository.update_job(job["job_id"], patch={"pre_script": ""}, expected_version=updated["version"], now=1002.0)
    assert cleared["pre_script"] is None
    run = repository.reserve_manual_run(job["job_id"], now=1010.0)
    assert "pre_script" not in run


@pytest.mark.parametrize("inputs", [[1, 2], "text", {"x": "y" * 9000}])
def test_bad_pre_script_inputs_are_refused_with_a_reason(tmp_path, inputs):
    _workspace, _store, repository, _service, _agent = _setup_service(tmp_path)
    with pytest.raises(ScheduleValidationError, match="pre_script_inputs"):
        _create(repository, pre_script="alert_pull", pre_script_inputs=inputs)


def test_monitor_pool_full_closes_the_round_as_skipped_without_model(tmp_path, monkeypatch):
    repository, claim, calls = _round(tmp_path, monkeypatch, {"status": "skipped", "error_code": "SCHEDULER_MONITOR_POOL_FULL"})
    assert calls["model"] == []
    assert calls["finished"][-1]["status"] == "skipped"


def test_prestart_refusal_explains_owner_action_without_repair(tmp_path, monkeypatch):
    _, _, calls = _round(tmp_path, monkeypatch, pre_script.observation_from_result(
        False, {"started": False, "error_code": "CREDENTIAL_NOT_AUTHORIZED", "error_message": "原卡已撤销"}))
    prompt = _prompt(calls)
    assert "脚本未运行" in prompt and "CREDENTIAL_NOT_AUTHORIZED" in prompt and "原卡已撤销" in prompt
    assert "重新绑定" in prompt and "scripts save" not in prompt and "脚本出错了" not in prompt
