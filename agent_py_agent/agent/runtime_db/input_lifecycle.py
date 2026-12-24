# LLM: 只扩展原RuntimeRepository的精确wake行CAS和输入退休执行账；原schema/队列/状态不变，C必须显式只读，所有写在原来源短门内。
# 模块用途: 防旧到期消费者删掉重排字条，并在输入静默取消后安全结束准确执行账。
from __future__ import annotations

import math
import os
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from functools import wraps
from pathlib import Path

from ..common.strict_json import load_strict_json
from ..owner_activity_index import next_hint_revision
from .operations import (
    AGENT_RUN_TERMINAL_STATUSES,
    RUN_STATUS_LEGACY_CREATED,
    attempt_status_is_terminal,
)
from .recovery_guard import runtime_connection_served_at

_WAKE_LISTENER_LOCK = threading.Lock()
_WAKE_LISTENERS = {}
_wake_listener_failures = 0
# 旧库按到期索引分片查找待唤醒行，每片结束归还只读连接。
_RUNTIME_WAKE_READ_PAGE_COUNT = 256
# 缓存最近发现的字条主键，下一次发现必须从权威库重新确认。
_RUNTIME_WAKE_CANDIDATE_CACHE_COUNT = 256
_RUNTIME_WAKE_CANDIDATE_LOCK = threading.Lock()
_RUNTIME_WAKE_CANDIDATES: OrderedDict[str, str] = OrderedDict()


@dataclass(frozen=True, slots=True)
class _RuntimeWakeCursor:
    next_due_at: float
    rowid: int
    best: dict


def runtime_wake_ready_at(row):
    if row is None:
        return None
    if row["status"] == "claimed":
        return math.nextafter(row["lease_until"], math.inf)
    return max(row["next_due_at"], row["retry_after"])


def remember_runtime_wake_candidate(db_path, wake_id: str | None) -> None:
    """记录 Gateway 最近观察到的字条主键，供发现端范围查询前快速复核。"""
    key = os.path.abspath(db_path)
    with _RUNTIME_WAKE_CANDIDATE_LOCK:
        if wake_id is None:
            _RUNTIME_WAKE_CANDIDATES.pop(key, None)
            return
        _RUNTIME_WAKE_CANDIDATES[key] = wake_id
        _RUNTIME_WAKE_CANDIDATES.move_to_end(key)
        if len(_RUNTIME_WAKE_CANDIDATES) > _RUNTIME_WAKE_CANDIDATE_CACHE_COUNT:
            _RUNTIME_WAKE_CANDIDATES.popitem(last=False)


def _runtime_wake_candidate(db_path):
    key = os.path.abspath(db_path)
    with _RUNTIME_WAKE_CANDIDATE_LOCK:
        wake_id = _RUNTIME_WAKE_CANDIDATES.get(key)
        if wake_id is not None:
            _RUNTIME_WAKE_CANDIDATES.move_to_end(key)
        return wake_id


def _runtime_wake_page(conn, cursor, limit):
    # 1203 的状态/租约索引直接给出最早 claim，状态/到期索引分段推进 pending。
    # 一旦未经退避的到期时间达到已确认最小值，后续行无法给出更早的期限。
    if cursor is None:
        claimed = conn.execute("SELECT * FROM wake_queue WHERE status='claimed' ORDER BY lease_until LIMIT 1").fetchone()
        best = dict(claimed) if claimed is not None else None
        tied = []
    else:
        best = cursor.best
        lower = cursor.next_due_at
        tied = conn.execute(
            "SELECT rowid AS _wake_rowid, * FROM wake_queue WHERE status='pending' "
            "AND next_due_at=? AND rowid>? ORDER BY rowid LIMIT ?", (lower, cursor.rowid, limit),
        ).fetchall()
    best_due = runtime_wake_ready_at(best) if best is not None else math.inf
    rows = tied
    if len(rows) < limit:
        lower_bound = "AND next_due_at>? " if cursor is not None else ""
        params = (cursor.next_due_at, best_due, limit - len(rows)) if cursor is not None else (best_due, limit)
        rows.extend(conn.execute(
            "SELECT rowid AS _wake_rowid, * FROM wake_queue WHERE status='pending' " + lower_bound
            + "AND next_due_at<=? ORDER BY next_due_at, rowid LIMIT ?", params,
        ).fetchall())
    for result in rows:
        row = dict(result)
        rowid = row.pop("_wake_rowid")
        lower = row["next_due_at"]
        if best is not None and lower >= best_due:
            return best, None
        ready_at = runtime_wake_ready_at(row)
        if best is None or ready_at < best_due:
            best, best_due = row, ready_at
        if lower >= best_due:
            return best, None
        cursor = _RuntimeWakeCursor(lower, rowid, best)
    return best, cursor if len(rows) == limit else None


def _next_runtime_wake(conn, deadline):
    row, cursor = _runtime_wake_page(conn, None, _RUNTIME_WAKE_READ_PAGE_COUNT)
    while cursor is not None:
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("runtime wake scan exceeded its deadline")
        row, cursor = _runtime_wake_page(conn, cursor, _RUNTIME_WAKE_READ_PAGE_COUNT)
    return row


def add_wake_listener(fn):
    """订阅提交后的运行库失效通知。回调只接受数据库路径和修订，应只投递工作。"""
    token = object()
    with _WAKE_LISTENER_LOCK:
        _WAKE_LISTENERS[token] = fn

    def remove():
        with _WAKE_LISTENER_LOCK:
            _WAKE_LISTENERS.pop(token, None)
    return remove


def _notify_wake_change(path):
    global _wake_listener_failures
    with _WAKE_LISTENER_LOCK:
        listeners = tuple(_WAKE_LISTENERS.values())
    if not listeners:
        return
    revision = next_hint_revision()
    for listener in listeners:
        try:
            listener(path, revision)
        except Exception:
            with _WAKE_LISTENER_LOCK:
                _wake_listener_failures += 1


# LLM: 六个原写口各保留明确签名；原提交/连接上下文退出后才通知，不改变SQL、返回值或异常。
# 函数用途: 为现有唤醒写口附加提交后的变更提示，不接受任意参数。
def _notify_wake_writer(fn):
    """原方法先完整退出提交/连接上下文，再通知；不改变其SQL、返回值或异常。"""
    def committed(self, result):
        if result:
            self._wake_changed()
        return result

    def upsert(self, *, root_task_id, next_due_at, kind="sleep", root_run_id="", root_thread_id=""):
        return committed(self, fn(self, root_task_id=root_task_id, next_due_at=next_due_at,
            kind=kind, root_run_id=root_run_id, root_thread_id=root_thread_id))

    def pop_due(self, *, now, limit=64):
        return committed(self, fn(self, now=now, limit=limit))

    def complete(self, wake_id):
        return committed(self, fn(self, wake_id))

    def release(self, wake_id, *, retry_after, last_error=""):
        return committed(self, fn(self, wake_id, retry_after=retry_after, last_error=last_error))

    def reclaim_expired(self, *, now):
        return committed(self, fn(self, now=now))

    def cancel_for_task(self, root_task_id):
        return committed(self, fn(self, root_task_id))

    # 六种参数合同来自原装饰点，不把可选参数拼成更宽的公共入口。
    writers = {
        "upsert_wake": upsert,
        "pop_due_wakes": pop_due,
        "complete_wake": complete,
        "release_wake": release,
        "reclaim_expired_wakes": reclaim_expired,
        "cancel_wakes_for_task": cancel_for_task,
    }
    return wraps(fn)(writers[fn.__name__])


# LLM: 比较整行，不用DB文件mtime/字节；必须在同一SQL事务里读取，回放不能把旧claim当新许可。
# 函数用途: 验证某个wake仍与调用方刚冻结的结构完全一致。
def _same_wake(conn, expected):
    row = conn.execute('SELECT * FROM wake_queue WHERE wake_id=?', (expected['wake_id'],)).fetchone()
    return row is not None and dict(row) == expected


# LLM: 发现、认领、收口共享原wake_queue；构造和方法不新建调度器，外层RuntimeRepository仍控制ro/事务。
# 类用途: 为原运行库提供输入期限与静默退休的精确事务。
class RuntimeInputLifecycleMixin:
    def next_runtime_wake(self, *, deadline=None):
        """只读最早可消费行，pending服从退避，claimed服从当前租期。"""
        with self._runtime_read_snapshot(deadline=deadline) as conn:
            return _next_runtime_wake(conn, deadline)

    def runtime_wake_page(self, *, cursor=None, deadline):
        """通知端按有界页推进退避字条，只读旧库原索引；通知有自己的线程，撞上短暂独占时在时限内等。

        这个人正被服务时借他停放着的连接看，不为每次提交的一眼另开一次库。
        """
        from ..user_space import kept_files

        if runtime_connection_served_at(self.db_path) is not None:
            with kept_files.readonly_snapshot(Path(self.db_path).parent, deadline=deadline) as conn:
                if conn is not None:
                    return _runtime_wake_page(conn, cursor, _RUNTIME_WAKE_READ_PAGE_COUNT)
        with self._runtime_read_snapshot(deadline=deadline, busy_wait=True) as conn:
            return _runtime_wake_page(conn, cursor, _RUNTIME_WAKE_READ_PAGE_COUNT)

    def _runtime_wake_deadline_for_discovery_conn(self, conn, *, now, deadline):
        candidate = _runtime_wake_candidate(self.db_path)
        due = conn.execute(
            "SELECT CASE WHEN EXISTS(SELECT 1 FROM wake_queue WHERE wake_id=:candidate AND "
            "((status='claimed' AND lease_until<:now) OR "
            "(status='pending' AND next_due_at<=:now AND retry_after<=:now))) THEN 1 "
            "WHEN EXISTS(SELECT 1 FROM wake_queue WHERE status='claimed' AND lease_until<:now) THEN 1 "
            "ELSE EXISTS(SELECT 1 FROM wake_queue WHERE status='pending' AND next_due_at<=:now AND retry_after<=:now) END",
            {"candidate": candidate, "now": now},
        ).fetchone()[0]
        if due:
            return now
        return runtime_wake_ready_at(_next_runtime_wake(conn, deadline))

    def runtime_wake_deadline_for_discovery(self, *, now, deadline):
        """已有可领取字条时返回本拍时刻，其余用同一只读快照核算下一期限。"""
        from ..user_space import kept_files

        in_probe, shared_conn = kept_files.current_readonly_probe_connection(Path(self.db_path).parent, scope="user")
        if in_probe and shared_conn is not None:
            return self._runtime_wake_deadline_for_discovery_conn(shared_conn, now=now, deadline=deadline)
        with self._runtime_read_snapshot(deadline=deadline) as conn:
            return self._runtime_wake_deadline_for_discovery_conn(conn, now=now, deadline=deadline)

    def _wake_changed(self):
        _notify_wake_change(self.db_path)

    # LLM: 只读索引页包括原lease到期claim，不因读取初始化库或改变状态；C的repo须read_only=True。
    # 函数用途: 找到有限的真实到期字条供原后台运输发现。
    def due_runtime_wakes(self, *, now, limit=64):
        with self._runtime_connection() as conn:
            rows = conn.execute("SELECT * FROM wake_queue WHERE (status='pending' AND next_due_at<=? AND retry_after<=?) "
                "OR (status='claimed' AND lease_until<?) ORDER BY next_due_at,wake_id LIMIT ?",
                (now, now, now, int(limit))).fetchall()
            return [dict(row) for row in rows]

    # LLM: 原wake_id仅作查询，未知返回None不创造字条；只能从实际owner运行库调用。
    # 函数用途: 重读一条准确来源行。
    def read_runtime_wake(self, wake_id):
        with self._runtime_connection() as conn:
            row = conn.execute('SELECT * FROM wake_queue WHERE wake_id=?', (wake_id,)).fetchone()
            return dict(row) if row is not None else None

    # LLM: 精确root/kind查询不受全owner1000行投影影响；不读取其它业务行或修改状态。
    # 函数用途: 为同一任务冻结现有输入期限的观察版本。
    def input_deadline_wakes(self, task_id):
        with self._runtime_connection() as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM wake_queue WHERE root_task_id=? "
                "AND kind='task_input_deadline'", (task_id,)).fetchall()]

    # LLM: 原pending/lease回收判据与完整行CAS同事务；返回自己的新claim快照，旧观察不得领取重排后的行。
    # 函数用途: 为原P5消费认领唯一冻结字条，不领取owner其它工作。
    def claim_runtime_wake(self, expected, *, now):
        with self.transaction() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if not _same_wake(conn, expected):
                return None
            reclaim = expected['status'] == 'claimed' and expected['lease_until'] < now
            due = expected['status'] == 'pending' and expected['next_due_at'] <= now and expected['retry_after'] <= now
            if not (reclaim or due):
                return None
            conn.execute("UPDATE wake_queue SET status='claimed',woke_at=?,lease_until=?,updated_at=?,"
                "attempt_count=attempt_count+?,last_error=? WHERE wake_id=?",
                (now, now+300.0, now, int(reclaim), 'lease_expired' if reclaim else expected['last_error'], expected['wake_id']))
            result = dict(conn.execute('SELECT * FROM wake_queue WHERE wake_id=?', (expected['wake_id'],)).fetchone())
        self._wake_changed()
        return result

    # LLM: quota先于此SQL事务由调用方持有；整行claim与实际文件效果同一事务窗口，重排必须等效果结束，旧消费者不能先副作用后拒complete。
    # 函数用途: 在仍持有准确claim时同步提交一段不含模型/网络/嵌套DB写的领域效果。
    def perform_runtime_wake(self, claim, operation):
        with self.transaction() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if claim['status'] != 'claimed' or not _same_wake(conn,claim):
                return False
            operation()
        self._wake_changed()
        return True

    # LLM: complete/release只能消费自己整行claim；并发upsert同id改期限/kind或新lease时零写，不能删除/回退新责任。
    # 函数用途: 完成精确字条，或按原字段退避重试。
    def settle_runtime_wake(self, claim, *, retry_after=None, last_error="consume_failed", reset_attempts=False):
        with self.transaction() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if claim['status'] != 'claimed' or not _same_wake(conn, claim):
                return False
            if retry_after is None:
                conn.execute('DELETE FROM wake_queue WHERE wake_id=?', (claim['wake_id'],))
            else:
                conn.execute("UPDATE wake_queue SET status='pending',retry_after=?,"
                    "attempt_count=CASE WHEN ? THEN 1 ELSE attempt_count+1 END,last_error=?,updated_at=? WHERE wake_id=?",
                    (retry_after, reset_attempts, last_error, time.time(), claim['wake_id']))
        self._wake_changed()
        return True

    # LLM: 无pending输入才由领域调用；只删原观察的pending输入期限，活claim/其它kind/重排版本全部保留。
    # 函数用途: 及时回收已经没有输入责任的旧期限。
    def retire_input_deadline(self, expected):
        with self.transaction() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if expected['kind'] != 'task_input_deadline' or expected['status'] != 'pending' or not _same_wake(conn, expected):
                return False
            conn.execute('DELETE FROM wake_queue WHERE wake_id=?', (expected['wake_id'],))
        self._wake_changed()
        return True

    # LLM: 此例外只收准确已结束等待片；所有树/attempt/op UNKNOWN及活动锁在同一最终事务拒绝，不改变旧generic settle。
    # 函数用途: 输入已静默退休时，将本次运行账记cancelled，保留长期Task和外部TaskLink。
    def settle_retired_input_execution(self, *, task_id, run_id, attempt_id):
        with self.transaction() as conn:
            conn.execute('BEGIN IMMEDIATE')
            target = conn.execute('SELECT ar.*,aa.status AS attempt_status,aa.ended_at FROM agent_runs ar '
                'JOIN agent_attempts aa ON aa.attempt_id=ar.current_attempt_id WHERE ar.run_id=? '
                'AND aa.attempt_id=?', (run_id, attempt_id)).fetchone()
            if target is None or target['attempt_status'] == 'unknown' or not attempt_status_is_terminal(target['attempt_status']) or target['ended_at'] <= 0:
                return False
            event = conn.execute("SELECT payload_json FROM runtime_events WHERE agent_run_id=? AND attempt_id=? "
                "AND event_type IN ('agent_attempt.completed','agent_run.completed') ORDER BY seq DESC LIMIT 1",
                (target['agent_run_id'],attempt_id)).fetchone()
            if event is None or not _finished_input_wait(event['payload_json']):
                return False
            task_run = conn.execute('SELECT * FROM task_runs WHERE task_run_id=?', (target['task_run_id'],)).fetchone()
            if (task_run is None or task_run['task_id'] != task_id
                    or task_run['status'] not in RUN_STATUS_LEGACY_CREATED | {'cancelled'}
                    or target['status'] not in RUN_STATUS_LEGACY_CREATED | {'cancelled'}):
                return False
            agents = conn.execute('SELECT ar.*,aa.status AS attempt_status,aa.ended_at FROM agent_runs ar '
                'LEFT JOIN agent_attempts aa ON aa.attempt_id=ar.current_attempt_id WHERE ar.task_run_id=?',
                (target['task_run_id'],)).fetchall()
            if not _retired_tree_quiescent(conn, agents):
                return False
            now = time.time()
            if target['status'] != 'cancelled':
                conn.execute("UPDATE agent_runs SET status='cancelled',updated_at=? WHERE agent_run_id=?",
                    (now,target['agent_run_id']))
                self._append_event_conn(conn,event_type='agent_run.completed',attempt_id=attempt_id,
                    agent_run_id=target['agent_run_id'],task_run_id=target['task_run_id'],
                    payload={'status':'cancelled','runtime_status':'cancelled','runtime_reason':'TASK_INPUT_CANCELLED','runtime_source':'input_dependency'})
            if not target['parent_agent_run_id'] and task_run['closed_at'] == 0:
                conn.execute("UPDATE task_runs SET status='cancelled',closed_at=?,updated_at=? WHERE task_run_id=? AND closed_at=0",
                    (now,now,target['task_run_id']))
                self._append_event_conn(conn,event_type='task_run.closed',attempt_id='',agent_run_id='',task_run_id=target['task_run_id'],
                    payload={'status':'cancelled','task_id':task_id,'operator':'input-dependency','reason':'TASK_INPUT_CANCELLED'})
            return True


# LLM: active-Link例外用更严整树SQL事实，terminal run也不绕UNKNOWN操作检查；不修改旧收口的静止定义。
# 函数用途: 在持有最终SQL写事务时确认所有相关执行都已结束且无未知副作用。
def _retired_tree_quiescent(conn, agents):
    if len([row for row in agents if not row['parent_agent_run_id']]) != 1:
        return False
    for row in agents:
        if row['status'] not in RUN_STATUS_LEGACY_CREATED | AGENT_RUN_TERMINAL_STATUSES:
            return False
        if row['attempt_status'] == 'unknown' or not attempt_status_is_terminal(row['attempt_status']) or not row['ended_at'] or row['ended_at'] <= 0:
            return False
        if conn.execute('SELECT 1 FROM agent_attempts WHERE agent_run_id=? AND (status=? OR ended_at=0)',
                (row['agent_run_id'],'unknown')).fetchone() is not None:
            return False
        if conn.execute("SELECT 1 FROM tool_operations WHERE agent_run_id=? AND status NOT IN ('SUCCEEDED','FAILED','CANCELLED')",
                (row['agent_run_id'],)).fetchone() is not None:
            return False
        if conn.execute('SELECT 1 FROM resource_locks WHERE attempt_id IN '
                '(SELECT attempt_id FROM agent_attempts WHERE agent_run_id=?)', (row['agent_run_id'],)).fetchone() is not None:
            return False
    return True


# LLM: 只读原repo写下的结构化结束事件，字段必须精确匹配输入等待/退休，不把任意已done attempt当成等待片。
# 函数用途: 验证本次已结束的执行确实属于同一输入等待语义。
def _finished_input_wait(raw):
    try:
        value = load_strict_json(raw)
    except (ValueError,TypeError,RecursionError):
        return False
    if not isinstance(value,dict) or value.get('runtime_source') != 'input_dependency':
        return False
    return (value.get('runtime_status'),value.get('runtime_reason')) in {
        ('needs_user_input','TASK_INPUT_WAIT'),('unfinished','TASK_INPUT_RESUME_PENDING'),
        ('cancelled','TASK_INPUT_CANCELLED')}
