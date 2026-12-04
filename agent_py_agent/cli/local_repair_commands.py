
from __future__ import annotations

"""local doctor and local rebuild CLI commands.

给人看的解释：
这两个命令从 local_commands.py 拆出来，让那个文件不超 400 行。
local-doctor 诊断 LocalStore、gateway 队列和 subagent 文件事实源的一致性。
local-rebuild 从文件事实源重建 LocalStore 索引。
"""

import json
import subprocess
import sys
from pathlib import Path

from ..agent.gateway_parts import (
    gateway_paths,
    recover_gateway_processing_requests,
)
from .common import int_arg_or_default, make_agent, make_lightweight_cli_agent_context
from .local_doctor import build_local_doctor_report, rebuild_local_store
from .models import LocalDoctorOptions, LocalRebuildOptions

# 参数减量第 3 批：local-doctor 默认条数不再是配置项，--limit 仍优先。
_CLI_LOCAL_DOCTOR_COUNT = 20


def cmd_local_doctor(args) -> int:

    agent = make_agent(args)
    args.limit = int_arg_or_default(args, "limit", _CLI_LOCAL_DOCTOR_COUNT)
    options = _local_doctor_options(args)
    if options.repair:
        recovery = recover_gateway_processing_requests(
            gateway_paths(agent),
            startup=False,
            max_attempts=agent.config.gateway_request_max_attempts,
            timeout_seconds=agent.config.gateway_processing_timeout_seconds,
            agent=agent,
        )
    else:
        recovery = {}
    workspace_root_mode = "explicit_cli" if str(getattr(args, "workspace_root", "") or "").strip() else None
    report = build_local_doctor_report(
        agent,
        limit=options.limit,
        workspace_root_mode=workspace_root_mode,
    )
    if recovery:
        report["repair"] = {"gateway_processing_recovery": recovery}
    if options.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        return 0 if report["ok"] else 1

    print("MY-AGENT LOCAL DOCTOR")
    print(f"ok={report['ok']}")
    print(
        f"workspace={report['workspace_scope']['workspace_root']} "
        f"mode={report['workspace_scope']['mode']}"
    )
    print("stats=" + json.dumps(report["stats"], ensure_ascii=False, sort_keys=True))
    print("source_counts=" + json.dumps(report["source_counts"], ensure_ascii=False, sort_keys=True))
    if recovery:
        print("repair=" + json.dumps(report["repair"], ensure_ascii=False, sort_keys=True))
    for check in report["checks"]:
        mark = "OK" if check["ok"] else check["severity"]
        print(f"- [{mark}] {check['name']}: {check['message']}")
    if report["suggestions"]:
        print("")
        print("Suggested Actions")
        for item in report["suggestions"]:
            print(f"- {item}")
    return 0 if report["ok"] else 1


def cmd_local_rebuild(args) -> int:
    inverse_options = ("prepare_fts_downgrade", "target_fts_source", "target_fts_python", "expected_fts_job")
    if any(getattr(args, option, None) is not None for option in inverse_options):
        return _cmd_fts_downgrade(args)
    agent = make_agent(args)
    options = _local_rebuild_options(args)
    requested = set(options.sources)
    if "all" in requested:
        requested = {"memory", "gateway", "subagent", "fts"}
    allowed = {"memory", "gateway", "subagent", "fts"}
    unknown = sorted(requested - allowed)
    if unknown:
        print(f"未知 source: {', '.join(unknown)}", file=sys.stderr)
        return 2
    result = rebuild_local_store(agent, sources=requested, reset=options.reset)
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


_FTS_DOWNGRADE_1203_COMMIT = "ab49748e153dcd5cbbd1cb1086f8eb0d6393ae2e"
_FTS_TARGET_PROBE_TIMEOUT_SECONDS = 30


def _fts_target_fingerprint(source: str, python: str) -> str:
    root = Path(source).expanduser().resolve(strict=True)
    executable = Path(python).expanduser().resolve(strict=True)
    git = ("git", "-C", str(root))
    head = subprocess.run(
        (*git, "rev-parse", "--verify", "HEAD"), capture_output=True, check=True, text=True,
        timeout=_FTS_TARGET_PROBE_TIMEOUT_SECONDS,
    ).stdout.strip()
    if head != _FTS_DOWNGRADE_1203_COMMIT:
        raise ValueError(f"目标 HEAD 为 {head}，1203 要求 {_FTS_DOWNGRADE_1203_COMMIT}")
    status = subprocess.run(
        (*git, "status", "--porcelain", "--untracked-files=all", "--", "agent_py_agent"),
        capture_output=True, check=True, text=True, timeout=_FTS_TARGET_PROBE_TIMEOUT_SECONDS,
    ).stdout
    if status:
        raise ValueError("1203 目标源码存在本地改动或未跟踪文件")
    program = (
        "import sqlite3, sys; sys.path.insert(0, sys.argv[1]); "
        "db = sqlite3.connect(':memory:'); "
        "db.execute('CREATE VIRTUAL TABLE probe USING fts5(content, tokenize=trigram)'); db.close(); "
        "from agent_py_agent.agent.local_storage.schema import _local_schema_fingerprint; "
        "print(_local_schema_fingerprint(True))"
    )
    return subprocess.run(
        (str(executable), "-I", "-B", "-c", program, str(root)), capture_output=True, check=True,
        text=True, timeout=_FTS_TARGET_PROBE_TIMEOUT_SECONDS,
    ).stdout.strip()


def _cmd_fts_downgrade(args) -> int:
    from ..agent.gateway_parts.io import read_pid
    from ..agent.gateway_parts.process_control import is_pid_alive
    from ..agent.gateway_parts.supervisor import read_supervisor_process_report
    from ..agent.io.sqlite_probe import require_plain_sqlite_files
    from ..agent.local_storage.maintenance import _fts_downgrade_receipt

    if args.prepare_fts_downgrade == "1117":
        result = _fts_downgrade_receipt("blocked", "FTS_DOWNGRADE_FLAT_LAYOUT_UNVERIFIED",
            "1117 使用平铺正文。先在离线副本逐条验证正文路径、摘要和引用，再由旧版读取验收。")
    elif (args.prepare_fts_downgrade != "1203" or args.source or args.reset
            or not all((args.workspace_root, args.target_fts_source, args.target_fts_python))):
        result = _fts_downgrade_receipt("blocked", "FTS_DOWNGRADE_ARGUMENTS_INVALID",
            "指定 --prepare-fts-downgrade 1203、--workspace-root、--target-fts-source 和 --target-fts-python，"
            "并移除 --reset 和 --source。")
    else:
        try:
            target_fingerprint = _fts_target_fingerprint(args.target_fts_source, args.target_fts_python)
            context = make_lightweight_cli_agent_context(args)
            paths = context.paths
            supervisor = read_supervisor_process_report(paths.supervisor_pid)
            pid = read_pid(paths.pid)
            if (supervisor.load_error or (supervisor.payload or {}).get("alive")
                    or is_pid_alive(pid) or (paths.pid.exists() and not pid)):
                result = _fts_downgrade_receipt("blocked", "FTS_DOWNGRADE_WRITERS_UNCONFIRMED",
                    "停止对应工作区的 Gateway 和监督进程，再确认所有外部 SQLite 写端均已停止。")
            else:
                db_path = context.runtime_paths["local_store_path"]
                require_plain_sqlite_files(db_path, beneath=db_path.parent)
                result = context.local_store.prepare_fts_downgrade_step(
                    target=args.prepare_fts_downgrade, target_schema_fingerprint=target_fingerprint,
                    expected_job_id=args.expected_fts_job,
                )
                result.update(target_commit=_FTS_DOWNGRADE_1203_COMMIT, target_schema_fingerprint=target_fingerprint)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            result = _fts_downgrade_receipt("blocked", "FTS_DOWNGRADE_PRECHECK_FAILED",
                "核对目标源码、解释器及工作区可访问，源码须为干净的指定版本。",
                error_type=type(exc).__name__, detail=str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    if result["ready"]:
        return 0
    return 75 if result["status"] == "retry" else 1


def _local_doctor_options(args) -> LocalDoctorOptions:
    return LocalDoctorOptions(
        repair=bool(args.repair),
        limit=int(args.limit or 0),
        json=bool(args.json),
    )


def _local_rebuild_options(args) -> LocalRebuildOptions:
    return LocalRebuildOptions(
        sources=set(args.source or ["memory", "gateway", "subagent", "fts"]),
        reset=bool(args.reset),
    )
