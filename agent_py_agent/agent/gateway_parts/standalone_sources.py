"""启动前只读核对本机历史状态，保留未结责任与不可识别的原始文件。"""
from __future__ import annotations

import hashlib
import re

from ..common.nofollow_fs import (
    ManagedFileReadLimitExceeded,
    _supports_dir_fd,
    list_names_beneath,
    read_bytes_beneath,
)
from ..common.strict_json import load_strict_json
from .gateway_state_bounds import GATEWAY_STATE_MAX_BYTES
from .standalone_lifecycle import StandaloneLifecycleUnavailable


# LLM: 分类仅输出固定码，不输出原载荷或读错正文；合法MP和未知来源均不允许单进程恢复。
# 类用途: 让公开入口准确区分不支持逆迁移与原事实无法确认。
class StandaloneSourceUnproven(StandaloneLifecycleUnavailable):
    error_code = "GATEWAY_STANDALONE_SOURCE_UNPROVEN"


# LLM: 即便MP记录声称closed也只拒绝逆迁移，不把该JSON提升为Count0准入凭据。
# 类用途: 表示现有home有规范MP事实，应保留原始记录并由操作者核实。
class ReverseMigrationUnsupported(StandaloneSourceUnproven):
    error_code = "GATEWAY_REVERSE_MIGRATION_UNSUPPORTED"


def is_standalone_process_lease(lease) -> bool:
    """旧版单进程写者以空分区代次标记本机 Gateway 的进程心跳。"""
    return (isinstance(lease, dict) and lease.get("worker") == "C" and lease.get("generation") == ""
            and lease.get("mode") in ("bridge", "process"))


def require_standalone_request(payload: dict) -> None:
    """核实请求与租约属于单进程，保留旧分区或无法辨认的原始记录。"""
    metadata = payload.get("metadata")
    if "route" not in payload and not (isinstance(metadata, dict) and "gateway_admin_binding_version" in metadata):
        if "lease_process" not in payload or is_standalone_process_lease(payload["lease_process"]):
            return
        lease = payload["lease_process"]
        if isinstance(lease, dict) and isinstance(lease.get("generation"), str) and lease["generation"]:
            worker = lease.get("worker")
            if ((worker == "C" and lease.get("mode") in ("bridge", "process"))
                    or (type(worker) is int and worker >= 0 and lease.get("mode") == "bridge")):
                raise ReverseMigrationUnsupported("请求的进程租约属于旧版 Gateway 分区。请保留原记录并核实执行结果。")
        raise StandaloneSourceUnproven("无法核实请求的进程租约。请保留原记录并检查执行者与退出回执。")
    raise ReverseMigrationUnsupported(
        "请求仍绑定旧版 Gateway 分区。已保留原请求；请先核实原执行结果与取消回执，再决定是否重新提交。"
    )


# LLM: 仅在原生命周期锁内、Agent/凭据/恢复前调用；危险路径和旧角色仍拒绝，内容读不出的状态由持锁者留存后按无状态启动。
# 函数用途: 容许空根和单进程状态，拒绝旧角色和不可确认的来源。
def require_standalone_sources(paths, lifecycle) -> bytes | None:
    """返回通过原两次有界核验的旧状态，供本代首次写入时复核，不能从诊断文件取得所有权。"""
    lifecycle.require_held()
    original = check_standalone_sources(paths, lifecycle=lifecycle)
    lifecycle.require_held()
    return original


def check_standalone_sources(paths, *, lifecycle=None) -> bytes | None:
    """换代前读取当前来源；持生命周期锁的启动入口还需复核来源稳定。"""
    try:
        if lifecycle is None:
            _source_snapshot(paths.root)
            return None
        _set_aside_damaged_state(paths, lifecycle)
        before = _source_snapshot(paths.root)
        if _source_snapshot(paths.root) != before:
            raise StandaloneSourceUnproven("原启动来源在读取期间变化。")
        return before[0]
    except StandaloneSourceUnproven:
        raise
    except ManagedFileReadLimitExceeded as exc:
        # GW-18：超读取上限单独说明实际字节数，不混入泛化的“不可确认”。
        raise StandaloneSourceUnproven(
            f"原启动来源超过读取上限（retirement_source_oversized：{exc.observed_bytes} 字节，"
            f"上限 {exc.max_bytes} 字节）。") from exc
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise StandaloneSourceUnproven("原启动来源不可确认；请检查 Gateway 状态、历史记录及目录读权限。") from exc


# LLM: 复用原nofollow列名；portable分支缺目录可抛FileNotFound，仅该准确缺失可作空，危险路径仍上抛。
# 函数用途: 只取足以识别非空来源的名字，不遍历历史，也不创建目录。
def _names(root, parts, *, limit=1):
    try:
        return list_names_beneath(root, parts, limit=limit)
    except FileNotFoundError:
        return []


def has_retired_gateway_role(state):
    """只识别原磁盘的角色字段，避免把旧角色当作可接手的服务。"""
    count = state.get("worker_count", 0)
    return "c_run_id" in state or type(count) is not int or count != 0


def _state(raw):
    if raw is None:
        return
    value = load_strict_json(raw)
    if type(value) is not dict:
        raise ValueError("state_not_object")
    if has_retired_gateway_role(value):
        if (isinstance(value.get("c_run_id"), str) and value["c_run_id"]
                and type(value.get("worker_count")) is int and value["worker_count"] > 0):
            raise ReverseMigrationUnsupported("已有旧版多进程 Gateway 状态；请核实旧服务已经退出并保留原始目录。")
        raise StandaloneSourceUnproven("原状态带有不完整的旧版多进程角色；请核实旧服务已经退出并保留原始目录。")
    if (type(value.get("pid")) is not int or value["pid"] <= 0
            or value.get("status") not in {"starting", "running", "stopped", "failed", "interrupted", "http_server_error", "killed"}):
        raise ValueError("standalone_state_unconfirmed")


def _read_state(root):
    return read_bytes_beneath(
        root, ("gateway_state.json",), max_bytes=GATEWAY_STATE_MAX_BYTES,
        snapshot_retries=2 if _supports_dir_fd() else 0,
    )


def _set_aside_damaged_state(paths, lifecycle):
    """断电或写坏的状态只是已退出进程的自述，不能让服务从此起不来；旧角色和危险路径仍由原核验拒绝。"""
    try:
        _state(_read_state(paths.root))
    except (ValueError, TypeError) as error:
        lifecycle.set_aside(paths.state, error)


def _old_record(root, parts, max_bytes):
    row = load_strict_json(read_bytes_beneath(root, parts, max_bytes=max_bytes))
    if type(row) is not dict:
        raise ValueError("retired_record_not_object")
    return row


def _check_old_worker_records(root):
    """旧记录只能使启动遭拒，绝不作为恢复、删除或占有进程的依据。"""
    empty_facilities = {"executors", "takeover_evidence", "generations"}
    names = _names(root, ("workers",), limit=len(empty_facilities) + 1)
    for name in names:
        parts = ("workers", name)
        if name in empty_facilities:
            children = _names(root, parts)
            if not children:
                continue
            if name == "generations":
                child = children[0]
                row = _old_record(root, (*parts, child), 4 * 1024 * 1024)
                key = row.get("c_run_id")
                if (row.get("schema_version") in {"multiprocess_c_generation.v1", "multiprocess_c_generation.v2"}
                        and isinstance(key, str) and child == hashlib.sha256(key.encode()).hexdigest() + ".json"):
                    raise ReverseMigrationUnsupported("已有旧版 Gateway 代次记录；请核实旧服务已经退出并保留原始目录。")
            raise StandaloneSourceUnproven("旧版 Gateway 仍有待核实的执行记录。")
        worker = re.fullmatch(r"w(0|[1-9][0-9]*)\.json", name)
        if name == "registry.json" or worker:
            row = _old_record(root, parts, 1024 * 1024)
            if ((name == "registry.json" and row.get("schema_version") == "multiprocess_worker_registry.v1")
                    or (worker and row.get("schema_version") == "multiprocess_worker_heartbeat.v1"
                        and row.get("worker") == int(worker[1]))):
                raise ReverseMigrationUnsupported("存在旧版 Gateway 角色登记；请核实旧服务已经退出并保留原始目录。")
        raise StandaloneSourceUnproven("旧版 workers 目录含无法确认的设施；请保留原始目录核查。")
    return names


def _source_snapshot(root):
    raw = _read_state(root)
    _state(raw)
    journal = read_bytes_beneath(root, ("single_process_migration.json",), max_bytes=GATEWAY_STATE_MAX_BYTES)
    if journal is not None:
        record = load_strict_json(journal)
        if (type(record) is not dict or record.get("schema") != "gateway_single_process_migration.v1"
                or record.get("state") != "complete"):
            raise StandaloneSourceUnproven("旧迁移未完成或日志损坏；请保留现场并核实旧服务及请求。")
    workers = _check_old_worker_records(root)
    if _names(root, ("responsibility_index",)):
        raise StandaloneSourceUnproven("旧版 Gateway 责任索引仍有记录；请保留现场并核实未结任务。")
    for name in _names(root, ("admission", "reservations")):
        row = _old_record(root, ("admission", "reservations", name), 16384)
        if (row.get("schema_version") in {"multiprocess_admission_reservation.v1", "multiprocess_admission_reservation.v2"}
                and isinstance(row.get("request_id"), str) and row["request_id"] + ".json" == name):
            raise ReverseMigrationUnsupported("旧版 Gateway 仍有准入记录；请保留现场并核实未结请求。")
        raise StandaloneSourceUnproven("旧版 Gateway 准入目录含无法确认的记录。")
    return raw, journal, workers
