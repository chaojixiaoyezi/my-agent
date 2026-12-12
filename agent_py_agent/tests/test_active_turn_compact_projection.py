# LLM: 显式90%夹具验证活动归档压缩的完整投影、检查点及真实CAS；模型/运输末端仅本地替身，断言不得靠生产默认值漂移。
# 模块用途: 回归活动回合压缩的容量、取消、来源、作用域和缓存前缀，不访问真实供应商。
"""跨片 Compact 先校验完整请求，再沿真实 Store/checkpoint/CAS 提交；只替身摘要模型。"""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.context_compactor import runtime_compact_policy
from agent_py_agent.agent.backends import http
from agent_py_agent.agent.backends.base import BackendOptions
from agent_py_agent.agent.backends.http import HttpBackend
from agent_py_agent.agent.backends.openai_chat import OpenAICompatibleBackend
from agent_py_agent.agent.backends.tool_ir import AssistantTurn, UserTurn
from agent_py_agent.agent.common.cancellation import ToolCancelled
from agent_py_agent.agent.conversation import compact as compact_module
from agent_py_agent.agent.conversation.active_turn_compact import (
    ActiveTurnArchiveCompactRequest,
    ActiveTurnCacheFork,
    compact_carried_active_turn_archive,
    model_visible_active_turn_tool_calls,
)
from agent_py_agent.agent.conversation.authority import CONVERSATION_TRANSCRIPT_AUTHORITATIVE_ATTR
from agent_py_agent.agent.conversation.compact_checkpoint import committed_compact_checkpoint_chain
from agent_py_agent.agent.conversation.compact_guard import (
    CompactCapacityFacts,
    ConversationCompactError,
)
from agent_py_agent.agent.conversation.compact_landmarks import (
    LANDMARK_HEADING,
    LandmarkOptions,
    landmark_source,
    semantic_summary_text,
)
from agent_py_agent.agent.conversation.compact_progress import COMPACT_CAPACITY_PROGRESS_FIELDS
from agent_py_agent.agent.conversation.compact_projection import (
    ConversationCompactProjection,
    ConversationCompactSource,
)
from agent_py_agent.agent.conversation.compact_provider_surface import (
    ConversationCompactProviderSurface,
)
from agent_py_agent.agent.conversation.compact_scope import THREAD_COMPACT_SCOPE, CompactScope
from agent_py_agent.agent.conversation.compact_summary_view import (
    AppliedCompactContext,
    resolve_compact_summary_view,
)
from agent_py_agent.agent.conversation.compact_tool_summary import compact_tool_summary_text
from agent_py_agent.agent.conversation.models import MessageLogEntry
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.memory_archive import compact_semantic_summary, estimate_tokens
from agent_py_agent.agent.memory_archive.compact_semantic_summary import (
    summarize_live_tool_history as _real_summarize_live_tool_history,
)
from agent_py_agent.agent.prompting_parts.cache_layout import prompt_cache_layout
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests._tool_runtime_harness import (
    canonical_history_call,
    canonical_history_result,
)
from agent_py_agent.tests.support.conversation_fixtures import (
    set_thread_summary,
    summary_with_conversation_landmarks,
)

_SUMMARY = (
    "[compact-live-handoff.v2]\n"
    "user_requirements: 保留原要求\n"
    "key_files: none\n"
    "verified_results: 已读取文件\n"
    "errors_and_side_effects: 无\n"
    "pending_user_requests: 继续核对\n"
    "current_work: 已核对来源\n"
    "next_step: 检查下一项"
)


# LLM: 正式触发比例显式设90%，不改默认80%；只替换摘要生成，原边界选择、磁盘归档、checkpoint封印和原子CAS真实执行。
# 函数用途: 在临时 home 初始化可追踪停止和摘要调用次数的 carried 压缩环境，不使用网络。
@pytest.fixture
def carried_case(tmp_path, monkeypatch):
    config = AgentConfig(
        model_backend="echo", my_agent_home=str(tmp_path / "home"), prompt_files=[],
        max_tokens=64, model_context_window_tokens=10_000,
        memory_compact_trigger_percent=90,
    )
    config.config_sources = {"model_context_window_tokens": {"source": "test"}}
    agent = SimpleAgent(config, tmp_path)
    store = agent.conversation_store
    thread = store.threads.get_or_create({
        "canonical_user_id": "carried-owner", "channel": "test",
        "channel_conversation_id": "carried-projection", "channel_user_id": "carried-owner",
    })
    case = SimpleNamespace(
        agent=agent, store=store, thread=thread, records=[_record(index) for index in range(3)],
        summaries=[], progress=[], stop=False, stop_after_summary=False,
        attrs={CONVERSATION_TRANSCRIPT_AUTHORITATIVE_ATTR: True, "conversation_thread_id": thread.thread_id},
        checkpoint_path=agent.home_paths.owner_compact_dir / "conversations" / f"{thread.thread_id}.jsonl",
    )

    # LLM: 仅在测试内记录原摘要请求并按指定阶段设置停止，不替换检查点或提交链。
    # 函数用途: 返回固定摘要，让调用次数和摘要后取消可被准确核对。
    def summarize(request):
        case.summaries.append(request)
        if case.stop_after_summary:
            case.stop = True
        return _SUMMARY

    monkeypatch.setattr(compact_semantic_summary, "summarize_live_tool_history", summarize)
    return case


# LLM: 被压缩调用的身份来自原 ToolCall，不能以摘要调用的新 request/attempt 补全。
# 函数用途: 创建可在真实 checkpoint 中验证来源边界的完整工具记录。
def _record(index):
    call = canonical_history_call(
        "read_file", {"path": f"evidence-{index}.txt"}, call_id=f"call-{index}",
        run_id="origin-run", attempt_id="origin-attempt", turn_id=f"origin-turn-{index}",
    )
    return {
        **call.to_dict(), "tool": call.tool_name, "ok": True,
        "parameters": dict(call.arguments), "model_parameters": dict(call.arguments),
        "output_preview": f"ORIGINAL_EVIDENCE_{index}", "tool_round": index + 1,
    }


# LLM: helper 只包装原入口，不伪造 thread/检查点；获选 projection 仍由被测真实入口返还。
# 函数用途: 用本例明确的归档与准备身份执行一次跨片压缩。
def _compact(case, *, records=None, **fields):
    return compact_carried_active_turn_archive(
        case.agent, case.store, case.thread, case.records if records is None else records,
        ActiveTurnArchiveCompactRequest(
            task_attributes=case.attrs, request_id="resume-request", attempt_id="resume-attempt",
            task_prompt="继续核对原始材料", **fields,
        ),
    )


# LLM: CAS 前失败允许原熔断记录变化，但摘要覆盖权、游标和原归档不得变化。
# 函数用途: 从磁盘和原可见性入口验证候选没有获得隐藏来源的权限。
def _assert_uncommitted(case):
    current = case.store.threads.require(case.thread.thread_id)
    assert current.compact_generation == 0 and current.compact_checkpoint_id == ""
    assert current.summary == "" and current.compacted_through_message_id == ""
    assert current.compacted_through_byte_offset == 0
    assert committed_compact_checkpoint_chain(case.agent, current) == ()
    assert model_visible_active_turn_tool_calls(case.agent, case.attrs, case.records) == case.records
    return current


# LLM: 完整投影材料、工具和媒体身份须随同一候选提交；真实归档及检查点数字不能被局部估算替代。
# 函数用途: 验证提交使用准确宿主材料及完整请求计量，原工具记录不变。
def test_complete_projection_commits_its_exact_material_and_full_measurement(carried_case):
    case = carried_case
    original = deepcopy(case.records)
    calls, projections = [], []
    frozen = {
        "prompt": "固定宿主要求", "tools": [{"name": "read_file", "input_schema": {"type": "object"}}],
        "media": [{"type": "image", "ref": "prepared-image"}], "runtime_guidance": "同一准备内的引导",
    }

    # LLM: 投影时真实线程仍未提交，记录宿主材料身份并实际估算整份材料，不写检查点。
    # 函数用途: 构造可核对同源性及代次的完整候选投影。
    def project(summary, retained_records, expected_generation):
        assert case.store.threads.require(case.thread.thread_id).compact_generation == 0
        assert not case.checkpoint_path.exists()
        calls.append((summary, retained_records, expected_generation))
        material = {**frozen, "summary": summary, "retained_records": retained_records}
        projection = ConversationCompactProjection(estimate_tokens(material), material)
        projections.append(projection)
        return projection

    result = _compact(
        case, request_projector=project, projected_tokens_before=12_345,
        progress_callback=lambda event: case.progress.append(event),
    )

    assert len(calls) == len(case.summaries) == 1
    assert calls == [(_SUMMARY, (), 1)]
    assert result.compacted and result.request_projection is projections[0]
    assert result.request_projection.material["tools"] is frozen["tools"]
    assert result.request_projection.material["media"] is frozen["media"]
    assert result.projected_tokens_before == 12_345
    assert result.projected_tokens_after == projections[0].projected_tokens
    assert case.records == original
    current = case.store.threads.require(case.thread.thread_id)
    assert result.thread == current and current.compact_generation == 1
    checkpoint, = committed_compact_checkpoint_chain(case.agent, current)
    assert checkpoint["projected_tokens_before"] == 12_345
    assert checkpoint["projected_tokens_after"] == projections[0].projected_tokens
    assert checkpoint["source_tool_refs"][0]["attempt_id"] == "origin-attempt"
    assert model_visible_active_turn_tool_calls(case.agent, case.attrs, case.records) == []
    assert {event["before_tokens"] for event in case.progress} == {12_345}
    assert case.progress[-1]["after_tokens"] == projections[0].projected_tokens


# LLM: 缺失结构化来源身份的工具记录不得被摘要隐藏或乱序，真实检查点只声明已验证来源。
# 函数用途: 逐字段验证未知归档身份被原样保留。
@pytest.mark.parametrize("missing", ["call_id", "run_id", "attempt_id", "turn_id"])
def test_candidate_retains_unknown_archive_identity_in_original_order(carried_case, missing):
    case = carried_case
    unknown = _record(7)
    unknown.pop(missing)
    case.records.insert(1, unknown)
    original = deepcopy(case.records)
    retained = []

    # LLM: 只观察实际保留记录，不补造来源身份；容量返回小值以隔离身份选择合同。
    # 函数用途: 捕获候选保留的未知身份记录及顺序。
    def project(_summary, records, _generation):
        retained.extend(records)
        return ConversationCompactProjection(100, records)

    result = _compact(case, request_projector=project)
    assert result.compacted and case.records == original
    assert retained == [unknown]
    assert result.retained_call_ids == ()
    checkpoint, = committed_compact_checkpoint_chain(case.agent, result.thread)
    assert checkpoint["source_tool_call_ids"] == ["call-0", "call-1", "call-2"]
    assert checkpoint["retained_tool_refs"] == []
    assert model_visible_active_turn_tool_calls(case.agent, case.attrs, case.records) == retained


# LLM: 缺材料或非法计量必须走类型化失败，不能回落到小估算后取得来源覆盖权。
# 函数用途: 验证未知完整投影拒绝提交并保留原失败记账。
@pytest.mark.parametrize("tokens", [None, "unknown", -1, True, 1.5, "missing-material"])
def test_unknown_projection_never_falls_back_to_small_estimate(carried_case, tokens):
    case = carried_case
    projection = (
        None if tokens is None else ConversationCompactProjection(
            1 if tokens == "missing-material" else tokens,
            None if tokens == "missing-material" else object(),
        )
    )
    with pytest.raises(ConversationCompactError) as error:
        _compact(case, request_projector=lambda *_: projection)
    assert error.value.code == "COMPACT_REQUEST_PROJECTION_UNKNOWN"
    current = _assert_uncommitted(case)
    assert current.compact_consecutive_failures == 1 and not case.checkpoint_path.exists()


# LLM: 夹具显式90%得到9000输入上限；恰好等于和超过均拒绝，容量诊断须来自实际完整候选。
# 函数用途: 验证过大候选不提交且报告准确固定开销及进度计量。
@pytest.mark.parametrize("tokens", [9_000, 12_000])
def test_complete_request_at_or_above_trigger_cannot_commit(carried_case, tokens):
    case = carried_case
    projected, measured = [], []

    # LLM: 记录真实摘要与保留来源，固定容量只供边界测试，不替换候选接受门。
    # 函数用途: 提供到线或越线的完整候选计量。
    def project(summary, records, _generation):
        projected.append((summary, list(records)))
        return ConversationCompactProjection(tokens, object())

    # LLM: 宿主只计量入口仅在候选真正拒绝后调用，不写状态，代次仍须来自原压缩计划。
    # 函数用途: 观察固定开销只计量调用并返回明确数值。
    def measure(generation):
        measured.append(generation)
        return ConversationCompactProjection(3_100, object())

    with pytest.raises(ConversationCompactError) as error:
        _compact(case, request_projector=project, fixed_request_projector=measure,
                 progress_callback=case.progress.append)
    assert error.value.code == "COMPACT_CANDIDATE_TOO_LARGE"
    _assert_uncommitted(case)
    assert len(case.summaries) == 1 and not case.checkpoint_path.exists()
    # 失败要留下容量计量：完整请求多大、输入上限（触发线 90%×10000）、摘要与固定开销各占多少、保留几条、试了几个候选。
    # 候选投影器只见真实摘要，不再被拿去投影空摘要；固定开销只走只计量入口。
    (summary, retained), = projected
    assert summary and measured == [1]
    expected = CompactCapacityFacts(
        candidate_tokens=tokens, input_ceiling_tokens=9_000, summary_tokens=estimate_tokens(summary),
        # 没有工具来源，保留 IR 保持 0。
        fixed_tokens=3_100, retained_items=len(retained), retained_ir_items=0, retained_ir_tokens=0,
        candidates_tried=1,
    )
    assert error.value.capacity == expected
    failed, = [event for event in case.progress if event.get("phase") == "failed"]
    assert failed["source_kind"] == "active_turn_tool_archive"
    assert {key: failed[key] for key in COMPACT_CAPACITY_PROGRESS_FIELDS} == asdict(expected)


# 只计量入口缺失或投影异常时固定开销如实缺失（None）：failed 进度不带该字段、不补 0，原错误码与其它计量不变。
# LLM: 固定开销观察缺失或抛错不能伪造零值，也不能遮住原候选容量失败。
# 函数用途: 验证无固定计量时的失败进度如实缺字段且不提交。
@pytest.mark.parametrize("measure", ["missing", "raises"])
def test_rejected_candidate_without_fixed_measurement_leaves_the_field_missing(carried_case, measure):
    case = carried_case

    # LLM: 只模拟可选固定开销投影器失败，候选与原提交链仍真实运行。
    # 函数用途: 为缺失诊断场景抛出本地只计量异常。
    def broken(_generation):
        raise RuntimeError("只计量入口不可用")

    fields = {} if measure == "missing" else {"fixed_request_projector": broken}
    with pytest.raises(ConversationCompactError) as error:
        _compact(case, request_projector=lambda *_: ConversationCompactProjection(12_000, object()),
                 progress_callback=case.progress.append, **fields)
    assert error.value.code == "COMPACT_CANDIDATE_TOO_LARGE"
    assert error.value.capacity.fixed_tokens is None and error.value.capacity.candidate_tokens == 12_000
    failed, = [event for event in case.progress if event.get("phase") == "failed"]
    assert "fixed_tokens" not in failed and failed["candidate_tokens"] == 12_000
    _assert_uncommitted(case)


# LLM: 输出预留使用真实后端配置，上限比较保持严格小于；模型调用仍为本地替身。
# 函数用途: 验证扣除输出预算后物理上限3000、触发线（即接受门）收紧到续发线3000×92%=2760：2759接受、2760及以上拒绝。
@pytest.mark.parametrize("tokens,accepted", [(2_759, True), (2_760, False), (4_000, False)])
def test_actual_backend_output_reserve_limits_the_same_gate(carried_case, tokens, accepted):
    case = carried_case
    case.agent.backend = HttpBackend(BackendOptions(
        api_base="https://example.invalid", api_key="", model_name="offline-capacity",
        max_tokens=7_000, context_window_tokens=10_000,
    ))
    project = lambda *_: ConversationCompactProjection(tokens, object())  # noqa: E731
    if accepted:
        result = _compact(case, request_projector=project)
        assert result.compacted and result.projected_tokens_after == tokens
    else:
        with pytest.raises(ConversationCompactError) as error:
            _compact(case, request_projector=project)
        assert error.value.code == "COMPACT_CANDIDATE_TOO_LARGE"
        _assert_uncommitted(case)
        assert not case.checkpoint_path.exists()


# LLM: 摘要、投影及提交边界停止均丢弃候选且不计失败，未获CAS的检查点不能拥有来源覆盖权。
# 函数用途: 验证停止发生于不同阶段时原始记录可见、代次不前进。
@pytest.mark.parametrize("stop_at", ["summary", "projection", "committing"])
def test_cancellation_discards_projected_material_without_publishing(carried_case, stop_at):
    case = carried_case
    case.stop_after_summary = stop_at == "summary"
    projections = []

    # LLM: 返回同一投影对象并按场景设置测试停止位，不替换取消门。
    # 函数用途: 在完整请求投影期间注入停止。
    def project(*_):
        projections.append(ConversationCompactProjection(100, object()))
        if stop_at == "projection":
            case.stop = True
        return projections[-1]

    # LLM: 只记录真实进度并在指定结构化stage设置停止，不以文案判断阶段。
    # 函数用途: 在提交进度回调处注入可复现的用户停止。
    def progress(event):
        case.progress.append(event)
        if event["stage"] == stop_at:
            case.stop = True

    with pytest.raises(InterruptedError):
        _compact(case, request_projector=project, interrupt_check=lambda: case.stop, progress_callback=progress)
    current = _assert_uncommitted(case)
    assert current.compact_consecutive_failures == 0
    assert len(projections) == (0 if stop_at == "summary" else 1)
    assert case.progress[-1]["stage"] == "candidate_discarded"
    assert case.checkpoint_path.exists() is (stop_at == "committing")


# LLM: 直接抛出的ToolCancelled不依赖停止位，必须按取消传播且不能打开压缩熔断。
# 函数用途: 验证摘要或投影直接取消时不记失败、不提交。
@pytest.mark.parametrize("stop_at", ["summary", "projection"])
def test_typed_cancellation_without_token_state_does_not_open_circuit(carried_case, monkeypatch, stop_at):
    case = carried_case

    # LLM: 只在原摘要请求边界抛类型化取消，不改其它候选状态。
    # 函数用途: 模拟没有停止位变化的摘要取消。
    def cancel_summary(_request):
        raise ToolCancelled("摘要直接取消")

    # LLM: 只在完整候选投影边界抛类型化取消，不能被分类为容量失败。
    # 函数用途: 模拟没有停止位变化的投影取消。
    def cancel_projection(*_args):
        raise ToolCancelled("候选投影直接取消")

    if stop_at == "summary":
        monkeypatch.setattr(compact_semantic_summary, "summarize_live_tool_history", cancel_summary)
    with pytest.raises(ToolCancelled):
        _compact(
            case,
            request_projector=cancel_projection if stop_at == "projection" else None,
            interrupt_check=lambda: False,
            progress_callback=lambda event: case.progress.append(event),
        )
    current = _assert_uncommitted(case)
    assert current.compact_consecutive_failures == 0
    assert not case.checkpoint_path.exists()
    assert case.progress[-1]["stage"] == "candidate_discarded"


# LLM: 检查点写完但CAS前的类型化取消必须保留未提交状态，不因已有文件把候选认成成功。
# 函数用途: 验证提交边界直接取消不会获得摘要或归档覆盖权。
def test_typed_cancellation_at_after_checkpoint_without_token_state_prevents_cas(carried_case):
    case = carried_case

    # LLM: 依据结构化进度92定位原CAS前边界，记录事件后直接抛类型化取消。
    # 函数用途: 在检查点已写后的提交进度处停止。
    def progress(event):
        case.progress.append(event)
        if event["percent"] == 92:
            raise ToolCancelled("checkpoint之后直接取消")

    with pytest.raises(ToolCancelled):
        _compact(
            case,
            request_projector=lambda *_: ConversationCompactProjection(100, object()),
            interrupt_check=lambda: False,
            progress_callback=progress,
        )
    current = _assert_uncommitted(case)
    assert current.compact_consecutive_failures == 0
    assert case.checkpoint_path.exists()
    assert len(case.checkpoint_path.read_text(encoding="utf-8").splitlines()) == 1
    assert any(event["percent"] == 92 for event in case.progress)
    assert case.progress[-1]["stage"] == "candidate_discarded"


# LLM: 投影期间提交另一个真实候选作为胜者，外层旧代CAS必须拒绝且不覆盖获胜线程。
# 函数用途: 验证完整请求投影不能绕过真实代次竞争。
def test_projection_does_not_bypass_real_generation_cas(carried_case):
    case = carried_case
    winner = []

    # LLM: 内层压缩沿真实归档及检查点提交，外层仍持原代快照；只记录内层胜者。
    # 函数用途: 在投影回调内制造真实压缩代次竞争。
    def project(*_):
        winner.append(_compact(case, records=[_record(10)]))
        return ConversationCompactProjection(100, object())

    with pytest.raises(RuntimeError, match="generation changed"):
        _compact(case, request_projector=project)
    current = case.store.threads.require(case.thread.thread_id)
    assert current == winner[0].thread
    checkpoint, = committed_compact_checkpoint_chain(case.agent, current)
    assert checkpoint["source_tool_call_ids"] == ["call-10"]
    assert model_visible_active_turn_tool_calls(case.agent, case.attrs, case.records) == case.records
    assert len(case.checkpoint_path.read_text().splitlines()) == 2


# LLM: 已准备的供应商请求面和已应用摘要须沿原摘要API传递，不重新构造身份或丢失稳定前缀。
# 函数用途: 验证第二代活动压缩继承原工具选择、system、摘要及检查点基线。
def test_existing_provider_surface_and_applied_summary_reach_original_summary_api(carried_case):
    case = carried_case
    first = _compact(case)
    case.thread = first.thread
    tools = ({"name": "read_file", "input_schema": {"type": "object"}},)
    surface = ConversationCompactProviderSurface(
        "原先已准备的稳定前缀", tools, "原先 system 规则",
        (("prompt.tool_recommendations", "原先动态名卡"),),
    )
    interrupt_check = lambda: case.stop  # noqa: E731
    result = _compact(
        case, records=[_record(10)], provider_surface=surface, interrupt_check=interrupt_check,
        request_projector=lambda *_: ConversationCompactProjection(100, object()),
    )
    request = case.summaries[-1]
    assert result.compacted and result.thread.compact_generation == 2
    assert len(case.summaries) == 2
    assert surface.tools is tools
    assert request.tools == ()
    assert request.tool_choice is not None
    assert (request.tool_choice.mode, request.tool_choice.reason) == ("none", "active_turn_summary_no_prefix")
    assert request.system_instruction == surface.system_instruction
    assert request.interrupt_check is interrupt_check
    assert prompt_cache_layout(request.provider_prompt).stable_prefix == surface.stable_prompt_prefix
    history = json.dumps(request.provider_history_messages, ensure_ascii=False)
    assert _SUMMARY in history.replace("\\n", "\n") and "原先动态名卡" in history
    assert request.previous_summary == _SUMMARY
    checkpoint = committed_compact_checkpoint_chain(case.agent, result.thread)[-1]
    assert checkpoint["summary_base_checkpoint_id"] == first.thread.compact_checkpoint_id


# LLM: 任务或回合作用域继承自己的操作证据与检查点，不能被线程全局摘要或证据覆盖。
# 函数用途: 验证局部活动压缩保持作用域隔离和真实来源基线。
@pytest.mark.parametrize("kind", ["task", "turn"])
def test_scoped_active_checkpoint_inherits_its_distinct_evidence_not_global(carried_case, monkeypatch, kind):
    case = carried_case
    monkeypatch.setattr(compact_module, "_summarize", lambda _agent, _previous, _evidence, rows, **_: rows[0].content)
    scope = (CompactScope(kind="task", task_id="detached-task", created_at=1.0) if kind == "task"
             else CompactScope(kind="turn", turn_id="audit-turn"))

    # LLM: 操作证据由真实 transcript merger 从 assistant 行计算，不手填 thread 投影或 checkpoint。
    # 函数用途: 先建立非空全局证据，再建立内容不同的局部证据，供后续活动压缩继承。
    def compact_transcript(selected_scope, count, label):
        rows = tuple(case.store.messages.append({
            "thread_id": case.thread.thread_id, "role": "assistant", "content": label,
            "metadata": {"conversation_request_id": f"{label}-{index}"},
        }) for index in range(count))
        context = AppliedCompactContext(
            case.thread.thread_id, selected_scope,
            resolve_compact_summary_view(case.agent, case.thread, selected_scope),
        )
        source = ConversationCompactSource(
            case.thread, rows, runtime_compact_policy(case.agent), {}, context,
        )
        result = compact_module.prepare_conversation_context(
            case.agent, case.store, case.thread,
            options=compact_module.ConversationCompactOptions(
                source=source, force=True,
                request_projector=lambda view: ConversationCompactProjection(100 if view.is_candidate else 500, object()),
            ),
        )
        assert result.compacted
        case.thread = result.thread
        return result.thread

    global_thread = compact_transcript(THREAD_COMPACT_SCOPE, 1, "全局摘要")
    local_thread = compact_transcript(scope, 2, "局部摘要")
    local = resolve_compact_summary_view(case.agent, local_thread, scope)
    assert global_thread.compact_operation_evidence["assistant_message_count"] == 1
    assert local.operation_evidence["assistant_message_count"] == 2
    assert local.operation_evidence != global_thread.compact_operation_evidence
    context = AppliedCompactContext(local_thread.thread_id, scope, local)

    result = _compact(
        case, compact_context=context,
        request_projector=lambda *_: ConversationCompactProjection(100, object()),
    )

    committed = case.store.threads.require(case.thread.thread_id)
    actual = resolve_compact_summary_view(case.agent, committed, scope)
    assert result.compacted and result.thread == committed and committed.compact_generation == 3
    assert actual.checkpoint_id == committed.compact_checkpoint_id
    assert actual.operation_evidence == context.view.operation_evidence
    assert committed.compact_operation_evidence == global_thread.compact_operation_evidence
    assert committed.summary == global_thread.summary
    assert case.summaries[-1].previous_summary == local.summary
    checkpoint = committed_compact_checkpoint_chain(case.agent, committed)[-1]
    assert checkpoint["summary_base_checkpoint_id"] == local.checkpoint_id
    assert checkpoint["operation_evidence"] == local.operation_evidence


# LLM: 无可复用主请求前缀的活动摘要明确禁止工具选择；只替换HTTP末端，序列化及请求准备真实运行。
# 函数用途: 验证无前缀摘要只发送一次且不携工具定义或重试工具调用。
def test_active_turn_summary_without_prefix_contract_sends_none_without_retry(carried_case, monkeypatch):
    case = carried_case
    case.agent.backend = OpenAICompatibleBackend(BackendOptions(
        api_base="https://api.deepseek.com/v1", api_key="offline", model_name="deepseek-v4-flash",
        max_tokens=1_000, context_window_tokens=10_000, reasoning_control="effort", stream_enabled=False,
    ))
    monkeypatch.setattr(compact_semantic_summary, "summarize_live_tool_history", _real_summarize_live_tool_history)
    payloads = []
    tool = {"type": "function", "function": {
        "name": "read_file", "description": "读取文件", "parameters": {"type": "object", "properties": {}}
    }}

    # LLM: 捕获真实序列化负载；错误地发送工具时回工具调用，让额外重试暴露，不访问外网。
    # 函数用途: 为无工具摘要返回可检查的本地供应商响应。
    def post_json(request):
        payload = json.loads(json.dumps(request.payload))
        payloads.append(payload)
        if payload.get("tools") and payload.get("tool_choice") != "none":
            message = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call-active-compact-retry", "type": "function",
                "function": {"name": "read_file", "arguments": "{}"},
            }]}
            finish_reason = "tool_calls"
        else:
            message = {"role": "assistant", "content": _SUMMARY}
            finish_reason = "stop"
        return {
            "id": "chatcmpl-active-compact", "object": "chat.completion", "created": 1,
            "model": "deepseek-v4-flash",
            "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
        }

    monkeypatch.setattr(http, "post_json", post_json)
    surface = ConversationCompactProviderSurface("主请求稳定前缀", (tool,), "主请求 system 指令")
    result = _compact(
        case, provider_surface=surface,
        request_projector=lambda *_: ConversationCompactProjection(100, object()),
    )

    assert result.compacted
    assert len(payloads) == 1, f"不应触发工具调用后的额外无工具重试：{len(payloads)} 次"
    payload = payloads[0]
    choice = payload.get("tool_choice")
    mode = choice if isinstance(choice, str) else str(
        (choice or {}).get("type") or (choice or {}).get("mode") or ""
    )
    assert mode == "none", f"active-turn 摘要必须明确禁止工具选择：{choice!r}"
    assert not payload.get("tools"), "active-turn 摘要不承诺主请求前缀，不应发送工具定义"


# LLM: 缓存分叉用例共用的主请求材料：原生 IR 按真实顺序排（任务 → 每个调用 → 结果 → 收尾文字），调用身份与 _record 一致。
# 函数用途: 造一份与 carried_case 归档同身份的主请求缓存前缀；ir_call_ids 控制哪些调用出现在主请求 IR 里。
def _fork(case, ir_call_ids=("call-0", "call-1", "call-2"), *, tail=("call-tail",)):
    ir = [UserTurn("# User Task\n继续核对原始材料")]
    for call_id in (*ir_call_ids, *tail):
        index = call_id.rsplit("-", 1)[-1]
        call = canonical_history_call(
            "read_file", {"path": f"evidence-{index}.txt"}, call_id=call_id,
            run_id="origin-run", attempt_id="origin-attempt", turn_id=f"origin-turn-{index}",
        )
        ir += [AssistantTurn(tool_calls=[call]), canonical_history_result(call, f"ORIGINAL_EVIDENCE_{index}")]
    tool = {"name": "read_file", "description": "读取文件", "input_schema": {"type": "object", "properties": {}}}
    return ActiveTurnCacheFork(
        provider_prompt="主请求提示", provider_history_messages=({"role": "user", "content": "之前的历史"},),
        tool_ir_history=tuple(ir), tools=(tool,), system_instruction="主请求 system 指令",
    )


# LLM: 10-05 生产：回合中归档摘要 48 小时命中 0%。有分叉且来源全在主请求 IR 时，摘要必须带主请求的工具、system、之前历史
#   与提示，IR 截到最后一个被替代调用的结果（之后的保留调用不进前缀），tool_choice 交有界发送按 auto 走。
# 函数用途: 钉住回合中归档摘要优先复用主请求缓存前缀。
def test_active_turn_summary_reuses_parent_prefix_when_fork_covers_sources(carried_case):
    case = carried_case
    fork = _fork(case)
    result = _compact(case, cache_fork=fork, request_projector=lambda *_: ConversationCompactProjection(100, object()))

    assert result.compacted
    request = case.summaries[-1]
    assert request.tools == fork.tools and request.tool_choice is None
    assert request.system_instruction == fork.system_instruction and request.provider_prompt == fork.provider_prompt
    assert request.provider_history_messages == fork.provider_history_messages
    sent_call_ids = [item.call_id for item in request.history if hasattr(item, "call_id")]
    assert sent_call_ids == ["call-0", "call-1", "call-2"], "前缀必须截到最后一个被替代调用的结果，保留调用不进前缀"
    assert request.history == fork.tool_ir_history[:len(request.history)], "前缀必须是主请求 IR 的原样开头"
    fallback_text = compact_tool_summary_text(request.fallback_history)
    assert all(f"call-{index}" in fallback_text for index in range(3)), "机械兜底必须覆盖全部被替代来源"
    assert "call-tail" not in fallback_text and "继续核对原始材料" not in fallback_text, (
        "保留调用、任务原文等非来源内容不能进兜底摘要，否则主请求逐代膨胀")


# LLM: 跨片只在归档里的来源不在主请求 IR 中：分叉会漏摘它，必须退回独立摘要（空工具 + none + 来源 IR），不丢来源。
# 函数用途: 钉住来源不全在主请求 IR 时的回退。
def test_active_turn_summary_falls_back_when_a_source_is_archive_only(carried_case):
    case = carried_case
    result = _compact(case, cache_fork=_fork(case, ("call-0", "call-1")),
                      request_projector=lambda *_: ConversationCompactProjection(100, object()))

    assert result.compacted
    request = case.summaries[-1]
    assert request.tools == () and request.tool_choice.reason == "active_turn_summary_no_prefix"
    assert "call-2" in json.dumps([getattr(item, "call_id", "") for item in request.history]) or any(
        "call-2" in json.dumps(item, default=str) for item in request.history), "回退摘要必须带上全部来源"


# LLM: 同一调用编号在主请求 IR 里出现两次时无法证明截断点，按结构化事实回退，不猜哪个才是来源。
# 函数用途: 钉住调用编号重复时的回退。
def test_active_turn_summary_falls_back_when_call_ids_repeat(carried_case):
    case = carried_case
    result = _compact(case, cache_fork=_fork(case, ("call-0", "call-1", "call-2", "call-1")),
                      request_projector=lambda *_: ConversationCompactProjection(100, object()))

    assert result.compacted
    assert case.summaries[-1].tool_choice.reason == "active_turn_summary_no_prefix"


# LLM: 恢复入口在卸掉主请求历史前冻结分叉材料：之前的历史、当前回合 IR、提示原样取自冻结输入，工具与 system 取自
#   同一份完整投影（与真实发送一致）；投影不完整时不给分叉（摘要退回独立请求）。只替身投影函数，不发请求。
# 函数用途: 钉住分叉材料与主请求同源、投影未知时不分叉。
def test_recovery_freezes_parent_prefix_for_active_turn_fork(monkeypatch):
    from agent_py_agent.agent.agent_core import compact_request_recovery as recovery

    projection = SimpleNamespace(status="ready", tools=[{"name": "read_file"}], system_instruction="主请求 system 指令")
    monkeypatch.setattr(recovery, "project_tool_loop_request", lambda _frozen: projection)
    frozen = SimpleNamespace(provider_history_messages=({"role": "user", "content": "之前的历史"},),
                             tool_ir_history=("当前回合 IR",))
    fork = recovery._active_turn_cache_fork("主请求提示", frozen)
    assert fork == ActiveTurnCacheFork(
        provider_prompt="主请求提示", provider_history_messages=frozen.provider_history_messages,
        tool_ir_history=("当前回合 IR",), tools=({"name": "read_file"},), system_instruction="主请求 system 指令",
    )
    projection.status = "unknown"
    assert recovery._active_turn_cache_fork("主请求提示", frozen) is None


# LLM: 实际归档选择、摘要执行、预算与运输都运行，仅模型响应替身；完整来源可复用时不许悄悄换工具或旧尾项。
# 函数用途: 抓跨片归档压缩的完整Responses负载及预算来源，守住同源前缀和最后指令。
@pytest.mark.parametrize("remote", [True, False])
@pytest.mark.parametrize("previous", ["none", "text", "encrypted"])
def test_compactcall_active_archive_wire_and_budget_are_same_source(carried_case, monkeypatch, remote, previous):
    from dataclasses import replace

    from agent_py_agent.agent.backends.base import ProviderRequestOptions
    from agent_py_agent.agent.backends.message_adapter import project_native_history_messages
    from agent_py_agent.agent.conversation import compact_message_source, compact_request_budget
    from agent_py_agent.agent.prompting_parts.cache_layout import CacheStructuredPrompt
    from agent_py_agent.tests.test_compact_remote_provider import BLOCK, _subscription_backend

    case = carried_case
    backend, _, _ = _subscription_backend()
    case.agent.backend = backend
    case.agent.config.model_context_window_tokens = 128_000
    case.agent.config.memory_compact_remote_enabled = remote
    fork = replace(_fork(case, tail=()), provider_prompt=CacheStructuredPrompt("稳定规则", " \n旧动态事实\n "))
    second_tool = {"name": "list_files", "description": "列目录", "input_schema": {"type": "object"}}
    fork = replace(fork, tools=(*fork.tools, second_tool))
    fork = _fork_with_previous_summary(fork, previous)
    payloads, measured = [], []

    # LLM: 只替换Responses运输末端，保存原负载并按结构化压缩触发项返回本地响应。
    # 函数用途: 捕获主请求及压缩请求以核对完整前缀和预算同源。
    def send(_path, payload, _headers, **_options):
        payloads.append(deepcopy(payload))
        output = [BLOCK["item"]] if payload["input"][-1].get("type") == "compaction_trigger" else [
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": _SUMMARY}]}]
        return {"status": "completed", "output": output}

    estimate = compact_message_source.estimate_compact_payload

    # LLM: 先保存可重放的完整预算材料，再调用真实估算器，不用伪造计量代替同源性验证。
    # 函数用途: 记录实际参与预算的消息材料供原序列化器重放。
    def measure(payload):
        measured.append({**payload, "messages": list(deepcopy(list(payload["messages"])))})
        return estimate(payload)

    monkeypatch.setattr(compact_message_source, "estimate_compact_payload", measure)
    monkeypatch.setattr(compact_request_budget, "estimate_compact_payload", measure)
    monkeypatch.setattr(compact_semantic_summary, "summarize_live_tool_history", _real_summarize_live_tool_history)
    backend.request_json = send
    backend.generate(fork.provider_prompt, tools=list(fork.tools),
                     messages=project_native_history_messages(fork.tool_ir_history, fork.provider_history_messages),
                     request_options=ProviderRequestOptions(system_instruction=fork.system_instruction))
    result = _compact(case, cache_fork=fork, request_projector=lambda *_, **_kw: ConversationCompactProjection(100, object()))
    assert result.compacted and len(payloads) == 2 and measured
    main, compact = payloads
    _assert_compactcall_archive_prefix(main, compact, remote)
    # 把预算读取过的同一材料交真实serializer，不能仅比较估算数字或对象身份。
    material = measured[-1]
    assert material["tools"] == list(fork.tools) and material["system_instruction"] == fork.system_instruction
    _assert_compactcall_budget_wire(backend, payloads, material, compact)


# LLM: 主投影会把后置正式摘要前置；构造该IR排序，不复用主请求provider数组。
# 函数用途: 为三臂运输用例注入真实上一代摘要项。
def _fork_with_previous_summary(fork, previous):
    from dataclasses import replace

    from agent_py_agent.agent.agent_core.tool_ir_history import applied_compact_summary_item

    if previous == "none":
        return fork
    item = applied_compact_summary_item("上一代摘要", 3, "synthetic-cipher" if previous == "encrypted" else "")
    return replace(fork, tool_ir_history=(*fork.tool_ir_history, item))


# LLM: 工具排序及旧历史逐字相同才算共享前缀；新控制或摘要要求不能插在任何旧项之前。
# 函数用途: 比较归档压缩与主请求的完整固定负载及尾部要求。
def _assert_compactcall_archive_prefix(main, compact, remote):
    for field in ("instructions", "tools", "tool_choice", "reasoning"):
        assert json.dumps(compact.get(field), ensure_ascii=False) == json.dumps(main.get(field), ensure_ascii=False)
    assert [tool["name"] for tool in compact["tools"]] == ["read_file", "list_files"]
    assert compact["input"][:len(main["input"])] == main["input"]
    tail = compact["input"][-1]
    assert tail == {"type": "compaction_trigger"} if remote else "完整替代摘要" in str(tail)


# LLM: 去掉本次追加的控制项后，真实serializer输入必须与预算所见材料完全相同，不能只用估算值证明同源。
# 函数用途: 重放预算材料并与实际摘要请求比较完整历史。
def _assert_compactcall_budget_wire(backend, payloads, material, compact):
    from agent_py_agent.agent.backends.base import ProviderRequestOptions

    before = len(payloads)
    backend.generate(material["prompt"], messages=material["messages"], tools=material["tools"],
                     request_options=ProviderRequestOptions(system_instruction=material["system_instruction"]))
    assert len(payloads) == before + 1
    projected = payloads[-1]["input"]
    expected = [item for item in compact["input"] if item.get("type") not in {"configuration_update", "compaction_trigger"}]
    assert projected == expected


# LLM: 测试机连续文字压缩的恢复输入可能有view却无摘要IR/provider行；只检查同一适用视图，不伪造来源refs。
# 函数用途: 验证补齐首条摘要的标题/密文与主投影同源，已有载体时不重复。
@pytest.mark.parametrize("encrypted", [False, True])
def test_active_prefix_inherits_view_without_ir_carrier(encrypted):
    from agent_py_agent.agent.agent_core.tool_ir_history import applied_compact_summary_item
    from agent_py_agent.agent.conversation.active_turn_compact import _with_previous_applied_summary
    from agent_py_agent.tests.test_compact_remote_provider import BLOCK, CIPHER

    view = SimpleNamespace(summary="上一代完整文字", generation=2, provider_compaction=BLOCK if encrypted else None)
    request = SimpleNamespace(compact_context=SimpleNamespace(view=view))
    plan = SimpleNamespace(thread=SimpleNamespace(summary="过期文字", compact_generation=1))
    history = (UserTurn("本轮任务"),)
    fork = SimpleNamespace(provider_history_messages=())
    request.cache_fork = fork
    expected = applied_compact_summary_item(view.summary, 2, CIPHER if encrypted else "")
    assert _with_previous_applied_summary(history, plan, request) == (expected, *history)
    assert _with_previous_applied_summary((expected, *history), plan, request) == (expected, *history)
    fork.provider_history_messages = ({"role": "user", "content": "既有历史载体"},)
    assert _with_previous_applied_summary(history, plan, request) == history


# --- P1-2（2026-11-18）：可计量的回合中归档带上上一代原话备份；被容量门拒绝时退回原交接 ---


# 函数用途: 把线程上一代摘要换成带原话备份段、且比 live 交接大的版本。
def _seed_landmarked_previous(case):
    rows = [MessageLogEntry(message_id="msg-req", thread_id="t", role="user", content="原始要求：金额保留两位小数。")]
    previous = summary_with_conversation_landmarks("上一代摘要。" * 300, "", rows, options=LandmarkOptions(2_000)).text
    case.thread = set_thread_summary(case.store.threads, case.thread.thread_id, previous)
    return previous


# 函数用途: 让摘要替身返回一份被接受的 live 交接（经真实接受函数加宿主固定开头）。
def _accepted_handoff(monkeypatch):
    text = _SUMMARY + "；再核对汇总表的合计行与城市排序是否一致，然后写最终报告。" * 3
    handoff = compact_semantic_summary._accept_live_summary(
        compact_semantic_summary.LiveToolHistorySummaryRequest(history=[UserTurn("继续")], backend=None), text,
    )
    monkeypatch.setattr(compact_semantic_summary, "summarize_live_tool_history", lambda _request: handoff)
    return handoff


@pytest.mark.parametrize("rejected", [False, True])
def test_measured_live_handoff_carries_landmarks_and_falls_back_to_plain_when_rejected(
    carried_case, monkeypatch, rejected,
):
    case = carried_case
    previous = _seed_landmarked_previous(case)
    handoff = _accepted_handoff(monkeypatch)
    projected: list[str] = []

    # 函数用途: 记录每次投影的摘要；rejected 时带备份的版本超出输入上限。
    def project(summary, retained, generation, **_extra):
        projected.append(summary)
        return ConversationCompactProjection(50_000 if rejected and LANDMARK_HEADING in summary else 100, object())

    _compact(case, request_projector=project, progress_callback=case.progress.append)
    carried = projected[0]
    assert carried.startswith(handoff) and '- user [msg-req]: "原始要求：金额保留两位小数。"' in carried
    assert estimate_tokens(carried) <= estimate_tokens(previous)
    # 带备份的候选被拒只多一次宿主投影，改投原交接并提交；没被拒就提交带备份的版本。
    assert projected == ([carried, handoff] if rejected else [carried])
    committed = case.store.threads.require(case.thread.thread_id)
    assert committed.compact_generation == 1 and committed.summary == (handoff if rejected else carried)
    # P3-1：成功事件给出提交摘要约占多少与保留条数（只观测）。
    completed = case.progress[-1]
    assert completed["phase"] == "completed" and completed["summary_tokens"] == estimate_tokens(committed.summary)
    assert completed["retained_items"] == len(model_visible_active_turn_tool_calls(case.agent, case.attrs, case.records))


def test_live_carry_does_not_hide_a_rejection_that_the_plain_handoff_also_hits(carried_case, monkeypatch):
    case = carried_case
    _seed_landmarked_previous(case)
    handoff = _accepted_handoff(monkeypatch)
    projected: list[str] = []

    # 函数用途: 两种版本都超出输入上限。
    def project(summary, retained, generation, **_extra):
        projected.append(summary)
        return ConversationCompactProjection(50_000, object())

    with pytest.raises(ConversationCompactError) as raised:
        _compact(case, request_projector=project)
    assert raised.value.code == "COMPACT_CANDIDATE_TOO_LARGE" and projected[1:] == [handoff]
    assert case.store.threads.require(case.thread.thread_id).compact_generation == 0


def test_unmeasured_live_handoff_is_committed_without_carry(carried_case, monkeypatch):
    case = carried_case
    _seed_landmarked_previous(case)
    handoff = _accepted_handoff(monkeypatch)
    # 没有完整请求投影（不可计量）时不带上一代备份，提交的就是原交接。
    result = _compact(case)
    assert result.compacted and case.store.threads.require(case.thread.thread_id).summary == handoff


# --- F03（2026-11-19）：模型在交接里复述地标标题只是普通引文；正式地标段只由宿主从上一代安全来源生成 ---

_FOUR_IDS = tuple(f"msg-req-{index}" for index in range(4))
_ECHO_HEAD = ("[compact-live-handoff.v2]\nuser_requirements: 金额保留两位小数，按城市排序。\n"
              "key_files: evidence-0 到 evidence-3。\nverified_results: 已读取四份证据并核对 12 张表。")
_ECHO_TAIL = ("errors_and_side_effects: shot-3 被拒\npending_user_requests: 汇总表还没生成\n"
              "current_work: 已核对 evidence-0 到 evidence-3。\nnext_step: 读 evidence-4.txt")


# 函数用途: 把线程上一代摘要换成带四条原话备份、filler 控制语义部分大小的版本，返回上一代全文。
def _seed_four_landmarks(case, filler: int = 400) -> str:
    rows = [MessageLogEntry(message_id=message_id, thread_id="t", role="user",
                            content=f"原始要求 {index}：第 {index} 张表金额保留两位小数。")
            for index, message_id in enumerate(_FOUR_IDS)]
    previous = summary_with_conversation_landmarks("上一代摘要。" * filler, "", rows, options=LandmarkOptions(2_000)).text
    case.thread = set_thread_summary(case.store.threads, case.thread.thread_id, previous)
    return previous


# 函数用途: 让模型文本经真实接受函数成为 live 交接，并让摘要替身返回它。
def _model_handoff(monkeypatch, text: str) -> str:
    handoff = compact_semantic_summary._accept_live_summary(
        compact_semantic_summary.LiveToolHistorySummaryRequest(history=[UserTurn("继续")], backend=None), text,
    )
    monkeypatch.setattr(compact_semantic_summary, "summarize_live_tool_history", lambda _request: handoff)
    return handoff


# 函数用途: 数行首的地标标题（宿主解析只认行首）。
def _line_start_headings(text: str) -> int:
    return sum(1 for line in text.splitlines() if line.startswith(LANDMARK_HEADING))


@pytest.mark.parametrize("shape", ["mid_quote", "tail_altered_echo", "inline_text"])
def test_model_echoed_heading_stays_model_text_and_the_host_section_is_unique(carried_case, monkeypatch, shape):
    case = carried_case
    previous = _seed_four_landmarks(case)
    section = previous[previous.index(LANDMARK_HEADING):]
    original_first = next(line for line in section.splitlines() if line.startswith("- user [msg-req-0]"))
    if shape == "mid_quote":
        # 段中复述标题与一条真实旧原话，随后照常给出 failures/unresolved/next_step。
        text = f"{_ECHO_HEAD}\n{LANDMARK_HEADING}\n{original_first}\n{_ECHO_TAIL}"
    elif shape == "tail_altered_echo":
        # 末尾复述完整段，但把一条原话改了：下一代不能把模型改写当成宿主原话继承。
        text = f"{_ECHO_HEAD}\n{_ECHO_TAIL}\n\n" + section.replace("两位小数", "三位小数", 1)
    else:
        text = f"{_ECHO_HEAD}（上一代 {LANDMARK_HEADING} 已读）\n{_ECHO_TAIL}"
    _model_handoff(monkeypatch, text)

    result = _compact(case, request_projector=lambda *_args, **_extra: ConversationCompactProjection(100, object()))
    committed = case.store.threads.require(case.thread.thread_id)
    assert result.compacted and committed.compact_generation == 1
    semantic = semantic_summary_text(committed.summary)
    for line in _ECHO_TAIL.splitlines():
        assert line in semantic
    # 正式段恰好一个；余量充足时四条源 ID 都能被下一代继承，继承到的是宿主原文而不是模型改写。
    assert _line_start_headings(committed.summary) == 1
    inherited = landmark_source(committed.summary, ()).entries
    assert sorted(entry.message_id for entry in inherited) == sorted(_FOUR_IDS)
    assert next(entry.line for entry in inherited if entry.message_id == "msg-req-0") == original_first


def test_model_echoed_heading_without_room_commits_the_quoted_handoff_alone(carried_case, monkeypatch):
    case = carried_case
    _seed_four_landmarks(case, filler=1)
    # 交接比上一代大：没有余量，按原合同不带备份段，提交的就是交接本身；模型的标题行仍只是普通引文。
    text = f"{_ECHO_HEAD}" + "核对细节。" * 300 + f"\n{LANDMARK_HEADING}\n- user [msg-req-0]: \"x\"\n{_ECHO_TAIL}"
    handoff = _model_handoff(monkeypatch, text)
    _compact(case, request_projector=lambda *_args, **_extra: ConversationCompactProjection(100, object()))
    committed = case.store.threads.require(case.thread.thread_id)
    assert committed.compact_generation == 1 and committed.summary == handoff
    assert _line_start_headings(committed.summary) == 0 and landmark_source(committed.summary, ()).entries == ()
    assert "next_step: 读 evidence-4.txt" in semantic_summary_text(committed.summary)
