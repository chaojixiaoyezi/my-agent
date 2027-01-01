# LLM: 监护沿原配置/home及Gateway身份读门管理进程；强停支持POSIX/Windows，不扩大代际权限或把监护者存活当业务ready。
# 模块用途: 消费CLI显式装配的同Agent/路径，管理原Gateway健康与重启；不反向依赖CLI或改变责任/安全接班。
from __future__ import annotations

import hashlib
import json
import math
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from itertools import islice
from pathlib import Path

from ..common.nofollow_fs import read_bytes_beneath
from ..common.process_spawn import SpawnPopen, spawn_popen
from ..common.runtime_manifest import (
    apply_gateway_allocator_defaults,
    strip_free_threaded_tracemalloc,
)
from ..common.strict_json import load_strict_json
from .daemon_control import (
    GatewayStartUnverified,
    RunningPidReport,
    gateway_seed_record,
    gateway_start_slot,
    get_running_pid_report,
    read_pid_file,
    read_pid_record_report,
    remove_pid_file_if_owned,
    write_targeted_gateway_stop_request,
)
from .daemon_metadata import (
    _flocked_sidecar,
    _utc_now_iso,
    build_process_identity,
    process_identity_is_live,
)
from .gateway_state_bounds import GATEWAY_STATE_MAX_BYTES
from .io import read_json_file_report, write_json_file_atomic
from .paths import GatewayPaths, gateway_paths
from .process_control import is_pid_alive, terminate_pid, wait_for_pid_exit
from .restart_service import restart_completed_path, restart_request_path, restart_state_path
from .standalone_sources import (
    StandaloneSourceUnproven,
    check_standalone_sources,
    has_retired_gateway_role,
)
from .status_rendering import (
    GATEWAY_STALE_SECONDS,
    StartupWatch,
    _iso_timestamp,
    gateway_snapshot_readiness,
    starting_sample,
)

# 计划重启等待旧实例交接的宽限秒数。
PLANNED_RESTART_HANDOVER_GRACE_SECONDS = 180.0
# 计划重启等待新实例启动就绪的宽限秒数。
PLANNED_RESTART_STARTING_GRACE_SECONDS = 120.0
# 慢速重启发生后的退避秒数。
SLOW_RESTART_BACKOFF_SECONDS = 300.0


# LLM: 成功只认原provider的sent；去重集保存在同一alert_key账内，单recipient异常不阻断后续绑定。
# 函数用途: 尽力直投管理员告警，只补发尚未成功的接收人，返回当前绑定是否全部送达。
def _deliver_supervisor_admin_alert(supervisor, fault: dict) -> bool:
    from ..conversation.channels import DeliveryContext, ReplyEnvelope
    from ..user_space.admin_channel_identity import list_admin_channel_identities

    agent = supervisor._agent
    service = getattr(agent, "delivery_service", None)
    if service is None or not getattr(agent.config, "admin_channel_identity_enabled", True):
        return False
    entry = fault.setdefault("fault_alerts", {}).setdefault(fault["alert_key"], {})
    previous = entry.get("sent_recipients", [])
    sent = set(previous) if isinstance(previous, list) and all(isinstance(item, str) for item in previous) else set()
    recipients = {json.dumps([identity.channel, identity.user_id], separators=(",", ":")): identity
                  for identity in list_admin_channel_identities(agent.home_paths.root)}
    for recipient, identity in recipients.items():
        if recipient in sent:
            continue
        try:
            receipt = service.deliver(DeliveryContext(identity.channel, identity.user_id,
                idempotency_key="supervisor:" + fault["alert_key"] + ":" + hashlib.sha256(recipient.encode()).hexdigest()),
                ReplyEnvelope(content=(f"Gateway 监护通知：{fault['fault_status']}。"
                    f"原因：{fault['last_failure_reason']}；已尝试重启 {fault['restart_attempts']} 次；"
                    f"慢探针间隔 {fault['slow_probe_interval_seconds']} 秒。")))
            if receipt.delivery_status == "sent":
                sent.add(recipient)
        except Exception:  # noqa: BLE001 单收件人失败只保留其重试义务
            continue
    entry["sent_recipients"] = sorted(sent)
    return bool(recipients) and all(recipient in sent for recipient in recipients)


# LLM: 故障代次取原 Gateway 身份；当前状态缺失沿上一故障代，不能拿 supervisor 存活当业务健康。
# 函数用途: 为告警去重选择服务代次，不改变任何重启或维护状态。
def _supervisor_fault_generation(supervisor, previous: dict) -> str:
    report = read_json_file_report(supervisor._paths.state, context="supervisor.fault.generation")
    state = report.payload or {}
    value = state.get("process_identity")
    if not value and state.get("pid"):
        value = {"pid": state["pid"], "started_at": state.get("started_at")}
    return json.dumps(value, sort_keys=True) if value else str(previous.get("fault_generation") or f"supervisor-{os.getpid()}")


# LLM: 同一原ledger保留成功收件人；全局notified仅汇总，不挡未送达者，读写/通知失败不改监护决策。
# 函数用途: 按服务代次/原因及收件人持久去重故障与恢复通知，沿用五分钟冷却。
def _record_supervisor_fault(supervisor, reason: str, *, recovered: bool = False) -> None:
    try:
        path = supervisor._paths.supervisor_state
        report = read_json_file_report(path, context="supervisor.fault.read")
        previous = report.payload or {}
        if recovered and not previous.get("fault_status"):
            return
        now = time.time()
        generation = (previous.get("fault_generation") if recovered else None) or _supervisor_fault_generation(supervisor, previous)
        phase = "recovery" if recovered else "fault"
        key = hashlib.sha256(f"{generation}:{phase}:{reason}".encode()).hexdigest()
        ledger = dict(previous.get("fault_alerts") or {})
        old = ledger.get(key, {})
        status = "recovered" if recovered else reason
        changed_state = previous.get("fault_status") != status or previous.get("fault_generation") != generation
        fields = {**previous, "fault_generation": generation, "fault_status": status,
            "restart_attempts": supervisor._restart_count,
            "slow_probe_interval_seconds": SLOW_RESTART_BACKOFF_SECONDS, "alert_key": key,
            "alert_notified": bool(old.get("alert_notified")), "fault_alerts": ledger}
        if recovered:
            fields["recovered_at"] = now if changed_state else previous.get("recovered_at", now)
        else:
            fields["last_failure_reason"] = reason
            fields["last_failure_at"] = now if changed_state else previous.get("last_failure_at", now)
        if old and now - float(old.get("last_attempt_at", 0)) < SLOW_RESTART_BACKOFF_SECONDS:
            if fields != previous:
                write_json_file_atomic(path, fields)
            return
        ledger.pop(key, None)
        ledger[key] = {**old, "last_attempt_at": now, "alert_notified": False}
        while len(ledger) > 32:
            ledger.pop(next(iter(ledger)))
        fields["alert_notified"] = False
        write_json_file_atomic(path, {**previous, **fields})
        try:
            notified = _deliver_supervisor_admin_alert(supervisor, fields)
        except Exception:  # noqa: BLE001 最佳努力的独立通道失败不能改变监护
            notified = False
        fields["alert_notified"] = bool(notified)
        ledger[key]["alert_notified"] = bool(notified)
        write_json_file_atomic(path, {**previous, **fields})
    except Exception:  # noqa: BLE001 诊断写入失败不能变成恢复失败或改变重启预算
        return


def _observe_supervisor_failure(supervisor, reason: str = "") -> None:
    """记录实际观察，不触发告警，也不从 PID 缺失推断退出码。"""
    try:
        path = supervisor._paths.supervisor_state
        previous = read_json_file_report(path, context="supervisor.observation.read").payload or {}
        fields = {"first_failure_reason": "", "first_failure_at": None,
                  "last_failure_reason": "", "last_failure_at": None,
                  "last_exit_code": None, **previous,
                  "restart_attempts": int(getattr(supervisor, "_restart_count", 0))}
        if reason:
            now = time.time()
            fields.update(last_failure_reason=reason, last_failure_at=now)
            if not fields.get("first_failure_reason"):
                fields.update(first_failure_reason=reason, first_failure_at=now)
        child = getattr(supervisor, "_gateway_child", None)
        if (type(child) is SpawnedGateway and child is getattr(supervisor, "_gateway_child_origin", None)
                and type(child.process) in _REAL_POPEN_TYPES and child.parent_pid == os.getpid()):
            code = child.process.poll()
            if type(code) is int:
                fields.update(last_exit_code=code, last_exit_pid=child.process.pid,
                              last_exit_observed_at=time.time())
        write_json_file_atomic(path, fields)
    except Exception:  # noqa: BLE001 诊断失败不能改变重启与告警策略
        return


# LLM: 只比较结构化时间；坏值、非有限值及未来时间不能延长交接宽限，不读日志或mtime。
# 函数用途: 检查一个交接时间是否落在给定的最近窗口内。
def _recent_handover_timestamp(value: object, now: float, grace: float) -> bool:
    try:
        timestamp = float(value or 0.0)
        return math.isfinite(timestamp) and 0.0 <= now - timestamp <= grace
    except (TypeError, ValueError, OverflowError):
        return False


# LLM: 原四个事实源不变；排空phase须180秒内新鲜记录或原进程身份实证存活，不以残留阶段永久暂停监护。
# 函数用途: 只在仍可信的排空、原子交接或接班启动窗口避让，不授ready/死亡/迁移。
def _planned_restart_handover_active(supervisor: GatewaySupervisor, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    paths = supervisor._paths
    for path, field, pending in ((restart_request_path(paths), "requested_at", True),
                                 (restart_completed_path(paths), "drained_at", False)):
        report = read_json_file_report(path, context="gateway.supervisor.restart_handover.read")
        payload = report.payload
        if (report.load_error is None and isinstance(payload, dict)
                and (not pending or payload.get("status") == "pending")
                and _recent_handover_timestamp(payload.get(field), now, PLANNED_RESTART_HANDOVER_GRACE_SECONDS)):
            return True
    report = read_json_file_report(paths.state, context="gateway.supervisor.handover_state.read")
    state = report.payload if report.load_error is None and isinstance(report.payload, dict) else {}
    phase = state.get("restart_drain")
    if isinstance(phase, dict) and phase.get("phase") in {"turn_wait", "tool_drain", "exiting"}:
        if _restart_drain_handover_active(supervisor, state, phase, now):
            return True
    report = read_json_file_report(restart_state_path(paths), context="gateway.supervisor.restart_state.read")
    restart_state = report.payload if report.load_error is None and isinstance(report.payload, dict) else {}
    drained_at = restart_state.get("last_drained_at")
    if state.get("termination_kind") == "planned_restart" and _recent_handover_timestamp(
            state.get("stopped_at") or drained_at or state.get("started_at"), now, PLANNED_RESTART_HANDOVER_GRACE_SECONDS):
        return True
    return (state.get("status") == "starting"
            and _recent_handover_timestamp(state.get("started_at"), now, PLANNED_RESTART_STARTING_GRACE_SECONDS)
            and _recent_handover_timestamp(drained_at, now, PLANNED_RESTART_HANDOVER_GRACE_SECONDS))


# LLM: 时间优先取原drain/state字段，缺字段才用原state mtime；ISO沿共享解析，过期/未知仅原进程身份True可继续避让。
# 函数用途: 给磁盘残留排空阶段加时限，不让崩溃时的phase永久阻止自动恢复。
def _restart_drain_handover_active(supervisor, state: dict, drain: dict, now: float) -> bool:
    stamp = drain.get("updated_at") or drain.get("started_at") or state.get("updated_at")
    if not stamp:
        try:
            stamp = supervisor._paths.state.stat().st_mtime
        except OSError:
            stamp = None
    if isinstance(stamp, str):
        try:
            stamp = float(stamp)
        except ValueError:
            stamp = _iso_timestamp(stamp)
    return (_recent_handover_timestamp(stamp, now, PLANNED_RESTART_HANDOVER_GRACE_SECONDS)
            or _standalone_state_identity_status(supervisor)[0] is True)


# LLM: 单进程身份无旧拓扑标记且state.pid与完整出生同绑才观察；坏/缺state非stopped保留None，仅死亡实证或stopped退化为False。
# 函数用途: PID先移除后仍分清存活、死亡及身份未知，缺字段或布尔数值不能取得信号资格。
def _standalone_state_identity_status(supervisor: GatewaySupervisor) -> tuple[bool | None, int | None, dict[str, object] | None]:
    report = read_json_file_report(supervisor._paths.state, context="gateway.supervisor.residual_identity.read")
    state = report.payload
    if report.load_error is not None or not isinstance(state, dict):
        return None, None, None
    if not has_retired_gateway_role(state):
        pid = state.get("pid")
        identity = state.get("process_identity")
        if (type(pid) is int and pid > 0 and isinstance(identity, dict)
                and type(identity.get("pid")) is int and identity["pid"] == pid
                and identity.get("host_id") and identity.get("start_time") is not None):
            return process_identity_is_live(identity), pid, identity
    return (False if state.get("status") == "stopped" else None), None, None


# LLM: CLI维护意图原子发布；有限TTL最少一秒，不授予停止进程或绕过身份检查的权限。
# 函数用途: 写入带有效期、原因和操作者的维护锁。
def write_maintenance_lock(paths: GatewayPaths, *, reason: str, actor: str = "cli", ttl_seconds: float = 1800.0) -> dict:
    ttl = float(ttl_seconds)
    if not math.isfinite(ttl):
        raise ValueError("维护锁TTL必须是有限秒数")
    now = time.time()
    lock = {"schema": "my-agent.maintenance-lock.v1", "reason": str(reason), "actor": str(actor),
            "created_at": now, "expires_at": now + max(1.0, ttl), "pid": os.getpid()}
    write_json_file_atomic(paths.maintenance_lock, lock)
    return lock


# LLM: 原子替换允许无副作用读取；缺失、坏JSON、非法有效期均不构成活动锁，不清理过期记录。
# 函数用途: 只读取得尚未到期的维护锁，显式now=0也有效。
def read_maintenance_lock(paths: GatewayPaths, *, now: float | None = None) -> dict | None:
    try:
        lock = json.loads(paths.maintenance_lock.read_text(encoding="utf-8"))
        expires = lock.get("expires_at") if isinstance(lock, dict) else None
        if type(expires) not in (int, float) or not math.isfinite(expires):
            return None
    except (OSError, ValueError, OverflowError):
        return None
    return lock if expires > (time.time() if now is None else now) else None


# LLM: 只删除所选Gateway的维护文件；不存在是幂等成功，不吞掉权限/IO错误。
# 函数用途: 解除维护暂停并报告是否确实删除了锁。
def clear_maintenance_lock(paths: GatewayPaths) -> bool:
    try:
        paths.maintenance_lock.unlink()
    except FileNotFoundError:
        return False
    return True


# LLM: payload与读取错误分列，未知不能当作健康或启动授权。
# 类用途: 承载监护读取结果及结构化错误。
@dataclass(frozen=True)
class SupervisorPayloadReport:
    payload: dict | None
    load_error: dict | None = None


def _read_supervisor_payload_report(path: Path, *, context: str) -> SupervisorPayloadReport:
    if not path.exists():
        return SupervisorPayloadReport(None)
    report = read_json_file_report(path, context=context)
    return SupervisorPayloadReport(report.payload if report.payload else None, report.load_error)


# LLM: 兼容字典投影；需要区分损坏的调用方应读report接口。
# 函数用途: 读取适配器状态，不存在或失败返回空字典。
def read_adapter_state(state_path: Path) -> dict:
    return read_adapter_state_report(state_path).payload or {}


# LLM: 复用原JSON读口及错误报告，不将坏记录标作running。
# 函数用途: 获取适配器状态和读取失败信息。
def read_adapter_state_report(state_path: Path) -> SupervisorPayloadReport:
    return _read_supervisor_payload_report(state_path, context="gateway.supervisor.adapter_state.read")


# LLM: 只投影原心跳文件，存在性不代表角色健康。
# 函数用途: 读取Gateway心跳并保留解析错误。
def read_gateway_heartbeat_report(heartbeat_path: Path) -> SupervisorPayloadReport:
    return _read_supervisor_payload_report(heartbeat_path, context="gateway.supervisor.heartbeat.read")


# LLM: 仅追加本轮诊断并记录日志，不据错误修补身份或清PID。
# 函数用途: 保存健康检查读取失败原因。
def record_health_load_error(
    load_errors: list[dict],
    load_error: dict,
    *,
    log_warn: Callable[[str], None],
) -> None:
    load_errors.append(load_error)
    log_warn(
        "Gateway health load error: "
        f"context={load_error.get('context', '')} "
        f"path={load_error.get('path', '')} "
        f"reason={load_error.get('reason', '')} "
        f"error={load_error.get('message', '')}"
    )


def _configuration_bytes(supervisor):
    path = Path(supervisor.config_path).expanduser().absolute()
    content = read_bytes_beneath(path.parent, (path.name,), max_bytes=4 * 1024 * 1024)
    if content is None:
        raise ValueError('supervisor_config_unconfirmed')
    return content


# 沿真实子进程的 HOME 和配置入口复核规范 Gateway 根，首末读取不同即拒绝启动。
# 函数用途: 防止缓存Agent配置与公开子CLI将读取的真实配置分叉。
def _require_start_configuration(supervisor):
    from ..settings import load_config
    from ..settings.services.runtime_config_env import apply_runtime_config_environment
    from ..user_space.home_layout import home_paths
    from ..user_space.home_root import configured_home_root
    from ..user_space.owner_resolver import (
        home_paths_with_owner,
        owner_identity_from_config,
        resolve_owner_home,
    )
    from ..user_space.runtime_paths import runtime_paths_for_agent

    raw = _configuration_bytes(supervisor)
    path = Path(supervisor.config_path).expanduser().resolve()
    home = Path(supervisor._agent.home_paths.root).resolve()
    environment = {**os.environ, 'MY_AGENT_HOME': str(home), 'MY_AGENT_CONFIG': str(path)}
    config = apply_runtime_config_environment(load_config(path), env=environment)
    base = home_paths(configured_home_root(config, env=environment))
    if base.root.resolve() != home:
        raise ValueError('supervisor_current_configuration_home_changed')
    # 复用 CLI 的纯路径解析，不修改监护者或其他子进程的环境。
    owner = resolve_owner_home(base.root, owner_identity_from_config(config))
    scoped = home_paths_with_owner(base, owner)
    gateway = runtime_paths_for_agent(config, owner.home_dir, scoped)['gateway_workspace']
    if gateway.resolve() != supervisor._paths.root.resolve() or _configuration_bytes(supervisor) != raw:
        raise ValueError('supervisor_current_configuration_source_changed')


# LLM: 原PID记录有活进程或读取未知时不是空槽；仍只沿原公开配置启动。
# 函数用途: 确认可启动后创建原Gateway子进程，并有界等其真实角色就绪。
def start_gateway(supervisor) -> int | None:
    supervisor._resolve_agent_and_paths()
    if read_maintenance_lock(supervisor._paths) is not None:
        return None
    report = get_running_pid_report(supervisor._paths.pid, cleanup_stale=False)
    if report.pid is not None or report.load_error is not None:
        _observe_supervisor_failure(supervisor, "gateway_start_identity_unconfirmed")
        supervisor._log_error("Gateway已有进程或身份无法确认；请先用原Gateway状态/停止入口核验，不重复启动。")
        return None
    try:
        _require_start_configuration(supervisor)
        check_standalone_sources(supervisor._paths)
    except StandaloneSourceUnproven as error:
        _observe_supervisor_failure(supervisor, error.error_code)
        supervisor._log_error(f"{error.error_code}：{error}")
        return None
    except (OSError, ValueError) as error:
        _observe_supervisor_failure(supervisor, "gateway_start_identity_unconfirmed")
        supervisor._log_error(f"Gateway启动配置或目录未确认：{type(error).__name__}；请核对所选配置及 HOME。")
        return None
    cmd = [sys.executable, "-m", "agent_py_agent", "--config", supervisor.config_path, "gateway", "run"]
    creationflags, start_new_session = _gateway_process_flags()
    try:
        with gateway_start_slot(supervisor._paths.pid) as inspect_slot:
            existing, publish = inspect_slot()
            if existing:
                return None
            spawned = time.time()
            process = _spawn_gateway_process(supervisor, cmd, creationflags, start_new_session)
            identity = build_process_identity(process.pid, gateway=True)
            retain_spawned_gateway(supervisor, process, identity)
            publish(gateway_seed_record(identity, cmd, spawned))
            supervisor._startup.observe({"process_identity": identity}, time.monotonic())
    except (OSError, GatewayStartUnverified) as exc:
        supervisor._log_error(f"Gateway子进程启动失败：{type(exc).__name__}")
        _observe_supervisor_failure(supervisor, "gateway_spawn_failed")
        return None
    return _wait_for_gateway_start(supervisor, process)


# LLM: 沿平台原脱离终端方式创建子进程，不提升权限。
# 函数用途: 返回Windows创建标志或POSIX新会话开关。
def _gateway_process_flags() -> tuple[int, bool]:
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return flags, False
    return 0, True


# LLM: home/config来自原可信Agent；低碎片参数只填未设置项，不覆盖服务管理器显式选择。
# 函数用途: 在同一宿主目录记录启动日志并创建原Gateway进程，不复制配置或业务状态。
def _spawn_gateway_process(supervisor, cmd: list[str], creationflags: int, start_new_session: bool):
    supervisor._paths.root.mkdir(parents=True, exist_ok=True)
    environment = apply_gateway_allocator_defaults(os.environ.copy())
    environment["MY_AGENT_HOME"] = str(supervisor._agent.home_paths.root.resolve())
    environment["MY_AGENT_CONFIG"] = str(Path(supervisor.config_path).expanduser().resolve())
    environment["MY_AGENT_DAEMON_LOG_PATH"] = str(supervisor._paths.log)
    # S0-4：free-threaded 子进程不继承分配追踪（GIL 关闭时多线程分配会死锁）。
    environment = strip_free_threaded_tracemalloc(environment)
    with supervisor._paths.log.open("ab") as log_file:
        return spawn_popen(
            cmd, cwd=str(Path(supervisor.config_path).resolve().parent.parent),
            env=environment, stdin=subprocess.DEVNULL, stdout=log_file, stderr=subprocess.STDOUT,
            creationflags=creationflags, start_new_session=start_new_session,
        )


# 临界一次先核实是否已就绪或有新进展，再判断是否连续 120 秒没有工作。
def _wait_for_gateway_start(supervisor, process) -> int | None:
    first_deadline = deadline = time.monotonic() + GATEWAY_STALE_SECONDS
    attempt = 0
    while True:
        if process.poll() is not None:
            _observe_supervisor_failure(supervisor, "gateway_start_child_exited")
            supervisor._log_error("Gateway子进程在就绪前已退出。")
            return None
        if supervisor._is_gateway_healthy(quiet_unconfirmed=True):
            report = get_running_pid_report(supervisor._paths.pid, cleanup_stale=False)
            if report.pid == process.pid:
                return complete_gateway_start(supervisor, process, report.pid)
        if supervisor.gateway_is_still_starting():
            deadline = supervisor._startup.deadline
        if time.monotonic() >= (first_deadline if supervisor._stop_requested else deadline):
            break
        time.sleep(min(0.5, 0.05 * (2 ** min(attempt, 4))))
        attempt += 1
    supervisor._is_gateway_healthy(quiet_unconfirmed=False)
    _observe_supervisor_failure(supervisor, "gateway_start_timeout")
    supervisor._log_error("网关启动已连续 120 秒未确认进展，将由监护循环复核本代。")
    return None


# LLM: 原角色/出生门保持；PID先移除时由原状态补充三值等待，末核后才TERM/KILL，未知拒止。
# 函数用途: 关停准确旧Gateway，包括先清PID但尚未退出的单进程，保留TERM成功短路与原强停门。
def stop_gateway(supervisor, timeout: float | None = None, *, expected_identity: dict | None = None,
                 missing_pid=False, stalled=()) -> bool:
    supervisor._resolve_agent_and_paths()
    if timeout is None:
        from ..settings.config import AgentConfig

        timeout = getattr(supervisor._agent.config, "gateway_stop_timeout", AgentConfig.gateway_stop_timeout)
    report = get_running_pid_report(supervisor._paths.pid, cleanup_stale=False)
    if report.load_error is not None or (missing_pid and report.pid is not None):
        return False
    try:
        raw = read_bytes_beneath(supervisor._paths.root, (supervisor._paths.state.name,), max_bytes=GATEWAY_STATE_MAX_BYTES)
        if raw is not None:
            state = load_strict_json(raw)
            if not isinstance(state, dict) or has_retired_gateway_role(state):
                supervisor._log_error("Gateway 状态不属于单进程实例；请核实原进程，保留现场。")
                return False
    except (OSError, ValueError, TypeError) as error:
        supervisor._log_error(f"Gateway 状态文件不可确认：{type(error).__name__}；请核实原目录与文件权限。")
        return False
    if report.pid is None:
        if expected_identity is not None and not stalled:
            return process_identity_is_live(expected_identity) is False
        if missing_pid and raw is None:
            return True
        live, pid, identity = _standalone_state_identity_status(supervisor)
        if live is not True:
            return live is False
        # 网关总是先登记 PID 再写状态。读完状态 PID 仍然没有，就是退到一半卡住的旧代，照常等到时限再停；有了就是刚被手动拉起的。
        if missing_pid and get_running_pid_report(supervisor._paths.pid, cleanup_stale=False).pid is not None:
            return False
    else:
        pid = report.pid
        record = read_pid_record_report(supervisor._paths.pid)
        value = record.payload or {}
        identity = {key: value.get(key) for key in ("host_id", "pid", "start_time")}
        if record.load_error or value.get("kind") != "my-agent-gateway" or identity["pid"] != pid:
            return False
    if expected_identity is not None and identity != expected_identity:
        return False
    if report.pid is not None:
        if (process_identity_is_live(identity) is not True
                or _write_supervisor_stop_request(supervisor, pid, identity, stalled) is None):
            return False
    if _wait_gateway_exit(supervisor, pid, identity, timeout):
        return True
    if report.pid is not None:
        if (not _may_signal(supervisor, identity, stalled)
                or _capture_unresponsive_gateway_diagnostics(supervisor, pid, identity) is False):
            return False
    if not _may_signal(supervisor, identity, stalled):
        return False
    terminate_pid(pid)
    if _wait_gateway_exit(supervisor, pid, identity, 5):
        return True
    return _force_stop_gateway(supervisor, pid, identity, stalled)


def _may_signal(supervisor, identity, stalled):
    if (stalled and not _still_stalled(supervisor, stalled)) or process_identity_is_live(identity) is not True:
        supervisor._log_warn("原网关身份或停滞条件已无法确认，未继续发送信号。请核对网关状态。")
        return False
    return True


# LLM: 当前process_control/io无强停原语；POSIX用SIGKILL，缺失时用Windows TerminateProcess对应的SIGTERM；调用者仍须核原代。
# 函数用途: 跨平台强制终止已核验的原Gateway，发送失败不吞作成功。
def kill_pid(pid: int) -> None:
    os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))


# LLM: TERM失败后重核完整旧身份；使用跨平台强停，物理退出不等于业务排空。
# 函数用途: 仅同代目标升级强停，确认退出后再清旧代文件。
def _force_stop_gateway(supervisor, pid: int, identity: dict, stalled=()) -> bool:
    if not _may_signal(supervisor, identity, stalled):
        return False
    supervisor._log_warn(f"原Gateway(pid={pid})在SIGTERM后未退出，已核验同代身份并升级强制终止。")
    try:
        kill_pid(pid)
    except OSError as error:
        supervisor._log_warn(f"Gateway强制终止发送未确认：{type(error).__name__}")
        return False
    exited = bool(_wait_gateway_exit(supervisor, pid, identity, 5))
    if exited:
        _cleanup_force_stopped_gateway(supervisor, identity)
    return exited


# LLM: 使用原写者同一sidecar锁比较后删除；严格比较原身份，不让旧代清理后继或legacy未知请求。
# 函数用途: 强停已确认退出后，只清仍绑定旧Gateway的PID与stop请求。
def _cleanup_force_stopped_gateway(supervisor, identity: dict) -> None:
    paths = supervisor._paths
    try:
        with _flocked_sidecar(paths.pid):
            report = read_pid_record_report(paths.pid)
            record = report.payload or {}
            if (report.load_error is None and record.get("kind") == "my-agent-gateway"
                    and {key: record.get(key) for key in identity} == identity):
                paths.pid.unlink(missing_ok=True)
            with _flocked_sidecar(paths.stop_request):
                stop = read_json_file_report(paths.stop_request, context="gateway.supervisor.stop_cleanup.read")
                if stop.load_error is None and (stop.payload or {}).get("target_process") == identity:
                    paths.stop_request.unlink(missing_ok=True)
    except OSError as error:
        supervisor._log_warn(f"Gateway旧代文件清理未完成：{type(error).__name__}")


# LLM: 只读proc元数据，各文件限量且线程最多16项；不读命令正文，不扩权限，采集失败不伪造诊断。
# 函数用途: 提取卡死Gateway的Linux状态与等待点摘要。
def _linux_gateway_diagnostics(pid: int) -> dict:
    root = Path(f"/proc/{pid}")
    status = _read_gateway_proc_value(root / "status", 8192)
    result = {key: value.strip()[:128] for line in status.splitlines() if ":" in line
              for key, value in [line.split(":", 1)] if key in {"State", "VmRSS", "VmSwap", "Threads"}}
    result["wchan"] = _read_gateway_proc_value(root / "wchan", 128).strip()
    result["task_wchan"] = {}
    deadline = time.monotonic() + 0.5
    try:
        with os.scandir(root / "task") as tasks:
            for entry in islice(tasks, 16):
                if time.monotonic() >= deadline:
                    break
                if entry.name.isdecimal():
                    result["task_wchan"][entry.name] = _read_gateway_proc_value(root / "task" / entry.name / "wchan", 128).strip()
    except OSError as error:
        result["task_error"] = type(error).__name__
    if not any(key in result for key in ("State", "VmRSS", "VmSwap", "Threads")):
        result["status_error"] = status[:128]
    return result


# LLM: proc文件只读且最多limit字符，权限/消失以错误类型呈现；不把失败解释成目标无阻塞。
# 函数用途: 有界读取单个诊断字段。
def _read_gateway_proc_value(path: Path, limit: int) -> str:
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            return stream.read(limit)
    except OSError as error:
        return f"unavailable:{type(error).__name__}"


# LLM: 旧版SIGUSR1默认可致退出，只有同代state已公告注册且末核仍活才发送；诊断不授重启或清记录权。
# 函数用途: 停止请求超时后记录Linux摘要，并请求已注册的Gateway导出全线程栈。
def _capture_unresponsive_gateway_diagnostics(supervisor, pid: int, identity: dict) -> bool | None:
    if sys.platform.startswith("linux"):
        summary = _linux_gateway_diagnostics(pid)
        supervisor._log_warn(f"Gateway(pid={pid})停止超时诊断：{json.dumps(summary, ensure_ascii=False)}")
    if not hasattr(signal, "SIGUSR1"):
        return None
    state = read_json_file_report(supervisor._paths.state, context="gateway.supervisor.diagnostics.read")
    payload = state.payload or {}
    if (state.load_error is not None or payload.get("diagnostic_sigusr1") is not True
            or payload.get("process_identity") != identity or payload.get("pid") != pid):
        supervisor._log_warn("Gateway未公告同代SIGUSR1诊断注册，跳过栈信号。")
        return None
    if process_identity_is_live(identity) is not True:
        supervisor._log_warn("Gateway诊断前身份变化或不可核验，拒绝发送信号。")
        return False
    try:
        os.kill(pid, signal.SIGUSR1)
    except OSError as error:
        supervisor._log_warn(f"Gateway栈信号发送未确认：{type(error).__name__}")
    return None


@dataclass(frozen=True)
class SpawnedGateway:
    process: object
    identity: dict
    parent_pid: int


_REAL_POPEN_TYPES = (SpawnPopen.__base__, SpawnPopen)


# 保留原 Popen 和出生身份。启动超时后仍由创建它的监护者回收。
# 函数用途: 保存本监护者创建的直接子进程，避免依赖subprocess全局隐式清理。
def retain_spawned_gateway(supervisor, process, identity=None):
    if type(process) not in _REAL_POPEN_TYPES:
        return
    child = SpawnedGateway(process, {}, os.getpid())
    supervisor._gateway_child = supervisor._gateway_child_origin = child
    identity = identity or build_process_identity(process.pid, gateway=True)
    child = SpawnedGateway(process, identity, os.getpid())
    supervisor._gateway_child = supervisor._gateway_child_origin = child


# LLM: ready还须原Popen启动前已捕获birth与Gateway原PID记录一致；未知不补出生或把原Popen.pid直接当ready。
# 函数用途: 在健康回执返回前再次绑定准确原child。
def require_ready_child(supervisor, process, identity):
    if type(process) not in _REAL_POPEN_TYPES:
        return
    child = getattr(supervisor, '_gateway_child', None)
    if (child is not getattr(supervisor, '_gateway_child_origin', None) or type(child) is not SpawnedGateway
            or child.process is not process or child.identity != identity or process.poll() is not None):
        raise ValueError('supervisor_original_child_unconfirmed')


# LLM: 只poll监护者保留的原始子进程；真实poll可reap自身child，但只有冻结birth相符且原身份已死才作target退出事实。
# 函数用途: 有界等本监护者启动的Gateway，外部进程返回None继续原OS等待，不从PID构造或回收别代进程。
def wait_spawned_gateway_exit(supervisor, pid, identity, timeout):
    child = getattr(supervisor, '_gateway_child', None)
    if child is None:
        return None
    if (child is not getattr(supervisor, '_gateway_child_origin', None) or type(child) is not SpawnedGateway
            or type(child.process) not in _REAL_POPEN_TYPES or child.parent_pid != os.getpid()
            or child.process.pid != pid or child.identity != identity):
        return None
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        code = child.process.poll()
        if type(code) is int and process_identity_is_live(identity) is False:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


# LLM: 只从原PID记录绑定立即捕获的child；读取或出生未知返回未就绪，仍保原对象，不造ready回执。
# 函数用途: 在原等待预算中完成准确Gateway启动确认，避免等待循环内嵌身份处理。
def complete_gateway_start(supervisor, process, pid):
    record = read_pid_record_report(supervisor._paths.pid)
    value = record.payload or {}
    identity = {key: value.get(key) for key in ('host_id', 'pid', 'start_time')}
    try:
        if record.load_error:
            raise ValueError('supervisor_original_child_unconfirmed')
        require_ready_child(supervisor, process, identity)
    except ValueError:
        supervisor._log_error("Gateway原child出生未确认，保留句柄及记录。")
        return None
    supervisor._log_info(f"Gateway已就绪：pid={pid}")
    return pid


# LLM: 只对本监护者真实保留的子进程使用Popen poll/reap；外部进程原OS等待不变，绝不由PID重建进程对象。
# 函数用途: 让准确原Gateway退出等待不被已退出但未回收的child僵尸卡住。
def _wait_gateway_exit(supervisor, pid, identity, timeout):
    result = wait_spawned_gateway_exit(supervisor, pid, identity, timeout)
    return wait_for_pid_exit(pid, timeout) if result is None else result


# LLM: 复用共同targeted stop writer并携带已冻结旧身份；PID锁内末核和原TERM前重核共同阻止换代串杀。
# 函数用途: 让 Supervisor 精确停止刚刚检查到的那一代 Gateway。
def _write_supervisor_stop_request(supervisor, pid: int, expected_identity: dict | None = None, stalled=()) -> dict[str, object] | None:
    return write_targeted_gateway_stop_request(
        supervisor._paths.pid,
        supervisor._paths.stop_request,
        reason="supervisor shutdown",
        target_pid=pid,
        source="gateway_supervisor",
        expected_identity=expected_identity,
        still_stalled=(lambda: _still_stalled(supervisor, stalled)) if stalled else None,
    )


def _still_stalled(supervisor, movement):
    """只有自动处理启动停滞才携带到期样本。显式停机不继承上一轮巡检的判断。"""
    return (not supervisor._is_gateway_healthy(quiet_unconfirmed=True) and not supervisor.gateway_is_still_starting()
            and bool(supervisor._starting) and supervisor._startup.movement == movement)


# LLM: 计划交接先暂停干预，快预算耗尽改有界慢探针，进程退出无法核实时不启动。
# 函数用途: 避开原安全重启交接，在原精确停止和整代关闭之后执行受节流的恢复。
# LLM: 在原恢复链外围记录触顶/慢探针失败；通知异常不改变返回结果与原维护锁避让。
# 函数用途: 执行原精确恢复，并记录首次预算耗尽、慢探针失败或成功恢复。
def restart_gateway(supervisor) -> bool:
    supervisor._slow_probe_started = False
    result = _restart_gateway_attempt(supervisor)
    if result:
        _record_supervisor_fault(supervisor, "gateway_recovered", recovered=True)
    elif supervisor._slow_probe_started:
        _record_supervisor_fault(supervisor, "slow_probe_failed")
    elif supervisor._restart_count >= supervisor.max_restart_attempts:
        _record_supervisor_fault(supervisor, "restart_budget_exhausted")
    return result


# LLM: 先停止并确认原进程退出，再启动接班者，不依赖告警送达结果。
# 函数用途: 执行一次受预算约束的原 Gateway 恢复尝试。
def _restart_gateway_attempt(supervisor) -> bool:
    supervisor._resolve_agent_and_paths()
    if read_maintenance_lock(supervisor._paths) is not None:
        return False
    now = time.time()
    if supervisor._is_gateway_healthy(quiet_unconfirmed=True) or supervisor.gateway_is_still_starting():
        return False
    if not supervisor._starting and _planned_restart_handover_active(supervisor, now):
        supervisor._log_info("检测到计划内安全重启交接正在进行，跳过Supervisor重启。")
        return False
    if not _restart_budget_allows(supervisor, now):
        return False
    supervisor._restart_count += 1
    _observe_supervisor_failure(supervisor, "gateway_restart_attempt")
    supervisor._last_restart_at = time.time()
    supervisor._log_warn(
        f"Gateway unhealthy. Restarting (attempt {supervisor._restart_count}/{supervisor.max_restart_attempts})..."
    )
    target = supervisor._health_target
    stalled = supervisor._startup.movement if supervisor._starting else ()
    if not supervisor._stop_gateway(expected_identity=target, missing_pid=target is None, stalled=stalled):
        supervisor._log_error("原Gateway未确认停止，拒绝启动第二个进程。")
        return False
    gateway_pid = supervisor._start_gateway()
    if gateway_pid:
        supervisor._gateway_pid = gateway_pid
        return True
    supervisor._log_error("Failed to restart gateway")
    return False


# LLM: max<=0/last=0仍拒绝；300秒慢探针先核原cooldown再更新时间，失败的身份捕获也节流；不调用停止/启动。
# 函数用途: 保留快速恢复预算，耗尽后至多每五分钟放行一次原恢复尝试。
def _restart_budget_allows(supervisor, now: float) -> bool:
    exhausted = supervisor._restart_count >= supervisor.max_restart_attempts
    if exhausted:
        _record_supervisor_fault(supervisor, "restart_budget_exhausted")
    last_at = float(getattr(supervisor, "_last_restart_at", 0.0) or 0.0)
    if exhausted and (supervisor.max_restart_attempts <= 0 or last_at <= 0.0 or not math.isfinite(last_at)
                      or now - last_at < SLOW_RESTART_BACKOFF_SECONDS):
        supervisor._log_error(f"Max restart attempts ({supervisor.max_restart_attempts}) reached. "
                              "Supervisor will continue monitoring but not restart.")
        return False
    if now - last_at < supervisor.restart_cooldown:
        supervisor._log_info(f"Restart cooldown active ({supervisor.restart_cooldown}s). Skipping.")
        return False
    if exhausted:
        supervisor._log_warn(f"Max restart attempts ({supervisor.max_restart_attempts}) previously reached; "
                             f"attempting slow-backoff recovery probe after {int(SLOW_RESTART_BACKOFF_SECONDS)}s...")
        supervisor._last_restart_at = now
        supervisor._slow_probe_started = True
    return True


# LLM: 监护只发布自身身份；初始启动也尊重原计划交接，不能在旧进程持锁时创建竞争Gateway。
#   另一已验身份的监护在位时先等其退出再登记，等待中收到退出信号则直接返回，不登记、不碰Gateway。
# 函数用途: 以维护锁和安全重启事实守住冷启动，再运行原监护与停止循环。
def run_supervisor_loop(supervisor) -> int:
    supervisor._log_info("Gateway supervisor starting")
    supervisor._resolve_agent_and_paths()
    supervisor_pid_path = supervisor._paths.supervisor_pid
    if not _wait_for_recorded_supervisor_exit(supervisor, supervisor_pid_path):
        return 0
    _prepare_supervisor_run(supervisor, supervisor_pid_path)
    if read_maintenance_lock(supervisor._paths) is not None:
        supervisor._log_info("Supervisor paused: maintenance lock active")
    elif (not _planned_restart_handover_active(supervisor, time.time()) and not supervisor._is_gateway_healthy()
          and not supervisor.gateway_is_still_starting()):
        _observe_supervisor_failure(supervisor, "gateway_initial_health_unconfirmed")
        supervisor._start_gateway()
    _log_supervisor_active(supervisor)
    _monitor_until_stopped(supervisor)
    _finish_supervisor_run(supervisor, supervisor_pid_path)
    return 0


# LLM: 不加锁：只用原read_supervisor_process_report身份读口。记录指向另一已验身份的存活监护时不覆盖其记录、不碰Gateway，
#   每3秒复查直到它退出；记录撤下后给原进程至多5秒写完终态。损坏/未验身份/已死/缺失记录照旧立即接管，绝不无限等。
#   等待中SIGTERM/SIGINT只置原退出意图并返回False，调用方不得走会停Gateway的收尾。
# 函数用途: 前台监护（systemd ExecStart路径）登记前等待已在位的另一监护退出；返回是否可以接管。
def _wait_for_recorded_supervisor_exit(supervisor, supervisor_pid_path: Path) -> bool:
    waiting_pid = None
    while not supervisor._stop_requested:
        report = read_supervisor_process_report(supervisor_pid_path)
        value = report.payload or {}
        if report.load_error is not None or value.get("alive") is not True or value.get("pid") == os.getpid():
            if waiting_pid is None:
                return True
            wait_for_pid_exit(waiting_pid, 5.0)
            if supervisor._stop_requested:
                break
            supervisor._log_info(f"原监护进程 pid={waiting_pid} 已退出，本进程接管监护。")
            return True
        if waiting_pid is None:
            waiting_pid = value.get("pid")
            signal.signal(signal.SIGTERM, supervisor._handle_signal)
            signal.signal(signal.SIGINT, supervisor._handle_signal)
            supervisor._log_warn(f"另一个监护进程仍在运行 pid={waiting_pid}；本进程等待其退出后再接管，不覆盖其PID记录、不触碰Gateway。")
        for _ in range(3):
            if supervisor._stop_requested:
                break
            time.sleep(1.0)
    supervisor._log_info("等待接管期间收到退出信号；未登记PID、未触碰Gateway，直接退出。")
    return False


# LLM: PID/state属于supervisor角色；使用原真实process identity，绝不调用写Gateway状态的write_runtime_status。
# 函数用途: 原子登记本监护进程并安装原退出信号处理器，不覆盖Gateway资料。
def _prepare_supervisor_run(supervisor, supervisor_pid_path: Path) -> None:
    identity = build_process_identity()
    # 上一任没来得及取的条子作废：本进程开工时自己会看网关在不在。
    supervisor._paths.start_request.unlink(missing_ok=True)
    write_json_file_atomic(supervisor_pid_path, {**identity, "kind": "my-agent-supervisor", "updated_at": _utc_now_iso(),
                                                 "takes_start_request_for": supervisor.config_path})
    signal.signal(signal.SIGTERM, supervisor._handle_signal)
    signal.signal(signal.SIGINT, supervisor._handle_signal)
    _write_supervisor_state(supervisor, identity, "running")


# LLM: 独立路径只表示监护者生命周期，不为Gateway/worker授ready或owner权；身份始终来自原进程context。
# 函数用途: 原子写监护状态，便于状态命令区分监护进程与业务服务。
def _write_supervisor_state(supervisor, identity: dict, status: str) -> None:
    report = read_json_file_report(supervisor._paths.supervisor_state, context="supervisor.lifecycle.read")
    previous = report.payload or {}
    write_json_file_atomic(supervisor._paths.supervisor_state, {
        **previous,
        "role": "supervisor", "status": status, "pid": identity["pid"],
        "process_identity": identity, "updated_at": _utc_now_iso(),
        "first_failure_reason": previous.get("first_failure_reason", ""),
        "first_failure_at": previous.get("first_failure_at"),
        "last_failure_reason": previous.get("last_failure_reason", ""),
        "last_failure_at": previous.get("last_failure_at"),
        "last_exit_code": previous.get("last_exit_code"),
        "restart_attempts": int(getattr(supervisor, "_restart_count", 0)),
    })


# LLM: 只展示监护节奏，不将active日志作为Gateway就绪证明。
# 函数用途: 记录当前健康检查与恢复选项。
def _log_supervisor_active(supervisor) -> None:
    supervisor._log_info(
        f"Supervisor active: check_interval={supervisor.check_interval}s, "
        f"heartbeat_timeout={supervisor.heartbeat_timeout}s, "
        f"max_restarts={supervisor.max_restart_attempts}"
    )


# LLM: 健康检查由原间隔驱动；维护判断留在每次检查入口，不缓存锁状态。
# 函数用途: 在收到退出信号前周期检查服务。
def _monitor_until_stopped(supervisor) -> None:
    last_check = 0.0 if supervisor._starting else time.time()
    consecutive_failures = 0
    while not supervisor._stop_requested:
        time.sleep(1.0)
        now = time.time()
        if supervisor._paths.start_request.exists():
            supervisor._paths.start_request.unlink(missing_ok=True)
            if not supervisor._is_gateway_healthy(quiet_unconfirmed=True) and not supervisor.gateway_is_still_starting():
                supervisor._log_info("收到启动网关的请求。")
                supervisor._start_gateway()
            last_check, consecutive_failures = time.time(), 0
            continue
        if now - last_check < supervisor.check_interval:
            continue
        last_check = now
        consecutive_failures = _run_health_check(supervisor, consecutive_failures)


# 网关子进程平滑运行后重置重启计数预算的观察窗口。
RESTART_BUDGET_RESET_SECONDS = 600.0


# LLM: 维护早退及不健康均清连续起点；计划交接优先，原三次失败门/Adapter意图不变，未观察时间不回填为健康。
# 函数用途: 不干扰安全重启或维护，在重新开始的实际健康窗口满600秒后才回收预算。
def _run_health_check(supervisor, consecutive_failures: int) -> int:
    supervisor._resolve_agent_and_paths()
    if read_maintenance_lock(supervisor._paths) is not None:
        supervisor._healthy_since_at = 0.0
        return 0
    healthy = supervisor._is_gateway_healthy()
    now = time.time()
    if not healthy:
        supervisor._last_unhealthy_at = now
        supervisor._healthy_since_at = 0.0
        if supervisor.gateway_is_still_starting():
            return 0
        if supervisor._starting:
            supervisor._restart_gateway()
            return 0
        if _planned_restart_handover_active(supervisor, now):
            supervisor._log_info("检测到Gateway正在执行计划内安全重启交接，跳过本次不健康计数与干预。")
            return 0
    adapter_healthy = supervisor._check_adapter_health()
    if healthy:
        _record_supervisor_fault(supervisor, "gateway_recovered", recovered=True)
        _reset_stable_restart_budget(supervisor, now)
        if not adapter_healthy and _adapter_should_run(read_adapter_state(supervisor._paths.root / "adapter_state.json")):
            supervisor._restart_adapter()
        return 0
    _observe_supervisor_failure(supervisor, "gateway_health_unconfirmed")
    consecutive_failures += 1
    supervisor._log_warn(
        f"Gateway health check failed (consecutive={consecutive_failures}): "
        "PID file missing, process dead, or heartbeat stale"
    )
    if not adapter_healthy:
        supervisor._log_warn("Adapter is also not running")
    if consecutive_failures >= 3:
        supervisor._restart_gateway()
        return 0
    return consecutive_failures


# LLM: 首个健康采样以now起算，锚点取restart/unhealthy/since最大值；暂停前或更早重启的起点不能越过最新事实。
# 函数用途: 满600秒实际健康观察窗口后才清预算，不把维护间隔或未监测的重启后时间充数。
def _reset_stable_restart_budget(supervisor, now: float) -> None:
    restart_count = int(getattr(supervisor, "_restart_count", 0) or 0)
    last_restart_at = float(getattr(supervisor, "_last_restart_at", 0.0) or 0.0)
    last_unhealthy_at = float(getattr(supervisor, "_last_unhealthy_at", 0.0) or 0.0)
    healthy_since = float(getattr(supervisor, "_healthy_since_at", 0.0) or 0.0)
    if healthy_since <= 0.0:
        healthy_since = now
        supervisor._healthy_since_at = healthy_since
    healthy_anchor = max(last_restart_at, last_unhealthy_at, healthy_since)
    if restart_count > 0 and healthy_anchor > 0.0 and now - healthy_anchor >= RESTART_BUDGET_RESET_SECONDS:
        supervisor._restart_count = 0
        _observe_supervisor_failure(supervisor)
        supervisor._last_unhealthy_at = 0.0
        supervisor._healthy_since_at = 0.0
        supervisor._log_info("Gateway已稳定健康运行满600秒，重置监护重启计数。")


# LLM: 只有显式adapter stop（reason="user request"）是停用意图；failed及信号等非用户原因的stopped与running同样应在线；
#   缺原因或其它状态（starting等）保守不恢复。
# 函数用途: 按adapter_state记录判断适配器是否应由监护自动拉起。
def _adapter_should_run(state: dict) -> bool:
    status, reason = state.get("state"), state.get("reason")
    if status in ("running", "failed"):
        return True
    return status == "stopped" and isinstance(reason, str) and reason not in ("", "user request")


# LLM: 仅恢复应在线（running/failed/非用户原因stopped）且PID已死/缺失的Adapter；未知PID读错误拒绝，单调时钟确保失败尝试也至少间隔30秒。
# 函数用途: 用同一配置/home环境拉起原通道，不杀进程、不改用户停止意图。
def restart_adapter(supervisor) -> bool:
    supervisor._resolve_agent_and_paths()
    if read_maintenance_lock(supervisor._paths) is not None:
        return False
    state = read_adapter_state(supervisor._paths.root / "adapter_state.json")
    if not _adapter_should_run(state):
        return False
    report = get_running_pid_report(supervisor._paths.adapter_pid, cleanup_stale=False)
    if report.pid is not None or report.load_error is not None:
        return False
    now = time.monotonic()
    if now - supervisor._last_adapter_restart_at < 30.0:
        return False
    supervisor._last_adapter_restart_at = now
    cmd = [sys.executable, "-m", "agent_py_agent", "--config", supervisor.config_path,
           "adapter", "start", "--daemon", "--channel", _adapter_restart_channel(state)]
    try:
        _spawn_gateway_process(supervisor, cmd, *_gateway_process_flags())
    except OSError as error:
        supervisor._log_error(f"Adapter子进程启动失败：{type(error).__name__}")
        return False
    return True


# LLM: requested_channel优先，只有单个合法通道才采用列表；不把任意状态值运输成CLI选项。
# 函数用途: 从上次启动记录恢复feishu或all范围。
def _adapter_restart_channel(state: dict) -> str:
    requested = state.get("requested_channel")
    if requested in ("feishu", "all"):
        return requested
    channels = state.get("channels")
    if isinstance(channels, list) and len(channels) == 1 and channels[0] == "feishu":
        return channels[0]
    return "all"


# LLM: 收尾只移除自己持有的supervisor PID并写独立状态；Gateway stop结果不伪造成功或覆盖Gateway失败事实。
# 函数用途: 停止监护前请求原Gateway退出，保留其自身终态与排空信息。
def _finish_supervisor_run(supervisor, supervisor_pid_path: Path) -> None:
    supervisor._log_info("Supervisor shutting down...")
    stopped = supervisor._stop_gateway()
    remove_pid_file_if_owned(supervisor_pid_path)
    _write_supervisor_state(supervisor, build_process_identity(), "stopped" if stopped else "stop_unconfirmed")
    supervisor._log_info("Supervisor stopped")


_read_adapter_state_report = read_adapter_state_report


# LLM: 仅包含监护循环节奏和日志选项；配置/home/工作区只来自CLI已装配的同Agent，不能在此建立第二权威。
# 类用途: 保存监护选项，不解析配置或创建Agent。
@dataclass
class SupervisorConfig:

    heartbeat_timeout: float = 120.0
    check_interval: float = 10.0
    max_restart_attempts: int = 5
    restart_cooldown: float = 30.0
    log_path: Path | None = None


# LLM: CLI只装配一次实际Agent并交同配置路径；本对象消费该引用管理原Gateway，不反向导入CLI或构造另一N/home权威。
# 类用途: 维护原健康检查与有界重启状态，不替代Gateway生命周期身份。
class GatewaySupervisor:

    # LLM: 绑定同一CLI Agent/config；本实例保留重启及连续健康观察时钟，不创建持久第二权威或进程。
    # 函数用途: 初始化原监护参数、进程引用和健康窗口，避免重启预算永久耗尽或过早清零。
    def __init__(
        self,
        config_path: str,
        *,
        agent,
        options: SupervisorConfig | None = None,
    ):
        selected = getattr(getattr(agent, "config", None), "config_path", None)
        if not selected or Path(selected).expanduser().resolve() != Path(config_path).expanduser().resolve():
            raise ValueError("监护需要同一配置解析后的原Agent。")
        self.config_path = str(Path(selected).expanduser().resolve())
        _opts = options or SupervisorConfig()
        self.heartbeat_timeout = _opts.heartbeat_timeout
        self.check_interval = _opts.check_interval
        self.max_restart_attempts = _opts.max_restart_attempts
        self.restart_cooldown = _opts.restart_cooldown
        self.log_path = _opts.log_path

        self._supervisor_pid: int = os.getpid()
        self._gateway_pid: int | None = None
        self._gateway_child = self._gateway_child_origin = None
        self._startup = StartupWatch()
        self._starting = {}
        self._health_target = None
        self._restart_count: int = 0
        self._last_restart_at: float = 0.0
        self._last_unhealthy_at: float = 0.0
        self._healthy_since_at: float = 0.0
        self._last_adapter_restart_at: float = float("-inf")
        self._stop_requested: bool = False
        self._agent = agent
        self._paths = None
        self._last_health_load_errors: list[dict] = []

    # LLM: 实际Agent只由CLI组合根一次构造并显式传入；这里只投影同对象规范路径，不解析YAML/环境或构造替代Agent。
    # 函数用途: 延迟取得已绑定Agent的GatewayPaths，保留原进程健康与关闭读门。
    def _resolve_agent_and_paths(self):
        if self._paths is None:
            self._paths = gateway_paths(self._agent)
            if self.log_path is None:
                self.log_path = self._paths.root / "supervisor.log"

    # LLM: 统一日志格式并可选追加文件；日志不充当运行状态权威。
    # 函数用途: 输出一条带时间和级别的监护日志。
    def _log(self, level: str, msg: str) -> None:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] [{level}] {msg}"
        print(line, flush=True)
        try:
            same_sink = self.log_path is not None and os.fstat(sys.stdout.fileno()).st_ino == self.log_path.stat().st_ino and os.fstat(sys.stdout.fileno()).st_dev == self.log_path.stat().st_dev
        except (OSError, ValueError):
            same_sink = False
        if not same_sink:
            self._append_log_file(line)

    # LLM: 文件日志失败不改变监护生命周期，保留原尽力写策略。
    # 函数用途: 把监护日志追加到可选文件。
    def _append_log_file(self, line: str) -> None:
        if not self.log_path:
            return
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError as error:
            print(f"SUPERVISOR_LOG_WRITE_FAILED: {type(error).__name__}; errno={error.errno}; event_not_persisted；"
                  "请核验 supervisor.log 父目录权限及剩余空间；监护继续，勿把日志失败当作服务已停止。", file=sys.stderr, flush=True)

    # LLM: 仅转发INFO级别，不建立业务状态。
    # 函数用途: 记录普通监护信息。
    def _log_info(self, msg: str) -> None:
        self._log("INFO", msg)

    # LLM: 仅转发WARN级别，不据日志触发重试。
    # 函数用途: 记录监护告警。
    def _log_warn(self, msg: str) -> None:
        self._log("WARN", msg)

    # LLM: 仅转发ERROR级别，不吞掉调用方失败结果。
    # 函数用途: 记录监护错误。
    def _log_error(self, msg: str) -> None:
        self._log("ERROR", msg)

    # LLM: 只沿已绑定Agent的规范路径读取，不创建第二配置权威。
    # 函数用途: 读取当前Gateway心跳及错误。
    def _read_gateway_heartbeat_report(self) -> SupervisorPayloadReport:
        self._resolve_agent_and_paths()
        return read_gateway_heartbeat_report(self._paths.heartbeat)

    # LLM: 健康核原进程的出生与就绪；启动期仅静音预期unconfirmed，坏记录读错误保留原告警；不清PID。
    # 函数用途: 只读组合原身份和ready事实，拒绝新鲜但属于监护者或旧代的心跳。
    def _is_gateway_healthy(self, *, quiet_unconfirmed: bool = False) -> bool:
        self._resolve_agent_and_paths()
        self._last_health_load_errors = []
        self._starting = {}
        # 构造失败可能已经撤回 PID 和 state，仍须用原出生身份核实死亡。
        self._health_target = self._startup.movement[0] if self._startup.movement else None
        heartbeat_report = self._read_gateway_heartbeat_report()
        if heartbeat_report.load_error is not None:
            self._record_health_load_error(heartbeat_report.load_error)
        pid_report = get_running_pid_report(self._paths.pid, cleanup_stale=False)
        if pid_report.load_error is not None:
            self._record_health_load_error(pid_report.load_error)
            return False
        record_report = read_pid_record_report(self._paths.pid)
        if record_report.load_error is not None:
            self._record_health_load_error(record_report.load_error)
            return False
        record, pid = record_report.payload or {}, pid_report.pid
        residual = not pid and not record and self._health_target is not None
        identity = self._health_target if residual else {key: record.get(key) for key in ("host_id", "pid", "start_time")}
        if not residual and (not pid or record.get("kind") != "my-agent-gateway" or identity["pid"] != pid):
            return self._health_unconfirmed("gateway_role_or_pid_unconfirmed", quiet=quiet_unconfirmed)
        if process_identity_is_live(identity) is not True:
            return self._health_unconfirmed("gateway_birth_unconfirmed", quiet=quiet_unconfirmed)
        self._health_target = identity
        state_report = read_json_file_report(self._paths.state, context="gateway.supervisor.state.read")
        if state_report.load_error is not None:
            self._record_health_load_error(state_report.load_error)
        # 单份报告损坏时仍核对本代启动证据，避免提前触发普通的三次失败重启。
        state, heartbeat = state_report.payload or {}, heartbeat_report.payload or {}
        if residual and (has_retired_gateway_role(state) or state.get("status") != "starting"
                         or state.get("pid") != identity["pid"] or state.get("process_identity") != identity):
            return self._health_unconfirmed("gateway_state_identity_unconfirmed", quiet=quiet_unconfirmed)
        if residual or record.get("status") == "starting" or (heartbeat.get("status") == "starting" and self._heartbeat_is_fresh(heartbeat)):
            self._starting = starting_sample(record, state, heartbeat, identity)
        if self._starting or heartbeat_report.load_error is not None or state_report.load_error is not None:
            return False
        if has_retired_gateway_role(state) or state.get("pid") != pid or state.get("process_identity") != identity:
            return self._health_unconfirmed("gateway_state_identity_unconfirmed", quiet=quiet_unconfirmed)
        started = state.get("started_at")
        if (type(started) not in (int, float) or started <= 0 or started > time.time()
                or (type(started) is float and not math.isfinite(started))):
            return self._health_unconfirmed("gateway_start_unconfirmed", quiet=quiet_unconfirmed)
        if heartbeat.get("pid") != pid or heartbeat.get("started_at") != started:
            return self._health_unconfirmed("gateway_heartbeat_identity_unconfirmed", quiet=quiet_unconfirmed)
        if heartbeat.get("status") != "running" or not self._heartbeat_is_fresh(heartbeat):
            return self._health_unconfirmed("gateway_heartbeat_not_running", quiet=quiet_unconfirmed)
        if heartbeat.get("dispatcher_alive") is not True or heartbeat.get("dispatcher_state") != "running":
            return self._health_unconfirmed("gateway_dispatcher_unconfirmed", quiet=quiet_unconfirmed)
        observation = RunningPidReport(pid, process_identity=identity)
        if not (gateway_snapshot_readiness(record, state, heartbeat, pid_observation=observation).ready
                and gateway_snapshot_readiness(record, {}, heartbeat, pid_observation=observation).ready):
            return self._health_unconfirmed("gateway_not_ready", quiet=quiet_unconfirmed)
        if self._startup.movement:
            self._startup = StartupWatch()
        return True

    # LLM: 静音仍留本轮结构化原因但不刷日志；默认保运行期WARN，不写状态/清PID或授启动权。
    # 函数用途: 留下可行动的只读健康拒绝原因。
    def _health_unconfirmed(self, reason: str, *, quiet: bool = False) -> bool:
        error = {"context": "gateway.supervisor.health.read", "reason": reason,
                 "message": "Gateway身份或就绪资料未确认，请核原配置对应状态后正常重启。"}
        if quiet:
            self._last_health_load_errors.append(error)
        else:
            self._record_health_load_error(error)
        return False

    # LLM: 每轮诊断只写本实例列表及日志，不修改服务身份。
    # 函数用途: 留存本次健康读取错误。
    def _record_health_load_error(self, load_error: dict) -> None:
        record_health_load_error(
            self._last_health_load_errors,
            load_error,
            log_warn=self._log_warn,
        )

    # LLM: 只接受有限且非未来的原更新时间；fresh本身不是ready，仍须通过角色和本代绑定。
    # 函数用途: 按原timeout检查心跳年龄，不让NaN/未来时间伪装存活。
    def _heartbeat_is_fresh(self, heartbeat: dict | None) -> bool:
        updated_at = (heartbeat or {}).get("updated_at")
        now = time.time()
        if (type(updated_at) not in (int, float) or updated_at <= 0 or updated_at > now
                or (type(updated_at) is float and not math.isfinite(updated_at))):
            return False
        return now - updated_at <= self.heartbeat_timeout

    def gateway_is_still_starting(self) -> bool:
        """只使用本轮健康检查已核对过的身份，不二次读取另一代的心跳。"""
        if not self._starting:
            return False
        now = time.monotonic()
        return self._startup.observe(self._starting, now) > now

    # LLM: 复用原PID/state读取；活进程不被自动恢复重启，坏记录保留诊断。
    # 函数用途: 检查适配器进程是否仍在运行。
    def _check_adapter_health(self) -> bool:
        self._resolve_agent_and_paths()

        # Check adapter PID file
        pid_report = get_running_pid_report(self._paths.adapter_pid)
        if pid_report.load_error is not None:
            self._record_health_load_error(pid_report.load_error)
            return False
        pid = pid_report.pid
        if not pid:
            return False

        if not is_pid_alive(pid):
            return False

        state_path = self._paths.root / "adapter_state.json"
        state_report = _read_adapter_state_report(state_path)
        if state_report.load_error is not None:
            self._record_health_load_error(state_report.load_error)
            return False
        state = state_report.payload or {}
        if state.get("state") == "running":
            return True

        return True  # PID alive, assume healthy if no state file

    # LLM: 委托同一维护与原代际启动门，不额外创建进程。
    # 函数用途: 尝试启动并等待Gateway就绪。
    def _start_gateway(self) -> int | None:
        return start_gateway(self)

    # LLM: 只运输原stop参数及可选冻结身份，默认调用保持原语义，不授关闭证明。
    # 函数用途: 让恢复沿同一停止入口保持准确旧代。
    def _stop_gateway(self, timeout: float | None = None, *, expected_identity: dict | None = None,
                      missing_pid=False, stalled=()) -> bool:
        return stop_gateway(self, timeout=timeout, expected_identity=expected_identity, missing_pid=missing_pid, stalled=stalled)

    # LLM: 保留同一维护/冷却/代际关闭门，不旁路原停止流程。
    # 函数用途: 请求恢复故障Gateway。
    def _restart_gateway(self) -> bool:
        return restart_gateway(self)

    # LLM: 始终委托同一维护/意图/PID/冷却读门，不另造启动渠道。
    # 函数用途: 尝试恢复崩溃的适配器并返回是否发起启动。
    def _restart_adapter(self) -> bool:
        return restart_adapter(self)

    # LLM: 信号只设置退出意图，实际收尾由原主循环完成。
    # 函数用途: 收到终止信号后让监护循环有序退出。
    def _handle_signal(self, signum, frame) -> None:
        sig_name = signal.Signals(signum).name
        self._log_info(f"Received {sig_name}, initiating graceful shutdown...")
        self._stop_requested = True

    # LLM: 入口委托原循环，PID和Gateway角色记录仍分离。
    # 函数用途: 开始监护并返回退出码。
    def run(self) -> int:
        return run_supervisor_loop(self)


# LLM: CLI必须交同一实际Agent及其config_path；选项只管监护节奏，不接factory/callback，不改变原运行循环副作用。
# 函数用途: 使用已装配Agent运行原监护循环，不二次初始化业务home或解析工作区。
def run_supervisor(
    config_path: str,
    options: SupervisorConfig | None = None,
    *,
    agent,
    heartbeat_timeout: float = 120.0,
    check_interval: float = 10.0,
    max_restart_attempts: int = 5,
    restart_cooldown: float = 30.0,
    log_path: Path | None = None,
) -> int:
    if options is None:
        options = SupervisorConfig(
            heartbeat_timeout=heartbeat_timeout,
            check_interval=check_interval,
            max_restart_attempts=max_restart_attempts,
            restart_cooldown=restart_cooldown,
            log_path=log_path,
        )
    supervisor = GatewaySupervisor(config_path, agent=agent, options=options)
    return supervisor.run()


# LLM: 纯数字旧PID只供保守存活发现，不能升级为身份已验；不清理任何记录，坏/未知资料阻止重复启动。
# 函数用途: 给状态与启动命令读取独立监护身份，明确区分存活和同代可核验。
def read_supervisor_process_report(pid_path: Path) -> SupervisorPayloadReport:
    if not pid_path.exists():
        return SupervisorPayloadReport(None)
    record = read_pid_record_report(pid_path)
    if record.load_error is not None:
        pid = read_pid_file(pid_path)
        if pid and is_pid_alive(pid):
            return SupervisorPayloadReport({"pid": pid, "alive": True, "identity_verified": False},
                                           {"reason": "legacy_supervisor_identity_unconfirmed"})
        return SupervisorPayloadReport(None, record.load_error)
    value = record.payload or {}
    identity = {key: value.get(key) for key in ("host_id", "pid", "start_time")}
    if value.get("kind") != "my-agent-supervisor":
        return SupervisorPayloadReport(None, {"reason": "supervisor_role_unconfirmed"})
    live = process_identity_is_live(identity)
    if live is False:
        return SupervisorPayloadReport({"pid": identity["pid"], "alive": False, "identity_verified": True})
    return SupervisorPayloadReport({"pid": identity["pid"], "alive": live is True, "identity_verified": live is True},
                                   None if live is True else {"reason": "supervisor_identity_unconfirmed"})


# LLM: 路径仅由CLI同一实际Agent的gateway_paths传入；这里只读原supervisor身份，不能据监护者存活签Gateway ready。
# 函数用途: 检查所选规范路径的监护进程，不解析配置或初始化Agent。
def is_supervisor_running(paths: GatewayPaths) -> bool:
    report = read_supervisor_process_report(paths.supervisor_pid)
    return report.load_error is not None or bool((report.payload or {}).get("alive"))


# LLM: CLI传同Agent规范GatewayPaths；保原目标PID/TERM/等待语义，不在此重建配置、Agent或角色权限。
# 函数用途: 正常停止所选规范路径的监护进程并等待原超时。
def stop_supervisor(paths: GatewayPaths, timeout: float = 10.0) -> bool:
    pid = read_pid_file(paths.supervisor_pid)
    if not pid or not is_pid_alive(pid):
        return True

    terminate_pid(pid)
    return wait_for_pid_exit(pid, timeout)
