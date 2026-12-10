"""用轮次原有的审批、流式事件与工作流回执识别合法等待。"""

import pytest

from agent_py_agent.agent.conversation.task_resources import decision
from agent_py_agent.tests.test_scheduler_stall_watchdog import OWNERS, _round


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('own_output', [True, False])
def test_only_the_rounds_own_transcript_extends_its_budget(tmp_path, owner, own_output):
    from agent_py_agent.agent.conversation.background_transcript import (
        TranscriptSource,
        append_background_transcript_event,
        begin_background_transcript_turn,
    )
    agent, _, _, run = _round(tmp_path, owner)
    thread = run['thread_id']
    task = run['run_id'] if own_output else 'different-task'
    source = TranscriptSource(thread, task, begin_background_transcript_turn(agent, thread_id=thread, task_id=task))
    sup = agent.scheduler_service.round_supervision
    def publish(chunk):
        assert append_background_transcript_event(agent, source=source, kind='assistant_delta', phase='delta',
                                                 block_id='output', payload={'text': chunk})
    publish('进')
    before = sup.observe(run)
    measured = {**run, 'watchdog': {**run['watchdog'], 'cursor': list(before.cursor),
                                    'stream': list(before.stream), 'claim_id': before.claim_id}}
    publish('度')
    action = decision(measured, sup.observe(run), run['watchdog']['check_at'] + 301)
    assert action == ('progressing' if own_output else 'stalled')


@pytest.mark.parametrize('owner', OWNERS)
def test_starting_a_slice_does_not_inherit_another_tasks_last_event(tmp_path, owner):
    from agent_py_agent.agent.conversation.background_transcript import (
        TranscriptSource,
        append_background_transcript_event,
        begin_background_transcript_turn,
    )
    agent, _, _, run = _round(tmp_path, owner)
    thread = run['thread_id']
    other = TranscriptSource(thread, 'another-task', begin_background_transcript_turn(
        agent, thread_id=thread, task_id='another-task'))
    assert append_background_transcript_event(agent, source=other, kind='assistant_delta',
        phase='delta', block_id='output', payload={'text': '其他任务'})
    begin_background_transcript_turn(agent, thread_id=thread, task_id=run['run_id'])
    stream = agent.scheduler_service.round_supervision.observe(run).stream
    assert stream and stream[1] == 0
