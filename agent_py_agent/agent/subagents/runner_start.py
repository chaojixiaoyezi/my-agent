# LLM: 启动接纳共用creation guard；原canonical坏历史先拒绝，文件reducer复核，受管模式才读写RuntimeDB；实际启动留锁外。
# 模块用途: 预留后台执行轮，守住恢复计数与准确身份，坏账不产生pending或启动标记。
from __future__ import annotations

from ..contracts.protocol_status import SUBAGENT_RECOVERY_CLOSED_STATUSES
from ..runtime_db.operations import RuntimeConflictError
from .models import task_status_in
from .process_control import background_start_record_stale, reclaim_background_start


def runner_launch_creation_guard(manager: object, root_id: str):
    """已知业务根共享项目屏障；未知或跨根批次沿用原项目排他。"""
    return manager.root_creation_guard(root_id) if root_id else manager.creation_guard()


def assert_runner_launch_root(task: object, root_id: str) -> None:
    if root_id and getattr(task, "root_id", None) != root_id:
        raise RuntimeConflictError("子代理的原业务根与启动锁范围不符")


# LLM: 调用方持 creation guard；这里只确认原启动接纳尚属当前执行轮，不把启动回执当进程存活证明。
#   宿主已死的旧启动（process_control.background_start_record_stale，与派工候选同一权威）不算现存接纳，并在锁内先收掉旧记录
#   （lifecycle.update_background_start 不许 replace_launch 覆盖仍是 launching/running 的记录）：受管模式标成 reclaimed，
#   随后 reserve_runner_start 沿用同一 pending attempt、launching 以 replace_launch 换新记录（误判仍活的旧宿主与新启动只有一个
#   能在 RuntimeDB 原子激活）；文件模式撤销旧预留（旧执行轮进放弃名单，旧宿主再也激活不了），随后重新预留。
#   否则冻住的记录会被原样复用、什么都不派，永久卡住。
# 函数用途: 重复创建或投递时复用仍在进行的后台接纳，避免为同一轮再开线程；宿主已死的旧启动不复用，并写盘收掉它的记录。
def existing_runner_launch(
    manager: object, run_id: str, expected_attempt_id: str | None, *, root_id: str = "",
) -> bool:
    task = manager.load(run_id)
    assert_runner_launch_root(task, root_id)
    record = (task.attributes or {}).get("background_start") or {}
    if (task_status_in(task.status, SUBAGENT_RECOVERY_CLOSED_STATUSES)
            or not record.get("launch_id") or record.get("status") not in {"launching", "running"}):
        return False
    if background_start_record_stale(task, record):
        from .file_runner_start import revoke_file_runner_start

        manager.mutate(run_id, revoke_file_runner_start if manager.runtime_db is None else reclaim_background_start)
        return False
    original = str(record.get("attempt_id") or "")
    if expected_attempt_id is not None and expected_attempt_id != original:
        raise RuntimeConflictError("已接纳启动与请求执行轮不符")
    try:
        assert_expected_runner_attempt(manager, run_id, original)
    except RuntimeConflictError:
        return False
    if manager.runtime_db is not None:
        attempt = manager.runtime_db.get_attempt(original)
        return bool(attempt and attempt["status"] in {"pending", "running"} and not attempt["ended_at"])
    return True


# LLM: supplied ID不能改领current；锁内复读先拒绝坏历史，文件mutate再核最新值；明确恢复仅放宽user stop终态，不覆盖坏账。
# 函数用途: 在原写边界给排队工作绑定执行轮；合法时写pending，坏历史不改文件或数据库。
def reserve_runner_start(
    manager: object, run_id: str, *, expected_attempt_id: str | None = None,
    resume_user_stop: bool = False, launch_id: str = "", root_id: str = "",
) -> str:
    from .recovery_eligibility import user_stopped_run_is_resumable
    from .services.lifecycle_runner_attempts import _assert_runner_attempt_start_allowed

    with runner_launch_creation_guard(manager, root_id):
        task = manager.load(run_id)
        assert_runner_launch_root(task, root_id)
        _assert_runner_attempt_start_allowed(
            task, resumable_user_stop=resume_user_stop and user_stopped_run_is_resumable(task),
        )
        if expected_attempt_id is not None:
            assert_expected_runner_attempt(manager, run_id, expected_attempt_id, pending_only=True, admit=True)
            record = (task.attributes or {}).get("background_start") or {}
            if manager.runtime_db is None and launch_id and record.get("launch_id") != launch_id:
                raise RuntimeConflictError("文件预留与本次启动不符")
            return expected_attempt_id
        repo = manager.runtime_db
        if repo is None:
            from .file_runner_start import reserve_file_runner_start

            # LLM: 原canonical锁内再核计数与停止资格，不能把creation锁前后的旧load当作写权；实际预留仍走原reducer。
            # 函数用途: 对最新文件任务验证后预留，拒绝时不写启动标记。
            def reserve(current):
                assert_runner_launch_root(current, root_id)
                _assert_runner_attempt_start_allowed(
                    current, resumable_user_stop=resume_user_stop and user_stopped_run_is_resumable(current),
                )
                reserve_file_runner_start(current, launch_id)

            reserved = manager.mutate(run_id, reserve)
            return str(reserved.attributes["background_start"]["attempt_id"])
        run = repo.agent_run_for_run_id(run_id)
        if run is None:
            raise RuntimeConflictError("子代理缺少原 RuntimeDB run，不能预留执行轮")
        _close_half_started_attempt(repo, task, run)
        attempt = repo.queue_pending_attempt(str(run["agent_run_id"]), source="runner_dispatch")
        return str(attempt["attempt_id"])


# LLM: 激活分两步，都在 prepare_runner_attempt 的 creation guard 里：RuntimeDB 记 running 并取得执行锁，再把 RUNNING 和活动编号写进任务。
#   第二步写不进去（硬盘满、打不开文件、库忙）时，这一轮在账上"运行中"、持锁的是活着的本进程，任务却还在待派，重派每次都被
#   RuntimeExecutionBusyError 拒绝，要等到网关重启。调用方持 creation guard，所以没有人正走在两步之间；任务没有活动编号、没有待补的
#   收口、本进程没有这一轮的线程登记，就是从没开工。别的进程持的锁不碰（活着的让它自己收，死了的归孤儿回收）。
# 函数用途: 收掉只激活了一半、从没开工的执行轮，让这次重派拿到新编号。
def _close_half_started_attempt(repo: object, task: object, run: object) -> None:
    from ..concurrency.interrupt import is_interruptible_registered
    from .services.runtime_closeout import pending_closeout

    agent_run_id, attempt_id = str(run["agent_run_id"]), str(run["current_attempt_id"] or "")
    lock = repo.get_agent_run_exec_lock(agent_run_id)
    if (lock is None or lock["holder_instance"] != repo.instance_id or lock["attempt_id"] != attempt_id
            or task.runner_active_attempt_id or pending_closeout(task) is not None
            or is_interruptible_registered(f"subagent-runner-attempt:{task.id}:{attempt_id}")):
        return
    repo.settle_agent_attempt(agent_run_id=agent_run_id, attempt_id=attempt_id,
                              payload={"reason": "start_not_published"})


# LLM: 此检查服务于短锁内接纳/标记；实际激活必须继续在 DB 事务核对，不能把本次读取当激活权。
# 函数用途: 确认收到的非空编号仍属于这个任务；实际激活在对应原子提交边界再次核对。
def assert_expected_runner_attempt(
    manager: object, run_id: str, expected_attempt_id: str, *, pending_only: bool = False, admit: bool = False,
) -> None:
    repo = manager.runtime_db
    if repo is None:
        from .file_runner_start import assert_file_runner_attempt

        assert_file_runner_attempt(manager.load(run_id), expected_attempt_id, pending_only=pending_only)
        return
    run = repo.agent_run_for_run_id(run_id)
    if not expected_attempt_id or run is None or str(run["current_attempt_id"] or "") != expected_attempt_id:
        raise RuntimeConflictError("预留执行轮已失效")
    if pending_only:
        attempt = repo.get_attempt(expected_attempt_id)
        if attempt is None or attempt["status"] != "pending" or float(attempt["ended_at"] or 0) != 0:
            raise RuntimeConflictError("预留执行轮不再等待启动")
        if admit:
            from ..runtime_db.repository import _json_object

            if "planning_origin" in _json_object(attempt["metadata_json"]):
                repo.queue_pending_attempt(str(run["agent_run_id"]), source="runner_dispatch",
                                           reuse_only=expected_attempt_id)
