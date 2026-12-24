# LLM: 只按expected_turn_id与校验过的canonical终态收口；pending不生成执行身份，收口仍需持有该请求原锁。
# 模块用途: 让已失去目标回合的排队插话直接过期，不误开下一轮。
from __future__ import annotations

import time
from pathlib import Path

from ..runtime_errors import DataCorruptionError
from ..user_space import kept_files
from .io import (
    GatewayLockDeadlineExpired,
    gateway_record_exists,
    gateway_request_fingerprint,
    gateway_turn_transition,
    read_json_file_report,
)
from .owner_retention import gateway_terminal_exists
from .paths import GatewayPaths
from .response_renderer import read_gateway_terminal_envelope_report
from .standalone_sources import require_standalone_request


# LLM: 过期只属于写明了目标回合的插话。普通消息是不是已经有终态，领取时在同一把锁里核对（claim_request），这里不必再问一遍。
# 函数用途: 这条请求有没有写明要插进哪一轮。
def names_target_turn(request: dict) -> bool:
    metadata = request.get("metadata")
    return isinstance(metadata, dict) and metadata.get("expected_turn_id") not in (None, "")


# LLM: 只读且只处理从未执行的输入；目标必须同冻结owner和原会话，旧恢复责任交回原链，不借任意合法终态过期。
# 函数用途: 根据结构化目标终态生成过期响应；普通消息及未结束的目标返回None。
def queued_steer_expiry_response(paths: GatewayPaths, request: dict, *, blocking: bool = True) -> dict | None:
    if not names_target_turn(request) or _has_execution_responsibility(request):
        return None
    committed = _committed_expiry(paths, request, blocking=blocking)
    if committed is not None:
        return committed["terminal_response"]
    target = request["metadata"]["expected_turn_id"]
    if (not isinstance(target, str) or not target.strip() or target in {".", ".."}
            or any(char in target for char in ("/", "\\", "\x00"))):
        raise DataCorruptionError("invalid_expected_turn_id")
    target = target.strip()
    report = read_gateway_terminal_envelope_report(
        paths.terminal / f"{target}.json", request_id=target, include_sealed=True, blocking=blocking,
    )
    if report.lock_busy:
        raise GatewayLockDeadlineExpired("插话目标终态正在更新，本次未处理；稍后重试原插话。")
    if report.load_error is not None:
        raise DataCorruptionError("target_terminal_unreadable")
    if not report.payload:
        return None
    _require_same_scope(request, report.payload)
    response = report.payload["terminal_response"]
    status = response.get("status")
    if (report.payload.get("turn_phase") != "closed" or report.payload.get("status") != status
            or status not in {"done", "failed", "cancelled", "stopped", "interrupted", "work_pending"}):
        raise DataCorruptionError("target_terminal_state_conflict")
    if status in {"done", "failed", "work_pending"}:
        # 目标自行收口不是用户放弃：入口idle/closing、finish未见输入与拒收重排都已承诺下一轮，只有停止族过期。
        return None
    return {"id": request["id"], "ok": False, "status": "cancelled", "response": "",
            "error_code": "EXPIRED_TARGET_TURN", "expected_turn_id": target, "ended_at": time.time()}


# LLM: 供单进程准入在准入互斥之外只读预检（L02），占到会话名额后再复核一次；结束目标先于容量拒绝；读取不确定（含锁忙）保留pending，不伪造过期。
# 函数用途: 返回可供原准入报告消费的结构化预检结果。
def queued_steer_pre_acquire(paths: GatewayPaths, request: dict) -> str:
    try:
        return "expired_target_turn" if queued_steer_expiry_response(paths, request) else ""
    except (OSError, ValueError, DataCorruptionError):
        return "target_turn_unavailable"


# LLM: 调用方持当前pending的T；精确重读，不搬到processing、不造attempt或手拼canonical格式。
# 复用recovery的payload/commit叶，canonical先写成功再移除pending；提交失败保留原pending以便下次重试。
# 函数用途: 直接封存一条尚未执行的过期插话，返回唯一终态响应；扫描事实变更时不写。
def expire_queued_steer_locked(
    paths: GatewayPaths, path: Path, expected: dict, *, retain_inbox: bool = False, blocking: bool = True,
) -> dict | None:
    if path.parent != paths.inbox or str(expected.get("id") or "") != path.stem:
        raise DataCorruptionError("queued_steer_identity_conflict")
    read_options = {} if blocking else {"blocking": False}
    report = read_json_file_report(path, **read_options)
    if report.lock_busy:
        raise GatewayLockDeadlineExpired("插话队列记录正在更新，本次未处理；稍后重试原插话。")
    if report.load_error is not None:
        raise DataCorruptionError("queued_steer_unreadable")
    current = report.payload
    if not current or current != expected or gateway_record_exists(paths.processing / path.name):
        return None
    _require_never_started(current)
    from .input_delivery_service import require_gateway_prepared_identity

    require_gateway_prepared_identity(paths, current, **read_options)
    response = queued_steer_expiry_response(paths, current, **read_options)
    if response is None:
        return None
    from .recovery import _commit_gateway_terminal_request, _terminal_gateway_request_payload

    terminal = read_gateway_terminal_envelope_report(paths.terminal / path.name, request_id=path.stem, **read_options)
    if terminal.lock_busy:
        raise GatewayLockDeadlineExpired("插话终态正在更新，本次未处理；稍后再查同一请求。")
    if terminal.load_error is not None:
        raise DataCorruptionError("queued_steer_terminal_conflict")
    if terminal.payload:
        previous = terminal.payload["terminal_response"]
        if previous.get("error_code") != "EXPIRED_TARGET_TURN" or previous.get("expected_turn_id") != response["expected_turn_id"]:
            raise DataCorruptionError("queued_steer_terminal_conflict")
        response = previous
    payload = _terminal_gateway_request_payload(path.stem, current, response)
    _commit_gateway_terminal_request(paths, paths.terminal / path.name if retain_inbox else path,
                                     paths.failed, path.stem, payload)
    return response


# LLM: 只补从未执行的同名输入与展示；不冒充processing源，不跨目标T，不把None Store当输入空账。
# 函数用途: 在原请求锁内补投影，全部成功之后才退休原inbox。
def project_expired_steer(paths: GatewayPaths, request_id: str) -> bool:
    from . import input_delivery_service as inputs
    from .recovery import _commit_gateway_terminal_request, _project_recovered_terminal_response
    from .request_active_index import forget_finished_active_request

    with gateway_turn_transition(paths, request_id):
        path = paths.inbox / (request_id + ".json")
        current = read_json_file_report(path)
        if current.load_error is not None:
            raise DataCorruptionError("queued_steer_unreadable")
        terminal = read_gateway_terminal_envelope_report(paths.terminal / path.name, request_id=request_id)
        if terminal.load_error is not None or not terminal.payload:
            raise DataCorruptionError("queued_steer_terminal_unavailable")
        payload = current.payload or terminal.payload
        canonical = _committed_expiry(paths, payload)
        if canonical is None or gateway_record_exists(paths.processing / path.name):
            raise DataCorruptionError("queued_steer_terminal_conflict")
        _require_never_started(payload)
        inputs.require_gateway_prepared_identity(paths, payload)
        inputs.require_gateway_prepared_identity(paths, canonical)
        _commit_gateway_terminal_request(paths, paths.terminal / path.name, paths.failed, request_id, canonical)
        summary = {"errors": 0}
        related = inputs._turn_input_request_ids(paths, request_id, summary)
        receipt = inputs.read_gateway_input_receipt(paths, request_id)
        settled = not related and not summary["errors"]
        if receipt is not None:
            if receipt.state == "queued" and (not receipt.target_turn_id
                    or _queued_receipt_target_ended(paths, receipt, canonical)):
                # 从未执行的运输不能证明消息消费；复用原terminal_unknown，不新增输入状态或伪造consumed。
                inputs._write_terminal_unknown(paths, receipt, None)
            elif receipt.state not in {"consumed", "terminal_unknown"} or receipt.reconcile_error:
                settled = False
        _project_recovered_terminal_response(paths, request_id, settled)
        if settled and current.payload:
            if kept_files.active_ref(path) is not None:
                kept_files.remove(path)
            else:
                path.unlink()
            forget_finished_active_request(paths.inbox, path.name)  # B5A：与终态提交路径一样摘掉已结束成员。
        return settled


def _queued_receipt_target_ended(paths, receipt, canonical):
    """已排队的绑定输入只按原目标终态过期；不推断 pending/未知输入已结算。"""
    target = receipt.target_turn_id
    expected = canonical['terminal_response'].get('expected_turn_id')
    if (not isinstance(target, str) or not target or target != expected
            or target in {'.', '..'} or any(char in target for char in ('/', '\\', '\x00'))):
        return False
    if (gateway_record_exists(paths.processing / (target + '.json'))
            or gateway_record_exists(paths.inbox / (target + '.json'))):
        return False
    report = read_gateway_terminal_envelope_report(paths.terminal / (target + '.json'),
        request_id=target, include_sealed=True)
    if report.load_error is not None or not report.payload:
        return False
    _require_same_scope(receipt.prepared_request, report.payload)
    response = report.payload['terminal_response']
    return (report.payload.get('turn_phase') == 'closed'
            and report.payload.get('status') == response.get('status')
            and response.get('status') in {'done', 'failed', 'cancelled', 'stopped', 'interrupted', 'work_pending'})


# LLM: 指纹不含顶层宿主owner/owner_id/route，须额外精确核对；canonical补交不依赖旧目标重查。
# 函数用途: 识别当前pending是否已经以过期原因封存。
def _committed_expiry(paths, request, *, blocking: bool = True):
    request_id = str(request.get("id") or "")
    report = read_gateway_terminal_envelope_report(
        paths.terminal / (request_id + ".json"), request_id=request_id, blocking=blocking,
    )
    if report.lock_busy:
        raise GatewayLockDeadlineExpired("插话终态正在更新，本次未处理；稍后再查同一请求。")
    if report.load_error is not None:
        raise DataCorruptionError("queued_steer_terminal_unreadable")
    if not report.payload:
        return None
    canonical = report.payload
    response = canonical["terminal_response"]
    metadata = request.get("metadata")
    if (canonical.get("turn_phase") != "closed" or canonical.get("status") != "cancelled"
            or response.get("status") != "cancelled" or response.get("error_code") != "EXPIRED_TARGET_TURN"
            or not isinstance(metadata, dict) or not metadata.get("expected_turn_id")
            or response.get("expected_turn_id") != metadata["expected_turn_id"]
            or gateway_request_fingerprint(canonical, request_id) != gateway_request_fingerprint(request, request_id)):
        raise DataCorruptionError("queued_steer_terminal_conflict")
    _require_same_scope(request, canonical)
    return canonical


# LLM: inbox不是未执行证明；恢复识别复用原现代/legacy合同，存在原claim/attempt/恢复责任时保留原链。
# 函数用途: 识别应交回原执行恢复链的请求。
def _has_execution_responsibility(payload):
    from .request_binding import gateway_request_is_active_turn_recovery, gateway_runtime_authority

    return bool(any(payload.get(key) for key in ("execution_attempt_id", "lease_epoch", "conversation_claim",
            "queue_transport_source", "active_turn_recovery", "runtime_authority"))
            or gateway_request_is_active_turn_recovery(payload, str(payload.get("id") or ""))
            or gateway_runtime_authority(payload, str(payload.get("id") or "")))


# LLM: 提交时复核和预检同源；只有从未执行的输入可走过期adapter。
# 函数用途: 禁止排队收口覆盖原执行恢复责任。
def _require_never_started(payload):
    require_standalone_request(payload)
    if _has_execution_responsibility(payload):
        raise DataCorruptionError("queued_steer_has_execution_responsibility")


# LLM: 复用宿主冻结owner及原会话提取口，不从正文重推归属；缺身份和跨owner/会话均失败关闭。
# 函数用途: 防止用别人的终态过期本请求，或拿异主canonical删除当前inbox。
def _require_same_scope(request, other):
    from .request_owner_binding import frozen_request_owner
    from .request_worker import request_conversation_parts

    require_standalone_request(request)
    require_standalone_request(other)
    owner = frozen_request_owner(request)
    conversation = request_conversation_parts(request)
    if (owner is None or owner != frozen_request_owner(other)
            or not isinstance(request.get("owner_id"), str) or not request["owner_id"]
            or request["owner_id"] != other.get("owner_id")
            or not conversation or conversation != request_conversation_parts(other)):
        raise DataCorruptionError("queued_steer_scope_conflict")


# LLM: 早于ordinary准入检查；只补已提交canonical，原提交器RuntimeError冲突同样保留inbox及冲突投影，不中断扫描。
# 函数用途: 在下一次派发扫描中偿还过期请求的崩溃补交责任。
def resume_expired_steer(paths: GatewayPaths, path: Path) -> str | None:
    try:
        # 终态未知交原 blocked 分支，不退回 ordinary 准入重新派发。
        if not gateway_terminal_exists(paths, path.name):
            return None
        current = read_json_file_report(path)
        if current.load_error is not None or not current.payload:
            return "blocked"
        if _committed_expiry(paths, current.payload) is None:
            return None
        settled = project_expired_steer(paths, path.stem)
        return "expired" if settled else "blocked"
    except (OSError, ValueError, RuntimeError, DataCorruptionError):
        return "blocked"
