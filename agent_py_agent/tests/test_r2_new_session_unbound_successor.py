"""新会话沿原通道继承工作区，元数据占位后继只能在无历史时首次绑定。"""
from functools import partial

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.store_threads import metadata_workspace_is_unbound
from agent_py_agent.agent.gateway_parts.workspace_scope import (
    GatewayWorkspaceScopeError,
    prepare_gateway_workspace_receipt,
    require_gateway_workspace_thread,
)
from agent_py_agent.tests.test_r2_portal_workspace_receipt import _agent, _ask, _thread_request
from agent_py_agent.tests.test_tb_w3_lifecycle_seam_matrix import _cell, tui_enter


@pytest.mark.parametrize("previous", ["placeholder", "bound", "successor_has_history"])
def test_successor_can_only_adopt_a_workspace_while_pristine(tmp_path, previous):
    agent = _agent(tmp_path)
    store = ConversationStore(agent.home_paths.owner_home_dir / "conversations")
    original, project = agent.root / "old", agent.root / "project"
    original.mkdir()
    project.mkdir()
    spec = _thread_request(agent, original)
    if previous != "bound":
        spec.update(cwd="", runtime_workspace_roots=())
    old = store.threads.get_or_create(spec, metadata_workspace_unbound=previous != "bound")
    successor = store.threads.succeed(old.thread_id)
    assert (successor.cwd, successor.runtime_workspace_roots) == (old.cwd, old.runtime_workspace_roots)
    assert metadata_workspace_is_unbound(successor) is (previous != "bound")
    if previous == "successor_has_history":
        store.messages.append({"thread_id": successor.thread_id, "role": "user", "content": "历史"})
    receipt = prepare_gateway_workspace_receipt(agent, _ask(project))
    validate = partial(require_gateway_workspace_thread, receipt, allow_metadata_unbound=True)

    def bind():
        return store.threads.bind_initial_workspace(successor.thread_id, cwd=str(project),
                                                   roots=(str(project),), validate=validate)

    if previous == "placeholder":
        bound = bind()
        assert bound.thread_id == successor.thread_id and bound.cwd == str(project)
        assert bound.runtime_workspace_roots == (str(project),) and not metadata_workspace_is_unbound(bound)
    else:
        before = store.threads.require(successor.thread_id)
        with pytest.raises(GatewayWorkspaceScopeError):
            bind()
        assert store.threads.require(successor.thread_id) == before


@pytest.mark.parametrize("list_models", [True, False])
def test_new_runs_tui_input_in_client_workspace(tmp_path, monkeypatch, request, list_models):
    with _cell(tmp_path, monkeypatch, request) as case:
        session_id = case.params.current_session_id
        if list_models:
            models = case.client.request_models(session_id=session_id, operation="list")
            assert models.get("ok"), models
        threads = case.agent.conversation_store.threads
        binding = dict(channel="chat", channel_user_id="local-agent", channel_conversation_id=session_id)
        old = threads.resolve(**binding)
        assert metadata_workspace_is_unbound(old) if list_models else old is None
        case.profile("tb-model-a", select=True)
        case.act("new")
        successor = threads.resolve(**binding)
        assert metadata_workspace_is_unbound(successor)
        assert old is None or successor.thread_id != old.thread_id
        tui_enter(case.params, "probe-下一轮")
        case.until(case.first_submitted.is_set, "后继线程的真实请求入队")
        case.start_first()
        case.settle()
        ledger = case.snapshot()
        assert ledger["terminals"][case.first_id]["status"] == "done"
        assert any(call["request_id"] == case.first_id for call in ledger["calls"])
        bound = threads.require(successor.thread_id)
        assert bound.cwd == str(case.client.root) and bound.runtime_workspace_roots == (bound.cwd,)
        assert not metadata_workspace_is_unbound(bound)
