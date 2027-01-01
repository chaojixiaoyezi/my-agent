"""外发后的 canonical 关联和原会话通知；不执行运输，也不重跑业务。"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from ..runtime_context import current_conversation_task_attributes
from .execution_threads import execution_origin_thread
from .host_actor import requesting_actor
from .outbound_message_index import OutboundMessageIndex

# 发进窗口的一条话，在会话里最多记这么多字；常见的日报、告警都装得下，监控再多也有个头。
# measured: 927 字的日报以前只记 600 字，不引用问最后一条，真模型 20 遍都答不上；记全以后 18 遍答对。
NOTICE_TEXT_CHARS = 4000


def outbound_message_ids(receipt, *, frozen_metadata=None) -> tuple[str, ...]:
    """优先真实提供方组件编号，恢复只取外发前冻结的相同集合。"""
    frozen = frozen_metadata if isinstance(frozen_metadata, dict) else {}
    if isinstance(frozen.get("channel_message_ids"), list):
        return tuple(dict.fromkeys(value for value in frozen["channel_message_ids"]
                                   if isinstance(value, str) and value))
    components = getattr(receipt, "component_receipts", ())
    if isinstance(components, (list, tuple)) and components:
        return tuple(dict.fromkeys(row["provider_message_id"] for row in components
            if isinstance(row, dict) and row.get("phase") == "send_confirmed"
            and row.get("effect_outcome") == "confirmed"
            and isinstance(row.get("provider_message_id"), str) and row["provider_message_id"]))
    value = getattr(receipt, "channel_message_id", "") or getattr(receipt, "receipt_id", "")
    return (value,) if isinstance(value, str) and value else ()


def _owned(thread, home) -> bool:
    return (thread.owner_id == str(home.owner_id) and bool(thread.owner_home)
            and Path(thread.owner_home) == Path(home.owner_home_dir))


# LLM: 仅在外发和canonical提交后更新查找投影；actor目标保持opaque，群话题仍归基础chat；确定性错误逐项隔离并记日志，OSError原样交冻结重试。
# 函数用途: 尽力补齐外发索引，不让无效投影或冲突回执使已送达消息误报失败。
def _index_outbound_notice(owner_home, entry, identities):
    try:
        if entry["channel"] == "feishu" and entry["chat_id"].startswith("oc_"):
            from ..adapter.protocol import parse_feishu_conversation_address

            entry = {**entry, "chat_id": parse_feishu_conversation_address(entry["chat_id"])[0]}
        index = OutboundMessageIndex(owner_home)
    except (ValueError, TypeError) as exc:
        logging.getLogger(__name__).warning(
            "Outbound index projection rejected (%s); canonical message retained", type(exc).__name__)
        return entry
    for identity in identities:
        try:
            index.record({**entry, "channel_message_id": identity})
        except (ValueError, TypeError) as exc:
            logging.getLogger(__name__).warning(
                "Outbound index projection rejected (%s); canonical message retained", type(exc).__name__)
    return entry


# LLM: 20261231.1 及更早把普通引用也当话题，会话地址以 om_ 消息编号结尾（真正的话题是 omt_）。这些会话的消息都显示在聊天主线里。
# 函数用途: 把会话地址换成用户看见的那条线：引用拆出的归回所在聊天，话题和普通聊天不变。
def visible_line(address: str) -> str:
    base, _, topic = address.partition(":thread:")
    return base if topic.startswith("om_") else address


# LLM: 用户只看得见窗口，不知道后面分了几段会话；发进窗口的话，窗口现在用的会话必须知道，否则不引用就接不上。
#   私聊发给本人，都落在聊天主线；群里的地址就是窗口，群任务私下发给本人的不算群窗口。只找已有的会话，不新建、不猜最近一段。
# 函数用途: 找出这次发到的聊天窗口现在用的会话；没有就返回 None。
def window_thread(threads, thread, channel, target):
    private = "/groups/" not in thread.owner_id
    for row in thread.channel_bindings:
        line = visible_line(row.channel_conversation_id)
        chat = line.partition(":thread:")[0]
        address = chat if target == chat or private and target == row.channel_user_id else line if target == line else ""
        if row.channel == channel and address:
            return threads.resolve(channel=channel, channel_conversation_id=address, channel_user_id=row.channel_user_id)
    return None


# LLM: 用户看得到全文，不引用也会问到后半段，所以记全；太长的只留开头，并写明后面没记，否则模型会当成没有。
#   去重键和旧版不同：旧版只记 600 字，升级时正好补记同一条，同一个键配不同正文会被当成记录损坏、一直重试。
# 函数用途: 把一条已经发进窗口的话在窗口的会话里记一句；同一条重投只记一次。
def note_in_window(store, thread_id, channel, text, *, key, tail="", notice=None):
    if len(text) > NOTICE_TEXT_CHARS:
        text = (f"{text[:NOTICE_TEXT_CHARS]}\n（原消息共 {len(text)} 字，这里只有开头 {NOTICE_TEXT_CHARS} 字，后面的没有记下来。"
                "问到后面的内容时，先用工具查这条消息的原文；查不到就请用户引用那条消息再问，不要猜。）")
    store.messages.append_once({"thread_id": thread_id, "role": "assistant", "channel": channel,
        "content": "[主动通知摘要]\n" + text + tail, "metadata": {"origin_notice": notice or {}}},
        dedupe_key=f"window_notice:{key}")


# LLM: 提醒常请用户“直接在这里”回话，会话得记得问过什么。消息已经送达，这里失败只留日志，不能改成没送达，否则会再发一遍。
# 函数用途: 把已发到聊天窗口的监控提醒记进窗口的会话。
def note_attention(store, thread, context, text):
    try:
        reader = window_thread(store.threads, thread, context.channel, context.target)
        if reader is not None:
            note_in_window(store, reader.thread_id, context.channel, text, key=context.idempotency_key)
    # keep: 提醒已经送达，少的只是会话里的一句话，记日志即可，不重发。
    except (KeyError, OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        logging.getLogger(__name__).warning("WINDOW_NOTE_FAILED channel=%s error=%s", context.channel, type(exc).__name__)


# 函数用途: 没有发起人时（终端），找本人与机器人唯一的一段私聊；还没聊过，或查到几段分不清时返回 None。
def _only_private_chat(threads, channel, person):
    bindings, error = threads._read_bindings_report()
    chats = {visible_line(address).partition(":thread:")[0] for row_channel, address, user in (
        key.split("\x1f") for key in bindings) if (row_channel, user) == (channel, person)}
    if error is not None or len(chats) != 1:
        return None
    return threads.resolve(channel=channel, channel_conversation_id=chats.pop(), channel_user_id=person)


# LLM: 发消息工具和固定脚本的投递共用。窗口自己那一轮发的不用记，工具调用已在历史里；监控和子代理带着窗口的发起人，
#   却在自己的会话里跑，所以比的是正在跑的会话，不比发起人。消息已经送达，这里失败只留日志，不能报成没发出去。
# 函数用途: 把这一轮主动发出的消息记进收到它的窗口的会话，不引用也接得上；窗口还没聊过就不记。
def note_sent_message(agent, context, message, attachments):
    threads, scope, actor = agent.conversation_store.threads, current_conversation_task_attributes(agent), requesting_actor(agent)
    try:
        if actor is None:
            reader = _only_private_chat(threads, context.channel, context.target)
        else:
            reader = window_thread(threads, threads.require(actor.source_thread_id), context.channel, context.target)
        running = scope.get("agent_thread_id") or scope.get("conversation_thread_id")
        if reader is not None and reader.thread_id != running and _owned(reader, agent.home_paths):
            text = "\n".join([message, *(f"附件：{item.name or Path(item.path).name}" for item in attachments)]).strip()
            note_in_window(agent.conversation_store, reader.thread_id, context.channel, text, key=context.idempotency_key)
    # keep: 消息已经送达，少的只是会话里的一句话，记日志即可，不重发。
    except (KeyError, OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        logging.getLogger(__name__).warning("WINDOW_NOTE_FAILED channel=%s error=%s", context.channel, type(exc).__name__)


# LLM: 供后台已发送回执补账调用；Owner和原会话仍逐次复核，索引确定性错误不阻断通知，索引或通知I/O错误沿原冻结重试且不再次外发。
# 函数用途: 建立可用的外发查找投影并幂等同步原会话摘要，不改写已提交正文或旧索引绑定。
def commit_outbound_notice(agent, store, request, context, message):
    """投影确定性错误仅降级查找能力；临时I/O失败仍交原冻结重试链。"""
    home = getattr(agent, "home_paths", None)
    if home is None or not getattr(home, "owner_home_dir", None) or not getattr(home, "owner_id", None):
        return
    ids = message.metadata.get("channel_message_ids")
    if not isinstance(ids, list) or not ids:
        return
    # 旧缺 owner 字段的会话仍沿旧交付，不以投影补造其权限。
    canonical = store.threads.require(message.thread_id)
    if not _owned(canonical, home):
        return
    chat_id = context.conversation_id or context.target
    if not chat_id:
        return
    refs = message.metadata.get("evidence_refs", [])
    workflow_run_id = message.metadata.get("workflow_run_id")
    entry = {"schema_version": "outbound_message.v1", "channel": context.channel,
        "chat_id": chat_id, "thread_id": message.thread_id, "conversation_message_id": message.message_id,
        "task_id": message.metadata.get("task_id") or None,
        "workflow_run_id": workflow_run_id if isinstance(workflow_run_id, str) else None,
        "evidence_refs": list(refs) if isinstance(refs, list) else [],
        "receipt_id": message.metadata.get("receipt_id") or None,
        "sent_at": datetime.fromtimestamp(message.created_at, timezone.utc).isoformat()}
    entry = _index_outbound_notice(home.owner_home_dir, entry, ids)
    chat_id = entry["chat_id"]
    work = store.threads.require(request.thread_id)
    if not _owned(work, home):
        return
    origin = execution_origin_thread(store.threads.require, work)
    if not _owned(origin, home):
        return
    readers = [origin, *(window_thread(store.threads, row, context.channel, context.target) for row in (canonical, origin))]
    notice = {**entry, "channel_message_ids": list(ids)}
    key = hashlib.sha256(json.dumps([entry["channel"], chat_id, entry["receipt_id"] or ids],
                                    ensure_ascii=False).encode()).hexdigest()
    links = {"task_id": entry["task_id"], "workflow_run_id": entry["workflow_run_id"],
             "evidence_refs": [ref[:240] for ref in entry["evidence_refs"][:8]]}
    for thread_id in dict.fromkeys(row.thread_id for row in readers if row is not None and _owned(row, home)):
        if thread_id != message.thread_id:
            note_in_window(store, thread_id, context.channel, message.content, key=key,
                           tail="\n" + json.dumps(links, ensure_ascii=False), notice=notice)
