"""管理员读取及修改原 owner 出站权限的业务入口。"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re

from ..attempt.egress_broker import egress_status
from ..common.nofollow_fs import open_directory_beneath
from ..contracts.gates.network_safety import (
    NetworkEgressInvalid,
    resolve_network_egress_policy,
    validate_network_egress,
)
from ..plugin_host.errors import HostAPIError
from ..plugin_host.owner_context import validate_local_user_id
from ..user_space.local_user_store import LocalUserStore, parse_local_user
from ..user_space.managed_owner_identity import (
    ManagedOwnerIdentityError,
    ManagedOwnerIdentitySnapshot,
    managed_owner_identity_view,
    resolve_managed_owner_target,
)
from ..user_space.owner_policy import (
    OwnerNetworkUpdateError,
    cas_update_owner_network_permissions,
    read_owner_network_permissions,
)
from ..user_space.owner_resolver import owner_identity_from_owner_id, resolve_owner_home

# 单页策略及审计最多 100 条，防止管理请求无限扩大读取范围。
MAX_EGRESS_ADMIN_PAGE_SIZE = 100


class NetworkEgressAdminError(RuntimeError):
    def __init__(self, status, code, next_action, *, effect="not_started", digest="", retry=False, field="", details=None):
        super().__init__(code)
        self.status, self.code, self.effect = status, code, effect
        self.next_action, self.digest, self.retry, self.field = next_action, digest, retry, field
        self.details = details or {}


def invalid_request(field, next_action, *, code="INVALID_NETWORK_POLICY_REQUEST"):
    return NetworkEgressAdminError(422, code, next_action, field=field)


def _identity_error(exc):
    return NetworkEgressAdminError(
        exc.status, exc.code, exc.next_action, effect=exc.outcome, field="owner_id",
        retry=exc.status == 503 and exc.outcome == "not_started", details=exc.details,
    )


def _resolve_owner_target(root, target, *, ordinary_user_only=False):
    if type(target) is not str or not target.strip():
        raise invalid_request("owner_id", "请传有效的 owner_id、login_username、open_id 或唯一显示名。")
    try:
        owner_id = resolve_managed_owner_target(root, target)
    except ManagedOwnerIdentityError as exc:
        raise _identity_error(exc) from exc
    if ordinary_user_only and owner_identity_from_owner_id(owner_id).owner_kind != "user":
        raise invalid_request("owner_id", "请指定普通用户的 owner_id、login_username、open_id 或唯一显示名。")
    return owner_id


def _owner_view(root, owner_id, *, snapshot=None):
    try:
        return {**managed_owner_identity_view(root, owner_id, snapshot=snapshot), "owner_id": owner_id}
    except ManagedOwnerIdentityError as exc:
        raise _identity_error(exc) from exc


def _explicit_policy(raw):
    validated = validate_network_egress(raw)
    if validated is None:
        return None
    return {key: list(validated[key]) if isinstance(validated[key], tuple) else validated[key]
            for key in raw}


def _policy_view(identity, snapshot, policy):
    # 内容只按出站投影白名单发布，无权限文档全文、路径、凭据或私钥。
    report = snapshot.report
    network = report.payload.get("network")
    explicit = _explicit_policy(network.get("egress")) if policy is not None and isinstance(network, dict) else None
    enabled = policy is not None and (not isinstance(network, dict) or network["enabled"])
    effect = policy.to_record() if policy is not None else {}
    return {
        **identity,
        "network": {"enabled": enabled, "egress": explicit},
        "effective_mode": effect.get("mode") if enabled else "disabled",
        "allow": effect.get("allow", ()) if enabled else (),
        "deny": effect.get("deny", ()) if enabled else (),
        "denied_ports": effect.get("denied_ports", ()) if enabled else (),
        "source": effect.get("source", "") if policy is not None else "invalid",
        "permissions_sha256": snapshot.digest or None,
        "diagnostics": [] if report.load_error is None else [
            {"error_code": report.load_error["error_code"], "field": "network"}
        ],
    }


def _local_account(root, owner_id):
    if not owner_id.startswith("local/") or owner_id == "local/main":
        return None, None
    store = LocalUserStore(root)
    uid = owner_id.removeprefix("local/")
    try:
        record = store.read_record(uid)
        if record is None:
            raise NetworkEgressAdminError(404, "OWNER_NOT_FOUND", "请从网络策略列表选择已登记的 owner。")
        account = parse_local_user(record["user"], uid)
        try:
            current = store.directory_identity(("owners", "local", uid))
        except FileNotFoundError:
            return account, "OWNER_HOME_MISSING"
        if current != record.get("provision", {}).get("home_identity"):
            return account, "OWNER_HOME_IDENTITY_CHANGED"
        return account, None
    except (HostAPIError, OSError, KeyError, ValueError) as exc:
        raise NetworkEgressAdminError(503, "OWNER_PERMISSIONS_UNAVAILABLE", "请核对受管 owner 的登记和目录身份。") from exc


def get_owner_network(root, owner_id, *, ordinary_user_only=False):
    owner_id = _resolve_owner_target(root, owner_id, ordinary_user_only=ordinary_user_only)
    return _get_canonical_owner_network(root, owner_id)


def _get_canonical_owner_network(root, owner_id, *, identity_snapshot=None):
    account, diagnostic = _local_account(root, owner_id)
    if diagnostic is not None:
        identity = _owner_view(root, owner_id, snapshot=identity_snapshot)
        return {**identity, "owner_status": account.status,
                "network": {"enabled": False, "egress": None}, "effective_mode": "disabled",
                "allow": (), "deny": (), "denied_ports": (), "source": "unavailable", "permissions_sha256": None,
                "diagnostics": [{"error_code": diagnostic, "field": "owner_id"}]}
    try:
        snapshot, policy = read_owner_network_permissions(root, owner_id)
    except FileNotFoundError as exc:
        raise NetworkEgressAdminError(404, "OWNER_NOT_FOUND", "请从网络策略列表选择已建立的 owner。") from exc
    except OSError as exc:
        raise NetworkEgressAdminError(503, "OWNER_PERMISSIONS_UNAVAILABLE", "请核对原 owner 目录的身份和可读性。") from exc
    identity = _owner_view(root, owner_id, snapshot=identity_snapshot)
    view = _policy_view(identity, snapshot, policy)
    if account is not None:
        view["owner_status"] = account.status
    return view


def _encode_owner_cursor(cursor):
    return base64.urlsafe_b64encode(json.dumps(cursor, separators=(",", ":")).encode()).decode()


def _decode_owner_cursor(cursor):
    if cursor is None:
        return None
    try:
        payload = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
        if type(payload) is list and len(payload) == 3 and all(type(part) is str for part in payload):
            return tuple(payload)
    except (ValueError, TypeError, binascii.Error, RecursionError):
        pass
    raise invalid_request("cursor", "请沿用上一页的 next_cursor 或从第一页重新读取。", code="INVALID_CURSOR")


def _registered_candidates(root):
    try:
        fd = open_directory_beneath(root, ("local_users",), require_dir_fd=True)
    except FileNotFoundError:
        return
    try:
        with os.scandir(fd) as entries:
            for entry in entries:
                if not entry.name.endswith(".json") or not entry.is_file(follow_symlinks=False):
                    yield None
                    continue
                try:
                    uid = validate_local_user_id(entry.name[:-5])
                except HostAPIError:
                    yield None
                else:
                    yield ("", "local", uid, uid)
    finally:
        os.close(fd)


def _registered_page(root, after, limit):
    from ..owner_wake_discovery import (
        _SNAPSHOT_TTL_SECONDS,
        _dir_own_signature,
        _owner_home_snapshot,
    )

    directory = root / "local_users"
    signature = _dir_own_signature(directory)
    try:
        with _owner_home_snapshot(directory) as projection:
            rows, cursor, _ = projection.page(signature=signature, stream=lambda: _registered_candidates(root),
                cursor=after, limit=limit, scan_budget=MAX_EGRESS_ADMIN_PAGE_SIZE, rescan_seconds=_SNAPSHOT_TTL_SECONDS)
            if not projection.ready or projection.signature != signature:
                return (), after, True
            scanning = projection.iterator is not None
            # 温态刷新沿已建立的排序投影继续翻页，避免在 TTL 到期时再次卡住整个名册。
            if scanning and cursor is None:
                cursor = tuple(rows[-1][:3]) if rows else after
            return tuple(row[2] for row in rows), cursor, scanning
    except OSError as exc:
        raise NetworkEgressAdminError(503, "OWNER_PERMISSIONS_UNAVAILABLE", "请检查受管账号登记目录。") from exc


def _list_result(rows, cursor, *, scanning=False):
    return {"entries": rows, "next_cursor": None if cursor is None else _encode_owner_cursor(cursor),
            "coverage": {"state": "scanning" if scanning else ("page" if cursor is not None else "complete")},
            "egress": _broker_view()}


def list_owner_network(root, *, limit, cursor):
    from ..owner_wake_discovery import discover_owner_home_page

    after = _decode_owner_cursor(cursor)
    rows = []
    identities = ManagedOwnerIdentitySnapshot(root)
    if after is None:
        try:
            rows.append(_get_canonical_owner_network(root, "local/main", identity_snapshot=identities))
        except NetworkEgressAdminError as exc:
            if exc.status != 404:
                raise
        after = ("", "local", "")
    if after[:2] == ("", "local"):
        remaining = limit - len(rows)
        if not remaining:
            return _list_result(rows, after)
        ids, marker, scanning = _registered_page(root, after, remaining)
        for uid in ids:
            try:
                rows.append(_get_canonical_owner_network(root, f"local/{uid}", identity_snapshot=identities))
            except NetworkEgressAdminError as exc:
                if exc.status != 404:
                    raise
        if marker is not None:
            return _list_result(rows, marker, scanning=scanning)
        after = ("", "", "")
    if len(rows) == limit:
        return _list_result(rows, after)
    page = discover_owner_home_page(root / "owners", limit=limit - len(rows), after_cursor=after)
    # 本地普通用户仅以原登记投影，飞书账号名按当前页批量读取。
    owners = [
        resolve_owner_home(root, target.identity)
        for target in page.targets
        if (target.identity.provider, target.identity.owner_kind) != ("local", "user")
    ]
    identities.prefetch(owner.owner_id for owner in owners)
    for owner in owners:
        try:
            rows.append(_get_canonical_owner_network(root, owner.owner_id, identity_snapshot=identities))
        except NetworkEgressAdminError as exc:
            if exc.status != 404:
                raise
    return _list_result(rows, page.next_cursor, scanning=page.next_cursor == ("", "", ""))


def _broker_view():
    status = egress_status()
    # 原 broker 投影有进程计数；此入口只转发标量和既有不可用原因。
    out = {key: status[key] for key in (
        "routes", "routes_alive", "route_leases", "active_sockets", "tunnels_total",
        "allowed_total", "denied_total", "errors_total", "listener_restarts_total", "routes_retired_total",
        "busy_total", "audit_write_failures_total",
    ) if type(status.get(key)) is int}
    out["broker"] = status["broker"]
    unavailable = status.get("last_unavailable")
    if isinstance(unavailable, str) and (unavailable == "" or re.fullmatch(r"unavailable:[A-Z0-9_]{1,100}", unavailable)):
        out["last_unavailable"] = unavailable
    return out


_UPDATE_FIELDS = frozenset({"owner_id", "expected_sha256", "enabled", "egress"})
# 规范 owner_id 与 open_id 直接确定目标；登录账号名、显示名及无类型标识可随改名或改绑指向别人。
_FIXED_TARGET_PREFIXES = ("local/", "providers/", "open_id:")


# LLM: 摘要 CAS 只证明内容未变，不证明目标未变（absent 和默认策略的摘要在不同 owner 间常相同）。
#   可变标识写入时须带读取回执里的规范 owner_id，解析结果不同即冲突，绝不改写另一个 owner。
#   expected_owner_id 只收规范形式（local/… 或 providers/…，按解析器同一规则规范化），
#   填成账号名、open_id 或 null 属于请求形状错误，报字段 422，不能误报成"目标已改指"让调用方原样重试。
# 函数用途: 把本次写入的可变标识绑定到管理员读取时看到的那个规范 owner。
def _require_bound_target(root, data, owner_id):
    if "expected_owner_id" not in data:
        if data["owner_id"].strip().startswith(_FIXED_TARGET_PREFIXES):
            return
        raise invalid_request("expected_owner_id",
                              "按登录账号名或显示名修改时，请把读取回执中的规范 owner_id 填入 expected_owner_id。")
    expected = data["expected_owner_id"]
    try:
        if type(expected) is not str or not expected.strip().startswith(("local/", "providers/")):
            raise ValueError("expected_owner_id is not canonical")
        expected = resolve_managed_owner_target(root, expected)
    except (ValueError, ManagedOwnerIdentityError):
        raise invalid_request("expected_owner_id",
                              "请复制读取回执中的规范 owner_id（local/… 或 providers/… 形式）。") from None
    if expected != owner_id:
        raise NetworkEgressAdminError(409, "OWNER_PERMISSIONS_CONFLICT",
                                      "该标识当前指向的 owner 与读取时不同，请重新读取目标策略和摘要后再提交。",
                                      field="owner_id")


def update_owner_network(root, data, *, actor_owner_id, deadline_s=None, authorize=None, ordinary_user_only=False):
    from ..attempt.egress_audit import EgressAuditStore, EgressAuditUnavailable

    if type(data) is not dict or not _UPDATE_FIELDS <= set(data) <= _UPDATE_FIELDS | {"expected_owner_id"}:
        raise invalid_request("body", "请求必须含 owner_id、expected_sha256、enabled 和 egress；"
                                      "按登录账号名或显示名修改时另含 expected_owner_id。")
    if authorize is not None:
        authorize()
    owner_id = _resolve_owner_target(root, data["owner_id"], ordinary_user_only=ordinary_user_only)
    _require_bound_target(root, data, owner_id)

    def verify_owner():
        _account, diagnostic = _local_account(root, owner_id)
        if diagnostic is not None:
            raise NetworkEgressAdminError(503, diagnostic, "请通过原账号生命周期核对或恢复 owner 目录。")

    verify_owner()
    expected = data["expected_sha256"]
    if type(expected) is not str or (expected != "absent" and not re.fullmatch("[a-f0-9]{64}", expected)):
        raise invalid_request("expected_sha256", "请复制当前权限回执中的 64 位摘要或 absent。")
    if type(data["enabled"]) is not bool:
        raise invalid_request("enabled", "请传 JSON 布尔值 true 或 false。")
    if data["egress"] is not None and type(data["egress"]) is not dict:
        raise invalid_request("egress", "请传出站策略对象，或传 null 恢复身份默认策略。")
    enabled = data["enabled"]
    try:
        egress = _explicit_policy(data["egress"])
    except NetworkEgressInvalid as exc:
        hints = {
            "mode": "请使用 open、public_only 或 allowlist。",
            "allow": "请填写合法的主机、地址或网段列表。永久禁止的目标不能加入 allow。",
            "deny": "请填写合法的主机、地址或网段列表。",
            "denied_ports": "请填写 1 到 65535 的整数端口列表。",
        }
        for field, hint in hints.items():
            if field in data["egress"]:
                try:
                    validate_network_egress({field: data["egress"][field]})
                except NetworkEgressInvalid:
                    raise invalid_request(f"egress.{field}", hint, code="OWNER_NETWORK_EGRESS_INVALID") from exc
        raise invalid_request("egress", "请只使用 mode、allow、deny、denied_ports。",
                              code="OWNER_NETWORK_EGRESS_INVALID") from exc
    # 在文件锁外先准备公开身份投影，以固定目标执行 CAS 和持久审计。
    identity = _owner_view(root, owner_id)

    def verify_commit_authority():
        if authorize is not None:
            authorize()
        verify_owner()

    def append_audit(intent):
        try:
            EgressAuditStore(root).append_policy_update(**{
                key: intent[key] for key in ("operation_id", "owner_id", "actor_owner_id", "old_sha256",
                                            "new_sha256", "network_enabled", "policy_mode")
            })
            return True
        except (EgressAuditUnavailable, OSError, ValueError):
            return False

    try:
        after, changed, recovered = cas_update_owner_network_permissions(
            root, owner_id, expected_sha256=expected, enabled=enabled, egress=egress,
            actor_owner_id=actor_owner_id, append_audit=append_audit, verify_owner=verify_commit_authority, deadline_s=deadline_s,
        )
    except FileNotFoundError as exc:
        raise NetworkEgressAdminError(404, "OWNER_NOT_FOUND", "请从网络策略列表选择已建立的 owner。") from exc
    except OwnerNetworkUpdateError as exc:
        if exc.code == "OWNER_PERMISSIONS_CONFLICT":
            raise NetworkEgressAdminError(409, exc.code, "请重新读取当前策略及摘要后再提交。", digest=exc.digest) from exc
        if exc.code == "OWNER_PERMISSIONS_INVALID":
            raise NetworkEgressAdminError(422, exc.code, "请先修复原权限文档。", digest=exc.digest) from exc
        next_action = "请读取当前摘要和审计状态，再判断是否重新提交。"
        if exc.effect_outcome == "committed":
            next_action = "权限已生效。请用完全相同的请求补审计，或检查该 owner 的当前权限和审计记录。"
        raise NetworkEgressAdminError(503, exc.code, next_action, effect=exc.effect_outcome, digest=exc.digest,
            retry=exc.effect_outcome == "committed" or exc.code == "OWNER_PERMISSIONS_BUSY") from exc
    except OSError as exc:
        raise NetworkEgressAdminError(503, "OWNER_PERMISSIONS_UNAVAILABLE", "请核对 owner 目录与权限文件。") from exc
    except (ValueError, RecursionError) as exc:
        raise invalid_request("egress", "无法保存出站策略，请核对字段和条目大小后重新读取摘要再提交。") from exc

    policy = resolve_network_egress_policy(after.report.payload["network"].get("egress"), local_admin=owner_id == "local/main")
    return {"policy": _policy_view(identity, after, policy), "changed": changed, "audit_recovered": recovered,
            "effect_outcome": "committed" if changed or recovered else "not_started"}


def list_egress_audit(root, *, owner_id, decision, limit, cursor):
    from ..attempt.egress_audit import (
        EgressAuditCursorError,
        EgressAuditStore,
        EgressAuditUnavailable,
    )

    if owner_id is not None:
        owner_id = _resolve_owner_target(root, owner_id)
    if decision not in {None, "allow", "deny", "error"}:
        raise invalid_request("decision", "请使用 allow、deny 或 error。")
    try:
        return EgressAuditStore(root).page(owner_id=owner_id, decision=decision, limit=limit, cursor=cursor)
    except EgressAuditCursorError as exc:
        raise invalid_request("cursor", "请沿用上一页游标或从第一页重新读取。", code=exc.error_code) from exc
    except EgressAuditUnavailable as exc:
        raise NetworkEgressAdminError(503, exc.error_code, "请检查宿主出站审计存储后重试。", retry=True) from exc



# 新 owner 网络默认模板各错误码的 HTTP 状态与下一步；副作用状态由错误本身携带（拒绝类恒为 not_started）。
_NETWORK_DEFAULTS_ERRORS = {
    "NEW_OWNER_NETWORK_DEFAULTS_REQUEST_INVALID": (
        422, "请求体只能含 expected_revision（GET 回执中的 revision）以及 external、local 中至少一个模板，或单独一个 "
             "external_group 模板（external_group 不能与 external/local 同一请求提交）；"
             "模板形如 {\"enabled\": true 或 false, \"egress\": 出站对象或省略}。按 field 修正后重新提交。"),
    "NEW_OWNER_NETWORK_DEFAULTS_EGRESS_INVALID": (
        422, "请按 field 修正：mode 只能是 open、public_only 或 allowlist；allow/deny 是合法主机、通配、IP 或网段列表；"
             "denied_ports 是 1 到 65535 的整数列表。"),
    "NEW_OWNER_NETWORK_DEFAULTS_BASELINE_PROTECTED": (
        422, "该 allow 条目覆盖永久基线（云 metadata 地址或域名、回环或未指定地址、localhost），任何模板都不能放行；"
             "请删除该条目，或把网段缩小到不含这些地址后重新提交。"),
    "NEW_OWNER_NETWORK_DEFAULTS_CONFLICT": (
        409, "模板已被其他请求修改。请重新 GET /admin/network-policies/defaults，核对当前模板后用新的 revision 提交。"),
    "NEW_OWNER_NETWORK_DEFAULTS_BUSY": (503, "另一项模板修改正在提交，本次未开始；稍后用同一请求重试。"),
    "NEW_OWNER_NETWORK_DEFAULTS_UNAVAILABLE": (
        503, "无法读取宿主模板文档，未作任何修改；请检查宿主 config 目录权限与磁盘后重试。"),
    "NEW_OWNER_NETWORK_DEFAULTS_INVALID": (
        503, "宿主模板文档内容不合法，新 owner 初始化会失败关闭；请从备份恢复该文件，或删除它回到随包默认后重新提交模板。"),
    "NEW_OWNER_NETWORK_DEFAULTS_AUDIT_UNAVAILABLE": (
        503, "上一次模板修改的审计尚未确认入账，本次修改未开始；请检查宿主出站审计存储（GET /admin/network-policies/audit）"
             "可用后用同一请求重试。"),
    "NEW_OWNER_NETWORK_DEFAULTS_AUDIT_PENDING": (
        503, "模板已生效，但本次修改的审计尚未确认入账；请检查宿主出站审计存储后原样重发同一请求补记（不会再次修改模板），"
             "不要换用新的 expected_revision。"),
}
_WRITE_UNCERTAIN_NEXT = {
    "committed": "新模板已生效；请 GET 核对 revision，再原样重发同一请求补记审计，不要用旧 expected_revision 提交其它内容。",
    "not_started": "新模板未写入；可用同一请求重试。",
    "unknown": "无法确认是否写入；请先 GET 核对当前 revision 与 last_change，再决定是否重新提交。",
}


# 函数用途: 把模板读取/修改异常转换为带 HTTP 状态、副作用状态与下一步的管理错误。
def _network_defaults_error(exc):
    from ..user_space.new_owner_network_defaults import NetworkDefaultsUnavailable

    if isinstance(exc, NetworkDefaultsUnavailable):
        status, next_action = _NETWORK_DEFAULTS_ERRORS[exc.code]
        return NetworkEgressAdminError(status, exc.code, next_action,
                                       retry=exc.code == "NEW_OWNER_NETWORK_DEFAULTS_UNAVAILABLE")
    if exc.code == "NEW_OWNER_NETWORK_DEFAULTS_WRITE_UNCERTAIN":
        return NetworkEgressAdminError(503, exc.code, _WRITE_UNCERTAIN_NEXT[exc.effect], effect=exc.effect,
                                       retry=exc.effect == "not_started", details=exc.details)
    status, next_action = _NETWORK_DEFAULTS_ERRORS[exc.code]
    retry = exc.code in {"NEW_OWNER_NETWORK_DEFAULTS_BUSY", "NEW_OWNER_NETWORK_DEFAULTS_AUDIT_UNAVAILABLE",
                         "NEW_OWNER_NETWORK_DEFAULTS_AUDIT_PENDING"}
    return NetworkEgressAdminError(status, exc.code, next_action, effect=exc.effect, field=exc.field,
                                   retry=retry, details=exc.details)


# LLM: 只投影模板、模式摘要与最近一次修改；完整审计轨迹在出站审计账本（kind=defaults_update）。审计组下限固定展示，
#   不可由本入口修改。文档位置只给模板路径。external_group 标明是否已单独设置（未设置时沿用 external）。
# 函数用途: 生成新 owner 网络默认模板的管理视图。
def _network_defaults_view(snapshot):
    from ..user_space.new_owner_network_defaults import (
        NETWORK_DEFAULTS_AUDIT_KIND,
        NETWORK_DEFAULTS_AUDIT_OWNER,
        NETWORK_DEFAULTS_DOCUMENT,
        NETWORK_GROUP_DEFAULTS_DOCUMENT,
        TEMPLATE_SOURCES,
        audit_group_network_block,
        template_summary,
    )

    templates = {source: {"network": snapshot.template(source), **template_summary(snapshot.templates[source])}
                 for source in TEMPLATE_SOURCES}
    templates["external_group"]["explicit"] = snapshot.external_group_explicit
    audit = audit_group_network_block()
    templates["audit_group"] = {"network": audit, **template_summary(audit), "fixed": True}
    return {"revision": snapshot.revision, "source": snapshot.source, "document": NETWORK_DEFAULTS_DOCUMENT,
            "external_group_document": NETWORK_GROUP_DEFAULTS_DOCUMENT,
            "templates": templates, "last_change": snapshot.last_change,
            "audit": {"route": "/admin/network-policies/audit", "kind": NETWORK_DEFAULTS_AUDIT_KIND,
                      "owner_id": NETWORK_DEFAULTS_AUDIT_OWNER},
            "applies_to": {"external": "providers/<provider>/users/<id> 及无账号登记的 local/<uid> 首次初始化",
                           "external_group": "providers/<provider>/groups/<id> 首次初始化（未单独设置时沿用 external）",
                           "local": "新建本地普通用户 local/<uid>", "audit_group": "新建审计组本地用户（固定最小权限）"},
            "existing_owners": "不改写既有 owner 的 permissions.json"}


# 函数用途: 读取新 owner 网络默认模板的管理视图。
def get_network_defaults(root):
    from ..user_space.new_owner_network_defaults import (
        NetworkDefaultsUnavailable,
        read_network_defaults,
    )

    try:
        return {"defaults": _network_defaults_view(read_network_defaults(root))}
    except NetworkDefaultsUnavailable as exc:
        raise _network_defaults_error(exc) from exc


# LLM: 授权已在 HTTP 入口完成；这里只做请求校验、文档锁内 CAS 与出站审计账本入账。入账按模板 last_change 的
#   operation_id 幂等，账本不可用时返回 False，由模板层报 AUDIT_UNAVAILABLE（未开始）或 AUDIT_PENDING（已生效待补记）。
# 函数用途: 修改新 owner 网络默认模板并返回新视图与提交结局。
def update_network_defaults(root, data, *, actor_owner_id, deadline_s=None):
    from ..attempt.egress_audit import EgressAuditStore, EgressAuditUnavailable
    from ..user_space.new_owner_network_defaults import (
        NETWORK_DEFAULTS_AUDIT_OWNER,
        NetworkDefaultsUnavailable,
        NetworkDefaultsUpdateError,
    )
    from ..user_space.new_owner_network_defaults import (
        update_network_defaults as update_defaults,
    )

    def publish_audit(entry):
        try:
            EgressAuditStore(root).append_defaults_update(owner_id=NETWORK_DEFAULTS_AUDIT_OWNER, **entry)
            return True
        except (EgressAuditUnavailable, OSError, ValueError):
            return False

    try:
        snapshot, changed, replayed = update_defaults(root, data, actor_owner_id=actor_owner_id,
                                                      publish_audit=publish_audit, deadline_s=deadline_s)
    except (NetworkDefaultsUnavailable, NetworkDefaultsUpdateError) as exc:
        raise _network_defaults_error(exc) from exc
    except OSError as exc:
        raise NetworkEgressAdminError(503, "NEW_OWNER_NETWORK_DEFAULTS_UNAVAILABLE",
                                      _NETWORK_DEFAULTS_ERRORS["NEW_OWNER_NETWORK_DEFAULTS_UNAVAILABLE"][1],
                                      retry=True) from exc
    return {"defaults": _network_defaults_view(snapshot), "changed": changed, "replayed": replayed,
            "effect_outcome": "committed" if changed or replayed else "not_started"}


# 升级迁移建议给出的显式模式：保持升级后默认的 public_only（公网照常可达），只把运维指定的内网目标写进 allow。
_MIGRATION_EGRESS_MODE = "public_only"


# LLM: 升级迁移助手只供运维手动调用，启动与请求路径从不调用，也不自动改写任何 permissions.json。按既有分页逐页列出
#   owner 出站来源；只有 source=default（未写 network.egress）、网络开启、非宿主管理员的 owner 给出建议：显式
#   public_only + 运维指定的 allow（只写 allow 不写 mode 会变成 allowlist 切断公网，所以 mode 必写）。显式、无效、
#   关网与管理员 owner 只报告、不建议，显式策略永不被放宽。旧版本只核 network.enabled，多出的 egress 字段回滚后可读。
# 函数用途: 生成一页 owner 出站迁移报告（dry-run），每条建议带读取时的权限摘要供 apply 做 CAS。
def plan_default_egress_migration(root, *, allow, limit, cursor=None):
    egress = {"mode": _MIGRATION_EGRESS_MODE, "allow": list(allow)}
    try:
        _explicit_policy(egress)
    except NetworkEgressInvalid as exc:
        raise invalid_request("allow", "请填写合法的主机、地址或网段列表。永久禁止的目标不能加入 allow。",
                              code="OWNER_NETWORK_EGRESS_INVALID") from exc
    page = list_owner_network(root, limit=limit, cursor=cursor)
    rows = []
    for view in page["entries"]:
        owner_id, source = view["owner_id"], view["source"]
        if owner_id == "local/main":
            action = "skip_admin"
        elif view["effective_mode"] == "disabled":
            action = "skip_disabled"
        elif source != "default":
            action = "skip_invalid" if source == "invalid" else "skip_explicit"
        else:
            action = "propose"
        row = {"owner_id": owner_id, "source": source, "effective_mode": view["effective_mode"], "action": action}
        if action == "propose":
            row["update"] = {"owner_id": owner_id, "expected_sha256": view["permissions_sha256"] or "absent",
                             "enabled": True, "egress": {"mode": _MIGRATION_EGRESS_MODE, "allow": list(allow)}}
        rows.append(row)
    return {"entries": rows, "next_cursor": page["next_cursor"], "coverage": page["coverage"]}


# LLM: apply 只接受 dry-run 建议形状（public_only），逐条走 update_owner_network（摘要 CAS + 审计账本）；dry-run 之后
#   被改过的 owner 按 409 冲突如实报告、不覆盖，单条失败不影响其它 owner，逐条给出 effect_outcome。
# 函数用途: 按 dry-run 建议逐个迁移 owner 出站策略并返回逐条结果。
def apply_default_egress_migration(root, updates, *, actor_owner_id, deadline_s=None):
    results = []
    for update in updates:
        owner_id = update.get("owner_id") if type(update) is dict else None
        egress = update.get("egress") if type(update) is dict else None
        if type(egress) is not dict or egress.get("mode") != _MIGRATION_EGRESS_MODE:
            results.append({"owner_id": owner_id, "effect_outcome": "not_started", "status": 422,
                            "error_code": "INVALID_NETWORK_POLICY_REQUEST"})
            continue
        try:
            reply = update_owner_network(root, update, actor_owner_id=actor_owner_id, deadline_s=deadline_s)
        except NetworkEgressAdminError as exc:
            results.append({"owner_id": owner_id, "effect_outcome": exc.effect, "status": exc.status,
                            "error_code": exc.code})
            continue
        results.append({"owner_id": owner_id, "effect_outcome": reply["effect_outcome"],
                        "source": reply["policy"]["source"], "effective_mode": reply["policy"]["effective_mode"]})
    return {"results": results}
