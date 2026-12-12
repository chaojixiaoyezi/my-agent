
from __future__ import annotations

"""enforces subagent write scopes before mutating filesystem tools run.

这个文件是一道真正的写入门禁。
prompt 里说'只能写这个目录'只是提醒，真正防止越界写文件的是这里的路径检查。
它会检查允许目录、禁止目录、锁定文件，确保子代理不能改不该改的地方。
"""

# LLM: 本模块是文件写工具的结构化路径裁决层；路径规则按最具体条目优先，且不能从 prompt 推导权限。
# 模块用途: 在真正写文件前统一核对允许目录、禁止目录和锁定文件，避免子代理越界或被矛盾祖先规则误伤。

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..common.owner_memory import (
    CHILD_MEMORY_REFUSAL,
    CHILD_MEMORY_WRITE_DENIED,
    owner_memory_target,
)
from ..contracts import file_write_policy
from ..contracts.file_write_policy import FileWritePolicy
from ..contracts.gates.models import GateDecision
from ..path_access_policy import (
    HOST_FILE_DENIAL_CODES,
    PathAccessPolicy,
    data_root_from_boundary,
    frozen_tool_external_roots,
)

# 原导入入口复用同一份内置文件写声明。
APPLY_PATCH_NAME = file_write_policy.APPLY_PATCH_NAME
BUILTIN_FILE_WRITE_POLICIES = file_write_policy.BUILTIN_FILE_WRITE_POLICIES
EDIT_FILE_NAME = file_write_policy.EDIT_FILE_NAME
WRITE_FILE_NAME = file_write_policy.WRITE_FILE_NAME
WRITE_TOOL_NAMES = file_write_policy.WRITE_TOOL_NAMES
WRITE_TOOL_ORDER = file_write_policy.WRITE_TOOL_ORDER
file_write_paths = file_write_policy.file_write_paths


# LLM: 原边界的纯值投影；普通禁止根可被更具体授权覆盖，绝对保护不可覆盖，不能混成同一个 deny 列表。
# 类用途: 将进程沙箱两类写限制一起传递，减少启动接口参数，同时保留各自优先级。
@dataclass(frozen=True)
class SandboxWriteProtection:
    absolute_paths: tuple[Path, ...] = ()
    denied_roots: tuple[Path, ...] = ()

# 写边界路径最多 4096 字符：超长路径拒绝，防异常输入。
_MAX_BOUNDARY_PATH_CHARS = 4096
_INTERNAL_OUTPUT_JSON_NAME = "output.json"
# 正在运行的 my-agent 安装目录（宿主结构化事实，见 agent_core/runtime_write_guards）。它不属于写入范围键：
# 只额外拒绝落在安装目录里的写入，不会把原本不限范围的调用变成“没有 allowed_write_roots 就全拒”。
RUNTIME_INSTALL_ROOTS_KEY = "runtime_install_roots"
_WRITE_SCOPE_BOUNDARY_KEYS = frozenset(
    {
        "allowed_write_roots",
        "capability_write_roots",
        "forbidden_write_roots",
        "locked_files",
        "output_json",
        "product_write_roots",
        "task_dir",
    }
)


# LLM: 写边界的拒绝结果：仍是给模型看的消息字符串（原调用方按 str 用、按空串判放行不变），另带结构化拒绝码 code。路径门拒在
#   宿主托管文件或授权控制目录上时保留原码，其余拒绝是 WRITE_FORBIDDEN。调用方只读 code，
#   不从消息文字反推（registry_invoke._write_boundary_denied、action_policy._task_boundary_decision）。
# 类用途: 写边界拒绝消息，附带要上报的错误码。
class WriteBoundaryDenial(str):
    code: str
    details: dict[str, Any]
    gate: GateDecision | None

    # 函数用途: 用消息、结构化码和可选结构化细节构造拒绝结果。
    def __new__(
        cls,
        message: str,
        code: str = "WRITE_FORBIDDEN",
        *,
        details: dict[str, Any] | None = None,
        gate: GateDecision | None = None,
    ) -> WriteBoundaryDenial:
        denial = super().__new__(cls, message)
        denial.code = code
        denial.details = dict(details or {})
        denial.gate = gate
        return denial


# LLM: 只读结构化 code；不是 WriteBoundaryDenial（旧调用方自己拼的字符串）时按 WRITE_FORBIDDEN。
# 函数用途: 取写边界拒绝结果要上报的错误码。
def write_boundary_error_code(error: str) -> str:
    return getattr(error, "code", "") or "WRITE_FORBIDDEN"


# 函数用途: 将允许写根规范化为去重后的绝对 POSIX 路径列表，最多保留 max_roots 条。
def normalize_write_guidance_roots(
    allowed_roots: Iterable[object],
    *,
    workspace_root: Path | None = None,
    max_roots: int = 5,
) -> tuple[list[str], int]:
    normalized: list[str] = []
    seen: set[str] = set()
    base = workspace_root.resolve(strict=False) if workspace_root is not None else None
    for raw in allowed_roots or ():
        text = str(raw or "").strip()
        if not text:
            continue
        candidate = Path(text).expanduser()
        if not candidate.is_absolute():
            if base is None:
                continue
            candidate = base / candidate
        posix = candidate.resolve(strict=False).as_posix()
        if posix not in seen:
            seen.add(posix)
            normalized.append(posix)
    total = len(normalized)
    return normalized[: max(0, max_roots)], total


def _normalize_denied_path_text(denied_path: object, *, workspace_root: Path | None = None) -> str:
    if isinstance(denied_path, Path):
        return denied_path.resolve(strict=False).as_posix()
    text = str(denied_path or "").strip()
    if not text:
        return ""
    if "://" in text:
        return text
    candidate = Path(text).expanduser()
    if not candidate.is_absolute():
        if workspace_root is None:
            return text.replace("\\", "/")
        candidate = workspace_root.resolve(strict=False) / candidate
    return candidate.resolve(strict=False).as_posix()


# LLM: PD-3 写禁止结构化修复引导——绝不放宽权限，只把实际允许的最多 5 个写根、零副作用事实与下一步动作
#   （repair_tool_arguments）返回给模型，供 write_boundary 与写工具共用，消除盲目重试。
# 函数用途: 构造统一的 WRITE_FORBIDDEN 文本消息、结构化 result_envelope 与 next_action。
def build_write_forbidden_response(
    base_message: str,
    *,
    denied_path: object = "",
    allowed_roots: Iterable[object] = (),
    workspace_root: Path | None = None,
    max_roots: int = 5,
) -> tuple[str, dict[str, Any], str]:
    capped_roots, total_roots = normalize_write_guidance_roots(
        allowed_roots, workspace_root=workspace_root, max_roots=max_roots
    )
    denied_text = _normalize_denied_path_text(denied_path, workspace_root=workspace_root)
    allowed_preview = ", ".join(capped_roots) if capped_roots else "none"
    extra_note = f" (total_allowed_roots={total_roots})" if total_roots > len(capped_roots) else ""
    guidance = (
        f"denied_path={denied_text or 'unknown'}; "
        f"allowed={allowed_preview}{extra_note}; "
        "recommended_action=repair_tool_arguments; "
        "side_effect=not_started。"
        "未执行写入，请先检查目标路径或改用允许写根内的路径后重新调用工具。"
    )
    stripped_base = str(base_message or "").strip()
    message = f"{stripped_base} | {guidance}" if stripped_base else guidance
    details: dict[str, Any] = {
        "denied_path": denied_text,
        "allowed_roots": capped_roots,
        "total_allowed_roots": total_roots,
        "side_effect": "not_started",
        "recommended_action": "repair_tool_arguments",
        "retryable": False,
    }
    envelope: dict[str, Any] = {
        **details,
        "error_details": dict(details),
    }
    return message, envelope, "repair_tool_arguments"


def _write_forbidden_denial(
    base_message: str,
    *,
    denied_path: Path,
    allowed_roots: Iterable[object],
    workspace_root: Path,
    gate: GateDecision | None = None,
) -> WriteBoundaryDenial:
    message, envelope, _ = build_write_forbidden_response(
        base_message,
        denied_path=denied_path,
        allowed_roots=allowed_roots,
        workspace_root=workspace_root,
    )
    code = gate.finding_codes[0] if gate is not None else "WRITE_FORBIDDEN"
    return WriteBoundaryDenial(message, code, details=envelope["error_details"], gate=gate)


def _path_text(raw_path: object, *, label: str = "path") -> str:
    if raw_path is None:
        raise ValueError(f"{label} 参数缺失")
    if not isinstance(raw_path, (str, Path)):
        raise ValueError(f"{label} 参数必须是字符串路径")
    text = str(raw_path).strip()
    if not text:
        raise ValueError(f"{label} 不能为空")
    if len(text) > _MAX_BOUNDARY_PATH_CHARS:
        raise ValueError(f"{label} 过长，最多 {_MAX_BOUNDARY_PATH_CHARS} 个字符")
    if any(ord(char) < 32 for char in text):
        raise ValueError(f"{label} 包含不支持的控制字符")
    # Normalize path separators to forward slashes for cross-platform consistency
    text = text.replace("\\", "/")
    return text


def _missing_write_target(policy: FileWritePolicy, params: dict[str, Any]) -> WriteBoundaryDenial:
    parameter = policy.path_parameter or policy.patch_parameter
    value = params.get(parameter)
    if isinstance(value, str):
        state = "no_declared_paths" if value.strip() else "blank"
    else:
        state = "missing" if parameter not in params else type(value).__name__
    if policy.path_parameter:
        required = f'请传入允许写根内的文件路径，例如 {{"{parameter}": "result.txt"}}。'
    else:
        required = f'请在 {parameter} 中提供带有文件路径的补丁，例如文件头 "*** Add File: result.txt"。'
    message = f"写入未开始。参数 {parameter} 未声明有效目标（实际类型或状态：{state}）。{required}"
    return WriteBoundaryDenial(message, "TOOL_INVALID_ARGUMENTS", details={
        "parameter": parameter, "value_state": state, "side_effect": "not_started",
        "recommended_action": "repair_tool_arguments", "retryable": False,
    })


# LLM: Dangerous-path policy applies to every filesystem mutation; the narrower task boundary
# is optional, but once any structured scope field exists, missing/empty allowed roots fail closed.
#   路径门用 PathAccessPolicy.check_write（含 H3 宿主配置拒写），与插件写入上下文 workspace_write_context 保持同一裁决。
# 函数用途: 在文件写入前先守全局危险路径和宿主配置，再按当前任务的结构化允许、禁止和锁定范围裁决。
def validate_write_boundary(
    tool_name: str,
    params: dict[str, Any],
    *,
    workspace_root: Path,
    workspace_roots: list[Path] | None = None,
    path_access_mode: str = "normal",
    path_dangerous_roots: list[str] | None = None,
    owner_scope_root: str = "",
    write_boundary: dict[str, object] | None,
    file_write: FileWritePolicy | None = None,
    resolved_effect: str = "mutating",
) -> str:

    file_write = file_write or BUILTIN_FILE_WRITE_POLICIES.get(tool_name)
    if file_write is None:
        return ""

    if not isinstance(params, dict):
        return "写入被阻止: 工具参数必须是 JSON 对象。"
    raw_paths = file_write_paths(file_write, params)
    if not raw_paths:
        # 仅宿主的结构化效果策略可以证明同一工具的当前调用是只读分支。
        return "" if resolved_effect == "read_only" else _missing_write_target(file_write, params)

    write_boundary = write_boundary or {}
    enforces_scope = _boundary_enforces_write_scope(write_boundary)
    roots = _normalized_workspace_roots(workspace_root, workspace_roots)
    # 数据根取写边界里宿主解析出的 owner home（H3 二审：与文件工具同一来源，不能只看环境变量）。
    path_policy = PathAccessPolicy.from_values(mode=path_access_mode, dangerous_roots=path_dangerous_roots,
                                               owner_scope_root=owner_scope_root,
                                               agent_home_root=data_root_from_boundary(write_boundary),
                                               foreground_admin_full_access=write_boundary.get("foreground_admin_full_access") is True)
    external_roots = frozen_tool_external_roots(write_boundary, owner_scope_root, purpose="write") if owner_scope_root else ()
    allowed_roots = _boundary_paths(write_boundary.get("allowed_write_roots"), workspace_root, roots)
    for raw_path in raw_paths:
        try:
            target = _resolve_boundary_path(raw_path, workspace_root, roots)
        except ValueError as exc:
            return f"写入被阻止: {exc}"
        memory_owner = write_boundary.get("child_memory_owner")
        if memory_owner and owner_memory_target(Path(str(memory_owner)), target):
            return WriteBoundaryDenial(CHILD_MEMORY_REFUSAL, CHILD_MEMORY_WRITE_DENIED)
        access_decision = path_policy.check_with_external_roots(target, external_roots)
        if access_decision.allowed:
            access_decision = path_policy.host_write_decision(target)
        if not access_decision.allowed:
            code = access_decision.code
            base_msg = f"写入被阻止: {access_decision.message}"
            gate = None
            if code == "PATH_ADMIN_GRANTS_BLOCKED":
                # 写门先返回时，沿用路径预检回执，避免重复解析目标。
                gate = GateDecision.deny(
                    "path_url_command",
                    code,
                    evidence={
                        "field": file_write.path_parameter or file_write.patch_parameter,
                        "resolved_path": str(target),
                        "dangerous_root": access_decision.dangerous_root,
                    },
                    recommended_action="repair_tool_call",
                )
            elif code in HOST_FILE_DENIAL_CODES:
                return WriteBoundaryDenial(base_msg, code)
            return _write_forbidden_denial(
                base_msg,
                denied_path=target,
                allowed_roots=allowed_roots if enforces_scope else roots,
                workspace_root=workspace_root,
                gate=gate,
            )
        install_error = _runtime_install_error(
            target,
            write_boundary,
            workspace_root,
            allowed_roots=allowed_roots if enforces_scope else roots,
        )
        if install_error:
            return install_error
        if not enforces_scope:
            continue
        allowed_error = _allowed_boundary_error(
            target,
            allowed_roots,
            workspace_root,
            scope_declared=_boundary_enforces_write_scope(write_boundary),
        )
        if allowed_error:
            return allowed_error
        internal_output_error = _internal_output_json_error(
            target, write_boundary, workspace_root, roots, allowed_roots=allowed_roots
        )
        if internal_output_error:
            return internal_output_error
        forbidden_error = _forbidden_boundary_error(target, allowed_roots, write_boundary, workspace_root)
        if forbidden_error:
            return forbidden_error
        locked_error = _locked_boundary_error(target, write_boundary, workspace_root, allowed_roots=allowed_roots)
        if locked_error:
            return locked_error
    return ""


# LLM: Runtime audit metadata alone must not invent a workspace allowlist, while any genuine
# path-boundary field activates fail-closed write-scope enforcement.
# 函数用途: 区分“只有运行账本”与“已经声明路径围栏”的边界对象。
def _boundary_enforces_write_scope(write_boundary: dict[str, object]) -> bool:
    if not write_boundary:
        return False
    return any(key in write_boundary for key in _WRITE_SCOPE_BOUNDARY_KEYS)


def declared_write_paths(tool_name: str, params: dict[str, Any]) -> list[str]:
    """Return only paths explicitly declared by a filesystem mutation call."""

    return file_write_paths(BUILTIN_FILE_WRITE_POLICIES.get(tool_name), params)


def _internal_output_json_error(
    target: Path,
    write_boundary: dict[str, object],
    workspace_root: Path,
    workspace_roots: list[Path],
    *,
    allowed_roots: list[Path] | None = None,
) -> str:
    output_refs = _boundary_paths([write_boundary.get("output_json")], workspace_root, workspace_roots)
    if not output_refs or target == output_refs[0]:
        return ""
    if target.name != _INTERNAL_OUTPUT_JSON_NAME:
        return ""
    product_roots = _boundary_paths(write_boundary.get("product_write_roots"), workspace_root, workspace_roots)
    if not any(target.is_relative_to(root) for root in product_roots):
        return ""
    base_msg = (
        "内部结果文件写入被阻止: output.json 是子代理 runner 的收口/验收文件，"
        "不能写进用户产物目录，避免污染 deliverables。"
        f" target={_display_path(target, workspace_root)} "
        f"execution_context.output_json={output_refs[0]}"
    )
    return _write_forbidden_denial(
        base_msg,
        denied_path=target,
        allowed_roots=allowed_roots or (),
        workspace_root=workspace_root,
    )


def _allowed_boundary_error(
    target: Path,
    allowed_roots: list[Path],
    workspace_root: Path,
    *,
    scope_declared: bool,
) -> str:
    if not allowed_roots:
        if not scope_declared:
            return ""
        return _write_forbidden_denial(
            "写入被阻止: 当前任务没有有效的 allowed_write_roots，按安全默认拒绝写入。",
            denied_path=target,
            allowed_roots=(),
            workspace_root=workspace_root,
        )
    if any(target.is_relative_to(root) for root in allowed_roots):
        return ""
    base_msg = (
        "写入被阻止: 目标路径不在 allowed_write_roots 内。"
        f" target={_display_path(target, workspace_root)}"
    )
    return _write_forbidden_denial(
        base_msg,
        denied_path=target,
        allowed_roots=allowed_roots,
        workspace_root=workspace_root,
    )


def _forbidden_boundary_error(
    target: Path,
    allowed_roots: list[Path],
    write_boundary: dict[str, object],
    workspace_root: Path,
) -> str:
    forbidden_roots = _boundary_paths(write_boundary.get("forbidden_write_roots"), workspace_root)
    for root in forbidden_roots:
        if _forbidden_root_blocks_target(target, root, allowed_roots):
            base_msg = (
                "写入被阻止: 目标路径落在 forbidden_write_roots 内。"
                f" target={_display_path(target, workspace_root)} forbidden={_display_path(root, workspace_root)}"
            )
            return _write_forbidden_denial(
                base_msg,
                denied_path=target,
                allowed_roots=allowed_roots,
                workspace_root=workspace_root,
            )
    return ""


# LLM: 路径优先级对齐 会话运行时 FileSystemSandboxPolicy：命中目标的最具体条目生效，
# 同层冲突时 deny 胜出；宽泛家目录保护不能吞掉更窄的结构化交付授权。
# 函数用途: 比较命中目标的允许/禁止目录层级；更窄的明确授权可穿过祖先保护，同层或更窄的禁止规则仍拦截。
def _forbidden_root_blocks_target(target: Path, root: Path, allowed_roots: list[Path]) -> bool:
    if not target.is_relative_to(root):
        return False
    matching_allowed = [aroot for aroot in allowed_roots if target.is_relative_to(aroot)]
    if not matching_allowed:
        return True
    allowed_specificity = max(len(aroot.parts) for aroot in matching_allowed)
    return len(root.parts) >= allowed_specificity


# LLM: 文件门与 OS 投影共用最具体路径及同层 deny 优先；仅处理普通范围，安装/锁/宿主绝对保护由调用方最后覆盖。
# 函数用途: 把正式读写根排成从宽到窄的规则，供挂载和 Seatbelt 表达与文件工具相同的裁决。
def ordered_write_scope_roots(
    allowed_roots: tuple[Path, ...], forbidden_roots: tuple[Path, ...],
) -> tuple[tuple[Path, bool], ...]:
    rules = {(Path(root).resolve(strict=False), True) for root in allowed_roots}
    rules.update((Path(root).resolve(strict=False), False) for root in forbidden_roots)
    return tuple(sorted(rules, key=lambda item: (len(item[0].parts), str(item[0]), not item[1])))


# LLM: 安装目录保护与写入范围无关、也不受“更具体的允许目录胜出”影响：命中就拒，Full Access 同样生效。
# 函数用途: 拒绝改写正在运行的 my-agent 安装目录，提示去开发工作树改代码。
def _runtime_install_error(
    target: Path,
    write_boundary: dict[str, object],
    workspace_root: Path,
    *,
    allowed_roots: list[Path] | None = None,
) -> str:
    for root in _boundary_paths(write_boundary.get(RUNTIME_INSTALL_ROOTS_KEY), workspace_root):
        if target.is_relative_to(root):
            base_msg = (
                "写入被阻止: 目标位于正在运行的 my-agent 安装目录，部署会整体替换它，不能直接修改。"
                f" target={_display_path(target, workspace_root)}；改自身代码请在配置的开发工作树里改。"
            )
            return _write_forbidden_denial(
                base_msg,
                denied_path=target,
                allowed_roots=allowed_roots or (),
                workspace_root=workspace_root,
            )
    return ""


def _locked_boundary_error(
    target: Path,
    write_boundary: dict[str, object],
    workspace_root: Path,
    *,
    allowed_roots: list[Path] | None = None,
) -> str:
    locked_paths = _boundary_paths(write_boundary.get("locked_files"), workspace_root)
    for locked in locked_paths:
        if target == locked or target.is_relative_to(locked):
            base_msg = (
                "写入被阻止: 目标路径已被 locked_files 锁定。"
                f" target={_display_path(target, workspace_root)} locked={_display_path(locked, workspace_root)}"
            )
            return _write_forbidden_denial(
                base_msg,
                denied_path=target,
                allowed_roots=allowed_roots or (),
                workspace_root=workspace_root,
            )
    return ""


def resolved_write_roots(
    write_boundary: dict[str, Any] | None,
    workspace_root: Path,
) -> list[Path]:
    """权威归一化 allowed_write_roots（与写边界校验同一解析器）。

    seq 248 #6：shell 类工具按此锁定 workspace-wide 写根——bwrap 沙箱允许写
    全部 allowed_write_roots，锁不能只覆盖 working_dir（只锁 cwd 的假安全）。
    """
    if not write_boundary:
        return []
    return _boundary_paths(
        write_boundary.get("allowed_write_roots"), workspace_root
    )


def _boundary_paths(
    raw_paths: object,
    workspace_root: Path,
    workspace_roots: list[Path] | None = None,
) -> list[Path]:
    if not isinstance(raw_paths, list):
        return []
    paths: list[Path] = []
    for raw in raw_paths:
        try:
            paths.append(_resolve_boundary_path(raw, workspace_root, workspace_roots))
        except ValueError:
            continue
    return paths


def _resolve_boundary_path(
    raw_path: object,
    workspace_root: Path,
    workspace_roots: list[Path] | None = None,
) -> Path:
    text = _path_text(raw_path)
    root = workspace_root.resolve(strict=False)
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ValueError("路径解析失败，请检查路径是否有效。") from exc
    return resolved


def _normalized_workspace_roots(primary: Path, roots: list[Path] | None) -> list[Path]:
    resolved: list[Path] = []
    for raw in [primary, *(roots or [])]:
        path = Path(raw).resolve(strict=False)
        if path not in resolved:
            resolved.append(path)
    return resolved


def _display_path(path: Path, workspace_root: Path) -> str:
    try:
        return str(path.relative_to(workspace_root)).replace("\\", "/")
    except ValueError:
        return str(path).replace("\\", "/")
