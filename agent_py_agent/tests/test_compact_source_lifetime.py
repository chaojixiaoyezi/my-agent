"""真实消息文件到摘要提交的来源完整性与正文生命周期。"""
from __future__ import annotations

import gc
import hashlib
import importlib
import json
import os
import tracemalloc
from contextlib import contextmanager
from threading import TIMEOUT_MAX
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends.base import ModelResponse
from agent_py_agent.agent.conversation import (
    ConversationStore,
    compact,
    compact_request_budget,
    message_scan,
)
from agent_py_agent.agent.conversation.compact import (
    ConversationCompactOptions,
    load_conversation_compact_source,
    prepare_conversation_context,
)
from agent_py_agent.agent.conversation.compact_checkpoint import committed_compact_checkpoint_chain
from agent_py_agent.agent.conversation.compact_guard import CompactSurfaceSupersededError
from agent_py_agent.agent.conversation.compact_progress_pulse import compact_progress_pulse
from agent_py_agent.agent.conversation.compact_projection import ConversationCompactProjection
from agent_py_agent.agent.conversation.compact_provider_surface import (
    ConversationCompactProviderSurface,
)
from agent_py_agent.agent.conversation.compact_scope import THREAD_COMPACT_SCOPE
from agent_py_agent.agent.conversation.message_replay import MessageSnapshotRows
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.tests.test_compact_request_budget import segment_part


# LLM: 夹具逐行写真实canonical文件，只返回轻量hash/ID；测量前不保留正文或provider列表，不替换生产reader/摘要/提交。
# 函数用途: 构造全部选中的大历史，以真实分段和CAS验证来源驻留，不发网络请求。
def _case(tmp_path, count=128):
    store = ConversationStore(tmp_path / 'conversation')
    thread = store.threads.get_or_create({'canonical_user_id': 'owner', 'now': 1})
    path = store.storage.message_path(thread.thread_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    expected = hashlib.sha256(b'[')
    ids, body_chars = [], 0
    with path.open('wb') as handle:
        for index in range(count):
            content = f'原文{index}:' + 'x' * 32768 + f':结束{index}'
            role = 'user' if index % 2 == 0 else 'assistant'
            message_id = f'm-{index}'
            ids.append(message_id)
            body_chars += len(content)
            handle.write((json.dumps({'message_id': message_id, 'thread_id': thread.thread_id,
                'role': role, 'content': content, 'metadata': {}}, ensure_ascii=False) + '\n').encode())
            if index:
                expected.update(b', ')
            expected.update(json.dumps({'role': role, 'content': [{'type': 'text', 'text': content}]},
                                       ensure_ascii=False).encode())
    expected.update(b']')
    agent = SimpleNamespace(
        conversation_store=store, home_paths=SimpleNamespace(owner_compact_dir=tmp_path / 'compact'),
        backend=SimpleNamespace(name='fake', model_name='fake', max_tokens=128),
        prompts=SimpleNamespace(build=lambda prompt, *_args, **_kwargs: prompt),
        config=SimpleNamespace(model_context_window_tokens=20_000),
    )
    return agent, thread, ids, expected.digest(), body_chars


# 摘要与冷转路径在调用内惰性导入的生产模块；测量前先导入，模块编译内存不计为来源正文驻留。
_LAZY_COMPACT_MODULES = (
    'agent_py_agent.agent.agent_core.provider_transient_auto_resume',
    'agent_py_agent.agent.backends.http',
    'agent_py_agent.agent.backends.model_metadata',
    'agent_py_agent.agent.conversation.compact_checkpoint_scan',
    'agent_py_agent.agent.conversation.compact_index_lifecycle',
    'agent_py_agent.agent.conversation.compact_remote',
    'agent_py_agent.agent.conversation.compact_summary_view',
    'agent_py_agent.agent.conversation.compact_threshold_policy',
    'agent_py_agent.agent.conversation.compact_tool_refs',
    'agent_py_agent.agent.conversation.compact_tool_summary',
    'agent_py_agent.agent.conversation.hamt_reachability',
    'agent_py_agent.agent.conversation.immutable_node_store',
    'agent_py_agent.agent.conversation.run_claim',
    'agent_py_agent.agent.tooling.operation_verification',
)


@pytest.mark.parametrize('count', [128, 256])
def test_selected_history_to_summary_commit_releases_source_bodies(tmp_path, monkeypatch, count):
    agent, thread, ids, expected, body_chars = _case(tmp_path, count=count)
    digest = hashlib.sha256()
    covered, calls, resident = 0, 0, []

    def generate(request):
        nonlocal covered, calls
        assert request.messages is None, '该来源必须完整走真实多段摘要'
        start, end, _, part = segment_part(request.prompt)
        assert start == covered
        assert len(part) == end - start
        digest.update(part.encode())
        covered, calls = end, calls + 1
        resident.append(tracemalloc.get_traced_memory()[0])
        return ModelResponse(text='已完整核对原始材料，保留待办及来源。', backend='fake')

    # LLM: CAS 后的冷转（f74d1161e）按固定冷段分批读写；单独记录其增量峰值，不让段缓冲冒充来源整份驻留，也不替换冷转。
    # 函数用途: 透传原冷转并记录其前后的 tracemalloc 峰值。
    original_rotate = message_scan.rotate_committed_transcript
    rotation = {}

    def measured_rotate(*args, **kwargs):
        current, rotation['peak_before'] = tracemalloc.get_traced_memory()
        tracemalloc.reset_peak()
        try:
            return original_rotate(*args, **kwargs)
        finally:
            rotation['growth'] = tracemalloc.get_traced_memory()[1] - current
            tracemalloc.reset_peak()

    monkeypatch.setattr(compact_request_budget, 'generate_auxiliary_model_response', generate)
    monkeypatch.setattr(message_scan, 'rotate_committed_transcript', measured_rotate)
    for name in _LAZY_COMPACT_MODULES:
        importlib.import_module(name)
    # 保持共享心跳线程在线，避免把解释器冷启动内存计入正文驻留。
    with compact_progress_pulse(lambda *_: None, interval=TIMEOUT_MAX):
        gc.collect()
        tracemalloc.start()
        try:
            source = load_conversation_compact_source(agent, agent.conversation_store, thread, scope=THREAD_COMPACT_SCOPE)
            result = prepare_conversation_context(agent, agent.conversation_store, thread, options=ConversationCompactOptions(
                source=source, force=True, exclude_request_id='current-request',
                provider_surface=ConversationCompactProviderSurface('稳定前缀', None, '摘要系统'),
            ))
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    assert calls > 2 and digest.digest() == expected
    assert result.compacted and result.thread.compact_generation == 1
    chain = committed_compact_checkpoint_chain(agent, result.thread)
    assert len(chain) == 1 and chain[0]['source_message_ids'] == ids
    assert len(source.messages) == len(ids)
    assert rotation, '提交后必须经原冷转把已覆盖历史转入冷段'
    peak = max(peak, rotation['peak_before'])
    print(f'source summary body={body_chars} peak={peak} rotation={rotation["growth"]} resident={max(resident)} calls={calls}')
    assert peak < body_chars // 2, '选中历史或摘要provider正文仍在整份驻留'
    # 冷转驻留只随单个冷段（读入行与拼接副本）增长，不随来源总量增长。
    assert rotation['growth'] < 3 * message_scan._TRANSCRIPT_SEGMENT_BYTES < body_chars, '冷转仍整份驻留已覆盖历史'


def test_compact_thread_cas_reads_only_the_observed_header_and_sentinel(tmp_path, monkeypatch):
    agent, thread, *_ = _case(tmp_path, count=1)
    store = agent.conversation_store
    original = store.storage.thread_path(thread.thread_id).stat()
    original_fdopen = os.fdopen
    requested = []

    @contextmanager
    def observe(stream):
        with stream:
            def read(size):
                requested.append(size)
                return stream.read(size)

            yield SimpleNamespace(fileno=stream.fileno, read=read)

    def fdopen(fd, mode='r', *args, **kwargs):
        stream = original_fdopen(fd, mode, *args, **kwargs)
        if mode == 'rb':
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) == (original.st_dev, original.st_ino):
                return observe(stream)
        return stream

    with monkeypatch.context() as patch:
        patch.setattr(os, 'fdopen', fdopen)
        assert store.threads.update_atomic(thread.thread_id, lambda latest: latest).thread_id == thread.thread_id
    assert requested == [original.st_size + 1]


# LLM: 只给原入口传入同次scope和真实provider面，不替换reader/分段器/检查点/CAS；额外参数用于边界控制。
# 函数用途: 让生命周期案例复用与内存样例相同的正式摘要通路。
def _prepare(agent, thread, source, **kwargs):
    return prepare_conversation_context(agent, agent.conversation_store, thread, options=ConversationCompactOptions(
        source=source, force=kwargs.pop('force', True), exclude_request_id='current-request',
        provider_surface=ConversationCompactProviderSurface('稳定前缀', None, '摘要系统'), **kwargs,
    ))


@pytest.mark.parametrize('failure', ['transport', 'cancel', 'pre_cas_cancel', 'rewrite', 'pre_cas_rewrite', 'cas'])
def test_failed_summary_or_commit_preserves_original_coverage(tmp_path, monkeypatch, failure):
    agent, thread, _, _, _ = _case(tmp_path, count=4)
    store, stopped, calls = agent.conversation_store, [False], []
    source = load_conversation_compact_source(agent, store, thread, scope=THREAD_COMPACT_SCOPE)
    path = store.storage.message_path(thread.thread_id)
    before = path.read_bytes()

    def generate(_request):
        calls.append(True)
        if failure == 'transport':
            raise RuntimeError('provider unavailable')
        if failure == 'cancel':
            stopped[0] = True
        if failure == 'rewrite':
            path.write_bytes(before.replace(b'xxxx', b'yyyy', 1))
        return ModelResponse(text='保留已知事实与未完成工作。', backend='fake')

    def progress(event):
        if failure == 'pre_cas_rewrite' and event['stage'] == 'committing':
            path.write_bytes(before.replace(b'xxxx', b'yyyy', 1))
        if failure == 'pre_cas_cancel' and event['stage'] == 'committing':
            stopped[0] = True

    if failure == 'cas':
        original = store.threads.update_compact_state

        def conflict(thread_id, **kwargs):
            kwargs['expected_generation'] += 1
            return original(thread_id, **kwargs)

        monkeypatch.setattr(store.threads, 'update_compact_state', conflict)
    monkeypatch.setattr(compact_request_budget, 'generate_auxiliary_model_response', generate)
    expected_error = InterruptedError if failure.endswith('cancel') else DataCorruptionError if 'rewrite' in failure else RuntimeError
    if failure == 'cas':
        expected_error = CompactSurfaceSupersededError
    with pytest.raises(expected_error) as caught:
        _prepare(agent, thread, source, interrupt_check=lambda: stopped[0], progress_callback=progress)
    if failure == 'cas':
        assert caught.value.code == 'COMPACT_GENERATION_CHANGED'
    current = store.threads.require(thread.thread_id)
    assert calls and current.compact_generation == 0 and not current.compact_checkpoint_id and not current.summary
    assert committed_compact_checkpoint_chain(agent, current) == ()
    assert current.compacted_through_byte_offset == 0 and not current.compacted_through_message_id
    assert current.compact_consecutive_failures == (0 if failure == 'cas' or failure.endswith('cancel') else 1)
    assert path.read_bytes() == (before.replace(b'xxxx', b'yyyy', 1) if 'rewrite' in failure else before)


def test_late_append_during_summary_remains_next_source(tmp_path, monkeypatch):
    agent, thread, ids, _, _ = _case(tmp_path, count=4)
    store, late = agent.conversation_store, []
    source = load_conversation_compact_source(agent, store, thread, scope=THREAD_COMPACT_SCOPE)

    def generate(_request):
        if not late:
            late.append(store.messages.append({'thread_id': thread.thread_id, 'role': 'user', 'content': '摘要期间的新消息'}))
        return ModelResponse(text='只概括冻结来源。', backend='fake')

    monkeypatch.setattr(compact_request_budget, 'generate_auxiliary_model_response', generate)
    result = _prepare(agent, thread, source)
    assert committed_compact_checkpoint_chain(agent, result.thread)[0]['source_message_ids'] == ids
    assert [row.message_id for row in source.messages] == ids
    following = load_conversation_compact_source(agent, store, result.thread, scope=THREAD_COMPACT_SCOPE)
    assert following.messages == tuple(late)


# LLM: W12 唯一候选无论达到目标或仅落在软目标与硬门之间，都提交自己的来源快照；完整摘要可合法分段。
# 函数用途: 经真实 reader、摘要、备份重测和 CAS 核对覆盖与材料身份。
@pytest.mark.parametrize('watermark', ['target', 'soft_target'])
def test_selected_candidate_commits_own_retained_snapshot_and_projection(tmp_path, monkeypatch, watermark):
    agent, thread, ids, expected_digest, _ = _case(tmp_path, count=4)
    store, tail, views, materials = agent.conversation_store, [], [], []
    for role in ('user', 'assistant'):
        tail.append(store.messages.append({'thread_id': thread.thread_id, 'role': role, 'content': '近期完整问答'}))
    before = store.storage.message_path(thread.thread_id).read_bytes()
    source = load_conversation_compact_source(agent, store, thread, scope=THREAD_COMPACT_SCOPE)

    candidate_tokens = (source.policy.trigger_tokens - 1 if watermark == 'soft_target'
                        else source.policy.recovery_target_tokens - 1)
    calls, summaries = [], []
    digest, covered = hashlib.sha256(), 0
    original_summary = compact._summarize

    # LLM: 旁听原整份摘要入口，不替代来源重放或合法分段；一次候选只能准备一次完整摘要。
    # 函数用途: 区分第二个候选和同一来源的多个物理分段请求。
    def summarize(*args, **kwargs):
        summaries.append(True)
        assert len(summaries) == 1, '软目标不能触发第二个候选摘要'
        return original_summary(*args, **kwargs)

    # 选区只量原尾部，正式候选必须保留同一尾部；软目标路径还会做一次原话备份重测。
    def project(view):
        views.append(view)
        materials.append(object())
        if view.is_candidate:
            assert tuple(view.messages) == tuple(tail)
        tokens = 0 if view.measure_only else candidate_tokens if view.is_candidate else source.policy.trigger_tokens + 1
        return ConversationCompactProjection(tokens, materials[-1])

    # LLM: 原始大正文超单次预算，须按连续分段恰好覆盖一次；只替换每段模型答复。
    # 函数用途: 记录每段精确区间与正文哈希，避免放松“一次整份摘要”检查。
    def generate(_request):
        nonlocal covered
        calls.append(_request)
        assert _request.messages is None
        start, end, _, part = segment_part(_request.prompt)
        assert start == covered and len(part) == end - start
        digest.update(part.encode())
        covered = end
        return ModelResponse(text='唯一候选仍保留近期问答。', backend='fake')

    monkeypatch.setattr(compact, '_summarize', summarize)
    monkeypatch.setattr(compact_request_budget, 'generate_auxiliary_model_response', generate)
    result = _prepare(agent, thread, source, force=False, request_projector=project)
    assert len(summaries) == 1 and len(calls) > 1 and digest.digest() == expected_digest
    assert len(views) == (4 if watermark == 'soft_target' else 3)
    assert all(isinstance(view.messages, MessageSnapshotRows) for view in views[:3])
    assert [index for index, view in enumerate(views) if view.measure_only] == [1]
    assert result.messages == tuple(tail) and result.request_projection.material is materials[2]
    assert result.request_projection.material is not materials[1]
    assert result.projected_tokens == candidate_tokens
    chain = committed_compact_checkpoint_chain(agent, result.thread)
    assert result.thread.compact_generation == 1 and chain[0]['source_message_ids'] == ids
    assert chain[0]['retained_tail_message_ids'] == [row.message_id for row in tail]
    assert store.storage.message_path(thread.thread_id).read_bytes() == before


def test_scoped_source_loader_checks_cancel_during_initial_scan(tmp_path):
    agent, thread, _, _, _ = _case(tmp_path, count=4)
    checks = []

    def interrupted():
        checks.append(True)
        return len(checks) >= 3

    with pytest.raises(InterruptedError):
        load_conversation_compact_source(agent, agent.conversation_store, thread,
                                        scope=THREAD_COMPACT_SCOPE, interrupt_check=interrupted)
    assert len(checks) == 3


def test_source_cancellation_is_not_erased_by_default_options(tmp_path):
    agent, thread, _, _, _ = _case(tmp_path, count=2)
    stopped = [False]
    source = load_conversation_compact_source(agent, agent.conversation_store, thread,
        scope=THREAD_COMPACT_SCOPE, interrupt_check=lambda: stopped[0])
    stopped[0] = True
    with pytest.raises(InterruptedError):
        _prepare(agent, thread, source)
    assert agent.conversation_store.threads.require(thread.thread_id).compact_generation == 0
