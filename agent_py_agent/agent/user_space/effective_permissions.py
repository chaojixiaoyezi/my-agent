# LLM: 本人有效权限快照只读原权威：permissions.json、tool_policy.json、W2 策略集合、本地账号登记与常驻 Agent 的工具快照；
#   每次调用现读（W2 沿原 V13 读取），不缓存、不写盘、不构造 Agent、不调模型。缺失/损坏文件沿原诊断码标不可用，
#   不按默认值补出放行；非管理员不披露宿主绝对路径、凭据或其它 owner 的配置。
# 模块用途: 为 self_map(section="permissions") 与 GET /client/my-permissions 生成同一份规范只读权限快照。
from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping
from pathlib import Path

from ..common.nofollow_fs import NoFollowPathError
from ..contracts.gates.network_safety import PERMANENT_BLOCKED_HOSTS, PERMANENT_BLOCKED_NETWORKS
from ..settings.defaults import config_value_or_default
from .owner_access import is_complete_local_admin_owner, resolve_owner_scope_and_access
from .owner_policy import (
    _dict_value,
    _effective_network_enabled,
    _read_owner_policy_bytes,
    _string_tuple,
    network_disabled_tools,
    read_owner_network_permissions,
    resolve_effective_owner_policy,
)

EFFECTIVE_PERMISSIONS_SCHEMA = "effective-permissions.v1"
_CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,}$")
_SCOPE_KINDS = ("domain_allow", "domain_deny", "path_allow", "path_deny")
_TASK_NETWORK_MODES = ("inherit", "none", "allowlist")
_COMMAND_DECISIONS = frozenset({"allow", "ask", "deny", "judge"})
_TOOL_DEFAULT_DECISIONS = frozenset({"inherit", "allow", "ask", "deny"})
# 网络分块失败关闭时显式置空的取值字段；不得出现推测的 enabled/mode。
_NETWORK_UNKNOWN = {"enabled": None, "effective_mode": None, "egress": None}
# 审批状态不可用时文件有效档位的失败关闭取值：owner 墙开启、不给出任何访问档位（因此不会是 full-access）。
_FILESYSTEM_FAIL_CLOSED = {"scope": "owner_home", "owner_wall": True, "access_mode": None, "path_access_mode": None}

# 各不可用分块的固定下一步；只说明修复入口，不回显文件正文或宿主路径。
_PERMISSIONS_NEXT = "请宿主管理员核对并修复本 owner 的 permissions.json（schema permissions.v1）；修复前网络按关闭处理，本视图不补默认放行。"
_TOOL_POLICY_NEXT = "请宿主管理员核对并修复本 owner 的 tool_policy.json（schema tool-policy.v1）；修复前工具执行按审批不可用拒绝，本视图不补默认值。"
_APPROVAL_NEXT = "请部署者修复共享 capability 审批默认配置；修复前不按任何模式放宽。"
_W2_NEXT = "请稍后重读；仍失败时由宿主管理员检查本 owner 的 W2 策略集合（data/business_v13），本视图不把坏集合当作无规则。"
_CAPABILITY_NEXT = "能力清单来自已加载的本人 Agent；先在任一会话中与本人代理对话一次，再重读本视图。本视图不会为读取而启动 Agent。"


# LLM: 唯一构建入口；home 必须是宿主已解析的本人 owner 路径，tool_snapshot_reader 与 owner_policy 只在本人 Agent 已常驻时
#   由调用方传入（owner_policy 即运行时裁决所用、构造时冻结的那份；冷 owner 传 None 时现读原 owner 策略文件）。
#   child/隔离调用不应调用本函数（见 self_map_paths 的冻结边界分支）；结果只含 JSON 原生类型，两个读口共用本函数。
# 函数用途: 现读本人各权限权威并合成一份规范只读快照，任一来源失败只把对应分块标为不可用。
def build_effective_permissions(home: object, config: object, *, tool_snapshot_reader=None,
                                owner_policy: object | None = None) -> dict[str, object]:
    admin = is_complete_local_admin_owner(home)
    capability = _deployment_capability(home)
    network, permissions = _permissions_sections(home)
    tools, approval = _tool_policy_sections(home, network, capability)
    snapshot = {
        "schema_version": EFFECTIVE_PERMISSIONS_SCHEMA,
        "scope": "self",
        "read_only": True,
        "identity": _identity_section(home, admin),
        "network": network,
        "private_hosts": _private_hosts_section(config, network, admin),
        "baseline_denials": _baseline_section(),
        "filesystem": _filesystem_section(home, config, owner_policy, permissions, network, approval, admin),
        "approval": approval,
        "tools": tools,
        "policy_rules": _policy_rules_section(home, admin, capability),
        "capabilities": _capabilities_section(tool_snapshot_reader),
    }
    snapshot["unavailable_sections"] = sorted(key for key, value in snapshot.items()
                                              if isinstance(value, dict) and value.get("state") == "unavailable")
    return snapshot


# LLM: 共享部署 capability 配置一次读取供审批默认与 W2 开关共用；坏配置返回 None，由各分块失败关闭。
# 函数用途: 读取并校验共享部署审批/开关配置。
def _deployment_capability(home: object):
    from .approval_mode import ApprovalModeError, deployment_approval_config

    try:
        return deployment_approval_config(home)
    except ApprovalModeError:
        return None


# LLM: 不可用分块固定形状：原诊断码、文件状态与下一步；查询本身没有副作用，因此 effect_outcome 恒为 not_started。
# 函数用途: 生成一个失败关闭的分块描述，不含任何推测出的权限值。
def _unavailable(code: str, document_state: str, next_action: str,
                 fields: Mapping[str, object] | None = None) -> dict[str, object]:
    return {"state": "unavailable", "error_code": code, "document_state": document_state,
            "effect_outcome": "not_started", "next_action": next_action, **(fields or {})}


# LLM: owner_id 沿宿主 home 身份；缺身份字段的规范 main 路径与原 owner_network_scope 同一兜底，不从正文推断。
# 函数用途: 返回本 owner 的规范编号。
def _owner_id(home: object) -> str:
    owner_id = str(getattr(home, "owner_id", "") or "")
    root = getattr(home, "root", None)
    if (not owner_id and not getattr(home, "owner_provider", "") and not getattr(home, "owner_kind", "")
            and isinstance(root, Path) and getattr(home, "owner_home_dir", None) == root / "owners" / "local" / "main"):
        return "local/main"
    return owner_id


# LLM: 审计组资格只认原 require_audit_group_member 实时裁决；非 local owner 结构上不能入组，不做 IO。
#   原门拒绝（含账号停用、登记损坏）一律记为非成员并保留原码，绝不把读失败当成员。
# 函数用途: 返回身份、角色及审计组成员事实。
def _identity_section(home: object, admin: bool) -> dict[str, object]:
    owner_id = _owner_id(home)
    provider = str(getattr(home, "owner_provider", "") or "")
    kind = str(getattr(home, "owner_kind", "") or "")
    audit = {"member": False, "source": "owner_kind"}
    if provider == "local" and owner_id:
        from ..audit_group.access_policy import AuditGroupError, require_audit_group_member

        try:
            require_audit_group_member(getattr(home, "root", None), owner_id)
            audit = {"member": True, "source": "audit_group.require_audit_group_member"}
        except AuditGroupError as error:
            audit = {"member": False, "source": "audit_group.require_audit_group_member", "reason_code": error.code}
        except OSError:
            audit = {"member": False, "source": "audit_group.require_audit_group_member", "reason_code": "STORE_UNAVAILABLE"}
    return {"state": "known", "owner_id": owner_id, "provider": provider, "owner_kind": kind,
            "role": "admin" if admin else "group" if kind == "group" else "user",
            "groups": ["audit_group"] if audit["member"] else [], "audit_group": audit}


# LLM: 与管理员网络视图、执行侧复核同一读口 read_owner_network_permissions（nofollow、原诊断码）；
#   文件缺失在执行侧沿初始化默认，但本视图按要求标 OWNER_PERMISSIONS_UNAVAILABLE，不显示 enabled 推测值。
# 函数用途: 读取 permissions.json 一次，返回网络分块和供文件分块复用的原文档。
def _permissions_sections(home: object) -> tuple[dict[str, object], dict[str, object] | None]:
    try:
        snapshot, policy = read_owner_network_permissions(home.root, _owner_id(home))
    except FileNotFoundError:
        # 冷 owner 的目录尚未建立：文档不存在而非读坏，仍按原码标不可用。
        return _unavailable("OWNER_PERMISSIONS_UNAVAILABLE", "absent", _PERMISSIONS_NEXT, _NETWORK_UNKNOWN), None
    except (OSError, TypeError, ValueError, AttributeError):
        return _unavailable("OWNER_PERMISSIONS_UNAVAILABLE", "unreadable", _PERMISSIONS_NEXT, _NETWORK_UNKNOWN), None
    error = snapshot.report.load_error
    if error is not None:
        code = str(error.get("error_code") or "OWNER_PERMISSIONS_INVALID")
        state = "invalid" if code == "OWNER_PERMISSIONS_INVALID" else "unreadable"
        return _unavailable(code, state, _PERMISSIONS_NEXT, _NETWORK_UNKNOWN), None
    if snapshot.digest == "absent" or policy is None:
        return _unavailable("OWNER_PERMISSIONS_UNAVAILABLE", "absent", _PERMISSIONS_NEXT, _NETWORK_UNKNOWN), None
    payload = snapshot.report.payload
    enabled = _effective_network_enabled(payload, None)
    egress = {"mode": policy.mode, "allow": list(policy.allow), "deny": list(policy.deny),
              "denied_ports": list(policy.denied_ports), "source": policy.source}
    return {"state": "known", "source": "owner_permissions", "enabled": enabled,
            "effective_mode": policy.mode if enabled else "disabled", "egress": egress if enabled else None}, payload


# LLM: 宿主全局内网授权只在本人出站模式为 open/public_only 且网络开启时参与裁决；不适用时普通用户只见数量。
# 函数用途: 汇总本人可见的 allowed_private_hosts 授权，不读取其它 owner 或网络。
def _private_hosts_section(config: object, network: dict[str, object], admin: bool) -> dict[str, object]:
    raw = config_value_or_default(config, "allowed_private_hosts") or ()
    hosts = list(dict.fromkeys(item for item in raw if isinstance(item, str) and item))
    applies = network.get("enabled") is True and network.get("effective_mode") in {"open", "public_only"}
    visible = admin or applies
    return {"state": "known", "source": "host_config.allowed_private_hosts", "applies_to_owner": applies,
            "count": len(hosts), "entries": hosts if visible else None,
            "entries_visibility": "visible" if visible else "withheld_not_applicable"}


# LLM: 永久拦截是原网络闸常量，任何模式、allow 或私网授权都不能解除；这里只投影，不另建规则表。
# 函数用途: 返回不可覆盖的基线拒绝摘要。
def _baseline_section() -> dict[str, object]:
    return {"state": "known", "source": "network_safety.permanent", "overridable": False,
            "blocked_hosts": sorted(PERMANENT_BLOCKED_HOSTS),
            "blocked_networks": [str(network) for network in PERMANENT_BLOCKED_NETWORKS],
            "gateway_endpoint": "always_blocked", "allowed_schemes": ["http", "https"]}


# LLM: 有效档位只走运行时同一条链：approval_mode.permission_config(本人现行配置) → owner_access.resolve_owner_scope_and_access
#   （owner 策略用常驻 Agent 冻结的那份，冷 owner 现读原策略文件），本处不另写规则；审批状态不可用或求值失败即失败关闭为
#   owner 墙开启、无访问档位。permissions.json 原值只放 document 层，不当作已生效值；普通用户不披露宿主路径和危险路径原文。
# 函数用途: 返回运行时实际生效的文件沙箱范围与访问档位，并另列 permissions.json 文档层取值。
def _filesystem_section(home: object, config: object, owner_policy: object | None,
                        permissions: dict[str, object] | None, network: dict[str, object],
                        approval: dict[str, object], admin: bool) -> dict[str, object]:
    from .approval_mode import permission_config

    extra = {"document": _filesystem_document(permissions, network, admin),
             "owner_home_path": str(getattr(home, "owner_home_dir", "")) if admin else None,
             "path_visibility": "full" if admin else "admin_location_hidden"}
    if approval.get("state") != "known":
        return _unavailable(str(approval.get("error_code") or "APPROVAL_MODE_UNAVAILABLE"),
                            str(approval.get("document_state") or "unreadable"),
                            str(approval.get("next_action") or _TOOL_POLICY_NEXT), {**_FILESYSTEM_FAIL_CLOSED, **extra})
    try:
        policy = owner_policy if owner_policy is not None else resolve_effective_owner_policy(home)
        live = permission_config(config, home)
        scope_root, access = resolve_owner_scope_and_access(home, live, policy)
        path_mode = "full" if access == "full-access" and not scope_root else str(live.path_access_mode)
    except (OSError, ValueError, TypeError, AttributeError):
        return _unavailable("APPROVAL_MODE_UNAVAILABLE", "unreadable", _TOOL_POLICY_NEXT, {**_FILESYSTEM_FAIL_CLOSED, **extra})
    return {"state": "known", "source": "approval_mode.permission_config+owner_access.resolve_owner_scope_and_access",
            "owner_policy_source": "resident_agent" if owner_policy is not None else "owner_policy_files",
            "scope": "owner_home" if scope_root else "host_full_access", "owner_wall": bool(scope_root),
            "access_mode": access, "path_access_mode": path_mode, **extra}


# LLM: 文档层只照录 permissions.json 原值（缺字段为 null，不补默认）；shell 档位经 owner 策略收窄有效档位，其余字段不单独生效。
# 函数用途: 返回 permissions.json 的文件/Shell 档位与危险路径摘要，文档不可用时沿原诊断码。
def _filesystem_document(permissions: dict[str, object] | None, network: dict[str, object],
                         admin: bool) -> dict[str, object]:
    if permissions is None:
        return _unavailable(str(network.get("error_code") or "OWNER_PERMISSIONS_UNAVAILABLE"),
                            str(network.get("document_state") or "unreadable"), _PERMISSIONS_NEXT,
                            {"access_mode": None, "shell_access_mode": None,
                             "dangerous_path_count": None, "dangerous_paths": None})
    filesystem = _dict_value(permissions.get("filesystem"))
    shell = _dict_value(permissions.get("shell"))
    dangerous = list(_string_tuple(filesystem.get("dangerous_paths")))
    access, shell_access = filesystem.get("access_mode"), shell.get("access_mode")
    return {"state": "known", "source": "owner_permissions",
            "access_mode": access if isinstance(access, str) else None,
            "shell_access_mode": shell_access if isinstance(shell_access, str) else None,
            "dangerous_path_count": len(dangerous), "dangerous_paths": dangerous if admin else None}


# LLM: 本分块对 tool_policy.json 只经 nofollow 有界读一次（文件有效档位另由 permission_config 按运行时原读口读取）；
#   缺失、坏 JSON、schema/模式非法均沿执行侧 APPROVAL_MODE_UNAVAILABLE，不把缺失当空禁用表。
#   审批默认值仅在文档未显式给模式时取共享部署配置。
# 函数用途: 返回禁用工具分块与审批模式分块。
def _tool_policy_sections(home: object, network: dict[str, object],
                          capability: object) -> tuple[dict[str, object], dict[str, object]]:
    from .approval_mode import APPROVAL_MODES, is_permission_admin

    path = getattr(home, "owner_tool_policy_json", None)
    state, data = "absent", None
    try:
        raw = _read_owner_policy_bytes(Path(path), root=home.root) if path else None
        if raw is not None:
            state, data = "invalid", json.loads(raw.decode("utf-8"))
    except NoFollowPathError as error:
        state = "unreadable" if error.transient_open_race else "invalid"
    except OSError:
        state = "unreadable"
    except (ValueError, TypeError, AttributeError, RecursionError):
        state = "invalid"
    disabled = data.get("disabled_tools", []) if isinstance(data, dict) else None
    mode = data.get("permission_mode") if isinstance(data, dict) else None
    if (not isinstance(data, dict) or data.get("schema_version") != "tool-policy.v1"
            or type(disabled) is not list or any(type(name) is not str for name in disabled)
            or ("permission_mode" in data and (type(mode) is not str or mode not in APPROVAL_MODES))
            or (mode == "full-access" and not is_permission_admin(home))):
        failed = _unavailable("APPROVAL_MODE_UNAVAILABLE", state, _TOOL_POLICY_NEXT)
        return failed, dict(failed)
    network_off = sorted(network_disabled_tools(network.get("enabled") is True))
    tools = {"state": "known", "source": "owner_tool_policy", "disabled_tools": sorted(set(disabled)),
             "network_disabled_tools": network_off}
    if "permission_mode" in data:
        return tools, {"state": "known", "mode": mode, "source": "owner",
                       "approval_mode": "auto" if mode in {"auto", "full-access"} else "ask"}
    if capability is None:
        return tools, _unavailable("APPROVAL_MODE_UNAVAILABLE", "deployment_default_invalid", _APPROVAL_NEXT)
    default = capability.owner_default_permission_mode
    return tools, {"state": "known", "mode": default, "source": "deployment", "approval_mode": default}


# LLM: W2 集合经原 V13Store 只读句柄逐集合读取（缺失且无历史=未配置；坏集合沿原 STORE_UNAVAILABLE 等码）；
#   只投影白名单结构字段，不含 note/reason/name 等自由文本；普通用户的路径规则按本人 home 相对显示。
#   执行开关来自共享 capability 配置；关闭时规则仍列出但 enforced=false。
# 函数用途: 返回域名/路径范围规则、任务级网络模式与命令审批规则摘要。
def _policy_rules_section(home: object, admin: bool, capability: object) -> dict[str, object]:
    from .owner_policy import OwnerServiceStore

    owner_home = getattr(home, "owner_home_dir", None)
    rows, errors = {}, []
    try:
        store = OwnerServiceStore.read_only(owner_home)
    except (ValueError, TypeError, OSError, RuntimeError) as error:
        return _unavailable(_store_code(error), "unreadable", _W2_NEXT)
    for collection in ("scope_rules", "scope_task_rules", "scope_task_scopes", "scope_task_constraints",
                       "policy_command_rules", "policy_tool_config"):
        try:
            rows[collection] = [row for row in store.list(collection)
                                if isinstance(row, dict) and row.get("owner_id") == store.owner_id]
        except (ValueError, TypeError, OSError, RuntimeError, KeyError) as error:
            errors.append({"collection": collection, "error_code": _store_code(error)})
    if errors and len(errors) == 6:
        return _unavailable(errors[0]["error_code"], "unreadable", _W2_NEXT, {"errors": errors})
    try:
        root = Path(owner_home).resolve()
        scope = _scope_rules(rows.get("scope_rules"), root, admin)
        command = _command_rules(rows.get("policy_command_rules"), rows.get("policy_tool_config"), root, admin)
        tasks = _task_rules(rows)
    except (ValueError, TypeError, KeyError, OSError, RuntimeError):
        return _unavailable("STORE_UNAVAILABLE", "invalid", _W2_NEXT)
    switches = {name: None if capability is None else getattr(capability, name, False) is True
                for name in ("target_scope_policy_enabled", "command_approval_filter_enabled")}
    return {"state": "partial" if errors else "known", "source": "owner_w2_policy_store", "errors": errors,
            "scope_policy": {"enforced": switches.get("target_scope_policy_enabled"), **scope, **tasks},
            "command_approval": {"enforced": switches.get("command_approval_filter_enabled"), **command},
            **({"next_action": _W2_NEXT} if errors else {})}


# LLM: 业务错误只取原结构化码；无码或形状异常统一按原 STORE_UNAVAILABLE，不回显异常正文。
# 函数用途: 把 V13 读取异常转为安全诊断码。
def _store_code(error: BaseException) -> str:
    code = getattr(error, "code", "") or getattr(error, "error_code", "")
    return code if isinstance(code, str) and _CODE_PATTERN.match(code) else "STORE_UNAVAILABLE"


# LLM: 只收已启用的全局范围规则；任务绑定规则另计数，模式字段非法即整块失败关闭（由调用方转码）。
# 函数用途: 按 domain_allow/domain_deny/path_allow/path_deny 分组列出全局范围规则模式。
def _scope_rules(rows, root: Path, admin: bool) -> dict[str, object]:
    if rows is None:
        return {"rules_state": "unavailable", **dict.fromkeys(_SCOPE_KINDS)}
    grouped = {kind: [] for kind in _SCOPE_KINDS}
    for row in sorted(rows, key=lambda value: (-int(value.get("priority") or 0), str(value.get("rule_id")))):
        kind, pattern = row["kind"], row["pattern"]
        if kind not in grouped or type(pattern) is not str or row.get("task_id"):
            raise ValueError("scope rule shape")
        if row.get("enabled", True) is True:
            grouped[kind].append(_path_view(pattern, root, admin) if kind.startswith("path_") else pattern)
    return {"rules_state": "known", **grouped}


# LLM: 命令审批规则与工具默认决策只投影匹配字段和决策，不含 name/reason；路径前缀与范围规则同一显示规则。
# 函数用途: 返回已启用命令审批规则及工具默认审批决策。
def _command_rules(rules, configs, root: Path, admin: bool) -> dict[str, object]:
    listed = None
    if rules is not None:
        listed = []
        for row in sorted(rules, key=lambda value: (-int(value.get("priority") or 0), str(value.get("rule_id")))):
            if row["decision"] not in _COMMAND_DECISIONS or type(row["tool"]) is not str:
                raise ValueError("command rule shape")
            if row.get("enabled", True) is not True:
                continue
            prefix = row.get("command_prefix") or []
            if type(prefix) is not list or any(type(part) is not str for part in prefix):
                raise ValueError("command prefix shape")
            path = row.get("path_prefix") or ""
            listed.append({"rule_id": str(row["rule_id"]), "tool": row["tool"], "decision": row["decision"],
                           "command_argv0": str(row.get("command_argv0") or ""), "command_prefix": list(prefix),
                           "path_prefix": _path_view(path, root, admin) if path else "",
                           "priority": int(row.get("priority") or 0)})
    defaults = None
    if configs is not None:
        defaults = []
        for row in sorted(configs, key=lambda value: str(value.get("tool"))):
            if row["default_decision"] not in _TOOL_DEFAULT_DECISIONS or type(row["tool"]) is not str:
                raise ValueError("tool config shape")
            defaults.append({"tool": row["tool"], "default_decision": row["default_decision"]})
    return {"rules": listed, "tool_defaults": defaults}


# LLM: 任务级只给计数与网络模式分布，不枚举任务正文；未知网络模式按非法处理。
# 函数用途: 汇总任务范围规则、工具约束和任务级网络模式。
def _task_rules(rows: dict[str, list]) -> dict[str, object]:
    scopes = rows.get("scope_task_scopes")
    modes = None
    if scopes is not None:
        counted = Counter(row["network"] for row in scopes)
        if set(counted) - set(_TASK_NETWORK_MODES):
            raise ValueError("task network mode")
        modes = {mode: counted.get(mode, 0) for mode in _TASK_NETWORK_MODES}
    task_rules = rows.get("scope_task_rules")
    constraints = rows.get("scope_task_constraints")
    return {"task_rule_count": None if task_rules is None else sum(row.get("enabled", True) is True for row in task_rules),
            "task_constraint_count": None if constraints is None else len(constraints),
            "task_network_modes": modes}


# LLM: W2 路径已在入库时固化为本人 home 下的真实路径；普通用户只见相对位置，越界值不显示原文。
# 函数用途: 按调用者身份决定路径规则的显示形式。
def _path_view(pattern: str, root: Path, admin: bool) -> str:
    if admin:
        return pattern
    try:
        relative = Path(pattern).relative_to(root).as_posix()
    except ValueError:
        return "<outside_owner_home>"
    return "owner_home" if relative == "." else "owner_home/" + relative


# LLM: 能力清单只来自本人已常驻 Agent 的工具快照；冷 owner 不构造 Agent，明确标未观测。
#   只给就绪工具名、类别计数与 MCP 服务名，不含服务命令、环境变量或连接细节。
# 函数用途: 返回本人可见工具与 MCP 服务摘要。
def _capabilities_section(reader) -> dict[str, object]:
    if reader is None:
        return {"state": "not_observed", "reason_code": "OWNER_AGENT_NOT_RESIDENT", "next_action": _CAPABILITY_NEXT,
                "ready_tools": None, "tool_categories": None, "mcp_servers": None}
    try:
        snapshot = reader()
        specs = {runtime.model_spec.name: runtime.model_spec for runtime in snapshot.runtimes}
        ready = sorted(name for name in snapshot.available_tool_names if name in specs)
        categories = Counter(str(specs[name].category or "uncategorized") for name in ready)
        servers = Counter(specs[name].hints.provider_id[4:] for name in ready
                          if str(specs[name].hints.provider_id or "").startswith("mcp:"))
    except (AttributeError, TypeError, ValueError, RuntimeError, OSError):
        return _unavailable("SELF_MAP_SOURCE_UNAVAILABLE", "unreadable", _CAPABILITY_NEXT,
                            {"ready_tools": None, "tool_categories": None, "mcp_servers": None})
    return {"state": "known", "source": "resident_owner_tool_registry", "ready_tools": ready,
            "tool_categories": dict(sorted(categories.items())),
            "mcp_servers": [{"name": name, "ready_tool_count": count} for name, count in sorted(servers.items())]}
