"""同一会话回收前核对仍待处理的责任；任何读不到的依据都不是结清证明。"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from ..conversation.session_task_retention import _task_keep_reason
from ..conversation.session_tasks import has_open_obligation, session_task_pages


@dataclass(frozen=True)
class ConversationHold:
    code: str
    detail: str = ""


def open_session_task_parties(store):
    """每个会话根的一次完整分页；终态但回报或学习仍欠账的任务也保护两端。"""
    parties = set()
    for tasks in session_task_pages(store.session_tasks):
        for task in tasks:
            if has_open_obligation(task.to_dict()) or _task_keep_reason(store.storage, task):
                parties.update((task.sender_thread_id, task.target_thread_id))
    return parties


def conversation_hold(store, thread, session_parties):
    from ..gateway_parts.request_context import _ledger_read_state

    if thread.pending_host_notices:
        return ConversationHold("pending_host_notice")
    source = "observation"
    tid = thread.thread_id
    try:
        checks = (
            ("observation", lambda: store.observations.unhandled_requiring_main_report(tid, limit=1)),
            ("guidance", lambda: store.guidance.pending_report("thread", tid, limit=1)),
            ("wake", lambda: store.wakes.pending_report(limit=1, thread_id=tid)),
        )
        for source, read in checks:
            pending, errors = read()
            if errors:
                return ConversationHold(source + "_unreadable", f"{len(errors)} load errors")
            if pending:
                return ConversationHold("pending_" + source)
        source = "history_repair"
        pending, _ = _ledger_read_state(store.storage.root / ".gateway-history.sqlite3", tid, retry=False)
        if pending:
            return ConversationHold("pending_history_repair")
        source = "session_task"
        if tid in session_parties():
            return ConversationHold("pending_session_task")
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RuntimeError) as exc:  # keep: 未能核实的责任记录按来源、异常种类计数，不能据此回收会话。
        return ConversationHold(source + "_unreadable", type(exc).__name__)
    return None
