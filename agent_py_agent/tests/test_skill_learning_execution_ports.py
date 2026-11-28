# 假供应商只控制返回结果，候选服务保留实际错误类型与学习请求。
# 模块用途: 验证学习消费精确FIFO，未知保留原请求，撤权后不能落草稿/终账或删除源。

import pytest

from agent_py_agent.agent.backends.bounded_call import BoundedCallExitUnconfirmedError
from agent_py_agent.agent.capability.skill_learning import SkillLearningService
from agent_py_agent.agent.capability.skill_learning_proposals import list_learning_proposals
from agent_py_agent.agent.common.owner_write_errors import ToolWriteContextUnavailable
from agent_py_agent.tests.test_skill_learning import NAME, _ctx, _output, _runtime


# LLM: 显式换回产品Service，旧publisher测试的人工确认子类不参与本片验收。
# 函数用途: 准备隔离正式候选服务，不自动批准任何输出。
def learning_case(tmp_path):
    context = _runtime(tmp_path, _output())
    service = SkillLearningService(context.store, context.service.settings, context.service.runtime)
    assert service.enqueue_from_finalize(_ctx()) == "queued"
    return context, service


def test_expected_fifo_mismatch_does_not_touch_neighbor(tmp_path):
    context, service = learning_case(tmp_path)
    [path] = context.store.pending_requests()
    before = path.read_bytes()
    result = service.run_pending(expected_request_path=path.with_name("another.json"))
    assert result.status == "busy" and len(context.backend.prompts) == 0
    assert path.read_bytes() == before
    assert not context.store.registry_path.exists() and not context.store.ledger_path.exists()
    assert list_learning_proposals(context.store) == []


def test_expected_fifo_creates_only_main_proposal(tmp_path):
    context, service = learning_case(tmp_path)
    [path] = context.store.pending_requests()
    result = service.run_pending(expected_request_path=path)
    assert result.status == "proposed" and len(context.backend.prompts) == 1
    assert len(list_learning_proposals(context.store)) == 1
    assert not context.store.skill_path(NAME).exists()


@pytest.mark.parametrize("stage", ["model", "snapshot"])
@pytest.mark.parametrize("kind", ["tool", "bounded"])
def test_actual_unknown_never_rewrites_attempt_or_finishes_learning(tmp_path, monkeypatch, stage, kind):
    context, service = learning_case(tmp_path)
    [path] = context.store.pending_requests()
    error = {
        "tool": ToolWriteContextUnavailable("original claim missing"),
        "bounded": BoundedCallExitUnconfirmedError("call-a", "worker_exit_unconfirmed"),
    }[kind]

    def refuse(*_):
        raise error

    if stage == "model":
        monkeypatch.setattr(service, "_call_model", refuse)
    else:
        from dataclasses import replace
        service.runtime = replace(service.runtime, snapshot_provider=refuse)
    before = context.store.read_request(path)
    with pytest.raises(type(error)) as raised:
        service.run_pending()
    # 模型调用前已持久准入此 attempt；快照读取失败时尚未准入；两者都不得记重试或完成。
    assert raised.value is error
    assert context.store.read_request(path) == {**before, "stage": "draft_pending" if stage == "model" else before["stage"]}
    assert context.store.pending_requests() == [path]
    assert not context.store.ledger_path.exists()
    assert list_learning_proposals(context.store) == []
    assert not context.store.skill_path(NAME).exists()


@pytest.mark.parametrize("stage", ["model", "snapshot"])
def test_ordinary_same_code_keeps_original_learning_policy(tmp_path, monkeypatch, stage):
    context, service = learning_case(tmp_path)
    error = RuntimeError("ordinary model failure")
    error.error_code = "ACTIVE_TURN_OUTCOME_UNCERTAIN"

    def refuse(*_):
        raise error

    if stage == "model":
        monkeypatch.setattr(service, "_call_model", refuse)
    else:
        from dataclasses import replace
        service.runtime = replace(service.runtime, snapshot_provider=refuse)
    result = service.run_pending()
    assert result.status == ("retry" if stage == "model" else "proposed")
