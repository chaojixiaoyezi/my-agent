"""工具物理执行不动，等待安全点处理本人输入且保留唯一最终结果。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.tool_loop import tool_wait_input as wait_input
from agent_py_agent.tests._tool_runtime_harness import run_tool_steps


def request(enabled=True, token=None):
    return SimpleNamespace(agent=SimpleNamespace(config=SimpleNamespace(tool_wait_input_reply_enabled=enabled)),
        params=SimpleNamespace(consume_pending_turn_input=True, cancellation_token=token))


def test_input_checkpoint_runs_while_worker_alive_and_returns_original_result_once():
    running, release, replied = Event(), Event(), Event()
    expected = object()
    calls = []

    def worker():
        running.set()
        assert release.wait(5)
        return expected

    def reply(_):
        assert running.is_set() and not release.is_set()
        calls.append(True)
        replied.set()
        release.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(worker)
        assert running.wait(2)
        assert run_tool_steps(wait_input.await_tool_futures_steps, request(), [future], input_reply=reply) == [expected]
    assert replied.is_set() and len(calls) == 1


def test_reply_failure_keeps_original_worker_result_and_does_not_retry_blindly():
    release = Event()
    expected = object()
    calls = []

    def reply(_):
        calls.append(True)
        release.set()
        raise ValueError('synthetic reply generation failure')

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(lambda: (release.wait(5), expected)[1])
        assert run_tool_steps(wait_input.await_tool_futures_steps, request(), [future], input_reply=reply) == [expected]
    assert len(calls) == 1


def test_cancelled_wait_does_not_generate_reply_or_replace_real_tool_exception():
    token = SimpleNamespace(cancelled=True)
    error = RuntimeError('actual tool failed')
    release = Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(lambda: (release.wait(0.2), (_ for _ in ()).throw(error))[1])
        with pytest.raises(RuntimeError) as raised:
            run_tool_steps(wait_input.await_tool_futures_steps, request(token=token), [future],
                input_reply=lambda _: pytest.fail('cancelled input must not generate'))
    assert raised.value is error


def test_disabled_setting_preserves_original_blocking_result_without_model_call():
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(lambda: 7)
        assert run_tool_steps(wait_input.await_tool_futures_steps, request(False), [future],
            input_reply=lambda _: pytest.fail('disabled')) == [7]


def test_zero_scheduler_serial_uses_original_worker_once(monkeypatch):
    from agent_py_agent.agent.agent_core.tool_loop import round_execution as rounds

    req = request()
    req.agent.tools = None
    req.agent._current_run_task_workspace = None
    req.params.tool_runtime_snapshot = None
    req.params.tool_protocol_snapshot = None
    running, release = Event(), Event()
    expected = object()
    seen = []
    monkeypatch.setattr(rounds, 'scheduler_for_agent', lambda agent: None)
    monkeypatch.setattr(rounds, '_capture_parallel_thread_context', lambda agent: None)

    def worker(*args):
        seen.append(True)
        running.set()
        assert release.wait(5)
        return expected

    def reply(_):
        assert running.is_set()
        release.set()

    monkeypatch.setattr(rounds, '_owned_serial_call', worker)
    monkeypatch.setattr(wait_input, 'reply_to_pending_input', reply)
    call = SimpleNamespace(call_id='call-real', tool_name='run_command', arguments={})
    work = SimpleNamespace(call=call)
    assert run_tool_steps(rounds._execute_owned_serial_steps, req, work) is expected
    assert seen == [True]


def test_zero_scheduler_serial_interrupt_reaches_only_owned_worker(monkeypatch):
    from threading import Thread

    from agent_py_agent.agent.agent_core.tool_loop import round_execution as rounds
    from agent_py_agent.agent.common.cancellation import CancellationToken
    from agent_py_agent.agent.concurrency.interrupt import interrupt_by_name, register_interruptible

    running = {name: Event() for name in ('a', 'b')}
    released, finished, results = Event(), Event(), {}
    tokens = {name: CancellationToken() for name in running}
    monkeypatch.setattr(rounds, 'scheduler_for_agent', lambda agent: None)
    monkeypatch.setattr(rounds, '_capture_parallel_thread_context', lambda agent: None)
    monkeypatch.setattr(wait_input, 'reply_to_pending_input', lambda req: None)

    def worker(req, *args):
        name = req.name
        running[name].set()
        while not released.wait(.01):
            if req.params.cancellation_token.cancelled:
                return 'cancelled-' + name
        return 'completed-' + name

    monkeypatch.setattr(rounds, '_owned_serial_call', worker)

    def run(name):
        req = request(token=tokens[name])
        req.name = name
        req.agent.tools = None
        req.params.tool_runtime_snapshot = None
        req.params.tool_protocol_snapshot = None
        work = SimpleNamespace(call=SimpleNamespace(call_id=name, tool_name='run_command', arguments={}))
        with register_interruptible('serial-wait-' + name):
            results[name] = run_tool_steps(rounds._execute_owned_serial_steps, req, work)
        if name == 'a':
            finished.set()

    threads = [Thread(target=run, args=(name,)) for name in running]
    for thread in threads:
        thread.start()
    try:
        assert all(event.wait(2) for event in running.values())
        interrupt_by_name('serial-wait-a')
        assert finished.wait(2)
        assert results['a'] == 'cancelled-a'
        assert not tokens['b'].cancelled
        assert 'b' not in results
    finally:
        released.set()
        for thread in threads:
            thread.join(3)
    assert results['b'] == 'completed-b'
    assert all(not thread.is_alive() for thread in threads)


@pytest.mark.parametrize('failure', ['', 'display', 'append_after_commit', 'media', 'external', 'text_order', 'quoted'])
def test_original_guidance_ack_reply_once_and_ir_unchanged(tmp_path, monkeypatch, failure):
    from agent_py_agent.agent.backends import ModelResponse
    from agent_py_agent.agent.conversation.guidance_reply_obligations import pending
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.tests.test_runtime_guidance import _tool_loop_params

    agent = SimpleAgent(AgentConfig(model_backend='echo', my_agent_home=str(tmp_path / 'home')), tmp_path / 'work')
    thread = agent.conversation_store.threads.get_or_create({'channel': 'feishu' if failure == 'external' else 'chat',
        'channel_conversation_id': 'wait-reply', 'channel_user_id': 'local'})
    observed, asked = [], []

    class Backend:
        name = 'wait_reply_fake'
        def generate(self, prompt, **kwargs):
            observed.append(prompt)
            asked.append(str(kwargs))
            return ModelResponse(backend='wait_reply_fake', text='命令仍在执行；我已收到新的要求，完成后继续处理。')

    agent.backend = Backend()
    marker = object()
    committed = []
    def display(payload):
        if failure == 'display':
            raise OSError('display delivery failed')
        committed.append(payload)
    sink = SimpleNamespace(commit_model_response=display)
    params = _tool_loop_params(task_attributes={'conversation_thread_id': thread.thread_id},
                               tool_ir_history=[marker], effective_on_chunk=sink)
    if failure == 'text_order':
        from dataclasses import replace

        params = replace(params, tool_protocol_snapshot=replace(params.tool_protocol_snapshot, source_protocol='text'),
            tool_context=['ORIGINAL_TOOL_HISTORY'], runtime_injections=['ORIGINAL_RUNTIME_PREFIX'])
    entry = agent.conversation_store.guidance.append_once({'target_type': 'agent_run', 'target_id': params.run_id,
        'message': '现在进展如何？结束后请按新的要求整理。', 'metadata': {
            'kind': 'active_turn_user_input', 'thread_id': thread.thread_id, 'channel_message_id': 'client-wait-1',
            'expected_turn_id': params.request_id}}, dedupe_key='wait-input-test-0001')
    if failure == 'media':
        from agent_py_agent.tests.test_active_turn_media_interjection import _media_packet
        # 用新的原入口合成媒体条目，保留同一回合范围；前一个纯文本条目先独立取消。
        agent.conversation_store.guidance.mark_status('wait-input-test-0001', 'rejected')
        entry = agent.conversation_store.guidance.append_once({'target_type': 'agent_run', 'target_id': params.run_id,
            'message': '请结合图片继续', 'metadata': {'kind': 'active_turn_user_input',
                'thread_id': thread.thread_id, 'expected_turn_id': params.request_id,
                'input_media': _media_packet()['input_media']}}, dedupe_key='wait-input-media-0001')
    req = SimpleNamespace(agent=agent, params=params)
    if failure == 'quoted':
        # 引用着说的一句：先答的那句和之后的主执行都要看得到被引用的原文。
        monkeypatch.setattr('agent_py_agent.agent.conversation.quoted_context.interjected_quote_text', lambda *_args: '引用消息资料：原告警')
    if failure == 'media':
        assert wait_input.reply_to_pending_input(req) is False
        assert observed == []
        assert agent.conversation_store.guidance.receipt('wait-input-media-0001').status == 'reserved'
        assert params.active_turn_user_inputs[0]['input_media']
        assert params.tool_ir_history == [marker]
        wait_input.flush_resume_inputs(params)
        assert params.tool_ir_history[-1].media
        assert [getattr(item, 'text', '') for item in params.tool_ir_history].count(wait_input._RESULT_AND_INPUT_NOTE) == 1
        return
    if failure == 'append_after_commit':
        append = agent.conversation_store.messages.append_once
        def commit_then_fail(*args, **kwargs):
            result = append(*args, **kwargs)
            if kwargs.get('dedupe_key', '').startswith('active-tool-input-reply:'):
                raise OSError('canonical committed before crash')
            return result
        monkeypatch.setattr(agent.conversation_store.messages, 'append_once', commit_then_fail)
        with pytest.raises(OSError):
            wait_input.reply_to_pending_input(req)
    else:
        assert wait_input.reply_to_pending_input(req)
    assert not wait_input.reply_to_pending_input(req)
    assert len(observed) == 1
    assert params.tool_ir_history == [marker]
    assert any('新的要求' in value for value in params.tool_context)
    rows, errors = agent.conversation_store.messages.recent_report(thread.thread_id, limit=20)
    assert not errors
    replies = [row for row in rows if row.role == 'assistant' and row.metadata.get('reply_is_interim')]
    assert len(replies) == 1 and replies[0].metadata['user_reply_input_ids'] == [entry.guidance_id]
    outstanding = pending(agent.conversation_store.storage, thread.thread_id, params.task_id)
    assert outstanding == ((entry.guidance_id,) if failure in {'display', 'append_after_commit', 'external'} else ())
    if failure in {'display', 'external'}:
        assert not any('[工具等待时已向用户回复]' in value for value in params.runtime_injections)
    if failure == 'quoted':
        assert '引用消息资料：原告警' in asked[0] and params.runtime_injections[0] == '引用消息资料：原告警'
    if failure == 'text_order':
        assert params.runtime_injections == ['ORIGINAL_RUNTIME_PREFIX']
        assert params.tool_context[0] == 'ORIGINAL_TOOL_HISTORY'
        assert entry.message in params.tool_context[1]
        assert '[工具等待时已向用户回复]' in params.tool_context[2]
        assert sum(entry.message in value for value in params.tool_context) == 1



# LLM: 真实模型在工具结果后面只看到插的那句时，60 次里只有 15 次还会交代任务结果；带上说明后 48 次全有。
@pytest.mark.parametrize('native', [True, False])
def test_words_said_while_a_command_runs_do_not_replace_the_answer_to_the_task(native):
    from dataclasses import replace

    from agent_py_agent.tests.test_runtime_guidance import _tool_loop_params

    result = object()
    params = _tool_loop_params(tool_ir_history=[result])
    if not native:
        params = replace(params, tool_protocol_snapshot=replace(params.tool_protocol_snapshot, source_protocol='text'))
    wait_input.flush_resume_inputs(params)
    assert params.tool_ir_history == [result]
    wait_input._queue_resume_inputs(params, [{'text': '哪个最急', 'input_ids': ('a',)}, {'text': '先封它', 'input_ids': ('b',)}])
    wait_input.flush_resume_inputs(params)
    wait_input.flush_resume_inputs(params)
    assert params.tool_ir_history[0] is result
    assert [item.text for item in params.tool_ir_history[1:]] == ([wait_input._RESULT_AND_INPUT_NOTE, '哪个最急', '先封它'] if native else [])


def test_input_probe_skips_child_and_event_snapshot(monkeypatch):
    from agent_py_agent.agent.agent_core.runtime import guidance

    monkeypatch.setattr(guidance, 'has_pending_request_guidance', lambda *args, **kwargs: False)
    monkeypatch.setattr(guidance, '_has_unseen_direct_child_result', lambda *args: pytest.fail('child scan'))
    monkeypatch.setattr(guidance, '_pending_task_events', lambda *args: pytest.fail('event scan'))
    params = SimpleNamespace()
    assert guidance.has_pending_turn_input(object(), params, user_input_only=True) is False


@pytest.mark.parametrize('kind', ['cli', 'tui'])
def test_already_persisted_input_reply_is_displayed_without_second_commentary_persistence(kind, capsys):
    from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime
    from agent_py_agent.cli.run_output import make_run_chunk_writer
    from agent_py_agent.tests.test_committed_model_messages import _payload

    sink = (TuiRuntime('wait-reply').begin_turn('wait-turn') if kind == 'tui' else
            make_run_chunk_writer(SimpleNamespace(stop=lambda: None), {}))
    payload = _payload([{'text': '已经持久保存的临时答复'}], boundary='tools')
    payload['canonical_message_id'] = 'msg-already-persisted'
    sink.commit_model_response(payload)
    assert sink.assistant_commentary_messages() == ()
    if kind == 'cli':
        assert '已经持久保存的临时答复' in capsys.readouterr().out


def test_original_gateway_closeout_does_not_copy_already_canonical_interim(tmp_path):
    from agent_py_agent.agent.backends import ModelResponse
    from agent_py_agent.agent.conversation.background_transcript import (
        read_background_transcript_events,
    )
    from agent_py_agent.agent.gateway_parts import request_history
    from agent_py_agent.agent.gateway_parts.request_context import (
        GatewayAskRunContext,
        GatewayConversationContext,
    )
    from agent_py_agent.agent.gateway_parts.request_execution import (
        _configure_gateway_main_activity,
    )
    from agent_py_agent.agent.gateway_parts.stream_writer import BufferedChunkStreamWriter
    from agent_py_agent.tests.test_cli_run_conversation import _agent, _StaticBackend
    from agent_py_agent.tests.test_committed_model_messages import _payload

    agent = _agent(tmp_path)
    store = agent.conversation_store
    thread = store.threads.get_or_create({'canonical_user_id': 'local-agent', 'channel': 'chat'})
    request = {'metadata': {'channel': 'chat'}, 'conversation_runtime': {
        'request_id': 'gwreq-interim', 'thread_id': thread.thread_id, 'task_id': 'task-interim'}}
    writer = BufferedChunkStreamWriter(tmp_path / 'chunks.jsonl', rich_transcript=True)
    context = GatewayAskRunContext(agent=agent, request=request, request_id='gwreq-interim',
        request_path=tmp_path / 'req.json', response_path=tmp_path / 'res.json', on_chunk=writer)
    _configure_gateway_main_activity(context, SimpleNamespace(thread_id=thread.thread_id, workspace_task=None))
    interim = store.messages.append_once({'thread_id': thread.thread_id, 'role': 'assistant',
        'content': '命令还在执行，进度答复已保存。', 'metadata': {'reply_is_interim': True}},
        dedupe_key='original-input-reply')
    payload = _payload([{'text': interim.content}], call_id='actual-interim-source', boundary='tools')
    payload['canonical_message_id'] = interim.message_id
    writer.commit_model_response(payload)
    assert writer.assistant_commentary_messages() == ()
    assert writer.transcript_sink.assistant_commentary_messages() == ()
    events = read_background_transcript_events(agent, thread_id=thread.thread_id, after=0)['events']
    copies = [event for event in events if event['kind'] == 'assistant_completed'
              and event.get('payload', {}).get('text') == interim.content]
    assert copies and copies[0]['payload']['canonical_message_id'] == interim.message_id

    class Final(_StaticBackend):
        def generate(self, prompt, **kwargs):
            return ModelResponse(backend=self.name, text='原命令已结束，这是正常终稿。')

    agent.backend = Final()
    result = agent.run('继续原工作', source='gateway', request_id=context.request_id,
        task_attributes={'conversation_thread_id': thread.thread_id}, on_chunk=writer, save=False)
    for _ in range(2):
        request_history.persist_gateway_assistant_result(context,
            GatewayConversationContext(thread_id=thread.thread_id), result)
    rows = store.messages.recent(thread.thread_id, limit=50)
    assert [row.message_id for row in rows if row.content == interim.content] == [interim.message_id]
    assert len([row for row in rows if row.metadata.get('assistant_part_id') == 'final']) == 1
    writer.close()
