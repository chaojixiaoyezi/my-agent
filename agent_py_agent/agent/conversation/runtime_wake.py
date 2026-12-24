# LLM: 按 RuntimeDB 单行消费；只发布既有文件Wake，不执行模型，来源认领/complete由调用方原CAS负责。
# 模块用途: 把原任务期限或定时字条转换成规范会话唤醒，不新建队列。
from __future__ import annotations

import time
from pathlib import Path


class _WakeSourceReadError(ValueError):
    def __init__(self, report):
        self.error_type = str(report.get('error_type') or 'DataCorruptionError')
        self.transient = self.error_type in {'BlockingIOError', 'InterruptedError', 'TimeoutError'}
        path = report.get('path')
        stat = None
        if path:
            from ..user_space import kept_files
            p = Path(path)
            if kept_files.active_ref(p) is not None:
                try:
                    st = kept_files.stat(p)
                except FileNotFoundError:
                    st = None
                self.generation = (
                    (path, 0, st.revision, st.st_size, st.st_mtime_ns, st.st_mtime_ns)
                    if st is not None else (path,)
                )
                super().__init__('唤醒转换来源不可读')
                return
            try:
                stat = p.stat()
            except OSError:
                stat = None
        # 仅持久化摘要，避免将本机路径或坏记录内容写入 RuntimeDB。
        self.generation = (
            (path, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
            if stat is not None else (path,)
        )
        super().__init__('唤醒转换来源不可读')


def _finish_input_deadline(inputs, wake, complete):
    task_id = wake['root_task_id']
    link, error = inputs.store.tasks.load_report(task_id)
    if error is not None:
        raise _WakeSourceReadError(error)

    next_due_at = None
    if link is not None:
        for input_id in getattr(link, 'input_dependency_refs', ()):
            row = inputs.read(input_id, task_id=task_id)
            if row['status'] == 'pending' and (next_due_at is None or row['expires_at'] < next_due_at):
                next_due_at = row['expires_at']
    if next_due_at is None:
        complete()
        return

    # 同一 wake_id 可能已被其他写入者重排。只在原认领仍有效时原位续排，避免覆盖新责任。
    repo = inputs.runtime_db

    def rearm():
        with repo.transaction() as conn:
            conn.execute('BEGIN IMMEDIATE')
            current = conn.execute('SELECT * FROM wake_queue WHERE wake_id=?', (wake['wake_id'],)).fetchone()
            if current is None or dict(current) != wake:
                return
            conn.execute(
                "UPDATE wake_queue SET root_thread_id=?, root_run_id='', next_due_at=?, "
                "status='pending', woke_at=0, lease_until=0, retry_after=0, attempt_count=0, "
                "last_error='', updated_at=? WHERE wake_id=?",
                (link.thread_id, next_due_at, time.time(), wake['wake_id']),
            )
        repo._wake_changed()

    inputs.perform(rearm)


# LLM: quota→SQL claim窗口覆盖原文件效果；新重排后旧claim不能expire/publish，complete/release另CAS。task_link_status保原缺失/终态退休和unknown保留信号。
# 函数用途: 消费一条已由调用方认领的原字条，成功后仅完成这一条责任。
def consume_runtime_wake(inputs, wake, *, now, complete, task_link_status):
    task_id = wake['root_task_id']

    # LLM: 先取原quota，再持有SQL claim窗口；admission传入原输入mutate避免重入非重入配额锁。
    # 函数用途: 在准确claim仍有效时提交本行领域效果。
    def effect():
        with inputs.quota.admission(blocking=inputs.blocking) as admission:
            # LLM: 仅当前claim的同步事务回调，禁止模型/网络及RuntimeDB嵌套写。
            # 函数用途: 复用原输入对账或原业务Wake发布。
            def publish():
                if wake['kind'] == 'task_input_deadline':
                    inputs.reconcile(task_id,now=now,schedule=False,admission=admission)
                    return
                thread, error = inputs.store.tasks.thread_for_report(task_id)
                if error is not None:
                    raise _WakeSourceReadError(error)
                if thread is not None and task_link_status(thread.thread_id,task_id) not in {'terminal','missing'}:
                    inputs.store.wakes.raise_signal({'thread_id':thread.thread_id,'urgency':'normal',
                        'reason':'wake_queue_due','root_task_id':task_id,'source_agent_id':'wake-queue',
                        'summary':task_id,'dedupe_key':f'wake-queue:{task_id}'},blocking=inputs.blocking)
            return inputs.runtime_db.perform_runtime_wake(wake,publish)
    if not inputs.perform(effect):
        return False
    if wake['kind'] == 'task_input_deadline':
        _finish_input_deadline(inputs, wake, complete)
    else:
        complete()
    return True
