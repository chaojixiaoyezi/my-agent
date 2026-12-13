# LLM: 只由正常停机最终writer持原锁调用；记录真实停止来源及原责任摘要，不自证进程死亡或物理quiet。
# 模块用途: 在唯一state内保存版本化正常停止事实，缺旧身份不追补。
from __future__ import annotations

import json
import os
import sqlite3
from types import SimpleNamespace

from ..common.nofollow_fs import read_bytes_beneath
from ..common.strict_json import load_strict_json
from ..contracts.model_call_ledger import model_call_drain_snapshot
from ..user_space.home_layout import home_paths
from ..user_space.home_root import configured_home_root
from .gateway_state_bounds import fit_or_refuse
from .io import update_json_file_atomic
from .standalone_inventory import prepare_standalone_read_facilities, standalone_inventory
from .standalone_runtime_inventory import StopInventoryBlocked, responsibility_digest
from .standalone_stop import NORMAL_STOP_KINDS, STANDALONE_STOP_SCHEMA


# LLM: 旧宿主尚存，native launcher不在此处假判dead；同进程调用只读原ledger，完整物理死亡必须后继fresh核。
# 函数用途: 捕获正常停止时实际责任摘要和明确阻断，不把读取错误当空库存。
def _stop_sources(context, home, *, check_launcher=False):
    try:
        prepare_standalone_read_facilities(home)
        before = standalone_inventory(home, context.config, context.paths, check_launcher=check_launcher)
        open_calls = sum(record.status in {"started", "first_token"}
                         for _ledger, record, _retained in model_call_drain_snapshot())
        after = standalone_inventory(home, context.config, context.paths, check_launcher=check_launcher)
        if before != after:
            raise StopInventoryBlocked("stop_sources_changed", "完成原责任收尾后正常停止。")
        blockers = [] if not open_calls else [{"reason": "model_calls_unsettled", "ref": "model_call_ledger"}]
        return {"digest": responsibility_digest(after), "refs": ["home/owners",
                "root/requests/processing", "root/control_operations"],
                "runtime_owner_count": len(after["databases"]), "source_file_count": len(after["files"]),
                "open_model_calls": open_calls}, blockers
    except StopInventoryBlocked as exc:
        return None, [{"reason": exc.reason, "ref": exc.ref}]
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return None, [{"reason": "stop_sources_unreadable", "ref": "canonical_sources"}]


def recheck_stop_inventory(paths, config, original_home):
    """旧进程退出后复核同一数据根，同时核启动者，不授予原停机清理权。"""
    home = home_paths(configured_home_root(config)).root
    if str(home) != original_home:
        return None
    sources, blockers = _stop_sources(SimpleNamespace(paths=paths, config=config), home, check_launcher=True)
    # 成功包括两次完整原生清单：每条均已核退出回执、进程出生和启动者。未完成不补零。
    return None if blockers or sources is None else {**sources, "surviving_background_sessions": 0}


# LLM: 仅NORMAL_STOP_KINDS采集正常停机事实；planned_restart沿原持锁交接，不扫描库存；原state CAS保持。
# 函数用途: 正常cleanup后保存停止事实，计划重启仅记原交接阻断，避免锁内无用的全home双扫描。
def record_standalone_stop(context, lifecycle, cleanup):
    lifecycle.require_held()
    if (context.paths.root != lifecycle.path.parent
            or context.process_identity.get("pid") != os.getpid()):
        raise ValueError("standalone_original_stop_context_required")
    raw = read_bytes_beneath(context.paths.root, ("gateway_state.json",), max_bytes=4 * 1024 * 1024, require_dir_fd=True)
    state = load_strict_json(raw)
    if (state.get("status") != "stopped" or state.get("exit_code") != 0
            or state.get("process_identity") != context.process_identity):
        raise ValueError("standalone_normal_stop_source_required")
    home = home_paths(configured_home_root(context.config)).root
    deferred = (cleanup.get("background_session_scan_deferred") is True
                and "surviving_background_sessions" in cleanup and cleanup["surviving_background_sessions"] is None)
    if state["termination_kind"] in NORMAL_STOP_KINDS and deferred:
        # 清单超预算时不再用另一个全量盘点重扫相同目录；让后继按原同根双读协议核实。
        sources = None
        blockers = [{"reason": "stop_inventory_deadline", "ref": "canonical_sources"}]
    elif state["termination_kind"] in NORMAL_STOP_KINDS:
        sources, blockers = _stop_sources(context, home)
    else:
        sources = None
        blockers = [{"reason": "planned_restart_requires_original_handover", "ref": "termination_kind"}]
    fact = {"schema_version": STANDALONE_STOP_SCHEMA, "root": str(context.paths.root), "home": str(home),
            "config_path": str(context.config_path.resolve()), "process_identity": dict(context.process_identity),
            "started_at": context.process_started_at, "status": "stopped", "termination_kind": state["termination_kind"],
            "cleanup": {key: cleanup[key] for key in ("drain_complete", "alive_threads", "interrupted_model_calls",
                "host_shutdown_executors", "surviving_background_sessions")},
            "sources": sources, "blockers": blockers}
    if deferred:
        fact["cleanup"]["background_session_scan_deferred"] = True
    if blockers == [{"reason": "stop_inventory_deadline", "ref": "canonical_sources"}]:
        # 进程内账本只在原代可见。后继只能补核磁盘，不能用自己的空账本替上代作证。
        fact["model_calls_drained"] = not model_call_drain_snapshot()
    # LLM: 原state事务内重核完整raw与实际原锁，任何漂移不覆盖；只追加本次fact，不宣称physicalquiet。
    # 函数用途: 保存同一正常终止投影中的版本化来源。
    def update(current):
        lifecycle.require_held()
        if (read_bytes_beneath(context.paths.root, ("gateway_state.json",), max_bytes=4 * 1024 * 1024,
                               require_dir_fd=True) != raw
                or json.dumps(current, sort_keys=True) != json.dumps(state, sort_keys=True)):
            raise ValueError("standalone_stop_source_changed")
        # GW-18/C1：追加固定形状的停止事实后仍按写预算核对；超限抛 ValueError 子类，原文件逐字节保留。
        return fit_or_refuse({**current, "standalone_stop": fact})

    return update_json_file_atomic(context.paths.state, update, require_existing=True)
