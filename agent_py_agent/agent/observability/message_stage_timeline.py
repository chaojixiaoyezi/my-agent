"""Read-only end-to-end stage timeline for one gateway request (S9)."""
# 模块用途: 按请求编号只读拼接平台创建、适配器入站、网关受理、排队、owner就绪、会话车道、回合、每轮模型、
#   托管工具与投递时间点，输出单条有序时间线和阶段耗时；任何来源缺失只记入coverage，不猜值。
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path

from ..adapter.ingress import gateway_ingress_id
from ..common.nofollow_fs import open_readonly_file_beneath, read_bytes_beneath
from ..local_storage.owner_read_index import (
    _OWNER_INDEX_MAX_DOCUMENT_BYTES,
    _OWNER_INDEX_MAX_ROW_BYTES,
)
from .task_call_retention import read_packed_round_timeline
from .task_rounds import _parts, _segment_parts, _snapshot, _validate_frame, add_timeline_round
from .telemetry_ledger import TASK_CALL_SCHEMA, TELEMETRY_TOTAL_MAX_BYTES, _path
from .waiting_rounds import still_waiting, take_before_reading

# 与任务遥测文件名同一白名单：请求编号直接参与文件名，禁止路径分隔与特殊段。
_request_id_pattern = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_owner_segment_pattern = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@+-]{0,199}$")
_request_states = ("processing", "pending", "done", "failed", "terminal")
# 固定流水线次序；回合内的模型轮次与托管工具共用一档，按各自时间交错。
_stage_rank = {"provider_created": 0, "adapter_received": 1, "gateway_accepted": 2, "dispatched": 3,
               "owner_agent_ready": 4, "lane_wait_started": 5, "lane_acquired": 6, "turn_started": 7,
               "model_call_started": 8, "first_token": 8, "model_call_finished": 8, "tool_claimed": 8,
               "tool_settled": 8, "turn_finished": 9, "delivery_started": 10, "delivery_sent": 11}
_round_ms_fields = ("request_prepare_ms", "pre_call_housekeeping_ms", "supervision_sweep_ms", "context_assembly_ms",
                    "inter_round_gap_ms", "first_token_wait_ms", "duration_ms")
# 仅需概要时允许读取的旧版用量阶段账本的字节上限。
_LEGACY_SUMMARY_MAX_BYTES = 1024 * 1024
# 读取运行时消息阶段概要可占用的时间预算。
_RUNTIME_SUMMARY_BUDGET_SECONDS = 0.050
# 合包轮次概要只在此预算内核验索引与段水位。
_ROUND_SUMMARY_BUDGET_SECONDS = 0.050


# LLM: 只接受有限正数时间；布尔、字符串、NaN、负数一律视为缺失。
# 函数用途: 把可选时间戳规范为秒级浮点或None。
def _instant(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) and value > 0 else None


# LLM: 只接受有限非负数耗时；其它类型视为缺失，不补零。
# 函数用途: 把可选毫秒耗时规范为一位小数或None。
def _millis(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        return None
    return round(float(value), 1)


# LLM: 渲染本机时区毫秒ISO-8601，仅用于人读；计算一律用原浮点。
# 函数用途: 把Unix秒转成可读时间字符串。
def _iso(at: float) -> str:
    return datetime.fromtimestamp(at).astimezone().isoformat(timespec="milliseconds")


# LLM: 读失败、非对象或解析失败都返回None，由调用方记coverage；不跟随异常回显路径。
# 函数用途: 尽力读取一个JSON对象文件。
def _read_object(path: Path) -> dict | None:
    from ..adapter.ingress_index import refresh_gateway_kept_db_identity
    from ..user_space import kept_files

    try:
        ref = kept_files.resolve_kept_path(path)
        if ref is not None:
            if ref.family.scope == "gateway":
                refresh_gateway_kept_db_identity(ref.root)
            if kept_files.is_family_marked(ref.root, ref.family):
                with kept_files._borrow_read_connection(ref.root, ref.family.scope, writable_hint=False) as conn:
                    row = conn.execute(
                        "SELECT body FROM kept_files WHERE family=? AND key=?",
                        (ref.family.name, ref.key),
                    ).fetchone()
                if row is None:
                    return None
                data = json.loads(ref.family.plain(row[0]).decode("utf-8"))
                return data if isinstance(data, dict) else None
        text = path.read_text(encoding="utf-8")
        data = json.loads(text)
    except (OSError, sqlite3.Error, ValueError, UnicodeDecodeError):  # absent: missing or unreadable stage record is recorded in coverage
        return None
    return data if isinstance(data, dict) else None


# LLM: 按网关已知状态目录依次找同名请求，返回第一份身份一致的记录；不扫描目录。
# 函数用途: 定位一条网关请求记录及其所在状态。
def find_request_record(gateway_root: Path, request_id: str) -> tuple[dict | None, str]:
    if not _request_id_pattern.match(str(request_id or "")):
        return None, ""
    for state in _request_states:
        record = _read_object(Path(gateway_root) / "requests" / state / f"{request_id}.json")
        if record is not None and str(record.get("id") or record.get("request_id") or "") == request_id:
            return record, state
    return None, ""


# LLM: owner编号只允许相对的安全段路径；含..、绝对路径或异常字符一律拒绝，防止拼出owners目录外路径。
# 函数用途: 由请求记录得出执行owner的家目录。
def _request_owner_id(request: dict) -> str:
    dispatch = request.get("host_im_dispatch.v1")
    owner = str((dispatch.get("owner_id") if isinstance(dispatch, dict) else "") or request.get("owner_id") or "").strip()
    return owner


def request_owner_home(owners_dir: Path, request: dict) -> Path | None:
    owner = _request_owner_id(request)
    segments = owner.split("/") if owner else []
    if not segments or not all(_owner_segment_pattern.match(segment) for segment in segments):
        return None
    return Path(owners_dir).joinpath(*segments)


# LLM: 入站记录名由通道+平台消息编号确定性算出；timestamp是平台创建时间（平台时钟），created_at是适配器落盘时间（本机时钟）。
# 函数用途: 读出一条请求对应的平台创建与适配器接收时间。
def ingress_times(gateway_root: Path, request: dict) -> dict:
    metadata = request.get("metadata") if isinstance(request.get("metadata"), dict) else {}
    channel = str(metadata.get("channel") or metadata.get("adapter") or "").strip()
    message_id = str(metadata.get("message_id") or "").strip()
    if not channel or not message_id:
        return {}
    record = _read_object(Path(gateway_root) / "channel-delivery" / "ingress" / "records"
                          / f"{gateway_ingress_id(channel, message_id)}.json")
    if record is None or str(record.get("provider_message_id") or "") != message_id:
        return {}
    times = {"provider_created_at": _instant(record.get("timestamp")), "adapter_received_at": _instant(record.get("created_at"))}
    return {key: value for key, value in times.items() if value is not None}


# LLM: 投递回执名是请求编号的sha256；只认request_id一致的那一份，不扫描sent目录。
# 函数用途: 读出最终回复的投递开始与送达时间。
def delivery_times(gateway_root: Path, request_id: str) -> dict:
    name = hashlib.sha256(request_id.encode("utf-8")).hexdigest()
    record = _read_object(Path(gateway_root) / "channel-delivery" / "sent" / f"{name}.json")
    if record is None or str(record.get("request_id") or "") != request_id:
        return {}
    times = {"delivery_started_at": _instant(record.get("dispatch_started_at")),
             "delivery_sent_at": _instant(record.get("sent_at")) or _instant(record.get("dispatch_completed_at"))}
    return {key: value for key, value in times.items() if value is not None}


# 函数用途: 已经成段的轮次，加上只看不写的命令收不了、还排在本人库里的那几轮。
def _round_source(owner_home, request_id, *, summary_only, owner_id=""):
    if not _request_id_pattern.fullmatch(request_id):
        return [], {}, "missing"
    if summary_only:
        stored = _stored_rounds(owner_home, request_id, summary_only=True, owner_id=owner_id)
    waiting_coverage = ""
    try:
        waiting = still_waiting(Path(owner_home), request_id)
    except (OSError, sqlite3.Error):
        waiting, waiting_coverage = [], "partial:rounds_still_waiting"
    rows, summary, coverage = stored if summary_only else _stored_rounds(
        owner_home, request_id, summary_only=False, owner_id=owner_id)
    if waiting_coverage:
        return rows, summary, coverage if coverage not in ("", "missing") else waiting_coverage
    if not waiting:
        return rows, summary, coverage
    rows, summary = list(rows), dict(summary)
    seen = {row["round_id"] for _, row in rows if isinstance(row.get("round_id"), str) and row["round_id"]}
    for data in waiting:
        if isinstance(data.get("round_id"), str) and data["round_id"] in seen:
            continue
        add_timeline_round(summary, data)
        if not summary_only and _instant(data.get("started_at")) is not None:
            rows.append((summary["model_rounds"], data))
    return rows, summary, "" if coverage == "missing" else coverage


def _stored_rounds(owner_home, request_id, *, summary_only, owner_id=""):
    """优先读取已选中的合包版本，松散格式沿原 manifest 和水位读取。"""
    if not _request_id_pattern.fullmatch(request_id):
        return [], {}, "missing"
    limit = _LEGACY_SUMMARY_MAX_BYTES if summary_only else TELEMETRY_TOTAL_MAX_BYTES
    packed_unavailable = False
    try:
        take_before_reading(Path(owner_home))
        packed = read_packed_round_timeline(
            owner_home, request_id, owner_id=owner_id, summary_only=summary_only, max_bytes=limit,
            deadline=time.monotonic() + _ROUND_SUMMARY_BUDGET_SECONDS,
        )
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, RecursionError):
        packed_unavailable = True
    else:
        if packed is not None:
            rows, summary, coverage = packed
            return [(seq, row) for seq, row in rows if _instant(row.get("started_at")) is not None], summary, coverage
    active = _parts(request_id)
    try:
        raw = read_bytes_beneath(owner_home, _path(request_id), max_bytes=_OWNER_INDEX_MAX_DOCUMENT_BYTES)
        manifest = json.loads(raw) if raw is not None else None
        if manifest is not None and (manifest.get("schema") != TASK_CALL_SCHEMA
                                     or manifest.get("task_id") != request_id):
            return [], {}, "partial:manifest_identity"
        reference = manifest.get("_rounds") if manifest is not None else None
        if reference and reference.get("retired"):
            return [], {}, "partial:rounds_retired"
        segments = reference.get("segments", []) if reference else []
        sources = [(_segment_parts(request_id, segment["generation"]), segment) for segment in segments]
    except (OSError, ValueError, AttributeError, TypeError, KeyError):
        return [], {}, "partial:manifest_invalid"
    sources.append((active, reference))

    if summary_only and reference and isinstance(reference.get("timeline"), dict):
        partial = ""
        for source, expected in sources:
            try:
                if _snapshot(owner_home, request_id, source) != (expected["generation"], expected["stamp"]):
                    partial = "partial:segment_changed"
            except (OSError, ValueError, TypeError, KeyError):
                partial = "partial:segment_missing_or_invalid"
        if reference.get("capacity_limited") and not partial:
            partial = "partial:rounds_capacity_limited"
        return [], reference["timeline"], partial

    rows, summary, previous, consumed = [], {}, 0, 0
    partial = ""
    for parts, expected in sources:
        try:
            descriptor = open_readonly_file_beneath(owner_home, parts)
            with os.fdopen(descriptor, "rb") as stream:
                generation = expected["generation"] if expected else None
                while (line := stream.readline(min(limit - consumed, _OWNER_INDEX_MAX_ROW_BYTES) + 1)):
                    consumed += len(line)
                    if consumed > limit:
                        return rows, summary, "partial:rounds_read_budget"
                    if len(line) > _OWNER_INDEX_MAX_ROW_BYTES:
                        partial = partial or "partial:round_frame_too_large"
                        break
                    try:
                        frame = json.loads(line)
                        if expected:
                            _validate_frame(frame)
                        sequence, row = frame["sequence"], frame["row"]
                        if type(sequence) is not int or (sequence and not isinstance(row, dict)):
                            raise ValueError("invalid round frame")
                        if expected and (frame["generation"] != generation or not line.endswith(b"\n")):
                            raise ValueError("round generation or commit boundary")
                    except (ValueError, TypeError, KeyError):
                        if expected:
                            partial = partial or "partial:segment_invalid"
                        continue
                    if sequence <= 0:
                        continue
                    if expected and sequence != previous + 1:
                        partial = partial or "partial:round_sequence_gap"
                        if sequence <= previous:
                            continue
                    previous = sequence
                    add_timeline_round(summary, row)
                    if not summary_only and _instant(row.get("started_at")) is not None:
                        rows.append((sequence, row))
                if expected:
                    result = os.fstat(stream.fileno())
                    stamp = [result.st_dev, result.st_ino, result.st_size, result.st_mtime_ns, result.st_ctime_ns]
                    if stamp != expected["stamp"]:
                        partial = partial or "partial:segment_changed"
        except FileNotFoundError:
            partial = partial or ("partial:segment_missing" if expected else "missing")
        except (OSError, ValueError, TypeError, KeyError):
            partial = partial or "partial:segment_invalid"
    if reference and (previous != reference.get("count") or reference.get("capacity_limited")) and not partial:
        partial = "partial:round_watermark"
    if packed_unavailable and partial == "missing" and not summary:
        partial = "partial:rounds_source_missing_or_invalid"
    return rows, summary, partial or ("" if summary else "missing")


_TOOL_QUERY = (
    " FROM task_runs tr JOIN agent_runs ar ON ar.task_run_id = tr.task_run_id "
    "JOIN tool_operations op ON op.agent_run_id = ar.agent_run_id WHERE tr.task_id=?"
)


def _runtime_summary(conn, request_id):
    # SQLite 聚合只返回一行，摘要不会把每个历史操作排序并转成 Python 对象。
    count, seconds = conn.execute(
        "SELECT count(*), coalesce(sum(CASE WHEN op.created_at>0 AND op.settled_at>0 "
        "AND op.settled_at>op.created_at THEN op.settled_at-op.created_at ELSE 0 END),0)" + _TOOL_QUERY,
        (request_id,)).fetchone()
    first = conn.execute(
        "SELECT created_at FROM task_runs WHERE task_id=? ORDER BY created_at, task_run_id LIMIT 1",
        (request_id,)).fetchone()
    last = conn.execute(
        "SELECT closed_at FROM task_runs WHERE task_id=? ORDER BY created_at DESC, task_run_id DESC LIMIT 1",
        (request_id,)).fetchone()
    runs = [{"created_at": first[0]}, {"closed_at": last[0]}] if first and last else []
    return runs, {"count": count, "seconds": seconds}


# LLM: 只读打开owner的runtime.db（零等待），按task_id=request_id连到回合与托管工具；打不开只记缺失原因类型。
# 函数用途: 读取请求对应的回合记录和托管工具操作时间。
def runtime_rows(owner_home: Path, request_id: str, *, summary_only: bool = False) -> tuple[list[dict], list[dict] | dict, str]:
    from ..io.readonly_sqlite import readonly_sqlite_connection

    database = Path(owner_home) / "runtime.db"
    if not database.is_file():
        return [], [], "runtime_db_missing"
    try:
        with readonly_sqlite_connection(database, timeout=0.0, require_private_directory=False) as conn:
            conn.execute("BEGIN")
            if summary_only:
                deadline = time.monotonic() + _RUNTIME_SUMMARY_BUDGET_SECONDS
                conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
                runs, totals = _runtime_summary(conn, request_id)
                return runs, totals, ""
            runs = [dict(zip(("status", "created_at", "closed_at"), row)) for row in conn.execute(
                "SELECT status, created_at, closed_at FROM task_runs WHERE task_id=? ORDER BY created_at", (request_id,))]
            operations = [dict(zip(("operation_id", "agent_run_id", "operation_type", "status", "created_at", "handler_started_at", "settled_at"), row))
                          for row in conn.execute(
                "SELECT op.operation_id, op.agent_run_id, op.operation_type, op.status, op.created_at, op.handler_started_at, op.settled_at "
                + _TOOL_QUERY + " ORDER BY op.created_at, op.operation_id", (request_id,))]
    except (OSError, ValueError, sqlite3.Error) as error:
        if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
            return [], [], "partial:runtime_summary_budget"
        return [], [], f"runtime_db_unavailable:{type(error).__name__}"
    return runs, operations, ""


# LLM: 纯函数；先按固定流水线档位、同档按时间排序；偏移以本机时钟的首个点为原点，跨时钟负差原样保留。
# 函数用途: 把时间点列表整理成有序时间线。
def _ordered(points: list[tuple[str, float, dict]]) -> tuple[list[dict], str]:
    ordered = [point for _, point in sorted(enumerate(points), key=lambda item: (_stage_rank[item[1][0]], item[1][1], item[0]))]
    local = [point for point in ordered if point[0] != "provider_created"]
    origin_stage, origin = (local or ordered or [("", 0.0, {})])[0][:2]
    previous = None
    stages = []
    for stage, at, extra in ordered:
        stages.append({"stage": stage, "at": at, "at_iso": _iso(at), "offset_ms": round((at - origin) * 1000.0, 1),
                       "since_previous_ms": None if previous is None else round((at - previous) * 1000.0, 1), **extra})
        previous = at
    return stages, origin_stage


# LLM: 两端都有才计算，缺任一端返回None。
# 函数用途: 计算两个时间点间的毫秒差。
def _span(start: float | None, end: float | None) -> float | None:
    return round((end - start) * 1000.0, 1) if start is not None and end is not None else None


# LLM: 只读，不写任何文件；请求编号先过白名单，任何来源缺失写入coverage，缺失值不补零；
#   平台创建时间来自平台时钟，若早于本机接收出现负差，只报告skew并改用本机原点计算端到端。
# 函数用途: 组装一条请求从平台创建到回复送达的阶段时间线与汇总耗时。
def message_stage_timeline(*, gateway_root: Path, request_id: str, owners_dir: Path | None = None,
                           owner_home: Path | None = None, summary_only: bool = False) -> dict:
    request_id = str(request_id or "").strip()
    if not _request_id_pattern.match(request_id):
        return {"request_id": "", "ok": False, "error_code": "REQUEST_ID_INVALID"}
    request, state = find_request_record(Path(gateway_root), request_id)
    if request is None:
        return {"request_id": request_id, "ok": False, "error_code": "REQUEST_NOT_FOUND"}
    coverage: dict[str, str] = {}
    timing = request.get("request_stage_timing") if isinstance(request.get("request_stage_timing"), dict) else {}
    ingress = ingress_times(Path(gateway_root), request)
    for key in ("provider_created_at", "adapter_received_at"):
        # 入站记录已清理时，用派发时抄进请求记录的同源时间。
        if key not in ingress and _instant(timing.get(key)) is not None:
            ingress[key] = _instant(timing.get(key))
    if not ingress:
        coverage["ingress"] = "missing"
    delivery = delivery_times(Path(gateway_root), request_id)
    if not delivery:
        coverage["delivery"] = "missing"
    home = owner_home or (request_owner_home(Path(owners_dir), request) if owners_dir is not None else None)
    rows: list[tuple[int, dict]] = []
    rounds_summary: dict = {}
    runs: list[dict] = []
    operations: list[dict] | dict = []
    if home is None:
        coverage["owner"] = "unresolved"
    else:
        rows, rounds_summary, round_coverage = _round_source(
            home, request_id, summary_only=summary_only, owner_id=_request_owner_id(request),
        )
        if round_coverage:
            coverage["rounds"] = round_coverage
        runs, operations, runtime_error = runtime_rows(home, request_id, summary_only=summary_only)
        if runtime_error:
            coverage["runtime_db"] = runtime_error
        elif not runs:
            coverage["task_run"] = "missing"
    points: list[tuple[str, float, dict]] = []
    for stage, key in (("provider_created", "provider_created_at"), ("adapter_received", "adapter_received_at")):
        if key in ingress:
            points.append((stage, ingress[key], {}))
    accepted = _instant(timing.get("accepted_at")) or _instant(request.get("submitted_at")) or _instant(request.get("created_at"))
    if accepted is not None:
        points.append(("gateway_accepted", accepted, {}))
    for stage, key in (("dispatched", "dispatched_at"), ("owner_agent_ready", "owner_agent_ready_at"),
                       ("lane_wait_started", "lock_wait_started_at"), ("lane_acquired", "lock_acquired_at")):
        at = _instant(timing.get(key))
        if at is not None:
            points.append((stage, at, {}))
    turn_started = _instant(runs[0].get("created_at")) if runs else None
    if turn_started is not None:
        points.append(("turn_started", turn_started, {}))
    for index, row in rows:
        started = _instant(row.get("started_at"))
        identity = {"round": index}
        for source, target in (("round_id", "model_call_id"), ("run_id", "run_id")):
            if isinstance(row.get(source), str) and row[source]:
                identity[target] = row[source]
        extra = {**identity, "model": str(row.get("model") or "")}
        extra.update({key: value for key in _round_ms_fields if (value := _millis(row.get(key))) is not None})
        stages_ms = row.get("stages_ms") if isinstance(row.get("stages_ms"), dict) else {}
        sub = {str(key): value for key, raw in stages_ms.items() if (value := _millis(raw)) is not None}
        if sub:
            extra["stages_ms"] = sub
        points.append(("model_call_started", started, extra))
        if "first_token_wait_ms" in extra:
            to_token = sub.get("backend_dispatch_wait_ms", 0.0) + extra["first_token_wait_ms"]
            points.append(("first_token", started + to_token / 1000.0, dict(identity)))
        if "duration_ms" in extra:
            points.append(("model_call_finished", started + extra["duration_ms"] / 1000.0, dict(identity)))
    if isinstance(operations, dict):
        tool_count, tool_seconds = operations["count"], operations["seconds"]
        operations = []
    else:
        tool_count, tool_seconds = len(operations), 0.0
    for operation in operations:
        created, settled = _instant(operation.get("created_at")), _instant(operation.get("settled_at"))
        extra = {"tool": str(operation.get("operation_type") or ""), "status": str(operation.get("status") or ""),
                 "operation_id": operation["operation_id"], "agent_run_id": operation["agent_run_id"]}
        handler_started = _instant(operation.get("handler_started_at"))
        if handler_started is not None:
            extra["handler_started_at"] = handler_started
        if created is not None:
            points.append(("tool_claimed", created, extra))
        if settled is not None:
            points.append(("tool_settled", settled, dict(extra)))
            if created is not None:
                tool_seconds += max(0.0, settled - created)
    turn_finished = (_instant(runs[-1].get("closed_at")) if runs else None) or _instant(request.get("completed_at"))
    if turn_finished is not None:
        points.append(("turn_finished", turn_finished, {}))
    for stage, key in (("delivery_started", "delivery_started_at"), ("delivery_sent", "delivery_sent_at")):
        if key in delivery:
            points.append((stage, delivery[key], {}))
    provider_to_adapter = _span(ingress.get("provider_created_at"), ingress.get("adapter_received_at"))
    warnings = ["provider_clock_ahead_of_host"] if provider_to_adapter is not None and provider_to_adapter < 0 else []
    origin_key = ("provider_created_at" if provider_to_adapter is not None and provider_to_adapter >= 0
                  else "adapter_received_at" if "adapter_received_at" in ingress else "")
    start = ingress.get(origin_key) if origin_key else accepted
    first_model = _instant(rounds_summary.get("first_started_at"))
    round_values_known = bool(rounds_summary) or ("rounds" not in coverage and home is not None)
    tool_values_known = "runtime_db" not in coverage and home is not None
    summary = {
        "provider_to_adapter_ms": provider_to_adapter,
        "adapter_to_gateway_ms": _span(ingress.get("adapter_received_at"), accepted),
        "queue_wait_ms": _millis(timing.get("queue_wait_ms")), "agent_init_ms": _millis(timing.get("agent_init_ms")),
        "lane_wait_ms": _millis(timing.get("lock_wait_ms")),
        "accepted_to_turn_start_ms": _span(accepted, turn_started),
        "turn_start_to_first_model_ms": _span(turn_started, first_model),
        "model_rounds": rounds_summary.get("model_rounds", 0) if round_values_known else None,
        "model_total_ms": round(rounds_summary.get("model_total_ms", 0.0), 1) if round_values_known else None,
        "context_assembly_total_ms": round(rounds_summary.get("context_assembly_total_ms", 0.0), 1) if round_values_known else None,
        "managed_tool_count": tool_count if tool_values_known else None,
        "managed_tool_total_ms": round(tool_seconds * 1000.0, 1) if tool_values_known else None,
        "turn_ms": _span(turn_started, turn_finished),
        "finish_to_delivery_ms": _span(turn_finished, delivery.get("delivery_sent_at")),
        "end_to_end_ms": _span(start, delivery.get("delivery_sent_at") or turn_finished),
        "end_to_end_origin": (origin_key[:-3] if origin_key else "gateway_accepted") if start is not None else None,
    }
    stages, origin_stage = ([], "") if summary_only else _ordered(points)
    return {"request_id": request_id, "ok": True, "request_state": state, "origin_stage": origin_stage,
            "summary": {key: value for key, value in summary.items() if value is not None},
            "stages": stages, "coverage": coverage, "warnings": warnings}


__all__ = ["delivery_times", "find_request_record", "ingress_times", "message_stage_timeline",
           "request_owner_home", "runtime_rows"]
