"""明确的全户回导、无副作用预览和隔离演练。"""
from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

from ..agent.user_space.owner_resolver import _owner_id, owner_identity_from_owner_id

if TYPE_CHECKING:
    from ..agent.user_space.storage_export import ExportFence

_STEPS = ("fast_stop", "discover", "export", "restore", "handoff")


_MESSAGES = {
    "nothing_to_export": "没有待导回的用户，无需操作。",
    "handed_off": "此前已交接，无需重复导回。以下仅为当时的交接记录。",
    "disabled": "迁移域未启用，未开始导回。",
    "install_unverified": "未核实安装身份或运行版本。须由已安装的新版先执行 export-back，暂不能回退。",
    "fast_stop_failed": "快速停服未获确认，未开始导回。",
    "discover_failed": "未确认只有导回程序在运行，未开始导回。",
    "export_failed": "用户数据未能全部导回。",
    "restore_failed": "尚未恢复所有用户的原存储版本。",
    "handoff_failed": "交接结果尚未确认。",
}

# 只公开已定义的原因，不打印异常原文、文件名或凭据。
_CAUSES = {
    "storage_wal_incomplete": "数据库日志与索引缺少一项。",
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


def _failure_code(error):
    from ..agent.io.readonly_sqlite import wal_coverage_unavailable
    from ..agent.user_space.owner_state import OwnerStateError
    from ..agent.user_space.storage_control import REASONS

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


def _emit(args, step, reason="ok", *, short_bodies=None, receipt=None, code=None, gateway="unchanged", pending=None):
    text = _MESSAGES.get(reason, "已完成。")
    payload = {"step": step, "reason": reason, "message": text}
    if code is not None:
        status = {"stopped": "网关已停服。", "unconfirmed": "未能确认网关是否已停服。",
                  "unchanged": "本次未操作网关，原状态未核实。"}[gateway]
        batch = {True: "有已冻结的导回批次。", False: "没有已冻结的导回批次。",
                 None: "未能确认是否有已冻结的导回批次。"}[pending]
        text += f"{_CAUSES.get(code, '')}（{code}）{status}{batch}可选择重试同一命令，或保留当前版本。"
        payload.update(message=text, code=code, gateway=gateway, pending=pending)
    if receipt is not None:
        payload.update(receipt)
        text += f" 户数={receipt['owners']} 交接时间={receipt['at']} 批次摘要={receipt['batch']}"
    if short_bodies:
        payload["short_bodies"] = short_bodies
        text += " 短件：" + json.dumps(short_bodies, ensure_ascii=False)
    print(json.dumps(payload, ensure_ascii=False) if getattr(args, "json", False)
          else f"{step} {reason}：{text}", flush=True)


def _stop(args, prefix):
    import subprocess
    import sys

    from ..agent.common import process_spawn

    command = [sys.executable, "-m", "agent_py_agent"]
    if prefix is not None:
        command = [str(prefix / "bin/my-agent")]
    elif config := getattr(args, "config", None):
        command += ["--config", str(config)]
    stopped = process_spawn.spawn_run(command + ["gateway", "stop", "--timeout", "10"],
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, timeout=30)
    return stopped.returncode == 0


@dataclass(frozen=True)
class OperatorScope:
    roots: tuple[Path, ...]
    evidence: tuple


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
    from ..agent.io.readonly_sqlite import _projection_directory
    from ..agent.settings.config_io import parse_simple_yaml_text

    if not base.is_absolute() or ".." in base.parts:
        raise ValueError("storage_inventory_unknown")
    parents = []
    path = base
    with ExitStack() as stack:
        for part in parts:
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
                return "", (tuple(parents), None)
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
        if diagnostics or not isinstance(value, str):
            raise ValueError("storage_inventory_unknown")
        return value, (tuple(parents), stamp)


def package_scope(prefix: Path | None, config_path=None):
    """离线安装保留默认根及显式自定义根；独立 CLI 沿用 --config 和宿主默认优先级。"""
    from ..agent.common.configured_home import configured_home_root
    from ..agent.common.home_paths import resolve_my_agent_home
    from ..agent.io.readonly_sqlite import _projection_directory

    if prefix is not None:
        default = prefix / "data"
        value, evidence = _operator_home(prefix, ("data", "config", "agent_config.yaml"), optional=True)
        env = {"MY_AGENT_HOME": str(default)}
    else:
        # 独立运行的启动器可能另合并运行层；不能把未经本次授权的覆盖当作已核实的停服目标。
        if not config_path or any(os.environ.get(key, "").strip()
                                  for key in ("MY_AGENT_RUNTIME_CONFIG", "MY_AGENT_RUNTIME_CONFIG_LAYERS")):
            raise ValueError("storage_inventory_unknown")
        path = Path(config_path).expanduser().absolute()
        value, evidence = _operator_home(path.parent, (path.name,), optional=False)
        default, env = None, None
    selected = configured_home_root(SimpleNamespace(my_agent_home=value), env=env)
    root = Path(selected or "~/.my-agent").expanduser()
    if not root.is_absolute() or ".." in root.parts or resolve_my_agent_home(selected, env=env) != root:
        raise ValueError("storage_inventory_unknown")
    if root == default:
        return OperatorScope((root,), evidence)
    with _projection_directory(root / "runtime.db", read_only=True, require_private_directory=False) as (fd, verify):
        info = os.fstat(fd)
        verify()
    roots = (root,) if default is None else (default, root)
    return OperatorScope(roots, (*evidence, (info.st_dev, info.st_ino)))


def rollback(args, *, prefix=None, expected=None):
    """仅由显式 --all 或已核验的主动离线更新调用，不切换 current，不自动启动旧程序。"""
    import time

    from ..agent.common import installation_maintenance
    from ..agent.user_space import storage_activation as activation
    from ..agent.user_space import storage_control as control
    from ..agent.user_space import storage_export as export
    from ..agent.user_space import storage_handoff as batch

    if not control.ENABLED:
        _emit(args, "fast_stop", "disabled", code="disabled")
        return 1
    gateway = "unchanged"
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

        reason = "fast_stop_failed"
        gateway = "unconfirmed"
        if _stop(args, prefix) is not True:
            raise RuntimeError
        gateway = "stopped"
        _emit(args, step)
        step, reason = "discover", "discover_failed"

        def publish():
            if activation.current_layout(prefix) != layout or layout.stamp() != stamp:
                raise RuntimeError
            scan = activation.discover(layout)
            return export.ExportObservation(scan, True, time.monotonic_ns())

        observation = publish()
        if len(observation.result.targets) != 1 or observation.result.status != "ready":
            raise RuntimeError
        fence = export.ExportFence(observation.result.targets[0], publish)
        fence.check()
        _emit(args, step)
        step, reason = "export", "export_failed"
        batch.recover_stopped_wal(roots, fence, confirm_scope)
        confirm_scope()
        try:
            frozen = batch.freeze(roots)
        except batch.DeltaPending:
            # 普通盘点只读域水位。补导之前重新核实本次范围与停服条件，随后重新冻结全户。
            confirm_scope()
            fence.check()
            frozen = batch.freeze(roots, fence=fence)
        if isinstance(frozen, batch.NoExport):
            confirm_scope()
            fence.check()
            _emit(args, "export", "nothing_to_export")
            _emit(args, "restore", "nothing_to_export")
            outcome = "handed_off" if frozen.receipt is not None else "nothing_to_export"
            _emit(args, "handoff", outcome, receipt=frozen.receipt)
            return 0
        saved, specs = frozen
        short_bodies = {}

        def restoring():
            nonlocal step, reason
            confirm_scope()
            _emit(args, step, short_bodies=short_bodies)
            step, reason = "restore", "restore_failed"

        count = export.export_back(specs, sealed=True, fence=fence, before_restore=restoring, short_bodies=short_bodies)
        if count != len(specs) or step != "restore":
            raise RuntimeError
        _emit(args, step)
        step, reason = "handoff", "handoff_failed"
        confirm_scope()
        batch.handoff(roots, saved, fence)
        _emit(args, step)
        return 0
    except Exception as exc:
        pending = None
        if gateway != "unchanged":
            # 停服成功不证明停前在运行。既无原服务意愿也无安全的恢复凭据，不擅自启动。
            try:
                confirm_scope()
                pending = any(control.pending(home) for home in roots)
                confirm_scope()
            except Exception:
                pending = None  # 读不到进度与没有批次不是一回事。
        _emit(args, step, reason, code=_failure_code(exc), gateway=gateway, pending=pending)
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
