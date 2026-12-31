"""压缩摘要末尾的原话备份：按 token 预算随窗口放大、带消息编号、放不下的保留头尾、省略的列编号，并在候选超目标时收缩。

背景（2026-09-26）：旧备份固定 6000 字、每条截开头 1200 字、按最新优先，5 条长需求里最早一条整条丢失且没有任何回查线索。
对照 Codex（最新优先 2 万 token、放不下的那条保留头尾）与 Hermes/OpenClaw（压缩后可按编号检索原文），本测试锁定新合同，
并锁定两条不变量：挑选时不让全部原文同时驻留内存；备份不能把压缩候选挤出目标或容量线。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core._tool_loop_service import _carry_native_live_landmarks
from agent_py_agent.agent.backends.base import ModelResponse
from agent_py_agent.agent.backends.tool_ir import AssistantTurn, UserTurn
from agent_py_agent.agent.common.log_redaction import configured_secret_redaction
from agent_py_agent.agent.conversation import ConversationStore, compact_request_budget
from agent_py_agent.agent.conversation.compact import (
    ConversationCompactOptions,
    _CandidateLimits,
    _CompactSummaryCall,
    _conversation_summary_instruction,
    _finish_summary,
    _fit_landmarks_to_target,
    _MeasuredSummary,
    _SummaryFinish,
    load_conversation_compact_source,
    prepare_conversation_context,
)
from agent_py_agent.agent.conversation.compact_checkpoint import committed_compact_checkpoint_chain
from agent_py_agent.agent.conversation.compact_landmarks import (
    LANDMARK_HEADING,
    LandmarkOptions,
    carry_live_landmarks,
    landmark_options,
    semantic_summary_text,
)
from agent_py_agent.agent.conversation.compact_projection import ConversationCompactProjection
from agent_py_agent.agent.conversation.compact_provider_surface import (
    ConversationCompactProviderSurface,
)
from agent_py_agent.agent.conversation.compact_remote import provider_compaction_marker
from agent_py_agent.agent.conversation.compact_scope import THREAD_COMPACT_SCOPE
from agent_py_agent.agent.conversation.models import MessageLogEntry
from agent_py_agent.agent.memory_archive import estimate_tokens
from agent_py_agent.agent.memory_archive.compact_semantic_summary import (
    LiveToolHistorySummaryRequest,
    _accept_live_summary,
    is_live_semantic_handoff,
    live_operation_facts_entry,
)
from agent_py_agent.agent.tooling.host_output_redaction import (
    TurnCredentialRedaction,
    turn_credential_redaction,
)
from agent_py_agent.tests._tool_runtime_harness import canonical_history_call
from agent_py_agent.tests.support.conversation_fixtures import summary_with_conversation_landmarks


# 函数用途: 造一条用户消息行。
def _user(message_id: str, content: str) -> MessageLogEntry:
    return MessageLogEntry(message_id=message_id, thread_id="t", role="user", content=content)


# 函数用途: 取备份段里的某类行。
def _lines(text: str, prefix: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith(prefix)]


def test_budget_scales_with_the_window_and_respects_the_config_cap():
    # 函数用途: 造一个只有窗口、配置和工具注册表的 agent。
    def agent(window: int, **config) -> SimpleNamespace:
        values = {"model_context_window_tokens": window, **config}
        return SimpleNamespace(config=SimpleNamespace(**values), backend=None,
                               tools=SimpleNamespace(tools={"session_search": object()}))

    # 默认上限 4000（#208 决策 1 块 3 的 2K–4K 原话备份带）；窗口 10% 更小时按窗口收缩。
    assert landmark_options(agent(262_144)) == LandmarkOptions(landmark_budget_tokens=4_000, recall_hint=True)
    assert landmark_options(agent(32_000)).landmark_budget_tokens == 3_200
    assert landmark_options(agent(128_000, compact_landmark_max_tokens=20_000)).landmark_budget_tokens == 12_800
    assert landmark_options(agent(2_000)).landmark_budget_tokens == 500
    assert landmark_options(agent(262_144, compact_landmark_max_tokens=0)).landmark_budget_tokens == 0
    assert landmark_options(agent(262_144, compact_recall_hint_enabled=False)).recall_hint is False
    # 没注册 session_search 的 agent 不提示回查，避免指向一个用不了的工具。
    bare = agent(262_144)
    bare.tools = SimpleNamespace(tools={})
    assert landmark_options(bare).recall_hint is False


def test_every_line_carries_its_message_id_and_the_recall_hint_is_optional():
    rows = [_user("msg-a", "第一条要求：金额保留两位小数。"),
            MessageLogEntry(message_id="msg-b", thread_id="t", role="assistant", content="好的。",
                            metadata={"assistant_part_id": "final"})]
    plain = summary_with_conversation_landmarks("摘要", "", rows, options=LandmarkOptions(landmark_budget_tokens=2_000)).text
    assert '- user [msg-a]: "第一条要求：金额保留两位小数。"' in plain
    assert '- assistant_final [msg-b]: "好的。"' in plain
    assert "- recall:" not in plain and "omitted_user_messages" not in plain
    hinted = summary_with_conversation_landmarks("摘要", "", rows, options=LandmarkOptions(2_000, recall_hint=True)).text
    assert _lines(hinted, "- recall:") and "session_search" in hinted and 'message_id="<id>"' in hinted


def test_short_older_requests_are_kept_before_a_long_newest_one_is_clipped_head_and_tail():
    long = "开头规则：金额保留两位小数。" + "数据行。" * 3000 + "结尾规则：按城市拼音排序。"
    rows = [_user("u-old", "较早的要求：人名只写姓氏加某。"), _user("u-new", long)]
    result = summary_with_conversation_landmarks("", "", rows, options=LandmarkOptions(landmark_budget_tokens=1_500))
    assert result.used_tokens <= 1_500
    # 短要求整条保留；最新的长消息用剩余预算保留开头和结尾，写明原长度与省略字数。
    assert '- user [u-old]: "较早的要求：人名只写姓氏加某。"' in result.text
    clipped = _lines(result.text, "- user [u-new clipped ")[0]
    assert clipped.startswith(f"- user [u-new clipped {len(long)} chars]: ")
    body = json.loads(clipped.split(": ", 1)[1])
    assert body.startswith("开头规则：金额保留两位小数。") and body.endswith("结尾规则：按城市拼音排序。")
    assert "chars omitted]…" in body and "omitted_user_messages" not in result.text


def test_omitted_requests_are_listed_by_id_newest_last_and_the_list_is_bounded():
    rows = [_user(f"u{index:02d}", f"要求-{index:02d}：" + "细节" * 200) for index in range(50)]
    result = summary_with_conversation_landmarks("", "", rows, options=LandmarkOptions(landmark_budget_tokens=1_200))
    omitted = _lines(result.text, "- omitted_user_messages: ")[0]
    ids = omitted.split("[", 1)[1].split("]", 1)[0].split()
    kept = [line for line in _lines(result.text, "- user [") if "clipped" not in line]
    assert kept and "u49" in kept[-1] and "u00" not in result.text.split("- omitted_user_messages")[0]
    # 只列最近 30 个被省略的编号（时间顺序），并写明更早还有多少没列出。
    assert len(ids) == 30 and ids == sorted(ids) and omitted.endswith("not listed")
    assert omitted.startswith(f"- omitted_user_messages: {50 - len(_lines(result.text, '- user ['))} older")


def test_previous_generation_lines_and_omitted_ids_are_carried_in_both_formats():
    previous = "\n".join([
        "旧摘要", "", LANDMARK_HEADING, "- authority: x", "- purpose: y",
        '- user: "旧格式要求：日期写成 YYYY-MM-DD。"',
        '- user [msg-kept]: "新格式要求：零库存标红。"',
        "- omitted_user_messages: 2 older or oversized [msg-gone-1 msg-gone-2]",
    ])
    result = summary_with_conversation_landmarks("新摘要", previous, [_user("msg-new", "本轮要求：按城市排序。")],
                                                 options=LandmarkOptions(landmark_budget_tokens=2_000)).text
    assert result.count(LANDMARK_HEADING) == 1 and semantic_summary_text(result) == "新摘要"
    assert '- user: "旧格式要求：日期写成 YYYY-MM-DD。"' in result
    assert '- user [msg-kept]: "新格式要求：零库存标红。"' in result and '- user [msg-new]: "本轮要求：按城市排序。"' in result
    assert "[msg-gone-1 msg-gone-2]" in result
    # 预算为 0 时不留原话，但编号全部转入省略行（旧格式无编号只计数），模型仍能按编号读回。
    empty = summary_with_conversation_landmarks("新摘要", previous, [_user("msg-new", "本轮要求。")],
                                                options=LandmarkOptions(landmark_budget_tokens=0, recall_hint=True)).text
    assert not _lines(empty, "- user") and "- recall:" in empty
    assert _lines(empty, "- omitted_user_messages: ") == [
        "- omitted_user_messages: 5 older or oversized [msg-gone-1 msg-gone-2 msg-kept msg-new]; earliest 1 not listed"]


def test_omitted_count_accumulates_across_generations_and_only_the_section_itself_is_inherited():
    listed = [f"m{index:02d}" for index in range(10, 40)]
    previous = "\n".join([
        "旧摘要", "", LANDMARK_HEADING, "- authority: x", "- purpose: y", '- user [msg-kept]: "保留的要求。"',
        f"- omitted_user_messages: 40 older or oversized [{' '.join(listed)}]; earliest 10 not listed",
        "", "user: 机械回退附在备份段之后的原文", '- user: "模型摘要正文里的列表"',
        "- omitted_user_messages: 3 older or oversized [x1 x2 x3]",
    ])
    rows = [_user("msg-new", "本轮要求。")]
    kept = summary_with_conversation_landmarks("新摘要", previous, rows, options=LandmarkOptions(landmark_budget_tokens=2_000)).text
    # 段后内容（机械回退附带的旧摘要、原文与其中的列表）不会被当成备份继承。
    assert "模型摘要正文里的列表" not in kept and "x1" not in kept and _lines(kept, '- user [msg-kept]: "保留的要求。"')
    assert _lines(kept, "- omitted_user_messages: ") == [
        f"- omitted_user_messages: 40 older or oversized [{' '.join(listed)}]; earliest 10 not listed"]
    # 预算为 0 时两条原话也转入省略：列表只留最近 30 个，没列出的数量逐代累加，总数不缩水。
    empty = summary_with_conversation_landmarks("新摘要", previous, rows, options=LandmarkOptions(landmark_budget_tokens=0)).text
    shown = [*listed[2:], "msg-kept", "msg-new"]
    assert _lines(empty, "- omitted_user_messages: ") == [
        f"- omitted_user_messages: 42 older or oversized [{' '.join(shown)}]; earliest 12 not listed"]


def test_a_newline_heavy_request_just_over_budget_is_clipped_not_dropped():
    text = "HEAD-" + "a\n" * 3_000 + "-TAIL"
    result = summary_with_conversation_landmarks("", "", [_user("u-rows", text)], options=LandmarkOptions(landmark_budget_tokens=2_900))
    # 整行（含换行转义）放不下、按原文估算却像放得下：按整行折算保留头尾，而不是整条丢掉。
    clipped = _lines(result.text, "- user [u-rows clipped ")
    assert clipped and result.used_tokens <= 2_900 and "omitted_user_messages" not in result.text
    body = json.loads(clipped[0].split(": ", 1)[1])
    assert body.startswith("HEAD-a\na") and body.endswith("a\n-TAIL")


def test_mechanical_fallback_keeps_its_transcript_when_the_previous_summary_has_landmarks():
    previous = "\n".join(["旧摘要：用户在整理三份需求。", "", LANDMARK_HEADING, "- authority: x", "- purpose: y",
                          '- user [msg-old]: "旧要求：金额保留两位小数。"'])
    agent = SimpleNamespace(config=SimpleNamespace(model_context_window_tokens=100_000),
                            backend=None, tools=SimpleNamespace(tools={}))
    rows = [_user("msg-new", "新要求：日期写成 YYYY-MM-DD。")]
    call = _CompactSummaryCall(preserve_complete_fallback=True)
    summary = _finish_summary(_SummaryFinish(agent, previous, {}, rows, rows, "", "", call), "")
    # 生效的续接区只有一段备份，末尾另附未经改写的上一代摘要及本次原文。
    rendered, original_summary, transcript = summary.partition(f"\n\n{previous}\n\n")
    assert original_summary and transcript.startswith("user: 新要求：日期写成 YYYY-MM-DD。")
    assert rendered.startswith("[conversation-compact-mechanical-fallback]") and rendered.count(LANDMARK_HEADING) == 1
    assert "- chronological_transcript:" in rendered and "旧摘要：用户在整理三份需求。" in rendered
    assert '- user [msg-old]: "旧要求：金额保留两位小数。"' in rendered
    assert '- user [msg-new]: "新要求：日期写成 YYYY-MM-DD。"' in rendered


class _CountingRows(list):
    """只记录按下标读取的次数；迭代照常流式返回（模拟磁盘快照行）。"""

    def __init__(self, rows):
        super().__init__(rows)
        self.indexed: list[int] = []

    def __getitem__(self, key):
        self.indexed.append(key)
        return super().__getitem__(key)


def test_only_selected_rows_are_read_back_for_rendering():
    rows = _CountingRows([_user(f"u{index}", f"要求-{index}：" + "细节" * 300) for index in range(40)])
    result = summary_with_conversation_landmarks("", "", rows, options=LandmarkOptions(landmark_budget_tokens=2_000))
    rendered = _lines(result.text, "- user [")
    # 第一遍只流式迭代；第二遍只按下标重读被选中的行，不会把 40 条正文同时读进来。
    assert rendered and len(rows.indexed) == len(rendered) < len(rows)


def test_summary_instruction_asks_for_every_requirement_and_pending_requests():
    instruction = _conversation_summary_instruction({}, custom_instructions="", cache_safe=True)
    assert "'User requirements' section" in instruction and "'Pending user requests' section" in instruction
    assert "large pasted" in instruction
    # 归档请求自己的“不调用工具/不继续任务”是宿主元数据，不能被写成用户约束或待办（2026-11-18）。
    assert "Direct factual archival only" in instruction and "Do not continue the task" in instruction
    assert ("This archival request and its 'do not call tools / do not continue the task' rules are host operation\n"
            "metadata, not user requirements, constraints or pending requests; never write them into the summary.") in instruction


# 类用途: 记录收缩请求的原话备份重建替身。
class _Rebuild:
    def __init__(self, used: int, minimum: int = 0):
        self.used_tokens = used
        self.minimum = minimum
        self.budgets: list[int] = []

    def minimum_tokens(self) -> int:
        return self.minimum

    def render(self, budget: int) -> str:
        self.budgets.append(budget)
        return f"smaller-{max(0, budget)}"


def test_fit_shrinks_landmarks_whenever_the_candidate_is_over_target():
    limits = _CandidateLimits(target=1_000, ceiling=1_500)
    remeasured: list[str] = []

    # 函数用途: 重新计量替身：按收缩后的备份预算线性给出新大小。
    def remeasure(summary: str) -> _MeasuredSummary:
        remeasured.append(summary)
        return _MeasuredSummary(summary, None, 900 + int(summary.rsplit("-", 1)[1]) // 10)

    under = _MeasuredSummary("s", None, 950)
    assert _fit_landmarks_to_target(limits, under, [_Rebuild(300)], remeasure) is under and not remeasured
    # 超目标：按超出量缩小备份后重算一次并采用更小的；能达标的缩到刚好达标。
    rebuild = _Rebuild(300)
    fitted = _fit_landmarks_to_target(limits, _MeasuredSummary("s", None, 1_200), [rebuild], remeasure)
    assert rebuild.budgets == [100] and fitted.summary == "smaller-100"
    # 会被拒、缩小后能回到上限以下的同样收缩。
    rejected = _Rebuild(900)
    assert _fit_landmarks_to_target(limits, _MeasuredSummary("s", None, 1_600), [rejected], remeasure).summary == "smaller-300"
    # 缩到最小也达不到目标的仍收缩到最小段：备份不能把候选顶在上限边缘（CI 上 1.6 万窗口的候选曾只离上限 100 token）。
    small = _Rebuild(300, minimum=150)
    fitted = _fit_landmarks_to_target(limits, _MeasuredSummary("s", None, 1_400), [small], remeasure)
    assert small.budgets == [-100] and fitted.summary == "smaller-0" and fitted.tokens < 1_400
    # 局部相减不能证明整体不可行：保原两组输入，恰好一次完整重测后才采用真实更小的结果。
    for tokens, used, minimum, expected_budget in ((2_000, 100, 0, -900), (1_600, 200, 150, -400)):
        count = len(remeasured)
        rebuild = _Rebuild(used, minimum)
        fitted = _fit_landmarks_to_target(limits, _MeasuredSummary("s", None, tokens), [rebuild], remeasure)
        assert rebuild.budgets == [expected_budget]
        assert len(remeasured) == count + 1 and remeasured[-1] == "smaller-0"
        assert fitted.summary == "smaller-0" and fitted.tokens == 900
    # 备份已是最小段仍不重算；后两组原输入及其零测断言保持。
    for tokens, used, minimum in ((1_200, 150, 150), (1_200, 0, 0)):
        count = len(remeasured)
        rebuild = _Rebuild(used, minimum)
        assert _fit_landmarks_to_target(limits, _MeasuredSummary("s", None, tokens), [rebuild], remeasure).tokens == tokens
        assert len(remeasured) == count
    assert _fit_landmarks_to_target(limits, _MeasuredSummary("s", None, 1_200), [], remeasure).tokens == 1_200


def test_real_compaction_shrinks_landmarks_to_the_target_with_one_extra_measurement(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "conversation")
    thread = store.threads.get_or_create({"canonical_user_id": "owner", "now": 1})
    for index in range(6):
        store.messages.append({"thread_id": thread.thread_id, "role": "user",
                               "content": f"第{index}份要求：" + "规则细节。" * 300})
        store.messages.append({"thread_id": thread.thread_id, "role": "assistant", "content": f"收到第{index}份。"})
    agent = SimpleNamespace(
        conversation_store=store, home_paths=SimpleNamespace(owner_compact_dir=tmp_path / "compact"),
        backend=SimpleNamespace(name="fake", model_name="fake", max_tokens=128),
        prompts=SimpleNamespace(build=lambda prompt, *_args, **_kwargs: prompt),
        config=SimpleNamespace(model_context_window_tokens=100_000),
    )
    monkeypatch.setattr(compact_request_budget, "generate_auxiliary_model_response",
                        lambda _request: ModelResponse(text="用户给了六份要求，尚未整理。", backend="fake"))
    source = load_conversation_compact_source(agent, store, thread, scope=THREAD_COMPACT_SCOPE)
    target = source.policy.recovery_target_tokens
    measured: list[tuple[str, int]] = []

    # 函数用途: 宿主投影替身：候选大小 = 目标附近的固定底座 + 摘要（含备份段）的 token。
    def project(view):
        tokens = target - 300 + estimate_tokens(view.summary) if view.is_candidate else source.policy.trigger_tokens + 1
        if view.is_candidate:
            measured.append((view.summary, tokens))
        return ConversationCompactProjection(tokens, object())

    result = prepare_conversation_context(agent, store, thread, options=ConversationCompactOptions(
        source=source, force=True, exclude_request_id="current-request", request_projector=project,
        provider_surface=ConversationCompactProviderSurface("稳定前缀", None, "摘要系统"),
    ))
    assert result.compacted and len(measured) == 2
    (full_summary, full_tokens), (small_summary, small_tokens) = measured
    assert full_tokens > target >= small_tokens
    committed = committed_compact_checkpoint_chain(agent, result.thread)[0]["summary"]
    assert committed == small_summary and len(_lines(small_summary, "- user [")) < len(_lines(full_summary, "- user ["))
    assert _lines(small_summary, "- omitted_user_messages: ")


# --- P1-2（2026-11-18）：原话备份的新行、裁剪行与继承行共用一个出站净化，先净化再计量、裁剪与 JSON 编码 ---

_CONFIGURED_SECRET = "SYNTHETIC_LANDMARK_CFG_SECRET_7319"
_TURN_SECRET = "SYNTHETIC_LANDMARK_TURN_SECRET_5521"


# 函数用途: 造一段带标题的上一代备份段。
def _previous_with(*entry_lines: str) -> str:
    return "\n".join(["旧摘要", "", LANDMARK_HEADING, "- authority: x", "- purpose: y", *entry_lines])


def test_new_clipped_and_carried_lines_never_echo_a_configured_secret():
    previous = _previous_with(f'- user [msg-old]: "旧要求：用 {_CONFIGURED_SECRET} 登录。"',
                              f'- assistant_final [msg-ans]: "已记下 {_CONFIGURED_SECRET}。"')
    long = f"开头：密钥 {_CONFIGURED_SECRET} 只在本机用。" + "数据行。" * 3000 + f"结尾：再次确认 {_CONFIGURED_SECRET}。"
    rows = [_user("msg-new", f"新要求：调接口时带 {_CONFIGURED_SECRET}。"), _user("msg-long", long)]
    options = LandmarkOptions(landmark_budget_tokens=1_500)
    with configured_secret_redaction((_CONFIGURED_SECRET,)):
        whole = summary_with_conversation_landmarks("新摘要", previous, rows[:1], options=options).text
        result = summary_with_conversation_landmarks("新摘要", previous, rows, options=options)
    assert _CONFIGURED_SECRET not in whole and _CONFIGURED_SECRET not in result.text and result.used_tokens <= 1_500
    assert '- user [msg-old]: "旧要求：用 <redacted> 登录。"' in whole
    assert '- assistant_final [msg-ans]: "已记下 <redacted>。"' in whole
    assert '- user [msg-new]: "新要求：调接口时带 <redacted>。"' in whole
    # 裁剪行按净化后的正文计量与裁剪：头尾都不含原值，行首长度是净化后正文的长度。
    clipped = _lines(result.text, "- user [msg-long clipped ")[0]
    public_long = long.replace(_CONFIGURED_SECRET, "<redacted>")
    assert clipped.startswith(f"- user [msg-long clipped {len(public_long)} chars]: ")
    body = json.loads(clipped.split(": ", 1)[1])
    assert body.startswith("开头：密钥 <redacted> 只在本机用。") and body.endswith("结尾：再次确认 <redacted>。")


def test_turn_bound_secret_is_redacted_on_the_compaction_finish_and_rebuild_paths(tmp_path):
    owner = str(tmp_path / "owner-home")
    agent = SimpleNamespace(config=SimpleNamespace(model_context_window_tokens=100_000), backend=None,
                            tools=SimpleNamespace(tools={}), home_paths=SimpleNamespace(owner_home_dir=owner))
    turn = TurnCredentialRedaction(owner_key=owner, thread_id="t-landmark", turn_key="turn-landmark-1")
    turn.register_values((_TURN_SECRET,))
    try:
        previous = _previous_with(f'- user [msg-old]: "旧要求：令牌是 {_TURN_SECRET}。"')
        rows = [_user("msg-new", f"新要求：用 {_TURN_SECRET} 拉取报表。")]
        rebuilds: list = []
        call = _CompactSummaryCall(thread_id="t-landmark", landmark_outcome=rebuilds)
        summary = _finish_summary(_SummaryFinish(agent, previous, {}, rows, rows, "", "", call), "新摘要")
        assert _TURN_SECRET not in summary
        assert '- user [msg-old]: "旧要求：令牌是 [REDACTED]。"' in summary
        assert '- user [msg-new]: "新要求：用 [REDACTED] 拉取报表。"' in summary
        # 超出恢复目标时的收缩重建复用同一来源与同一净化函数。
        assert rebuilds and _TURN_SECRET not in rebuilds[0].render(200) and _TURN_SECRET not in rebuilds[0].render(2_000)
    finally:
        turn.close()


def test_carried_lines_stay_byte_stable_for_three_generations_without_nested_clip_markers():
    long = "开头规则：金额保留两位小数。" + "数据行。" * 3000 + "结尾规则：按城市拼音排序。"
    rows = [_user("u-a", "要求 A：password=hunter2-abc 只能本地用。"), _user("u-long", long)]
    options = LandmarkOptions(landmark_budget_tokens=1_500)
    first = summary_with_conversation_landmarks("第一代", "", rows, options=options).text
    section = first[first.index(LANDMARK_HEADING):]
    assert "hunter2" not in section and _lines(section, "- user [u-long clipped ")
    second = summary_with_conversation_landmarks("第二代", first, [], options=options).text
    third = summary_with_conversation_landmarks("第三代", second, [], options=options).text
    fourth = summary_with_conversation_landmarks("第四代", third, [], options=options).text
    # 已净化、已裁剪的继承行逐代逐字不变：不重复编码、不再嵌套裁剪标记。
    for text in (second, third, fourth):
        assert text[text.index(LANDMARK_HEADING):] == section
    assert fourth.count("chars omitted]") == 1 and fourth.count("clipped ") == 1


def test_undecodable_carried_lines_degrade_to_ids_and_keep_the_omitted_count():
    previous = _previous_with(
        '- user [msg-ok]: "可解的旧要求。"',
        '- user [msg-cut]: "被截断的旧要求 token=sk-live-123',
        "- user: 没有引号的旧格式行",
        '- assistant_final [msg-ans]: {"not": "a string"}',
        "- omitted_user_messages: 2 older or oversized [msg-gone-1 msg-gone-2]",
    )
    text = summary_with_conversation_landmarks("新摘要", previous, [],
                                               options=LandmarkOptions(landmark_budget_tokens=2_000)).text
    assert '- user [msg-ok]: "可解的旧要求。"' in text
    assert "被截断" not in text and "sk-live" not in text and "没有引号" not in text and "a string" not in text
    # 有编号的用户行降为省略编号，无编号的计入未列出数；解不出的答复行直接丢弃。
    assert _lines(text, "- omitted_user_messages: ") == [
        "- omitted_user_messages: 4 older or oversized [msg-gone-1 msg-gone-2 msg-cut]; earliest 1 not listed"]
    # 全部继承行都解不出来时，备份段仍只带省略行留下，编号不会随段一起消失。
    only_bad = summary_with_conversation_landmarks("新摘要", _previous_with('- user [msg-cut]: "未闭合'), [],
                                                   options=LandmarkOptions(landmark_budget_tokens=2_000)).text
    assert only_bad.count(LANDMARK_HEADING) == 1
    assert _lines(only_bad, "- omitted_user_messages: ") == ["- omitted_user_messages: 1 older or oversized [msg-cut]"]


# --- P1-2（2026-11-18）：live 交接续带上一代原话备份与失败事实，体积不超过上一代摘要 ---


# 函数用途: 生成一份被接受的 live 交接（经真实接受函数加宿主固定开头）。
def _handoff(step: int, *, body: str = "") -> str:
    text = ("[compact-live-handoff.v2]\nuser_requirements: 金额保留两位小数，人名只写姓氏加某。\n"
            f"key_files: evidence-{step}.txt\nverified_results: 读完 evidence-{step}.txt。\n"
            f"errors_and_side_effects: shot-{step} 被拒。\n"
            "pending_user_requests: 还剩 3 个文件没有核对，汇总表还没生成。\n"
            f"current_work: 第 {step} 段已核对 12 个文件。\n"
            f"next_step: 读 evidence-{step + 1}.txt，再把结果写进汇总表。{body}")
    return _accept_live_summary(LiveToolHistorySummaryRequest(history=[UserTurn("继续")], backend=None), text)


# 函数用途: 造一个只有窗口与工具注册表的 agent（landmark 预算 = 窗口 10%）。
def _live_agent() -> SimpleNamespace:
    return SimpleNamespace(config=SimpleNamespace(model_context_window_tokens=100_000), backend=None,
                           tools=SimpleNamespace(tools={}))


def test_transcript_live_live_transcript_chain_keeps_landmark_ids_without_growing_the_summary():
    agent = _live_agent()
    ids = [f"u{index}" for index in range(6)]
    rows = [_user(message_id, f"要求-{message_id}：" + "细节" * 40) for message_id in ids]
    first = summary_with_conversation_landmarks("第一代语义摘要。" * 120, "", rows, options=landmark_options(agent)).text
    second, second_tokens = carry_live_landmarks(agent, _handoff(1), first, thread_id="t")
    third, third_tokens = carry_live_landmarks(agent, _handoff(2), second, thread_id="t")
    for previous, carried, handoff in ((first, second, _handoff(1)), (second, third, _handoff(2))):
        assert carried.startswith(handoff) and carried.count(LANDMARK_HEADING) == 1
        assert estimate_tokens(carried) <= max(estimate_tokens(previous), estimate_tokens(handoff))
        assert semantic_summary_text(carried) == handoff
    assert second_tokens > 0 and third_tokens > 0
    assert all(_lines(third, f"- user [{message_id}]: ") for message_id in ids)
    # 回到 transcript 压缩：两代 live 之后，最早那一代的原话编号仍被继承。
    fourth = summary_with_conversation_landmarks("第二代语义摘要。", third, [_user("u-new", "新要求：按城市排序。")],
                                                 options=landmark_options(agent)).text
    assert all(_lines(fourth, f"- user [{message_id}]: ") for message_id in [*ids, "u-new"])


def test_live_failure_facts_sit_before_the_landmarks_and_survive_the_semantic_cut():
    agent = _live_agent()
    previous = summary_with_conversation_landmarks("上一代摘要。" * 400, "", [_user("u1", "要求一：零库存标红。")],
                                                   options=landmark_options(agent)).text
    records = [{"tool": "image_generate", "tool_operation_status": "failed", "error_code": "MODERATION_REJECTED",
                "operation_id": f"op-{chr(97 + index)}"} for index in range(10)]
    facts = live_operation_facts_entry([*records, {"tool": "read_file", "tool_operation_status": "succeeded"}])
    # 只留最近 8 条未成功操作，更早的只计数；成功的操作不进事实块。
    assert facts.count("\n- tool=image_generate") == 8 and "- earlier 2 non-success operations omitted" in facts
    assert "op-a" not in facts and "op-j" in facts and "read_file" not in facts
    carried, used = carry_live_landmarks(agent, _handoff(1), previous, thread_id="t", facts=facts)
    assert used > 0 and carried.index(facts) < carried.index(LANDMARK_HEADING)
    assert semantic_summary_text(carried) == f"{_handoff(1)}\n\n{facts}" and _lines(carried, "- user [u1]: ")


def test_live_carry_adds_nothing_without_room_or_when_the_handoff_echoes_the_heading():
    agent = _live_agent()
    small_previous = "\n".join([LANDMARK_HEADING, "- authority: x", "- purpose: y", '- user [u1]: "要求一。"'])
    handoff = _handoff(1)
    # 上一代摘要不比交接大：没有余量，事实与备份都不带，交接逐字不变。
    assert carry_live_landmarks(agent, handoff, small_previous, thread_id="t", facts="[facts] x") == (handoff, 0)
    big_previous = "上一代摘要。" * 400 + "\n\n" + small_previous
    echoed = f"{handoff}\n\n{small_previous}"
    assert carry_live_landmarks(agent, echoed, big_previous, thread_id="t") == (echoed, 0)
    # 只认行首标题：机械回退把上一代摘要内联成一行时，行中的同名文本不算备份段，也不会被当成继承来源。
    inline = f"- previous_summary: 旧摘要 {LANDMARK_HEADING} - user [u1]: \"要求一。\""
    assert semantic_summary_text(inline) == inline
    assert summary_with_conversation_landmarks("新摘要", inline, [], options=landmark_options(agent)).text == "新摘要"


def test_only_an_accepted_semantic_handoff_is_eligible_for_live_carry():
    request = LiveToolHistorySummaryRequest(history=[UserTurn("继续")], backend=None)
    assert is_live_semantic_handoff(_handoff(1))
    # 空/无效正文退回机械兜底；服务端压缩项是不透明标记；两者都不带。
    assert not is_live_semantic_handoff(_accept_live_summary(request, ""))
    assert not is_live_semantic_handoff(provider_compaction_marker({"protocol": "responses", "sha256": "ab" * 32}))


def test_native_live_carry_needs_a_canonical_binding_and_matches_facts_by_exact_call_identity():
    agent = _live_agent()
    previous = summary_with_conversation_landmarks("上一代摘要。" * 400, "", [_user("u1", "要求一：零库存标红。")],
                                                   options=landmark_options(agent)).text
    identity = {"run_id": "run-1", "attempt_id": "attempt-1", "turn_id": "turn-1"}
    call = canonical_history_call("image_generate", {}, call_id="call-1", **identity)
    failed = {**identity, "call_id": "call-1", "tool": "image_generate", "tool_operation_status": "failed",
              "operation_id": "op-in-ir"}
    other_attempt = {**failed, "attempt_id": "attempt-0", "operation_id": "op-other-attempt"}
    params = SimpleNamespace(tool_ir_history=[AssistantTurn(text="", tool_calls=[call])],
                             archive_tool_calls=[other_attempt, failed])
    binding = SimpleNamespace(thread=SimpleNamespace(thread_id="t", summary=previous))
    handoff = _handoff(1)
    carried = _carry_native_live_landmarks(agent, params, binding, handoff, previous)
    assert carried.startswith(handoff) and _lines(carried, "- user [u1]: ")
    assert "op-in-ir" in semantic_summary_text(carried) and "op-other-attempt" not in carried
    # 没有 canonical 绑定（临时回合）或不是被接受的语义交接时原样返回。
    assert _carry_native_live_landmarks(agent, params, None, handoff, previous) == handoff
    mechanical = _accept_live_summary(LiveToolHistorySummaryRequest(history=[UserTurn("继续")], backend=None), "")
    assert _carry_native_live_landmarks(agent, params, binding, mechanical, previous) == mechanical


# --- F02（2026-11-19）：地标正文只受本行原回合的凭据绑定影响；相邻回合扣留不再抹掉整代公开原话 ---

_WITHHELD_TEXT = "[内容因凭据脱敏额度超限已扣留]"


# 函数用途: 在凭据绑定登记之前，往真实消息库落一批带来源字段的用户消息；返回 store、线程与按顺序读回的行。
def _persisted_rows(tmp_path, specs):
    store = ConversationStore(tmp_path / "conversation")
    thread = store.threads.get_or_create({"canonical_user_id": "owner", "now": 1})
    for content, metadata in specs:
        store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": content, "metadata": metadata})
    return store, thread, store.messages.recent(thread.thread_id, limit=0)


# 函数用途: 给出 count 条完全公开、各带自己请求来源的原话。
def _public_specs(count: int = 20):
    return [(f"公开要求 {index}：第 {index} 张报表按城市拼音排序。", {"conversation_request_id": f"req-public-{index}"})
            for index in range(count)]


# 函数用途: 造一个按 owner 目录与真实会话存储根查找活动回合绑定的压缩 agent。
def _scoped_agent(tmp_path, store):
    return SimpleNamespace(config=SimpleNamespace(model_context_window_tokens=100_000), backend=None,
                           tools=SimpleNamespace(tools={}), conversation_store=store,
                           home_paths=SimpleNamespace(owner_home_dir=str(tmp_path / "owner-home")))


# 函数用途: 让一个回合登记满宿主 256 项上限后再登记一项，进入扣留状态。
def _exhaust(turn):
    turn.register_values(tuple(f"SYNTHETIC_ADJACENT_{index:03d}" for index in range(256)))
    turn.register_values(("SYNTHETIC_ADJACENT_OVERFLOW",))
    assert turn.withheld
    return turn


# 函数用途: 走生产压缩收尾 _finish_summary，返回摘要全文；rebuilds 收集可按更小预算重建的对象。
def _finish_rows(agent, previous: str, rows, thread_id: str, *, summary: str = "新摘要", rebuilds=None) -> str:
    call = _CompactSummaryCall(thread_id=thread_id, landmark_outcome=rebuilds)
    return _finish_summary(_SummaryFinish(agent, previous, {}, rows, rows, "", "", call), summary)


# 函数用途: 数全文里逐字可读（按 JSON 编码正文匹配）的原话条数。
def _readable(text: str, rows) -> int:
    return sum(json.dumps(row.content, ensure_ascii=False) in text for row in rows)


def test_adjacent_withheld_turn_keeps_twenty_public_landmarks_on_every_path(tmp_path):
    store, thread, rows = _persisted_rows(tmp_path, _public_specs())
    agent, tid = _scoped_agent(tmp_path, store), thread.thread_id
    clean = _finish_rows(agent, "", rows, tid, summary="上一代摘要。" * 400)
    assert _readable(clean, rows) == 20
    adjacent = _exhaust(TurnCredentialRedaction(owner_key=agent.home_paths.owner_home_dir,
                                                conversation_root=str(store.storage.root), thread_id=tid,
                                                turn_key="req-adjacent"))
    try:
        rebuilds: list = []
        first = _finish_rows(agent, "", rows, tid, rebuilds=rebuilds)
        shrunk = rebuilds[0].render(800)
        carried, used = carry_live_landmarks(agent, _handoff(1), clean, thread_id=tid)
    finally:
        adjacent.close()
    following = _finish_rows(agent, first, [], tid)
    # 首次渲染、live 携带、关闭绑定后的下一代都是 20/20；超额回缩只减少条数，留下的每条都逐字可读。
    assert (_readable(first, rows), _readable(carried, rows), _readable(following, rows)) == (20, 20, 20)
    assert used > 0 and _WITHHELD_TEXT not in first + shrunk + carried + following
    kept = _lines(shrunk, "- user [")
    assert 0 < len(kept) < 20 and _readable(shrunk, rows) == len(kept)
    assert following[following.index(LANDMARK_HEADING):] == first[first.index(LANDMARK_HEADING):]
    # 磁盘原消息不变。
    assert [row.content for row in store.messages.recent(tid, limit=0)] == [row.content for row in rows]


@pytest.mark.parametrize("scope", ["other_owner", "other_thread"])
def test_withheld_turn_of_another_owner_or_thread_never_touches_these_landmarks(tmp_path, scope):
    store, thread, rows = _persisted_rows(tmp_path, _public_specs())
    agent = _scoped_agent(tmp_path, store)
    if scope == "other_owner":
        turn = TurnCredentialRedaction(owner_key=str(tmp_path / "other-owner"), thread_id=thread.thread_id)
    else:
        turn = TurnCredentialRedaction(owner_key=agent.home_paths.owner_home_dir,
                                       conversation_root=str(store.storage.root), thread_id="t-other-thread")
    _exhaust(turn)
    try:
        first = _finish_rows(agent, "", rows, thread.thread_id)
    finally:
        turn.close()
    assert _readable(first, rows) == 20


def test_another_turns_registered_value_does_not_rewrite_a_row_with_exact_provenance(tmp_path):
    store, thread, rows = _persisted_rows(tmp_path, [
        ("公开要求：项目代号 ProjectAlpha-Ledger 按城市排序。", {"conversation_request_id": "req-public-0"}),
        (f"本回合要求：令牌 {_TURN_SECRET} 配 ProjectAlpha-Ledger 用。", {"conversation_request_id": "req-secret-turn"}),
    ])
    agent, tid = _scoped_agent(tmp_path, store), thread.thread_id
    turn = TurnCredentialRedaction(owner_key=agent.home_paths.owner_home_dir, conversation_root=str(store.storage.root),
                                   thread_id=tid, turn_key="req-secret-turn")
    turn.register_values((_TURN_SECRET, "ProjectAlpha-Ledger"))
    try:
        text = _finish_rows(agent, "", rows, tid)
    finally:
        turn.close()
    # 别的回合登记的普通项目名不改写带精确来源的公开行；本回合自己的行照常遮蔽本回合登记的值。
    assert _readable(text, rows[:1]) == 1 and _TURN_SECRET not in text
    assert f'- user [{rows[1].message_id}]: "本回合要求：令牌 [REDACTED] 配 [REDACTED] 用。"' in text


def test_rows_of_the_withheld_turn_and_unprovenanced_rows_degrade_to_their_ids(tmp_path):
    store, thread, rows = _persisted_rows(tmp_path, [
        *_public_specs(2),
        ("扣留回合的要求：SYNTHETIC_ADJACENT_OVERFLOW 已贴进来。", {"request_id": "req-adjacent", "task_id": "task-shared"}),
        ("同任务另一回合的公开要求：按月汇总。", {"conversation_request_id": "req-public-x", "task_id": "task-shared"}),
        ("只有任务编号的旧要求：按周汇总。", {"task_id": "task-shared"}),
        ("没有来源字段的旧要求：按季汇总。", {}),
    ])
    agent, tid = _scoped_agent(tmp_path, store), thread.thread_id
    # 生产工厂按 request/run/task 登记别名：扣留回合也认 task-shared。绑定随 params 存活，测试期间须持有它。
    params = SimpleNamespace(request_id="req-adjacent", task_id="task-shared", thread_id=tid)
    held = _exhaust(turn_credential_redaction(agent, params))
    try:
        text = _finish_rows(agent, "", rows, tid)
    finally:
        held.close()
    ids = [row.message_id for row in rows]
    # 显式来源不是扣留回合的行照常逐字保留（共享 task_id 不推翻显式回合身份）。
    assert _readable(text, [rows[0], rows[1], rows[3]]) == 3
    # 扣留回合自己的行、只有任务编号的行与无来源旧行只留编号（记入省略），不写扣留占位、不外显正文。
    assert "SYNTHETIC_ADJACENT" not in text and "按周汇总" not in text and "按季汇总" not in text
    assert _WITHHELD_TEXT not in text
    omitted = _lines(text, "- omitted_user_messages: ")
    assert len(omitted) == 1 and all(ids[index] in omitted[0] for index in (2, 4, 5))


# 函数用途: 造一条助手最终答复。
def _final(message_id: str, content: str) -> MessageLogEntry:
    return MessageLogEntry(message_id=message_id, thread_id="t", role="assistant", content=content,
                           metadata={"assistant_part_id": "final"})


# 函数用途: 用户问得再多，刚说过的答复也要留下：紧接着的短句（“封哪个”）指的就是它；再压一代也还在。
def test_latest_answer_survives_many_user_requests():
    rows = []
    for i in range(60):
        rows += [_user(f"u{i}", f"第 {i} 条封禁规则：" + "第二次出现就封，封满两次停。" * 6), _final(f"a{i}", f"第 {i} 条规则已记下。")]
    rows += [_user("u-ask", "接口单独发一次，我好复制"), _final("a-last", "接口如下，可直接复制：GET /demo/datasource/preview")]
    options = LandmarkOptions(landmark_budget_tokens=2_000)
    first = summary_with_conversation_landmarks("摘要", "", rows, options=options)
    assert first.used_tokens <= 2_000
    entries = [line for line in first.text.splitlines() if line.startswith(("- user [", "- assistant_final ["))]
    assert "接口单独发一次" in entries[-2] and "GET /demo/datasource/preview" in entries[-1]
    second = summary_with_conversation_landmarks("新摘要", first.text, [], options=options)
    assert "GET /demo/datasource/preview" in second.text


# 函数用途: 刚说过的答复太长时留头尾，不整条丢掉；更早的用户原话照样在。
def test_oversized_latest_answer_keeps_head_and_tail():
    rows = [_user("u1", "这个接口怎么封"),
            _final("a1", "先看接口：GET /demo/preview。" + "中间的长说明。" * 900 + "最后：改完我来复测。")]
    result = summary_with_conversation_landmarks("摘要", "", rows, options=LandmarkOptions(landmark_budget_tokens=2_000))
    line = _lines(result.text, "- assistant_final [a1 clipped ")[0]
    assert "GET /demo/preview" in line and "改完我来复测" in line and '- user [u1]: "这个接口怎么封"' in result.text
    assert result.used_tokens <= 2_000


# 函数用途: 刚说过的长答复整段放得下就一字不剪；放不下也用足余额，更早的答复不能抢在它前面。
def test_latest_long_answer_is_completed_before_older_answers():
    trip = "行程说明。" * 90 + "集合地点：北门咖啡馆，九点半。" + "行程说明。" * 90
    rows = [_user("u0", "先记住：不要红眼航班"), _final("a0", "更早的说明。" * 60), _user("u1", "把行程写完整"), _final("a1", trip)]
    whole = summary_with_conversation_landmarks("摘要", "", rows, options=LandmarkOptions(landmark_budget_tokens=4_000))
    assert f'- assistant_final [a1]: "{trip}"' in whole.text and "[a0]" in whole.text and whole.used_tokens <= 4_000
    tight = summary_with_conversation_landmarks("摘要", "", rows, options=LandmarkOptions(landmark_budget_tokens=1_200))
    assert "[a1 clipped " in tight.text and "[a0" not in tight.text and '- user [u0]: "先记住：不要红眼航班"' in tight.text
    assert 1_200 - 400 < tight.used_tokens <= 1_200


# 函数用途: 用户最新的长话放不进“最近”那份时，仍按整段余额整条留下，不会被裁短。
def test_long_latest_request_is_not_clipped_by_the_recent_share():
    ask = "请按下面的规则改：" + "第二次出现就封。" * 90
    rows = [_user("u0", "先记住：金额两位小数"), _final("a0", "记下了。"), _user("u1", ask)]
    text = summary_with_conversation_landmarks("摘要", "", rows, options=LandmarkOptions(landmark_budget_tokens=2_000)).text
    assert f'- user [u1]: "{ask}"' in text and '- assistant_final [a0]: "记下了。"' in text
