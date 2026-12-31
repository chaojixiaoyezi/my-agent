"""明确的全户回导、无副作用预览和隔离演练。"""
from __future__ import annotations

import json
import math
import os
import stat
from collections import Counter
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

from ..agent.user_space.owner_resolver import _owner_id, owner_identity_from_owner_id

if TYPE_CHECKING:
    from ..agent.gateway_parts.paths import GatewayPaths
    from ..agent.user_space.storage_export import ExportFence

_STEPS = ("fast_stop", "discover", "export", "restore", "handoff")

_MESSAGES = {
    "nothing_to_export": "没有待导回的用户。",
    "handed_off": "此前已交接，无需重复导回。以下仅为当时的交接记录。",
    "disabled": "迁移域未启用，未开始导回。",
    "install_unverified": "未核实安装身份或运行版本。请先核对原运行账号和安装目录，使用已安装新版的固定入口；不要直接运行旧包。",
    "service_record_unusable": "本次未停止任何服务，未开始导回。当前版本仍按原状态提供服务。",
    "fast_stop_failed": "快速停服未获确认，未开始导回。",
    "discover_failed": "未确认只有导回程序在运行，未开始导回。",
    "export_failed": "用户数据未能全部导回。",
    "restore_failed": "尚未恢复所有用户的原存储版本。",
    "handoff_failed": "交接结果尚未确认。",
}

# 只公开已定义的原因和固定记录名，不打印异常原文、主机路径或凭据。
_CAUSES = {
    "ARTIFACT_LOCATOR_PENDING_INVALID": "产物定位待办损坏，已保留非空原件。请核对该户 data/artifacts/locator_pending 与原登记后再导回。",
    "capacity_insufficient": ("数据盘的空间或可建文件数不足：{numbers}；本次{actions}。"
                              "管理员可暂缓回退，等容量充足后再决定是否继续。"),
    "EXPORT_DOMAIN_UNREGISTERED": "当前版本还不支持把这类数据写回旧版，系统不会跳过它；管理员可暂缓回退。",
    "EXPORT_DOMAIN_CAPACITY_CHANGED": "两次核对的文件清单不同，系统没有按旧清单继续；可保留当前版本，待清单稳定后再决定是否回退。",
    "EXPORT_READBACK_SOURCE_MISSING": "缺少可核实的 {release} 版读取程序，无法证明旧版能读这些文件；请保留当前版本。",
    "EXPORT_DOMAIN_READBACK": "旧版本没能读回预期的数据，系统不会放行回退；请保留当前版本。",
    "EXPORT_DOMAIN_CONFLICT": "已有文件与本批内容不同，系统不覆盖原件；请保留当前版本，待两份内容核实后再决定是否回退。",
    "EXPORT_DOMAIN_RUN_SOURCE_INCOMPLETE": "已恢复的运行缺少必需散件，没有从旧包补写；请保留当前版本，核对并补齐该运行的当前文件后再回退。",
    "EXPORT_DOMAIN_RUN_SOURCE_UNREADABLE": "已恢复运行的散件无法核实，原件未改写；请保留当前版本，核对该文件的可读性和内容后再回退。",
    "EXPORT_DOMAIN_WATERMARK_CHANGED": "数据或导回记录与本批开始时不同，系统不会沿用旧的检查结果；请保留当前版本。",
    "EXPORT_DOMAIN_INCOMPLETE": "还有文件或核对记录未完成，系统没有交接；可保留当前版本，或选择继续核对同一批资料。",
    "EXPORT_DOMAIN_SOURCE_PENDING": "还有未确认的写入，系统不会替原业务确认或撤回；请保留当前版本，等写入有明确结果后再回退。",
    "EXPORT_DOMAIN_SOURCE_UNKNOWN": "系统无法确认哪些记录已正式保存，不会把有疑问的数据当作空数据；请保留当前版本。",
    "EXPORT_DOMAIN_GENERATION": "数据的存储版本与本批不一致，系统不会交接给旧版；请保留当前版本。",
    "EXPORT_DOMAIN_PLAN_INVALID": "旧版所需的文件清单不完整或不符合要求，系统不能据此交接；请保留当前版本。",
    "EXPORT_DOMAIN_TARGET_UNSUPPORTED": "系统还不支持这种旧版文件的保存方式，不会强行写入；请保留当前版本。",
    "EXPORT_DOMAIN_OVERLAP": "两个导回项目指向同一个旧文件位置，系统不会替你选一个覆盖；请保留当前版本。",
    "EXPORT_DOMAIN_OUTPUT_UNVERIFIED": "写回的文件内容或时间没能核实，系统不会交给旧版；请保留当前版本。",
    "EXPORT_DOMAIN_REGISTRY": "这类数据的处理程序与登记不一致，系统没有放行回退；请保留当前版本。",
    "service_config_unusable": "服务配置不可用，请管理员核对 gateway_workspace 和服务所属用户。",
    "gateway_record_unusable": "无法核实网关状态，请管理员检查 gateway.pid。",
    "adapter_record_unusable": "无法核实适配器或其飞书通道，请管理员检查 adapter.pid 和 adapter_state.json。",
    "adapter_start_incomplete": "适配器仍在启动，尚无可核实的通道。请稍后重试，若仍失败请检查 adapter_state.json。",
    "supervisor_unit_record_unusable": "无法核实监护服务登记，请管理员检查 supervisor_service.json。",
    "supervisor_record_unusable": "无法核实监护进程，请管理员检查 supervisor.pid。",
    "maintenance_lock_active": "安装或更新正在进行，请等待维护结束后重试。",
    "maintenance_lock_unreadable": "无法确认安装或更新已结束，请管理员检查 maintenance_lock.json。",
    "storage_wal_incomplete": "数据库日志与索引缺少一项。",
    "capacity_source_busy": "数据清单仍被占用，系统无法完整核算，本次不放行回退。",
    "LOCAL_STORE_EXPORT_INVENTORY_CHANGED": "短正文清单与现件不符，无法确认最新正文完整。",
    "LOCAL_STORE_EXPORT_INVENTORY_REQUIRED": "缺少本批短正文清单。",
    "LOCAL_STORE_EXPORT_BODY_CHANGED": "短正文与导回记录不符。",
    "LOCAL_STORE_EXPORT_NOT_PRIVATE": "短正文的归属或权限不符合要求。",
    "LOCAL_STORE_EXPORT_MISSING": "缺少应有的短正文。",
    "LOCAL_STORE_EXPORT_TEMP_CHANGED": "短正文暂存文件有变化。",
    "LOCAL_STORE_EXPORT_INTENT_CHANGED": "短正文导回进度与本批不符。",
    "LOCAL_STORE_EXPORT_PRESENT_CHANGED": "已有短正文在导回期间有变化。",
    "LOCAL_STORE_EXPORT_WORKSPACE": "短正文所属的工作区有变化。",
    "LOCAL_STORE_EXPORT_DATABASE": "无法确认短正文数据库的身份。",
    "InterruptedError": "操作中断。",
    "PermissionError": "文件归属或访问权限未获确认。",
    "ProjectionReadUnavailableError": "无法取得一致的数据库快照。",
}
for _codes, _cause in (
    ("INVENTORY_UNCONFIRMED INCOMPLETE_DOMAINS DUPLICATE_OWNER NOT_SEALED LOCAL_STORE_WORKSPACES",
     "用户或工作区清单尚未核实。"),
    ("FENCE_STALE FENCE_UNCERTAIN FENCE_NOT_ALONE FENCE_REQUIRED ACTIVE_LEASE",
     "尚未确认所有写入都已停止。"),
    ("WITNESS_CHANGED HEADER_CHANGED STALE_WATERLINE BINDING_CHANGED BINDING_REQUIRED PHASE RESTORE_FAILED",
     "用户状态或存储版本与本批不符。"),
    ("OUTPUT_CHANGED OUTPUT_MODE OUTPUT_SET DIGEST_MISMATCH CANDIDATE_CHANGED MANIFEST_CHANGED TEMP_UNVERIFIED",
     "导回文件或内容摘要与本批不符。"),
    ("TARGET_MISSING TARGET_REAPPEARED TARGET_SET TARGET_UNAPPROVED OVERLAPPING_TARGETS PARENT_CHANGED "
     "SIDECAR_CHANGED SIDECAR_REQUIRED", "导回位置或已有文件与记录不符。"),
    ("SQLITE_CHECK SQLITE_FORMAT SQLITE_NOT_DRAINED SQLITE_SOURCE_REQUIRED", "旧数据库尚未通过完整性检查。"),
    ("RETIRE_IN_PROGRESS SOURCE_CHANGED SOURCE_UNCERTAIN SOURCE_VERIFY LOCAL_STORE_SOURCE_CONFLICT "
     "BYTE_LIMIT LIVE_HOOK_REQUIRED", "未能核实全部来源和当前内容。"),
):
    _CAUSES.update({"OWNER_STATE_EXPORT_" + name: _cause for name in _codes.split()})


class _ServiceRefusal(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _capacity_read_code(error):
    from ..agent.io.readonly_sqlite import wal_coverage_unavailable
    from ..agent.user_space.storage_handoff import _transient_capacity_read

    if wal_coverage_unavailable(error):
        return "storage_wal_incomplete"
    return "capacity_source_busy" if _transient_capacity_read(error) else None


def _failure_code(error):
    from ..agent.io.readonly_sqlite import wal_coverage_unavailable
    from ..agent.user_space.owner_state import OwnerStateError
    from ..agent.user_space.storage_control import REASONS
    from ..agent.user_space.storage_export import TempAttemptsExhausted

    if isinstance(error, (_ServiceRefusal, TempAttemptsExhausted)):
        return error.code
    if isinstance(error, OwnerStateError):
        if error.code in _CAUSES or error.code in REASONS:
            return error.code
    if isinstance(error, ValueError) and error.args and isinstance(error.args[0], str):
        code = error.args[0].partition(":")[0]
        if code.startswith("LOCAL_STORE_EXPORT_") and code in _CAUSES:
            return code
    if wal_coverage_unavailable(error):
        return "storage_wal_incomplete"
    return type(error).__name__


def _cause(code, release=None):
    message = _CAUSES.get(code, "")
    return message.format(release=release or "目标") if code == "EXPORT_READBACK_SOURCE_MISSING" else message


def _emit(args, step, reason="ok", *, short_bodies=None, receipt=None, code=None, gateway="unchanged",
          pending=None, note="", retire=None, next_step="", capacity="", decision="", kept_temps=0, domain=None,
          release=None, relative=None, locator_cleanup=None, task_cards=0):
    text = _MESSAGES.get(reason, "已完成。")
    if domain is not None and reason == "discover_failed":
        # 域预检也在停服前；没有得到进程检查失败的证据。
        text = "导回前的数据核对未通过。"
    payload = {"step": step, "reason": reason, "message": text}
    if code is not None:
        status = {"running": "网关正在运行。", "stopped": "网关已停服。", "unconfirmed": "网关状态未确认。",
                  "unchanged": "本次未操作网关，原状态未核实。"}[gateway]
        batch = {True: "有已冻结的导回批次。", False: "没有已冻结的导回批次。",
                 None: "未能确认是否有已冻结的导回批次。"}[pending]
        closing = decision or ("" if domain is not None else "管理员可选择暂缓回退、保留当前版本，或在条件满足后继续本次导回。")
        if reason == "service_record_unusable":
            status = closing = ""
        elif reason == "discover_failed" and gateway == "unchanged":
            status, closing = "本次未停止任何服务，当前版本保持原状态。", ""
        if retire is not None:
            payload.update(retire_reason=retire.reason, owner=retire.owner)
            if retire.kept_aside is not None:
                payload["kept_aside"] = retire.kept_aside
                if gateway == "stopped" and pending is True:
                    status = "当前版本的网关保持停服。"
                    batch = "已冻结的导回批次仍保留。"
            closing = retire.decision
        if code == "capacity_insufficient":
            text = f"{capacity}（{code}）{status if gateway != 'unchanged' else ''}{batch}{note}"
        else:
            text += f"{_cause(code, release)}（{code}）{status}{batch}{note}{closing}"
            if getattr(args, "package", None):
                text += "本次未安装更新。"
        if domain is not None:
            payload["domain"] = domain
            text = f"{code} {domain}：{text}"
        if relative is not None:
            payload["source_issue"] = {"relative": relative, "code": code, "count": 1}
            text += f"受影响文件（户内相对路径）：{json.dumps(relative, ensure_ascii=False)}。"
        if code == "EXPORT_READBACK_SOURCE_MISSING" and release is not None:
            payload["release"] = release
        payload.update(message=text, code=code, gateway=gateway, pending=pending)
    if locator_cleanup:
        cleared, folders = locator_cleanup["empty_pointers"], locator_cleanup["empty_folders"]
        payload["locator_cleanup"] = {"empty_pointers": cleared, "empty_folders": folders}
        note = f"本次清理了 {cleared} 个空产物定位提示和 {folders} 个空目录。"
        if receipt is not None:
            note += "以下为上次交接记录。"
        text += note
        payload["message"] += note
    if task_cards:
        payload["task_cards"] = task_cards
        text += f"本次补齐 {task_cards} 张任务卡。"
        payload["message"] = text
    if receipt is not None:
        payload.update(receipt)
        text += f" 户数={receipt['owners']} 交接时间={receipt['at']} 批次摘要={receipt['batch']}"
    if short_bodies:
        payload["short_bodies"] = short_bodies
        text += " 短件：" + json.dumps(short_bodies, ensure_ascii=False)
    if next_step and not getattr(args, "package", None):
        text += (" " if receipt is not None else "") + next_step
        payload["message"] += next_step
    if kept_temps:
        line = f"上次导回时磁盘写满，留下 {kept_temps} 个未登记的暂存件（已保留，未删除）；本次已用新暂存件完成"
        text += "\n" + line
        payload["message"] += "\n" + line
    print(json.dumps(payload, ensure_ascii=False) if getattr(args, "json", False)
          else f"{step} {reason}：{text}", flush=True)


def _service(args, prefix, action: tuple[str, ...], timeout=30):
    import subprocess
    import sys

    from ..agent.common import process_spawn

    command = [sys.executable, "-m", "agent_py_agent"]
    if prefix is not None:
        command = [str(prefix / "bin/my-agent")]
    elif config := getattr(args, "config", None):
        command += ["--config", str(config)]
    result = process_spawn.spawn_run([*command, *action], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, timeout=timeout)
    return result.returncode == 0


def _stop(args, prefix):
    return _service(args, prefix, ("gateway", "stop", "--timeout", "10"))


def _service_paths(scope):
    """复用安装器的 owner 和服务路径解析；根由本次已核的配置选定，不用操作者的默认目录。"""
    from ..agent.gateway_parts.paths import gateway_paths_from_root
    from ..agent.user_space.home_layout import home_paths
    from ..agent.user_space.owner_resolver import (
        home_paths_with_owner,
        owner_identity_from_config,
        resolve_owner_home,
    )
    from ..agent.user_space.runtime_paths import runtime_paths_for_agent

    if scope.service is None or any(os.environ.get(k, "").strip() for k in (
            "MY_AGENT_RUNTIME_CONFIG", "MY_AGENT_RUNTIME_CONFIG_LAYERS")):
        raise ValueError
    config = SimpleNamespace(**dict(scope.service))
    base = home_paths(scope.roots[-1])
    owner = resolve_owner_home(base.root, owner_identity_from_config(config))
    scoped = home_paths_with_owner(base, owner)
    paths = runtime_paths_for_agent(config, owner.home_dir, scoped)
    root = paths["gateway_workspace"]
    if not root.is_absolute() or ".." in root.parts:
        raise ValueError
    return gateway_paths_from_root(root)


def _service_anchor(paths):
    try:
        info = paths.root.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise ValueError
    return info.st_dev, info.st_ino


def _live(path):
    from ..agent.gateway_parts.daemon_control import get_running_pid_report

    report = get_running_pid_report(path, cleanup_stale=False)
    if report.load_error is not None:
        raise RuntimeError
    return report.pid is not None


def _service_record(path):
    from ..agent.common.nofollow_fs import read_bytes_snapshot_beneath

    snap = read_bytes_snapshot_beneath(path.parent, (path.name,), max_bytes=4 << 20, require_dir_fd=True)
    if snap is None:
        return None
    _config_stamp(snap.stat)
    record = json.loads(snap.content)
    if not isinstance(record, dict):
        raise ValueError
    return record


def _check_maintenance(paths):
    """只读已有维护记录；无法验证到期时间时不得假定安装已结束。"""
    import time

    try:
        lock = _service_record(paths.maintenance_lock)
        if lock is None:
            return
        expires = lock.get("expires_at")
        if type(expires) not in (int, float) or not math.isfinite(expires):
            raise ValueError
    except Exception as exc:
        raise _ServiceRefusal("maintenance_lock_unreadable") from exc
    if expires > time.time():
        raise _ServiceRefusal("maintenance_lock_active")


@dataclass(frozen=True)
class _ServiceIdentity:
    pid: int
    host_id: str
    start_time: str | int
    relative_ns: int


def _registered_process(path, kind):
    from ..agent.common.runtime_process_discovery import HostInventory
    from ..agent.gateway_parts.daemon_control import check_running_pid_record
    from ..agent.gateway_parts.daemon_metadata import complete_process_identity

    record = _service_record(path)
    if record is None:
        return None
    # 与 get_running_pid_report 同一核验，直接用本次可信读取，既不重开也不清理 PID 文件。
    saved = complete_process_identity(record)
    if not saved or record.get("kind") != kind:
        raise ValueError
    report = check_running_pid_record(record)
    if report.load_error is not None:
        raise ValueError
    if report.pid is None:
        return None
    if report.pid != saved["pid"] or complete_process_identity(report.process_identity) != saved:
        raise ValueError
    # 同一时钟、同一导出者作原点，抵消 Linux 每次盘点的纪元差，不自行换算或加容差。
    clock = HostInventory()
    relative = clock.start_ns(report.pid) - clock.start_ns(os.getpid())
    return _ServiceIdentity(report.pid, saved["host_id"], saved["start_time"], relative)


def _member_exited(path, kind, member):
    """非零停服回执后只认原代已退；登记消失不等于退出，换代或读不清仍拒绝。"""
    from ..agent.gateway_parts.daemon_control import check_running_pid_record
    from ..agent.gateway_parts.daemon_metadata import complete_process_identity

    if member is None:
        return False
    saved = {"pid": member.pid, "host_id": member.host_id, "start_time": member.start_time}
    try:
        record = _service_record(path)
        if record is None:
            record = {**saved, "kind": kind}
        if record.get("kind") != kind or complete_process_identity(record) != saved:
            return False
        report = check_running_pid_record(record)
        return report.load_error is None and report.pid is None
    except Exception:
        return False


def _channel(paths, adapter):
    # 同安装器 restore_channel：旧记录只接受明确注册的飞书，不把不明通道扩大成 all。
    state = _service_record(paths.root / "adapter_state.json") or {}
    # adapter.pid 共用网关 PID 格式，必须再由适配器自己的状态核实角色和同代通道。
    if (state.get("kind") != "my-agent-adapter" or type(state.get("pid")) is not int
            or state["pid"] != adapter.pid or type(state.get("start_time")) is not type(adapter.start_time)
            or state["start_time"] != adapter.start_time):
        raise ValueError
    requested = state.get("requested_channel")
    if state.get("state") == "starting" and "channels" not in state:
        if requested in ("feishu", "all"):
            return requested
        if requested is None:
            raise _ServiceRefusal("adapter_start_incomplete")
        raise ValueError
    rows = state.get("channels")
    if (not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
            or rows[0].get("name") != "feishu"):
        raise ValueError
    if requested not in (None, "feishu", "all"):
        raise ValueError
    return requested or "feishu"


def _registered_unit(paths):
    from .supervisor import _supervisor_unit_path

    record = _service_record(paths.supervisor_service)
    if record is None:
        return None
    unit = record.get("unit_name")
    if not isinstance(unit, str):
        raise ValueError
    return _supervisor_unit_path(unit).name


def _unit_active(unit):
    from .supervisor import _user_systemctl_output

    # 正在退出的 unit 尚未停稳，仍须在网关前明确停止它。无命令或无总线按安装器视为不活动。
    state = _user_systemctl_output(["is-active", unit], active_on_success=True)
    return state in ("active", "activating", "reloading", "deactivating")


def _unit_action(unit, action):
    from .supervisor import _run_user_systemctl

    attempted, errors = _run_user_systemctl([[action, unit]])
    return attempted and not errors


@dataclass(frozen=True)
class _Services:
    paths: GatewayPaths
    anchor: tuple[int, int] | None
    gateway: _ServiceIdentity | None
    channel: str | None = None
    supervisor: _ServiceIdentity | None = None
    unit: str | None = None
    active: bool = False
    adapter: _ServiceIdentity | None = None

    @property
    def members(self):
        return tuple(item for item in (self.gateway, self.adapter, self.supervisor) if item is not None)

    def stop(self, args, prefix, confirm):
        if self.active:
            if not _unit_action(self.unit, "stop"):
                raise RuntimeError
            confirm()
        if self.supervisor:
            if (not _service(args, prefix, ("gateway", "supervisor-stop"))
                    and not _member_exited(self.paths.supervisor_pid, "my-agent-supervisor", self.supervisor)):
                raise RuntimeError
            confirm()
        if self.channel:
            if (not _service(args, prefix, ("adapter", "stop"))
                    and not _member_exited(self.paths.adapter_pid, "my-agent-gateway", self.adapter)):
                raise RuntimeError
            confirm()
        if _stop(args, prefix) is not True:
            raise RuntimeError

    def restore_plan(self):
        operations = []
        if self.gateway:
            operations.append(("网关", self.paths.pid, ("gateway", "start", "--ready-timeout", "60")))
        if self.channel:
            action = ("adapter", "start", "--daemon", "--channel", self.channel)
            operations.append(("适配器", self.paths.adapter_pid, action))
        if self.active:
            operations.append(("监护服务", None, ()))
        elif self.supervisor:
            operations.append(("监护", self.paths.supervisor_pid, ("gateway", "supervisor-start")))
        return operations

    def restore(self, args, prefix, gateway, verify, before_start):
        """仅补回原来活着、现在缺席的组件；部分停服/单次启动失败都不应妨碍其余项。"""
        operations = self.restore_plan()
        started, failed = [], []
        refusal = ""
        for index, (name, pid, action) in enumerate(operations):
            try:
                verify()
                running = _unit_active(self.unit) if pid is None else _live(pid)
                if pid == self.paths.pid:
                    gateway = "running" if running else "stopped"
                if running:
                    continue
                # PID 和 unit 探测可能很慢，最后再确认启动许可；一次不确定就终止本轮。
                before_start()
                _check_maintenance(self.paths)
            except Exception as exc:
                if isinstance(exc, _ServiceRefusal):
                    refusal = _CAUSES[exc.code] + "本次未启动剩余服务。"
                failed.extend(item[0] for item in operations[index:])
                break
            try:
                ok = _unit_action(self.unit, "start") if pid is None else _service(args, prefix, action, timeout=90)
                if pid == self.paths.pid:
                    gateway = "running" if _live(pid) else "stopped"
                    ok = ok and gateway == "running"
                (started if ok else failed).append(name)
            except Exception:
                if pid == self.paths.pid:
                    gateway = "unconfirmed"
                failed.append(name)
        if failed:
            note = "未导回。"
            if started:
                note += "已启动：" + "、".join(started) + "。"
            note += refusal + "未恢复或启动未确认：" + "、".join(failed) + "。"
        else:
            note = "未导回，当前版本已恢复服务：" + "、".join(started) + "。" if started else ""
        return gateway, note


def _next_step(services):
    """明示手动交接没有替管理员安装旧版，也没有自动恢复服务。"""
    names = [name for name, _, _ in services.restore_plan()]
    services_to_restore = "、".join(names) if names else "服务"
    return ("已停止的服务保持停止。请管理员决定：回退到旧版本，"
            f"或保留当前版本并安排恢复{services_to_restore}。")


def _record_services(prefix, scope):
    code = "service_config_unusable"
    try:
        paths = _service_paths(scope)
        anchor = _service_anchor(paths)
        _check_maintenance(paths)
        code = "gateway_record_unusable"
        gateway = _registered_process(paths.pid, "my-agent-gateway")
        if prefix is None:
            return _Services(paths, anchor, gateway)
        code = "adapter_record_unusable"
        adapter = _registered_process(paths.adapter_pid, "my-agent-gateway")
        channel = _channel(paths, adapter) if adapter else None
        code = "supervisor_record_unusable"
        supervisor = _registered_process(paths.supervisor_pid, "my-agent-supervisor")
        code = "supervisor_unit_record_unusable"
        unit = _registered_unit(paths)
        return _Services(paths, anchor, gateway, channel, supervisor, unit, bool(unit and _unit_active(unit)), adapter)
    except _ServiceRefusal:
        raise
    except Exception as exc:
        raise _ServiceRefusal(code) from exc


_UNCONFIRMED = "尚未核实全部进程和受管服务的身份，请管理员核对当前版本的运行状态。"


def _old_versions(old, layout):
    """只回显已登记的目录名；更新前启动的进程不能用当前目录推定版本。"""
    from ..agent.common.runtime_process_discovery import RuntimeProcess

    known = {} if layout is None else {
        Path(folder.name): folder.name for folder in layout.known
        if folder != layout.target and layout.prefix(folder) == folder
    }
    counts = Counter()
    for item in old:
        version = "未知版本"
        if (type(item) is RuntimeProcess and item.kind == "old_runtime"
                and item.reason != "started_before_release" and isinstance(item.runtime_path, Path)):
            version = known.get(item.runtime_path, version)
        counts[version] += 1
    return "、".join(f"{version} {count} 个" for version, count in sorted(counts.items()))


# 一句提示里最多列几个进程号，多出来的只报总数。
_LISTED_PIDS_COUNT = 5


def _pids(pids):
    listed = sorted(pids)
    more = "…" if len(listed) > _LISTED_PIDS_COUNT else ""
    return "PID " + "、".join(map(str, listed[:_LISTED_PIDS_COUNT])) + more


def _precheck(scan, target, own_pid, members, *, layout=None):
    """只判定是否值得停服。不改写盘点结果，不向导回围栏提供过滤后的快照。"""
    from ..agent.common.runtime_process_discovery import FenceResult, RuntimeProcess

    if type(scan) is not FenceResult:
        return None, _UNCONFIRMED
    if scan.status == "old_runtime_alive" and scan.old:
        return None, (f"仍有 {len(scan.old)} 个旧版或更新前启动的进程（{_pids(item.pid for item in scan.old)}），实际版本未核实。"
                      f"按目录统计：{_old_versions(scan.old, layout)}。请管理员核对聊天窗口或后台会话。")
    if (scan.status != "ready" or scan.old != () or scan.unattributed != () or scan.retry_at is not None
            or type(scan.targets) is not tuple or type(scan.foreign_python) is not tuple
            or target.parts != (target.name,) or target.name in ("", "..")):
        return None, _UNCONFIRMED + (f"没认清的进程：{_pids(scan.waiting_for)}。" if scan.waiting_for else "")
    targets = {}
    for item in scan.targets:
        if (type(item) is not RuntimeProcess or type(item.pid) is not int or item.pid <= 0
                or type(item.start_ns) is not int or item.start_ns <= 0 or item.pid in targets
                or item.runtime_path != target or item.kind != "target" or item.reason != "exec_path"):
            return None, _UNCONFIRMED
        targets[item.pid] = item
    seen = set(targets)
    for pair in scan.foreign_python:
        if (type(pair) is not tuple or len(pair) != 2 or any(type(n) is not int or n <= 0 for n in pair)
                or pair[0] in seen):
            return None, _UNCONFIRMED
        seen.add(pair[0])
    own = targets.get(own_pid)
    if own is None:
        return None, _UNCONFIRMED
    expected = {own_pid}
    for member in members:
        item = targets.get(member.pid)
        if member.pid in expected or item is None or item.start_ns - own.start_ns != member.relative_ns:
            return None, _UNCONFIRMED
        expected.add(member.pid)
    if len(targets) != len(expected):
        return None, (f"另有 {len(targets) - len(expected)} 个当前版本的进程仍在运行"
                      f"（{_pids(targets.keys() - expected)}）。请管理员核对聊天窗口或后台会话。")
    return own, ""


def _progress_notice(error=None):
    from ..agent.io.readonly_sqlite import wal_coverage_unavailable

    detail = "进度库读取时缺少日志或索引。" if wal_coverage_unavailable(error) else ""
    return detail + "请管理员核实当前版本的导回进度。"


def _progress(roots, confirm_scope):
    """只细化进度读失败的提示；日志不全仍是未知，不是停服或补启许可。"""
    from ..agent.user_space import storage_control as control

    try:
        confirm_scope()
        try:
            states = [control.pending(home) for home in roots]
        except OSError as exc:
            return None, _progress_notice(exc)
        confirm_scope()
    except Exception:
        return None, _progress_notice()
    if any(state is True for state in states):
        return True, ""
    if all(state is False for state in states):
        return False, ""
    return None, _progress_notice()


def _pending(roots, confirm_scope):
    return _progress(roots, confirm_scope)[0]


def _confirm_exporter(layout, exporter, planned):
    """首次补启前复核同版唯一进程；瞬时盘点不等于安装级互斥。"""
    import time

    from ..agent.common import runtime_process_discovery as inventory
    from ..agent.user_space import storage_export as export

    def observe():
        result = inventory.discover_runtime_processes(layout, inventory_factory=inventory.HostInventory)
        if (result.status != "ready" or result.old or result.unattributed or result.retry_at is not None
                or len(result.targets) != 1 or result.targets[0].runtime_path != Path(layout.target.name)):
            raise RuntimeError
        return export.ExportObservation(result, True, time.monotonic_ns())

    # 原发现步骤若在取得快照前中断，必须先重新取得身份，再用原围栏比对另一份新观测。
    if exporter is None:
        exporter = observe().result.targets[0]
    if exporter != planned:
        raise RuntimeError
    export.ExportFence(exporter, observe).check()


@dataclass(frozen=True)
class OperatorScope:
    roots: tuple[Path, ...]
    evidence: tuple
    service: tuple[tuple[str, str], ...] | None = ()


def _config_stamp(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != os.geteuid() or info.st_mode & 0o022):
        raise ValueError("storage_inventory_unknown")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _operator_child(fd, part, parent, verify, observe):
    """只有同一可信父 FD 上两次缺席且目录版本稳定，才允许使用安装默认目录。"""
    try:
        return observe(part, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        verify()
    try:
        observe(part, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        current = os.fstat(fd)
        verify()
        if ((parent.st_dev, parent.st_ino, parent.st_mtime_ns, parent.st_ctime_ns)
                == (current.st_dev, current.st_ino, current.st_mtime_ns, current.st_ctime_ns)):
            return None
    raise ValueError("storage_inventory_unknown")


def _operator_home(base, parts, *, optional):
    """仅从受信父目录确认缺席；有件则用同一 FD 的前后身份及正文，不再按路径重开。"""
    from ..agent.common.nofollow_fs import read_bytes_snapshot_beneath
    from ..agent.common.step_looks import step_real_directory
    from ..agent.io.readonly_sqlite import _projection_directory
    from ..agent.settings.config_io import parse_simple_yaml_text
    from ..agent.settings.defaults import default_config_value

    if not base.is_absolute() or ".." in base.parts:
        raise ValueError("storage_inventory_unknown")
    parents = []
    path = base = step_real_directory(base)
    with ExitStack() as stack:
        for index, part in enumerate(parts):
            path /= part
            fd, verify = stack.enter_context(_projection_directory(
                path, read_only=True, require_private_directory=False))
            stack.callback(verify)
            parent = os.fstat(fd)
            parents.append((parent.st_dev, parent.st_ino))
            info = _operator_child(fd, part, parent, verify, os.stat)
            if info is None:
                if not optional:
                    raise ValueError("storage_inventory_unknown")
                return "", (tuple(parents), None), ()
            if stat.S_ISLNK(info.st_mode):
                # 这里只查安装配置。沿物理路径复用同一套目录和正文核验，停服前还要认得原链接。
                target = path.resolve(strict=True)
                rest = parts[index + 1:]
                value, evidence, service = _operator_home(
                    target if rest else target.parent, rest or (target.name,), optional=optional and bool(rest))
                if (not os.path.samestat(info, os.stat(part, dir_fd=fd, follow_symlinks=False))
                        or path.resolve(strict=True) != target):
                    raise ValueError("storage_inventory_unknown")
                return value, (tuple(parents), (info.st_dev, info.st_ino), target, evidence), service
            if part != parts[-1] and (not stat.S_ISDIR(info.st_mode)
                                      or info.st_uid != os.geteuid() or info.st_mode & 0o022):
                raise ValueError("storage_inventory_unknown")
        stamp = _config_stamp(info)
        snap = read_bytes_snapshot_beneath(base, parts, max_bytes=4 << 20, require_dir_fd=True)
        if not snap or snap.parents != tuple(parents) or _config_stamp(snap.stat) != stamp:
            raise ValueError("storage_inventory_unknown")
        diagnostics = []
        raw = parse_simple_yaml_text(snap.content.decode("utf-8-sig"), diagnostics=diagnostics)
        value = raw.get("my_agent_home", "")
        # 空项解析为 []，与 load_config 一样回落到字段默认值，其他非字符串仍拒绝。
        if value == []:
            value = default_config_value("my_agent_home")
        if diagnostics or not isinstance(value, str):
            raise ValueError("storage_inventory_unknown")
        # 与根同一次读取得到安装器选服务所用的字段，不按路径重开配置，也不保留整份配置。
        return value, (tuple(parents), stamp), _service_config(raw)


def _service_config(raw):
    """只归一同一快照中的路径字段，不重开配置，也不把数字用户编号猜成字符串。"""
    from ..agent.settings.defaults import default_agent_config
    from ..agent.settings.services._normalize import HomeLayoutFieldsService

    keys = ("my_agent_owner_provider", "my_agent_owner_kind", "my_agent_owner_id")
    owner = {key: raw[key] for key in keys if key in raw}
    normalized, _ = HomeLayoutFieldsService.normalize(owner, default_agent_config())
    # runtime_paths._configured_owner_service_path 以空值取默认工作区，包含 YAML 空项 []。
    workspace = raw.get("gateway_workspace")
    if isinstance(workspace, dict) or (isinstance(workspace, list) and workspace):
        return None
    return (("gateway_workspace", str(workspace or "")),) + tuple((key, normalized[key]) for key in keys)


def package_scope(prefix: Path | None, config_path=None):
    """离线安装保留默认根及显式自定义根；独立 CLI 沿用 --config 和宿主默认优先级。"""
    from ..agent.common.configured_home import configured_home_root
    from ..agent.common.home_paths import resolve_my_agent_home
    from ..agent.io.readonly_sqlite import _projection_directory

    if prefix is not None:
        default = prefix / "data"
        value, evidence, service = _operator_home(prefix, ("data", "config", "agent_config.yaml"), optional=True)
        env = {"MY_AGENT_HOME": str(default)}
    else:
        # 独立运行的启动器可能另合并运行层；不能把未经本次授权的覆盖当作已核实的停服目标。
        if not config_path or any(os.environ.get(key, "").strip()
                                  for key in ("MY_AGENT_RUNTIME_CONFIG", "MY_AGENT_RUNTIME_CONFIG_LAYERS")):
            raise ValueError("storage_inventory_unknown")
        path = Path(config_path).expanduser().absolute()
        value, evidence, service = _operator_home(path.parent, (path.name,), optional=False)
        default, env = None, None
    selected = configured_home_root(SimpleNamespace(my_agent_home=value), env=env)
    declared = Path(selected or "~/.my-agent").expanduser()
    if not declared.is_absolute() or ".." in declared.parts:
        raise ValueError("storage_inventory_unknown")
    root = resolve_my_agent_home(selected, env=env)
    if default is not None:
        default = root if declared == default else resolve_my_agent_home(default)
    if root == default:
        return OperatorScope((root,), evidence, service)
    with _projection_directory(root / "runtime.db", read_only=True, require_private_directory=False) as (fd, verify):
        info = os.fstat(fd)
        verify()
    roots = (root,)
    if default is not None:
        # 不区分大小写的卷允许同一目录有两种真实拼写。保留两边盘点证据，只冻结一次。
        with _projection_directory(default / "runtime.db", read_only=True, require_private_directory=False) as (fd, verify):
            original = os.fstat(fd)
            verify()
        roots = (default,) if os.path.samestat(original, info) else (default, root)
        evidence = (*evidence, (original.st_dev, original.st_ino))
    return OperatorScope(roots, (*evidence, (info.st_dev, info.st_ino)), service)


def _capacity_message(plan, *, stopped=False):
    """容量估算仅供本轮核对；不展示路径或底层异常。"""
    actions = "未导回、未安装" if stopped else "未停服、未导回、未安装"
    if plan is None:
        why = f"无法核实数据所在磁盘的可用空间、可建文件数或待导回清单。本次{actions}。管理员可暂缓回退，等这次核对有结果后再决定是否继续。"
        return why, "导回容量：" + why

    def gb(size):
        # 十进制 GB；保留到实际字节，两个相差一块的容量不能显示成同一个数。
        whole, remainder = divmod(size, 1_000_000_000)
        return f"{whole}.{remainder:09d}".rstrip("0").rstrip(".")

    lines, insufficient = [], []
    partial = bool(plan.deferred or plan.deferred_owners) and not stopped
    for number, disk in enumerate(plan.disks.values(), 1):
        numbers = (f"需要约 {gb(disk.required_bytes)} GB / {disk.required_files} 个文件，"
                   f"现有 {gb(disk.available_bytes)} GB / {disk.available_files} 个")
        label = ("已核实部分" if partial else "") + ("充足" if disk.enough else "不足")
        lines.append(f"导回容量（数据盘 {number}，设备号 {disk.device}）：{numbers}（{label}）。")
        if not disk.enough:
            insufficient.append(f"{numbers}（数据盘 {number}，设备号 {disk.device}）" if len(plan.disks) > 1 else numbers)
    if partial and plan.deferred:
        lines.append(f"有 {len(plan.deferred)} 个工作区要停服后才能核实导回容量。")
    if partial and plan.deferred_owners:
        lines.append(f"有 {plan.deferred_owners} 个用户的数据暂时读不到，停服后会重新核算，不把未知当成空间不足。")
    why = _CAUSES["capacity_insufficient"].format(numbers="；".join(insufficient), actions=actions) if insufficient else ""
    return why, "\n".join(lines) if lines else "导回容量：没有待写回文件。"


def _capacity_check(scope, *, pending=None, domain_errors=False):
    from ..agent.user_space.fr_export_state import Refusal
    from ..agent.user_space.owner_state import OwnerStateError
    from ..agent.user_space.storage_handoff import export_capacity_plan

    try:
        plan = export_capacity_plan(scope.roots, pending=pending)
    except Refusal as exc:
        if domain_errors:
            raise
        detail = f"{exc.code} {exc.domain}：{_cause(exc.code, exc.release)}"
        return detail, detail, None
    except OwnerStateError as exc:  # keep: 说清是哪一项核对没过，不让人去腾一块并不缺的磁盘
        why = (f"数据目录的核对没有通过（{exc.code}），还没有轮到看磁盘空间。本次未停服、未导回、未安装。"
               "从备份恢复或复制目录可能改变文件身份，但不是唯一原因。请核对原安装的数据目录和上述错误；未核实前保留当前版本。")
        return why, "导回容量：" + why, None
    except Exception:
        plan = None
    return (*_capacity_message(plan), plan)


def rollback(args, *, prefix=None, expected=None):
    """仅由显式 --all 或已核验的主动离线更新调用，不切换 current，不自动启动旧程序。"""
    import sqlite3
    import time

    from ..agent.common import installation_maintenance
    from ..agent.user_space import storage_activation as activation
    from ..agent.user_space import storage_control as control
    from ..agent.user_space import storage_export as export
    from ..agent.user_space import storage_handoff as batch
    from ..agent.user_space.fr_export_state import Refusal

    if not control.ENABLED:
        _emit(args, "fast_stop", "disabled", code="disabled")
        return 1
    gateway = "unchanged"
    capacity_refusal = ""
    locator_cleanup = Counter()
    step, reason = "fast_stop", "install_unverified"
    try:
        marker = installation_maintenance._private_release_marker()
        if marker is not None:
            if not marker[1] or (prefix is not None and marker[0] != prefix):
                raise ValueError
            prefix = marker[0]
        if prefix is not None and marker != (prefix, True):
            raise ValueError
        config = getattr(args, "config", None)
        scope = package_scope(prefix, config)
        if expected is not None and scope != expected:
            raise ValueError
        roots = scope.roots

        def confirm_scope():
            if installation_maintenance._private_release_marker() != marker or package_scope(prefix, config) != scope:
                raise RuntimeError

        layout = activation.current_layout(prefix)
        stamp = layout.stamp()
        confirm_scope()

        # 盘点可能耗时；先核容量，再取最终进程/服务身份。容量拒绝连服务状态命令也不调用。
        prior, progress_note = _progress(roots, confirm_scope)
        try:
            capacity_refusal, _, capacity_plan = _capacity_check(scope, pending=prior, domain_errors=True)
        except Refusal as exc:
            _emit(args, "discover", "discover_failed", code=exc.code, domain=exc.domain, release=exc.release,
                  relative=exc.relative, pending=prior)
            return 1
        confirm_scope()
        if capacity_refusal:
            _emit(args, "discover", "discover_failed", code="capacity_insufficient",
                  gateway="unchanged", pending=prior, capacity=capacity_refusal)
            return 1
        services = _record_services(prefix, scope)

        def confirm_services():
            confirm_scope()
            if activation.current_layout(prefix) != layout or layout.stamp() != stamp:
                raise RuntimeError
            if _service_anchor(services.paths) != services.anchor:
                raise RuntimeError
            if prefix is not None and _registered_unit(services.paths) != services.unit:
                raise RuntimeError

        # 单边 WAL 的已停服修复仍走原路径；状态未核清时不主动打断正在运行的服务。
        exporter = None
        can_restore = prior is False
        target, pid = Path(layout.target.name), os.getpid()
        try:
            planned, note = _precheck(activation.discover(layout), target, pid, services.members, layout=layout)
        except Exception:
            planned, note = None, _UNCONFIRMED
        if planned is not None and _record_services(prefix, scope) != services:
            planned, note = None, _UNCONFIRMED
        if prior is None and (services.members or services.active):
            planned, note = None, note + progress_note
        if planned is None:
            _emit(args, "discover", "discover_failed", code="OWNER_STATE_EXPORT_FENCE_UNCERTAIN",
                  gateway="unchanged", pending=prior, note=note)
            return 1
        confirm_services()
        _check_maintenance(services.paths)
        reason = "fast_stop_failed"
        gateway = "unconfirmed"
        services.stop(args, prefix, confirm_services)
        gateway = "stopped"
        _emit(args, step)
        step, reason = "discover", "discover_failed"

        def publish():
            nonlocal can_restore
            previously_allowed, can_restore = can_restore, False
            if activation.current_layout(prefix) != layout or layout.stamp() != stamp:
                raise RuntimeError
            try:
                scan = activation.discover(layout)
            except InterruptedError:
                # 尚未取得结论的中断仍走原补启复核。已见的未知、额外目标或换代不可重扫洗掉。
                can_restore = previously_allowed
                raise
            if (scan.status == "ready" and scan.targets == (planned,) and scan.old == ()
                    and scan.unattributed == () and scan.retry_at is None):
                can_restore = previously_allowed
            return export.ExportObservation(scan, True, time.monotonic_ns())

        observation = publish()
        exporter, _ = _precheck(observation.result, target, pid, ())
        if exporter != planned:
            can_restore = False
            raise RuntimeError
        fence = export.ExportFence(exporter, publish)
        fence.check()
        _emit(args, step)
        step, reason = "export", "export_failed"
        batch.recover_stopped_wal(roots, fence, confirm_scope)
        confirm_scope()
        try:
            capacity_plan = batch.stopped_capacity_plan(roots, capacity_plan, pending=prior)
            capacity_refusal, _ = _capacity_message(capacity_plan, stopped=True)
            if not capacity_refusal and capacity_plan.deferred:
                try:
                    complete = capacity_plan.finish_stopped(fence, confirm_scope)
                except batch.CapacityProbeError:
                    capacity_refusal, _ = _capacity_message(None, stopped=True)
                else:
                    capacity_refusal, _ = _capacity_message(complete, stopped=True)
            if capacity_refusal:
                raise _ServiceRefusal("capacity_insufficient")
        except (OSError, sqlite3.Error) as exc:
            if code := _capacity_read_code(exc):
                raise _ServiceRefusal(code) from exc
            raise

        def check_backup_handoff():
            confirm_scope()
            fence.check()

        batch.restore_memory_migration_backups(roots, check_backup_handoff)
        from ..agent.artifacts.registry_locator import settle_pending_for_handoff
        from ..agent.conversation.display_archive import export_display_days
        from ..agent.runtime_db.offline_generation_adoption import discover_runtime_db_targets
        from .kept_export import count_gateway, count_person, export_gateway, export_person

        kept_exported = False
        gw_root = services.paths.root
        if gw_root is not None:
            check_backup_handoff()
            if count_gateway(gw_root) != (0, 0):
                export_gateway(gw_root)
                kept_exported = True
        seen_owners: set[Path] = set()
        for home_root in roots:
            for db_target in discover_runtime_db_targets(home_root):
                if db_target.scope not in ("primary", "owner"):
                    continue
                owner_key = db_target.owner_home.resolve(strict=False)
                if owner_key in seen_owners:
                    continue
                seen_owners.add(owner_key)
                check_backup_handoff()
                try:
                    settle_pending_for_handoff(db_target.owner_home, check_backup_handoff, locator_cleanup)
                except (ValueError, RecursionError) as exc:
                    raise _ServiceRefusal("ARTIFACT_LOCATOR_PENDING_INVALID") from exc
                kept_exported |= bool(export_display_days(db_target.owner_home, check_backup_handoff))
                if count_person(db_target.owner_home) != (0, 0):
                    export_person(db_target.owner_home)
                    kept_exported = True
        try:
            frozen = batch.freeze(roots)
        except batch.DeltaPending:
            # 普通盘点只读域水位。补导之前重新核实本次范围与停服条件，随后重新冻结全户。
            confirm_scope()
            fence.check()
            frozen = batch.freeze(roots, fence=fence)
        # 从此只允许原交接流程。即使 handoff 已清 pending 后才抛错，也不重启。
        can_restore = False
        short_bodies, summary = {}, export.ExportSummary()
        if not isinstance(frozen, batch.NoExport):
            saved, specs = frozen
            if any(s.file_domains for s in specs):
                batch.export_file_domains(specs, fence, capacity_plan.fr_plans, summary)
        cards = sum(project(owner, check_backup_handoff)
                    for entry in control.ENABLED for project in entry.handoff for owner in seen_owners)
        if isinstance(frozen, batch.NoExport):
            confirm_scope()
            fence.check()
            if kept_exported or locator_cleanup or cards:
                _emit(args, "export")
                _emit(args, "restore")
                _emit(args, "handoff", "ok" if locator_cleanup or cards else "handed_off",
                      receipt=None if cards else frozen.receipt, task_cards=cards,
                      next_step=_next_step(services), locator_cleanup=locator_cleanup)
                return 0
            _emit(args, "export", "nothing_to_export")
            _emit(args, "restore", "nothing_to_export")
            outcome = "handed_off" if frozen.receipt is not None else "nothing_to_export"
            _emit(args, "handoff", outcome, receipt=frozen.receipt, next_step=_next_step(services))
            return 0

        def restoring():
            nonlocal step, reason
            confirm_scope()
            _emit(args, step, short_bodies=short_bodies)
            step, reason = "restore", "restore_failed"

        count = export.export_back(specs, sealed=True, fence=fence, before_restore=restoring,
                                   short_bodies=short_bodies, summary=summary)
        if count != len(specs) or step != "restore":
            raise RuntimeError
        _emit(args, step)
        step, reason = "handoff", "handoff_failed"
        confirm_scope()
        batch.handoff(roots, saved, fence)
        _emit(args, step, next_step=_next_step(services), kept_temps=summary.kept_temps,
              locator_cleanup=locator_cleanup, task_cards=cards)
        return 0
    except Exception as exc:
        code = _failure_code(exc)
        pending, note = None, ""
        if gateway == "unchanged" and isinstance(exc, _ServiceRefusal):
            reason = "service_record_unusable"
            pending = _pending(roots, confirm_scope)
        elif gateway != "unchanged":
            pending = _pending(roots, confirm_scope)
            if can_restore and pending is False and not code.startswith("OWNER_STATE_EXPORT_FENCE_"):
                first = True

                def before_start():
                    nonlocal first, pending
                    if first:
                        _confirm_exporter(layout, exporter, planned)
                        first = False
                    pending = _pending(roots, confirm_scope)
                    if pending is not False:
                        raise RuntimeError
                    confirm_services()

                gateway, note = services.restore(args, prefix, gateway, confirm_services, before_start)
        _emit(args, step, reason, code=code, gateway=gateway, pending=pending, note=note, capacity=capacity_refusal,
              locator_cleanup=locator_cleanup,
              retire=exc if isinstance(exc, export.RetireBlocked) else None,
              domain=exc.domain if isinstance(exc, Refusal) else None,
              release=exc.release if isinstance(exc, Refusal) else None,
              relative=exc.relative if isinstance(exc, Refusal) else None,
              decision=exc.decision if isinstance(exc, export.TempAttemptsExhausted) else "")
        return 1


def cmd_storage_export_back(args) -> int:
    if not args.dry_run and args.owner is None and getattr(args, "all", False) is True:
        return rollback(args)
    status, reason = "plan_only", "仅预览快速停服、核对进程、导回、恢复代际和交接顺序；未检查实际数据。"
    if not args.dry_run:
        status, reason = "all_required", "单户或隐式范围未启用，未写入或停服。正式导回需明确选择 --all。"
    if args.owner is not None:
        try:
            identity = owner_identity_from_owner_id(args.owner)
            if _owner_id(identity) != args.owner:
                raise ValueError
        except ValueError:
            status, reason = "invalid_owner", "用户编号不规范，未开始。请使用 local/main 等规范编号。"
    result = {"status": status, "activated": False, "scope": "owner" if args.owner is not None else "all",
              "steps": _STEPS if status == "plan_only" else (), "reason": reason}
    print(json.dumps(result, ensure_ascii=False) if args.json else reason)
    return 0 if status == "plan_only" else 1


@dataclass(frozen=True)
class Rehearsal:
    """只供隔离演练注入，调用方须核实包身份、目标进程和完整封口的户清单。"""
    package: Path
    fast_stop: Callable[[], bool]
    target_only: Callable[[], bool]
    inventory: Callable[[], tuple]
    record_handoff: Callable[[], bool]
    restart_current: Callable[[], bool]
    export_fence: ExportFence | None = None


def rehearse_rollback(package, controls: Rehearsal) -> int:
    from ..agent.user_space.storage_export import export_back

    if not package or package != controls.package:
        print("演练包不匹配，未开始。请核对演练清单。")
        return 1
    reason = "快速停服未确认"
    try:
        if controls.fast_stop() is not True:
            raise RuntimeError
        reason = "无法确认仅剩目标版本"
        if controls.target_only() is not True:
            raise RuntimeError
        reason = "导回清单、旧格式或代际核验未通过"
        grants = controls.inventory()
        export_back(grants, sealed=True, fence=controls.export_fence)
        reason = "交接前进程核验未通过"
        if controls.target_only() is not True:
            raise RuntimeError
        reason = "交接未获确认"
        if controls.record_handoff() is not True:
            raise RuntimeError
        return 0
    except Exception:
        try:
            restarted = controls.restart_current() is True
        except Exception:
            restarted = False
        result = "已模拟恢复当前版本" if restarted else "未确认当前版本恢复，需核对封口状态"
        print(f"回退演练中止：{reason}，{result}。")
        return 1
