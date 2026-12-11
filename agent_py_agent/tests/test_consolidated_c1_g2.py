"""Wave 3 consolidated tests for test_consolidated_c1_g2.py.

- test_v13_w6_steer_learning_source.py: 插话落盘和旧线程回填均从宿主字段取来源，不授权内部 guidance。
- test_v14_analysis_input_budget.py: #138：步骤预算控制真实辅助出口；仅模型替身，不代表供应商实耗。
- test_v14_r1_guidance_dirty_isolation.py: R1：一个目标的坏队列只让本目标的修复标记失败并保留，不能连带其它目标读不到插话；真实 guidance 账本。
- test_v14_r4_tui_permission_lock_order.py: 真实审批队列的确定性交错；不以模拟屏幕替代真实终端验收。
- test_v15_final_r3_asset_publication_debt.py: R1 v2: nonfatal W4 saves, content-addressed debt, scripts-first I/O retry.
- test_v15_final_r3_composition_rollback.py: 真实资产链验证宿主组合写前拒绝及普通工作流历史 pin 恢复。
"""
import hashlib
import inspect
import json
import os
import threading
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import self_map_bootstrap as bootstrap
from agent_py_agent.agent.assets import asset_root_lock, version_hook
from agent_py_agent.agent.assets import revision_history as history
from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.monitor_adapter import save_monitor_binding
from agent_py_agent.agent.assets.monitor_composition import save_monitor_composition
from agent_py_agent.agent.assets.revision_history import get_version, latest_version, list_versions
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.assets.workflow_store import (
    WorkflowDefinition,
    WorkflowStepSpec,
    WorkflowStore,
)
from agent_py_agent.agent.assets.workspace_assets import commit_asset_batch, promote_to_owner
from agent_py_agent.agent.backends.base import BackendOptions
from agent_py_agent.agent.backends.errors import ProviderRequestRejectedError
from agent_py_agent.agent.backends.openai_chat import OpenAICompatibleBackend
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation.learning_source import user_dialogue_projection
from agent_py_agent.agent.conversation.model_metrics import public_model_metrics
from agent_py_agent.agent.conversation.models import GuidanceEntry
from agent_py_agent.agent.conversation.store_guidance_acknowledgements import (
    GuidanceAcknowledgements,
)
from agent_py_agent.agent.conversation.store_guidance_records import _guidance_entry_from_request
from agent_py_agent.agent.gateway_parts.control_guidance_payload import control_guidance_payload
from agent_py_agent.agent.memory_archive.tokens import estimate_tokens
from agent_py_agent.agent.memory_store.curator_inputs import CuratorMessageSource, _collect_messages
from agent_py_agent.agent.memory_store.learning_source_authority import ConversationLearningSources
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest, SchedulerRepository
from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool
from agent_py_agent.agent.workflows import WorkflowEngine
from agent_py_agent.agent.workflows.models import AnalysisContext
from agent_py_agent.agent.workflows.pinned_definitions import resolve_definition
from agent_py_agent.cli.chat_parts.tui_events import TuiEventSequencer
from agent_py_agent.cli.chat_parts.tui_permission_queue import TuiPermissionCoordinator
from agent_py_agent.cli.chat_parts.tui_runtime import (
    TuiRuntime,
    _next_background_activity_state,
    _TuiBackgroundActivityState,
    _TuiPermissionController,
)
from agent_py_agent.cli.chat_parts.tui_view_model import TuiStatus, _status_with_update
from agent_py_agent.tests.test_tui_runtime import _approval_request_for

# ============================================================================
# Source: agent_py_agent/tests/test_v13_w6_steer_learning_source.py
# ============================================================================

def test_steer_message_has_user_dialogue_source(tmp_path):
    scope = SimpleNamespace(user_id="SYNTHETIC_ONLY_USER", channel="tui", conversation_id="SYNTHETIC_ONLY_CHAT",
                            metadata={}, resolved_owner=None, input_media=())
    command = SimpleNamespace(value="SYNTHETIC_ONLY_RULE")
    payload = control_guidance_payload("request", "SYNTHETIC_ONLY_REQUEST", command, scope, "thread", "turn")
    assert payload["metadata"]["learning_source"] == user_dialogue_projection()
    store = ConversationStore(tmp_path / "conversations")
    thread = _thread(store, "tui")
    payload["metadata"]["thread_id"] = thread.thread_id
    ack = object.__new__(GuidanceAcknowledgements)
    ack._append_message_once = store.messages.append_once
    entry = GuidanceEntry(guidance_id="SYNTHETIC_ONLY_GUIDANCE", target_type="request", target_id="req",
                          message=command.value, metadata=payload["metadata"])
    assert ack.project_transcript(entry)
    messages, errors = store.messages.recent_report(thread.thread_id, limit=0)
    assert not errors and len(messages) == 1
    assert messages[0].metadata["learning_source"] == user_dialogue_projection()


def test_subagent_guidance_not_user_dialogue():
    captured = []
    ack = object.__new__(GuidanceAcknowledgements)
    ack._append_message_once = lambda message, **kwargs: captured.append(message)
    entry = GuidanceEntry(guidance_id="SYNTHETIC_ONLY_GUIDANCE", target_type="agent_run", target_id="run",
        message="SYNTHETIC_ONLY_RULE", metadata={"record_in_transcript": True, "thread_id": "thread",
        "kind": "user_agent_control", "learning_source": user_dialogue_projection()})
    assert ack.project_transcript(entry)
    assert "learning_source" not in captured[0]["metadata"]


def _thread(store, channel):
    return store.threads.get_or_create({"canonical_user_id": "SYNTHETIC_ONLY_USER", "channel": channel,
        "channel_conversation_id": "SYNTHETIC_ONLY_CHAT", "channel_user_id": "SYNTHETIC_ONLY_USER", "now": 10.0})


@pytest.mark.parametrize("channel,learnable", [("tui", True), ("web", True), ("feishu", True),
    ("scheduler", False), ("automation", False), ("subagent", False), ("internal", False)])
def test_legacy_thread_backfill(tmp_path, channel, learnable):
    store = ConversationStore(tmp_path / "conversations")
    thread = _thread(store, channel)
    messages = [store.messages.append({"thread_id": thread.thread_id, "role": role, "channel": channel,
        "content": "SYNTHETIC_ONLY_RULE", "now": 11.0, "metadata": {"request_id": "req-" + role}})
        for role in ("user", "assistant", "tool")]
    sources = ConversationLearningSources(store, "SYNTHETIC_ONLY_USER")
    assert sources.message(thread.thread_id, messages[0].message_id)["can_learn"] is learnable
    assert sources.request(thread.thread_id, "req-user")["can_learn"] is learnable
    for message in messages[1:]:
        assert sources.message(thread.thread_id, message.message_id)["can_learn"] is False
    collected, errors = _collect_messages(source=CuratorMessageSource(store), cursors={}, limit=20, max_chars=20000)
    assert not errors
    user = next(item for item in collected if item.role == "user")
    assert bool(user.thread_source.get("can_learn")) is learnable
    assert all(not item.thread_source.get("can_learn") for item in collected if item.role != "user")


def test_legacy_automation_message_not_laundered(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    thread = _thread(store, "tui")
    message = store.messages.append({"thread_id": thread.thread_id, "role": "user", "channel": "tui",
        "content": "SYNTHETIC_ONLY_RULE", "metadata": {"scheduler_job_id": "job"}})
    assert ConversationLearningSources(store, "SYNTHETIC_ONLY_USER").message(thread.thread_id, message.message_id)["can_learn"] is False


def test_legacy_user_preference_passes_real_promotion_source_gate(tmp_path):
    import hashlib

    from agent_py_agent.agent.memory_store.candidate_models import CandidateObservation, MemoryScope
    from agent_py_agent.tests.test_memory_promotion_v2 import _runtime

    service, store, _ = _runtime(tmp_path)
    thread = store.threads.get_or_create({'canonical_user_id': 'user-1', 'channel': 'tui',
        'channel_conversation_id': 'SYNTHETIC_ONLY_LEGACY_CHAT', 'channel_user_id': 'user-1', 'now': 12})
    assert not thread.learning_source  # 旧字段缺失由ConversationStore规范化为空对象，仍属unknown。
    text = 'SYNTHETIC_ONLY_PREFERENCE：回复请用简体中文。'
    message = store.messages.append({'thread_id': thread.thread_id, 'role': 'user', 'channel': 'tui',
        'content': text, 'now': 13})
    ref = {'thread_id': thread.thread_id, 'message_id': message.message_id, 'role': 'user',
        'quote': text, 'content_hash': 'sha256:' + hashlib.sha256(text.encode()).hexdigest()}
    source = ConversationLearningSources(store, 'user-1').message(thread.thread_id, message.message_id)
    candidate = service.candidates.observe(CandidateObservation('user_preference', text, 'SYNTHETIC_ONLY_LANGUAGE',
        MemoryScope('personal', 'personal'), 'user_explicit', source_message_refs=(ref,), learning_source=source,
        promotion_target='user', promotion_mode='auto_eligible', confidence=0.99))
    result = service.promote(candidate.candidate_id, automatic=True)
    reviewed = service.candidates.get(candidate.candidate_id)
    assert reviewed.status == ('promoted' if result.promoted else 'approved')
    assert reviewed.learning_source['can_learn'] is True
    # 成功晋升必须持久化promoted；仅精确IO阻塞允许保留approved，不能把其它失败伪装成来源通过。
    assert result.promoted or result.reason_code == 'PROMOTION_IO_BLOCKED'



# ============================================================================
# Source: agent_py_agent/tests/test_v14_analysis_input_budget.py
# ============================================================================

# LLM: 仅替换模型，保留辅助调用的准入、参数组装及账本路径。
# 类用途: 保存模型实际接收的prompt，并按队列返回严格JSON或明确拒绝。
class BudgetModel:
    name = 'budget-fixture'

    # LLM: 测试队列不接触网络或生产凭据。
    # 函数用途: 初始化可观测的模型输入与响应。
    def __init__(self, outcomes=()):
        self.outcomes = iter(outcomes)
        self.sent = []

    # LLM: fallback保持正式generate接口。
    # 函数用途: 记录普通模型请求。
    def generate(self, prompt, **kwargs):
        self.sent.append((prompt, deepcopy(kwargs)))
        result = next(self.outcomes, '{"value":8}')
        if isinstance(result, BaseException):
            raise result
        return SimpleNamespace(text=result)

    # LLM: schema请求仍由真实辅助调用路径选中。
    # 函数用途: 记录结构化模型请求。
    def generate_structured(self, prompt, *, response_schema, **kwargs):
        return self.generate(prompt, response_schema=response_schema, **kwargs)


# LLM: 身份使用合成宿主值，不替换辅助出口。
# 函数用途: 构造隔离分析宿主。
def host(outcomes=()):
    return SimpleNamespace(
        backend=BudgetModel(outcomes), config=SimpleNamespace(),
        _current_run_params=SimpleNamespace(
            run_id='budget-run', task_id='budget-task', run_request_id='budget-request',
            task_attributes={'conversation_thread_id': 'budget-thread'},
        ),
    )


# LLM: 预算来自步骤config，不改WorkflowStepSpec。
# 函数用途: 生成可选预算的步骤定义。
def step(limit=1000, policy='truncate'):
    return {'step_id': 'analysis', 'name': 'analysis', 'mode': 'llm_skill_analysis', 'config': {
        'input_budget': {'input_token_budget': limit, 'overflow_policy': policy},
    }}


# LLM: 规则与数据明确分开，用中文和转义字符覆盖实际JSON字节口径。
# 函数用途: 生成覆盖全部四个数据域的超额材料。
def context():
    return AnalysisContext(
        prior_outputs={'prefix': {'rows': ['资料\\\"\n' * 2000] * 2}},
        run_inputs={'keep': '核心', 'rows': ['运行' * 3000]},
        step_inputs={'rows': ['步骤' * 3000]},
        data_sources={'source': {'samples': ['来源' * 3000]}},
        skill_details=({'id': 'method', 'content': '完整技能方法，不得删减'},),
    )


# LLM: 只替换传输，正式backend负责结构化包装、请求组装与响应解析；不发网络请求。
# 函数用途: 捕获正式OpenAI-compatible分析请求的最终payload。
def wire_host(monkeypatch, mode, *, fallback=False):
    agent = host()
    agent.backend = OpenAICompatibleBackend(BackendOptions(
        api_base='https://provider.example.test/v1', api_key='fixture-key',
        model_name='fixture-model', stream_enabled=False, structured_output=mode,
    ))
    sent = []

    # LLM: 拒绝通过原辅助出口触发降级，不在替身中重写prompt或响应格式。
    # 函数用途: 记录发送边界并返回一次明确拒绝或完整JSON响应。
    def request_json(path, payload, headers, **kwargs):
        sent.append(deepcopy(payload))
        if fallback and len(sent) == 1:
            raise ProviderRequestRejectedError(
                'fixture', status_code=400, details={'rejected_feature': 'response_format'},
            )
        return {'id': 'fixture-response', 'choices': [{
            'index': 0, 'message': {'role': 'assistant', 'content': '{"value":8}'},
            'finish_reason': 'stop',
        }]}

    monkeypatch.setattr(agent.backend, 'request_json', request_json)
    return agent, sent


# LLM: 观察点是正式backend最终发送的user正文，不以辅助入口参数替代。
# 函数用途: 读取唯一模型可见user消息。
def wire_user_text(payload):
    users = [row['content'] for row in payload['messages'] if row['role'] == 'user']
    assert len(users) == 1
    return users[0]


# LLM: 两种结构化模式分别验证首次和明确拒绝后的普通fallback，模型与网络均不参与。
# 函数用途: 固定最终user文本预算及每次attempt事实的发送边界合同。


# LLM: 直接观察模型实际接收的JSON字符串，不以对象估算替代。
# 函数用途: 验证截断、规则保留和attempt事实同时成立。


# LLM: 不可裁剪规则超额时必须在模型调用前失败。
# 函数用途: 验证拒绝政策与不可解预算的attempt零号记录。


# LLM: 明确格式拒绝仅沿已有fallback重试一次，两次都受同一预算约束。
# 函数用途: 验证真实辅助模型两次请求及两条预算事实。


# LLM: 无预算保持原JSON字节且不增加预算事实；隔离审计属于独立合同，仍须完整记录。
# 函数用途: 同时锁定无预算请求字节兼容性与默认隔离的完整attempt事实。


# LLM: 结构错误必须是预算拒绝，而非模型失败或Python容器异常。
# 函数用途: 覆盖整数边界、四键白名单、策略和路径列表形状。


# LLM: helper没有预算时不编码、不复制，也不生成任何事实。
# 函数用途: 固定pure helper短路与有预算但未超额的兼容性。


# LLM: 每个注入域独立超额，防止只限制step_inputs而遗漏其它入口。
# 函数用途: 检验四个数据域均受限制且规则域原样保留。


# LLM: 优先顺序跨数据域生效，drop仅在超额时执行，并在标记中精确记录。
# 函数用途: 验证嵌套字典路径、跨域优先级与原序数组前缀。


# LLM: 截断计数按原证据叶项，不按字符串长度；数组保留原序前缀。
# 函数用途: 验证列表与字典两种材料形状及精确估算。


# LLM: 微小预算不允许删除步骤或技能；helper拒绝同样带完整结构化事实。
# 函数用途: 验证固定规则超额时的失败关闭。


# LLM: 真实引擎、存储、handler、辅助出口串联，唯一替身是模型。
# 函数用途: 验证大材料截断、schema fallback及attempt预算事实跨存储往返。


# LLM: 引擎错误映射与attempt零号事实不能因拒绝而丢失。
# 函数用途: 验证预算拒绝在真实步骤记录与存储中持久保留，模型完全不调用。


# 函数用途: 验证analysis handler入口签名及异常继承边界。



# ============================================================================
# Source: agent_py_agent/tests/test_v14_r1_guidance_dirty_isolation.py
# ============================================================================

# LLM: 旧版本留下的队列残行：缺行尾换行（追加中断）或单行超过1 MiB，严格切片读取器都拒收。
# 函数用途: 生成一条会被严格切片读取器拒绝的旧队列行字节。
def _legacy_residue(target_id, residue):
    row = _guidance_entry_from_request({"target_type": "thread", "target_id": target_id, "message": "旧消息"}).to_dict()
    if residue == "incomplete":
        return json.dumps(row).encode()
    row["message"] = "x" * (1 << 20)
    return json.dumps(row).encode() + b"\n"


@pytest.mark.parametrize("residue", ["incomplete", "oversized"])
def test_failing_marker_for_one_target_keeps_other_targets_readable(tmp_path, residue):
    store = ConversationStore(tmp_path / "conversations")
    guidance = store.guidance
    index = guidance.ledger.pending_index()
    other = guidance.append_once({"target_type": "thread", "target_id": "thread-b", "message": "给B的补充"}, dedupe_key="b-1")
    queue = store.storage.guidance_path("thread", "thread-a")
    queue.write_bytes(_legacy_residue("thread-a", residue))
    with pytest.raises(DataCorruptionError):
        guidance.append_once({"target_type": "thread", "target_id": "thread-a", "message": "给A的补充"}, dedupe_key="a-1")
    receipt_path = store.storage.guidance_dedupe_path("a-1")
    assert json.loads(receipt_path.read_text())["status"] == "pending", "canonical receipt must stay committed"
    marker = index.dirty_path(receipt_path)
    assert list(index.dirty_dir.glob("*.json")) == [marker]

    assert [entry.guidance_id for entry in guidance.pending("thread", "thread-b")] == [other.guidance_id]
    entries, errors = guidance.recent_report("thread", "thread-b")
    assert not errors and [entry.guidance_id for entry in entries] == [other.guidance_id]
    entries, errors = guidance.recent_report("thread", "thread-a")
    assert entries == [] and errors, "the failing target must keep reporting its repair error"
    assert marker.exists(), "a failing repair must keep its marker"

    # 运维移除坏行后，A的标记在下一次读取时修复并清除，原回执身份不变。
    queue.write_bytes(b"")
    entries, errors = guidance.recent_report("thread", "thread-a")
    expected = json.loads(receipt_path.read_text())["entry"]["guidance_id"]
    assert not errors and [entry.guidance_id for entry in entries] == [expected]
    assert not marker.exists()
    assert [entry.guidance_id for entry in guidance.pending("thread", "thread-a")] == [expected]



# ============================================================================
# Source: agent_py_agent/tests/test_v14_r4_tui_permission_lock_order.py
# ============================================================================

def fd_count():
    return len(os.listdir('/proc/self/fd' if os.path.isdir('/proc/self/fd') else '/dev/fd'))


def turn(runtime, identifier):
    runtime.enqueue_prompt(identifier, '审批锁序回归', queued=False)
    return runtime.begin_turn(identifier)


# LLM: 只替换锁外取数；Gateway/本地均走真实快照、reset围栏和审批协调器，不用直接sync冒充轮询。
# 函数用途: 准备一轮可控的后台审批快照，供交错与旧代次回归复用。
def background_permission_poll(monkeypatch, runtime, kind, rows=(), before_return=None):
    from agent_py_agent.cli.chat_parts import tui_threading

    payload = dict(ok=True, thread_id='poll-thread', execution_target=None, notices=[], cursor=0,
                   transcript_events=[], event_cursor=0, event_stream_id='poll-events',
                   agent_permission_requests=list(rows))
    def fetch(*args, **kwargs):
        if before_return is not None:
            before_return()
        return payload

    agent = SimpleNamespace(request_background_notices=fetch,
                            request_agent_permission=lambda *args, **kwargs: {'ok': True})
    if kind == 'gateway_poll':
        return lambda: tui_threading._consume_gateway_background_snapshot(
            agent, runtime.session_id, runtime, [None], set(), [0])

    from agent_py_agent.agent.conversation import (
        agent_activity,
        agent_tool_approval,
        background_transcript,
        message_stream,
    )

    thread = SimpleNamespace(thread_id='poll-thread', workspace_task_id='poll-task')
    store = SimpleNamespace(storage=SimpleNamespace(root='/unused'),
                            threads=SimpleNamespace(resolve_report=lambda **kwargs: (thread, None)))
    monkeypatch.setattr(agent_activity, 'conversation_agent_activity',
                        lambda *args: SimpleNamespace(to_dict=lambda: {}))
    monkeypatch.setattr(background_transcript, 'read_background_transcript_events',
                        lambda *args, **kwargs: dict(events=[], cursor=0, stream_id='poll-events'))
    def read_page(*args, **kwargs):
        fetch()
        return [], 0, True

    monkeypatch.setattr(message_stream, 'read_background_response_page', read_page)
    monkeypatch.setattr(agent_tool_approval, 'renew_agent_tool_approval_consumer', lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_tool_approval, 'list_pending_agent_tool_approvals', lambda *args, **kwargs: list(rows))
    return lambda: tui_threading._consume_local_background_snapshot(
        agent, store, runtime.session_id, runtime, [None], set(), [0])


@pytest.mark.parametrize('kind', ['permission_resolved', 'turn_resumed', 'sync_external',
                                  'gateway_poll', 'local_poll'])
def test_permission_handoff_releases_runtime_before_peer_adapter_activation(monkeypatch, kind):
    before = fd_count()
    runtime = TuiRuntime('r4-permission-interleaving')
    request = _approval_request_for('t1', 'call-t1', 'run-t1')
    sink_calls = []
    if kind in {'sync_external', 'gateway_poll', 'local_poll'}:
        runtime.sync_agent_permission_requests(
            [{'run_id': 'run-t1', 'request': request.to_dict()}],
            decision_writer=lambda *args: sink_calls.append(args) or {'ok': True})
        first = None
    else:
        first = turn(runtime, 't1')
        first.configure_gateway_permission_sink(lambda *args: sink_calls.append(args))
        assert first.on_gateway_event({'kind': 'permission_requested', 'permission': request.to_dict()})
        if kind == 'permission_resolved':
            runtime.publish_conversation_reset('next-thread')
            assert runtime._retired_turns['t1'] is first
    second = turn(runtime, 't2')
    next_request = _approval_request_for('t2', 'call-t2', 'run-t2')
    assert second.on_gateway_event({'kind': 'permission_requested', 'permission': next_request.to_dict()})
    assert runtime.store.snapshot().permission.permission_id == request.permission_id
    activating, peer_locked = threading.Event(), threading.Event()
    original_activate = TuiPermissionCoordinator._activate
    original_pending = _TuiPermissionController.activate_pending
    activations, ownership, errors = [], [], []
    poll = background_permission_poll(monkeypatch, runtime, kind) if kind.endswith('_poll') else None

    def activate(coordinator, controller):
        if controller is second._permissions:
            activating.set()
            assert peer_locked.wait(5)
        return original_activate(coordinator, controller)

    def pending(controller):
        ownership.append(runtime._lock._is_owned())
        result = original_pending(controller)
        if controller is second._permissions and result:
            activations.append(controller)
        return result

    monkeypatch.setattr(TuiPermissionCoordinator, '_activate', activate)
    monkeypatch.setattr(_TuiPermissionController, 'activate_pending', pending)

    def finish():
        try:
            if poll is not None:
                assert poll()
            elif kind == 'sync_external':
                assert runtime.sync_agent_permission_requests(
                    [], decision_writer=lambda *args: sink_calls.append(args) or {'ok': True})
            else:
                event = ({'kind': 'permission_resolved', 'permission_id': request.permission_id,
                          'decision': 'approved'} if kind == 'permission_resolved'
                         else {'kind': 'turn_resumed', 'cause': 'worker_restarted'})
                assert first.on_gateway_event(event)
        except BaseException as error:
            errors.append(error)

    def stream():
        try:
            assert activating.wait(5)
            with second._lock:
                peer_locked.set()
                for _ in range(3):
                    assert second.on_gateway_event({'kind': 'model_delta', 'text': '继续'})
        except BaseException as error:
            errors.append(error)

    # 旧实现会真实形成T1(runtime→peer) / T2(peer→runtime)等待；daemon仅确保红测进程可正常退出。
    one = threading.Thread(target=finish, daemon=True)
    two = threading.Thread(target=stream, daemon=True)
    one.start()
    two.start()
    one.join(5)
    two.join(5)
    assert not one.is_alive() and not two.is_alive(), 'permission handoff deadlocked'
    assert not errors, errors
    assert activations == [second._permissions]
    assert ownership and not any(ownership)
    assert runtime.store.snapshot().permission.permission_id == next_request.permission_id
    assert runtime._permission_coordinator.active_controller() is second._permissions
    assert list(runtime._permission_coordinator._queued) == []
    assert sink_calls == []
    assert fd_count() - before == 0


# LLM: 探针仍使用真实RLock；只在后台确实遇到锁竞争时放行按键，不以sleep或概率调度制造结果。
# 类用途: 观察后台申请runtime锁的受阻点，兼容修复前的独立owner锁与修复后的共享锁。
class PollObservedRLock:
    def __init__(self, contended):
        self._lock = threading.RLock()
        self.contended = contended

    def __enter__(self):
        if not self._lock.acquire(blocking=False):
            if threading.current_thread().name == 'r2-background':
                self.contended.set()
            self._lock.acquire()
        return self

    def __exit__(self, *args):
        self._lock.release()

    def _is_owned(self):
        return self._lock._is_owned()


@pytest.mark.parametrize('kind', ['gateway_poll', 'local_poll'])
def test_background_permission_poll_and_keyboard_selection_do_not_invert_locks(monkeypatch, kind):
    runtime = TuiRuntime('r2-poll-keyboard')
    keyboard_locked, proceed = threading.Event(), threading.Event()
    runtime._lock = PollObservedRLock(proceed)
    request = _approval_request_for('external', 'external-call', 'external-run')
    writes, results, errors = [], [], []
    assert runtime.sync_agent_permission_requests(
        [{'run_id': 'external-run', 'request': request.to_dict()}],
        decision_writer=lambda *args: writes.append(args) or {'ok': True})
    controller = runtime._permission_coordinator.active_controller()
    original_publish = _TuiPermissionController._publish
    original_cancel = _TuiPermissionController.cancel_pending
    poll = background_permission_poll(monkeypatch, runtime, kind)

    def publish(self, *args, **kwargs):
        if self is controller and threading.current_thread().name == 'r2-keyboard':
            keyboard_locked.set()
            assert proceed.wait(5)
        return original_publish(self, *args, **kwargs)

    def cancel(self, **kwargs):
        if self is controller and threading.current_thread().name == 'r2-background':
            proceed.set()
        return original_cancel(self, **kwargs)

    def keyboard():
        try:
            results.append(('keyboard', runtime.move_permission_selection(1)))
        except BaseException as error:
            errors.append(error)

    def background():
        try:
            assert keyboard_locked.wait(5)
            results.append(('poll', poll()))
        except BaseException as error:
            errors.append(error)

    monkeypatch.setattr(_TuiPermissionController, '_publish', publish)
    monkeypatch.setattr(_TuiPermissionController, 'cancel_pending', cancel)
    before = fd_count()
    ui = threading.Thread(target=keyboard, name='r2-keyboard', daemon=True)
    worker = threading.Thread(target=background, name='r2-background', daemon=True)
    ui.start()
    worker.start()
    ui.join(5)
    worker.join(5)
    assert not ui.is_alive() and not worker.is_alive(), 'background polling/keyboard deadlocked'
    assert not errors, errors
    assert sorted(results) == [('keyboard', True), ('poll', True)]
    assert writes == []
    assert controller._pending is None and runtime.store.snapshot().permission is None
    assert runtime._permission_coordinator.active_controller() is None
    assert not runtime._permission_coordinator._queued
    assert fd_count() == before


@pytest.mark.parametrize('kind', ['gateway_poll', 'local_poll'])
def test_stale_background_permission_snapshot_keeps_current_panel(monkeypatch, kind):
    runtime = TuiRuntime('r2-stale-poll')
    old = _approval_request_for('old', 'old-call', 'old-run')
    new = _approval_request_for('late', 'late-call', 'late-run')
    writes = []
    assert runtime.sync_agent_permission_requests(
        [{'run_id': 'old-run', 'request': old.to_dict()}],
        decision_writer=lambda *args: writes.append(args) or {'ok': True})
    controller = runtime._permission_coordinator.active_controller()

    def reset_during_io():
        assert not runtime._lock._is_owned()
        runtime.publish_conversation_reset('new-thread')

    poll = background_permission_poll(monkeypatch, runtime, kind,
        [{'run_id': 'late-run', 'request': new.to_dict()}], before_return=reset_during_io)
    assert poll()
    assert runtime.conversation_reset_generation == 1
    assert runtime.background_message_thread_id == 'new-thread'
    assert runtime.background_message_cursor == 0 and runtime.background_event_stream_id == ''
    assert runtime._permission_coordinator.active_controller() is controller
    assert controller._pending.request.permission_id == old.permission_id
    assert runtime.store.snapshot().permission.permission_id == old.permission_id
    assert set(runtime._permission_coordinator._external) == {f'old-run:{old.permission_id}'}
    assert not runtime._permission_coordinator._queued and writes == []


@pytest.mark.parametrize('kind', ['gateway_poll', 'local_poll'])
def test_poll_removing_multiple_permissions_does_not_resolve_unopened_panel(monkeypatch, kind):
    runtime = TuiRuntime('r2-many-vanished')
    requests = [_approval_request_for(name, f'{name}-call', f'{name}-run') for name in ('one', 'two')]
    events = []
    original = runtime._publish

    def publish(event_kind, phase, block_id, payload=None, **kwargs):
        if event_kind in {'permission_requested', 'permission_resolved'}:
            events.append((event_kind, payload['permission_id']))
        return original(event_kind, phase, block_id, payload, **kwargs)

    monkeypatch.setattr(runtime, '_publish', publish)
    assert runtime.sync_agent_permission_requests(
        [{'run_id': f'{name}-run', 'request': request.to_dict()}
         for name, request in zip(('one', 'two'), requests)],
        decision_writer=lambda *args: pytest.fail('poll must not write an approval decision'))
    assert background_permission_poll(monkeypatch, runtime, kind)()
    opened = set()
    for event_kind, identifier in events:
        if event_kind == 'permission_requested':
            opened.add(identifier)
        else:
            assert identifier in opened, 'resolved event was published for an unopened panel'
            opened.remove(identifier)
    assert not opened and runtime.store.snapshot().permission is None
    assert runtime._permission_coordinator.active_controller() is None
    assert not runtime._permission_coordinator._queued and not runtime._permission_coordinator._external


@pytest.mark.parametrize('replace_in_peer', [False, True])
def test_snapshot_activation_deferral_is_nested_thread_local_and_exception_safe(replace_in_peer):
    runtime = TuiRuntime('r2-defer-scope')
    coordinator = runtime._permission_coordinator
    activations, errors = [], []

    def activate(label):
        activations.append((label, runtime._lock._is_owned()))
        return True

    first = SimpleNamespace(activate_pending=lambda: activate('first'))
    second = SimpleNamespace(activate_pending=lambda: activate('second'))

    def replace():
        try:
            coordinator.release(first)
            coordinator.enqueue(second)
        except BaseException as error:
            errors.append(error)

    with pytest.raises(RuntimeError, match='snapshot-failed'):
        with coordinator.deferred_activation():
            # 真实快照再嵌套一层作用域；内层退出不能在外层锁仍可能持有时抢先激活。
            runtime.apply_conversation_snapshot(0, lambda: coordinator.enqueue(first))
            assert not activations
            if replace_in_peer:
                peer = threading.Thread(target=replace, daemon=True)
                peer.start()
                peer.join(5)
                assert not peer.is_alive() and not errors
                assert activations == [('second', False)]
            raise RuntimeError('snapshot-failed')
    assert activations == [('second' if replace_in_peer else 'first', False)]
    assert coordinator._activation_defer.pending is None
    assert coordinator.active_controller() is (second if replace_in_peer else first)


def test_initial_gateway_permission_activation_also_occurs_outside_runtime_lock(monkeypatch):
    runtime = TuiRuntime('r4-first-permission')
    adapter = turn(runtime, 'first')
    request = _approval_request_for('first', 'first-call', 'first-run')
    original = _TuiPermissionController.activate_pending
    owned = []

    def activate(controller):
        owned.append(runtime._lock._is_owned())
        return original(controller)

    before = fd_count()
    monkeypatch.setattr(_TuiPermissionController, 'activate_pending', activate)
    assert adapter.on_gateway_event({'kind': 'permission_requested', 'permission': request.to_dict()})
    assert owned == [False]
    assert runtime.store.snapshot().permission.permission_id == request.permission_id
    assert fd_count() - before == 0


def test_old_ui_release_preserves_next_approval_on_same_controller(monkeypatch):
    runtime = TuiRuntime('r4-next-approval')
    adapter = turn(runtime, 'same-turn')
    old = _approval_request_for('same-turn', 'old-call', 'same-run')
    new = _approval_request_for('same-turn', 'new-call', 'same-run')
    writes = []
    adapter.configure_gateway_permission_sink(lambda request, decision: writes.append(decision.permission_id))
    assert adapter.on_gateway_event({'kind': 'permission_requested', 'permission': old.to_dict()})
    entered, proceed = threading.Event(), threading.Event()
    original = _TuiPermissionController._release
    result, errors = [], []

    def delayed(controller):
        if threading.current_thread().name == 'r4-local-decision':
            entered.set()
            assert proceed.wait(5)
        return original(controller)

    def resolve():
        try:
            result.append(adapter._permissions.resolve(old.permission_id, 'approved'))
        except BaseException as error:
            errors.append(error)

    monkeypatch.setattr(_TuiPermissionController, '_release', delayed)
    before = fd_count()
    ui = threading.Thread(target=resolve, name='r4-local-decision', daemon=True)
    ui.start()
    try:
        assert entered.wait(5)
        assert adapter.on_gateway_event({'kind': 'permission_resolved', 'permission_id': old.permission_id,
                                         'decision': 'approved'})
        assert adapter.on_gateway_event({'kind': 'permission_requested', 'permission': new.to_dict()})
    finally:
        proceed.set()
        ui.join(5)
    assert not ui.is_alive() and not errors and result == [True]
    assert writes == [old.permission_id]
    assert adapter._permissions._pending.request.permission_id == new.permission_id
    assert runtime._permission_coordinator.active_controller() is adapter._permissions
    assert runtime.store.snapshot().permission.permission_id == new.permission_id
    assert list(runtime._permission_coordinator._queued) == []
    assert fd_count() - before == 0


def test_nested_deferred_release_is_thread_local_and_exception_safe():
    runtime = TuiRuntime('r4-nested-release')
    first, second = turn(runtime, 'nested-first'), turn(runtime, 'nested-second')
    for adapter in (first, second):
        request = _approval_request_for(adapter.request_id, adapter.request_id + '-call', 'nested-run')
        assert adapter.on_gateway_event({'kind': 'permission_requested', 'permission': request.to_dict()})
    controller = first._permissions
    results = []
    before = fd_count()
    with pytest.raises(RuntimeError, match='leave-scope'):
        with controller.deferred_release():
            with controller.deferred_release():
                first.on_gateway_event({'kind': 'turn_resumed', 'cause': 'worker_restarted'})
            assert runtime._permission_coordinator.active_controller() is controller
            peer = threading.Thread(target=lambda: (controller._release(), results.append(True)), daemon=True)
            peer.start()
            peer.join(5)
            assert not peer.is_alive() and results == [True]
            assert runtime._permission_coordinator.active_controller() is second._permissions
            raise RuntimeError('leave-scope')
    assert controller._release_defer.depth == 0 and controller._release_defer.due is False
    assert runtime._permission_coordinator.active_controller() is second._permissions
    assert fd_count() - before == 0



# ============================================================================
# Source: agent_py_agent/tests/test_v14_w1_thread_bound_status.py
# ============================================================================

# LLM: thread变更是明确身份事实，不能把旧线程的单调高水位带到新线程。
# 模块用途: 守住状态DTO、同线程单调合并和旧回合晚到帧隔离。




# LLM: 使用生产公开schema构造指标，不将正文或任意字段当事实。
# 函数用途: 创建合法的上下文投影。
def _usage(tokens):
    return {'schema': 'model_visible_context_usage.v1', 'estimated': True,
            'context_window_tokens': 500000, 'compact_trigger_tokens': 300000,
            'current_tokens': tokens, 'messages_tokens': tokens}


# LLM: sampled_at_ns仍交原metrics协议选择，thread是独立边界。
# 函数用途: 创建旧线程高水位与新线程的小样本。
def _metrics(tokens, sampled=20):
    return public_model_metrics({'schema': 'model_runtime_metrics.v1', 'input_tokens': tokens,
            'model_rounds': 7, 'sampled_at_ns': sampled})


# LLM: 两层合并独立验证，防止只修runtime而reducer仍保旧数值。
# 函数用途: 跨线程必须采用空白新事实，而同线程仍保持单调。
def test_both_status_merges_replace_on_thread_change_including_empty_values():
    old = _TuiBackgroundActivityState(compact_count=14, context_usage=_usage(326895),
                                     model_metrics=_metrics(7000000))
    old = replace(old, thread_id='thread-old')
    empty = {'compact_count': 0, 'context_usage': {}, 'model_metrics': {}}
    new = _next_background_activity_state(old, 0, empty, thread_id='thread-new')
    assert new.thread_id == 'thread-new'
    assert new.compact_count == 0 and new.context_usage == {} and new.model_metrics == {}
    sequencer = TuiEventSequencer('status')
    status = replace(TuiStatus(), thread_id='thread-old')
    status = _status_with_update(status, sequencer.emit('status_updated', 'updated', 'status', {
        'thread_id': 'thread-old', 'compact_count': 14,
        'context_usage': _usage(326895), 'model_metrics': _metrics(7000000)}))
    assert status.context_tokens == 326895
    result = _status_with_update(status, sequencer.emit('status_updated', 'updated', 'status', {
        'thread_id': 'thread-new', **empty}))
    assert result.thread_id == 'thread-new' and result.compact_count == 0
    assert result.context_tokens == 0 and result.context_usage is None and result.model_metrics == {}
    same = _status_with_update(status, sequencer.emit('status_updated', 'updated', 'status', {
        'thread_id': 'thread-old', **empty}))
    assert same.compact_count == 14 and same.context_tokens == 326895
    assert same.model_metrics == status.model_metrics


# LLM: 没有thread字段的旧调用必须继续工作，不能为修新协议破坏已有调用方。
# 函数用途: 检查legacy空身份和同线程回退保护。
@pytest.mark.parametrize('thread_id', ['', 'thread-old'])
def test_legacy_and_same_thread_preserve_monotonic_merge(thread_id):
    old = replace(_TuiBackgroundActivityState(compact_count=14,
        context_usage=_usage(326895), model_metrics=_metrics(7000000)), thread_id='thread-old')
    stale = _next_background_activity_state(old, 0,
        {'compact_count': 0, 'context_usage': _usage(1), 'model_metrics': {}}, thread_id=thread_id)
    assert stale.thread_id == 'thread-old' and stale.compact_count == 14
    assert stale.context_usage == old.context_usage and stale.model_metrics == old.model_metrics


# LLM: 外部/new没有本地reset时，confirmed poll的thread也必须是指标唯一范围。
# 函数用途: 真实runtime跨线程清零并拒绝旧adapter的晚到指标。
def test_runtime_external_successor_clears_status_and_late_old_frames():
    runtime = TuiRuntime('external-successor-status')
    runtime.background_message_thread_id = 'thread-old'
    runtime._background_watch_gateway_binding = (runtime.session_id, 'thread-old')
    runtime.update_background_activity(0, {'thread_id': 'thread-old', 'compact_count': 14,
        'context_usage': _usage(326895), 'model_metrics': _metrics(7000000)})
    old_turn = runtime.begin_turn('old-turn')
    runtime.background_message_thread_id = 'thread-new'
    runtime._background_watch_gateway_binding = (runtime.session_id, 'thread-new')
    assert runtime.update_background_activity(0, {'thread_id': 'thread-new', 'compact_count': 0,
                                                'context_usage': {}, 'model_metrics': {}})
    status = runtime.store.snapshot().status
    assert status.thread_id == 'thread-new' and status.compact_count == 0
    assert status.context_tokens == 0 and status.context_usage is None and status.model_metrics == {}
    old_turn.write_context_usage(_usage(326895))
    old_turn.write_model_metrics(_metrics(7000000, 100))
    runtime.update_background_activity(0, {'thread_id': 'thread-old', 'compact_count': 14,
        'context_usage': _usage(326895), 'model_metrics': _metrics(7000000, 200)})
    assert runtime.store.snapshot().status == status
    current = runtime.begin_turn('new-turn')
    assert current.write_context_usage(_usage(1200))
    assert current.write_model_metrics(_metrics(1400, 1))
    result = runtime.store.snapshot().status
    assert result.thread_id == 'thread-new' and result.compact_count == 0
    assert result.context_tokens == 1200 and result.model_metrics['input_tokens'] == 1400


# LLM: reset是权威thread边界，晚到旧回合与缺字段心跳都不应复活旧高水位。
# 函数用途: 检查reset的thread元数据与首次新轮读数。
def test_reset_binds_thread_to_both_status_and_background_state():
    runtime = TuiRuntime('reset-status')
    runtime.update_background_activity(0, {'compact_count': 14, 'context_usage': _usage(326895),
                                         'model_metrics': _metrics(7000000)})
    old = runtime.begin_turn('old')
    runtime.publish_conversation_reset('thread-fresh')
    assert runtime.store.snapshot().status.thread_id == 'thread-fresh'
    assert runtime._background_activity._state.thread_id == 'thread-fresh'
    before = runtime.store.snapshot().status
    old.write_context_usage(_usage(326895))
    old.write_model_metrics(_metrics(7000000, 100))
    assert runtime.store.snapshot().status == before
    runtime.update_background_activity(0, {})
    new = runtime.begin_turn('new')
    new.write_context_usage(_usage(2500))
    assert runtime.store.snapshot().status.thread_id == 'thread-fresh'
    assert runtime.store.snapshot().status.compact_count == 0
    assert runtime.store.snapshot().status.context_tokens == 2500


# LLM: 指标基线可跨线程清空，但已有活动块不能再次started而被reducer拒绝。
# 函数用途: 检查visible→visible首帧和相同心跳均不留旧数值。
def test_review_visible_successor_activity_replaces_old_block_immediately():
    runtime = TuiRuntime('visible-successor')
    runtime.background_message_thread_id = 'old'
    assert runtime.update_background_activity(1, {'thread_id': 'old', 'compact_count': 14,
        'context_usage': _usage(326895), 'model_metrics': _metrics(7000000)})
    runtime.background_message_thread_id = 'new'
    incoming = {'thread_id': 'new', 'compact_count': 0, 'context_usage': {}, 'model_metrics': {}}
    assert runtime.update_background_activity(1, incoming)
    status = runtime.store.snapshot().status
    assert status.thread_id == 'new' and status.compact_count == 0 and status.context_tokens == 0
    assert not status.model_metrics
    runtime.update_background_activity(1, incoming)
    assert runtime.store.snapshot().status == status


# LLM: 新Context先于首次activity心跳到达，不能给旧缓存仅换标签而保留高水位。
# 函数用途: 检查cursor已重基但状态与后台缓存尚未同步的窗口。
@pytest.mark.parametrize('compact_generation', [None, 0])
def test_review_context_before_successor_activity_has_fresh_merge_baselines(compact_generation):
    runtime = TuiRuntime('context-first-successor')
    runtime.background_message_thread_id = 'old'
    runtime.update_background_activity(0, {'thread_id': 'old', 'compact_count': 14,
        'context_usage': _usage(326895), 'model_metrics': _metrics(7000000)})
    assert runtime._background_activity._state.compact_count == 14
    runtime.background_message_thread_id = 'new'
    turn = runtime.begin_turn('new-request')
    usage = _usage(1200)
    if compact_generation is not None:
        usage['compact_generation'] = compact_generation
    assert turn.write_context_usage(usage)
    assert runtime._background_activity._state.compact_count == 0
    assert not runtime._background_activity._state.model_metrics
    assert runtime.store.snapshot().status.compact_count == 0
    runtime.update_background_activity(0, {'thread_id': 'new', 'compact_count': 0, 'model_metrics': {}})
    status = runtime.store.snapshot().status
    assert status.thread_id == 'new' and status.compact_count == 0
    assert status.context_tokens == 1200 and not status.model_metrics



# ============================================================================
# Source: agent_py_agent/tests/test_v15_final_r3_asset_publication_debt.py
# ============================================================================

def _definition(body='A', *, identifier='flow', script_id='missing'):
    return WorkflowDefinition(AssetDescriptor(identifier, 'workflow', identifier), (
        WorkflowStepSpec('fetch', 'fetch', 'hybrid', script_id=script_id),), body)






def _script(home, identifier='demo', code='print(1)\n'):
    return ScriptStore(home).save_script(AssetDescriptor(identifier, 'script', identifier), code)


def _leaves(home, identifier='flow'):
    return sorted((home / 'data/asset_evolution/pending/workflow').glob(f'{identifier}.unpublishable.*.json'))


def _retained(home, proof):
    digest = hashlib.sha256(history._canonical(proof).encode('utf-8')).hexdigest()[:16]
    revision = int(proof['snapshot'].get('storage_revision') or 0)
    path = home / 'data/asset_evolution/pending/workflow' / f'flow.unpublishable.{revision}.{digest}.json'
    value = json.loads(path.read_text())
    assert value['schema_version'] == 'asset_publication_unpublishable.v1'
    assert value['kind'] == 'workflow' and value['asset_id'] == 'flow'
    assert value['error_code'] and value['quarantined_at']
    assert value['publication'] == proof
    assert proof['phase'] == 'committed'
    return path


@contextmanager
def _no_fd_growth():
    directory = '/dev/fd' if os.path.isdir('/dev/fd') else '/proc/self/fd'
    before = len(os.listdir(directory))
    try:
        yield
    finally:
        fd_delta = len(os.listdir(directory)) - before
        assert fd_delta == 0


def _repository(home):
    return SchedulerRepository(home / 'data/scheduler', owner_provider='local', owner_kind='main', owner_id='main')


def _job(repo, name):
    job, reused = repo.create_job(SchedulerJobCreateRequest(name=name, prompt='local bookkeeping',
        thread_id='thread-debt', schedule={'kind': 'every', 'every_seconds': 600, 'anchor_at': 1000},
        source_request_id=name, now=900))
    assert reused is False
    return job


def _batch_item(value):
    return {'descriptor': value.descriptor.to_dict(), 'steps': [step.to_dict() for step in value.steps],
        'body_markdown': value.body_markdown}























# ============================================================================
# Source: agent_py_agent/tests/test_v15_final_r3_composition_rollback.py
# ============================================================================

# LLM: 测试只调用真实工具和真实临时 Store，失败回执不得冒充成功。
# 函数用途: 调用公开工具并返回其 JSON 回执。
def _composition_rollback_call(tool, params):
    result = tool.execute(params)
    assert result.ok, result.output
    return json.loads(result.output)


# LLM: 所有输入都是公开工作流格式，不向历史或 Store 注入替身。
# 函数用途: 构造带真实脚本依赖的工作流。
def _workflow(identifier, body):
    return {'action': 'save', 'description': '测试描述', 'workflow_id': identifier, 'definition': {
        'descriptor': {'name': identifier, 'access_targets': [], 'data_sources': [],
                       'credential_refs': [], 'io_contract': {}},
        'body_markdown': body,
        'steps': [{'step_id': 'a', 'name': 'a', 'mode': 'deterministic_script', 'script_id': 's1'}]}}


# LLM: 真实发布 s1/s2、基础 v1/v2、组合及监控绑定；可选保留同 ID 的普通历史。
# 函数用途: 构造能复现 pin 冲突的完整资产链。


# LLM: 包括空目录、锁文件、canonical、历史、pending 和监控绑定，不忽略任何新增路径。
# 函数用途: 对整个测试 owner 做逐字节快照。
def _tree(home):
    return {str(path.relative_to(home)): None if path.is_dir() else path.read_bytes()
            for path in sorted(home.rglob('*'))}


# LLM: POSIX 计数真实进程描述符；Windows 计数 CRT 打开的描述符，不用不存在的 /proc 跳过断言。
# 函数用途: 取得成功和拒绝路径前后的实际 FD 数量。
def _fd_count():
    if os.name == 'nt':
        import ctypes
        import msvcrt

        count = 0
        for descriptor in range(ctypes.CDLL('ucrtbase')._getmaxstdio()):
            try:
                msvcrt.get_osfhandle(descriptor)
            except OSError:
                continue
            count += 1
        return count
    directory = '/proc/self/fd' if os.path.isdir('/proc/self/fd') else '/dev/fd'
    return len(os.listdir(directory))


# LLM: 三个真实状态分别命中历史 pin、删除后的历史 pin、当前组合 metadata；拒绝必须零落盘。
# 函数用途: 验证结构化拒绝、全盘字节不变、零 FD 增量及之后合法宿主重绑。


# LLM: 即使先继续调用宿主重绑，旧回滚也会暴露真实 pin 冲突，不能仅凭回执看似成功。
# 函数用途: 保留原缺陷的后续重绑反证链。


# LLM: 对照仍走公开 rollback 与 resolve_definition；脚本当前版不同于回滚历史版。
# 函数用途: 验证普通工作流回滚追加版本并完整恢复历史 pins，成功路径 FD 增量也为零。
