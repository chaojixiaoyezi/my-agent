"""固化脚本最小公民工具：仅暴露 find、view、save、run、delete 五个动作。"""
from __future__ import annotations

import contextlib
import inspect
import json
import math
from contextlib import nullcontext
from copy import copy as _shallow_copy
from dataclasses import asdict, dataclass, fields, is_dataclass, replace
from pathlib import Path
from typing import Any

from ..assets import AssetPostCommitReadbackError, safe_asset_id
from ..assets.asset_dependents import (
    AssetActionError,
    change_approval_error,
    model_metadata,
    monitor_content_update_note,
    unattended_run,
)
from ..assets.asset_description import (
    DESCRIPTION_KEY,
    AssetDescriptionError,
    description_view,
)
from ..assets.description_scope import (
    description_scope,
    read_description_block,
    read_description_blocks,
)
from ..assets.descriptor import (
    AssetDescriptor,
    asset_descriptor_from_definition,
    clean_json,
    execution_definition_ref,
)
from ..assets.lookup import asset_page
from ..assets.revision_history import delete_draft, read_script_repair, save_script_repair
from ..assets.script_effects import (
    SCRIPT_EFFECTS_KEY,
    SCRIPT_SAVE_EFFECTS,
    script_effects,
)
from ..assets.script_store import ScriptStore, _logic_ref, script_logic_changed
from ..common.cancellation import ToolCancelled
from ..common.json_io import locked_json_path
from .input_schema import validate_tool_input
from .models import (
    ApprovalPolicy,
    BaseTool,
    EffectResolverPolicy,
    IdempotencyPolicy,
    ResourceScopePolicy,
    ToolHandlerOutcome,
    ToolModelHints,
    ToolRuntimePolicy,
)
from .tool_spec import _spec

_SCRIPTS_READ_ACTIONS = ("find", "view")
_SCRIPTS_DANGEROUS_ACTIONS = ("run", "delete")

_OFFLINE_TRIAL_HINT = (
    '写入或发送的脚本用 run 传 test_mode="offline" 和测试 inputs。'
    '离线试跑只写临时目录，不联网、不用凭据或数据源、不投递。正式运行省略 test_mode。'
)

_SCRIPTS_DESCRIPTION = (
    "保存、查找、查看、运行和删除固定脚本。"
    "长期要做、不用动脑子的活（如定时拉取数据、巡检状态、核对账目）保存为固定脚本重复使用；修改脚本直接再次 save 覆盖。\n"
    "- 工作流已去掉，不能直接运行。用户点名旧工作流时，先用 find 按原名或 ID 只读查步骤，不用翻文件；\n"
    "- 只查这个名字或 ID 用 find(query=全名或ID, exact=true)，已知 ID 看代码直接 view。确认没有就只答不存在，不列近似项。\n"
    '- 写新脚本前用 find(query=用途) 搜索。save 保存代码必填 effects。只读脚本直接 run 试跑，写入或发送的脚本用 test_mode="offline" 试跑。\n'
    "- 监控脚本修复只在用户回复后决定。先 view 查 pending_repairs，核对监控和轮次，再用 save 的 repair 处理，不要重写代码。\n"
    "- 用卡时从 agent_py_agent.runtime_sdk 导入 credential_request(target, method, path_or_url)，Shell 用 python3 -m agent_py_agent.cred_http 传相同三项。\n"
    "- 脚本出错时必须在 stderr 写清失败项、失败在哪一步及原因，并以非零状态退出；\n"
    "- 结果不完整或被截断一律算出错；\n"
    "- 没有需要汇报的内容时什么都不要打印（供监控静默跳过）。"
)


# 只有保存和删除需要串行修改同一用户的脚本定义。
def _dispatch(tool, params, *, context=None):
    from ..workflows.datasource_runtime import _ASSET_IM_NOTIFIER, bind_asset_im_notifier

    notifier = getattr(tool, "im_notifier", None)
    ctx = (
        bind_asset_im_notifier(tool.owner_home, notifier)
        if callable(notifier) and _ASSET_IM_NOTIFIER.get() is None
        else nullcontext()
    )
    action = params["action"]
    dispatch_kwargs = {"context": context} if context is not None and action == "run" else {}
    with ctx:
        if action in _SCRIPTS_READ_ACTIONS or action == "run":
            return tool._dispatch(params, **dispatch_kwargs)
        tool.owner_home.mkdir(parents=True, exist_ok=True)
        collection = tool.model_spec.name
        from ..assets import _verify_directory_beneath

        _verify_directory_beneath(tool.owner_home, (collection,), create=True)
        with locked_json_path(tool.owner_home / collection / ".tool-actions"):
            return tool._dispatch(params, **dispatch_kwargs)


# 函数用途: 校验注入的 Store 或 Runner 与工具 Owner 一致。
def _owner(home, backend):
    if backend is not None and Path(getattr(backend, "owner_home", home)).absolute() != home:
        raise ValueError("注入后端Owner与工具Owner不一致")


# 函数用途: 兼容内部遗留参数 credential_target -> credentials=[x] 与宿主受控 credential_ref（均不进入公开 Schema）。
def _normalize_legacy_script_params(params):
    if not isinstance(params, dict):
        return params, None
    out = dict(params)
    if "credential_ref" in out:
        raw_ref = out.get("credential_ref")
        if raw_ref is None:
            out.pop("credential_ref", None)
        else:
            from ..user_space.task_credential_material import is_valid_credential_ref

            if out.get("action") != "run" or out.get("credentials") is not None or out.get("credential_target") is not None:
                msg = '参数错误：credential_ref 仅支持在 scripts(action="run", ...) 单独受控运行时传入；未解密、未启动。'
                return params, _outcome(
                    "scripts",
                    {"error": msg, "error_message": msg, "error_code": "TOOL_INVALID_ARGUMENTS", "effect_outcome": "not_started"},
                    False,
                    "TOOL_INVALID_ARGUMENTS",
                    effect_outcome="not_started",
                    failure_stage="validation",
                    next_action=msg,
                )
            if not is_valid_credential_ref(raw_ref):
                msg = "参数错误：credential_ref 必须为 cred_<32位小写十六进制>，脚本未启动。"
                return params, _outcome(
                    "scripts",
                    {"error": msg, "error_message": msg, "error_code": "TOOL_INVALID_ARGUMENTS", "effect_outcome": "not_started"},
                    False,
                    "TOOL_INVALID_ARGUMENTS",
                    effect_outcome="not_started",
                    failure_stage="validation",
                    next_action=msg,
                )
    if "credential_target" not in out:
        return out, None
    raw_target = out.pop("credential_target")
    if raw_target is None:
        return out, None
    if out.get("action") != "run":
        msg = '参数错误：credential_target 仅支持在 scripts(action="run", ...) 时传入；未解密、未启动。'
        return params, _outcome(
            "scripts",
            {"error": msg, "error_message": msg, "error_code": "TOOL_INVALID_ARGUMENTS", "effect_outcome": "not_started"},
            False,
            "TOOL_INVALID_ARGUMENTS",
            effect_outcome="not_started",
            failure_stage="validation",
            next_action=msg,
        )
    if out.get("credentials") is not None:
        msg = "参数错误：credentials 与旧参数 credential_target 不能同时传入；请统一使用 credentials 数组。"
        return params, _outcome(
            "scripts",
            {"error": msg, "error_message": msg, "error_code": "TOOL_INVALID_ARGUMENTS", "effect_outcome": "not_started"},
            False,
            "TOOL_INVALID_ARGUMENTS",
            effect_outcome="not_started",
            failure_stage="validation",
            next_action=msg,
        )
    if not isinstance(raw_target, str) or not raw_target.strip():
        msg = "参数错误：credential_target 必须为非空系统 URL 或别名字符串，脚本未启动。"
        return params, _outcome(
            "scripts",
            {"error": msg, "error_message": msg, "error_code": "TOOL_INVALID_ARGUMENTS", "effect_outcome": "not_started"},
            False,
            "TOOL_INVALID_ARGUMENTS",
            effect_outcome="not_started",
            failure_stage="validation",
            next_action=msg,
        )
    return {**out, "credentials": [raw_target.strip()]}, None


def _validate_scripts_params(tool, params):
    norm_params, err = _normalize_legacy_script_params(params)
    if err is not None:
        return err
    schema_params = (
        {k: v for k, v in norm_params.items() if k != "credential_ref"}
        if isinstance(norm_params, dict)
        else norm_params
    )
    validation = validate_tool_input(schema_params, tool.model_spec.input_schema)
    if not validation.ok:
        issues = [issue.to_dict() for issue in validation.issues[:8]]
        paths = ", ".join(str(item.get("path") or "$") for item in issues)
        advice = (
            f"参数不符合 scripts Schema（问题字段：{paths}）：object 请传真实对象如 {{}}、array 请传真实数组如 []，"
            "动作仅限 find/view/save/run/delete，删除未声明字段后重试。"
        )
        if isinstance(schema_params, dict) and {"version", "pinned_version", "expected_script_pin"} & schema_params.keys():
            advice = '固定脚本已取消历史版本选择，未执行。请去掉版本参数，用 scripts(action="view") 核对当前脚本后再 run。'
        return _outcome(
            "scripts",
            {
                "error": advice,
                "error_message": advice,
                "issues": issues,
                "issues_truncated": len(validation.issues) > 8,
                "effect_outcome": "not_started",
                "next_action": advice,
            },
            False,
            "TOOL_INVALID_ARGUMENTS",
            effect_outcome="not_started",
            failure_stage="validation",
            next_action=advice,
        )
    action = norm_params["action"]
    required_by_action = {
        "find": ["query"],
        "view": ["script_id"],
        "save": ["script_id"] if "repair" in norm_params else ["script_id", "description", "code"],
        "run": ["script_id"],
        "delete": ["script_id"],
    }
    required = required_by_action.get(action, [])
    missing = [
        key
        for key in required
        if key not in norm_params
        or norm_params[key] is None
        or (isinstance(norm_params[key], str) and not norm_params[key].strip())
    ]
    if missing:
        msg = f"缺少必填参数：动作 {action} 需要非空参数 {missing}；未执行，请补齐后重试。"
        return _outcome(
            "scripts",
            {"error": msg, "error_message": msg, "required": required, "missing": missing, "effect_outcome": "not_started"},
            False,
            "TOOL_INVALID_ARGUMENTS",
            effect_outcome="not_started",
            failure_stage="validation",
            next_action=msg,
        )
    saving_code = action == "save" and "repair" not in norm_params
    if saving_code and SCRIPT_EFFECTS_KEY not in norm_params:
        from ..contracts.error_taxonomy import error_contract

        code = "SCRIPT_EFFECTS_REQUIRED"
        hint = error_contract(code).recovery_hint
        return _outcome("scripts", {"error": hint, "error_code": code, "effect_outcome": "not_started", "next_action": hint},
                        False, code, failure_stage="validation")
    forbidden_by_action = {
        "find": ("script_id", "description", "code", "interpreter", "inputs", "credentials", "timeout_seconds"),
        "view": ("query", "description", "code", "interpreter", "inputs", "credentials", "timeout_seconds"),
        "save": ("query", "inputs", "credentials"),
        "run": ("query", "description", "code", "interpreter"),
        "delete": ("query", "description", "code", "interpreter", "inputs", "credentials", "timeout_seconds"),
    }
    extra_used = [k for k in forbidden_by_action.get(action, ()) if norm_params.get(k) is not None]
    if not saving_code and SCRIPT_EFFECTS_KEY in norm_params:
        extra_used.append(SCRIPT_EFFECTS_KEY)
    if action != "find":
        extra_used.extend(k for k in ("limit", "offset", "exact") if k in norm_params)
    if action != "run" and "test_mode" in norm_params:
        extra_used.append("test_mode")
    if "repair" in norm_params:
        if action != "save":
            extra_used.append("repair")
        extra_used.extend(key for key in ("code", "description", "interpreter", "timeout_seconds") if key in norm_params)
    if extra_used:
        msg = f"参数组合无效：动作 {action} 不接受参数 {extra_used}；请移除这些字段后重试。"
        return _outcome(
            "scripts",
            {"error": msg, "error_message": msg, "invalid_fields": extra_used, "effect_outcome": "not_started"},
            False,
            "TOOL_INVALID_ARGUMENTS",
            effect_outcome="not_started",
            failure_stage="validation",
            next_action=msg,
        )
    return None


def _raw(value):
    data = value.to_dict() if hasattr(value, "to_dict") else asdict(value) if is_dataclass(value) else value
    if (
        isinstance(data, dict)
        and not isinstance(value, dict)
        and ("workflow_run_id" in data or ("exit_code" in data and "output_data" in data))
    ):
        data.update(
            {
                name: getattr(value, name)
                for name in (
                    "execution_definition_ref",
                    "workflow_run_id",
                    "phase",
                    "effect_outcome",
                    "confirmed_step_refs",
                    "preparation_timings",
                    "delivery_receipts",
                    "launch_id",
                )
                if hasattr(value, name)
            }
        )
    return data


def _with_launch_id(params, data, exc=None):
    if not isinstance(params, dict) or params.get("action") != "run" or not isinstance(data, dict):
        return data
    launch_id = data.get("launch_id") if exc is None else getattr(exc, "launch_id", "")
    return {**data, "launch_id": str(launch_id or "")}


def _complete_prestart_receipt(params, outcome):
    envelope = getattr(outcome, "result_envelope", None)
    if (not isinstance(params, dict) or params.get("action") != "run" or not isinstance(envelope, dict)
            or outcome.effect_outcome != "not_started" or envelope.get("started") is True):
        return outcome
    err_msg = str(envelope.get("error_message") or envelope.get("error") or outcome.next_action or "")
    body = {
        "ok": False,
        "exit_code": None,
        "stdout": "",
        "stderr": "",
        "stderr_tail": "",
        "error_code": str(outcome.error_code or envelope.get("error_code") or "TOOL_INVALID_ARGUMENTS"),
        "error_message": err_msg,
        "started": False,
        "phase": "preflight",
        "effect_outcome": "not_started",
        "cleanup_failed": False,
        "next_action": outcome.next_action or err_msg,
        **envelope,
        "launch_id": str(envelope.get("launch_id") or ""),
    }
    return replace(outcome, output=json.dumps(body, ensure_ascii=False), result_envelope=body, phase=body["phase"])


def _cancelled_run_outcome(params, exc):
    receipt = getattr(exc, "script_receipt", None)
    if isinstance(receipt, dict):
        data = dict(receipt)
        effect = "not_started" if receipt.get("effect_outcome") == "not_started" else "unknown"
    else:
        data, effect = {"error": str(exc) or "cancelled"}, "not_started"
    started = effect == "unknown"
    next_action = (
        "脚本已启动后被取消，进程组已按回执回收，但脚本可能已写文件或发出外部请求；"
        "先核实相关文件与远端业务状态，再决定是否重新运行，禁止原样盲目重放。"
        if started
        else "脚本在子进程创建前被取消，未产生副作用；如仍需要结果，确认用户意图后再重新运行。"
    )
    data.update(
        ok=False,
        exit_code=data.get("exit_code"),
        stdout=str(data.get("stdout") or ""),
        stderr=str(data.get("stderr") or data.get("stderr_tail") or ""),
        stderr_tail=str(data.get("stderr_tail") or data.get("stderr") or ""),
        error_code="CANCELLED",
        error_message=next_action,
        started=started,
        effect_outcome=effect,
        next_action=next_action,
    )
    stage = "execution" if started else "runtime_gate"
    return _outcome(
        "scripts",
        _with_launch_id(params, data),
        False,
        "CANCELLED",
        effect_outcome=effect,
        failure_stage=stage,
        next_action=next_action,
    )


def _plain(value):
    return clean_json(_raw(value))


def _outcome(
    name,
    data,
    ok=True,
    code="",
    *,
    effect_outcome="",
    failure_stage="",
    next_action="",
    reported_error_code="",
):
    if isinstance(data, dict) and data.get("effect_outcome"):
        effect_outcome = data["effect_outcome"]
        if not ok and effect_outcome == "confirmed":
            effect_outcome = "failed"
    if not ok and not effect_outcome:
        cleanup_unverified = isinstance(data, dict) and (
            bool(data.get("cleanup_failed"))
            or bool((data.get("escalation_context") or {}).get("cleanup_error"))
            or any(
                bool((s.get("escalation_result") or {}).get("cleanup_error"))
                for s in data.get("steps") or ()
                if isinstance(s, dict)
            )
        )
        effect_outcome = (
            "unknown"
            if cleanup_unverified
            else ("not_started" if code == "TOOL_INVALID_ARGUMENTS" else "failed")
        )
    plain = _plain(data)
    if not next_action and not ok and isinstance(plain, dict):
        next_action = str(plain.get("next_action") or plain.get("error_message") or "")
    outcome = ToolHandlerOutcome(
        name,
        ok,
        json.dumps(plain, ensure_ascii=False),
        error_code=code,
        reported_error_code=reported_error_code,
        result_envelope=plain if isinstance(plain, dict) else {},
        effect_outcome="" if ok else effect_outcome,
        failure_stage=failure_stage,
        next_action="" if ok else next_action,
    )
    if isinstance(plain, dict):
        for field_name in ("workflow_run_id", "phase", "execution_definition_ref", "confirmed_step_refs"):
            if field_name in plain:
                setattr(outcome, field_name, plain[field_name])
    return outcome


def _find_legacy_workflow(owner_home: Path, workspace_root: Path | None, query: str) -> dict:
    from ..assets import _global_roots, plain_asset_error_reason
    from ..assets.workflow_store import normalize_workflow_asset_id
    from ..assets.workspace_assets import WorkspaceAssetOverlay

    # 沿用 WorkflowStore 的项目、个人、全局覆盖顺序，无项目时也只读，不恢复旧事务。
    errors = []
    try:
        overlay = WorkspaceAssetOverlay(workspace_root, owner_home=owner_home, builtin_roots=_global_roots(owner_home, ()))
        rows = overlay.list_assets("workflow", errors=errors)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        rows = []
        errors = [{"reason": plain_asset_error_reason(exc)}]

    key = query.strip()
    id_key = normalize_workflow_asset_id(key)
    matches = [row for row in rows if row["id"] == id_key] or [row for row in rows if row["name"] == key]
    if len(matches) > 1:
        return {
            "status": "ambiguous",
            "workflow_ids": [row["id"] for row in matches],
            "note": "工作流已去掉，找到多个同名记录。请用 find 按 ID 只读查步骤。",
        }
    if matches:
        row = matches[0]
        return {
            "status": "found",
            "read_only": True,
            "workflow_id": row["id"],
            "name": row["name"],
            "note": "已去掉的工作流，只读，不能运行。请把固定步骤写成脚本，作为监控的 pre_script，其余步骤写进监控那段话。",
            "steps": row["steps"],
        }
    if errors:
        return {
            "status": "incomplete",
            "note": f"工作流已去掉，旧记录未查全（{errors[0]['reason']}）。请按已知需求改用固定脚本＋监控，缺少步骤时向用户确认。",
        }
    return {
        "status": "not_found",
        "note": "没有这个工作流。工作流已去掉，请改用固定脚本＋监控，把脚本 ID 填入监控的 pre_script。",
    }


def _script_cards(owner_home, rows):
    from ..capability.router import CapabilityCard

    owned = [row["id"] for row in rows if row.get("scope_layer", "owner") == "owner"]
    blocks = read_description_blocks(owner_home, "script", owned)
    return [CapabilityCard(
        id=row["id"], kind="script", name=str(row.get("name") or row["id"]),
        description=description_view(blocks.get(row["id"]))["text"] or str(row.get("summary") or ""),
        keywords=[row["id"]],
    ) for row in rows]


def _script_absent(key):
    return f"当前可见的固定脚本中「{key}」不存在。请停止查询，直接告诉用户，无需列出其他脚本。"


def _find_scripts(owner_home, workspace_root, rows, params, errors):
    from ..capability.router import rank_cards

    query = params["query"].strip()
    exact = params.get("exact") is True
    listing = query == "*" and not exact
    result = {}
    if not listing and "exact" not in params:
        result["legacy_workflow"] = _find_legacy_workflow(owner_home, workspace_root, query)
    if errors:
        result["unreadable_count"] = len(errors)
        if not exact:
            result["unreadable"] = [{"script_id": entry["id"], "reason": entry["reason"]} for entry in errors[:3]]
    if listing or exact:
        if exact:
            rows = [row for row in rows if row["id"] == query] or [row for row in rows if row.get("name") == query]
        selected, page = asset_page(rows, params)
        cards = _script_cards(owner_home, selected)
    else:
        hits, page = asset_page(rank_cards(query, _script_cards(owner_home, rows)), params)
        cards = [hit.card for hit in hits]
    if not listing:
        if page["total"]:
            result.update(found=True, match_kind="exact" if exact else "keyword")
        elif errors:
            result.update(found=None, message="部分脚本无法读取，未查全。请告知用户，稍后再查。")
        elif exact:
            result.update(found=False, message=_script_absent(query))
        else:
            result.update(found=False, message="没有匹配该用途的脚本。只查全名或 ID 时传 exact=true。")
    return {**page, **result, "scripts": [{"script_id": card.id, "description": card.description[:200]} for card in cards]}


def _description_refusal(name, exc):
    advice = (
        "请在最外层 description 参数里用大白话写清功能说明后重新保存（本次未写入）。"
        if exc.code == "ASSET_DESCRIPTION_STALE"
        else "按错误说明修正 description 后重新提交。"
    )
    return _outcome(
        name,
        {"error_code": exc.code, "error": str(exc), "error_message": str(exc), "effect_outcome": "not_started", "next_action": advice},
        False,
        "TOOL_INVALID_ARGUMENTS",
        effect_outcome="not_started",
        next_action=advice,
        reported_error_code=exc.code,
    )


def _extract_post_commit_target(name: str, error: Exception, params: dict | None) -> tuple[str, str, str]:
    id_key = "script_id" if name == "scripts" else "workflow_id"
    target_id = ""
    action = ""
    if isinstance(params, dict):
        action = str(params.get("action") or "").strip()
        for candidate_key in (id_key, "workflow_ref", "draft_id"):
            raw_val = params.get(candidate_key)
            if isinstance(raw_val, str) and raw_val.strip():
                target_id = raw_val.strip()
                break
    if not target_id:
        text = str(error)
        if text.startswith("资产") and text.endswith("提交后读回失败"):
            target_id = text[len("资产") : -len("提交后读回失败")].strip()
    return id_key, target_id, action


def _post_commit_failure(name, error, *, params=None):
    id_key, target_id, action = _extract_post_commit_target(name, error, params)
    cause = getattr(error, "__cause__", None) or error
    cause_type = type(cause).__name__
    view_action = "view" if name == "scripts" else "get"
    ref_arg = f'{id_key}="{target_id}"' if target_id else f"目标 {id_key}"
    advice = (
        f"资产主写入已提交落盘，仅提交后读回失败（committed=true, effect_outcome=unknown）："
        f'严禁重新执行 {action or "本次写操作"}；'
        f'请改用只读 {name}(action="{view_action}", {ref_arg}) 核实已提交内容。'
    )
    refs = {
        **({id_key: target_id, "target_asset_id": target_id} if target_id else {}),
        **({"operation_action": action} if action else {}),
    }
    envelope = {
        "error": str(error),
        "error_message": str(error),
        "error_code": "TOOL_POST_COMMIT_READBACK_FAILED",
        "committed": True,
        "failure_stage": "post_commit_readback",
        "effect_outcome": "unknown",
        "retryable": False,
        **refs,
        "error_details": {
            "cause": "post_commit_readback_failed",
            "committed": True,
            "readback_exception_type": cause_type,
            **refs,
        },
    }
    return _outcome(
        name,
        envelope,
        False,
        "TOOL_POST_COMMIT_READBACK_FAILED",
        effect_outcome="unknown",
        failure_stage="execution",
        next_action=advice,
    )


def _policy(name, reads, dangerous):
    return ToolRuntimePolicy(
        process_launch=("action", "run"),
        effect_resolver=EffectResolverPolicy(
            "mutating",
            by_parameter=(
                (
                    "action",
                    tuple([(action, "read_only") for action in reads] + [(action, "dangerous") for action in dangerous]),
                ),
            ),
        ),
        approval_policy=ApprovalPolicy("dangerous"),
        idempotency_policy=IdempotencyPolicy("operation"),
        resource_scopes=ResourceScopePolicy(mode="none"),
    )


def _build_scripts_spec():
    base = _spec(
        "scripts",
        _SCRIPTS_DESCRIPTION,
        ["find", "view", "save", "run", "delete"],
        {
            "repair": {
                "type": "object", "additionalProperties": False,
                "description": "save 处理修复时只传 script_id 和 repair。用 view 返回的 job_id、run_id；同意修改选 approve，以后自动修选 auto（也应用本次），先暂停选 pause。",
                "properties": {
                    "job_id": {"type": "string", "minLength": 1, "description": "待确认的监控编号。"},
                    "run_id": {"type": "string", "minLength": 1, "description": "提出修改的轮次编号。"},
                    "decision": {"type": "string", "enum": ["approve", "auto", "pause"], "description": "用户的选择。"},
                },
                "required": ["job_id", "run_id", "decision"],
            },
            "query": {
                "type": "string",
                "minLength": 1,
                "maxLength": 200,
                "description": "find 必填，* 分页列出脚本，也可按用途搜索或填旧工作流完整名称或 ID。",
            },
            "exact": {"type": "boolean", "description": "find 默认按用途搜索，true 只查脚本全名或 ID。"},
            "limit": {"type": "integer", "minimum": 1, "description": "find 每页条数，最多 8 条"},
            "offset": {"type": "integer", "minimum": 0, "description": "find 续页传 next_offset"},
            "script_id": {
                "type": "string",
                "description": "view/save/run/delete 必填：脚本唯一 ID。",
            },
            "description": {
                "type": "string",
                "minLength": 1,
                "maxLength": 4000,
                "description": "保存代码时必填：用一两句大白话写清脚本做什么、什么时候用。",
            },
            SCRIPT_EFFECTS_KEY: {
                "type": "string", "enum": list(SCRIPT_SAVE_EFFECTS),
                "description": "保存代码必填。只读或计算用 read_only，写文件、改数据或发消息用 external。",
            },
            "code": {
                "type": "string",
                "minLength": 1,
                "description": "保存代码时必填：完整源码（出错写 stderr 并以非零退出）。运行时的工作目录与 MY_AGENT_SCRIPT_DATA_DIR 均为该脚本的持久化数据目录（只存水位线等状态，不要写入账号密码）。",
            },
            "interpreter": {
                "type": "string",
                "enum": ["python3", "bash", "sh"],
                "description": "save 可选：python3（默认）、bash 或 sh。",
            },
            "inputs": {
                "type": "object",
                "description": "run 可选：传给脚本 stdin 与 MY_AGENT_SCRIPT_INPUT_JSON 的对象。",
            },
            "test_mode": {"type": "string", "enum": ["offline"], "description": _OFFLINE_TRIAL_HINT},
            "credentials": {
                "type": "array",
                "maxItems": 16,
                "items": {"type": "string", "minLength": 1},
                "description": "run 可选：卡片凭据池中的系统 URL 或别名列表，脚本用其中一项作 target。",
            },
            "timeout_seconds": {
                "type": "number",
                "exclusiveMinimum": 0,
                "maximum": 3600,
                "description": "save/run 可选：超时秒数（0 到 3600）。",
            },
        },
    )
    schema = dict(base.input_schema)
    props = dict(schema["properties"])
    props["action"] = {
        **props["action"],
        "description": "动作：find 查找、view 查看、save 新建或覆盖保存、run 运行、delete 删除。",
    }
    schema["properties"] = props
    hints = ToolModelHints(
        category="capability",
        default_deferred=True,
        keywords=("工作流", "workflow", "workflows"),
        deferred_summary="增删查改、运行固定脚本；监控脚本修复用 view 查、save 确认；工作流已去掉，find 按原名或 ID 只读查步骤",
        use_cases=(
            "把长期要做、不用动脑子的活保存为固定脚本并重复运行",
            "写新脚本前用 find 查找现成脚本，或用 view 查看脚本说明、代码与最近运行结果",
        ),
        avoid_when=("需要定时触发用 schedule 绑定 pre_script；单次同轮工具组合用 tool_program",),
        examples=(
            '{"action":"find","query":"检查订单异常"}',
            '{"action":"find","query":"check_orders","exact":true}',
            '{"action":"save","effects":"read_only","script_id":"check_orders","description":"拉取待处理异常订单，无异常不输出","code":"print(\\"{}\\")\\n"}',
            '{"action":"run","script_id":"check_orders","inputs":{},"credentials":["https://ops.example.com"]}',
        ),
    )
    return replace(base, input_schema=schema, hints=hints, schema_hash="")


@dataclass(frozen=True)
class ScriptRunResult:
    """固定脚本单次运行的结构化结果。"""

    ok: bool
    exit_code: int | None
    stdout: str
    stderr_tail: str
    error_code: str
    error_message: str
    started: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr_tail": self.stderr_tail,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "started": self.started,
        }


def _declared_origins(desc_payload: dict[str, Any], *, include_endpoint: bool = False) -> list[str]:
    from ..user_space.task_credentials import credential_origin

    raw_targets = desc_payload["access_targets"]
    declared: list[str] = []
    for tgt in raw_targets:
        url_candidate = ""
        if isinstance(tgt, dict):
            url_candidate = str(
                tgt.get("url")
                or tgt.get("origin")
                or tgt.get("target")
                or (tgt.get("endpoint") if include_endpoint else "")
                or ""
            ).strip()
        elif isinstance(tgt, str):
            url_candidate = tgt.strip()
        if url_candidate.startswith(("http://", "https://")):
            with contextlib.suppress(ValueError):
                origin = credential_origin(url_candidate)
                if origin not in declared:
                    declared.append(origin)
    return declared


def _input_texts(value: Any, *, limit: int = 64) -> list[str]:
    texts: list[str] = []
    stack = [value]
    while stack and len(texts) < limit:
        item = stack.pop()
        if isinstance(item, str):
            texts.append(item)
        elif isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return texts


def _execution_facts(selection: Any, target: str, *, auto: bool) -> dict[str, object]:
    return {
        "schema": "credential-resolution.v1",
        "credential_target": str(target),
        "auto_resolved": bool(auto),
        "credential_ref": str(selection.credential_ref),
        "selection_reason": str(selection.reason),
        "origin": str(selection.origin),
        "alias": str(selection.alias),
        "pool_scope": str(selection.pool_scope),
    }


def _record_usage_for_leases(
    credential_use: Any,
    ok: bool,
    telemetries: list[dict[str, object]],
    cred_refs: list[str],
) -> None:
    from ..user_space.task_credential_verification import record_credential_usage

    agent = getattr(credential_use, "_agent", None) if credential_use is not None else None
    if agent is None:
        return
    bind = getattr(credential_use, "_bound_run_params", None)
    for idx, ref in enumerate(cred_refs):
        telemetry = telemetries[idx] if idx < len(telemetries) and isinstance(telemetries[idx], dict) else {}
        effective = str(telemetry.get("effective_credential_ref") or ref)
        origin = str(telemetry.get("origin") or "")
        with contextlib.suppress(Exception):
            with (bind() if callable(bind) else contextlib.nullcontext()):
                record_credential_usage(
                    agent,
                    credential_ref=effective,
                    origin=origin,
                    outcome="succeeded" if ok else "failed",
                    consumer="scripts",
                )


def _prestart_error(
    code: str,
    message: str,
    *,
    launch_id: str = "",
    extra: dict[str, object] | None = None,
) -> tuple[ScriptRunResult, dict[str, object]]:
    from ..contracts.error_taxonomy import error_contract

    contract = error_contract(code)
    effective_code = code if contract.code == code else "TOOL_INVALID_ARGUMENTS"
    res = ScriptRunResult(
        ok=False,
        exit_code=None,
        stdout="",
        stderr_tail="",
        error_code=effective_code,
        error_message=message,
        started=False,
    )
    details: dict[str, object] = {
        "effect_outcome": "not_started",
        "phase": "preflight",
        "launch_id": launch_id,
        "cleanup_failed": False,
        "next_action": message,
        **(extra or {}),
    }
    if effective_code != code:
        details["reported_error_code"] = code
    return res, details


def _format_credential_prestart_error(
    exc: BaseException,
    *,
    monitor: bool = False,
    failed_target: str = "",
    cred_ref: str = "",
) -> tuple[ScriptRunResult, dict[str, object]]:
    from ..user_space.task_credential_material import (
        build_credential_telemetry,
        classify_credential_exception,
    )
    from ..user_space.task_credential_storage import CredentialInputError
    from .sandbox import SandboxUnavailable

    launch_id = str(getattr(exc, "launch_id", "") or "")
    space = getattr(exc, "diagnostic", {}) if isinstance(exc, CredentialInputError) else {}
    space = space if isinstance(space, dict) else {}
    classified = classify_credential_exception(
        exc,
        tool_name="scripts",
        credential_ref=cred_ref,
        default_stage="authorization",
        effect_outcome="not_started",
    )
    reason = str(space.get("reason") or "")
    target_label = str(failed_target or space.get("target") or "").strip()
    card_hint = str(
        space.get("card_guidance")
        or (
            f'request_credentials(operation="request", url="{target_label}")'
            if target_label.startswith(("http://", "https://"))
            else 'request_credentials(operation="request", url="https://<目标系统地址>")'
        )
    )
    if monitor and classified["error_code"] == "CREDENTIAL_TASK_NOT_ACTIVE":
        code = classified["error_code"]
        msg = classified["next_action"] = (str(exc) if classified["detail_stage"] == "monitor_authority"
                                           else "本轮执行已失效或已停止，脚本未启动，无需操作。")
        classified["detail_stage"] = "monitor_authority"
    elif classified["detail_stage"] in ("monitor_adoption", "monitor_authority") and isinstance(exc, CredentialInputError):
        code = exc.code
        target_label = str(space.get("target") or "")
        msg = classified["next_action"] = str(exc)
    elif classified["detail_stage"] == "monitor_binding":
        code = classified["error_code"]
        classified["next_action"] = "请由本人核对卡片，再用 schedule update 重新绑定 credential_targets。"
        msg = f"凭据目标 {target_label}：{classified['message']} {classified['next_action']}"
    elif reason in ("target_not_granted", "binding_invalid"):
        code = classified["error_code"]
        cred_ref = ""
        if space["binding_source"] == "reference" and failed_target:
            from ..user_space.task_credential_groups import (
                parse_credential_target,
                task_denial_notice,
            )

            kind, target = parse_credential_target(failed_target)
            classified["message"], space = task_denial_notice(target, binding_source="script", target_kind=kind)
            classified["next_action"] = space["next_action"]
        target_label = space.get("target", "")
        msg = classified["message"]
    elif reason == "missing":
        code = "CREDENTIAL_NOT_FOUND"
        label = target_label or "<未指定目标>"
        msg = (
            f"凭据缺失：{label} 没有可用的卡片凭据（本空间无该系统凭据），脚本未启动。"
            f"请让用户通过安全凭据卡提供 {label} 的账号（可调用 {card_hint}）。"
        )
    elif reason == "replaced":
        code = "CREDENTIAL_INPUT_UNAVAILABLE"
        msg = f"脚本未启动。{classified['message']}"
        classified["next_action"] = classified["message"]
    elif reason in ("unusable", "disabled", "unconfigured") or classified["error_code"] == "CREDENTIAL_INPUT_UNAVAILABLE":
        code = "CREDENTIAL_INPUT_UNAVAILABLE"
        prefix = f"{target_label} 的" if target_label else ""
        msg = f"凭据不可用：{prefix}卡片凭据不可用（{classified['message']}），脚本未启动。{card_hint}"
    elif isinstance(exc, SandboxUnavailable) or classified["error_code"] == "SANDBOX_UNAVAILABLE":
        code = "SANDBOX_UNAVAILABLE"
        msg = f"沙箱不可用：{classified['message']} {classified['next_action']}".strip()
    else:
        code = str(classified["error_code"] or "CREDENTIAL_NOT_AUTHORIZED")
        label = f"凭据目标 {target_label}：" if target_label else ""
        msg = f"{label}{classified['message']} {classified['next_action']}".strip()

    extra: dict[str, object] = {
        "stage": classified["detail_stage"],
        "failure_stage": classified["failure_stage"],
        "next_action": classified["next_action"],
        **({"credential_target": target_label} if target_label else {}),
        **({"inner_code": classified["inner_code"]} if "inner_code" in classified else {}),
        "credential_execution": build_credential_telemetry(
            credential_ref=cred_ref,
            status_code=code,
            failure_stage=classified["failure_stage"],
            effect_outcome="not_started",
            launch_id=launch_id,
        ),
    }
    if reason:
        extra["credential_space"] = {**space, "message": msg}
    return _prestart_error(code, msg, launch_id=launch_id, extra=extra)


def _runtime_error_message(
    script_id: str,
    code: str,
    exit_code: int | None,
    stderr_tail: str,
    escalation: dict[str, Any],
) -> str:
    if code == "SCRIPT_TIMEOUT":
        return f'脚本运行超时："{script_id}" 超过超时限制被终止。请检查慢步骤或调大 timeout_seconds。'
    if code == "SCRIPT_OUTPUT_LIMIT":
        return f'脚本输出超限："{script_id}" 标准输出/错误超过 1 MiB 被截断并判为失败。请只输出精简关键结果。'
    if code == "SCRIPT_CLEANUP_ERROR":
        return f'脚本进程清理未确认："{script_id}" 退出后子进程树未能完全核实退出，请先核实外部状态，禁止盲目重跑。'
    if code == "SCRIPT_RESULT_UNAVAILABLE":
        failure = escalation.get("execution_error") or {}
        cause = str(failure.get("message") or failure.get("exception_type") or code)[:300]
        stage = "投递受理" if escalation.get("effect_basis") == "delivery_unverified" else "宿主处理"
        return f'脚本 "{script_id}" 已启动，{stage}时出错（{cause}）。请先核实业务结果和投递状态，勿直接重跑。'
    if code == "ASSET_DISABLED_BY_OWNER":
        hint = (escalation.get("execution_error") or {}).get("next_action") or "该固定脚本已被停用，未启动。"
        return f'脚本已停用："{script_id}" 当前处于停用状态。{hint}'
    if code == "ENTRYPOINT_MISSING":
        return f'脚本代码缺失：固定脚本 "{script_id}" 的入口代码文件不存在或为空，未启动。请用 scripts save 重新保存。'
    # 运行器给出的合同诊断含缺失键或类型，不让脚本自己打印的进度覆盖它。
    if message := escalation.get("error_message"):
        return str(message)
    detail = stderr_tail.strip()
    if detail:
        # 摘要只取 stderr 最后一行（通常是异常或脚本写的失败原因）：回溯中间行带内部临时路径和 ^~ 标记，
        #   摘要会进监控失败提醒；完整 stderr_tail 另在结果里交给模型。
        cause = detail.splitlines()[-1].strip()[:600]
        if exit_code is None:
            return cause
        return f"脚本执行失败（退出码 {exit_code}）：{cause}"
    if exit_code is not None and exit_code != 0:
        return f"脚本执行失败（退出码 {exit_code}）：脚本未在 stderr 说明失败步骤与原因。"
    exec_msg = str((escalation.get("execution_error") or {}).get("message") or "").strip()
    return f'脚本运行失败（{code or "SCRIPT_FAILED"}）：{exec_msg or "请检查脚本参数与运行环境。"}'


def _read_run_definition(active_store, resolved_home, resolved_ws, script_id):
    from ..workflows.script_runner import _EntrypointMissing, load_script

    try:
        old = active_store.get_script(script_id)
        if old is None:
            _, old = load_script(resolved_home, script_id, workspace_root=resolved_ws)
        return old
    except _EntrypointMissing:
        return _prestart_error(
            "RESOURCE_NOT_FOUND",
            f'脚本不存在：未找到 script_id="{script_id}" 的固定脚本，脚本未启动。'
            '请先调用 scripts(action="find", query="...") 查找现成脚本，或用 scripts(action="save", ...) 新建。',
        )
    except OSError as exc:
        reason = type(exc).__name__ + (f"，errno={exc.errno}" if exc.errno is not None else "")
        return _prestart_error(
            "READ_FAILED",
            f'无法读取脚本 "{script_id}" 的定义（{reason}），脚本未启动。请核对定义文件的读取权限和存储状态后再试。',
            extra={"stage": "definition_read", "failure_stage": "runtime_gate"},
        )
    except (ValueError, KeyError, TypeError) as exc:
        if "脚本代码文件缺失" in str(exc):
            return _prestart_error(
                "ENTRYPOINT_MISSING",
                f'脚本代码缺失：固定脚本 "{script_id}" 的入口文件缺失，脚本未启动。请用 scripts(action="save", script_id="{script_id}", ...) 重新保存。',
            )
        return _prestart_error("TOOL_INVALID_ARGUMENTS", f'脚本 "{script_id}" 定义无效：{exc}。脚本未启动，请修正定义。')


def _subagent_script_binding(raw_refs, sites, targets, credential_use):
    """同一声明的别名与站点只选一次。没有稳定名字时保留脚本的精确引用。"""
    from ..user_space.task_credential_groups import (
        invalid_task_binding,
        parse_credential_target,
        target_not_granted,
    )

    if len(raw_refs) == 1:
        binding = raw_refs[0]
        if binding.get("alias"):
            return [binding["alias"]], None
        if len(sites) == 1:
            return [sites[0]], None
    elif targets:
        # 明确选了已声明的目标时，仍由解析和实际消费逐项核权，不要求同时使用脚本的其他绑定。
        declared = {item["alias"].strip().lower() for item in raw_refs if item.get("alias")} | set(sites)
        if all(parse_credential_target(target)[1] in declared for target in targets):
            return targets, None
    # 精确引用只能在宿主使用。诊断只取脚本自身声明的卡片，不能用访问站点的顺序猜测对应关系。
    bindings = credential_use.script_binding_targets(raw_refs)
    for item in bindings:
        if not item["granted_to_task"]:
            kind, target = parse_credential_target(item["target"])
            raise target_not_granted(target, binding_source="script", target_kind=kind, targets=bindings)
    if len(raw_refs) == 1:
        # 原卡已获授权，轮换后的实际卡仍可能被拒。租约保留精确引用和同源站点。
        return [bindings[0]["target"]], raw_refs[0]["credential_ref"]
    raise invalid_task_binding("脚本声明了多份凭据，本次无法确定所需的绑定组合", binding_source="script", targets=bindings)


def execute_fixed_script(
    *,
    owner_home: Path,
    script_id: str,
    inputs: dict | None,
    credential_targets: list[str] | None,
    credential_use: Any,
    timeout_seconds: float | None,
    run_id: str = "",
    store: ScriptStore | None = None,
    runner: Any = None,
    workspace_root: Path | None = None,
    authority_check: Any = None,
    explicit_credential_ref: str | None = None,
    offline_test: bool = False,
    scheduled_script: tuple[str, str, str] | None = None,
) -> tuple[ScriptRunResult, dict[str, object]]:
    """执行固定脚本并返回 (ScriptRunResult, 扩展回执字典)。"""
    from ..assets.delivery_contracts import AssetDisabledError
    from ..user_space.task_credential_groups import (
        invalid_task_binding,
        resolve_execution_credential,
    )
    from ..user_space.task_credential_storage import CredentialInputError
    from ..workflows.datasource_runtime import run_bound_script
    from ..workflows.models import payload
    from ..workflows.script_runner import (
        ScriptCredentialLease,
        ScriptRunner,
    )
    from .sandbox import SandboxUnavailable

    _ = run_id
    if not isinstance(script_id, str) or not script_id.strip():
        return _prestart_error(
            "TOOL_INVALID_ARGUMENTS",
            '参数错误：script_id 不能为空，脚本未启动。请先调用 scripts(action="find", query="...") 查找目标脚本 ID。',
        )
    script_id = script_id.strip()
    try:
        safe_asset_id(script_id)
    except ValueError:
        return _prestart_error(
            "TOOL_INVALID_ARGUMENTS",
            f'参数错误：script_id="{script_id}" 格式非法（仅允许字母、数字、点、下划线和连字符），脚本未启动。',
        )

    if inputs is None:
        clean_inputs: dict[str, Any] = {}
    elif not isinstance(inputs, dict):
        return _prestart_error(
            "TOOL_INVALID_ARGUMENTS",
            f"输入参数无效：inputs 必须是 JSON 对象（dict），实际收到 {type(inputs).__name__}，脚本未启动。请传入对象（如 {{}}）。",
        )
    else:
        try:
            clean_inputs = payload(inputs)
            json.dumps(clean_inputs, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError, OverflowError) as exc:
            return _prestart_error(
                "TOOL_INVALID_ARGUMENTS",
                f"输入参数无效：inputs 含非法或非标准 JSON 值（{exc}），脚本未启动。请修正为标准有限 JSON 对象后重试。",
            )

    if timeout_seconds is not None:
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(float(timeout_seconds))
            or not (0 < float(timeout_seconds) <= 3600)
        ):
            return _prestart_error(
                "TOOL_INVALID_ARGUMENTS",
                f"超时参数无效：timeout_seconds={timeout_seconds!r} 必须是 (0, 3600] 之间的有限正数，脚本未启动。",
            )

    if credential_targets is None:
        targets: list[str] = []
    elif (
        not isinstance(credential_targets, (list, tuple))
        or len(credential_targets) > 16
        or any(not isinstance(item, str) or not item.strip() for item in credential_targets)
    ):
        return _prestart_error(
            "TOOL_INVALID_ARGUMENTS",
            "凭据参数无效：credentials 必须是由非空系统 URL 或别名组成的字符串数组（最多 16 项），脚本未启动。",
        )
    else:
        targets = [item.strip() for item in credential_targets]

    if offline_test and (targets or explicit_credential_ref):
        return _prestart_error(
            "TOOL_INVALID_ARGUMENTS", "离线试跑不使用凭据，脚本未启动。请移除凭据参数，改用 inputs 提供测试数据。",
        )
    if targets and (credential_use is None or not callable(getattr(credential_use, "resolve_space_target", None))):
        return _prestart_error(
            "CREDENTIAL_NOT_AUTHORIZED",
            f"缺少凭据上下文：当前运行没有宿主凭据授权上下文，无法解析凭据目标 {', '.join(targets)}，脚本未启动。"
            "请在已授权的用户会话中运行，或在监控任务上绑定 credential_targets。",
        )
    if explicit_credential_ref and credential_use is None:
        return _prestart_error(
            "CREDENTIAL_NOT_AUTHORIZED",
            "缺少凭据上下文：当前运行没有宿主凭据授权上下文，未解密凭据且未启动脚本。",
        )

    resolved_home = Path(owner_home).absolute()
    resolved_ws = Path(workspace_root).absolute() if workspace_root is not None else None
    base_runner = runner if runner is not None else ScriptRunner(resolved_home, workspace_root=resolved_ws)
    active_store = store if store is not None else ScriptStore(resolved_home, workspace_root=resolved_ws, for_execution=True)
    old = _read_run_definition(active_store, resolved_home, resolved_ws, script_id)
    if isinstance(old, tuple):
        return old

    launch_scope = contextlib.nullcontext()
    def_ref = ""
    if scheduled_script is not None:
        from ..workflows.datasource_runtime import bind_script_execution_record

        if targets or explicit_credential_ref:
            return _prestart_error(
                "CREDENTIAL_NOT_AUTHORIZED", "定时直接执行不接受交互凭据，脚本未启动。请在监控上绑定凭据。"
            )
        # 调度已按本轮定义登记副作用，授权后只允许执行相同作用域与内容的当前记录。
        def_ref = execution_definition_ref(old, kind="script")
        if scheduled_script != (script_id, old.get("source_scope", "owner"), def_ref):
            return _prestart_error("SCRIPT_REVISION_DRIFT", "固定脚本在调度后已变化，未启动。请核对当前脚本后重试。")
        launch_scope = bind_script_execution_record(resolved_home, script_id, resolved_ws, old)

    if old.get("enabled", True) is False:
        err = AssetDisabledError("script", script_id, scope_layer=old.get("scope_layer", "owner"))
        return _prestart_error(
            err.error_code,
            f'脚本已停用："{script_id}" 已被停用，未启动。{err.details.get("next_action", "")}'.strip(),
        )

    if scheduled_script is None:
        with contextlib.suppress(Exception):
            def_ref = execution_definition_ref(old, kind="script")

    lease_entries: list[tuple[str, ScriptCredentialLease]] = []
    resolutions: list[dict[str, object]] = []
    current_target = ""
    try:
        raw_refs = old["credential_refs"]
        bound_child = (bool(raw_refs) and not offline_test and (credential_targets is None or bool(targets))
                       and credential_use is not None and credential_use.is_subagent)
        sites = _declared_origins(old, include_endpoint=True) if targets or bound_child else []
        if bound_child:
            targets, explicit_credential_ref = _subagent_script_binding(raw_refs, sites, targets, credential_use)
        if explicit_credential_ref:
            if callable(authority_check):
                authority_check()
            declared_origins = tuple(dict.fromkeys(_declared_origins(old)))
            lease_entries.append(
                (
                    targets[0] if bound_child else "",
                    ScriptCredentialLease(
                        credential_ref=str(explicit_credential_ref),
                        credential_use=credential_use,
                        authority_check=authority_check,
                        expected_definition_ref=def_ref,
                        declared_origins=declared_origins,
                    ),
                )
            )
        elif targets:
            if callable(authority_check):
                authority_check()
            # 旧脚本声明过凭据或访问站点时，显式传入的凭据也只能是声明过的（新脚本未声明，不受限）；
            #   按站点或别名命中的轮换新凭据照旧放行。
            declared_origins = tuple(dict.fromkeys(_declared_origins(old)))
            declared_refs = {str(item.get("credential_ref")).strip() for item in raw_refs
                             if isinstance(item, dict) and str(item.get("credential_ref") or "").strip()}
            declared_aliases = {str(item.get("alias")).strip().lower() for item in raw_refs
                                if isinstance(item, dict) and item.get("alias")}
            declared_sites = set(sites)
            for tgt in targets:
                current_target = tgt
                selection = credential_use.resolve_space_target(
                    tgt, consumer="shell", binding_source="script" if bound_child else "explicit",
                )
                facts = _execution_facts(selection, tgt, auto=credential_targets is None)
                resolutions.append(facts)
                if bound_child and declared_sites and facts["origin"] not in declared_sites:
                    raise invalid_task_binding("凭据与脚本声明的站点不一致", binding_source="script")
                if declared_refs and facts["credential_ref"] not in declared_refs and not (
                        facts["origin"] in declared_sites
                        or (facts["alias"] and facts["alias"].strip().lower() in declared_aliases)):
                    raise CredentialInputError(
                        "CREDENTIAL_NOT_AUTHORIZED",
                        f"凭据 {tgt} 不是这个旧脚本声明过的系统，凭据未下发、脚本未启动。"
                        '要用到其它系统，请用 scripts(action="save") 另存为新的 script_id 再运行。',
                        stage="authorization",
                        effect_outcome="not_started",
                    )
                lease_entries.append(
                    (
                        tgt,
                        ScriptCredentialLease(
                            credential_ref=str(selection.credential_ref),
                            credential_use=credential_use,
                            authority_check=authority_check,
                            expected_definition_ref=def_ref,
                            declared_origins=declared_origins,
                        ),
                    )
                )
        elif credential_targets is None and not offline_test:
            # 只有省略参数的旧调用可自动选卡；显式空列表表示本轮不使用凭据。
            if raw_refs and credential_use is not None and callable(getattr(credential_use, "resolve_space_target", None)):
                if callable(authority_check):
                    authority_check()
                declared_all = _declared_origins(old, include_endpoint=True)
                aliases = [str(item.get("alias")) for item in raw_refs if isinstance(item, dict) and item.get("alias")]
                selection, facts = resolve_execution_credential(
                    credential_use,
                    explicit_target=None,
                    texts=_input_texts(clean_inputs),
                    declared_targets=[*declared_all, *aliases],
                    consumption_declared=True,
                    consumer="shell",
                )
                if selection is not None:
                    if isinstance(facts, dict):
                        resolutions.append(facts)
                    target_key = str((facts or {}).get("credential_target") or selection.alias or selection.origin or "")
                    lease_entries.append(
                        (
                            target_key,
                            ScriptCredentialLease(
                                credential_ref=str(selection.credential_ref),
                                credential_use=credential_use,
                                authority_check=authority_check,
                                expected_definition_ref=def_ref,
                                declared_origins=tuple(dict.fromkeys(_declared_origins(old))),
                            ),
                        )
                    )
    except ToolCancelled:
        raise
    except (OSError, RuntimeError, TypeError, ValueError, KeyError) as exc:
        return _format_credential_prestart_error(
            exc,
            monitor=getattr(credential_use, "pre_script_authority", None) is not None,
            failed_target=current_target,
            cred_ref=str(explicit_credential_ref or ""),
        )

    exec_runner = base_runner
    if lease_entries:
        exec_runner = _shallow_copy(base_runner)
        exec_runner._credential_leases = tuple(lease_entries)
        exec_runner._credential_lease = lease_entries[0][1]

    def _rfield(obj: Any, name: str, default: Any = None) -> Any:
        if isinstance(obj, dict):
            return obj.get(name, default)
        return getattr(obj, name, default)

    def _project_raw_result(raw_res: Any) -> tuple[ScriptRunResult, dict[str, object]]:
        ok = bool(_rfield(raw_res, "ok", False))
        exit_code = _rfield(raw_res, "exit_code", None)
        full_out = _rfield(raw_res, "full_stdout", None)
        if full_out is None:
            full_out = str(_rfield(raw_res, "stdout_preview", "") or "")
        err_tail = _rfield(raw_res, "stderr_tail", None)
        if err_tail is None:
            err_tail = str(_rfield(raw_res, "stderr_preview", "") or "")
        started = _rfield(raw_res, "started")
        if started is None:
            started = ok or exit_code is not None or _rfield(raw_res, "phase") in ("started", "finalize")
        cleanup_failed = bool(_rfield(raw_res, "cleanup_failed", False))
        escalation = _rfield(raw_res, "escalation_context", {})
        escalation = escalation if isinstance(escalation, dict) else {}
        if not cleanup_failed and escalation.get("cleanup_error"):
            cleanup_failed = True
        raw_code = "" if ok else str(_rfield(raw_res, "error_code", "") or "COMMAND_FAILED")
        err_msg = "" if ok else _runtime_error_message(script_id, raw_code, exit_code, err_tail, escalation)

        turn_red = getattr(credential_use, "turn_redaction", None) if (lease_entries and credential_use is not None) else None
        if turn_red is not None:
            full_out = turn_red.public_text(str(full_out))
            err_tail = turn_red.public_text(str(err_tail))
            if err_msg:
                err_msg = turn_red.public_text(err_msg)

        telemetries = list(getattr(exec_runner, "_last_credential_telemetries", None) or ())
        if not telemetries:
            single_tel = getattr(exec_runner, "_last_credential_telemetry", None)
            if isinstance(single_tel, dict):
                telemetries = [single_tel]
        if lease_entries:
            _record_usage_for_leases(
                credential_use,
                ok,
                telemetries,
                [lease.credential_ref for _t, lease in lease_entries],
            )

        # 进程回收不能证明外部副作用。沿用 runner 的裁决，已启动的失败缺裁决时保持未确认。
        effect_outcome = _rfield(raw_res, "effect_outcome") or (
            "confirmed" if ok else "unknown" if started else "not_started"
        )

        run_result = ScriptRunResult(
            ok=ok,
            exit_code=exit_code,
            stdout=str(full_out),
            stderr_tail=str(err_tail),
            error_code=raw_code,
            error_message=err_msg,
            started=started,
        )
        details: dict[str, object] = {
            "effect_outcome": effect_outcome,
            "launch_id": str(_rfield(raw_res, "launch_id", "") or ""),
            "cleanup_failed": cleanup_failed,
        }
        if started and not ok and effect_outcome == "unknown" and not offline_test:
            advice = (
                f'{err_msg.rstrip("。")}。脚本已启动，外部结果未确认。'
                f'请用只读调用或只读脚本核对目标系统的写入记录、投递回执和 script_data/{script_id}/ 中的进度。'
                '确认前勿重跑。确认未生效再修正后运行，已生效或仍无法确认就如实汇报。'
            )
            details["next_action"] = turn_red.public_text(advice) if turn_red is not None else advice
        if offline_test:
            details.update(test_mode="offline", notice="仅离线试跑，未联网、未投递，未更新正式数据目录。")
            if started and effect_outcome == "failed":
                details["next_action"] = "离线试跑失败。请根据 stderr_tail 检查 inputs 和代码，修正后再离线试跑。"
        for passthrough_key in (
            "phase",
            "execution_definition_ref",
            "source_check",
            "output_dir",
            "output_artifacts",
            "delivery_receipts",
            "process_cleanup_observation",
            "escalation_context",
        ):
            pval = _rfield(raw_res, passthrough_key, None)
            if pval:
                details[passthrough_key] = clean_json(
                    turn_red.redact_value(pval) if turn_red is not None else pval
                )
        out_data = _rfield(raw_res, "output_data", None)
        if out_data:
            details["output_data"] = clean_json(
                turn_red.redact_value(out_data) if turn_red is not None else out_data
            )
        if telemetries:
            details["credential_execution"] = telemetries[0]
            if len(telemetries) > 1:
                details["credential_executions"] = telemetries
        if resolutions:
            details["credential_resolution"] = resolutions[0]
            if len(resolutions) > 1:
                details["credential_resolutions"] = resolutions
        return run_result, details

    run_options: dict[str, object] | None = None
    with contextlib.suppress(TypeError, ValueError):
        runner_params = inspect.signature(exec_runner.run_script).parameters
        if "require_json_output" in runner_params or any(
            param.kind == inspect.Parameter.VAR_KEYWORD for param in runner_params.values()
        ):
            # 固定脚本允许纯文本或静默，实际绑定版本的输出声明由运行器强制执行。
            run_options = {"require_json_output": False}

    if offline_test:
        if type(exec_runner) is not ScriptRunner:
            return _prestart_error(
                "SCRIPT_CONFIGURATION_ERROR", "当前运行器无法保证离线隔离，脚本未启动。请用 view 检查代码与输入。",
            )
        run_options = {"require_json_output": False, "offline_test": True, "record_summary": False}

    try:
        with launch_scope:
            raw = run_bound_script(
                resolved_home,
                script_id,
                clean_inputs,
                runner=exec_runner,
                workspace_root=resolved_ws,
                timeout_seconds=timeout_seconds,
                options=run_options,
                scheduled=scheduled_script is not None,
            )
    except ToolCancelled as exc:
        if getattr(exc, "script_result", None) is not None:
            cancelled_res, cancelled_details = _project_raw_result(exc.script_result)
            exc.script_receipt = {
                **cancelled_res.to_dict(),
                "stderr": cancelled_res.stderr_tail,
                **cancelled_details,
            }
        raise
    except Exception as exc:  # noqa: BLE001 - 先取原尝试的回执，不能按异常类型倒推未启动
        launch_id = str(getattr(exc, "launch_id", "") or "")
        result = getattr(exc, "script_result", None)
        if result is not None and _rfield(result, "launch_id") == launch_id:
            return _project_raw_result(result)
        index = getattr(exc, "script_credential_index", None)
        if index is not None or isinstance(exc, (CredentialInputError, SandboxUnavailable)) or (
            getattr(exc, "error_code", "") or getattr(exc, "code", "")
        ):
            if index is None and len(lease_entries) == 1:
                index = 0
            failed_target, ref = "", explicit_credential_ref
            if type(index) is int and 0 <= index < len(lease_entries):
                failed_target, lease = lease_entries[index]
                ref = lease.credential_ref
            return _format_credential_prestart_error(
                exc,
                monitor=getattr(credential_use, "pre_script_authority", None) is not None,
                failed_target=failed_target,
                cred_ref=str(ref or ""),
            )
        return _prestart_error(
            "SCRIPT_CONFIGURATION_ERROR",
            f"脚本启动前准备失败（{type(exc).__name__}）：{exc}；脚本未启动。请检查脚本解释器、参数或沙箱环境。",
            launch_id=launch_id,
        )

    return _project_raw_result(raw)


def _record_repair_proposal(tool, params, old, refusal):
    from ..scheduler.script_repair import current_repair_claim, script_failure

    claim = current_repair_claim()
    if claim is None or tool.agent is None or not old or old.get('scope_layer', 'owner') != 'owner':
        return
    bound = tool.run_params_provider()
    if (getattr(bound, 'source', '') != 'background_main_agent' or bound.task_id != claim.run_id
            or bound.run_id != claim.run_id):
        return
    repo = tool.agent.scheduler_repository
    run = repo.get_active_run(claim.run_id)
    failure = script_failure(run) if run else None
    script_id = params['script_id']
    if (not failure or failure[0] != script_id or run['claim_id'] != claim.claim_id
            or run.get('cancel_requested_at') or run.get('status') != 'running'):
        return
    if refusal is None:
        repo.record_script_repair(claim, {'state': 'published', 'script_id': script_id})
        return

    home = tool.owner_home
    # 使用脚本自己的草稿槽。不能覆盖无关草稿或另一监控仍在等用户确认的修改。
    previous, prior = _repair_draft(home, script_id)
    if previous and prior.get('repair_run_id') != claim.run_id and _repair_slot_reserved(repo, prior):
        refusal.data.update(staged=False, published=False,
            error='此脚本已有另一份修改或暂时无法核实其状态，本轮未覆盖原脚本或草稿。请先核对已有修改。')
        return
    payload = {'repair_job_id': run['job_id'], 'repair_run_id': claim.run_id,
               'base_revision': old['revision'], 'base_logic': _logic_ref(old),
               'options': {key: params[key] for key in ('description', SCRIPT_EFFECTS_KEY, 'interpreter', 'timeout_seconds') if key in params}}
    draft = save_script_repair(home, script_id, payload, params['code'])
    repo.record_script_repair(claim, {'state': 'staged', 'script_id': script_id,
        'payload_blob': draft['payload_blob'], 'code_sha256': draft['code_sha256']})
    message = '本轮没有修改权限，原脚本未变，修改已暂存。系统会请用户决定，请结束本轮，不要重跑、重复发消息或另建脚本。'
    refusal.data.update(error=message, next_action=message, staged=True, published=False)


def _repair_draft(home, script_id):
    draft, payload = read_script_repair(home, script_id)
    if (payload.get('repair_job_id') and payload.get('repair_run_id')
            and isinstance(payload.get('options'), dict) and payload['options'].get('description')):
        return draft, payload
    return draft, {}


def _repair_slot_reserved(repo, prior):
    from ..scheduler.repository import SchedulerRepositoryError

    # 展示视图允许失读时省略草稿，写入必须用已读到的归属核实原轮次确已释放。
    try:
        if not prior or repo.get_active_run(prior['repair_run_id']):
            return True
        job = repo.get_job(prior['repair_job_id'], include_deleted=True)
    except (SchedulerRepositoryError, OSError, ValueError):
        return True
    return job['status'] != 'deleted' and (job.get('script_repair') or {}).get('run_id') == prior['repair_run_id']


def _pending_repairs(tool, script_id):
    if tool.agent is None:
        return []
    from ..scheduler.monitor_state import definition_generation
    from ..scheduler.repository import SchedulerNotFoundError

    try:
        draft, data = _repair_draft(tool.owner_home, script_id)
        if not data:
            return []
        job = tool.agent.scheduler_repository.get_job(data['repair_job_id'])
    except (SchedulerNotFoundError, ValueError, OSError):
        # 过期或损坏的辅助草稿不能妨碍查看正式脚本。
        return []
    if job['status'] != 'paused' or job.get('paused_reason') != 'script_repair':
        return []
    repair = job.get('script_repair') or {}
    if (repair.get('script_id') != script_id or repair.get('generation') != definition_generation(job)
            or repair.get('run_id') != data['repair_run_id'] or repair.get('payload_blob') != draft['payload_blob']
            or repair.get('code_sha256') != draft.get('code_sha256')):
        return []
    return [{'job_id': job['job_id'], 'run_id': repair['run_id'], 'name': job['name'],
             'description': data['options']['description']}]


def _reject_repair(code, message):
    raise AssetActionError(code, {'error': message, 'next_action': message})


def _decide_repair(tool, script_id, decision, old):
    from ..conversation.host_actor import HostActorError, resolve_host_actor
    from ..scheduler.control import authorize_job
    from ..scheduler.monitor_state import definition_generation
    from ..scheduler.repository import SchedulerRepositoryError
    from ..scheduler.tool import _conversation_scope, _monitor_work_guard
    from ..user_space.owner_access import is_foreground_admin_interactive

    agent = tool.agent
    bound = tool.run_params_provider() if callable(tool.run_params_provider) else None
    if agent is None or bound is None or unattended_run(bound):
        _reject_repair('ASSET_CHANGE_APPROVAL_REQUIRED', '只有用户在场时才能决定如何修复，未修改。请等用户回复。')
    repo = agent.scheduler_repository
    action, job_id = decision['decision'], decision['job_id']
    if action not in ('pause', 'approve', 'auto'):
        _reject_repair('INVALID_ARGUMENT', '未修改。请确认用户选择同意修改、以后自动修或先暂停。')
    operation = 'pause' if action == 'pause' else 'resume'
    saved = None
    try:
        job = repo.get_job(job_id)
        thread, _ = _conversation_scope(agent)
        authorize_job(repo, job, resolve_host_actor(agent, thread), home_root=agent.home_paths.root,
                      agent=agent, operation=operation, host_foreground_interactive=is_foreground_admin_interactive(agent))
        repair = job.get('script_repair') or {}
        if (job['status'] != 'paused' or job['paused_reason'] != 'script_repair'
                or repair.get('script_id') != script_id or repair.get('run_id') != decision['run_id']
                or repair.get('generation') != definition_generation(job)):
            _reject_repair('ASSET_REVISION_CONFLICT', '这次修复已失效，未修改。请重新查看脚本和监控，核对待确认的修改。')
        with _monitor_work_guard(agent, operation):
            if action == 'pause':
                updated = repo.pause_job(job_id, expected_version=job['version'])
            else:
                draft, payload = _repair_draft(tool.owner_home, script_id)
                if (not payload or draft['payload_blob'] != repair.get('payload_blob')
                        or not draft.get('code_sha256') or draft['code_sha256'] != repair.get('code_sha256')
                        or payload['repair_job_id'] != job_id or payload['repair_run_id'] != repair['run_id']
                        or not old or old.get('scope_layer', 'owner') != 'owner'
                        or old['revision'] != payload.get('base_revision') or _logic_ref(old) != payload.get('base_logic')):
                    _reject_repair('ASSET_REVISION_CONFLICT', '脚本或暂存的修改已经变化，未覆盖。请查看当前脚本，重新核对后再修改。')
                code = draft['code']
                if not code:
                    _reject_repair('ASSET_HISTORY_BLOB_MISSING', '暂存代码缺失，未修改。请查看当前脚本并重新提出修改。')
                options = payload['options']
                with description_scope(tool.owner_home, 'script', script_id, options['description']):
                    saved = tool._save({**options, 'script_id': script_id, 'code': code,
                                        'expected_revision': payload['base_revision']}, old)
                updated = repo.resume_job(job_id, expected_version=None, repair_decision=action,
                                          expected_repair=repair)
    except HostActorError as exc:
        _reject_repair(exc.error_code, '当前身份无权决定这个监控的修复，未修改。请由创建人在原会话确认。')
    except (SchedulerRepositoryError, OSError, ValueError) as exc:
        if isinstance(exc, AssetActionError):
            raise
        if saved:
            raise AssetActionError('SCHEDULER_REPAIR_RESUME_FAILED', {'committed': True,
                'effect_outcome': 'unknown', 'error': f'脚本已保存，监控恢复未确认（{type(exc).__name__}）。请核对监控状态后恢复，不要重复保存。'}) from exc
        _reject_repair(getattr(exc, 'error_code', 'ASSET_REVISION_CONFLICT'),
                f'修复未完成（{type(exc).__name__}）。请重新查看脚本和监控后再决定。')
    result = {**(saved or {'script_id': script_id, 'saved': False}), 'job_id': job_id,
              'status': updated['status'], 'allow_self_repair': updated.get('allow_self_repair') is True}
    if repair.get('payload_blob'):
        # 调用方已持有脚本的管理写锁。绝不能删掉后来的草稿，清理失败也不退回已提交的决定。
        try:
            delete_draft(tool.owner_home, 'script', script_id, expected=repair)
        except (OSError, ValueError) as exc:
            result['warning'] = f'决定已生效，旧草稿清理失败（{type(exc).__name__}），无需重新确认。'
    return result


class ScriptsTool(BaseTool):
    model_spec = _build_scripts_spec()
    runtime_policy = _policy("scripts", _SCRIPTS_READ_ACTIONS, _SCRIPTS_DANGEROUS_ACTIONS)

    def __init__(
        self,
        owner_home: Path,
        *,
        store=None,
        runner=None,
        workspace_root=None,
        workspace_root_provider=None,
        im_notifier=None,
        runner_options_provider=None,
        run_params_provider=None,
        agent=None,
    ):
        self.agent = agent
        self.owner_home = Path(owner_home).absolute()
        _owner(self.owner_home, store)
        _owner(self.owner_home, runner)
        self.store, self.runner, self.im_notifier = store, runner, im_notifier
        self.workspace_root, self.workspace_root_provider = workspace_root, workspace_root_provider
        self.runner_options_provider = runner_options_provider
        self.run_params_provider = run_params_provider
        self.scheduled_script = None
        self.pre_script_authority = None

    def _change_approval(self, params, action):
        if not callable(self.run_params_provider):
            return None
        return change_approval_error(
            self.owner_home, "script", params["script_id"], params=self.run_params_provider(), action=action
        )

    def _workspace_root(self):
        return (
            self.workspace_root_provider()
            if callable(self.workspace_root_provider)
            else self.workspace_root or getattr(self.runner, "workspace_root", None)
        )

    def _foreground(self):
        bound = self.run_params_provider() if callable(self.run_params_provider) else None
        return bound is not None and not unattended_run(bound)

    @contextlib.contextmanager
    def bind_operation_inputs(self, arguments):
        """先冻结真实执行内容，防止占位后改版导致运行的脚本和防重键不符。"""
        from ..workflows.datasource_runtime import bind_script_execution_record

        if arguments.get("action") != "run" or "test_mode" in arguments or not self._foreground():
            yield None
            return
        params, error = _normalize_legacy_script_params(arguments)
        if error is not None:
            yield error
            return
        key = params["script_id"].strip()
        workspace = self._workspace_root()
        record = _read_run_definition(self._store(for_execution=True), self.owner_home, workspace, key)
        if isinstance(record, tuple):
            result, details = record
            body = {**result.to_dict(), **details, "script_id": key, "stderr": "", "error": result.error_message}
            yield _outcome("scripts", body, False, result.error_code, next_action=result.error_message)
            return
        # 改调用超时、补空参数或只改说明都不能解除原写入的防重。业务输入及凭据目标按实际顺序参与。
        with bind_script_execution_record(self.owner_home, key, workspace, record):
            yield {"action": "run", "script_id": key, "definition": execution_definition_ref(record, kind="script"),
                   "inputs": params.get("inputs") or {}, "credentials": [v.strip() for v in params.get("credentials", [])],
                   "credential_ref": params.get("credential_ref")}

    def can_verify_unknown(self, arguments, result):
        # 只允许前台核对已有操作账的未决外部效果。取消、清理未确认和账本故障仍由原停止门处理。
        details = result.metadata.get("handler_details") or {}
        basis = (details.get("escalation_context") or {}).get("effect_basis")
        return (arguments.get("action") == "run" and "test_mode" not in arguments and self._foreground()
                and result.failure_stage == "effect_reconciliation" and result.reported_error_code != "CANCELLED"
                and result.operation is not None and result.operation.status == "unknown"
                and details.get("started") is True and details.get("cleanup_failed") is False
                and basis in ("undetermined", "delivery_unverified"))

    def effective_resource_scopes(
        self,
        arguments: dict[str, object],
        write_boundary: dict | None,
        workspace_root: object,
    ) -> tuple[str, ...]:
        _ = (write_boundary, workspace_root)
        action = str(arguments.get("action") or "").strip().lower()
        if not action or action in ("find", "view", "run"):
            return ()
        val = arguments.get("script_id")
        if isinstance(val, str) and val.strip():
            clean_id = val.strip().removeprefix("script:").strip()
            if clean_id:
                return (f"script:{clean_id}",)
        return ("script:create",)

    def validate_invocation(self, params, context):
        _ = context
        return _complete_prestart_receipt(params, _validate_scripts_params(self, params))

    def _store(self, *, for_execution=False):
        return self.store if self.store is not None else ScriptStore(
            self.owner_home, workspace_root=self._workspace_root(), for_execution=for_execution)

    def execute_scoped(self, params, context):
        return self.execute(params, context=context)

    def execute(self, params, *, context=None):
        invalid = self.validate_invocation(params, context)
        if invalid is not None:
            return invalid
        norm_params, _ = _normalize_legacy_script_params(params)
        return _complete_prestart_receipt(norm_params, self._execute_validated(norm_params, context))

    def _execute_validated(self, norm_params, context):
        from ..contracts.error_taxonomy import error_contract
        from ..user_space.task_credential_material import (
            build_credential_telemetry,
            classify_credential_exception,
        )
        from ..user_space.task_credential_storage import CredentialInputError
        from .sandbox import SandboxUnavailable

        action = norm_params["action"]
        try:
            data = _with_launch_id(norm_params, _dispatch(self, norm_params, context=context))
            ok = action != "run" or data.get("ok") is True
            next_act = ""
            err_code = ""
            rep_code = ""
            eff_out = ""
            if not ok:
                raw_data_code = str(data.get("error_code") or "").strip()
                if raw_data_code == "SCRIPT_CREDENTIAL_ARTIFACT_BLOCKED":
                    err_code = "ARTIFACT_VALIDATION_FAILED"
                    rep_code = "SCRIPT_CREDENTIAL_ARTIFACT_BLOCKED"
                elif raw_data_code and error_contract(raw_data_code).code == raw_data_code:
                    err_code = raw_data_code
                else:
                    err_code = "COMMAND_FAILED" if data.get("exit_code") not in (None, 0) else "TOOL_RUNTIME_ERROR"
                    if raw_data_code:
                        rep_code = raw_data_code
                rep_code = rep_code or str(data.get("reported_error_code") or "")
                next_act = str(data.get("next_action") or data.get("error_message") or "")
                eff_out = str(data.get("effect_outcome") or ("not_started" if data.get("started") is False else "failed"))
            return _outcome(
                "scripts",
                data,
                ok,
                err_code,
                effect_outcome=eff_out,
                failure_stage="" if ok else str(data.get("failure_stage") or ""),
                next_action=next_act,
                reported_error_code=rep_code,
            )
        except AssetPostCommitReadbackError as exc:
            return _post_commit_failure("scripts", exc, params=norm_params)
        except AssetActionError as exc:
            msg = str(exc.data.get("error_message") or exc.data.get("error") or exc.code)
            body = _with_launch_id(norm_params, {**exc.data, "error_message": msg}, exc)
            return _outcome("scripts", body, False, exc.code, effect_outcome="not_started", next_action=msg)
        except AssetDescriptionError as exc:
            return _description_refusal("scripts", exc)
        except (CredentialInputError, SandboxUnavailable) as exc:
            classified = classify_credential_exception(
                exc,
                tool_name="scripts",
                default_stage="authorization",
                effect_outcome="not_started",
            )
            err_body = {
                "ok": False,
                "exit_code": None,
                "stdout": "",
                "stderr": "",
                "stderr_tail": "",
                "started": False,
                "error": classified["message"],
                "error_message": classified["message"],
                "error_code": classified["error_code"],
                "failure_stage": classified["failure_stage"],
                "effect_outcome": "not_started",
                "next_action": classified["next_action"],
                "credential_execution": build_credential_telemetry(
                    status_code=classified["error_code"],
                    failure_stage=classified["failure_stage"],
                    effect_outcome="not_started",
                    launch_id=str(getattr(exc, "launch_id", "") or ""),
                ),
            }
            return _outcome(
                "scripts",
                _with_launch_id(norm_params, err_body, exc),
                False,
                classified["error_code"],
                effect_outcome="not_started",
                failure_stage=classified["failure_stage"],
                next_action=classified["next_action"],
            )
        except (ValueError, TypeError, KeyError) as exc:
            msg = str(exc)
            if msg.startswith("ASSET_REVISION_CONFLICT:"):
                return _outcome(
                    "scripts",
                    {"error_code": "ASSET_REVISION_CONFLICT", "error": msg, "error_message": msg},
                    False,
                    "TOOL_INVALID_ARGUMENTS",
                    effect_outcome="not_started",
                )
            return _outcome(
                "scripts",
                _with_launch_id(norm_params, {"error": msg, "error_message": msg, "effect_outcome": "not_started"}, exc),
                False,
                "TOOL_INVALID_ARGUMENTS",
                effect_outcome="not_started",
                next_action=msg,
            )
        except (OSError, RuntimeError, ImportError) as exc:
            if isinstance(exc, ToolCancelled) and action == "run":
                return _cancelled_run_outcome(norm_params, exc)
            from ..runtime_errors import compact_error_message, structured_exception_summary

            err_code = "TOOL_UNAVAILABLE" if isinstance(exc, ImportError) else "TOOL_RUNTIME_ERROR"
            msg = compact_error_message(exc)
            eff = "not_started" if action in {"find", "view", "run"} else "failed"
            body = _with_launch_id(
                norm_params,
                {
                    "error": msg,
                    "error_message": msg,
                    "effect_outcome": eff,
                    "error_details": structured_exception_summary(exc, stage="execute"),
                },
                exc,
            )
            return _outcome("scripts", body, False, err_code, effect_outcome=eff, next_action=msg)

    def _dispatch(self, params, *, context=None):
        from ..workflows.script_runner import ScriptRunner

        action, store = params["action"], self._store(for_execution=params["action"] == "run")
        if action == "find":
            errors: list[dict] = []
            rows = _plain(store.list_scripts(errors=errors))
            workspace_root = store.workspace_root if self.store is None else self._workspace_root()
            return _find_scripts(self.owner_home, workspace_root, rows, params, errors)

        script_id = params["script_id"]
        if action == "run":
            # 本次新建的 Store 已从宿主账本取得工作区。读取、冻结和运行使用同一目录；
            # 另注入的 Store 不作授权来源，沙箱与网络策略仍从本次独立的运行快照获取。
            workspace_root = store.workspace_root if self.store is None else self._workspace_root()
            base_runner = self.runner
            if base_runner is None and self.runner_options_provider is not None:
                base_runner = ScriptRunner(self.owner_home, workspace_root=workspace_root, **self.runner_options_provider())
            cred_use = getattr(context, "credential_use", None) if context is not None else None
            if self.pre_script_authority is not None and cred_use is not None:
                cred_use.pre_script_authority = self.pre_script_authority
            auth_check = getattr(context, "execution_authority_check", None) if context is not None else None
            run_params = self.run_params_provider() if callable(self.run_params_provider) else None
            run_id = str(getattr(run_params, "run_id", "") or "")
            run_res, details = execute_fixed_script(
                owner_home=self.owner_home,
                script_id=script_id,
                inputs=params.get("inputs"),
                credential_targets=params.get("credentials"),
                credential_use=cred_use,
                timeout_seconds=params.get("timeout_seconds"),
                run_id=run_id,
                store=store,
                runner=base_runner,
                workspace_root=workspace_root,
                authority_check=auth_check,
                explicit_credential_ref=params.get("credential_ref"),
                offline_test=params.get("test_mode") == "offline",
                scheduled_script=self.scheduled_script,
            )
            envelope: dict[str, object] = {
                "ok": run_res.ok,
                "script_id": script_id,
                "exit_code": run_res.exit_code,
                "stdout": run_res.stdout,
                "stderr": run_res.stderr_tail,
                "stderr_tail": run_res.stderr_tail,
                "error_code": run_res.error_code,
                "error_message": run_res.error_message,
                "started": run_res.started,
                **details,
            }
            if not run_res.ok and run_res.error_message:
                envelope["error"] = run_res.error_message
            return envelope

        try:
            old = store.get_script(script_id)
        except ValueError as exc:
            if "脚本代码文件缺失" in str(exc) and action != "save":
                msg = f'脚本代码缺失：固定脚本 "{script_id}" 的代码文件缺失。请用 scripts(action="save", script_id="{script_id}", ...) 重新保存。'
                raise AssetActionError("ENTRYPOINT_MISSING", {"error": msg, "error_message": msg}) from None
            raise

        if action == "save":
            if "repair" in params:
                return _decide_repair(self, script_id, params["repair"], old)
            refusal = self._change_approval(params, "逻辑修改") if old is not None else None
            try:
                with description_scope(self.owner_home, "script", script_id, params.get("description"), approval_error=refusal):
                    return self._save(params, old)
            except AssetActionError as exc:
                # 只有原存储在锁内确认逻辑变化并拒绝后才能暂存，描述更新不产生提案。
                if exc is refusal:
                    _record_repair_proposal(self, params, old, exc)
                raise

        if old is None:
            if action == "view":
                msg = _script_absent(script_id)
                raise AssetActionError("RESOURCE_NOT_FOUND", {"found": False, "error": msg, "next_action": msg})
            msg = (
                f'脚本不存在：未找到 script_id="{script_id}" 的固定脚本。'
                '请先调用 scripts(action="find", query="...") 查找现成脚本，或用 scripts(action="save", ...) 新建。'
            )
            raise AssetActionError("RESOURCE_NOT_FOUND", {"error": msg, "error_message": msg, "next_action": msg})

        if action == "view":
            owned = old.get("scope_layer", "owner") == "owner"
            block = read_description_block(self.owner_home, "script", script_id) if owned else None
            desc_text = description_view(block)["text"] or str(old.get("summary") or "")
            view_out: dict[str, object] = {
                "script_id": script_id,
                "description": desc_text,
                "code": old["code"],
                SCRIPT_EFFECTS_KEY: script_effects(old),
                "interpreter": old.get("interpreter", "python3"),
                "timeout_seconds": old.get("timeout_seconds", 120),
            }
            recent = store.recent_runs(script_id, limit=5) if (owned and hasattr(store, "recent_runs")) else []
            summary = _plain(old.get("runtime_summary") or {})
            if recent:
                view_out["recent_runs"] = recent
            elif isinstance(summary, dict) and summary.get("run_count"):
                view_out["last_run"] = summary
            if owned and (repairs := _pending_repairs(self, script_id)):
                view_out["pending_repairs"] = repairs
            return view_out

        if action == "delete":
            if (refusal := self._change_approval(params, "删除")) is not None:
                raise refusal
            # 抽屉只由脚本库在同一把锁里、且确实删掉定义后清理；删不掉（如工作区内置脚本）时抽屉原样保留。
            deleted = store.delete_script(script_id)
            return {"deleted": bool(deleted), "script_id": script_id}

        raise ValueError(f"未知脚本 action: {action}")

    # 函数用途: 创建或覆盖保存固定脚本，补齐 12-08 所需的全部描述符默认字段，并兼容 asset_graph_v2_handlers._save_script。
    def _save(self, params, old):
        script_id = params["script_id"]
        prior = _raw(old) if old else {}
        desc_text = str(params.get("description") or "").strip()
        if isinstance(params.get("descriptor"), dict):
            names = {item.name for item in fields(AssetDescriptor)}
            defaults = {key: value for key, value in prior.items() if key in names}
            raw_def = {**defaults, **params["descriptor"]}
        else:
            prior_meta = dict(prior.get("metadata") or {}) if isinstance(prior.get("metadata"), dict) else {}
            prior_meta.pop(DESCRIPTION_KEY, None)
            raw_def = {
                "name": str(prior.get("name") or script_id),
                "summary": desc_text[:200] if desc_text else str(prior.get("summary") or ""),
                "access_targets": list(prior.get("access_targets") or []),
                "data_sources": [],
                "credential_refs": list(prior.get("credential_refs") or []),
                "io_contract": dict(prior.get("io_contract") or {}),
                "tags": list(prior.get("tags") or []),
                "metadata": prior_meta,
            }
            if prior.get("enabled") is False:
                # 停用是 Owner 的运行闸：改说明或代码不能顺手重新启用。
                raw_def["enabled"] = False
        descriptor = asset_descriptor_from_definition(raw_def, script_id, "script")
        metadata, stripped = model_metadata(descriptor.metadata)
        if SCRIPT_EFFECTS_KEY in params:
            metadata[SCRIPT_EFFECTS_KEY] = params[SCRIPT_EFFECTS_KEY]
        descriptor = replace(descriptor, metadata=metadata)
        options = {
            "entrypoint": params.get("entrypoint") or prior.get("entrypoint") or "main.py",
            "interpreter": params.get("interpreter") or prior.get("interpreter") or "python3",
            "timeout_seconds": (
                params["timeout_seconds"]
                if params.get("timeout_seconds") is not None
                else prior.get("timeout_seconds", 120)
            ),
        }
        if options["interpreter"] not in ("python3", "bash", "sh"):
            raise ValueError("只支持python3/bash/sh解释器")
        code = params.get("code") if params.get("code") is not None else prior.get("code")
        if not isinstance(code, str) or not code:
            raise ValueError("代码必须为非空文本")
        save_kwargs = dict(options)
        if "expected_revision" in params and params["expected_revision"] is not None:
            save_kwargs["expected_revision"] = params["expected_revision"]
        changed = bool(prior) and script_logic_changed(prior, descriptor.to_dict() | options | {"code": code})
        note = monitor_content_update_note(self.owner_home, "script", script_id) if changed else ""
        saved = _plain(self._store().save_script(descriptor, code, **save_kwargs))
        if changed and self.agent is not None:
            _record_repair_proposal(self, params, old, None)
        if params.get("_host_registration") is True:
            result = saved | {"stripped_metadata_keys": stripped}
            if note:
                result["monitor_usage_note"] = note
            return result
        out: dict[str, object] = {
            "saved": True,
            "script_id": script_id,
            "description": desc_text,
            "interpreter": saved.get("interpreter", options["interpreter"]),
            "timeout_seconds": saved.get("timeout_seconds", options["timeout_seconds"]),
            "revision": saved.get("revision", 1),
            SCRIPT_EFFECTS_KEY: script_effects(saved),
            "test_hint": ("只读脚本可直接 run 试跑，失败后根据 stderr 和退出码修正再试。"
                          if script_effects(saved) == "read_only" else _OFFLINE_TRIAL_HINT),
        }
        if note:
            out["monitor_usage_note"] = note
        return out
