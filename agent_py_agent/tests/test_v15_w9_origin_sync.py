"""从真实后台提交入口核对外发索引、原会话同步与重投。"""
from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import origin_notice_sync
from agent_py_agent.agent.conversation.background_delivery import (
    BackgroundDeliveryDependencies,
    FrozenOwnerDelivery,
    deliver_thread_attention,
    frozen_owner_delivery,
    record_background_response,
)
from agent_py_agent.agent.conversation.channels import DeliveryContext
from agent_py_agent.agent.conversation.execution_threads import ensure_execution_thread
from agent_py_agent.agent.conversation.models import ChannelBinding, ConversationThread
from agent_py_agent.agent.conversation.origin_notice_sync import (
    NOTICE_TEXT_CHARS,
    visible_line,
    window_thread,
)
from agent_py_agent.agent.conversation.outbound_message_index import OutboundMessageIndex
from agent_py_agent.agent.conversation.store import ConversationStore


class _Transport:
    def __init__(self, status="sent", *, components=()):
        self.status, self.components, self.calls = status, components, []

    def declares_channel(self, channel):
        return channel == "feishu"

    def declared_proactive(self, channel):
        return channel == "feishu"

    def deliver(self, context, envelope):
        self.calls.append((context, envelope))
        return SimpleNamespace(content=envelope.content, receipt_id="transport-receipt",
            channel=context.channel, target=context.target, evidence_refs=envelope.evidence_refs,
            delivery_status=self.status, component_receipts=self.components)


def _setup(tmp_path, *, status="sent", components=()):
    store = ConversationStore(tmp_path / "conversations")
    source = ConversationThread(thread_id="thread-origin", canonical_user_id="owner-a",
        owner_id="owner-a", owner_home=str(tmp_path),
        channel_bindings=(ChannelBinding(channel="feishu", channel_conversation_id="oc_main",
                                        channel_user_id="ou_main", canonical_user_id="owner-a", thread_id="thread-origin"),))
    store.threads.write(source)
    agent = SimpleNamespace(conversation_store=store,
        home_paths=SimpleNamespace(owner_id="owner-a", owner_home_dir=tmp_path, owner_kind="personal"))
    execution = ensure_execution_thread(agent, source.thread_id, "operation-a", kind="scheduled")
    wake = store.wakes.raise_signal({"thread_id": execution.thread_id, "reason": "scheduled_progress_report",
        "root_task_id": "task-a", "evidence_refs": ["artifact://report-a"],
        "metadata": {"workflow_run_id": "workflow-run-a"}})
    request = SimpleNamespace(thread_id=execution.thread_id, task_id="task-a", reason=wake.reason,
        conversation_turn_id="turn-a", wake_signal=wake.to_dict())
    transport = _Transport(status, components=components)
    deps = BackgroundDeliveryDependencies(agent, store, transport, lambda request: "active")
    context = DeliveryContext(channel="feishu", target="ou_main", conversation_id="oc_main",
        thread_id=execution.thread_id, task_id=request.task_id, idempotency_key="delivery-a")
    return deps, request, context, source


def _send(deps, request, context, text="主动报告：第 2 条已完成。", **options):
    return record_background_response(deps, request, context, text, deliver=True,
                                      delivery_reason="non_subagent_completion", **options)


def test_success_binds_canonical_message_and_syncs_origin_once(tmp_path):
    deps, request, context, origin = _setup(tmp_path)
    first = _send(deps, request, context)
    row, errors = deps.store.messages.by_id_report(context.thread_id, first.message_id)
    assert errors == []
    assert row.channel_message_id == "transport-receipt"
    assert row.metadata["workflow_run_id"] == "workflow-run-a"
    indexed = OutboundMessageIndex(tmp_path).lookup("transport-receipt", channel="feishu", chat_id="oc_main")
    assert indexed["conversation_message_id"] == first.message_id
    assert indexed["workflow_run_id"] == "workflow-run-a"
    notices = deps.store.messages.recent(origin.thread_id, limit=10)
    assert len(notices) == 1
    assert "第 2 条已完成" in notices[0].content
    assert notices[0].metadata["origin_notice"]["conversation_message_id"] == first.message_id
    assert notices[0].metadata["origin_notice"]["evidence_refs"] == ["artifact://report-a"]
    _send(deps, request, context, frozen_retry=FrozenOwnerDelivery(content=first.content,
        external_sent=True, receipt_id="transport-receipt"))
    assert len(deps.channels.calls) == 1
    assert len(deps.store.messages.recent(origin.thread_id, limit=10)) == 1


# 日报这类长消息，用户看得到全文，不引用也会问到最后一条；特别长的才截，并写明后面没有记。
def test_long_notice_is_known_to_the_end_and_a_huge_one_says_what_is_missing(tmp_path):
    report = "日报。" + "".join(f"{i}. 这台机器一切正常。" for i in range(1, 200)) + "最后一条：证书这周续期。"
    assert 600 < len(report) < NOTICE_TEXT_CHARS
    deps, request, context, origin = _setup(tmp_path / "long")
    _send(deps, request, context, report)
    assert deps.store.messages.recent(origin.thread_id, limit=10)[0].content.startswith("[主动通知摘要]\n" + report + "\n{")
    huge = report * 3
    deps, request, context, origin = _setup(tmp_path / "huge")
    _send(deps, request, context, huge)
    kept = deps.store.messages.recent(origin.thread_id, limit=10)[0].content
    assert kept.startswith(f"[主动通知摘要]\n{huge[:NOTICE_TEXT_CHARS]}\n（原消息共 {len(huge)} 字，这里只有开头 {NOTICE_TEXT_CHARS} 字")


# 旧版记完 600 字、还没办完就被升级打断：新版接着办时正文更长，不能当成记录损坏一直重试。
def test_notice_half_done_by_an_older_version_is_finished_after_the_update(tmp_path, monkeypatch):
    deps, request, context, origin = _setup(tmp_path)
    report = "日报。" + "一切正常。" * 300

    def older(store, thread_id, channel, text, *, key, tail="", notice=None):
        store.messages.append_once({"thread_id": thread_id, "role": "assistant", "channel": channel,
            "content": "[主动通知摘要]\n" + text[:600] + tail, "metadata": {"origin_notice": notice or {}}}, dedupe_key=f"origin_notice:{key}")
        raise OSError("killed")
    with monkeypatch.context() as patched:
        patched.setattr(origin_notice_sync, "note_in_window", older)
        with pytest.raises(OSError):
            _send(deps, request, context, report)
    pending = deps.store.wakes.pending_one(request.wake_signal["wake_signal_id"])
    assert _send(deps, request, context, report, frozen_retry=frozen_owner_delivery(pending.metadata["owner_delivery"])).persisted
    assert len(deps.channels.calls) == 1
    assert report in deps.store.messages.recent(origin.thread_id, limit=10)[-1].content


def test_component_provider_ids_not_internal_receipt_hash_are_indexed(tmp_path):
    components = ({"phase": "send_confirmed", "effect_outcome": "confirmed", "provider_message_id": "om_provider_a"},
                  {"phase": "send_confirmed", "effect_outcome": "confirmed", "provider_message_id": "om_provider_b"},
                  {"phase": "unknown", "effect_outcome": "unknown", "provider_message_id": "om_uncertain"})
    deps, request, context, _ = _setup(tmp_path, components=components)
    commit = _send(deps, request, context)
    row, _ = deps.store.messages.by_id_report(context.thread_id, commit.message_id)
    assert row.channel_message_id == "om_provider_a"
    assert row.metadata["channel_message_ids"] == ["om_provider_a", "om_provider_b"]
    index = OutboundMessageIndex(tmp_path)
    assert index.lookup("om_provider_b", channel="feishu", chat_id="oc_main")["receipt_id"] == "transport-receipt"
    assert index.lookup("om_uncertain", channel="feishu", chat_id="oc_main") is None
    assert index.lookup("transport-receipt", channel="feishu", chat_id="oc_main") is None


@pytest.mark.parametrize("status", ["failed", "unknown", "rejected", "suppressed"])
def test_unsuccessful_send_has_no_index_or_delivered_notice(tmp_path, status):
    deps, request, context, origin = _setup(tmp_path, status=status)
    _send(deps, request, context)
    assert OutboundMessageIndex(tmp_path).lookup("transport-receipt", channel="feishu", chat_id="oc_main") is None
    assert deps.store.messages.recent(origin.thread_id, limit=10) == []


def test_index_failure_after_send_uses_original_frozen_receipt_for_repair(tmp_path, monkeypatch):
    deps, request, context, origin = _setup(tmp_path)
    original = OutboundMessageIndex.record
    def fail(*args, **kwargs):
        raise OSError("simulated local write error")
    monkeypatch.setattr(OutboundMessageIndex, "record", fail)
    with pytest.raises(OSError):
        _send(deps, request, context)
    pending = deps.store.wakes.pending_one(request.wake_signal["wake_signal_id"])
    frozen = pending.metadata["owner_delivery"]
    assert frozen["external_sent"] is True
    monkeypatch.setattr(OutboundMessageIndex, "record", original)
    commit = _send(deps, request, context, frozen_retry=frozen_owner_delivery(frozen))
    assert commit.persisted
    assert len(deps.channels.calls) == 1
    assert len(deps.store.messages.recent(origin.thread_id, limit=10)) == 1


def test_same_origin_full_message_is_not_duplicated_by_summary(tmp_path):
    deps, request, context, origin = _setup(tmp_path)
    context = replace(context, thread_id=origin.thread_id)
    commit = _send(deps, request, context)
    rows = deps.store.messages.recent(origin.thread_id, limit=10)
    assert [row.message_id for row in rows] == [commit.message_id]


def test_target_mode_notice_uses_original_thread_not_newest_binding(tmp_path):
    deps, request, context, origin = _setup(tmp_path)
    changed = ConversationThread(thread_id="thread-new-chat", canonical_user_id="owner-a",
        owner_id="owner-a", owner_home=str(tmp_path),
        channel_bindings=(ChannelBinding(channel="feishu", channel_conversation_id="oc_other", channel_user_id="ou_other", canonical_user_id="owner-a", thread_id="thread-new-chat"),))
    deps.store.threads.write(changed)
    _send(deps, request, replace(context, target="oc_explicit", conversation_id="oc_explicit"))
    assert len(deps.store.messages.recent(origin.thread_id, limit=10)) == 1
    assert deps.store.messages.recent(changed.thread_id, limit=10) == []
    assert OutboundMessageIndex(tmp_path).lookup("transport-receipt", channel="feishu", chat_id="oc_explicit") is not None


def test_tool_mirror_indexes_every_confirmed_provider_message_without_resending(tmp_path):
    from agent_py_agent.agent.conversation.background_delivery import mirror_message_tool_deliveries

    deps, request, context, origin = _setup(tmp_path)
    deliveries = tuple({'content': f'正文 {n}', 'receipt_id': f'local-receipt-{n}',
        'component_receipts': [{'phase': 'send_confirmed', 'effect_outcome': 'confirmed',
                                'provider_message_id': f'om_tool_{n}'}]} for n in range(2))
    commit = mirror_message_tool_deliveries(deps, request, context, deliveries,
                                           delivery_reason='scheduled_message_tool_delivery')
    assert deps.channels.calls == []
    index = OutboundMessageIndex(tmp_path)
    for n in range(2):
        entry = index.lookup(f'om_tool_{n}', channel='feishu', chat_id='oc_main')
        assert entry is not None and entry['conversation_message_id'] == commit.message_id
    assert len(deps.store.messages.recent(origin.thread_id, limit=10)) == 1


def test_origin_notice_failure_repairs_after_restart_without_external_send(tmp_path, monkeypatch):
    deps, request, context, origin = _setup(tmp_path)
    append = deps.store.messages.append_once

    def fail_notice(payload, **kwargs):
        if payload['thread_id'] == origin.thread_id:
            raise OSError('simulated origin notice failure')
        return append(payload, **kwargs)

    monkeypatch.setattr(deps.store.messages, 'append_once', fail_notice)
    with pytest.raises(OSError, match='origin notice'):
        _send(deps, request, context)
    pending = deps.store.wakes.pending_one(request.wake_signal['wake_signal_id'])
    frozen = frozen_owner_delivery(pending.metadata['owner_delivery'])
    assert frozen.external_sent is True
    # 重启式重新打开所有本地Store，而不是复用旧Store的缓存。
    reopened = ConversationStore(deps.store.storage.root)
    deps = replace(deps, store=reopened)
    deps.agent.conversation_store = reopened
    commit = _send(deps, request, context, frozen_retry=frozen)
    assert commit.persisted and len(deps.channels.calls) == 1
    assert len(reopened.messages.recent(origin.thread_id, limit=10)) == 1


# LLM: 运输替身只确认一次外发；canonical与索引、原会话均使用真实临时Store，不声称飞书公网可达。
# 函数用途: 验证没有chat ID的actor目标不能在已发送后因群地址解析失败。
@pytest.mark.parametrize("target", ["ou_main", "user@example.invalid"])
def test_actor_target_without_conversation_id_commits_once(tmp_path, target):
    deps, request, context, origin = _setup(tmp_path)
    context = replace(context, target=target, conversation_id="")
    commit = _send(deps, request, context)
    assert commit.persisted and len(deps.channels.calls) == 1
    row, errors = deps.store.messages.by_id_report(context.thread_id, commit.message_id)
    assert errors == [] and row.metadata["channel_message_ids"] == ["transport-receipt"]
    indexed = OutboundMessageIndex(tmp_path).lookup("transport-receipt", channel="feishu", chat_id=target)
    assert indexed is not None and indexed["conversation_message_id"] == commit.message_id
    assert len(deps.store.messages.recent(origin.thread_id, limit=10)) == 1
    _send(deps, request, context, frozen_retry=FrozenOwnerDelivery(
        content=commit.content, external_sent=True, receipt_id="transport-receipt"))
    assert len(deps.channels.calls) == 1
    assert len(deps.store.messages.recent(origin.thread_id, limit=10)) == 1


# LLM: 证据列表来自冻结信封，canonical必须完整保存；索引预算不足不得变成重发或丢失原会话通知。
# 函数用途: 反证超过32条证据时确定性投影错误不破坏已完成交付。
def test_oversized_evidence_projection_does_not_fail_committed_delivery(tmp_path, caplog):
    deps, request, context, origin = _setup(tmp_path)
    refs = tuple(f"artifact://report-{number}" for number in range(33))
    commit = _send(deps, request, context, frozen_retry=FrozenOwnerDelivery(content="主动报告", evidence_refs=refs))
    assert commit.persisted and len(deps.channels.calls) == 1
    row, errors = deps.store.messages.by_id_report(context.thread_id, commit.message_id)
    assert errors == [] and row.metadata["evidence_refs"] == list(refs)
    assert OutboundMessageIndex(tmp_path).lookup("transport-receipt", channel="feishu", chat_id="oc_main") is None
    notices = deps.store.messages.recent(origin.thread_id, limit=10)
    assert len(notices) == 1 and notices[0].metadata["origin_notice"]["evidence_refs"] == list(refs)
    assert any("canonical" in record.getMessage() for record in caplog.records)
    _send(deps, request, context, frozen_retry=FrozenOwnerDelivery(
        content=commit.content, external_sent=True, receipt_id="transport-receipt", evidence_refs=refs))
    assert len(deps.channels.calls) == 1
    assert len(deps.store.messages.recent(origin.thread_id, limit=10)) == 1


# LLM: 回执索引拒绝重绑仍有效，投递层只能隔离确定性投影错误，不能覆盖旧绑定或重发新正文。
# 函数用途: 验证冲突索引保留原绑定，而canonical与原会话通知仍正常完成。
def test_receipt_rebinding_projection_does_not_fail_committed_delivery(tmp_path, caplog):
    deps, request, context, origin = _setup(tmp_path)
    index = OutboundMessageIndex(tmp_path)
    existing = {"schema_version": "outbound_message.v1", "channel": "feishu", "chat_id": "oc_main",
        "channel_message_id": "transport-receipt", "thread_id": "thread-existing",
        "conversation_message_id": "message-existing", "task_id": None, "workflow_run_id": None,
        "evidence_refs": [], "receipt_id": "receipt-existing", "sent_at": datetime.now(timezone.utc).isoformat()}
    index.record(existing)
    commit = _send(deps, request, context)
    assert commit.persisted and len(deps.channels.calls) == 1
    row, errors = deps.store.messages.by_id_report(context.thread_id, commit.message_id)
    assert errors == [] and row.channel_message_id == "transport-receipt"
    assert index.lookup("transport-receipt", channel="feishu", chat_id="oc_main") == existing
    notices = deps.store.messages.recent(origin.thread_id, limit=10)
    assert len(notices) == 1 and notices[0].metadata["origin_notice"]["conversation_message_id"] == commit.message_id
    assert any("canonical" in record.getMessage() for record in caplog.records)
    _send(deps, request, context, frozen_retry=FrozenOwnerDelivery(
        content=commit.content, external_sent=True, receipt_id="transport-receipt"))
    assert len(deps.channels.calls) == 1
    assert len(deps.store.messages.recent(origin.thread_id, limit=10)) == 1


# LLM: 批次内一条回执的确定性校验错误不能遮住另一条成功回执；只替换单条索引入口，真实存储仍写其它记录。
# 函数用途: 验证确定性异常按回执隔离且不吞掉后续有效组件。
@pytest.mark.parametrize("error_type", [ValueError, TypeError])
def test_deterministic_projection_error_keeps_other_component_ids(tmp_path, monkeypatch, caplog, error_type):
    components = tuple({"phase": "send_confirmed", "effect_outcome": "confirmed", "provider_message_id": value}
                       for value in ("om_conflict", "om_valid"))
    deps, request, context, origin = _setup(tmp_path, components=components)
    record = OutboundMessageIndex.record

    # LLM: 只注入一个组件的确定性错误；其它组件继续进入原索引实现，不使用宽泛参数转发。
    # 函数用途: 模拟局部投影拒绝，不改变运输或canonical写入。
    def reject_one(self, entry, *, now=None):
        if entry["channel_message_id"] == "om_conflict":
            raise error_type("deterministic projection rejection")
        return record(self, entry, now=now)

    monkeypatch.setattr(OutboundMessageIndex, "record", reject_one)
    commit = _send(deps, request, context)
    assert commit.persisted and len(deps.channels.calls) == 1
    indexed = OutboundMessageIndex(tmp_path).lookup("om_valid", channel="feishu", chat_id="oc_main")
    assert indexed is not None and indexed["conversation_message_id"] == commit.message_id
    assert len(deps.store.messages.recent(origin.thread_id, limit=10)) == 1
    assert any("canonical" in entry.getMessage() for entry in caplog.records)


# LLM: 早先引用回复会另开会话（地址以 om_ 结尾），话题（omt_）本来就是单独一段；两种地方布置的监控都发到私聊主线，主线会话必须看得到。
# 函数用途: 造出主线会话和从它拆出去的会话，返回拆出去的那个。
def _split_from_main(deps, tmp_path, topic):
    split = ConversationThread(thread_id="thread-split", canonical_user_id="owner-a", owner_id="owner-a", owner_home=str(tmp_path),
        channel_bindings=(ChannelBinding(channel="feishu", channel_conversation_id=f"oc_main:thread:{topic}",
                                         channel_user_id="ou_main", canonical_user_id="owner-a", thread_id="thread-split"),))
    deps.store.threads.write(split)
    return split


@pytest.mark.parametrize("topic", ["om_quoted", "omt_topic"])
def test_alert_from_side_conversation_is_known_to_the_chat_it_appears_in(tmp_path, topic):
    deps, request, context, main = _setup(tmp_path)
    deps.store.threads.bind_channel({"thread_id": main.thread_id, "channel": "feishu", "channel_conversation_id": "oc_main",
                                     "channel_user_id": "ou_main", "canonical_user_id": "owner-a"})
    split = _split_from_main(deps, tmp_path, topic)
    run = ensure_execution_thread(SimpleNamespace(conversation_store=deps.store, home_paths=deps.agent.home_paths),
                                  split.thread_id, "operation-b", kind="scheduled")
    request = SimpleNamespace(**{**vars(request), "thread_id": run.thread_id})
    context = replace(context, conversation_id=f"oc_main:thread:{topic}", thread_id=split.thread_id)
    for _ in range(2):  # 同一条重投不会记第二遍
        commit = _send(deps, request, context)
    assert [row.message_id for row in deps.store.messages.recent(split.thread_id, limit=10)] == [commit.message_id]
    seen = deps.store.messages.recent(main.thread_id, limit=10)
    assert len(seen) == 1 and "第 2 条已完成" in seen[0].content


def test_alert_of_side_conversation_sent_elsewhere_is_not_put_into_the_chat(tmp_path):
    deps, request, context, main = _setup(tmp_path)
    split = _split_from_main(deps, tmp_path, "om_quoted")
    run = ensure_execution_thread(SimpleNamespace(conversation_store=deps.store, home_paths=deps.agent.home_paths),
                                  split.thread_id, "operation-b", kind="scheduled")
    request = SimpleNamespace(**{**vars(request), "thread_id": run.thread_id})
    _send(deps, request, replace(context, target="ou_other", conversation_id="oc_other"))
    assert deps.store.messages.recent(main.thread_id, limit=10) == []
    assert len(deps.store.messages.recent(split.thread_id, limit=10)) == 1


# LLM: 监控的失败、暂停提醒常请用户“直接在这里”回话；会话不记得问过什么，用户一回就对不上。
@pytest.mark.parametrize("address", ["oc_main", "oc_main:thread:om_quoted", "oc_main:thread:omt_topic"])
def test_monitor_question_shown_in_the_chat_is_remembered_once(tmp_path, address):
    deps, _request, _context, main = _setup(tmp_path)
    thread = main
    if address != "oc_main":
        deps.store.threads.bind_channel({"thread_id": main.thread_id, "channel": "feishu", "channel_conversation_id": "oc_main",
                                         "channel_user_id": "ou_main", "canonical_user_id": "owner-a"})
        thread = _split_from_main(deps, tmp_path, address.rpartition(":")[2])
    else:
        deps.store.threads.bind_channel({"thread_id": main.thread_id, "channel": "feishu", "channel_conversation_id": "oc_main",
                                         "channel_user_id": "ou_main", "canonical_user_id": "owner-a"})
    context = DeliveryContext(channel="feishu", target="ou_main", thread_id=thread.thread_id, mode="proactive",
                              idempotency_key="monitor-attention:job-a:notice-a")
    for _ in range(2):  # 结果不明时会拿同一个键再确认一次
        assert deliver_thread_attention(deps.store, deps.channels, thread, context, "监控“接口巡检”连续失败 3 次，要停掉吗？", {}) == "sent"
    assert [row.content for row in deps.store.messages.recent(main.thread_id, limit=10)] == [
        "[主动通知摘要]\n监控“接口巡检”连续失败 3 次，要停掉吗？"]


def test_monitor_question_not_sent_or_not_noted_keeps_its_own_result(tmp_path, monkeypatch, caplog):
    deps, _request, context, main = _setup(tmp_path, status="failed")
    assert deliver_thread_attention(deps.store, deps.channels, main, context, "要停掉吗？", {}) == "failed"
    assert deps.store.messages.recent(main.thread_id, limit=10) == []
    for name, error in (("disk", OSError("disk")), ("busy", sqlite3.OperationalError("database is locked"))):
        caplog.clear()
        deps, _request, context, main = _setup(tmp_path / name)
        monkeypatch.setattr(deps.store.threads, "resolve", lambda _error=error, **_kwargs: (_ for _ in ()).throw(_error))
        assert deliver_thread_attention(deps.store, deps.channels, main, context, "要停掉吗？", {}) == "sent"  # 已送达，不能再发一遍
        assert any("WINDOW_NOTE_FAILED" in entry.getMessage() for entry in caplog.records), name


def test_private_notice_of_a_group_monitor_is_not_written_into_the_group(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    group = store.threads.get_or_create({"channel": "feishu", "channel_conversation_id": "oc_group", "channel_user_id": "ou_main",
        "canonical_user_id": "owner-a", "owner_id": "providers/feishu/groups/oc_group", "owner_home": str(tmp_path)})
    assert window_thread(store.threads, group, "feishu", "oc_group").thread_id == group.thread_id
    assert window_thread(store.threads, group, "feishu", "ou_main") is None
    assert window_thread(store.threads, group, "feishu", "oc_other") is None
    assert [visible_line(address) for address in ("oc_a", "oc_a:thread:om_1", "oc_a:thread:omt_1")] == ["oc_a", "oc_a", "oc_a:thread:omt_1"]
