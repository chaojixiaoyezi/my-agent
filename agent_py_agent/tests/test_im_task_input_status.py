import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.agent_activity import open_readonly_subagent_activity
from agent_py_agent.agent.conversation.control_commands import (
    ConversationTaskStatus,
    render_conversation_task_status,
)
from agent_py_agent.agent.conversation.execution_threads import IM_TASK_EXECUTION_KEY
from agent_py_agent.agent.conversation.im_task_status import (
    im_task_status_facts,
    snapshot_im_task_status,
)
from agent_py_agent.agent.conversation.input_dependencies import (
    arm_input_dependency,
    create_input_dependency,
    input_dependency_path,
    resolve_input_dependency,
)
from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft, SessionTaskUpdate
from agent_py_agent.agent.conversation.tool_approval_scope import tool_approval_scope
from agent_py_agent.agent.subagents.services.persistence import run_index
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_background_tool_approval import background

_FIXTURES = (background,)


def _im_context(ctx):
    source = ctx.store.threads.get_or_create({'channel':'feishu','channel_user_id':'ou_synthetic',
        'channel_conversation_id':'oc_synthetic','canonical_user_id':'ou_synthetic'})
    task = ctx.store.session_tasks.create(SessionTaskDraft(source.thread_id,ctx.thread.thread_id,'合成后台任务'))
    ctx.store.session_tasks.advance(task.task_id,SessionTaskUpdate('accepted',conversation_request_id=task.task_id))
    ctx.store.threads.update_atomic(ctx.thread.thread_id, lambda current: replace(current,metadata={
        **current.metadata,IM_TASK_EXECUTION_KEY:{'root_task_id':ctx.task_id,'session_task_id':task.task_id}}))
    scope = SimpleNamespace(channel='feishu',user_id='ou_synthetic')
    return source, task, scope


def _input(ctx, input_id='status-input', run_id=None):
    row = create_input_dependency(ctx.agent,tool_approval_scope(ctx.agent,run_id or ctx.task_id),
        input_id=input_id,provider='synthetic',expires_at=time.time()+60)
    arm_input_dependency(ctx.agent,input_id)
    return row


def test_waiting_input_is_separate_from_accepted_running_and_renders_no_worker(background):
    source, _task, scope = _im_context(background)
    before = im_task_status_facts(background.agent,source,scope)
    assert before['queued']==0 and before['running']==1 and before['waiting_input']==0
    row = _input(background)
    facts = im_task_status_facts(background.agent,source,scope)
    assert facts['running']==0 and facts['waiting_input']==1
    text = render_conversation_task_status(ConversationTaskStatus(im_task_status=facts))
    assert '待输入 1（等待不占执行资源）' in text and '运行/汇总 0' in text
    resolve_input_dependency(background.agent,row['input_id'],status='ready',result_refs=('opaque-ref',))
    after = im_task_status_facts(background.agent,source,scope)
    assert after['running']==1 and after['waiting_input']==0


def test_blocked_child_input_is_waiting_and_does_not_count_running(background):
    source, _task, scope = _im_context(background)
    child = background.agent.subagents.create_run(goal='合成孩子',root_id=background.task_id,parent_id=background.task_id,
        attributes={'conversation_thread_id':background.thread.thread_id})
    child = background.agent.subagents.lifecycle.prepare_runner_attempt(child.id)
    _input(background,run_id=child.id)
    background.agent.subagents.lifecycle.set_status(child.id,'BLOCKED')
    facts = im_task_status_facts(background.agent,source,scope)
    assert facts['running']==0 and facts['waiting_input']==1
    assert facts['subagent_running']==0 and facts['subagent_waiting']==1 and facts['subagent_waiting_input']==1
    text = render_conversation_task_status(ConversationTaskStatus(im_task_status=facts))
    assert '等待/受阻 1（待输入 1）' in text


def test_status_reads_only_exact_refs_and_keeps_other_chat_private(background):
    source, _task, scope = _im_context(background)
    _input(background)
    other = background.store.threads.get_or_create({'channel':'feishu','channel_user_id':'ou_other',
        'channel_conversation_id':'oc_other','canonical_user_id':'ou_other'})
    # 未登记、损坏的历史输入不应被本会话扫描。
    path = input_dependency_path(background.agent,'unreferenced-history')
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text('not-json')
    assert im_task_status_facts(background.agent,source,scope)['waiting_input']==1
    assert im_task_status_facts(background.agent,other,SimpleNamespace(channel='feishu',user_id='ou_other'))['waiting_input']==0


@pytest.mark.parametrize('damage',['input','root','target'])
def test_bad_referenced_state_is_unavailable_instead_of_zero(background,damage):
    source, _task, scope = _im_context(background)
    row = _input(background)
    if damage=='input':
        path = input_dependency_path(background.agent,row['input_id'])
    elif damage=='root':
        path = background.store.tasks.storage.task_path(background.task_id)
    else:
        path = background.store.threads.storage.thread_path(background.thread.thread_id)
    from agent_py_agent.tests.kept_helpers import put_kept

    put_kept(path, 'not-json')
    facts = im_task_status_facts(background.agent,source,scope)
    assert facts == {'available':False}
    text = render_conversation_task_status(ConversationTaskStatus(im_task_status=facts))
    assert '状态读取不可用' in text and '待输入 0' not in text


def test_bad_exact_child_record_is_unavailable(background):
    source, _task, scope = _im_context(background)
    child = background.agent.subagents.create_run(goal='合成孩子',root_id=background.task_id,parent_id=background.task_id)
    child = background.agent.subagents.lifecycle.prepare_runner_attempt(child.id)
    _input(background,run_id=child.id)
    (background.agent.subagents.workspace/child.id/'task.json').write_text('not-json')
    assert im_task_status_facts(background.agent,source,scope) == {'available':False}


def _snapshot_status(background, source, scope):
    agent = background.agent
    readers = open_readonly_subagent_activity(agent.subagents.workspace)
    scope.resolved_owner = OwnerIdentity.local_main()
    return snapshot_im_task_status(agent.home_paths, agent.config, background.store, readers, source, scope)


def test_status_only_reads_current_children_in_the_exact_root(background, monkeypatch):
    source, _task, scope = _im_context(background)
    manager = background.agent.subagents
    root = background.task_id
    active = manager.create_run(goal="运行中", root_id=root, parent_id=root)
    blocked = manager.create_run(goal="待恢复", root_id=root, parent_id=root)
    history = manager.create_run(goal="已结束", root_id=root, parent_id=root)
    unrelated = manager.create_run(goal="另一根任务", root_id="unrelated-root", parent_id="unrelated-root")
    manager.lifecycle.set_status(blocked.id, "BLOCKED")
    manager.lifecycle.set_status(history.id, "DONE")
    manager.lifecycle.set_status(unrelated.id, "BLOCKED")

    canonical_reads = []
    original = type(manager.persistence)._cached_run_ref

    def read(persistence, run_id, path):
        canonical_reads.append(run_id)
        return original(persistence, run_id, path)

    def reject_history(*args, **kwargs):
        pytest.fail("状态查询不应调用历史列表")

    monkeypatch.setattr(type(manager.persistence), "_cached_run_ref", read)
    monkeypatch.setattr(type(manager.persistence), "list_runs_for_root_report", reject_history)
    for get_status in (im_task_status_facts, lambda _, thread, scope: _snapshot_status(background, thread, scope)):
        canonical_reads.clear()
        facts = get_status(background.agent, source, scope)
        assert (facts["subagent_running"], facts["subagent_waiting"], facts["subagent_waiting_input"]) == (1, 1, 0)
        assert sorted(canonical_reads) == sorted([active.id, blocked.id])

    canonical_reads.clear()
    scope.channel = "chat"
    assert im_task_status_facts(background.agent, source, scope) == {}
    assert _snapshot_status(background, source, scope) == {}
    assert canonical_reads == []


def test_status_query_limit_and_sql_budget_do_not_show_partial_counts(background, monkeypatch):
    from agent_py_agent.agent.conversation import im_task_status

    source, _task, scope = _im_context(background)
    manager = background.agent.subagents
    root = background.task_id
    manager.create_run(goal="当前任务一", root_id=root, parent_id=root)
    manager.create_run(goal="当前任务二", root_id=root, parent_id=root)
    with monkeypatch.context() as patch:
        patch.setattr(im_task_status, "_BACKGROUND_CHILD_STATUS_MAX_ROW_COUNT", 1)
        assert _snapshot_status(background, source, scope) == {
            "available": False, "error_code": "IM_STATUS_SUBAGENTS_PAGE_LIMIT",
        }
    with monkeypatch.context() as patch:
        patch.setattr(run_index, "_STATUS_SQL_PROGRESS_OP_COUNT", 1)
        patch.setattr(run_index, "_STATUS_SQL_MAX_CALLBACK_COUNT", 1)
        assert _snapshot_status(background, source, scope) == {
            "available": False, "error_code": "IM_STATUS_SUBAGENTS_QUERY_BUDGET",
        }
    assert _snapshot_status(background, source, scope)["subagent_running"] == 2


def test_readonly_status_preserves_scoped_and_unknown_pending(background):
    source, _task, scope = _im_context(background)
    manager = background.agent.subagents
    root = background.task_id
    active = manager.create_run(goal="当前任务", root_id=root, parent_id=root)
    unrelated = manager.create_run(goal="另一根任务", root_id="unrelated-root", parent_id="unrelated-root")
    index = manager.persistence.run_index
    with manager.creation_guard():
        index.mark_pending(unrelated.id, task=unrelated)
        assert _snapshot_status(background, source, scope)["subagent_running"] == 1
        index.mark_pending(active.id, task=active)
        assert _snapshot_status(background, source, scope) == {
            "available": False, "error_code": "IM_STATUS_SUBAGENTS_PENDING",
        }
        index.upsert(active)
        index.mark_pending("unscoped-pending")
        assert _snapshot_status(background, source, scope) == {
            "available": False, "error_code": "IM_STATUS_SUBAGENTS_PENDING",
        }
        index.upsert(unrelated)
        index.discard_unpublished("unscoped-pending")
