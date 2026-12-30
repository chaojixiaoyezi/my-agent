# LLM: PID发现只沿原记录来源观测；身份不可核验不清理、不冒充未运行，启动调用仍由原固定码阻断；同步readiness/启动与daemon回归。
# 模块用途: 管理原PID记录与停止请求；本模块不从展示或未知身份签发同代控制权。
from __future__ import annotations

"""Gateway PID files, stop requests and process identity."""

import errno
import json
import os
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from ..common.heartbeat import _start_fingerprint, start_time_relation
from ..common.json_io import (
    _flock_descriptor,
    _flock_until,
    _read_raw_file_bytes,
    check_io_deadline,
    write_private_text_file_atomic_unlocked,
)
from ..common.nofollow_fs import ensure_private_dir
from ..common.process_identity import linux_process_exited
from ..common.settled_files import settled_bytes
from ..runtime_errors import runtime_error_report
from . import daemon_metadata
from .daemon_metadata import (
    _build_pid_record,
    _darwin_kernel_birth_format,
    _flocked_sidecar,
    _process_start_observation,
    _read_json_file,
    _utc_now_iso,
    complete_process_identity,
    process_host_id,
    process_identity_is_live,
)
from .daemon_metadata import (
    _get_process_start_time as _get_process_start_time,
)
from .process_control import is_pid_alive as _is_pid_alive

# 启动占位、认领、接班与停止须用同一种出生值。一般任务的租约仍由 daemon_metadata 按原格式生成。
build_process_identity = partial(daemon_metadata.build_process_identity, gateway=True)

_PID_IDENTITY_UNVERIFIABLE = "GATEWAY_PID_IDENTITY_UNVERIFIABLE"

# Exit code to signal service manager should restart (长期助手: EX_TEMPFAIL = 75)
GATEWAY_SERVICE_RESTART_EXIT_CODE = 75


@dataclass(frozen=True)
class PidRecordReadReport:
    payload: dict | None
    load_error: dict | None = None


@dataclass(frozen=True)
class RunningPidReport:
    pid: int | None
    load_error: dict | None = None
    process_identity: dict | None = None


# 鈹€鈹€ PID file management 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€


def read_pid_file(pid_path: Path) -> int | None:
    if not pid_path.exists():
        return None
    try:
        content = pid_path.read_text(encoding="utf-8").strip()
    except (ValueError, OSError):
        return None
    return _pid_from_file_content(pid_path, content)


def _pid_from_file_content(pid_path: Path, content: str) -> int | None:
    if not content:
        return None
    if content.startswith("{"):
        return _pid_from_record(_read_json_file(pid_path))
    try:
        return int(content)
    except ValueError:
        return None


def _pid_from_record(record: dict | None) -> int | None:
    if not record or "pid" not in record:
        return None
    try:
        return int(record["pid"])
    except (TypeError, ValueError):
        return None


# 鈹€鈹€ PID record with start time (长期助手 pattern) 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€


def _write_sidecar(path: Path, deadline: float | None):
    # PID 与停机请求仍复用各自原写锁和顺序，只让两个等待共用同一单调截止点。
    if deadline is None:
        return _flocked_sidecar(path)
    return _flocked_sidecar(path, acquire=partial(_flock_until, deadline_s=deadline))


def _write_json_file(path: Path, payload: dict, *, can_replace=None, deadline=None) -> None:
    ensure_private_dir(path.parent)
    content = json.dumps(payload)
    with _write_sidecar(path, deadline):
        if can_replace is not None and not can_replace():
            return
        # 沿用原 PID 和停止记录的紧凑 JSON 字节与持久性，写入时已持有 sidecar 锁。
        options = {}
        if deadline is not None:
            check_io_deadline(deadline)
            options["replace_once"] = True
        write_private_text_file_atomic_unlocked(path, content, ensure_parent_private=False, durable=False, **options)


class GatewayStartUnverified(RuntimeError):
    error_code = _PID_IDENTITY_UNVERIFIABLE


def read_stop_registration(pid_path: Path, *, deadline: float) -> PidRecordReadReport:
    """只在空槽且启动写者可能正持锁时复读。已有代次不能换成锁后出现的另一代。"""
    first = read_pid_record_report(pid_path)
    if (first.payload is not None or first.load_error is not None
            or not pid_path.with_name(pid_path.name + ".wlock").exists()):
        return first
    with _write_sidecar(pid_path, deadline):
        return read_pid_record_report(pid_path)


def retire_stale_stop_registration(pid_path: Path, expected: PidRecordReadReport) -> None:
    """原代确认已退后顺手清理。锁忙就留给下一次启动，不等待、不重新选择目标。"""
    record = expected.payload
    if (not record or record.get("kind") != "my-agent-gateway" or not complete_process_identity(record)
            or check_running_pid_record(record) != RunningPidReport(None)):
        return
    try:
        with _flocked_sidecar(pid_path, acquire=partial(_flock_descriptor, blocking=False)):
            if pid_path.is_file() and not pid_path.is_symlink() and read_pid_record_report(pid_path) == expected:
                pid_path.unlink(missing_ok=True)
    except OSError:
        pass


@contextmanager
def gateway_start_slot(pid_path: Path):
    """只串行化末次查重和原 PID 的原子发表。取生命周期锁必须非阻塞，绝不在此等子进程就绪。"""
    ensure_private_dir(pid_path.parent)
    with _flocked_sidecar(pid_path):
        yield partial(_inspect_gateway_start, pid_path)


def _inspect_gateway_start(pid_path, lifecycle=None):
    """持生命周期锁的调用者已证明原服务退出：读不出的记录留存后按空槽启动，记录里的 PID 只有出生时间相符才算在运行。"""
    report = read_pid_record_report(pid_path)
    prior = report.payload
    if report.load_error or (os.path.lexists(pid_path) and (
        not prior or prior.get("kind") != "my-agent-gateway" or (_pid_from_record(prior) or 0) <= 0
        or type(prior.get("pid")) is not int or not pid_path.is_file() or pid_path.is_symlink()
    )):
        if lifecycle is None or not pid_path.is_file() or pid_path.is_symlink():
            raise GatewayStartUnverified("无法确认上次启动记录，已保留原记录，未重复启动。可稍后重试或取消。")
        lifecycle.set_aside(pid_path, ValueError("启动记录为空或不是本服务写的完整记录"))
        report, prior = PidRecordReadReport(None), None
    running = check_running_pid_record(prior)
    if lifecycle is not None and process_identity_is_live(prior) is not True:
        running = RunningPidReport(None)
    if running.load_error:
        raise GatewayStartUnverified("无法确认原服务是否仍在运行，已保留原记录，未重复启动。可稍后重试或取消。")

    def publish(record):
        if read_pid_record_report(pid_path) != report:
            raise GatewayStartUnverified("已有新的启动记录，未覆盖。可继续等待或取消本次启动。")
        write_private_text_file_atomic_unlocked(pid_path, json.dumps(record), ensure_parent_private=False,
                                                durable=False)

    return prior if running.pid is not None else None, publish


def starting_pid_record(identity, started_at):
    return {**_build_pid_record(process_identity=identity, started_at=started_at), "status": "starting"}


def gateway_seed_record(identity, command, spawned_at):
    return {**identity, "kind": "my-agent-gateway", "argv": command, "status": "starting",
            "spawned_at": spawned_at, "updated_at": _utc_now_iso()}


def finish_gateway_start(pid_path, expected, *, ready=False):
    """只有原启动者能升级/撤销自己仍未被替代的精确登记。"""
    if ready:
        def require_same():
            if read_pid_record_report(pid_path) != PidRecordReadReport(expected):
                raise GatewayStartUnverified("启动记录已变化，已保留新记录，本次未标为就绪。可稍后重试或取消。")
            return True

        _write_json_file(pid_path, {key: value for key, value in expected.items() if key != "status"},
                         can_replace=require_same)
    else:
        _cleanup_stale_pid_file(pid_path, True, expected=PidRecordReadReport(expected))


def write_pid_record(pid_path: Path, *, process_identity=None, started_at=None) -> None:
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    record = (_build_pid_record() if process_identity is None and started_at is None
              else _build_pid_record(process_identity=process_identity, started_at=started_at))
    _write_json_file(pid_path, record)


def seed_gateway_pid_record(pid_path: Path, identity: dict, command: list[str], spawned_at: float) -> None:
    """父进程只填空槽。子进程或其它代次已发表时，保留其规范记录。"""
    def slot_empty():
        return not os.path.lexists(pid_path)

    _write_json_file(pid_path, gateway_seed_record(identity, command, spawned_at), can_replace=slot_empty)


def read_pid_record(pid_path: Path) -> dict | None:
    return _read_json_file(pid_path)


def read_pid_record_report(pid_path: Path) -> PidRecordReadReport:
    try:
        raw = settled_bytes(pid_path, _read_raw_file_bytes).decode("utf-8").strip()
    except FileNotFoundError:  # absent: 没有登记过进程
        return PidRecordReadReport(None)
    except (OSError, UnicodeDecodeError) as exc:
        return PidRecordReadReport(None, _pid_record_load_error(pid_path, exc))
    if not raw:
        return PidRecordReadReport(None)
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        return PidRecordReadReport(None, _pid_record_load_error(pid_path, exc))
    if isinstance(payload, dict):
        return PidRecordReadReport(payload)
    return PidRecordReadReport(
        None,
        _pid_record_load_error(
            pid_path,
            ValueError(f"PID record root is {type(payload).__name__}, expected object"),
        ),
    )


def _pid_record_load_error(pid_path: Path, exc: BaseException) -> dict:
    report = runtime_error_report(exc, context="gateway.pid_record.read")
    report["path"] = str(pid_path)
    return report


# LLM: 启动/setup沿此兼容发现口；仅本模块新身份不可核验码阻止把未知当空槽，旧JSON读取错误行为不改；不清理或授权停止。
# 函数用途: 返回已发现的活服务PID；明确foreign-host或OS探测未知时拒绝重复启动，提示保留原记录排查。
def get_running_pid(pid_path: Path, *, cleanup_stale: bool = True) -> int | None:
    report = get_running_pid_report(pid_path, cleanup_stale=cleanup_stale)
    if report.load_error is not None and report.load_error.get("error_code") == _PID_IDENTITY_UNVERIFIABLE:
        raise RuntimeError("无法核验原 Gateway 进程身份，已保留原记录。为避免冲突，勿重复启动；可稍后重试或取消。")
    return report.pid


# LLM: reader复用producer原出生来源；POSIX仅ESRCH、确证退出或同来源同格式different可清理，foreign-host与OS未知保记录并报告固定码；legacy缺birth/Win兼容不授同代控制。
# 函数用途: 安全读取活Gateway发现事实；确认活但出生不可读仍保原PID投影，未知liveness阻止启动且不让TUI误ready。
def get_running_pid_report(pid_path: Path, *, cleanup_stale: bool = True) -> RunningPidReport:
    record_report = read_pid_record_report(pid_path)
    if record_report.load_error is not None:
        return RunningPidReport(None, record_report.load_error)
    report = check_running_pid_record(record_report.payload)
    if report.pid is None and report.load_error is None:
        _cleanup_stale_pid_file(pid_path, cleanup_stale, expected=record_report)
    return report


def check_running_pid_record(record: dict | None) -> RunningPidReport:
    """对调用方已读的 PID 记录执行原身份核验，绝不改动路径。"""
    if not record:
        return RunningPidReport(None)

    pid = _pid_from_record(record)
    if pid is None or pid <= 0:
        return RunningPidReport(None)

    unknown = "foreign_host" if record.get("host_id") not in (None, process_host_id()) else ""
    if not unknown and not _is_pid_alive(pid):
        if os.name == "nt":
            # Windows仍沿原OpenProcess/GetExitCodeProcess；不能用os.kill(pid,0)模拟只读探测。
            return RunningPidReport(None)
        try:
            os.kill(pid, 0)
        except OSError as error:
            if error.errno == errno.ESRCH:
                return RunningPidReport(None)
            unknown = "liveness_unverifiable"
        else:
            if linux_process_exited(pid):
                return RunningPidReport(None)
    if unknown:
        return RunningPidReport(None, {
            "context": "gateway.pid_identity.read", "error_code": _PID_IDENTITY_UNVERIFIABLE, "reason": unknown,
        })

    recorded_start = record.get("start_time")
    current_start = _process_start_observation(pid, recorded_start)
    try:
        relation = start_time_relation(recorded_start, current_start)
    except OverflowError:
        relation = "unverifiable"
    # different已保证两侧同kind且非空；只给text追加来源格式证明，数字沿原唯一正规化规则。
    if relation == "different" and all(_start_fingerprint(value)[0] == "text" for value in (recorded_start, current_start)):
        kernel_pair = _darwin_kernel_birth_format(recorded_start) and _darwin_kernel_birth_format(current_start)
        if not kernel_pair:
            try:
                for value in (recorded_start, current_start):
                    time.strptime(value, "%a %b %d %H:%M:%S %Y")
            except (ValueError, OverflowError):
                relation = "unverifiable"
    if relation == "different":
        return RunningPidReport(None)
    observed = complete_process_identity({"host_id": process_host_id(), "pid": pid, "start_time": current_start})
    return RunningPidReport(pid, process_identity=observed)


def _cleanup_stale_pid_file(pid_path: Path, cleanup_stale: bool, *, expected: PidRecordReadReport) -> None:
    if not cleanup_stale or not pid_path.exists():
        return
    try:
        with _flocked_sidecar(pid_path):
            if read_pid_record_report(pid_path) == expected:
                pid_path.unlink(missing_ok=True)
    except OSError:
        pass


def remove_pid_file_if_owned(pid_path: Path) -> None:
    try:
        record_report = read_pid_record_report(pid_path)
        if record_report.load_error is not None:
            return
        record = record_report.payload
        file_pid = _pid_from_record(record)
        if file_pid is not None and file_pid != os.getpid():
            return
        if record and record.get("host_id") not in (None, process_host_id()):
            return
        birth = complete_process_identity(record)
        if birth is not None and _process_start_observation(birth["pid"], birth["start_time"]) != birth["start_time"]:
            return
        # 旧持有者在观察后可能让出执行权，只有原快照仍在原 PID 写锁内才能删除。
        _cleanup_stale_pid_file(pid_path, True, expected=record_report)
    except Exception:
        pass


# LLM: Gateway stop markers must name the exact process generation. Resolve the durable PID
# record first, then fill any startup-era missing identity fields from the live process facts.
# 函数用途: 取得一次停止请求要锁定的 Gateway 进程身份，避免 PID 复用或快速重启串代。
def gateway_process_identity(pid_path: Path, pid: int | None = None) -> dict[str, object] | None:
    target_pid = int(pid or 0)
    record_report = read_pid_record_report(pid_path)
    record = record_report.payload or {}
    record_pid = _pid_from_record(record)
    if target_pid <= 0:
        target_pid = int(record_pid or 0)
    if target_pid <= 0:
        return None
    identity = build_process_identity(target_pid)
    if record_pid == target_pid:
        for key in ("host_id", "start_time"):
            if record.get(key) is not None:
                identity[key] = record[key]
    return identity


# LLM: A stop marker is authoritative only for its exact target process. Legacy unscoped markers
# are accepted solely when their timestamp belongs to this lifecycle; malformed old files cannot
# terminate a fresh Gateway. Keep this predicate shared by the wait loop, classifier, and cleanup.
# 函数用途: 判断停止文件是否确实发给当前这一次 Gateway，而不是上一次进程的遗留文件。
def stop_request_targets_process(
    payload: object,
    process_identity: object,
    *,
    process_started_at: float = 0.0,
) -> bool:
    if not isinstance(payload, dict) or not isinstance(process_identity, dict):
        return False
    target = payload.get("target_process")
    if isinstance(target, dict):
        try:
            target_pid = int(target.get("pid") or 0)
            process_pid = int(process_identity.get("pid") or 0)
        except (TypeError, ValueError):
            return False
        if target_pid <= 0 or process_pid <= 0 or target_pid != process_pid:
            return False
        target_host = str(target.get("host_id") or "")
        process_host = str(process_identity.get("host_id") or "")
        if target_host and process_host and target_host != process_host:
            return False
        target_start = target.get("start_time")
        process_start = process_identity.get("start_time")
        if target_start is not None and process_start is not None:
            return target_start == process_start
        return _stop_request_is_new_enough(payload, process_started_at)
    return _stop_request_is_new_enough(payload, process_started_at)


# LLM: Timestamp fallback exists only for legacy or platforms without process start time. A
# production lifecycle with a known start rejects missing/malformed/older timestamps; tests and
# legacy embedders that do not provide a lifecycle start retain presence-based compatibility.
# 函数用途: 在缺少完整进程指纹时，用请求时间判断停止文件是不是本轮新写的。
def _stop_request_is_new_enough(payload: dict[str, object], process_started_at: float) -> bool:
    if process_started_at <= 0:
        return True
    try:
        requested_at = float(payload.get("requested_at") or 0.0)
    except (TypeError, ValueError):
        return False
    return requested_at >= process_started_at


# LLM: 默认调用保持原目标停止合同；显式expected_identity只在原PID锁内同record/role/真实birth完全一致时写，换代/未知拒绝，不借TTL签停止权。
# 函数用途: 原子写发给准确Gateway代次的停止请求，可保守绑定调用方已冻结的旧身份。
def write_targeted_gateway_stop_request(
    pid_path: Path,
    stop_request_path: Path,
    *,
    reason: str,
    target_pid: int | None = None,
    source: str = "",
    expected_identity: dict[str, object] | None = None,
    deadline: float | None = None,
    timeout_seconds: float | None = None,
    still_stalled=None,
) -> dict[str, object] | None:
    with _write_sidecar(pid_path, deadline) if expected_identity is not None else nullcontext():
        identity = gateway_process_identity(pid_path, target_pid)
        if identity is None:
            return None
        if expected_identity is not None:
            report = read_pid_record_report(pid_path)
            record = report.payload or {}
            recorded = {key: record.get(key) for key in ("host_id", "pid", "start_time")}
            if (report.load_error is not None or record.get("kind") != "my-agent-gateway"
                    or identity != expected_identity or recorded != expected_identity
                    or process_identity_is_live(expected_identity) is not True
                    or (still_stalled and (record.get("status") != "starting" or not still_stalled()))):
                return None
        payload: dict[str, object] = {
            "requested_at": time.time(), "reason": reason, "target_process": identity,
        }
        if source:
            payload["source"] = source
        if deadline is not None:
            if timeout_seconds is not None:
                payload["timeout_seconds"] = min(timeout_seconds, max(0.0, deadline - time.monotonic()))
            _write_json_file(stop_request_path, payload, deadline=deadline)
        else:
            _write_json_file(stop_request_path, payload)
        return payload



# LLM: Cleanup must compare and unlink under the same sidecar lock used by atomic writers. An old
# Gateway is forbidden from deleting a stop request that was concurrently written for its successor.
# 函数用途: 仅当停止文件属于指定进程代次时删除，消除快速重启时的跨进程清理竞态。
def remove_gateway_stop_request_if_owned(
    stop_request_path: Path,
    process_identity: object,
    *,
    process_started_at: float = 0.0,
    expected: dict | None = None,
) -> bool:
    with _flocked_sidecar(stop_request_path):
        payload = _read_json_file(stop_request_path)
        if expected is not None and payload != expected:
            return False
        if not stop_request_targets_process(
            payload,
            process_identity,
            process_started_at=process_started_at,
        ):
            return False
        try:
            stop_request_path.unlink()
        except FileNotFoundError:
            return False
        return True
