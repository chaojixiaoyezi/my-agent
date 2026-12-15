"""回导计划和受控演练。无默认发布控制器，不连接服务、不启动安装器。"""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ..agent.user_space.owner_resolver import _owner_id, owner_identity_from_owner_id

if TYPE_CHECKING:
    from ..agent.user_space.storage_export import ExportFence

_STEPS = ("fast_stop", "discover", "export", "restore", "handoff")


def cmd_storage_export_back(args) -> int:
    status, reason = "plan_only", "仅预览快速停服、核对进程、导回、恢复代际和交接顺序；未检查实际数据。"
    if not args.dry_run:
        status, reason = "deployment_required", "真实域回导未启用，未写入或停服。需先由发布控制器证明可以安全回导。"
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
